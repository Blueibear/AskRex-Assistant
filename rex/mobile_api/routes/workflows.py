"""Paired read-only summaries of private workflow drafts."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

from flask import Blueprint, g, jsonify, request
from itsdangerous import BadData, URLSafeSerializer

from rex.mobile_api import errors as merr
from rex.mobile_api.auth import require_mobile_auth, revalidate_principal
from rex.mobile_api.authorization import ROUTE_SCOPES
from rex.mobile_api.errors import MobileApiError
from rex.mobile_api.services import MobileApiServices
from rex.workflow import Workflow

logger = logging.getLogger(__name__)


def build_workflows_blueprint(services: MobileApiServices) -> Blueprint:
    bp = Blueprint("mobile_workflows", __name__)
    scope = ROUTE_SCOPES["workflows.read"]

    @bp.get("/mobile/workflows")
    @require_mobile_auth(required_scope=scope)
    def list_workflow_drafts() -> Any:
        principal = g.mobile_principal
        raw_limit = request.args.get("limit", "20")
        if not re.fullmatch(r"[0-9]{1,2}", raw_limit) or not 1 <= int(raw_limit) <= 50:
            raise MobileApiError(merr.BAD_REQUEST, "limit must be 1 to 50.", 400)
        limit = int(raw_limit)
        serializer = URLSafeSerializer(
            services.jwt_secret,
            salt=f"askrex-workflow-drafts-v1:{principal.user_id}:{principal.grant_id}",
            signer_kwargs={"digest_method": hashlib.sha256},
        )
        after = ""
        cursor = request.args.get("cursor")
        if cursor is not None:
            try:
                if len(cursor) > 256:
                    raise ValueError
                after = serializer.loads(cursor)
                if not isinstance(after, str) or not re.fullmatch(r"wf_[0-9a-f]{12}", after):
                    raise ValueError
            except (BadData, ValueError) as exc:
                raise MobileApiError(merr.BAD_REQUEST, "The page cursor is invalid.", 400) from exc

        try:
            drafts = Workflow.list_owned_drafts(
                actor_user_id=principal.user_id, after=after, limit=limit + 1
            )
        except (OSError, RuntimeError, ValueError) as exc:
            revalidate_principal(services, principal, required_scope=scope)
            logger.warning("Mobile workflow drafts are unavailable (%s)", type(exc).__name__)
            raise MobileApiError(
                merr.BACKEND_UNAVAILABLE, "Workflow drafts are unavailable.", 503, retryable=True
            ) from exc
        revalidate_principal(services, principal, required_scope=scope)
        response = jsonify(
            workflows=[
                {"id": draft.workflow_id, "title": draft.title[:256], "status": "draft"}
                for draft in drafts[:limit]
            ],
            next_cursor=(
                serializer.dumps(drafts[limit - 1].workflow_id) if len(drafts) > limit else None
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Authorization"
        return response

    return bp
