"""Resident observation and private Agent Runtime admission for one reviewed file per owner."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections.abc import Callable
from concurrent.futures import CancelledError
from time import monotonic
from typing import TypeVar

from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import supports_agent_execution_policy
from rex.agents.run import AgentOccurrenceClaimed
from rex.agents.runtime import (
    AgentAdmissionDenied,
    AgentMonitorAdmissionCancelled,
    AgentMonitorGrantDenied,
    AgentRuntime,
)
from rex.agents.store import (
    AgentDefinitionStore,
    AgentDraftConflictError,
    AgentStoreCorruptRecordError,
    definition_revision,
)
from rex.proactivity.file_observation import (
    FILE_CHANGE_MAX_AGE,
    BoundedFileObserver,
    FileObservation,
)
from rex.proactivity.unattended import FileAgentApproval, UnattendedAuthority
from rex.proactivity.workspace_grant import ResidentWorkspaceGrant
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.scheduler import FILE_AGENT_JOB_ID, ScheduledJob, ScheduledJobInterrupted, Scheduler

_SCHEDULE = "interval:60"
_POLL_BUDGET_SECONDS = 8
logger = logging.getLogger(__name__)
T = TypeVar("T")


def install_resident_file_monitor(
    scheduler: Scheduler,
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    read_workspace_revision: Callable[[str, str], str | None],
    is_stopping: Callable[[], bool],
) -> None:
    """Connect only the protected, owner-approved source to the existing scheduler."""
    if os.name != "nt":
        return
    with scheduler.store_transaction():
        if scheduler.get_job(FILE_AGENT_JOB_ID) is None:
            scheduler.add_job(
                job_id=FILE_AGENT_JOB_ID,
                name="Resident private file checks",
                schedule=_SCHEDULE,
                callback_name=FILE_AGENT_JOB_ID,
            )
    observer = BoundedFileObserver()
    baselines: dict[str, FileObservation] = {}
    pending: dict[str, FileObservation] = {}
    last_owner = ""

    def poll(job: ScheduledJob) -> None:
        nonlocal last_owner
        generation = scheduler.file_poll_generation(job)
        deadline = monotonic() + _POLL_BUDGET_SECONDS

        def registration_current() -> bool:
            return (
                generation is not None
                and job.schedule == _SCHEDULE
                and not is_stopping()
                and core_loop.is_running()
                and scheduler.file_poll_generation(job) == generation
            )

        previous, retries = baselines.copy(), pending.copy()
        baselines.clear()
        pending.clear()
        if generation is None or not registration_current():
            raise ScheduledJobInterrupted()
        owners = sorted(
            authority.file_agent_candidates(), key=lambda owner: (owner <= last_owner, owner)
        )
        for owner in owners:
            if monotonic() >= deadline or not registration_current():
                break
            last_owner = owner
            try:
                poll_owner(
                    owner,
                    generation,
                    previous.get(owner),
                    retries.get(owner),
                    registration_current,
                    deadline,
                )
            except Exception as exc:
                logger.warning("Resident file agent check failed (%s)", type(exc).__name__)
        if not registration_current():
            baselines.clear()
            pending.clear()
            raise ScheduledJobInterrupted()

    def poll_owner(
        owner: str,
        generation: str,
        previous: FileObservation | None,
        retry: FileObservation | None,
        registration_current: Callable[[], bool],
        deadline: float,
    ) -> None:
        approval = authority.file_agent_approval(owner, is_current=registration_current)
        if approval is None:
            authority.expire_file_agent_consent(owner, is_current=registration_current)
            return
        source = approval.source
        target = source.target

        def grant_is_current() -> bool:
            return (
                registration_current()
                and authority.file_agent_approval_is_current(owner, approval)
                and registration_current()
            )

        if not grant_is_current():
            return
        revision = read_workspace_revision(owner, target.workspace_scope)
        if revision is None:
            return
        workspace = ResidentWorkspaceGrant(
            revision, lambda: read_workspace_revision(owner, target.workspace_scope)
        )

        def has_workspace() -> bool:
            return grant_is_current() and workspace.is_current() and grant_is_current()

        def require_workspace() -> None:
            if not has_workspace():
                raise PermissionError("file agent workspace access changed")

        require_workspace()
        definition = definitions.get(
            owner, target.agent_id, actor_user_id=owner, require_current_access=require_workspace
        )
        if (
            definition is None
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
            or definition.workspace_scope != target.workspace_scope
            or definition_revision(definition) != target.definition_digest
            or not supports_agent_execution_policy(definition)
        ):
            return

        def can_observe() -> bool:
            if monotonic() >= deadline or not has_workspace():
                return False
            definitions.require_current_definition(
                definition, actor_user_id=owner, authorize=has_workspace
            )
            return monotonic() < deadline and has_workspace()

        metadata = observer.observe(source, is_current=can_observe)
        if metadata is None:
            return
        now = scheduler.monitor_clock()
        if not can_observe():
            return
        sample = FileObservation(
            approval.grant.grant_id, approval.revision, generation, now, monotonic(), metadata
        )
        baselines[owner] = sample
        if previous is None:
            return
        change = sample if sample.records_change_from(previous) else None
        if (
            change is None
            and retry is not None
            and sample.follows(previous)
            and metadata == retry.metadata
        ):
            change = retry
        if change is not None and not _settle_file_change(
            core_loop, runtime, definitions, owner, approval, change, has_workspace, workspace
        ):
            pending[owner] = change

    scheduler.register_callback(FILE_AGENT_JOB_ID, poll)


def _settle_file_change(
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    definitions: AgentDefinitionStore,
    owner: str,
    approval: FileAgentApproval,
    observation: FileObservation,
    source_is_current: Callable[[], bool],
    workspace: ResidentWorkspaceGrant,
) -> bool:
    target = approval.source.target

    def is_fresh() -> bool:
        age = monotonic() - observation.captured_monotonic
        return 0 <= age <= FILE_CHANGE_MAX_AGE.total_seconds()

    def require_access() -> None:
        definitions.require_active_revision(
            target.agent_id,
            actor_user_id=owner,
            workspace_scope=target.workspace_scope,
            expected_revision=target.definition_digest,
            authorize=lambda: is_fresh() and source_is_current() and is_fresh(),
        )

    try:
        runtime.reconcile_interrupted(
            owner,
            workspace_scope=target.workspace_scope,
            require_current=require_access,
        )
        require_access()
    except (AgentDraftConflictError, AgentMonitorGrantDenied):
        return not workspace.changed
    except (AgentStoreCorruptRecordError, OSError, sqlite3.Error):
        return False
    context = TurnContext.create(
        user_id=owner,
        scope=TurnScope.USER,
        source=TurnSource.ASSISTANT,
        device_id=None,
        response_mode=ResponseMode.AUTOMATION,
        authorization=AuthorizationSnapshotRef("file-agent-monitor", "live-owner-grant"),
        timeout_seconds=30,
    )
    work = runtime.invoke_file_monitor(
        context,
        approval=approval,
        observation=observation,
        source_is_current=source_is_current,
        expected_workspace_revision=workspace.revision,
    )
    try:
        future = asyncio.run_coroutine_threadsafe(work, core_loop)
    except RuntimeError:
        work.close()
        return False
    try:
        # Wait for settlement without raising a timeout reported by the worker.
        future.exception(timeout=35)
    except TimeoutError:
        retry = context.cancellation.cancel("file_monitor_timeout")
        future.cancel()
        return not retry
    except CancelledError:
        return True

    try:
        future.result()
    except TimeoutError:
        logger.warning("Resident file agent worker timed out")
    except AgentAdmissionDenied:
        return False
    except AgentMonitorAdmissionCancelled as exc:
        if exc.reason == "agent_authority_changed":
            return not workspace.changed
        return exc.reason != "agent_deadline_exceeded"
    except AgentMonitorGrantDenied:
        return not workspace.changed
    except (AgentOccurrenceClaimed, PermissionError, TurnCancelledError, CancelledError):
        pass
    return True
