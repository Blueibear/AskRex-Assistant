"""Owner-scoped notification inbox bridge for the Electron desktop.

Reads one JSON command from stdin and writes one JSON response to stdout.
Every command reads or writes only the canonical ``NotificationStore`` rows
owned by the authenticated desktop session user. The Electron main process
supplies that user with ``data_scope: "private"``; there is no fallback to a
session file, configured profile or ``default`` user. Missing or invalid
identity fails closed.

Commands:
  {"command": "list", "user": "<id>", "data_scope": "private", "limit"?: 1..200}
    -> {"ok": true, "notifications": [...], "has_more": bool}   newest first
  {"command": "unread_count", "user": "<id>", "data_scope": "private"}
    -> {"ok": true, "count": <int>}
  {"command": "mark_read", "user": "<id>", "data_scope": "private", "id": "<id>"}
    -> {"ok": true, "notification": {...}}   after store readback
    -> {"ok": false, "code": "not_found", ...} for absent or another owner's ID
  {"command": "mark_read_many", "user": "<id>", "data_scope": "private", "ids": [...]}
    -> {"ok": true, "notifications": [...], "unconfirmed": <int>}
       1..200 distinct IDs in one process; only read-back records are returned,
       and absent, foreign or malformed IDs count as unconfirmed

Errors never include exception text, paths, tracebacks or notification
content. Records carry no action URLs: no notification action protocol exists,
so the desktop must not offer navigation or actions the backend cannot verify.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 200
_NOTIFICATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_UNAVAILABLE = "Notifications are unavailable."
_NO_USER = "Notifications require the authenticated AskRex user."

logger = logging.getLogger(__name__)


def _timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.utcoffset() is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def project(notification: Any) -> dict[str, Any]:
    """Return the desktop inbox fields for one canonical notification."""
    item: dict[str, Any] = {
        "id": notification.id,
        "title": notification.title,
        "body": notification.body,
        "source": notification.source,
        "priority": notification.priority,
        "channel": notification.channel,
        "digest_eligible": bool(notification.digest_eligible),
        "quiet_hours_exempt": bool(notification.quiet_hours_exempt),
        "created_at": _timestamp(notification.created_at),
    }
    for field in ("delivered_at", "read_at", "escalation_due_at"):
        value = _timestamp(getattr(notification, field))
        if value is not None:
            item[field] = value
    return item


def _owner(payload: dict[str, Any]) -> str | None:
    from rex.identity import validate_user_id

    if payload.get("data_scope") != "private":
        return None
    user = payload.get("user")
    if not isinstance(user, str) or not user:
        return None
    try:
        return validate_user_id(user)
    except ValueError:
        return None


def _limit(raw: object) -> int | None:
    if raw is None:
        return DEFAULT_PAGE_SIZE
    if type(raw) is not int or not 1 <= raw <= MAX_PAGE_SIZE:
        return None
    return raw


def handle(payload: dict[str, Any], store_factory: Any = None) -> dict[str, Any]:
    """Run one bridge command and return its response dictionary."""
    command = payload.get("command")
    if command not in ("list", "unread_count", "mark_read", "mark_read_many"):
        return {"ok": False, "code": "bad_request", "error": "Unknown notification command."}
    owner = _owner(payload)
    if owner is None:
        return {"ok": False, "code": "identity_required", "error": _NO_USER}
    if store_factory is None:
        from rex.notifications.models import NotificationStore

        store_factory = NotificationStore
    try:
        if command == "list":
            limit = _limit(payload.get("limit"))
            if limit is None:
                return {"ok": False, "code": "bad_request", "error": "limit must be 1 to 200."}
            rows = store_factory(owner_user_id=owner).list_page(limit=limit + 1)
            page = rows[:limit]
            return {
                "ok": True,
                "notifications": [project(item) for item in page],
                "has_more": len(rows) > limit,
            }
        if command == "unread_count":
            return {"ok": True, "count": len(store_factory(owner_user_id=owner).get_unread())}
        if command == "mark_read_many":
            ids = payload.get("ids")
            if (
                not isinstance(ids, list)
                or not 1 <= len(ids) <= MAX_PAGE_SIZE
                or len(set(map(repr, ids))) != len(ids)
            ):
                return {"ok": False, "code": "bad_request", "error": "ids must list 1 to 200 IDs."}
            store = store_factory(owner_user_id=owner)
            confirmed = []
            for notification_id in ids:
                if not isinstance(notification_id, str) or not _NOTIFICATION_ID.fullmatch(
                    notification_id
                ):
                    continue
                if store.mark_read(notification_id):
                    stored = store.get(notification_id)
                    if stored is not None and stored.read_at is not None:
                        confirmed.append(project(stored))
            return {
                "ok": True,
                "notifications": confirmed,
                "unconfirmed": len(ids) - len(confirmed),
            }
        notification_id = payload.get("id")
        if not isinstance(notification_id, str) or not _NOTIFICATION_ID.fullmatch(notification_id):
            return {"ok": False, "code": "not_found", "error": "Notification not found."}
        store = store_factory(owner_user_id=owner)
        if not store.mark_read(notification_id):
            return {"ok": False, "code": "not_found", "error": "Notification not found."}
        stored = store.get(notification_id)
        if stored is None or stored.read_at is None:
            return {"ok": False, "code": "unavailable", "error": _UNAVAILABLE}
        return {"ok": True, "notification": project(stored)}
    except Exception as exc:  # noqa: BLE001 - report a content-free category only
        logger.warning("Desktop notification request failed (%s)", type(exc).__name__)
        return {"ok": False, "code": "unavailable", "error": _UNAVAILABLE}


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        print(json.dumps({"ok": False, "code": "bad_request", "error": "Bad input."}), flush=True)
        sys.exit(1)
    print(json.dumps(handle(payload)), flush=True)


if __name__ == "__main__":
    main()
