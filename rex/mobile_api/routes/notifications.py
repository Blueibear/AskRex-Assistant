"""Owner-scoped mobile notification inbox (contract 2026-11-22.combined.5).

``GET /mobile/notifications`` lists the authenticated principal's own
notification records, newest first, with an opaque cursor that is bound to
that principal. ``POST /mobile/notifications/read`` records that the owner
read one notification and reports the stored state after readback.

The owner always comes from the live server-side principal. Client user IDs,
foreign notification IDs and foreign cursors are indistinguishable from
absent records. Quarantined legacy rows without an owner are never listed.
These routes expose stored inbox records only; push delivery is separate and
is not claimed here.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flask import Blueprint, g, jsonify, request

from rex.mobile_api import errors as merr
from rex.mobile_api.auth import require_mobile_auth, revalidate_principal
from rex.mobile_api.authorization import ROUTE_SCOPES
from rex.mobile_api.errors import MobileApiError
from rex.mobile_api.services import MobileApiServices
from rex.mobile_api.validation import parse_json_body
from rex.notifications.models import Notification, NotificationStore

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
MAX_CURSOR_LENGTH = 256
_NOTIFICATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CURSOR_CONTEXT = b"askrex-notifications-cursor-v1"

_SECURITY_SOURCES = frozenset({"security"})
_HOME_SOURCES = frozenset({"home_assistant", "smart_home", "ha"})
_BUSINESS_SOURCES = frozenset({"business", "woocommerce", "wordpress"})


def _store(services: MobileApiServices, owner_user_id: str) -> NotificationStore:
    path: Path | None = services.notifications_db_path
    return NotificationStore(path, owner_user_id=owner_user_id)


def _cursor_key(services: MobileApiServices) -> bytes:
    return hmac.new(services.jwt_secret.encode("utf-8"), _CURSOR_CONTEXT, hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encode_cursor(services: MobileApiServices, owner_user_id: str, last: Notification) -> str:
    position = f"{last.created_at.isoformat()}|{last.id}".encode()
    tag = hmac.new(
        _cursor_key(services), owner_user_id.encode("utf-8") + b"\n" + position, hashlib.sha256
    ).digest()[:16]
    return f"{_b64(position)}.{_b64(tag)}"


def _invalid_cursor() -> MobileApiError:
    return MobileApiError(merr.BAD_REQUEST, "The page cursor is invalid.", 400)


def decode_cursor(services: MobileApiServices, owner_user_id: str, cursor: str) -> tuple[str, str]:
    if len(cursor) > MAX_CURSOR_LENGTH or cursor.count(".") != 1:
        raise _invalid_cursor()
    encoded_position, encoded_tag = cursor.split(".")
    try:
        position = _unb64(encoded_position)
        tag = _unb64(encoded_tag)
    except (ValueError, TypeError) as exc:
        raise _invalid_cursor() from exc
    expected = hmac.new(
        _cursor_key(services), owner_user_id.encode("utf-8") + b"\n" + position, hashlib.sha256
    ).digest()[:16]
    if not hmac.compare_digest(tag, expected):
        raise _invalid_cursor()
    try:
        created_at, notification_id = position.decode("utf-8").split("|", 1)
        datetime.fromisoformat(created_at)
    except (UnicodeDecodeError, ValueError) as exc:
        raise _invalid_cursor() from exc
    return created_at, notification_id


def _parse_limit(raw: str | None) -> int:
    if raw is None:
        return DEFAULT_PAGE_SIZE
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 3:
        raise MobileApiError(merr.BAD_REQUEST, "limit must be a whole number.", 400)
    value = int(raw)
    if not 1 <= value <= MAX_PAGE_SIZE:
        raise MobileApiError(merr.BAD_REQUEST, f"limit must be 1 to {MAX_PAGE_SIZE}.", 400)
    return value


def notification_type(notification: Notification) -> str:
    """Map stored source/priority to the mobile display category."""
    source = notification.source.strip().lower()
    if source in _SECURITY_SOURCES:
        return "security"
    if source in _HOME_SOURCES:
        return "smart_home"
    if source in _BUSINESS_SOURCES:
        return "business"
    if notification.priority in ("high", "critical"):
        return "warning"
    return "info"


def _timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def project_notification(notification: Notification) -> dict[str, Any]:
    """Return the public inbox fields only (no channel or routing metadata)."""
    return {
        "id": notification.id,
        "type": notification_type(notification),
        "title": notification.title,
        "body": notification.body,
        "timestamp": _timestamp(notification.created_at),
        "read": notification.read_at is not None,
        # No notification action protocol exists yet; never offer buttons
        # whose effect the backend cannot execute and verify.
        "actionable": False,
        "actions": [],
    }


def _no_store(response: Any) -> Any:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Authorization"
    return response


def build_notifications_blueprint(services: MobileApiServices) -> Blueprint:
    bp = Blueprint("mobile_notifications", __name__)
    scope = ROUTE_SCOPES["notifications.read"]

    @bp.get("/mobile/notifications")
    @require_mobile_auth(required_scope=scope)
    def list_notifications() -> Any:
        principal = g.mobile_principal
        limit = _parse_limit(request.args.get("limit"))
        raw_cursor = request.args.get("cursor")
        before = (
            decode_cursor(services, principal.user_id, raw_cursor)
            if raw_cursor is not None
            else None
        )
        try:
            rows = _store(services, principal.user_id).list_page(limit=limit + 1, before=before)
        except Exception as exc:
            revalidate_principal(services, principal, required_scope=scope)
            logger.warning("Mobile notification read failed (%s)", type(exc).__name__)
            raise MobileApiError(
                merr.BACKEND_UNAVAILABLE, "Notifications are unavailable.", 503, retryable=True
            ) from exc
        # Recheck live authority after the read and before any disclosure.
        revalidate_principal(services, principal, required_scope=scope)
        page = rows[:limit]
        next_cursor = (
            encode_cursor(services, principal.user_id, page[-1]) if len(rows) > limit else None
        )
        return _no_store(
            jsonify(
                {
                    "notifications": [project_notification(item) for item in page],
                    "next_cursor": next_cursor,
                }
            )
        )

    @bp.post("/mobile/notifications/read")
    @require_mobile_auth(required_scope=scope)
    def mark_read() -> Any:
        principal = g.mobile_principal
        body = parse_json_body()
        notification_id = body.get("notification_id")
        if set(body) != {"notification_id"} or not isinstance(notification_id, str):
            raise MobileApiError(merr.BAD_REQUEST, "notification_id is required.", 400)
        if not _NOTIFICATION_ID.fullmatch(notification_id):
            raise MobileApiError(merr.NOT_FOUND, "Notification not found.", 404)
        revalidate_principal(services, principal, required_scope=scope)
        try:
            read = _store(services, principal.user_id).mark_read(notification_id)
        except Exception as exc:
            revalidate_principal(services, principal, required_scope=scope)
            logger.warning("Mobile notification update failed (%s)", type(exc).__name__)
            raise MobileApiError(
                merr.BACKEND_UNAVAILABLE, "Notifications are unavailable.", 503, retryable=True
            ) from exc
        revalidate_principal(services, principal, required_scope=scope)
        if not read:
            raise MobileApiError(merr.NOT_FOUND, "Notification not found.", 404)
        return _no_store(jsonify({"notification_id": notification_id, "read": True}))

    return bp


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "build_notifications_blueprint",
    "decode_cursor",
    "encode_cursor",
    "notification_type",
    "project_notification",
]
