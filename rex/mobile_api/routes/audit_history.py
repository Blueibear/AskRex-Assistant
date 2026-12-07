"""Read-only summaries of the owner's audited Home command outcomes."""

from __future__ import annotations

import hashlib
import heapq
import logging
import re
from datetime import datetime
from typing import Any
from uuid import uuid4

from flask import Blueprint, g, jsonify, request
from itsdangerous import BadData, URLSafeSerializer

from rex.audit import AuditLogger, LogEntry
from rex.mobile_api import errors as merr
from rex.mobile_api.auth import require_mobile_auth, revalidate_principal
from rex.mobile_api.authorization import ROUTE_SCOPES
from rex.mobile_api.errors import MobileApiError
from rex.mobile_api.services import MobileApiServices
from rex.runtime_paths import user_data_dir

logger = logging.getLogger(__name__)
HISTORY_VERSION = "2026-11-24.audit.1"
_HOME_TOOL = "mobile_home_command"
_OUTCOMES = ("verified", "attempted_unverified", "failed", "denied")
_RISKS = ("low", "medium", "high", "critical")
_RECORD_ID = re.compile(r"[a-f0-9]{32}")
_MAX_PAGE = 20
_MAX_TAIL_BYTES = 1024 * 1024


def record_home_outcome(owner: str, status: object, risk: str, timestamp: datetime) -> None:
    """Record the canonical result without entity, request, or response data."""
    if status not in _OUTCOMES or risk not in _RISKS:
        return
    try:
        AuditLogger(log_dir=user_data_dir(owner) / "logs").log(
            LogEntry(
                timestamp=timestamp,
                action_id=uuid4().hex,
                tool=_HOME_TOOL,
                policy_decision="denied" if status == "denied" else "allowed",
                tool_result={"outcome": status, "risk": risk},
            )
        )
    except (OSError, ValueError):
        logger.warning("Could not record mobile Home command outcome")


def _position(entry: LogEntry) -> tuple[datetime, str]:
    return entry.timestamp, entry.action_id


def _cursor(serializer: URLSafeSerializer, raw: str) -> tuple[datetime, str]:
    try:
        if len(raw) > 256:
            raise ValueError
        timestamp, row_id = serializer.loads(raw)
        position = datetime.fromisoformat(timestamp)
        if position.utcoffset() is None or not _RECORD_ID.fullmatch(row_id):
            raise ValueError
        return position, row_id
    except (BadData, TypeError, ValueError) as exc:
        raise MobileApiError(merr.BAD_REQUEST, "The page cursor is invalid.", 400) from exc


def _project(entry: LogEntry) -> dict[str, str] | None:
    if (
        entry.tool != _HOME_TOOL
        or entry.timestamp.utcoffset() is None
        or not _RECORD_ID.fullmatch(entry.action_id)
    ):
        return None
    outcome = (entry.tool_result or {}).get("outcome")
    risk = (entry.tool_result or {}).get("risk")
    if (
        not isinstance(outcome, str)
        or outcome not in _OUTCOMES
        or not isinstance(risk, str)
        or risk not in _RISKS
    ):
        return None
    return {
        "id": entry.action_id,
        "timestamp": entry.timestamp.isoformat(),
        "kind": "home_command",
        "outcome": outcome,
        "risk": risk,
    }


def build_audit_history_blueprint(services: MobileApiServices) -> Blueprint:
    bp = Blueprint("mobile_audit_history", __name__)
    scope = ROUTE_SCOPES["audit.read"]

    @bp.get("/mobile/audit-log")
    @require_mobile_auth(required_scope=scope)
    def list_history() -> Any:
        principal = g.mobile_principal
        raw_limit = request.args.get("limit", str(_MAX_PAGE))
        if not (
            raw_limit.isascii()
            and raw_limit.isdecimal()
            and len(raw_limit) <= 2
            and 1 <= int(raw_limit) <= _MAX_PAGE
        ):
            raise MobileApiError(merr.BAD_REQUEST, "limit must be 1 to 20.", 400)
        limit = int(raw_limit)
        outcome = request.args.get("outcome")
        if outcome is not None and outcome not in _OUTCOMES:
            raise MobileApiError(merr.BAD_REQUEST, "The outcome filter is invalid.", 400)
        serializer = URLSafeSerializer(
            services.jwt_secret,
            salt=f"askrex-history-v1:{principal.user_id}:{principal.grant_id}:{outcome}",
            signer_kwargs={"digest_method": hashlib.sha256},
        )
        raw_cursor = request.args.get("cursor")
        after = _cursor(serializer, raw_cursor) if raw_cursor is not None else None
        try:
            store = AuditLogger(log_dir=user_data_dir(principal.user_id) / "logs", create_dir=False)
            rows = (
                (_position(entry), summary)
                for entry in store.iter_entries(strict_io=True, tail_bytes=_MAX_TAIL_BYTES)
                if (summary := _project(entry)) is not None
                and (outcome is None or summary["outcome"] == outcome)
                and (after is None or _position(entry) < after)
            )
            page = heapq.nlargest(limit + 1, rows, key=lambda row: row[0])
        except (OSError, ValueError) as exc:
            logger.warning("Mobile Command History read failed (%s)", type(exc).__name__)
            revalidate_principal(services, principal, required_scope=scope)
            raise MobileApiError(
                merr.BACKEND_UNAVAILABLE, "Command History is unavailable.", 503, retryable=True
            ) from exc

        next_cursor = None
        if len(page) > limit:
            timestamp, row_id = page[limit - 1][0]
            next_cursor = serializer.dumps([timestamp.isoformat(), row_id])
        revalidate_principal(services, principal, required_scope=scope)
        response = jsonify(
            history_version=HISTORY_VERSION,
            entries=[summary for _, summary in page[:limit]],
            next_cursor=next_cursor,
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Authorization"
        return response

    return bp
