"""Bind an approved owner monitor to the existing Rex scheduler callback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import replace
from datetime import UTC, datetime
from typing import Generic, TypeVar

from rex.agents.definition import AgentDefinition
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import supports_agent_execution_policy
from rex.agents.run import (
    AgentOccurrenceClaimed,
    AgentRun,
    AgentRunStatus,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.agents.runtime import (
    AgentAdmissionDenied,
    AgentMonitorAdmissionCancelled,
    AgentMonitorGrantDenied,
    AgentRuntime,
)
from rex.agents.store import AgentDefinitionStore, AgentDraftConflictError
from rex.identity import validate_user_id
from rex.notification import Notifier
from rex.permissions import read_agent_workspace_grant_revision, read_agent_workspace_grants
from rex.proactivity.file_monitor import install_resident_file_monitor
from rex.proactivity.home_light_monitor import install_resident_home_light_monitor
from rex.proactivity.inbox_monitor import install_resident_inbox_monitor
from rex.proactivity.repository_monitor import install_resident_repository_monitor
from rex.proactivity.timer_monitor import install_resident_timer_monitor
from rex.proactivity.unattended import (
    CALENDAR_AGENT_START_WINDOW,
    CalendarAgentTarget,
    UnattendedAuthority,
    UnattendedGrant,
    UnattendedKind,
    UnattendedTicket,
)
from rex.runtime.cancellation import TurnCancelledError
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


def owner_monitor_is_available(binding: AgentMonitorBinding) -> bool:
    """Read current registration eligibility for an already owner-scoped Tasks row."""
    owner = binding.owner_user_id
    try:
        authority = UnattendedAuthority()
        _, ticket = authority.admit(owner, UnattendedKind.MONITOR, "schedule")
    except (OSError, sqlite3.Error, ValueError):
        return False
    if ticket is None:
        return False

    def has_current_access() -> bool:
        return (
            binding.workspace_scope in read_agent_workspace_grants(owner)
            and authority.recheck(ticket).allowed
        )

    def require_current_access() -> None:
        if not has_current_access():
            raise PermissionError("current monitor access required")

    try:
        require_current_access()
        definitions = AgentDefinitionStore()
        definition = definitions.get(
            owner,
            binding.agent_id,
            actor_user_id=owner,
            require_current_access=require_current_access,
        )
        if (
            definition is None
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
            or monitor_registration_binding(definition) != binding
            or not supports_agent_execution_policy(definition)
        ):
            return False
        definitions.require_current_definition(
            definition, actor_user_id=owner, authorize=has_current_access
        )
    except (OSError, sqlite3.Error, ValueError):
        return False
    return True


def set_owner_monitor_inbox_consent(
    scheduler: Scheduler,
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    actor_user_id: str,
    job_id: str,
    confirmed_digest: str,
    allowed: bool,
    visit_open: Callable[[], bool],
    read_workspaces: Callable[[str], frozenset[str]] | None = None,
) -> datetime | None:
    """Apply trusted owner confirmation for an exact Inbox destination and schedule."""
    owner = validate_user_id(actor_user_id)
    if type(allowed) is not bool:
        raise ValueError("invalid monitor Inbox consent")
    current_job = scheduler.get_job(job_id) if visit_open() else None
    job = replace(current_job) if current_job is not None else None
    binding = job.agent_monitor if job is not None else None
    if (
        job is None
        or binding is None
        or binding.owner_user_id != owner
        or not confirmed_digest
        or scheduler.monitor_inbox_revision(job) != confirmed_digest
    ):
        raise PermissionError("current owner monitor registration required")

    def consent_is_current() -> bool:
        # Do not wait for the scheduler while holding the grant store's lock.
        return visit_open() and scheduler.resident_occurrence_is_current(job) and visit_open()

    def require_current_consent() -> None:
        if not consent_is_current():
            raise PermissionError("monitor Inbox confirmation is no longer current")

    admitted_revision = None
    if allowed and read_workspaces is None:
        require_current_consent()
        admitted_revision = read_agent_workspace_grant_revision(owner, binding.workspace_scope)
        if admitted_revision is None:
            raise PermissionError("current monitor workspace required")

    def definition_access_is_current() -> bool:
        if not consent_is_current():
            return False
        if read_workspaces is None:
            workspace_is_current = (
                admitted_revision is not None
                and read_agent_workspace_grant_revision(owner, binding.workspace_scope)
                == admitted_revision
            )
        else:
            workspaces = read_workspaces(owner)
            workspace_is_current = (
                isinstance(workspaces, frozenset) and binding.workspace_scope in workspaces
            )
        return workspace_is_current and consent_is_current()

    def require_definition_access() -> None:
        if not definition_access_is_current():
            raise PermissionError("current monitor workspace and confirmation required")

    def require_issue_consent() -> None:
        require_definition_access()
        definition = definitions.get(
            owner,
            binding.agent_id,
            actor_user_id=owner,
            require_current_access=require_definition_access,
        )
        if (
            definition is None
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
            or monitor_registration_binding(definition) != binding
        ):
            raise PermissionError("current active monitor definition required")
        if not supports_agent_execution_policy(definition):
            raise PermissionError("scheduled monitor execution policy is unsupported")
        try:
            definitions.require_current_definition(
                definition, actor_user_id=owner, authorize=definition_access_is_current
            )
        except AgentDraftConflictError:
            raise PermissionError("current active monitor definition required") from None

    return authority.set_monitor_inbox_consent(
        owner_user_id=owner,
        actor_user_id=owner,
        binding_digest=confirmed_digest,
        allowed=allowed,
        require_current_consent=require_issue_consent if allowed else require_current_consent,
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
    expected_workspace: str | None = None,
    visit_open: Callable[[], bool] | None = None,
    daily_schedule: str | None = None,
) -> ScheduledJob:
    """Persist a monitor from a trusted local owner adapter using current authority."""
    owner = validate_user_id(actor_user_id)
    if visit_open is not None and not visit_open():
        raise PermissionError("current monitor confirmation required")
    _, ticket = authority.admit(owner, UnattendedKind.MONITOR, "schedule")
    if ticket is None:
        raise PermissionError("current monitoring authority required")

    def workspace_is_current(scope: str | None) -> bool:
        if visit_open is not None and not visit_open():
            return False
        workspaces = read_workspaces(owner)
        return (
            isinstance(workspaces, frozenset)
            and bool(workspaces)
            and all(isinstance(workspace, str) and workspace for workspace in workspaces)
            and (scope is None or scope in workspaces)
            and (visit_open is None or visit_open())
        )

    def require_access(scope: str | None) -> None:
        if (
            not workspace_is_current(scope)
            or not authority.recheck(ticket).allowed
            or (visit_open is not None and not visit_open())
        ):
            raise PermissionError("current agent, workspace and monitoring authority required")

    definition = definitions.get(
        owner,
        agent_id,
        actor_user_id=owner,
        require_current_access=lambda: require_access(expected_workspace),
    )
    require_access(expected_workspace)
    if (
        definition is None
        or definition.lifecycle_status is not AgentLifecycle.ACTIVE
        or (expected_workspace is not None and definition.workspace_scope != expected_workspace)
    ):
        raise PermissionError("current agent, workspace and monitoring authority required")
    if not supports_agent_execution_policy(definition):
        raise PermissionError("agent execution policy is unsupported for scheduling")

    def can_register() -> bool:
        scope = definition.workspace_scope
        try:
            current = definitions.get(
                owner,
                agent_id,
                actor_user_id=owner,
                require_current_access=lambda: require_access(scope),
            )
            if current != definition:
                return False
            require_access(scope)
            # Inbox consent takes the grant lock before reading definitions.
            definitions.require_current_definition(
                definition, actor_user_id=owner, authorize=lambda: workspace_is_current(scope)
            )
            require_access(scope)
        except (PermissionError, AgentDraftConflictError):
            return False
        return True

    binding = monitor_registration_binding(definition)
    if not can_register():
        raise PermissionError("current agent, workspace and monitoring authority required")
    confirmed_replacement = None
    if confirmed_digest is not None and confirmed_digest != binding.definition_digest:
        if confirmed_pause is not None:
            raise PermissionError("agent definition changed after confirmation")
        matches = [
            job.job_id
            for job in scheduler.list_jobs()
            if Scheduler.monitor_replacement_revision(job, binding) == confirmed_digest
        ]
        if len(matches) != 1:
            raise PermissionError("agent definition changed or monitor review is no longer current")
        confirmed_replacement = (matches[0], confirmed_digest)
    job = scheduler.add_agent_monitor(
        binding,
        name=definition.name,
        interval_seconds=interval_seconds,
        check_registration=can_register,
        confirmed_pause=confirmed_pause,
        confirmed_replacement=confirmed_replacement,
        daily_schedule=daily_schedule,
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
        read_workspaces: Callable[[str], frozenset[str]] | None = None,
        inbox_runs: AgentRunStore | None = None,
    ) -> None:
        self._scheduler = scheduler
        self._runtime = runtime
        self._definitions = definitions
        self._authority = authority
        self._read_workspaces = (
            read_agent_workspace_grants if read_workspaces is None else read_workspaces
        )
        self._read_workspace_revision = (
            read_agent_workspace_grant_revision if read_workspaces is None else None
        )
        self._inbox_runs = inbox_runs

    def _resident_workspace_revision(self, owner: str, scope: str) -> str | None:
        if self._read_workspace_revision is not None:
            return self._read_workspace_revision(owner, scope)
        # Membership-only readers are supplied by isolated callers.
        workspaces = self._read_workspaces(owner)
        return "membership" if isinstance(workspaces, frozenset) and scope in workspaces else None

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

    def _admit_schedule(
        self, binding: AgentMonitorBinding, registration_current: Callable[[], bool]
    ) -> tuple[UnattendedTicket, str | None, Callable[[], bool]]:
        owner = binding.owner_user_id
        try:
            if not registration_current():
                raise ScheduledJobDeferred
            _, monitoring_ticket = self._authority.admit(owner, UnattendedKind.MONITOR, "schedule")
        except (OSError, sqlite3.Error):
            raise ScheduledJobDeferred from None
        if monitoring_ticket is None:
            raise ScheduledJobDeferred

        read_revision = self._read_workspace_revision
        admitted_revision = None
        if read_revision is not None:
            try:
                admitted_revision = read_revision(owner, binding.workspace_scope)
            except (OSError, sqlite3.Error, ValueError):
                raise ScheduledJobDeferred from None
            if admitted_revision is None:
                raise ScheduledJobDeferred

        def workspace_allowed() -> bool:
            if read_revision is not None:
                return read_revision(owner, binding.workspace_scope) == admitted_revision
            workspaces = self._read_workspaces(owner)
            return isinstance(workspaces, frozenset) and binding.workspace_scope in workspaces

        return monitoring_ticket, admitted_revision, workspace_allowed

    def _require_recovery_access(
        self,
        binding: AgentMonitorBinding,
        monitoring_ticket: UnattendedTicket,
        registration_current: Callable[[], bool],
        workspace_allowed: Callable[[], bool],
    ) -> None:
        def recovery_allowed() -> bool:
            return (
                registration_current()
                and self._authority.recheck(monitoring_ticket).allowed
                and workspace_allowed()
                and self._authority.recheck(monitoring_ticket).allowed
                and registration_current()
            )

        try:
            definition = self._definitions.require_active_revision(
                binding.agent_id,
                actor_user_id=binding.owner_user_id,
                workspace_scope=binding.workspace_scope,
                expected_revision=binding.definition_digest,
                authorize=recovery_allowed,
                revision_of=_definition_digest,
            )
        except AgentDraftConflictError:
            raise AgentMonitorGrantDenied("Scheduled monitor recovery authority changed") from None
        if not supports_agent_execution_policy(definition):
            raise AgentMonitorGrantDenied("Scheduled monitor execution policy is unsupported")

    def _admit_inbox(
        self, owner: str, job: ScheduledJob, is_stopping: Callable[[], bool]
    ) -> UnattendedTicket | None:
        digest = self._scheduler.monitor_inbox_revision(job)
        if digest is not None and not is_stopping():
            try:
                return self._authority.admit_monitor_inbox(owner, digest)
            except Exception as exc:
                logger.warning("Monitor Inbox consent unavailable (%s)", type(exc).__name__)
        return None

    def _may_publish_inbox(
        self, binding: AgentMonitorBinding, has_current_access: Callable[[], bool]
    ) -> bool:
        owner = binding.owner_user_id

        def require_current_access() -> None:
            if not has_current_access():
                raise PermissionError("monitor Inbox publication is no longer authorized")

        try:
            require_current_access()
            definition = self._definitions.get(
                owner,
                binding.agent_id,
                actor_user_id=owner,
                require_current_access=require_current_access,
            )
            if (
                definition is None
                or definition.lifecycle_status is not AgentLifecycle.ACTIVE
                or monitor_registration_binding(definition) != binding
            ):
                return False
            self._definitions.require_current_definition(
                definition, actor_user_id=owner, authorize=has_current_access
            )
        except (PermissionError, OSError, sqlite3.Error, ValueError):
            return False
        return True

    def _inbox_observer(
        self,
        binding: AgentMonitorBinding,
        job: ScheduledJob,
        monitoring_ticket: UnattendedTicket,
        workspace_allowed: Callable[[], bool],
        is_stopping: Callable[[], bool],
    ) -> Callable[[AgentRun], None]:
        owner = binding.owner_user_id
        ticket = self._admit_inbox(owner, job, is_stopping)

        def observe_result(run: AgentRun) -> None:
            if (
                ticket is None
                or run.status is not AgentRunStatus.COMPLETED
                or (run.owner_user_id, run.workspace_scope, run.agent_id)
                != (owner, binding.workspace_scope, binding.agent_id)
            ):
                return

            def schedule_current() -> bool:
                return not is_stopping() and self._scheduler.resident_occurrence_is_current(job)

            def consent_current() -> bool:
                return (
                    ticket is not None
                    and self._authority.recheck(monitoring_ticket).allowed
                    and self._authority.recheck(ticket).allowed
                )

            def has_current_access() -> bool:
                # Check access again after the registration lookup and consent again
                # after the last workspace read, which can wait for a writer.
                return (
                    consent_current()
                    and schedule_current()
                    and workspace_allowed()
                    and schedule_current()
                    and workspace_allowed()
                    and consent_current()
                )

            def may_publish() -> bool:
                return self._may_publish_inbox(binding, has_current_access)

            Notifier.record_completed_monitor_inbox(
                owner, job.job_id, job.next_run, may_publish=may_publish
            )

        return observe_result

    def install_callback(
        self, core_loop: asyncio.AbstractEventLoop, *, stopping: asyncio.Event | None = None
    ) -> None:
        """Restore dispatch for owner registrations, including jobs saved after startup."""

        def is_stopping() -> bool:
            return stopping is not None and stopping.is_set()

        def dispatch(job: ScheduledJob) -> None:
            binding = job.agent_monitor
            if binding is None:
                raise ScheduledJobDeferred

            def registration_current() -> bool:
                return not is_stopping() and self._scheduler.monitor_occurrence_is_current(job)

            monitoring_ticket, admitted_revision, workspace_allowed = self._admit_schedule(
                binding, registration_current
            )

            def check_schedule(definition: AgentDefinition) -> bool:
                return (
                    _definition_digest(definition) == binding.definition_digest
                    and (admitted_revision is None or workspace_allowed())
                    and registration_current()
                )

            def require_recovery_access() -> None:
                self._require_recovery_access(
                    binding, monitoring_ticket, registration_current, workspace_allowed
                )

            observe_result = self._inbox_observer(
                binding, job, monitoring_ticket, workspace_allowed, is_stopping
            )
            ScheduledAgentMonitor(
                self._runtime,
                core_loop=core_loop,
                job_id=job.job_id,
                agent_id=binding.agent_id,
                owner_user_id=binding.owner_user_id,
                workspace_scope=binding.workspace_scope,
                check_schedule=check_schedule,
                require_recovery_access=require_recovery_access,
                monitoring_ticket=monitoring_ticket,
                expected_workspace_revision=admitted_revision,
                clock=self._scheduler.monitor_clock,
                observe_result=observe_result,
            )(job)

        self._scheduler.register_callback(AGENT_MONITOR_CALLBACK, dispatch)
        if self._inbox_runs is not None:
            install_resident_inbox_monitor(
                self._scheduler,
                core_loop,
                self._runtime,
                self._inbox_runs,
                self._definitions,
                self._authority,
                read_workspace_revision=self._resident_workspace_revision,
                is_stopping=is_stopping,
            )
            install_resident_home_light_monitor(
                self._scheduler,
                core_loop,
                self._runtime,
                self._inbox_runs,
                self._definitions,
                self._authority,
                read_workspace_revision=self._resident_workspace_revision,
                is_stopping=is_stopping,
            )
            install_resident_repository_monitor(
                self._scheduler,
                core_loop,
                self._runtime,
                self._definitions,
                self._authority,
                read_workspace_revision=self._resident_workspace_revision,
                is_stopping=is_stopping,
            )
            install_resident_timer_monitor(
                self._scheduler,
                core_loop,
                self._runtime,
                self._inbox_runs,
                self._definitions,
                self._authority,
                read_workspace_revision=self._resident_workspace_revision,
                is_stopping=is_stopping,
            )
            install_resident_file_monitor(
                self._scheduler,
                core_loop,
                self._runtime,
                self._definitions,
                self._authority,
                read_workspace_revision=self._resident_workspace_revision,
                is_stopping=is_stopping,
            )

    def _next_calendar_occurrence(
        self,
        monitor: UnattendedTicket,
        approval: UnattendedGrant,
        target: CalendarAgentTarget,
        candidates: list[MonitorOccurrence],
        source_is_current: Callable[[], bool],
    ) -> tuple[MonitorOccurrence, str | None] | None:
        owner = monitor.owner_user_id
        read_revision = self._read_workspace_revision

        def workspace_current() -> bool:
            if read_revision is not None:
                return read_revision(owner, target.workspace_scope) == workspace_revision
            return target.workspace_scope in self._read_workspaces(owner)

        def access_current() -> bool:
            return (
                source_is_current()
                and self._authority.admit_calendar_agent(monitor) == approval
                and workspace_current()
                and self._authority.admit_calendar_agent(monitor) == approval
                and source_is_current()
                and (read_revision is None or workspace_current())
            )

        def require_current_access() -> None:
            definition = self._definitions.require_active_revision(
                target.agent_id,
                actor_user_id=owner,
                workspace_scope=target.workspace_scope,
                expected_revision=target.definition_digest,
                authorize=access_current,
            )
            if not supports_agent_execution_policy(definition):
                raise PermissionError("Calendar agent execution policy is unsupported")

        try:
            workspace_revision = (
                read_revision(owner, target.workspace_scope) if read_revision is not None else None
            )
            if read_revision is not None and workspace_revision is None:
                return None
            self._runtime.reconcile_interrupted(
                owner,
                workspace_scope=target.workspace_scope,
                require_current=require_current_access,
            )
            for occurrence in candidates:
                require_current_access()
                if not self._runtime.monitor_was_claimed(
                    occurrence,
                    owner_user_id=owner,
                    workspace_scope=target.workspace_scope,
                    require_current=require_current_access,
                ):
                    break
            else:
                return None
            require_current_access()
        except (AgentDraftConflictError, PermissionError):
            return None
        return occurrence, workspace_revision

    def run_calendar_events(
        self,
        core_loop: asyncio.AbstractEventLoop,
        monitor: UnattendedTicket,
        starts: list[tuple[str, datetime]],
        source_is_current: Callable[[], bool],
    ) -> None:
        """Submit at most one currently approved calendar event per owner and poll."""
        if not core_loop.is_running() or not source_is_current():
            return
        approval = self._authority.admit_calendar_agent(monitor)
        if approval is None or approval.calendar_agent_target is None:
            return
        target = approval.calendar_agent_target
        owner = monitor.owner_user_id
        oldest = max(approval.created_at, monitor.admitted_at - CALENDAR_AGENT_START_WINDOW)
        candidates = [
            MonitorOccurrence(
                "calendar_agent",
                hashlib.sha256(
                    json.dumps([approval.grant_id, event_id]).encode("ascii")
                ).hexdigest(),
                due_at,
            )
            for event_id, due_at in starts
            if oldest <= due_at <= monitor.admitted_at
        ]
        if not candidates:
            return

        selected = self._next_calendar_occurrence(
            monitor, approval, target, candidates, source_is_current
        )
        if selected is None:
            return
        occurrence, workspace_revision = selected
        context = TurnContext.create(
            user_id=owner,
            scope=TurnScope.USER,
            source=TurnSource.ASSISTANT,
            device_id=None,
            response_mode=ResponseMode.AUTOMATION,
            authorization=AuthorizationSnapshotRef("calendar-agent-monitor", "live-owner-grant"),
            timeout_seconds=30,
        )
        work = self._runtime.invoke_calendar_monitor(
            context,
            monitor=monitor,
            approval=approval,
            occurrence=occurrence,
            source_is_current=source_is_current,
            expected_workspace_revision=workspace_revision,
        )
        try:
            future = asyncio.run_coroutine_threadsafe(work, core_loop)
        except RuntimeError:
            work.close()
            return
        try:
            # Observe completion without raising a timeout reported by the worker.
            future.exception(timeout=35)
        except TimeoutError:
            context.cancellation.cancel("calendar_monitor_timeout")
            future.cancel()
            return
        except CancelledError:
            return

        try:
            future.result()
        except (AgentOccurrenceClaimed, PermissionError, TurnCancelledError, CancelledError):
            return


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
        require_recovery_access: Callable[[], None] | None = None,
        monitoring_ticket: UnattendedTicket | None = None,
        expected_workspace_revision: str | None = None,
        observe_result: Callable[[AgentRun], None] | None = None,
    ) -> None:
        self._runtime = runtime
        self._loop = core_loop
        self._job_id = job_id
        self._agent_id = agent_id
        self._owner = validate_user_id(owner_user_id)
        self._workspace_scope = workspace_scope
        self._clock = clock
        self._check_schedule = check_schedule
        self._require_recovery_access = require_recovery_access
        self._monitoring_ticket = monitoring_ticket
        self._expected_workspace_revision = expected_workspace_revision
        self._observe_result = observe_result
        self._reconciled = False
        self._reconcile_guard = threading.Lock()

    def _reconcile_once(self) -> None:
        # A previous Core process may have claimed an occurrence and stopped
        # before its terminal event. Close those rows truthfully (outcome
        # unknown) before this process admits new occurrences for the owner.
        with self._reconcile_guard:
            if self._reconciled:
                return
            self._runtime.reconcile_interrupted(
                self._owner,
                workspace_scope=self._workspace_scope,
                require_current=self._require_recovery_access,
            )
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
                require_current=self._require_recovery_access,
            ):
                raise ScheduledJobInterrupted
        except AgentMonitorGrantDenied:
            raise ScheduledJobDeferred from None
        except (OSError, sqlite3.Error, ValueError):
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
            monitoring_ticket=self._monitoring_ticket,
            expected_workspace_revision=self._expected_workspace_revision,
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
            # Waiting for the exception keeps a worker-raised TimeoutError
            # distinct from running out of time to observe the submitted work.
            future.exception(timeout=305)
        except TimeoutError:
            context.cancellation.cancel("scheduled_monitor_timeout")
            future.cancel()
            raise ScheduledJobInterrupted from None
        except CancelledError:
            raise ScheduledJobInterrupted from None

        try:
            run, _ = future.result()
        except (AgentAdmissionDenied, AgentMonitorGrantDenied, AgentMonitorAdmissionCancelled):
            raise ScheduledJobDeferred from None
        except (AgentOccurrenceClaimed, TurnCancelledError):
            # Pre-claim cancellation was handled above. Advance a claimed
            # occurrence without a deliverable result or a second run.
            raise ScheduledJobInterrupted from None

        if self._observe_result is not None:
            try:
                self._observe_result(run)
            except Exception as exc:
                logger.warning("Monitor Inbox notice could not be saved (%s)", type(exc).__name__)
