"""Public status and capabilities endpoints.

These may be unauthenticated but reveal only non-sensitive compatibility and
health data — no secrets, paths, account IDs, usernames, or tokens.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

from flask import Blueprint, Response, g, jsonify, request

from rex.mobile_api import errors as merr
from rex.mobile_api.auth import require_mobile_auth, revalidate_principal
from rex.mobile_api.capabilities import capabilities_payload, server_version
from rex.mobile_api.errors import MobileApiError
from rex.mobile_api.services import MobileApiServices

_DETAIL_MEDIA_TYPE = "application/vnd.askrex.status-detail+json"
_DETAIL_CONTRACT_VERSION = "1.0"
_DETAIL_ACCEPT = f"{_DETAIL_MEDIA_TYPE};version=1"
_DETAIL_SCOPE = "status.read"


def _accepts_status_detail_v1() -> bool:
    """Accept only the agreed private-status contract major version.

    An omitted Accept header is the sole compatibility default.  A client
    which names a media type must name this contract and major, so unknown
    majors fail closed rather than being interpreted as a compatible schema.
    """
    value = request.headers.get("Accept")
    if value is None or not value.strip():
        return True
    for candidate in value.split(","):
        parts = [part.strip() for part in candidate.split(";")]
        if parts[0].lower() != _DETAIL_MEDIA_TYPE:
            continue
        parameters = {
            key.strip().lower(): parameter.strip()
            for part in parts[1:]
            if "=" in part
            for key, parameter in [part.split("=", 1)]
        }
        if parameters.get("version", "").strip('"') == "1":
            return True
    return False


def _private_health(services: MobileApiServices) -> dict[str, Any]:
    """Return the deliberately redacted, completed gateway-health observation.

    Adapter reasons can contain configuration or host detail, so this route
    uses only the boolean observation.  A probe failure is not a health
    observation and is surfaced as the canonical 503 envelope instead.
    """
    try:
        available, _reason = services.chat_service.availability()
    except Exception as exc:
        raise MobileApiError(
            merr.BACKEND_UNAVAILABLE,
            "Detailed status is temporarily unavailable.",
            503,
            retryable=True,
        ) from exc
    if not isinstance(available, bool):
        raise MobileApiError(
            merr.BACKEND_UNAVAILABLE,
            "Detailed status is temporarily unavailable.",
            503,
            retryable=True,
        )
    checked_at = services.clock().astimezone(UTC).isoformat()
    return {
        "status": "ok" if available else "unavailable",
        "checked_at": checked_at,
        "retryable": False,
    }


def build_status_blueprint(services: MobileApiServices) -> Blueprint:
    """Build the ``/mobile/status`` and ``/mobile/capabilities`` blueprint."""
    bp = Blueprint("mobile_status", __name__, url_prefix="/mobile")

    @bp.get("/status")
    def status() -> Any:
        return jsonify(
            {
                "status": "ok",
                "api_version": services.config.api_version,
                "server_version": server_version(),
                "request_id": getattr(g, "request_id", None),
            }
        )

    @bp.get("/status/detail")
    @require_mobile_auth(required_scope=_DETAIL_SCOPE, require_paired=True)
    def status_detail() -> Response:
        """Return v1 detailed status only for a current, paired status grant."""
        if not _accepts_status_detail_v1():
            raise MobileApiError(
                merr.UNSUPPORTED_API_VERSION,
                "The requested detailed status contract is not supported.",
                406,
            )
        health = _private_health(services)
        revalidate_principal(services, g.mobile_principal, required_scope=_DETAIL_SCOPE)
        response = jsonify(
            {
                "contract_version": _DETAIL_CONTRACT_VERSION,
                "request_id": getattr(g, "request_id", None),
                "health": health,
            }
        )
        response.headers["Content-Type"] = _DETAIL_ACCEPT
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Authorization"
        return response

    @bp.get("/capabilities")
    def capabilities() -> Any:
        return jsonify(capabilities_payload(services.config, services))

    return bp


__all__ = ["build_status_blueprint"]
