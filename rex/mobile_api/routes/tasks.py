"""Paired read-only summaries of private scheduled jobs and draft reviews."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, g, jsonify, request
from itsdangerous import BadData, URLSafeSerializer

from rex.mobile_api import errors as merr
from rex.mobile_api.auth import require_mobile_auth, revalidate_principal
from rex.mobile_api.authorization import ROUTE_SCOPES
from rex.mobile_api.errors import MobileApiError
from rex.mobile_api.services import MobileApiServices
from rex.scheduler import Scheduler, SchedulerStorageError, task_schedule_statuses
from rex.workflow import Workflow

logger = logging.getLogger(__name__)


def _utc_timestamp(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None


def build_tasks_blueprint(services: MobileApiServices) -> Blueprint:
    bp = Blueprint("mobile_tasks", __name__)

    @bp.get("/mobile/tasks")
    @require_mobile_auth
    def list_tasks() -> Any:
        task_type = request.args.get("type", "scheduled")
        if task_type not in {"scheduled", "waiting"}:
            raise MobileApiError(merr.BAD_REQUEST, "Unknown task list type.", 400)
        scopes = ("tasks.read", "approvals.read") if task_type == "waiting" else ("tasks.read",)
        return list_page(task_type, scopes, "tasks")

    @bp.get("/mobile/approvals")
    @require_mobile_auth
    def list_approvals() -> Any:
        return list_page("approvals", ("approvals.read",), "approvals")

    def list_page(page_kind: str, scopes: tuple[str, ...], row_key: str) -> Any:
        principal = g.mobile_principal
        scheduled = page_kind == "scheduled"

        def check_access() -> None:
            for scope in scopes:
                revalidate_principal(services, principal, required_scope=ROUTE_SCOPES[scope])

        check_access()
        raw_limit = request.args.get("limit", "20")
        if not (
            raw_limit.isascii()
            and raw_limit.isdecimal()
            and len(raw_limit) <= 2
            and 1 <= int(raw_limit) <= 50
        ):
            raise MobileApiError(merr.BAD_REQUEST, "limit must be 1 to 50.", 400)
        limit = int(raw_limit)
        purpose = "approvals" if page_kind == "approvals" else f"{page_kind}-tasks"
        serializer = URLSafeSerializer(
            services.jwt_secret,
            salt=f"askrex-{purpose}-v1:{principal.user_id}:{principal.grant_id}",
            signer_kwargs={"digest_method": hashlib.sha256},
        )
        after = ""
        cursor = request.args.get("cursor")
        if cursor is not None:
            try:
                if len(cursor) > 256:
                    raise ValueError
                after = serializer.loads(cursor)
                pattern = r"[0-9a-f]{64}" if scheduled else r"apr_[0-9a-f]{32}"
                if not isinstance(after, str) or not re.fullmatch(pattern, after):
                    raise ValueError
            except (BadData, ValueError) as exc:
                raise MobileApiError(merr.BAD_REQUEST, "The page cursor is invalid.", 400) from exc

        try:
            if scheduled:
                rows = _scheduled_page(services, principal.user_id, after, limit)
            else:
                reviews = Workflow.list_owned_step_reviews(
                    actor_user_id=principal.user_id, after=after, limit=limit + 1
                )
                rows = [
                    {
                        "id": review.approval_id,
                        "workflow_name": draft.title[:256],
                        "step": (review.step_description or "")[:256],
                        "waiting_since": _utc_timestamp(review.requested_at),
                    }
                    for review, draft in reviews
                ]
        except (OSError, SchedulerStorageError, ValueError) as exc:
            check_access()
            logger.warning("Mobile %s read failed (%s)", page_kind, type(exc).__name__)
            message = (
                "Scheduled tasks are unavailable."
                if scheduled
                else "Pending reviews are unavailable."
            )
            raise MobileApiError(merr.BACKEND_UNAVAILABLE, message, 503, retryable=True) from exc

        check_access()
        next_cursor = serializer.dumps(rows[limit - 1]["id"]) if len(rows) > limit else None
        response = jsonify({row_key: rows[:limit], "next_cursor": next_cursor})
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Authorization"
        return response

    return bp


def _scheduled_page(
    services: MobileApiServices, owner: str, after: str, limit: int
) -> list[dict[str, Any]]:
    jobs = Scheduler(services.scheduler_jobs_path).list_jobs()
    owned = {
        hashlib.sha256(job.job_id.encode("utf-8", "surrogatepass")).hexdigest(): job
        for job in jobs
        if job.owner_user_id == owner and job.metadata.get("data_scope") == "private"
    }
    keys = sorted(key for key in owned if key > after)[: limit + 1]
    statuses = task_schedule_statuses(owner, [owned[key] for key in keys])
    return [
        {
            "id": key,
            "name": job.name[:256],
            "enabled": enabled,
            "scheduled_at": _utc_timestamp(job.next_run) if enabled else None,
            "last_interrupted_at": _utc_timestamp(job.last_interrupted_at),
        }
        for key, (job, enabled) in zip(keys, statuses, strict=True)
    ]
