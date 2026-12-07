"""Read-only mobile projection of the canonical one-off reminder store."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any

from flask import Blueprint, g, jsonify, request
from itsdangerous import BadData, URLSafeSerializer

from rex.mobile_api import errors as merr
from rex.mobile_api.auth import require_mobile_auth, revalidate_principal
from rex.mobile_api.authorization import ROUTE_SCOPES
from rex.mobile_api.errors import MobileApiError
from rex.mobile_api.services import MobileApiServices
from rex.reminder_service import Reminder, ReminderService

logger = logging.getLogger(__name__)

_PAGE_LIMIT = 50
_DEFAULT_LIMIT = 20
_CURSOR_LIMIT = 256


def _position(reminder: Reminder) -> tuple[datetime, str]:
    digest = hashlib.sha256(reminder.reminder_id.encode("utf-8", "surrogatepass")).hexdigest()
    return reminder.remind_at, digest


def _read_cursor(serializer: URLSafeSerializer, raw: str) -> tuple[datetime, str]:
    try:
        if len(raw) > _CURSOR_LIMIT:
            raise ValueError
        timestamp, digest = serializer.loads(raw)
        position = datetime.fromisoformat(timestamp)
        if position.tzinfo is None or not isinstance(digest, str) or len(digest) != 64:
            raise ValueError
        return position, digest
    except (BadData, TypeError, ValueError) as exc:
        raise MobileApiError(merr.BAD_REQUEST, "The page cursor is invalid.", 400) from exc


def build_reminders_blueprint(services: MobileApiServices) -> Blueprint:
    bp = Blueprint("mobile_reminders", __name__)
    scope = ROUTE_SCOPES["tasks.read"]

    @bp.get("/mobile/reminders")
    @require_mobile_auth(required_scope=scope)
    def list_reminders() -> Any:
        principal = g.mobile_principal
        raw_limit = request.args.get("limit", str(_DEFAULT_LIMIT))
        if not (
            raw_limit.isascii()
            and raw_limit.isdecimal()
            and len(raw_limit) <= 2
            and 1 <= int(raw_limit) <= _PAGE_LIMIT
        ):
            raise MobileApiError(merr.BAD_REQUEST, "limit must be 1 to 50.", 400)
        limit = int(raw_limit)
        serializer = URLSafeSerializer(
            services.jwt_secret,
            salt=f"askrex-reminders-cursor-v1:{principal.user_id}",
            signer_kwargs={"digest_method": hashlib.sha256},
        )
        raw_cursor = request.args.get("cursor")
        after = _read_cursor(serializer, raw_cursor) if raw_cursor is not None else None
        try:
            reminders = ReminderService(services.reminders_path).list_reminders(principal.user_id)
        except (OSError, ValueError) as exc:
            revalidate_principal(services, principal, required_scope=scope)
            logger.warning("Mobile reminder read failed (%s)", type(exc).__name__)
            raise MobileApiError(
                merr.BACKEND_UNAVAILABLE, "Reminders are unavailable.", 503, retryable=True
            ) from exc

        ordered = sorted(((_position(item), item) for item in reminders), key=lambda row: row[0])
        page = [(key, item) for key, item in ordered if after is None or key > after][: limit + 1]
        next_cursor = None
        if len(page) > limit:
            timestamp, digest = page[limit - 1][0]
            next_cursor = serializer.dumps([timestamp.isoformat(), digest])
        revalidate_principal(services, principal, required_scope=scope)
        response = jsonify(
            reminders=[
                {
                    "id": item.reminder_id,
                    "title": item.title,
                    "due_at": item.remind_at.isoformat().replace("+00:00", "Z"),
                    "status": item.status,
                }
                for _, item in page[:limit]
            ],
            next_cursor=next_cursor,
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Authorization"
        return response

    return bp
