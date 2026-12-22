"""Resident, read-only agent admission from committed timer expiries."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import CancelledError
from datetime import datetime
from typing import TypeVar

from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import supports_agent_execution_policy
from rex.agents.run import (
    TIMER_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.agents.runtime import AgentRuntime
from rex.agents.store import (
    AgentDefinitionStore,
    AgentDraftConflictError,
    AgentStoreCorruptRecordError,
    definition_revision,
)
from rex.proactivity.unattended import TimerAgentApproval, UnattendedAuthority
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.scheduler import TIMER_AGENT_JOB_ID, ScheduledJob, ScheduledJobInterrupted, Scheduler
from rex.timekeeping.models import TimerRecord
from rex.timekeeping.runtime import get_timekeeping_service

logger = logging.getLogger(__name__)
T = TypeVar("T")
_SCHEDULE = "interval:60"


def committed_timer_occurrence(
    approval: TimerAgentApproval, timer: TimerRecord | None, now: datetime
) -> MonitorOccurrence | None:
    grant = approval.grant
    target = grant.timer_agent_target
    if (
        grant.source != TIMER_AGENT_SOURCE
        or target is None
        or timer is None
        or timer.user_id != grant.owner_user_id
        or timer.timer_id != target.timer_id
        or timer.schedule_revision != target.schedule_revision
        or timer.status != "fired"
        or timer.fired_deadline_at != target.deadline
        or timer.fired_at is None
        or not grant.created_at < target.deadline <= timer.fired_at <= now
        or not grant.active(now)
    ):
        return None
    return MonitorOccurrence(
        TIMER_AGENT_SOURCE, target.occurrence_key(grant.owner_user_id), target.deadline
    )


def install_resident_timer_monitor(
    scheduler: Scheduler,
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    runs: AgentRunStore,
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    read_workspace_revision: Callable[[str, str], str | None],
    is_stopping: Callable[[], bool],
) -> None:
    """Poll the named timer only under live, exact owner consent."""
    with scheduler.store_transaction():
        if scheduler.get_job(TIMER_AGENT_JOB_ID) is None:
            scheduler.add_job(
                job_id=TIMER_AGENT_JOB_ID,
                name="Resident timer expiry checks",
                schedule=_SCHEDULE,
                callback_name=TIMER_AGENT_JOB_ID,
            )

    def poll(job: ScheduledJob) -> None:
        def registration_current() -> bool:
            return (
                not is_stopping()
                and core_loop.is_running()
                and job.schedule == _SCHEDULE
                and scheduler.timer_poll_is_current(job)
            )

        if not registration_current():
            raise ScheduledJobInterrupted()
        for owner in authority.timer_agent_candidates():
            if not registration_current():
                raise ScheduledJobInterrupted()
            try:
                if poll_owner(owner, registration_current):
                    break
            except Exception as exc:
                logger.warning("Resident timer agent check failed (%s)", type(exc).__name__)
        if not registration_current():
            raise ScheduledJobInterrupted()

    def poll_owner(owner: str, registration_current: Callable[[], bool]) -> bool:
        approval = authority.timer_agent_approval(owner)
        if approval is None or (target := approval.grant.timer_agent_target) is None:
            return False
        if target.deadline > scheduler.monitor_clock() or not registration_current():
            return False
        workspace_scope = target.agent.workspace_scope
        workspace_revision = read_workspace_revision(owner, workspace_scope)
        if workspace_revision is None:
            return False

        def consent_is_current() -> bool:
            return (
                registration_current()
                and authority.timer_agent_approval(owner) == approval
                and registration_current()
            )

        def access_current() -> bool:
            return (
                consent_is_current()
                and read_workspace_revision(owner, workspace_scope) == workspace_revision
                and consent_is_current()
            )

        def require_access() -> None:
            if not access_current():
                raise PermissionError("Timer agent access changed")

        require_access()
        definition = definitions.get(
            owner, target.agent.agent_id, actor_user_id=owner, require_current_access=require_access
        )
        if (
            definition is None
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
            or definition.workspace_scope != target.agent.workspace_scope
            or definition_revision(definition) != target.agent.definition_digest
            or not supports_agent_execution_policy(definition)
        ):
            return False

        def read_occurrence() -> MonitorOccurrence | None:
            if not access_current():
                return None
            timers = get_timekeeping_service()
            try:
                definitions.require_current_definition(
                    definition, actor_user_id=owner, authorize=access_current
                )
                if not access_current():
                    return None
                timer = timers.get_timer(target.timer_id, owner)
                definitions.require_current_definition(
                    definition, actor_user_id=owner, authorize=access_current
                )
            except (AgentDraftConflictError, AgentStoreCorruptRecordError):
                return None
            if not access_current():
                return None
            return committed_timer_occurrence(approval, timer, scheduler.monitor_clock())

        occurrence = read_occurrence()

        def require_recovery_access() -> None:
            definitions.require_active_revision(
                target.agent.agent_id,
                actor_user_id=owner,
                workspace_scope=target.agent.workspace_scope,
                expected_revision=target.agent.definition_digest,
                authorize=access_current,
            )

        if occurrence is None:
            return False
        # A durable claim can outlive its holder. Recover this authorized
        # workspace first, while retaining the owner's one-shot occurrence.
        runtime.reconcile_interrupted(
            owner,
            workspace_scope=target.agent.workspace_scope,
            require_current=require_recovery_access,
        )
        if runs.has_timer_occurrence(
            occurrence, actor_user_id=owner, require_current=require_recovery_access
        ):
            return False
        if read_occurrence() != occurrence:
            return False
        context = TurnContext.create(
            user_id=owner,
            scope=TurnScope.USER,
            source=TurnSource.ASSISTANT,
            device_id=None,
            response_mode=ResponseMode.AUTOMATION,
            authorization=AuthorizationSnapshotRef("timer-agent-monitor", "live-owner-grant"),
            timeout_seconds=30,
        )
        work = runtime.invoke_timer_monitor(
            context,
            approval=approval,
            occurrence=occurrence,
            source_is_current=lambda: read_occurrence() == occurrence,
            expected_workspace_revision=workspace_revision,
        )
        try:
            future = asyncio.run_coroutine_threadsafe(work, core_loop)
        except RuntimeError:
            work.close()
            raise
        try:
            # Wait for settlement without raising a timeout reported by the worker.
            future.exception(timeout=35)
        except TimeoutError:
            context.cancellation.cancel("timer_monitor_timeout")
            future.cancel()
            return True
        except CancelledError:
            return True

        try:
            future.result()
        except TimeoutError:
            logger.warning("Resident timer agent worker timed out")
        except (AgentOccurrenceClaimed, PermissionError, TurnCancelledError, CancelledError):
            pass
        return True

    scheduler.register_callback(TIMER_AGENT_JOB_ID, poll)
