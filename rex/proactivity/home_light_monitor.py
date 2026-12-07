"""Observe one approved Home Assistant light through the resident scheduler."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from time import monotonic
from typing import Literal, TypeVar

import requests

from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import (
    HOME_LIGHT_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.assistant_errors import ConfigurationError
from rex.ha.configured import HAConnection
from rex.permissions import Permission, get_permissions, list_home_permission_owners
from rex.proactivity.unattended import HomeLightAgentApproval, UnattendedAuthority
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
T = TypeVar("T")


def _home_permission_current(owner: str) -> bool:
    return not set(get_permissions(owner)).isdisjoint({Permission.ha_control, Permission.admin})


@dataclass(frozen=True, slots=True)
class HomeLightObservation:
    state: Literal["on", "off"]
    changed_at: datetime
    sampled_at: datetime


def read_approved_home_light(
    owner: str,
    approval: HomeLightAgentApproval,
    *,
    authority: UnattendedAuthority,
    agent_is_current: Callable[[], bool],
) -> HomeLightObservation | None:
    """Return a current on/off sample. Any missing evidence breaks observation."""
    target = approval.grant.home_light_agent_target
    if approval.grant.owner_user_id != owner or target is None:
        return None
    expected_connection = target.connection_digest

    def allowed() -> bool:
        return (
            authority.home_light_agent_approval(owner) == approval
            and _home_permission_current(owner)
            and agent_is_current() is True
            and _home_permission_current(owner)
            and authority.home_light_agent_approval(owner) == approval
        )

    def matches(connection: HAConnection | None) -> bool:
        return connection is not None and hmac.compare_digest(
            connection.digest(), expected_connection
        )

    try:
        if not allowed():
            return None
        connection = HAConnection.read_current()
        if connection is None or not matches(connection) or not allowed():
            return None
        sample = connection.client().get_state(target.entity_id)
        if (
            sample is None
            or not allowed()
            or not matches(HAConnection.read_current())
            or not allowed()
        ):
            return None
    except (ConfigurationError, OSError, ValueError, sqlite3.Error, requests.RequestException):
        return None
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


@dataclass(frozen=True, slots=True)
class _LightBaseline:
    approval: HomeLightAgentApproval
    generation: str
    observation: HomeLightObservation
    observed: float


def install_resident_home_light_monitor(
    scheduler: Scheduler,
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    runs: AgentRunStore,
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    read_workspaces: Callable[[str], frozenset[str]],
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
                not is_stopping() and scheduler.home_light_poll_generation(occurrence) == generation
            )

        if not registration_current():
            baselines.clear()
            raise ScheduledJobInterrupted()
        previous = baselines.copy()
        baselines.clear()
        for owner in list_home_permission_owners():
            if not registration_current():
                break
            try:
                baseline = _poll_owner_light(
                    owner,
                    definitions,
                    authority,
                    read_workspaces=read_workspaces,
                    generation=generation,
                    registration_current=registration_current,
                    previous=previous.get(owner),
                    run_agent=partial(_run_light_agent, core_loop, runtime, runs, owner),
                )
                if baseline is not None:
                    baselines[owner] = baseline
            except Exception as exc:
                logger.warning("Resident light agent check failed (%s)", type(exc).__name__)
        if not registration_current():
            baselines.clear()
            raise ScheduledJobInterrupted()

    scheduler.register_callback(HOME_LIGHT_AGENT_JOB_ID, poll)


def _poll_owner_light(
    owner: str,
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    read_workspaces: Callable[[str], frozenset[str]],
    generation: str,
    registration_current: Callable[[], bool],
    previous: _LightBaseline | None,
    run_agent: Callable[[HomeLightAgentApproval, MonitorOccurrence, Callable[[], bool]], None],
) -> _LightBaseline | None:
    if not registration_current():
        return None
    approval = authority.home_light_agent_approval(owner)
    if approval is None or (target := approval.grant.home_light_agent_target) is None:
        return None

    def access_current() -> bool:
        return (
            registration_current()
            and _home_permission_current(owner)
            and authority.home_light_agent_approval(owner) == approval
            and target.agent.workspace_scope in read_workspaces(owner)
            and registration_current()
        )

    def require_access() -> None:
        if not access_current():
            raise PermissionError("Home Assistant light agent access changed")

    def agent_current() -> bool:
        require_access()
        definition = definitions.get(
            owner, target.agent.agent_id, actor_user_id=owner, require_current_access=require_access
        )
        return (
            definition is not None
            and definition.lifecycle_status is AgentLifecycle.ACTIVE
            and target.agent.workspace_scope == definition.workspace_scope
            and target.agent.definition_digest == definition_revision(definition)
            and access_current()
        )

    def source_current() -> bool:
        if not access_current():
            return False
        connection = HAConnection.read_current()
        return (
            connection is not None
            and hmac.compare_digest(connection.digest(), target.connection_digest)
            and access_current()
        )

    sample = read_approved_home_light(
        owner, approval, authority=authority, agent_is_current=agent_current
    )
    if sample is None or not registration_current():
        return None
    baseline = _LightBaseline(approval, generation, sample, monotonic())
    if previous is None or previous.approval != approval or previous.generation != generation:
        return baseline
    if (
        sample.sampled_at <= previous.observation.sampled_at
        or sample.changed_at < previous.observation.changed_at
        or (
            sample.changed_at == previous.observation.changed_at
            and sample.state != previous.observation.state
        )
    ):
        return None
    if (
        previous.observation.state != sample.state
        and previous.observation.sampled_at < sample.changed_at
        and approval.grant.created_at < sample.changed_at
        and 0 < baseline.observed - previous.observed <= _MAX_SAMPLE_GAP_SECONDS
        and agent_current()
    ):
        key = hashlib.sha256(
            f"{target.binding(owner)}:{sample.changed_at.isoformat()}:{sample.state}".encode(
                "ascii"
            )
        ).hexdigest()
        event = MonitorOccurrence(HOME_LIGHT_AGENT_SOURCE, key, sample.changed_at)
        run_agent(approval, event, source_current)
    return baseline


def _run_light_agent(
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    runs: AgentRunStore,
    owner: str,
    approval: HomeLightAgentApproval,
    occurrence: MonitorOccurrence,
    source_is_current: Callable[[], bool],
) -> None:
    if not source_is_current():
        return
    runs.reconcile_interrupted(actor_user_id=owner)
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
        context, approval=approval, occurrence=occurrence, source_is_current=source_is_current
    )
    try:
        future = asyncio.run_coroutine_threadsafe(work, core_loop)
    except RuntimeError:
        work.close()
        return
    try:
        future.result(timeout=35)
    except TimeoutError:
        future.cancel()
    except (AgentOccurrenceClaimed, PermissionError, TurnCancelledError, CancelledError):
        pass
