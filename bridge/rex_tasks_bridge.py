"""Rex tasks bridge for Electron GUI.

Reads a JSON command from stdin and writes a JSON response to stdout.

Commands:
  {"command": "list"}
    -> {"ok": true, "tasks": [...]}

  {"command": "save", "task": {id?, name, prompt, schedule, active}}
    -> {"ok": true, "task": {...}}

  {"command": "delete", "id": "<task_id>"}
    -> {"ok": true}

  {"command": "set_enabled", "id": "<task_id>", "enabled": bool}
    -> {"ok": true, "task": {...}}

  {"command": "save_workflow_draft", "title": "...", "planned_step": "..."}
    -> {"ok": true} after private draft readback

  {"command": "save_light_power_draft", "title": "...", "entity_id": "...", "power": "on"}
    -> {"ok": true, "preview": {...}} after private draft readback

  {"command": "request_workflow_review", "workflow_id": "...", "step_id": "...", "digest": "..."}
    -> {"ok": true} after private pending review readback

Task format (GUI):
  {id, name, prompt, schedule, nextRun, status: "active"|"paused"|"error"}

The bridge stores the GUI schedule string and prompt in job.metadata so they
survive round-trips through the scheduler.
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from rex.bridge_utils import bridge_error_response, bridge_safe_error_response
from rex.scheduler import SchedulerStorageError

if TYPE_CHECKING:
    from rex.runtime.turn import TurnContext
    from rex.workflow import Workflow, WorkflowStep


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _schedule_to_interval(gui_schedule: str) -> int:
    """Convert a GUI schedule string to an interval in seconds."""
    s = gui_schedule.strip().lower()
    if s == "every hour":
        return 3600
    if s.startswith("every day at"):
        return 86400
    if s.startswith("every ") and " at " in s:
        # weekly
        return 604800
    # Custom cron or unrecognised — default to hourly
    return 3600


def _next_run_display(next_run: datetime | None) -> str:
    """Format a next_run datetime as a short human-readable string."""
    if next_run is None:
        return "Pending"
    try:
        # Make next_run tz-aware if needed
        if next_run.tzinfo is None:
            next_run = next_run.replace(tzinfo=UTC)
        diff = (next_run - _utc_now()).total_seconds()
        if diff < 0:
            return "Overdue"
        if diff < 60:
            return f"In {int(diff)}s"
        if diff < 3600:
            mins = int(diff // 60)
            return f"In {mins} min"
        if diff < 86400:
            hrs = int(diff // 3600)
            return f"In {hrs} hr{'s' if hrs != 1 else ''}"
        days = int(diff // 86400)
        return f"In {days} day{'s' if days != 1 else ''}"
    except Exception:
        return "Pending"


def _job_to_task(job: Any, *, enabled: bool | None = None) -> dict[str, Any]:
    """Convert a ScheduledJob to the GUI Task dict format."""
    meta: dict[str, Any] = getattr(job, "metadata", None) or {}
    light_schedule = getattr(job, "scheduled_light", None) is not None
    monitor = job.agent_monitor
    daily = job.daily_monitor_schedule if monitor is not None else None
    gui_schedule = meta.get("gui_schedule") or (
        "Every hour"
        if (light_schedule or monitor is not None) and job.interval_seconds == 3600
        else job.schedule
    )
    if daily is not None:
        gui_schedule = daily.label
    prompt = meta.get("prompt") or ""
    if enabled is None:
        enabled = getattr(job, "enabled", True)
    status = "active" if enabled else "paused"
    next_run_str = (
        ""
        if (light_schedule or monitor is not None) and not enabled
        else _next_run_display(getattr(job, "next_run", None))
    )
    return {
        "id": job.job_id,
        **({"agentMonitor": True} if monitor is not None else {}),
        **({"reviewedLight": True} if light_schedule else {}),
        "name": job.name,
        "prompt": prompt,
        "schedule": gui_schedule,
        "nextRun": next_run_str,
        "status": status,
        "lastInterruptedAt": (
            job.last_interrupted_at.isoformat() if job.last_interrupted_at else None
        ),
    }


def _handle_list(user_id: str) -> dict[str, Any]:
    from rex.proactivity.scheduled_monitor import owner_monitor_is_available
    from rex.scheduler import get_scheduler, task_schedule_statuses

    scheduler = get_scheduler()
    jobs = scheduler.list_jobs()
    tasks = []
    for job, enabled in task_schedule_statuses(user_id, jobs, now=scheduler.monitor_clock()):
        task = _job_to_task(job, enabled=enabled)
        if (
            enabled
            and job.agent_monitor is not None
            and not owner_monitor_is_available(job.agent_monitor)
        ):
            task.update(monitorBlocked=True, nextRun="")
        tasks.append(task)
    unowned = sum(1 for job in jobs if job.owner_user_id is None)
    return {"ok": True, "tasks": tasks, "legacy_unowned_count": unowned}


def _handle_save(user_id: str, task: dict[str, Any]) -> dict[str, Any]:
    from rex.scheduler import get_scheduler

    scheduler = get_scheduler()

    task_id = str(task.get("id") or uuid.uuid4())
    name = str(task.get("name") or "").strip() or "Unnamed Task"
    prompt = str(task.get("prompt") or "")
    gui_schedule = str(task.get("schedule") or "Every hour")
    active = bool(task.get("active", True))

    interval = _schedule_to_interval(gui_schedule)
    internal_schedule = f"interval:{interval}"
    metadata: dict[str, Any] = {
        "gui_schedule": gui_schedule,
        "prompt": prompt,
        "owner_user_id": user_id,
        "data_scope": "private",
    }

    with scheduler.store_transaction():
        existing = scheduler.get_job(task_id)
        if existing is not None:
            if existing.owner_user_id != user_id:
                return {"ok": False, "error": f"Task {task_id!r} not found"}
            updated = scheduler.update_job(
                task_id,
                name=name,
                schedule=internal_schedule,
                enabled=active,
                metadata=metadata,
            )
            if updated is None:
                return {"ok": False, "error": "Failed to update task"}
            return {"ok": True, "task": _job_to_task(updated)}

        job = scheduler.add_job(
            job_id=task_id,
            name=name,
            schedule=internal_schedule,
            enabled=active,
            metadata=metadata,
        )
    return {"ok": True, "task": _job_to_task(job)}


def _handle_delete(user_id: str, task_id: str) -> dict[str, Any]:
    from rex.scheduler import get_scheduler

    scheduler = get_scheduler()
    with scheduler.store_transaction():
        existing = scheduler.get_job(task_id)
        if existing is None or existing.owner_user_id != user_id:
            return {"ok": False, "error": f"Task {task_id!r} not found"}
        existed = scheduler.remove_job(task_id)
    if not existed:
        return {"ok": False, "error": f"Task {task_id!r} not found"}
    return {"ok": True}


def _handle_set_enabled(user_id: str, task_id: str, enabled: bool) -> dict[str, Any]:
    from rex.scheduler import get_scheduler

    scheduler = get_scheduler()
    with scheduler.store_transaction():
        existing = scheduler.get_job(task_id)
        if existing is None or existing.owner_user_id != user_id:
            return {"ok": False, "error": f"Task {task_id!r} not found"}
        updated = scheduler.update_job(task_id, enabled=enabled)
    if updated is None:
        return {"ok": False, "error": f"Task {task_id!r} not found"}
    return {"ok": True, "task": _job_to_task(updated)}


def _handle_history(user_id: str, task_id: str) -> dict[str, Any]:
    """Return persisted task runs when available; never synthesize successes."""
    from rex.scheduler import get_scheduler

    existing = get_scheduler().get_job(task_id)
    if existing is None or existing.owner_user_id != user_id:
        return {"ok": False, "error": f"Task {task_id!r} not found"}
    metadata = getattr(existing, "metadata", None) or {}
    runs = metadata.get("run_history")
    return {"ok": True, "runs": runs if isinstance(runs, list) else []}


def _handle_save_workflow_draft(
    user_id: str, title: object, planned_step: object
) -> dict[str, Any]:
    from rex.workflow import WorkflowStep

    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > 256
        or not isinstance(planned_step, str)
        or not planned_step.strip()
        or len(planned_step) > 2000
    ):
        return {"ok": False, "error": "Enter a draft title and a planned step."}

    _save_workflow_step(user_id, title.strip(), WorkflowStep(description=planned_step.strip()))
    return {"ok": True}


def _workflow_turn(user_id: str) -> TurnContext:
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource

    return TurnContext.create(
        source=TurnSource.ELECTRON,
        scope=TurnScope.USER,
        user_id=user_id,
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("desktop:workflow-draft", "owner"),
    )


def _save_workflow_step(user_id: str, title: str, step: WorkflowStep) -> Workflow:
    from rex.runtime.turn_engine import TurnEngine
    from rex.workflow import Workflow

    context = _workflow_turn(user_id)
    plan = Workflow(title=title, steps=[step])
    draft = TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))
    saved = Workflow.load_owned_draft(draft.workflow_id, actor_user_id=user_id)
    if saved != draft:
        raise ValueError("Private draft readback did not match")
    return draft


def _handle_save_light_power_draft(
    user_id: str, title: object, entity_id: object, power: object
) -> dict[str, Any]:
    from rex.planner import Planner

    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > 256
        or not isinstance(entity_id, str)
        or not isinstance(power, str)
    ):
        return {"ok": False}
    step = Planner.light_power_draft_step(entity_id, power)
    draft = _save_workflow_step(user_id, title.strip(), step)
    saved_step = draft.steps[0]
    return {
        "ok": True,
        "preview": {
            "workflowId": draft.workflow_id,
            "stepId": saved_step.step_id,
            "digest": saved_step.approval_digest(),
            "title": draft.title,
            "description": saved_step.description,
        },
    }


def _handle_request_workflow_review(
    user_id: str, workflow_id: object, step_id: object, digest: object
) -> dict[str, Any]:
    from rex.runtime.turn_engine import TurnEngine
    from rex.workflow import Workflow

    if not (
        isinstance(workflow_id, str)
        and len(workflow_id) <= 128
        and isinstance(step_id, str)
        and len(step_id) <= 128
        and isinstance(digest, str)
        and len(digest) == 64
    ):
        return {"ok": False}
    context = _workflow_turn(user_id)
    review = TurnEngine().execute(
        context,
        lambda _: Workflow.request_owned_step_review(
            workflow_id, step_id, context, expected_digest=digest
        ),
    )
    return {
        "ok": Workflow.load_owned_step_review(review.approval_id, actor_user_id=user_id) == review
    }


def _handle_list_workflow_reviews(
    user_id: str, after: object, *, approved: bool = False
) -> dict[str, Any]:
    from rex.workflow import Workflow

    if not isinstance(after, str) or (after and not re.fullmatch(r"apr_[0-9a-f]{32}", after)):
        return {"ok": False}
    page_size = 20
    reviews = Workflow.list_owned_step_reviews(
        actor_user_id=user_id,
        after=after,
        limit=page_size + 1,
        status="approved" if approved else "pending",
    )
    return {
        "ok": True,
        "reviews": [
            {
                "approvalId": review.approval_id,
                "digest": review.step_digest,
                "title": draft.title,
                "description": review.step_description,
            }
            for review, draft in reviews[:page_size]
        ],
        "next": reviews[page_size - 1][0].approval_id if len(reviews) > page_size else None,
    }


def _handle_workflow_review(
    user_id: str, command: str, approval_id: object, digest: object, decision: object
) -> dict[str, Any]:
    from rex.planner import Planner
    from rex.runtime.turn_engine import TurnEngine
    from rex.workflow import Workflow

    if (
        not isinstance(approval_id, str)
        or not re.fullmatch(r"apr_[0-9a-f]{32}", approval_id)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        return {"ok": False}
    pending = Workflow.load_owned_step_review(
        approval_id,
        actor_user_id=user_id,
        status="approved" if command == "get_approved_light_review" else "pending",
    )
    if pending is None or pending.step_digest != digest or pending.step_description is None:
        return {"ok": False}
    # Confirm only the exact typed action represented by the desktop preview.
    action = re.fullmatch(r"Turn (on|off) (light\.[a-z0-9_]{1,122})", pending.step_description)
    draft = Workflow.load_owned_draft(pending.workflow_id, actor_user_id=user_id)
    step = draft.current_step() if draft is not None else None
    if (
        action is None
        or draft is None
        or len(draft.steps) != 1
        or step is None
        or step.step_id != pending.step_id
        or step.tool_call is None
        or not step.requires_approval
        or step.approval_digest() != digest
    ):
        return {"ok": False}
    expected = Planner.light_power_draft_step(action[2], action[1])
    assert expected.tool_call is not None
    expected.tool_call.created_at = step.tool_call.created_at
    if expected.approval_digest() != digest:
        return {"ok": False}
    if command == "get_approved_light_review":
        from rex.ha.configured import HAConnection

        connection = HAConnection.read_current()
        if connection is None:
            return {"ok": False}
        return {
            "ok": True,
            "description": pending.step_description,
            "connection_digest": connection.digest(),
        }
    if command == "get_workflow_review":
        return {"ok": True, "description": pending.step_description}
    if decision != "approved" and decision != "denied":
        return {"ok": False}
    context = _workflow_turn(user_id)
    saved = TurnEngine().execute(
        context,
        lambda _: Workflow.record_owned_step_review_decision(
            approval_id, context, expected_digest=digest, decision=decision
        ),
    )
    return {"ok": True, "decision": saved.status}


_PRIVATE_REVIEW_COMMANDS = {
    "list_workflow_reviews",
    "list_approved_workflow_reviews",
    "get_workflow_review",
    "get_approved_light_review",
    "decide_workflow_review",
    "request_workflow_review",
}


def main() -> None:
    try:
        payload: dict[str, Any] = json.loads(sys.stdin.read())
        command = str(payload.get("action") or payload.get("command") or "")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"Bad input: {exc}"}), flush=True)
        sys.exit(1)

    try:
        from rex.identity import validate_user_id

        user_id = validate_user_id(str(payload.get("user") or ""))
        if payload.get("data_scope") != "private":
            raise PermissionError("Tasks require private Electron data scope")
        if command == "list":
            result = _handle_list(user_id)
        elif command == "save":
            result = _handle_save(user_id, dict(payload.get("task") or {}))
        elif command == "delete":
            result = _handle_delete(user_id, str(payload.get("id") or ""))
        elif command == "set_enabled":
            result = _handle_set_enabled(
                user_id,
                str(payload.get("id") or ""),
                bool(payload.get("enabled", True)),
            )
        elif command == "history":
            result = _handle_history(user_id, str(payload.get("id") or ""))
        elif command == "save_workflow_draft":
            result = _handle_save_workflow_draft(
                user_id, payload.get("title"), payload.get("planned_step")
            )
        elif command == "save_light_power_draft":
            result = _handle_save_light_power_draft(
                user_id, payload.get("title"), payload.get("entity_id"), payload.get("power")
            )
        elif command == "request_workflow_review":
            result = _handle_request_workflow_review(
                user_id, payload.get("workflow_id"), payload.get("step_id"), payload.get("digest")
            )
        elif command in {"list_workflow_reviews", "list_approved_workflow_reviews"}:
            result = _handle_list_workflow_reviews(
                user_id,
                payload.get("after", ""),
                approved=command == "list_approved_workflow_reviews",
            )
        elif command in {
            "get_workflow_review",
            "get_approved_light_review",
            "decide_workflow_review",
        }:
            result = _handle_workflow_review(
                user_id,
                command,
                payload.get("approval_id"),
                payload.get("digest"),
                payload.get("decision"),
            )
        else:
            result = {"ok": False, "error": f"Unknown command: {command!r}"}
    except Exception as exc:
        if command == "save_workflow_draft":
            result = bridge_safe_error_response(
                exc, default="Could not confirm that the draft was saved."
            )
        elif command in _PRIVATE_REVIEW_COMMANDS or command == "save_light_power_draft":
            result = bridge_safe_error_response(
                exc, default="Could not confirm the workflow request."
            )
        elif isinstance(exc, SchedulerStorageError):
            result = {"ok": False, "error": str(exc)}
        else:
            result = bridge_error_response(exc)

    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
