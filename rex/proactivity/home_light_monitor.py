"""Observe one approved Home Assistant light through the resident scheduler."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import CancelledError, Future, wait
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from math import isfinite
from threading import Lock, Thread
from time import monotonic
from typing import Any, Literal, TypeVar

import requests

from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import supports_agent_execution_policy
from rex.agents.run import (
    HOME_LIGHT_AGENT_SOURCE,
    HOME_LIGHT_OCCURRENCE_MAX_AGE,
    AgentOccurrenceClaimed,
    AgentRunStore,
    MonitorOccurrence,
)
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
from rex.assistant_errors import ConfigurationError
from rex.ha.configured import HAConnection
from rex.ha.light_read import read_home_light_state
from rex.permissions import Permission, get_permissions, list_home_permission_owners
from rex.proactivity.unattended import (
    HomeLightAgentApproval,
    HomeLightAgentTarget,
    UnattendedAuthority,
)
from rex.proactivity.workspace_grant import ResidentWorkspaceGrant
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.scheduler import HOME_LIGHT_AGENT_JOB_ID, ScheduledJob, ScheduledJobInterrupted, Scheduler

logger = logging.getLogger(__name__)
_POLL_INTERVAL_SECONDS = 60
_MAX_SAMPLE_GAP_SECONDS = 120
_SHUTDOWN_CHECK_SECONDS = 0.25
_LIGHT_READ_SLOT = Lock()
T = TypeVar("T")


def _home_permission_current(owner: str) -> bool:
    return not set(get_permissions(owner)).isdisjoint({Permission.ha_control, Permission.admin})


@dataclass(frozen=True, slots=True)
class HomeLightObservation:
    state: Literal["on", "off"]
    changed_at: datetime
    sampled_at: datetime


def _wait_for_light_read(
    read: Callable[[], dict[str, Any] | None],
    deadline: float,
    is_stopping: Callable[[], bool] | None,
) -> dict[str, Any] | None:
    # One read across all owners and registrations. A stuck request cannot queue
    # more workers or prevent Core from shutting down.
    if monotonic() >= deadline or not _LIGHT_READ_SLOT.acquire(blocking=False):
        return None
    result: Future[dict[str, Any] | None] = Future()

    def worker() -> None:
        try:
            try:
                sample = read()
            finally:
                _LIGHT_READ_SLOT.release()
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(sample)

    try:
        Thread(target=worker, name="rex-home-light-read", daemon=True).start()
    except RuntimeError:
        _LIGHT_READ_SLOT.release()
        raise
    while is_stopping is None or not is_stopping():
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        wait_seconds = remaining if is_stopping is None else min(remaining, _SHUTDOWN_CHECK_SECONDS)
        finished, _ = wait((result,), timeout=wait_seconds)
        if finished:
            return result.result()
    return None


@dataclass(frozen=True, slots=True, repr=False)
class _LightReadAccess:
    owner: str
    approval: HomeLightAgentApproval
    authority: UnattendedAuthority
    agent_is_current: Callable[[], bool]
    registration_is_current: Callable[[], bool]
    expected_connection: str

    def allowed(self) -> bool:
        return (
            self.registration_is_current()
            and self.authority.home_light_agent_approval(self.owner) == self.approval
            and _home_permission_current(self.owner)
            and self.agent_is_current() is True
            and _home_permission_current(self.owner)
            and self.authority.home_light_agent_approval(self.owner) == self.approval
            and self.registration_is_current()
            and _home_permission_current(self.owner)
            and self.registration_is_current()
        )

    def matches(self, connection: HAConnection | None) -> bool:
        return connection is not None and hmac.compare_digest(
            connection.digest(), self.expected_connection
        )

    def connection_current(self, expected: HAConnection) -> bool:
        current = HAConnection.read_current()
        return (
            current is not None
            and current.timeout == expected.timeout
            and self.matches(current)
            and _home_permission_current(self.owner)
            and self.registration_is_current()
        )

    def read(
        self,
        connection: HAConnection,
        target: HomeLightAgentTarget,
        deadline: float,
        is_stopping: Callable[[], bool] | None,
    ) -> dict[str, Any] | None:
        def may_dispatch() -> bool:
            return (
                monotonic() < deadline
                and self.allowed()
                and self.connection_current(connection)
                and monotonic() < deadline
            )

        def read() -> dict[str, Any] | None:
            if not may_dispatch():
                return None
            return read_home_light_state(
                connection,
                target.entity_id,
                deadline=deadline,
                may_dispatch=may_dispatch,
                is_stopping=is_stopping,
            )

        sample = _wait_for_light_read(read, deadline, is_stopping)
        if (
            sample is None
            or monotonic() >= deadline
            or not self.allowed()
            or not self.matches(HAConnection.read_current())
            or not self.allowed()
            or not self.connection_current(connection)
            or monotonic() >= deadline
        ):
            return None
        return sample


def _light_observation(sample: dict[str, Any]) -> HomeLightObservation | None:
    state = sample.get("state")
    changed = sample.get("last_changed")
    if (state != "on" and state != "off") or not isinstance(changed, str) or len(changed) > 40:
        return None
    try:
        changed_at = datetime.fromisoformat(changed)
    except ValueError:
        return None
    sampled_at = datetime.now(UTC)
    if changed_at.utcoffset() is None or changed_at > sampled_at:
        return None
    return HomeLightObservation(state, changed_at.astimezone(UTC), sampled_at)


def read_approved_home_light(
    owner: str,
    approval: HomeLightAgentApproval,
    *,
    authority: UnattendedAuthority,
    agent_is_current: Callable[[], bool],
    registration_is_current: Callable[[], bool],
    poll_deadline: float | None = None,
    is_stopping: Callable[[], bool] | None = None,
) -> HomeLightObservation | None:
    """Return a current on/off sample. Any missing evidence breaks observation."""
    target = approval.grant.home_light_agent_target
    if approval.grant.owner_user_id != owner or target is None:
        return None
    access = _LightReadAccess(
        owner,
        approval,
        authority,
        agent_is_current,
        registration_is_current,
        target.connection_digest,
    )
    try:
        if not access.allowed():
            return None
        connection = HAConnection.read_current()
        if (
            connection is None
            or not access.matches(connection)
            or not isfinite(connection.timeout)
            or connection.timeout <= 0
        ):
            return None
        deadline = monotonic() + min(connection.timeout, _POLL_INTERVAL_SECONDS)
        if poll_deadline is not None:
            deadline = min(deadline, poll_deadline)
        sample = access.read(connection, target, deadline, is_stopping)
    except (ConfigurationError, OSError, ValueError, sqlite3.Error, requests.RequestException):
        return None
    return _light_observation(sample) if sample is not None else None


@dataclass(frozen=True, slots=True)
class _LightBaseline:
    approval: HomeLightAgentApproval
    generation: str
    observation: HomeLightObservation
    observed: float
    pending: MonitorOccurrence | None = None


def install_resident_home_light_monitor(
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
    """Register the read-only poll using the existing resident scheduler and run journal."""
    schedule = f"interval:{_POLL_INTERVAL_SECONDS}"
    with scheduler.store_transaction():
        if scheduler.get_job(HOME_LIGHT_AGENT_JOB_ID) is None:
            scheduler.add_job(
                job_id=HOME_LIGHT_AGENT_JOB_ID,
                name="Resident Home Assistant light checks",
                schedule=schedule,
                callback_name=HOME_LIGHT_AGENT_JOB_ID,
            )

    baselines: dict[str, _LightBaseline] = {}

    def poll(occurrence: ScheduledJob) -> None:
        generation = scheduler.home_light_poll_generation(occurrence)
        if generation is None or occurrence.schedule != schedule or not core_loop.is_running():
            baselines.clear()
            raise ScheduledJobInterrupted()

        def registration_current() -> bool:
            return (
                not is_stopping()
                and scheduler.home_light_poll_generation(occurrence) == generation
                and not is_stopping()
            )

        if not registration_current():
            baselines.clear()
            raise ScheduledJobInterrupted()
        previous = baselines.copy()
        baselines.clear()
        poll_deadline = monotonic() + _POLL_INTERVAL_SECONDS
        for owner in list_home_permission_owners():
            if monotonic() >= poll_deadline or not registration_current():
                break
            try:
                baseline = _poll_owner_light(
                    owner,
                    definitions,
                    authority,
                    read_workspace_revision=read_workspace_revision,
                    generation=generation,
                    registration_current=registration_current,
                    is_stopping=is_stopping,
                    poll_deadline=poll_deadline,
                    previous=previous.get(owner),
                    settle=partial(
                        _settle_light_occurrence, core_loop, runtime, runs, definitions, owner
                    ),
                )
                if baseline is not None:
                    baselines[owner] = baseline
            except Exception as exc:
                logger.warning("Resident light agent check failed (%s)", type(exc).__name__)
        if not registration_current():
            baselines.clear()
            raise ScheduledJobInterrupted()

    scheduler.register_callback(HOME_LIGHT_AGENT_JOB_ID, poll)


@dataclass(frozen=True, slots=True, repr=False)
class _LightPollAccess:
    owner: str
    target: HomeLightAgentTarget
    definitions: AgentDefinitionStore
    workspace: ResidentWorkspaceGrant
    registration_current: Callable[[], bool]
    consent_current: Callable[[], bool]

    def access_current(self) -> bool:
        return (
            self.registration_current()
            and self.consent_current()
            and self.workspace.is_current()
            and self.registration_current()
            and self.consent_current()
            and self.registration_current()
        )

    def require_access(self) -> None:
        if not self.access_current():
            raise PermissionError("Home Assistant light agent access changed")

    def agent_current(self) -> bool:
        self.require_access()
        definition = self.definitions.get(
            self.owner,
            self.target.agent.agent_id,
            actor_user_id=self.owner,
            require_current_access=self.require_access,
        )
        return (
            definition is not None
            and definition.lifecycle_status is AgentLifecycle.ACTIVE
            and self.target.agent.workspace_scope == definition.workspace_scope
            and self.target.agent.definition_digest == definition_revision(definition)
            and supports_agent_execution_policy(definition)
            and self.access_current()
        )

    def source_current(self) -> bool:
        if not self.access_current():
            return False
        connection = HAConnection.read_current()
        return (
            connection is not None
            and hmac.compare_digest(connection.digest(), self.target.connection_digest)
            and self.access_current()
        )


_SettleLight = Callable[
    [HomeLightAgentApproval, MonitorOccurrence, Callable[[], bool], ResidentWorkspaceGrant],
    bool,
]


def _update_light_baseline(
    baseline: _LightBaseline,
    previous: _LightBaseline,
    access: _LightPollAccess,
    settle: _SettleLight,
) -> _LightBaseline | None:
    sample = baseline.observation
    if (
        sample.sampled_at <= previous.observation.sampled_at
        or sample.changed_at < previous.observation.changed_at
        or (
            sample.changed_at == previous.observation.changed_at
            and sample.state != previous.observation.state
        )
    ):
        return None
    if not 0 < baseline.observed - previous.observed <= _MAX_SAMPLE_GAP_SECONDS:
        return baseline
    event = None
    if sample.changed_at == previous.observation.changed_at:
        event = previous.pending
    elif (
        previous.observation.state != sample.state
        and previous.observation.sampled_at < sample.changed_at
        and baseline.approval.grant.created_at < sample.changed_at
        and access.agent_current()
    ):
        key = hashlib.sha256(
            f"{access.target.binding(access.owner)}:{sample.changed_at.isoformat()}:{sample.state}".encode(
                "ascii"
            )
        ).hexdigest()
        event = MonitorOccurrence(HOME_LIGHT_AGENT_SOURCE, key, sample.changed_at)
    if event is not None and not settle(
        baseline.approval, event, access.source_current, access.workspace
    ):
        return replace(baseline, pending=event)
    return baseline


def _poll_owner_light(
    owner: str,
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    read_workspace_revision: Callable[[str, str], str | None],
    generation: str,
    registration_current: Callable[[], bool],
    is_stopping: Callable[[], bool],
    poll_deadline: float,
    previous: _LightBaseline | None,
    settle: _SettleLight,
) -> _LightBaseline | None:
    if not registration_current():
        return None
    approval = authority.home_light_agent_approval(owner)
    if approval is None or (target := approval.grant.home_light_agent_target) is None:
        return None

    def consent_current() -> bool:
        return (
            _home_permission_current(owner)
            and authority.home_light_agent_approval(owner) == approval
            and _home_permission_current(owner)
        )

    if not registration_current() or not consent_current() or not registration_current():
        return None
    read_revision = partial(read_workspace_revision, owner, target.agent.workspace_scope)
    revision = read_revision()
    if revision is None:
        return None
    workspace = ResidentWorkspaceGrant(revision, read_revision)

    access = _LightPollAccess(
        owner, target, definitions, workspace, registration_current, consent_current
    )
    sample = read_approved_home_light(
        owner,
        approval,
        authority=authority,
        agent_is_current=access.agent_current,
        registration_is_current=registration_current,
        poll_deadline=poll_deadline,
        is_stopping=is_stopping,
    )
    if sample is None or not registration_current():
        return None
    baseline = _LightBaseline(approval, generation, sample, monotonic())
    if previous is None or previous.approval != approval or previous.generation != generation:
        return baseline
    return _update_light_baseline(baseline, previous, access, settle)


def _settle_light_occurrence(
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    runs: AgentRunStore,
    definitions: AgentDefinitionStore,
    owner: str,
    approval: HomeLightAgentApproval,
    occurrence: MonitorOccurrence,
    source_is_current: Callable[[], bool],
    workspace: ResidentWorkspaceGrant,
) -> bool:
    """Return False when the same fresh observation can retry admission."""
    target = approval.grant.home_light_agent_target
    if target is None:
        return True

    def is_fresh() -> bool:
        elapsed = datetime.now(UTC) - occurrence.due_at
        return timedelta(0) <= elapsed <= HOME_LIGHT_OCCURRENCE_MAX_AGE

    def require_access() -> None:
        definitions.require_active_revision(
            target.agent.agent_id,
            actor_user_id=owner,
            workspace_scope=target.agent.workspace_scope,
            expected_revision=target.agent.definition_digest,
            authorize=lambda: is_fresh() and source_is_current() and is_fresh(),
        )

    try:
        runs.reconcile_interrupted(
            actor_user_id=owner,
            workspace_scope=target.agent.workspace_scope,
            require_current=require_access,
        )
        require_access()
    except (AgentDraftConflictError, AgentMonitorGrantDenied):
        return not workspace.changed
    except (AgentStoreCorruptRecordError, OSError, sqlite3.Error) as exc:
        logger.warning("Resident light agent journal unavailable (%s)", type(exc).__name__)
        return False
    context = TurnContext.create(
        user_id=owner,
        scope=TurnScope.USER,
        source=TurnSource.ASSISTANT,
        device_id=None,
        response_mode=ResponseMode.AUTOMATION,
        authorization=AuthorizationSnapshotRef("home-light-agent-monitor", "live-owner-grant"),
        timeout_seconds=30,
    )
    work = runtime.invoke_home_light_monitor(
        context,
        approval=approval,
        occurrence=occurrence,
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
        retry = context.cancellation.cancel("home_light_monitor_timeout")
        future.cancel()
        # Only this wait's cancellation can retain the still-fresh observation.
        return not retry
    except CancelledError:
        return True

    try:
        future.result()
    except (AgentAdmissionDenied, AgentMonitorAdmissionCancelled):
        return False
    except AgentMonitorGrantDenied:
        return not workspace.changed
    except TimeoutError:
        logger.warning("Resident light agent worker timed out")
    except (AgentOccurrenceClaimed, PermissionError, TurnCancelledError, CancelledError):
        pass
    return True
