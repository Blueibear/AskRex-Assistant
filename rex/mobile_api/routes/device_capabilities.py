"""Phone side of Core-to-iPhone device capability requests.

GET  /mobile/device-capabilities/requests                      pending requests for this device grant
POST /mobile/device-capabilities/requests/<request_id>/result  the one result for a request

Both need a paired device whose current grant holds ``device.capabilities``. The phone
still applies its own support, iOS permission, owner prompt and per-skill grant.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from typing import Any

from flask import Blueprint, g, jsonify, request

from rex.mobile_api import errors as merr
from rex.mobile_api.auth import MobilePrincipal, require_mobile_auth, revalidate_principal
from rex.mobile_api.authorization import (
    ROUTE_SCOPES,
    GrantAuthorizationError,
    resolve_session_grant,
)
from rex.mobile_api.device_capabilities import (
    MAX_RESULT_BYTES,
    DeviceBinding,
    DeviceCapabilityError,
    pending_for_device,
    submit_result,
)
from rex.mobile_api.errors import MobileApiError
from rex.mobile_api.services import MobileApiServices

logger = logging.getLogger(__name__)
_MAX_BODY = MAX_RESULT_BYTES + 1_024


def _binding(principal: MobilePrincipal) -> DeviceBinding:
    if not (principal.paired_device_id and principal.grant_id and principal.desktop_id):
        raise MobileApiError(merr.FORBIDDEN, "A paired device is required.", 403)
    return DeviceBinding(
        user_id=principal.user_id,
        device_id=principal.paired_device_id,
        grant_id=principal.grant_id,
        desktop_id=principal.desktop_id,
    )


def _no_store(response: Any) -> Any:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Authorization"
    return response


def build_device_capabilities_blueprint(services: MobileApiServices) -> Blueprint:
    bp = Blueprint("mobile_device_capabilities", __name__)
    scope = ROUTE_SCOPES["device.capabilities"]

    @bp.get("/mobile/device-capabilities/requests")
    @require_mobile_auth(required_scope=scope, require_paired=True)
    def list_requests() -> Any:
        principal = g.mobile_principal
        try:
            pending = pending_for_device(
                services.db_path, _binding(principal), clock=services.clock
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            revalidate_principal(services, principal, required_scope=scope)
            logger.warning("Device capability request read failed (%s)", type(exc).__name__)
            raise MobileApiError(
                merr.BACKEND_UNAVAILABLE, "Device requests are unavailable.", 503, retryable=True
            ) from exc
        # A grant revoked during the read returns nothing from it.
        revalidate_principal(services, principal, required_scope=scope)
        return _no_store(jsonify(requests=pending))

    @bp.post("/mobile/device-capabilities/requests/<request_id>/result")
    @require_mobile_auth(required_scope=scope, require_paired=True)
    def post_result(request_id: str) -> Any:
        principal = g.mobile_principal
        request.max_content_length = _MAX_BODY
        if (request.content_length or 0) > _MAX_BODY:
            raise MobileApiError(merr.PAYLOAD_TOO_LARGE, "The result is too large.", 413)
        try:
            body = request.get_json(silent=True)
        except RecursionError as exc:
            raise MobileApiError(merr.BAD_REQUEST, "The result is invalid.", 400) from exc
        if not isinstance(body, dict) or set(body) - {"status", "value"} or "status" not in body:
            raise MobileApiError(merr.BAD_REQUEST, "Send a status and an optional value.", 400)
        if "value" in body and body["status"] != "ok":
            raise MobileApiError(merr.BAD_REQUEST, "Only a successful result carries a value.", 400)
        # Recheck the live grant immediately before recording private data.
        revalidate_principal(services, principal, required_scope=scope)

        def authorize(conn: sqlite3.Connection, now: datetime) -> None:
            store = services.session_store
            session = store.get_session(principal.session_id, connection=conn)
            if (
                session is None
                or session["user_id"] != principal.user_id
                or not store.session_is_active(session, now)
            ):
                raise MobileApiError(merr.AUTH_SESSION_REVOKED, "Session is no longer valid.", 401)
            try:
                grant = resolve_session_grant(conn, session, now=now)
            except GrantAuthorizationError as exc:
                raise MobileApiError(
                    merr.AUTH_SESSION_REVOKED, "Session is no longer valid.", 401
                ) from exc
            if grant is None or (grant.grant_id, grant.version) != (
                principal.grant_id,
                principal.grant_version,
            ):
                raise MobileApiError(merr.AUTH_SESSION_REVOKED, "Session is no longer valid.", 401)

        try:
            submit_result(
                services.db_path,
                _binding(principal),
                request_id,
                status=body["status"],
                value=body.get("value"),
                clock=services.clock,
                authorize=authorize,
            )
        except DeviceCapabilityError as exc:
            if exc.code == "device_unavailable":
                revalidate_principal(services, principal, required_scope=scope)
                raise MobileApiError(
                    merr.FORBIDDEN, "Device requests are unavailable for this grant.", 403
                ) from exc
            if exc.code == "not_found":
                raise MobileApiError(merr.NOT_FOUND, "Request not found.", 404) from exc
            if exc.code == "conflict":
                raise MobileApiError(
                    merr.IDEMPOTENCY_CONFLICT, "A result was already recorded.", 409
                ) from exc
            if exc.code == "too_large":
                raise MobileApiError(
                    merr.PAYLOAD_TOO_LARGE, "The result is too large.", 413
                ) from exc
            raise MobileApiError(merr.BAD_REQUEST, "The result is invalid.", 400) from exc
        except (OSError, ValueError, sqlite3.Error) as exc:
            revalidate_principal(services, principal, required_scope=scope)
            logger.warning("Device capability result write failed (%s)", type(exc).__name__)
            raise MobileApiError(
                merr.BACKEND_UNAVAILABLE, "The result could not be saved.", 503, retryable=True
            ) from exc
        return _no_store(jsonify(request_id=request_id, state="completed"))

    return bp
