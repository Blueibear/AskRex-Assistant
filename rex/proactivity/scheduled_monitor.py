"""Bind an approved owner monitor to the existing Rex scheduler callback."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Generic, TypeVar

from rex.agents.definition import AgentDefinition
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import AgentOccurrenceClaimed, MonitorOccurrence
from rex.agents.runtime import (
    AgentAdmissionDenied,
    AgentMonitorAdmissionCancelled,
    AgentMonitorGrantDenied,
    AgentResultWithheld,
    AgentRuntime,
)
from rex.agents.store import AgentDefinitionStore
from rex.identity import validate_user_id
from rex.permissions import read_agent_workspace_grants
from rex.proactivity.unattended import UnattendedAuthority, UnattendedKind
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.scheduler import (
    AGENT_MONITOR_CALLBACK,
    AgentMonitorBinding,
    ScheduledJob,
    ScheduledJobDeferred,
    ScheduledJobInterrupted,
    Scheduler,
)

T = TypeVar("T")
logger = logging.getLogger(__name__)


def _definition_digest(definition: AgentDefinition) -> str:
    return hashlib.sha256(definition.to_json().encode("utf-8")).hexdigest()


def monitor_registration_binding(definition: AgentDefinition) -> AgentMonitorBinding:
    """Bind a registration to the exact owner definition reviewed for scheduling."""
    return AgentMonitorBinding(
        definition.owner_user_id,
        definition.agent_id,
        definition.workspace_scope,
        _definition_digest(definition),
    )


def register_owner_monitor(
    scheduler: Scheduler,
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    actor_user_id: str,
    agent_id: str,
    interval_seconds: int,
    confirmed_digest: str | None = None,
    confirmed_pause: tuple[str, str] | None = None,
    read_workspaces: Callable[[str], frozenset[str]] = read_agent_workspace_grants,
) -> ScheduledJob:
    """Persist a monitor from a trusted local owner adapter using current authority."""
    owner = validate_user_id(actor_user_id)
    definition = definitions.get(owner, agent_id, actor_user_id=owner)
    if definition is None or definition.lifecycle_status is not AgentLifecycle.ACTIVE:
        raise PermissionError("current agent, workspace and monitoring authority required")

    def can_register() -> bool:
        workspaces = read_workspaces(owner)
        return (
            isinstance(workspaces, frozenset)
            and all(isinstance(scope, str) and scope for scope in workspaces)
            and definition.workspace_scope in workspaces
            and authority.check(owner, UnattendedKind.MONITOR, "schedule").allowed
            and definitions.get(owner, agent_id, actor_user_id=owner) == definition
        )

    binding = monitor_registration_binding(definition)
    if confirmed_digest is not None and confirmed_digest != binding.definition_digest:
        raise PermissionError("agent definition changed after confirmation")
    if not can_register():
        raise PermissionError("current agent, workspace and monitoring authority required")
    job = scheduler.add_agent_monitor(
        binding,
        name=definition.name,
        interval_seconds=interval_seconds,
        check_registration=can_register,
        confirmed_pause=confirmed_pause,
    )
    if job is None:
        raise PermissionError("monitor registration authority changed before saving")
    return job


class OwnerAgentMonitors(Generic[T]):
    """Register explicit owner schedules and bind persisted jobs to Core's runtime."""

    def __init__(
        self,
        scheduler: Scheduler,
        runtime: AgentRuntime[T],
        definitions: AgentDefinitionStore,
        authority: UnattendedAuthority,
        *,
        read_workspaces: Callable[[str], frozenset[str]] = read_agent_workspace_grants,
    ) -> None:
        self._scheduler = scheduler
        self._runtime = runtime
        self._definitions = definitions
        self._authority = authority
        self._read_workspaces = read_workspaces

    def register(self, *, actor_user_id: str, agent_id: str, interval_seconds: int) -> ScheduledJob:
        """Accept an explicit request from a trusted local owner adapter."""
        return register_owner_monitor(
            self._scheduler,
            self._definitions,
            self._authority,
            actor_user_id=actor_user_id,
            agent_id=agent_id,
            interval_seconds=interval_seconds,
            read_workspaces=self._read_workspaces,
        )

    def install_callback(
        self, core_loop: asyncio.AbstractEventLoop, *, stopping: asyncio.Event | None = None
    ) -> None:
        """Restore dispatch for owner registrations, including jobs saved after startup."""

        def dispatch(job: ScheduledJob) -> None:
            binding = job.agent_monitor
            if binding is None:
                raise ScheduledJobDeferred

            def check_schedule(definition: AgentDefinition) -> bool:
                return (
                    (stopping is None or not stopping.is_set())
                    and _definition_digest(definition) == binding.definition_digest
                    and self._scheduler.monitor_occurrence_is_current(job)
                )

            ScheduledAgentMonitor(
                self._runtime,
                core_loop=core_loop,
                job_id=job.job_id,
                agent_id=binding.agent_id,
                owner_user_id=binding.owner_user_id,
                workspace_scope=binding.workspace_scope,
                check_schedule=check_schedule,
                clock=self._scheduler.monitor_clock,
            )(job)

        self._scheduler.register_callback(AGENT_MONITOR_CALLBACK, dispatch)


class ScheduledAgentMonitor(Generic[T]):
    """Run one explicitly bound scheduler job as an owner-authorized monitor."""

    def __init__(
        self,
        runtime: AgentRuntime[T],
        *,
        core_loop: asyncio.AbstractEventLoop,
        job_id: str,
        agent_id: str,
        owner_user_id: str,
        workspace_scope: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        check_schedule: Callable[[AgentDefinition], bool] | None = None,
    ) -> None:
        self._runtime = runtime
        self._loop = core_loop
        self._job_id = job_id
        self._agent_id = agent_id
        self._owner = validate_user_id(owner_user_id)
        self._workspace_scope = workspace_scope
        self._clock = clock
        self._check_schedule = check_schedule
        self._reconciled = False
        self._reconcile_guard = threading.Lock()

    def _reconcile_once(self) -> None:
        # A previous Core process may have claimed an occurrence and stopped
        # before its terminal event. Close those rows truthfully (outcome
        # unknown) before this process admits new occurrences for the owner.
        with self._reconcile_guard:
            if self._reconciled:
                return
            self._runtime.reconcile_interrupted(self._owner)
            self._reconciled = True

    def __call__(self, job: ScheduledJob) -> None:
        """Process the real scheduler occurrence without using its owner metadata."""
        due_at = job.next_run
        if (
            job.job_id != self._job_id
            or not job.enabled
            or (job.max_runs is not None and job.run_count >= job.max_runs)
            or due_at.utcoffset() is None
            or due_at > self._clock()
        ):
            raise PermissionError("scheduled monitor is outside its bound occurrence")

        try:
            calling_loop = asyncio.get_running_loop()
        except RuntimeError:
            calling_loop = None
        if calling_loop is not None or not self._loop.is_running():
            logger.warning("Scheduled monitor cannot submit work to the Core loop")
            raise ScheduledJobDeferred
        try:
            self._reconcile_once()
            if self._check_schedule is not None and self._runtime.monitor_was_claimed(
                MonitorOccurrence("schedule", self._job_id, due_at),
                owner_user_id=self._owner,
                workspace_scope=self._workspace_scope,
            ):
                raise ScheduledJobInterrupted
        except (OSError, sqlite3.Error):
            # No monitor has been submitted. Keep this occurrence pending
            # until recovery can safely reconcile the owner's earlier runs.
            logger.warning("Scheduled monitor recovery journal is unavailable")
            raise ScheduledJobDeferred from None

        context = TurnContext.create(
            user_id=self._owner,
            scope=TurnScope.USER,
            source=TurnSource.ASSISTANT,
            device_id=None,
            response_mode=ResponseMode.AUTOMATION,
            authorization=AuthorizationSnapshotRef("agent-monitor", "live-owner-grant"),
        )
        work = self._runtime.invoke_unattended_monitor(
            self._agent_id,
            context,
            workspace_scope=self._workspace_scope,
            source="schedule",
            trigger_id=self._job_id,
            due_at=due_at,
            check_schedule=self._check_schedule,
        )
        try:
            future = asyncio.run_coroutine_threadsafe(work, self._loop)
        except RuntimeError:
            work.close()
            # The event loop refused submission, so no run can have claimed
            # this occurrence.
            logger.warning("Scheduled monitor submission was refused by the Core loop")
            raise ScheduledJobDeferred from None
        try:
            future.result(timeout=305)
        except TimeoutError:
            future.cancel()
            raise
        except (AgentAdmissionDenied, AgentMonitorGrantDenied, AgentMonitorAdmissionCancelled):
            raise ScheduledJobDeferred from None
        except (AgentOccurrenceClaimed, AgentResultWithheld):
            # Core already claimed the occurrence. This callback has no result
            # to deliver and must advance without repeating the work.
            raise ScheduledJobInterrupted from None
