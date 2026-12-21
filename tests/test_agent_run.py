"""Synthetic tests for owner-scoped run provenance and authority narrowing."""

from __future__ import annotations

import asyncio
import sqlite3
from concurrent import futures
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from rex.actions.lifecycle import ActionState, lifecycle_from_legacy_status
from rex.agents.definition import AgentDefinition
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import intersect_agent_policy
from rex.agents.run import AgentRunStatus, AgentRunStore
from rex.agents.runtime import (
    AgentAdmissionDenied,
    AgentMonitorAdmissionCancelled,
    AgentResultWithheld,
    AgentRuntime,
)
from rex.agents.store import AgentDefinitionStore
from rex.capabilities.registry import Capability, CapabilityRegistry
from rex.policy import PolicyDecision
from rex.proactivity.unattended import UnattendedAuthority, UnattendedGrantStore, UnattendedKind
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.events import EventKind, TurnEventStream
from rex.runtime.turn import AuthorizationSnapshotRef, IdentityResolution, ResponseMode, TurnContext
from rex.runtime.turn_engine import TurnEngine
from rex.tools import execution
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry

pytestmark = pytest.mark.anyio

OWNER = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


def _definition(**changes: object) -> AgentDefinition:
    configured = AgentDefinition(
        agent_id="reporter-private",
        name="Synthetic Reporter",
        description="Synthetic test configuration",
        purpose="Record a test run",
        instructions="Report synthetic status",
        owner_user_id=OWNER,
        workspace_scope="private-workspace",
        lifecycle_status=AgentLifecycle.ACTIVE,
        capability_bindings=({"capability_id": "read_status", "effect": "allow"},),
    )
    return replace(configured, **changes)


def _context(
    owner: str = OWNER,
    *,
    source: str = "api",
    identity: IdentityResolution = IdentityResolution.EXPLICIT,
) -> TurnContext:
    return TurnContext.create(
        user_id=owner,
        scope="user",
        source=source,
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permission"),
        identity_resolution=identity,
        clock=lambda: 1_000_000,
    )


@pytest.mark.parametrize(
    "policy",
    [
        {"escalation_policy": {"on_failure": "ask_owner"}},
        {"audit_policy": {"record_provenance": True}},
    ],
)
async def test_unimplemented_agent_policy_blocks_admission(
    tmp_path: Path, policy: dict[str, object]
) -> None:
    definition = _definition(**policy)
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = Mock(spec=AgentRunStore)
    pipeline = AsyncMock(return_value="fixture output")
    permissions = Mock(return_value=frozenset())
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=lambda _: frozenset({definition.workspace_scope}),
        read_permissions=permissions,
        pipeline=pipeline,
    )

    with pytest.raises(AgentAdmissionDenied, match="agent execution policy is unsupported"):
        await runtime.invoke(
            definition.agent_id, _context(), workspace_scope=definition.workspace_scope
        )

    permissions.assert_not_called()
    runs.start.assert_not_called()
    pipeline.assert_not_called()


@pytest.mark.parametrize(
    "boundary",
    [
        "desktop_visit",
        "monitor_grant",
        "initial_workspace",
        "initial_permissions",
        "admission",
        "result",
    ],
)
def test_agent_rejects_authority_checks_that_finish_after_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, boundary: str
) -> None:
    definition = _definition(resource_policy={"max_wall_seconds": 1})
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    request.addfinalizer(runs.close)
    scope = definition.workspace_scope
    now = 1_000_000
    checks = 0
    permission_reads = 0
    pipeline_finished = False

    def clock() -> int:
        return now

    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", clock)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", clock)

    def current_desktop_visit() -> bool:
        nonlocal now
        now = 2_000_000_000
        return True

    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    if boundary == "monitor_grant":
        authority.grant(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind=UnattendedKind.MONITOR,
            source="schedule",
            lifetime=timedelta(hours=1),
        )
        admit = authority.admit

        def slow_admit(*args, **kwargs):
            nonlocal now
            result = admit(*args, **kwargs)
            now = 2_000_000_000
            return result

        monkeypatch.setattr(authority, "admit", slow_admit)

    def read_workspaces(_owner: str) -> frozenset[str]:
        nonlocal checks, now
        checks += 1
        if (boundary, checks) in {("initial_workspace", 1), ("admission", 3)} or pipeline_finished:
            now = 2_000_000_000
        return frozenset({scope})

    def read_permissions(_owner: str) -> frozenset[str]:
        nonlocal now, permission_reads
        permission_reads += 1
        if boundary == "initial_permissions":
            now = 2_000_000_000
        return frozenset()

    async def pipeline(_events, _definition, _authorize):
        nonlocal pipeline_finished
        pipeline_finished = True
        return "late result"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(clock=clock),
        registry=CapabilityRegistry(),
        read_workspaces=read_workspaces,
        read_permissions=read_permissions,
        pipeline=pipeline,
        unattended_authority=authority,
    )
    with pytest.raises(TurnCancelledError, match="agent_deadline_exceeded"):
        if boundary == "monitor_grant":
            asyncio.run(
                runtime.invoke_unattended_monitor(
                    definition.agent_id,
                    replace(_context(), response_mode=ResponseMode.AUTOMATION),
                    workspace_scope=scope,
                    source="schedule",
                    trigger_id="synthetic-schedule",
                    due_at=datetime(2026, 11, 22, 16, tzinfo=UTC),
                )
            )
        else:
            desktop = boundary == "desktop_visit"
            asyncio.run(
                runtime.invoke(
                    definition.agent_id,
                    _context(source="electron" if desktop else "api"),
                    workspace_scope=scope,
                    is_current_desktop_visit=current_desktop_visit if desktop else None,
                )
            )
    with runs._connect(OWNER) as connection:
        statuses = connection.execute("SELECT status FROM agent_runs").fetchall()
    if boundary != "result":
        assert not pipeline_finished
        assert not statuses
        if boundary in {"desktop_visit", "monitor_grant", "initial_workspace"}:
            assert permission_reads == 0
    else:
        assert [row["status"] for row in statuses] == [AgentRunStatus.CANCELLED]


async def test_workspace_revoked_during_schedule_check_skips_permissions(tmp_path: Path) -> None:
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    scope = definition.workspace_scope
    workspaces = {scope}
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    permissions = Mock(return_value=frozenset())
    pipeline = AsyncMock()
    runs = Mock(spec=AgentRunStore)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=lambda _: frozenset(workspaces),
        read_permissions=permissions,
        pipeline=pipeline,
        unattended_authority=authority,
    )

    def check_schedule(current: AgentDefinition) -> bool:
        assert current == definition
        workspaces.clear()
        return True

    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        await runtime.invoke_unattended_monitor(
            definition.agent_id,
            replace(_context(), response_mode=ResponseMode.AUTOMATION),
            workspace_scope=scope,
            source="schedule",
            trigger_id="synthetic-schedule",
            due_at=datetime(2026, 11, 22, 16, tzinfo=UTC),
            check_schedule=check_schedule,
        )

    permissions.assert_not_called()
    assert not runs.mock_calls
    pipeline.assert_not_called()


@pytest.mark.parametrize("phase", ["after_claim", "before_result"])
async def test_live_schedule_check_rejects_withdrawn_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    scope = definition.workspace_scope
    workspaces = {scope}
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    pipeline = AsyncMock(return_value="private owner result")
    definition_path = definitions.path_for(OWNER, definition.agent_id)
    read_text = Path.read_text
    unauthorized_reads = []
    registration_reads = 0
    at_boundary = False

    def track_definition_read(path, *args, **kwargs):
        if path == definition_path and not workspaces:
            unauthorized_reads.append(path)
        return read_text(path, *args, **kwargs)

    def check_schedule(current: AgentDefinition) -> bool:
        nonlocal registration_reads
        assert current == definition
        if at_boundary:
            registration_reads += 1
            # The result check verifies registration before and after the
            # definition read, then once more before returning the reply.
            if registration_reads == (1 if phase == "after_claim" else 3):
                workspaces.clear()
        return True

    monkeypatch.setattr(Path, "read_text", track_definition_read)
    with closing(AgentRunStore(root=tmp_path)) as runs:
        operation = "start" if phase == "after_claim" else "finish"
        journal = getattr(runs, operation)

        def enter_boundary(*args, **kwargs):
            nonlocal at_boundary
            result = journal(*args, **kwargs)
            at_boundary = True
            return result

        monkeypatch.setattr(runs, operation, enter_boundary)
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=CapabilityRegistry(),
            read_workspaces=lambda _: frozenset(workspaces),
            read_permissions=lambda _: frozenset(),
            pipeline=pipeline,
            unattended_authority=authority,
        )
        error = TurnCancelledError if phase == "after_claim" else AgentResultWithheld
        with pytest.raises(error, match="agent_authority_changed"):
            await runtime.invoke_unattended_monitor(
                definition.agent_id,
                replace(_context(), response_mode=ResponseMode.AUTOMATION),
                workspace_scope=scope,
                source="schedule",
                trigger_id="synthetic-schedule",
                due_at=datetime(2026, 11, 22, 16, tzinfo=UTC),
                check_schedule=check_schedule,
            )
        with runs._connect(OWNER) as connection:
            statuses = connection.execute("SELECT status FROM agent_runs").fetchall()
            claims = connection.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()

    assert not workspaces
    assert unauthorized_reads == []
    assert claims[0] == 1
    if phase == "after_claim":
        pipeline.assert_not_called()
        assert [row["status"] for row in statuses] == [AgentRunStatus.CANCELLED]
    else:
        pipeline.assert_awaited_once()
        assert [row["status"] for row in statuses] == [AgentRunStatus.COMPLETED]


@pytest.mark.parametrize("entry", ["desktop", "monitor", "workspace"])
@pytest.mark.parametrize("interruption", ["cancellation", "deadline"])
def test_interrupted_agent_admission_skips_later_authority_reads(monkeypatch, entry, interruption):
    definition = _definition()
    definitions = Mock(spec=AgentDefinitionStore)
    definitions.get.return_value = definition
    runs = Mock(spec=AgentRunStore)
    context = _context(source="electron" if entry == "desktop" else "api")
    now = context.started_monotonic_ns
    deadline = now + 1_000_000_000
    if interruption == "deadline":
        context = replace(context, deadline_monotonic_ns=deadline)
        monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: now)
    current_desktop = Mock(return_value=True)
    authority = Mock(spec=UnattendedAuthority)
    authority.admit.return_value = (
        PolicyDecision(allowed=False, denied=True, reason="test deny"),
        None,
    )
    reads = []

    def interrupt():
        nonlocal now
        if interruption == "deadline":
            now = deadline
        else:
            context.cancellation.cancel("test_cancelled")

    def read_workspaces(_owner):
        reads.append("workspace")
        interrupt()
        return frozenset({definition.workspace_scope})

    permissions = Mock(return_value=frozenset())
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=read_workspaces,
        read_permissions=permissions,
        pipeline=Mock(),
        unattended_authority=authority,
    )
    if entry != "workspace":
        interrupt()

    with pytest.raises(
        AgentMonitorAdmissionCancelled if entry == "monitor" else TurnCancelledError,
        match="agent_deadline_exceeded" if interruption == "deadline" else "test_cancelled",
    ):
        if entry == "monitor":
            asyncio.run(
                runtime.invoke_unattended_monitor(
                    definition.agent_id,
                    replace(context, response_mode=ResponseMode.AUTOMATION),
                    workspace_scope=definition.workspace_scope,
                    source="schedule",
                    trigger_id="synthetic-schedule",
                    due_at=datetime(2026, 11, 22, 16, tzinfo=UTC),
                )
            )
        else:
            asyncio.run(
                runtime.invoke(
                    definition.agent_id,
                    context,
                    workspace_scope=definition.workspace_scope,
                    is_current_desktop_visit=current_desktop if entry == "desktop" else None,
                )
            )

    assert reads == (["workspace"] if entry == "workspace" else [])
    current_desktop.assert_not_called()
    authority.admit.assert_not_called()
    definitions.get.assert_not_called()
    permissions.assert_not_called()
    runs.start.assert_not_called()


@pytest.mark.parametrize("last_allowed_read", ["workspace", "definition", "permissions"])
def test_desktop_agent_stops_admission_reads_when_the_owner_visit_retires(last_allowed_read):
    definition = _definition()
    context = _context(source="electron")
    reads: list[str] = []
    current = True

    def record(name: str) -> None:
        nonlocal current
        reads.append(name)
        if name == last_allowed_read:
            current = False

    def workspaces(_owner):
        record("workspace")
        return frozenset({definition.workspace_scope})

    def read_definition(*_args, **_kwargs):
        record("definition")
        return definition

    def permissions(_owner):
        record("permissions")
        return frozenset()

    definitions = Mock(spec=AgentDefinitionStore)
    definitions.get.side_effect = read_definition
    runs = Mock(spec=AgentRunStore)
    pipeline = Mock()
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=workspaces,
        read_permissions=permissions,
        pipeline=pipeline,
    )
    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        asyncio.run(
            runtime.invoke(
                definition.agent_id,
                context,
                workspace_scope=definition.workspace_scope,
                is_current_desktop_visit=lambda: current,
            )
        )

    ordered_reads = ["workspace", "definition", "workspace", "permissions"]
    assert reads == ordered_reads[: ordered_reads.index(last_allowed_read) + 1]
    runs.start.assert_not_called()
    pipeline.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("retired", ["workspace", "workspace_replaced", "desktop_visit"])
async def test_agent_pipeline_rechecks_queued_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retired: str
) -> None:
    from rex import permissions

    definition = _definition()
    scope = definition.workspace_scope
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "users.db")
    permissions.set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=True)
    current_visit = True
    run_ids: list[str] = []
    pipeline = AsyncMock(return_value="synthetic reply")

    def retire_authority() -> None:
        nonlocal current_visit
        if retired in {"workspace", "workspace_replaced"}:
            permissions.set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=False)
            if retired == "workspace_replaced":
                permissions.set_agent_workspace_grant(
                    OWNER, scope, actor_user_id=OWNER, allowed=True
                )
        else:
            current_visit = False

    with closing(AgentRunStore(root=tmp_path)) as runs:
        start_run = runs.start

        def start_then_queue_retirement(*args, **kwargs):
            run = start_run(*args, **kwargs)
            run_ids.append(run.run_id)
            asyncio.get_running_loop().call_soon(retire_authority)
            return run

        monkeypatch.setattr(runs, "start", start_then_queue_retirement)
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=CapabilityRegistry(),
            read_permissions=lambda _owner: frozenset(),
            pipeline=pipeline,
        )

        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await runtime.invoke(
                definition.agent_id,
                _context(source="electron"),
                workspace_scope=scope,
                is_current_desktop_visit=lambda: current_visit,
            )

        pipeline.assert_not_called()
        (run_id,) = run_ids
        recorded = runs.get(run_id, actor_user_id=OWNER, workspace_scope=scope)
        assert recorded is not None and recorded.status is AgentRunStatus.CANCELLED
        if retired == "workspace_replaced":
            monkeypatch.setattr(runs, "start", start_run)
            fresh, reply = await runtime.invoke(
                definition.agent_id,
                _context(source="electron"),
                workspace_scope=scope,
                is_current_desktop_visit=lambda: current_visit,
            )
            assert fresh.run_id != run_id and fresh.status is AgentRunStatus.COMPLETED
            assert reply == "synthetic reply"
            pipeline.assert_awaited_once()


@pytest.mark.asyncio
async def test_agent_skips_permission_read_after_workspace_revocation_during_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    path = definitions.path_for(OWNER, definition.agent_id)
    workspaces = {definition.workspace_scope}
    read_text = Path.read_text

    def read_then_revoke(candidate: Path, *args, **kwargs) -> str:
        result = read_text(candidate, *args, **kwargs)
        if candidate == path:
            workspaces.clear()
        return result

    monkeypatch.setattr(Path, "read_text", read_then_revoke)
    permissions = Mock(return_value=frozenset())
    runs = Mock(spec=AgentRunStore)
    pipeline = Mock()
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=lambda _: frozenset(workspaces),
        read_permissions=permissions,
        pipeline=pipeline,
    )

    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        await runtime.invoke(
            definition.agent_id,
            _context(source="electron"),
            workspace_scope=definition.workspace_scope,
            is_current_desktop_visit=lambda: True,
        )
    assert not workspaces
    permissions.assert_not_called()
    runs.start.assert_not_called()
    pipeline.assert_not_called()


@pytest.mark.parametrize(
    ("source", "retire"),
    [("electron", "visit"), ("electron", "workspace"), ("api", "workspace"), ("api", "cancel")],
)
def test_definition_open_rechecks_authority_after_path_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, retire: str
) -> None:
    definition = _definition()
    context = _context(source=source)
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    path = definitions.path_for(OWNER, definition.agent_id)
    check_path = definitions._check_path
    read_text = Path.read_text
    visit_open = True
    workspace_allowed = True
    opened = False

    def check_and_retire(candidate: Path) -> None:
        nonlocal visit_open, workspace_allowed
        check_path(candidate)
        if candidate == path:
            if retire == "visit":
                visit_open = False
            elif retire == "cancel":
                context.cancellation.cancel("test_cancelled")
            else:
                workspace_allowed = False

    def observe_open(candidate: Path, *args, **kwargs) -> str:
        nonlocal opened
        if candidate == path:
            opened = True
        return read_text(candidate, *args, **kwargs)

    monkeypatch.setattr(definitions, "_check_path", check_and_retire)
    monkeypatch.setattr(Path, "read_text", observe_open)
    runs = Mock(spec=AgentRunStore)
    permissions = Mock(return_value=frozenset())
    pipeline = Mock()
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=lambda _: frozenset(
            {definition.workspace_scope} if workspace_allowed else ()
        ),
        read_permissions=permissions,
        pipeline=pipeline,
    )

    reason = "test_cancelled" if retire == "cancel" else "agent_authority_changed"
    with pytest.raises(TurnCancelledError, match=reason):
        asyncio.run(
            runtime.invoke(
                definition.agent_id,
                context,
                workspace_scope=definition.workspace_scope,
                is_current_desktop_visit=(lambda: visit_open) if source == "electron" else None,
            )
        )
    assert not opened
    permissions.assert_not_called()
    runs.start.assert_not_called()
    pipeline.assert_not_called()


@pytest.mark.parametrize(
    ("source", "retire"),
    [("electron", "visit"), ("api", "cancel"), ("electron", "workspace"), ("api", "workspace")],
)
async def test_live_definition_open_rechecks_interactive_authority_after_path_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, retire: str
) -> None:
    definition = _definition()
    context = _context(source=source)
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    path = definitions.path_for(OWNER, definition.agent_id)
    check_path = definitions._check_path
    read_text = Path.read_text
    visit_open = True
    workspaces = {definition.workspace_scope}
    opened = 0
    live_lookup = False

    def check_and_retire(candidate: Path) -> None:
        nonlocal visit_open
        check_path(candidate)
        if candidate == path and opened == 1 and live_lookup:
            if retire == "visit":
                visit_open = False
            elif retire == "workspace":
                workspaces.clear()
            else:
                context.cancellation.cancel("test_cancelled")

    def observe_open(candidate: Path, *args, **kwargs) -> str:
        nonlocal opened
        if candidate == path:
            opened += 1
        return read_text(candidate, *args, **kwargs)

    get_definition = definitions.get

    def observe_lookup(*args, **kwargs):
        nonlocal live_lookup
        live_lookup = opened > 0
        return get_definition(*args, **kwargs)

    monkeypatch.setattr(definitions, "_check_path", check_and_retire)
    monkeypatch.setattr(definitions, "get", observe_lookup)
    monkeypatch.setattr(Path, "read_text", observe_open)
    runs = Mock(spec=AgentRunStore)
    pipeline = Mock()
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=lambda _: frozenset(workspaces),
        read_permissions=lambda _: frozenset(),
        pipeline=pipeline,
    )

    reason = "test_cancelled" if retire == "cancel" else "agent_authority_changed"
    with pytest.raises(TurnCancelledError, match=reason):
        await runtime.invoke(
            definition.agent_id,
            context,
            workspace_scope=definition.workspace_scope,
            is_current_desktop_visit=(lambda: visit_open) if source == "electron" else None,
        )
    assert live_lookup
    assert opened == 1, "only the initial admission may open the private definition"
    runs.start.assert_not_called()
    pipeline.assert_not_called()


@pytest.mark.parametrize("boundary", ["workspace", "definition"])
@pytest.mark.parametrize("interruption", ["cancelled", "deadline"])
def test_interrupted_live_authority_skips_later_agent_reads(
    monkeypatch: pytest.MonkeyPatch, boundary: str, interruption: str
) -> None:
    definition = _definition(resource_policy={"max_wall_seconds": 1})
    context = _context(source="electron")
    now = context.started_monotonic_ns
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: now)
    reads: list[str] = []

    def observe(name: str) -> None:
        nonlocal now
        reads.append(name)
        if name == boundary and "permissions" in reads:
            if interruption == "cancelled":
                context.cancellation.cancel("test_cancelled")
            else:
                now += 1_000_000_000

    def workspaces(_owner: str) -> frozenset[str]:
        observe("workspace")
        return frozenset({definition.workspace_scope})

    def get_definition(*_args: object, **_kwargs: object) -> AgentDefinition:
        observe("definition")
        return definition

    def permissions(_owner: str) -> frozenset[str]:
        observe("permissions")
        return frozenset()

    def desktop_visit() -> bool:
        observe("visit")
        return True

    definitions = Mock(spec=AgentDefinitionStore)
    definitions.get.side_effect = get_definition
    runs = Mock(spec=AgentRunStore)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(clock=lambda: now),
        registry=CapabilityRegistry(),
        read_workspaces=workspaces,
        read_permissions=permissions,
        pipeline=Mock(),
    )
    with pytest.raises(
        TurnCancelledError,
        match="test_cancelled" if interruption == "cancelled" else "agent_deadline_exceeded",
    ):
        asyncio.run(
            runtime.invoke(
                definition.agent_id,
                context,
                workspace_scope=definition.workspace_scope,
                is_current_desktop_visit=desktop_visit,
            )
        )
    expected_reads = [
        "visit",
        "workspace",
        "visit",
        "definition",
        "visit",
        "workspace",
        "visit",
        "permissions",
        "visit",
        "visit",
        "workspace",
    ]
    if boundary == "definition":
        expected_reads.extend(("visit", "definition"))
    assert reads == expected_reads
    runs.start.assert_not_called()


def test_agent_default_workspace_reader_requires_live_owner_grant(tmp_path, monkeypatch) -> None:
    from rex import permissions

    db_path = tmp_path / "household" / "users.db"
    monkeypatch.setattr(permissions, "_get_db_path", lambda: db_path)
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    calls = []
    scope = definition.workspace_scope

    async def pipeline(_events, _definition, _authorize):
        calls.append("ran")
        return "synthetic result"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(clock=lambda: 1_000_000),
        registry=CapabilityRegistry(),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )

    def invoke():
        return asyncio.run(runtime.invoke(definition.agent_id, _context(), workspace_scope=scope))

    try:
        with pytest.raises(PermissionError):
            invoke()
        assert not db_path.exists()

        permissions.grant_permission(OWNER, permissions.Permission.admin)
        permissions.set_agent_workspace_grant(OTHER, scope, actor_user_id=OTHER, allowed=True)
        with pytest.raises(PermissionError):
            invoke()
        assert not calls

        permissions.set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=True)
        assert invoke()[1] == "synthetic result"
        permissions.set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=False)

        with pytest.raises(PermissionError):
            invoke()
        assert calls == ["ran"]
        assert permissions.read_agent_workspace_grants(OTHER) == frozenset({scope})
        assert permissions.get_permissions(OWNER) == ["admin"]
    finally:
        runs.close()


def test_workspace_grant_rejects_other_owners_and_invalid_decisions(tmp_path, monkeypatch) -> None:
    from rex import permissions

    db_path = tmp_path / "users.db"
    monkeypatch.setattr(permissions, "_get_db_path", lambda: db_path)
    with pytest.raises(PermissionError, match="require the owner"):
        permissions.set_agent_workspace_grant(OWNER, "private", actor_user_id=OTHER, allowed=True)
    with pytest.raises(ValueError, match="workspace_scope"):
        permissions.set_agent_workspace_grant(
            OWNER, "../private", actor_user_id=OWNER, allowed=True
        )
    with pytest.raises(ValueError, match="must be a boolean"):
        permissions.set_agent_workspace_grant(
            OWNER, "private", actor_user_id=OWNER, allowed="false"
        )
    assert not db_path.exists()

    permissions.set_agent_workspace_grant(OWNER, "private", actor_user_id=OWNER, allowed=True)
    with pytest.raises(PermissionError, match="require the owner"):
        permissions.set_agent_workspace_grant(OWNER, "private", actor_user_id=OTHER, allowed=False)
    assert permissions.read_agent_workspace_grants(OWNER) == frozenset({"private"})

    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("INSERT INTO agent_workspace_grants VALUES (?, ?)", (OWNER, "../bad"))
    with pytest.raises(ValueError, match="workspace_scope"):
        permissions.read_agent_workspace_grants(OWNER)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("revoked", "agent_authority_changed"),
        ("expired", "agent_deadline_exceeded"),
        ("unavailable", "agent_authority_unavailable"),
        ("malformed", "agent_authority_unavailable"),
    ],
)
def test_agent_checks_result_access_after_finishing_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    change: str,
    reason: str,
) -> None:
    definition = _definition(resource_policy={"max_wall_seconds": 1})
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    request.addfinalizer(runs.close)
    scope = definition.workspace_scope
    now = 1_000_000
    workspaces = frozenset({scope})
    workspace_unavailable = False
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: now)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", lambda: now)

    finish = runs.finish

    def finish_after_change(*args, **kwargs):
        nonlocal now, workspaces, workspace_unavailable
        if change == "revoked":
            workspaces = frozenset()
        elif change == "expired":
            now = 2_000_000_000
        elif change == "malformed":
            workspaces = f"{scope}-different"
        else:
            workspace_unavailable = True
        return finish(*args, **kwargs)

    monkeypatch.setattr(runs, "finish", finish_after_change)

    async def pipeline(_events, _definition, _authorize):
        return "private owner result"

    def read_workspaces(_owner):
        if workspace_unavailable:
            raise OSError("synthetic private authority failure")
        return workspaces

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(clock=lambda: now),
        registry=CapabilityRegistry(),
        read_workspaces=read_workspaces,
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    with pytest.raises(TurnCancelledError, match=reason):
        asyncio.run(runtime.invoke(definition.agent_id, _context(), workspace_scope=scope))
    with runs._connect(OWNER) as connection:
        statuses = connection.execute("SELECT status FROM agent_runs").fetchall()
    assert [row["status"] for row in statuses] == [AgentRunStatus.COMPLETED]


@pytest.mark.parametrize(
    ("change", "reason"),
    [("deadline", "agent_deadline_exceeded"), ("workspace", "agent_authority_changed")],
)
def test_agent_rechecks_authority_after_tool_permission_read(tmp_path, monkeypatch, change, reason):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    wall_seconds = 10
    definition = _definition(resource_policy={"max_wall_seconds": wall_seconds})
    definitions.save(definition, actor_user_id=OWNER)
    scope = definition.workspace_scope
    workspaces = {scope}
    now = 1_000_000
    deadline = now + wall_seconds * 1_000_000_000
    journaled = False
    calls = []
    permissions = frozenset({"status.read"})
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: now)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", lambda: now)
    monkeypatch.setattr("rex.permissions.get_permissions", lambda _owner: list(permissions))
    tools = ToolRegistry()
    tools.register(
        Tool(
            "read_status",
            "Read synthetic status",
            [],
            [],
            lambda: calls.append("read"),
            required_permissions=("status.read",),
        )
    )
    dispatcher = ToolDispatcher(tools)
    runs = AgentRunStore(root=tmp_path)
    record_action = runs.record_action

    def record_then_arm(*args):
        nonlocal journaled
        record_action(*args)
        journaled = True

    def read_permissions(_owner):
        nonlocal now
        if journaled:
            if change == "deadline":
                # Exercise the policy deadline using the injected clock, independently
                # of the real worker wait and database I/O in this fixture.
                now = deadline
            else:
                workspaces.clear()
        return permissions

    async def pipeline(_events, _definition, _authorize):
        return dispatcher.dispatch("read_status", {}, {"user_id": OWNER})

    monkeypatch.setattr(runs, "record_action", record_then_arm)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        tools=tools,
        read_workspaces=lambda _owner: frozenset(workspaces),
        read_permissions=read_permissions,
        pipeline=pipeline,
    )
    try:
        with pytest.raises(TurnCancelledError, match=reason):
            asyncio.run(runtime.invoke(definition.agent_id, _context(), workspace_scope=scope))
        assert journaled
        assert calls == []
    finally:
        runs.close()


@pytest.mark.parametrize(
    "index",
    [
        "agent_inbox_occurrence_key",
        "agent_timer_occurrence_key",
        "agent_file_occurrence_key",
        "agent_webhook_occurrence_key",
    ],
)
def test_run_journal_schema_rolls_back_as_one_transaction(index: str) -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.set_authorizer(
            lambda action, name, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_CREATE_INDEX and name == index
                else sqlite3.SQLITE_OK
            )
        )
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            AgentRunStore._prepare_schema(connection)
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []
        connection.set_authorizer(None)
        AgentRunStore._prepare_schema(connection)
        assert not connection.in_transaction
        assert AgentRunStore._has_holder_column(connection)
        assert set(
            connection.execute("SELECT name FROM sqlite_master WHERE name LIKE 'agent_%'")
        ) == {
            ("agent_runs",),
            ("agent_run_actions",),
            ("agent_monitor_occurrences",),
            ("agent_inbox_position",),
            ("agent_inbox_occurrence_key",),
            ("agent_timer_occurrence_key",),
            ("agent_file_occurrence_key",),
            ("agent_webhook_occurrence_key",),
        }


def test_run_journal_adds_missing_occurrence_indexes_to_existing_store() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        AgentRunStore._prepare_schema(connection)
        for name in (
            "agent_timer_occurrence_key",
            "agent_file_occurrence_key",
            "agent_webhook_occurrence_key",
        ):
            connection.execute(f"DROP INDEX IF EXISTS {name}")
        AgentRunStore._prepare_schema(connection)
        indexes = {
            row[1] for row in connection.execute("PRAGMA index_list(agent_monitor_occurrences)")
        }
        assert {
            "agent_timer_occurrence_key",
            "agent_file_occurrence_key",
            "agent_webhook_occurrence_key",
        } <= indexes


def test_run_persists_lineage_and_private_details_never_reach_audit(tmp_path: Path) -> None:
    store = AgentRunStore(root=tmp_path)
    definition = _definition()
    scope = definition.workspace_scope
    root_context = _context()
    root = store.start(definition, root_context, workspace_scope=scope)
    child = store.start(definition, _context(), workspace_scope=scope, parent_run_id=root.run_id)
    assert root.root_run_id == root.run_id and root.parent_run_id is None
    assert child.root_run_id == root.run_id and child.parent_run_id == root.run_id

    events = TurnEventStream(root_context, clock=lambda: 8_000_000)
    private_input = "synthetic content that must stay out of the ledger"
    final = events.finish(EventKind.CANCELLED, {"reason": private_input})
    finished = store.finish(root.run_id, final, workspace_scope=scope)
    assert finished.status is AgentRunStatus.CANCELLED
    assert finished.duration_ms == 7
    reopened = AgentRunStore(root=tmp_path)
    assert reopened.get(root.run_id, actor_user_id=OWNER, workspace_scope=scope) == finished
    assert reopened.get(root.run_id, actor_user_id=OTHER, workspace_scope=scope) is None
    assert reopened.get(root.run_id, actor_user_id=OWNER, workspace_scope="other") is None
    assert reopened.finish(root.run_id, final, workspace_scope=scope) == finished
    projection = repr(finished.audit_projection())
    for value in (OWNER, definition.agent_id, scope, private_input):
        assert value not in projection
    database = tmp_path / OWNER / "agents" / "runs.sqlite3"
    assert private_input.encode() not in database.read_bytes()


def test_run_rejects_untrusted_starts_and_foreign_or_late_events(tmp_path: Path) -> None:
    store = AgentRunStore(root=tmp_path)
    definition = _definition()
    scope = definition.workspace_scope
    for rejected in (
        _context(OTHER),
        _context(identity=IdentityResolution.FALLBACK),
    ):
        with pytest.raises(PermissionError):
            store.start(definition, rejected, workspace_scope=scope)
    with pytest.raises(PermissionError):
        store.start(
            _definition(lifecycle_status=AgentLifecycle.REVOKED), _context(), workspace_scope=scope
        )
    with pytest.raises(PermissionError):
        store.start(definition, _context(), workspace_scope="other")
    context = _context()
    run = store.start(definition, context, workspace_scope=scope)
    with pytest.raises(PermissionError):
        store.start(
            definition, _context(source="mobile"), workspace_scope=scope, parent_run_id=run.run_id
        )
    with pytest.raises(PermissionError):
        store.start(
            _definition(workspace_scope="other"),
            _context(),
            workspace_scope="other",
            parent_run_id=run.run_id,
        )
    foreign = TurnEventStream(_context(), clock=lambda: 4_000_000)
    wrong = foreign.finish(EventKind.COMPLETED)
    with pytest.raises(PermissionError):
        store.finish(run.run_id, wrong, workspace_scope=scope)
    events = TurnEventStream(context, clock=lambda: 4_000_000)
    nonterminal = events.emit(EventKind.TURN_STARTED)
    with pytest.raises(ValueError, match="terminal"):
        store.finish(run.run_id, nonterminal, workspace_scope=scope)
    failed = events.finish(EventKind.FAILED)
    assert store.finish(run.run_id, failed, workspace_scope=scope).status is AgentRunStatus.FAILED
    with pytest.raises(ValueError, match="different terminal"):
        store.finish(run.run_id, replace(failed, kind=EventKind.COMPLETED), workspace_scope=scope)
    with pytest.raises(PermissionError):
        store.start(definition, _context(), workspace_scope=scope, parent_run_id=run.run_id)


def _decision(
    definition: AgentDefinition,
    *,
    permissions: frozenset[str] = frozenset({"status.read"}),
    authorized: frozenset[str] = frozenset({"private-workspace"}),
    canonical: PolicyDecision = PolicyDecision(allowed=True, reason="synthetic canonical policy"),
    principal: str = OWNER,
    source_trusted: bool = True,
    health: str = "healthy",
    integration_state: str | None = None,
) -> PolicyDecision:
    registry = CapabilityRegistry()
    registry.register(
        Capability(
            "read_status",
            "Synthetic",
            required_permissions=("status.read",),
            health=health,
            integration_state=integration_state,
        )
    )
    return intersect_agent_policy(
        definition,
        principal_user_id=principal,
        workspace_scope="private-workspace",
        authorized_workspaces=authorized,
        principal_permissions=permissions,
        registry=registry,
        capability_id="read_status",
        dispatch_policy=canonical,
        source_trusted=source_trusted,
    )


def test_agent_policy_can_only_narrow_canonical_authority() -> None:
    definition = _definition()
    assert _decision(definition).allowed
    assert _decision(definition, permissions=frozenset()).reason == "principal_permission_denied"
    assert _decision(definition, authorized=frozenset()).reason == "agent_workspace_denied"
    assert _decision(definition, principal=OTHER).reason == "agent_owner_mismatch"
    assert _decision(definition, source_trusted=False).denied
    assert _decision(definition, health="unavailable").denied
    revoked = _definition(lifecycle_status=AgentLifecycle.REVOKED)
    assert _decision(revoked).reason == "agent_inactive"
    canonical_deny = PolicyDecision(allowed=True, denied=True, reason="explicit deny")
    assert _decision(definition, canonical=canonical_deny).reason == "canonical_policy_denied"
    explicit_deny = (
        *definition.capability_bindings,
        {"capability_id": "read_status", "effect": "deny"},
    )
    assert _decision(_definition(capability_bindings=explicit_deny)).denied
    assert _decision(_definition(capability_bindings=())).denied


def test_live_authorizer_keeps_capabilities_and_workspace_grants_separate(tmp_path: Path) -> None:
    definition = _definition(
        capability_bindings=tuple(
            {"capability_id": name, "effect": "allow"}
            for name in ("read_status", "change_status", "blocked_status")
        )
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    registry = CapabilityRegistry()
    registry.register(Capability("read_status", "Read", required_permissions=("status.read",)))
    registry.register(
        Capability(
            "change_status",
            "Change",
            operation="mutation",
            risk="sensitive",
            required_permissions=("status.write",),
        )
    )
    registry.register(Capability("blocked_status", "Blocked", risk="prohibited"))
    registry.register(Capability("unbound", "Unbound"))
    grants = {"status.read", "status.write"}
    workspaces = {definition.workspace_scope, "second-workspace"}
    calls = []

    async def pipeline(_events, active, authorize):
        calls.append(active.workspace_scope)
        allowed = PolicyDecision(allowed=True, reason="read")
        confirm = PolicyDecision(allowed=True, requires_approval=True, reason="confirm")
        denied = PolicyDecision(allowed=False, denied=True, reason="deny")
        assert authorize("unbound", allowed, True).denied
        assert authorize("blocked_status", allowed, True).denied
        assert authorize("change_status", denied, True).denied
        assert authorize("read_status", allowed, False).denied
        decision = authorize("change_status", confirm, True)
        assert decision.allowed and not decision.denied and decision.requires_approval
        grants.remove("status.write")
        assert authorize("change_status", confirm, True).denied
        read = authorize("read_status", allowed, True)
        assert read.allowed and not read.denied and not read.requires_approval
        workspaces.remove(active.workspace_scope)
        assert authorize("read_status", allowed, True).denied
        return "withhold after revocation"

    with closing(AgentRunStore(root=tmp_path)) as runs:
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=registry,
            read_workspaces=lambda _owner: frozenset(workspaces),
            read_permissions=lambda _owner: frozenset(grants),
            pipeline=pipeline,
        )
        for owner, scope in ((OWNER, "second-workspace"), (OTHER, definition.workspace_scope)):
            with pytest.raises(PermissionError):
                asyncio.run(
                    runtime.invoke(definition.agent_id, _context(owner), workspace_scope=scope)
                )
        assert not calls
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            asyncio.run(
                runtime.invoke(
                    definition.agent_id, _context(), workspace_scope=definition.workspace_scope
                )
            )
        assert calls == [definition.workspace_scope]


def test_agent_policy_preserves_or_adds_approval() -> None:
    approval = PolicyDecision(allowed=True, requires_approval=True, reason="existing approval")
    assert _decision(_definition(), canonical=approval).requires_approval
    binding = {"capability_id": "read_status", "effect": "allow", "requires_approval": True}
    assert _decision(_definition(capability_bindings=(binding,))).requires_approval
    malformed = {**binding, "requires_approval": "false"}
    assert _decision(_definition(capability_bindings=(malformed,))).denied


@pytest.mark.parametrize("state", ["unconfigured", "unavailable"])
def test_agent_policy_denies_unavailable_integrations(state: str) -> None:
    decision = _decision(_definition(), integration_state=state)
    assert decision.denied
    assert decision.reason == "capability_unavailable"


@pytest.mark.parametrize("interrupt", ["deadline", "cancellation"])
async def test_tool_authority_stops_after_an_interrupted_workspace_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    definition = _definition(resource_policy={"max_wall_seconds": 1})
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    scope = definition.workspace_scope
    context = _context()
    now = 1_000_000
    checking_tool = False
    reads: list[str] = []
    registry = CapabilityRegistry()
    registry.register(
        Capability(
            "read_status", "Synthetic", required_permissions=("status.read",), health="healthy"
        )
    )
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: now)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", lambda: now)
    get_definition = definitions.get

    def read_workspaces(_owner: str) -> frozenset[str]:
        nonlocal now
        if checking_tool:
            reads.append("workspace")
            if reads.count("workspace") == 2:
                if interrupt == "deadline":
                    now = 2_000_000_000
                else:
                    context.cancellation.cancel("test_cancelled")
        return frozenset({scope})

    def read_definition(*args, **kwargs):
        if checking_tool:
            reads.append("definition")
        return get_definition(*args, **kwargs)

    def read_permissions(_owner: str) -> frozenset[str]:
        if checking_tool:
            reads.append("permissions")
        return frozenset({"status.read"})

    async def pipeline(_events, _definition, authorize):
        nonlocal checking_tool
        checking_tool = True
        decision = authorize("read_status", PolicyDecision(allowed=True, reason="synthetic"), True)
        assert decision.denied

    monkeypatch.setattr(definitions, "get", read_definition)
    runs = AgentRunStore(root=tmp_path)
    try:
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(clock=lambda: now),
            registry=registry,
            read_workspaces=read_workspaces,
            read_permissions=read_permissions,
            pipeline=pipeline,
        )
        with pytest.raises(
            TurnCancelledError,
            match="agent_deadline_exceeded" if interrupt == "deadline" else "test_cancelled",
        ):
            await runtime.invoke(definition.agent_id, context, workspace_scope=scope)
        assert reads == ["workspace", "definition", "workspace"]
    finally:
        runs.close()


async def test_agent_runtime_uses_canonical_turn_and_rechecks_live_authority(
    tmp_path: Path,
) -> None:
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    grants = {"status.read"}
    workspace = definition.workspace_scope
    registry = CapabilityRegistry()
    registry.register(
        Capability(
            "read_status",
            "Synthetic",
            required_permissions=("status.read",),
            health="healthy",
        )
    )
    canonical = PolicyDecision(allowed=True, reason="synthetic")
    context = _context()

    async def pipeline(events, active, authorize):
        assert events.context == context
        assert active == definition
        assert authorize("read_status", canonical, True).allowed
        grants.clear()
        assert authorize("read_status", canonical, True).denied
        grants.add("status.read")
        definitions.save(
            replace(active, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
        )
        assert authorize("read_status", canonical, True).denied
        definitions.save(definition, actor_user_id=OWNER)
        return "synthetic reply"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=AgentRunStore(root=tmp_path),
        engine=TurnEngine(clock=lambda: 10_000_000),
        registry=registry,
        read_workspaces=lambda owner: frozenset({workspace}) if owner == OWNER else frozenset(),
        read_permissions=lambda owner: frozenset(grants) if owner == OWNER else frozenset(),
        pipeline=pipeline,
    )
    with pytest.raises(PermissionError):
        await runtime.invoke(definition.agent_id, _context(), workspace_scope="other")
    with pytest.raises(PermissionError):
        await runtime.invoke(definition.agent_id, _context(OTHER), workspace_scope=workspace)
    run, reply = await runtime.invoke(definition.agent_id, context, workspace_scope=workspace)
    assert reply == "synthetic reply"
    assert run.status is AgentRunStatus.COMPLETED and run.turn_id == context.turn_id
    assert run.duration_ms == 9
    definitions.save(
        replace(definition, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
    )
    with pytest.raises(PermissionError):
        await runtime.invoke(definition.agent_id, _context(), workspace_scope=workspace)


@pytest.mark.parametrize("unattended", [False, True])
@pytest.mark.parametrize(
    "identity,scope",
    [
        (IdentityResolution.FALLBACK, "user"),
        (IdentityResolution.VOICE_REVIEW, "user"),
        (IdentityResolution.UNKNOWN, "user"),
        (IdentityResolution.EXPLICIT, "household"),
    ],
)
def test_untrusted_turn_does_not_read_an_agents_owner_data(
    unattended: bool, identity: IdentityResolution, scope: str
) -> None:
    definitions = Mock(spec=AgentDefinitionStore)
    runs = Mock(spec=AgentRunStore)
    authority = Mock()
    workspace_reader = Mock()
    permission_reader = Mock()
    pipeline = Mock()
    context = TurnContext.create(
        user_id=OWNER,
        scope=scope,
        source="assistant",
        device_id=None,
        response_mode="automation" if unattended else "screen",
        authorization=AuthorizationSnapshotRef("policy", "permission"),
        identity_resolution=identity,
    )
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=workspace_reader,
        read_permissions=permission_reader,
        pipeline=pipeline,
        unattended_authority=authority,
    )
    with pytest.raises(PermissionError, match="trusted owner"):
        if unattended:
            asyncio.run(
                runtime.invoke_unattended_monitor(
                    "synthetic-agent",
                    context,
                    workspace_scope="private-workspace",
                    source="schedule",
                    trigger_id="job",
                    due_at=datetime.now(UTC),
                )
            )
        else:
            asyncio.run(
                runtime.invoke("synthetic-agent", context, workspace_scope="private-workspace")
            )
    assert definitions.mock_calls == [] and runs.mock_calls == [] and authority.mock_calls == []
    workspace_reader.assert_not_called()
    permission_reader.assert_not_called()
    pipeline.assert_not_called()


async def test_agent_run_does_not_inherit_a_permission_granted_after_admission(
    tmp_path: Path,
) -> None:
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    grants: set[str] = set()
    registry = CapabilityRegistry()
    registry.register(
        Capability(
            "read_status", "Synthetic", required_permissions=("status.read",), health="healthy"
        )
    )

    async def pipeline(_events, _active, authorize):
        grants.add("status.read")
        return authorize("read_status", PolicyDecision(allowed=True, reason="synthetic"), True)

    runtime = AgentRuntime(
        definitions=definitions,
        runs=AgentRunStore(root=tmp_path),
        engine=TurnEngine(),
        registry=registry,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
        read_permissions=lambda _owner: frozenset(grants),
        pipeline=pipeline,
    )
    _, old = await runtime.invoke(
        definition.agent_id, _context(), workspace_scope=definition.workspace_scope
    )
    assert old.denied and old.reason == "principal_permission_denied"
    _, new = await runtime.invoke(
        definition.agent_id, _context(), workspace_scope=definition.workspace_scope
    )
    assert new.allowed


async def test_agent_runtime_cancellation_stays_owner_scoped(tmp_path: Path) -> None:
    class TrackingRuns(AgentRunStore):
        admitted = None

        def start(self, *args, **kwargs):
            self.admitted = super().start(*args, **kwargs)
            return self.admitted

    scope = "private-workspace"
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = TrackingRuns(root=tmp_path)
    ready = asyncio.Event()
    release = asyncio.Event()

    async def pipeline(events, _definition, _authorize):
        ready.set()
        await release.wait()
        events.context.cancellation.raise_if_cancelled()
        return "response"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(clock=lambda: 10_000_000),
        registry=CapabilityRegistry(),
        read_workspaces=lambda user: frozenset({scope}) if user == OWNER else frozenset(),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    task = asyncio.create_task(
        runtime.invoke(definition.agent_id, _context(), workspace_scope=scope)
    )
    await asyncio.wait_for(ready.wait(), timeout=2)
    assert runs.admitted is not None
    run_id = runs.admitted.run_id
    try:
        assert not runtime.cancel(run_id, actor_user_id=OTHER, workspace_scope=scope)
        assert not runtime.cancel(run_id, actor_user_id=OWNER, workspace_scope="other")
        assert runtime.cancel(run_id, actor_user_id=OWNER, workspace_scope=scope)
    finally:
        release.set()
        with pytest.raises(TurnCancelledError):
            await asyncio.wait_for(task, timeout=2)
    stored = runs.get(run_id, actor_user_id=OWNER, workspace_scope=scope)
    assert stored is not None and stored.status is AgentRunStatus.CANCELLED


async def test_duplicate_canonical_turn_does_not_persist_unstarted_agent_run(tmp_path, monkeypatch):
    definition = _definition()
    scope = definition.workspace_scope
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    start = Mock(wraps=runs.start)
    monkeypatch.setattr(runs, "start", start)
    engine = TurnEngine()
    context = _context()
    ready = asyncio.Event()
    release = asyncio.Event()

    async def ordinary_turn(_events):
        ready.set()
        await release.wait()

    async def pipeline(*_args):
        pytest.fail("agent pipeline ran inside another active turn")

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=engine,
        registry=CapabilityRegistry(),
        read_workspaces=lambda _owner: frozenset({scope}),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    active = asyncio.create_task(engine.execute_async(context, ordinary_turn))
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
        with pytest.raises(RuntimeError, match="already active"):
            await runtime.invoke(definition.agent_id, context, workspace_scope=scope)
        start.assert_not_called()

        cancelled = _context()
        cancelled.cancellation.cancel("caller_cancelled")
        with pytest.raises(TurnCancelledError):
            await runtime.invoke(definition.agent_id, cancelled, workspace_scope=scope)
        start.assert_not_called()
    finally:
        release.set()
        await asyncio.wait_for(active, timeout=2)
        runs.close()


@pytest.mark.parametrize("retire_at", ["before_workspace", "during_workspace"])
async def test_desktop_agent_stops_live_reads_after_visit_retirement(
    tmp_path, monkeypatch, retire_at
):
    definition = _definition()
    scope = definition.workspace_scope
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    current = True
    pipeline_started = False
    reads = []
    get_definition = definitions.get

    def read_definition(*args, **kwargs):
        if pipeline_started:
            reads.append("definition")
        return get_definition(*args, **kwargs)

    def read_workspaces(_owner):
        nonlocal current
        if pipeline_started:
            reads.append("workspace")
            if retire_at == "during_workspace":
                current = False
        return frozenset({scope})

    async def pipeline(_events, _definition, _authorize):
        nonlocal current, pipeline_started
        pipeline_started = True
        if retire_at == "before_workspace":
            current = False
        return "synthetic reply"

    monkeypatch.setattr(definitions, "get", read_definition)
    runs = AgentRunStore(root=tmp_path)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=read_workspaces,
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    try:
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await runtime.invoke(
                definition.agent_id,
                _context(source="electron"),
                workspace_scope=scope,
                is_current_desktop_visit=lambda: current,
            )
        assert reads == (["workspace"] if retire_at == "during_workspace" else [])
    finally:
        runs.close()


async def test_agent_tool_dispatch_checks_live_policy_and_attempt_budget(tmp_path: Path) -> None:
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = _definition(
        resource_policy={"max_tool_calls": 3},
        capability_bindings=(
            {"capability_id": "read_status", "effect": "allow"},
            {"capability_id": "needs_approval", "effect": "allow", "requires_approval": True},
            {"capability_id": "write_status", "effect": "allow"},
        ),
    )
    definitions.save(definition, actor_user_id=OWNER)
    calls: list[str | None] = []
    workspaces = {definition.workspace_scope}
    action_ids: list[str] = []

    def read_status(*, _user_id=None):
        calls.append(_user_id)
        if len(calls) == 1:
            raise ConnectionError("synthetic transient error")
        return "ready"

    tools = ToolRegistry()
    tools.register(Tool("read_status", "Read synthetic status", [], [], read_status))
    tools.register(Tool("unbound", "Unbound synthetic tool", [], [], read_status))
    tools.register(Tool("needs_approval", "Approval test tool", [], [], read_status))
    tools.register(
        Tool("write_status", "Synthetic write", [], [], read_status, operation="mutation")
    )
    dispatcher = ToolDispatcher(tools)
    foreign = ToolRegistry(capability_registry=tools.capability_registry)
    foreign.register(Tool("read_status", "Read synthetic status", [], [], read_status))
    foreign_dispatcher = ToolDispatcher(foreign)

    async def pipeline(_events, _definition, _authorize):
        owner = {"user_id": OWNER}
        for name in ("write_status", "unbound", "needs_approval"):
            assert dispatcher.dispatch(name, {}, owner).status == "denied"
        assert foreign_dispatcher.dispatch("read_status", {}, owner).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OTHER}).status == "denied"
        assert dispatcher.dispatch("read_status", {"_user_id": OTHER}, owner).status == "denied"
        assert (
            dispatcher.dispatch("read_status", {}, {**owner, "confirmed": True}).status == "denied"
        )

        workspaces.clear()
        assert dispatcher.dispatch("read_status", {}, owner).status == "denied"
        workspaces.add(definition.workspace_scope)
        result = await asyncio.to_thread(dispatcher.dispatch, "read_status", {}, owner)
        assert result.output == "ready" and result.success
        assert calls == [OWNER, OWNER]
        action_ids.append(result.request_id)
        last = dispatcher.dispatch("read_status", {}, owner)
        assert last.success
        action_ids.append(last.request_id)
        assert dispatcher.dispatch("read_status", {}, owner).status == "denied"
        assert calls == [OWNER, OWNER, OWNER]

    runtime = AgentRuntime(
        definitions=definitions,
        runs=AgentRunStore(root=tmp_path),
        engine=TurnEngine(clock=lambda: 10_000_000),
        registry=tools.capability_registry,
        tools=tools,
        read_workspaces=lambda _owner: frozenset(workspaces),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    run, _ = await runtime.invoke(
        definition.agent_id, _context(), workspace_scope=definition.workspace_scope
    )
    assert run.status is AgentRunStatus.COMPLETED
    assert dispatcher.dispatch("unbound", {}, {"user_id": OWNER}).success
    reopened = AgentRunStore(root=tmp_path)
    assert reopened.action_ids(
        run.run_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
    ) == tuple(action_ids)
    assert (
        reopened.action_ids(
            run.run_id, actor_user_id=OTHER, workspace_scope=definition.workspace_scope
        )
        == ()
    )
    assert reopened.action_ids(run.run_id, actor_user_id=OWNER, workspace_scope="foreign") == ()
    assert reopened.recent_for_agent(
        definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
    ) == (
        (run, 2, (ActionState.COMPLETED, ActionState.COMPLETED), None),
    )
    assert (
        reopened.recent_for_agent(
            definition.agent_id, actor_user_id=OTHER, workspace_scope=definition.workspace_scope
        )
        == ()
    )
    assert (
        reopened.recent_for_agent(
            definition.agent_id, actor_user_id=OWNER, workspace_scope="foreign"
        )
        == ()
    )


def test_agent_plan_action_ids_require_the_current_desktop_run(tmp_path: Path) -> None:
    definition = _definition()
    with closing(AgentRunStore(root=tmp_path)) as runs:
        api = runs.start(definition, _context(), workspace_scope=definition.workspace_scope)
        desktop = runs.start(
            definition, _context(source="electron"), workspace_scope=definition.workspace_scope
        )
        with pytest.raises(PermissionError, match="private desktop agent run"):
            runs.record_action(api, f"{api.run_id}:clock")
        with pytest.raises(ValueError, match="generated tool action ID"):
            runs.record_action(desktop, f"{api.run_id}:clock")
        runs.record_action(desktop, f"{desktop.run_id}:clock")
        assert runs.action_ids(
            desktop.run_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
        ) == (f"{desktop.run_id}:clock",)


def test_agent_action_outcome_migrates_without_inventing_past_evidence(tmp_path: Path) -> None:
    definition = _definition()
    run = AgentRunStore(root=tmp_path)
    admitted = run.start(definition, _context(), workspace_scope=definition.workspace_scope)
    action_id = "tool_" + "1" * 32
    run.record_action(admitted, action_id)
    key = {"actor_user_id": OWNER, "workspace_scope": definition.workspace_scope}
    path = tmp_path / OWNER / "agents" / "runs.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("ALTER TABLE agent_run_actions DROP COLUMN outcome")
    assert run.recent_for_agent(definition.agent_id, **key) == ((admitted, 1, None, None),)
    with closing(sqlite3.connect(path)) as connection:
        assert "outcome" not in {
            row[1] for row in connection.execute("PRAGMA table_info(agent_run_actions)")
        }

    pending_id = "tool_" + "2" * 32
    run.record_action(admitted, pending_id)
    unrelated_turn = replace(admitted, turn_id=_context().turn_id)
    run.record_action_outcome(
        unrelated_turn, lifecycle_from_legacy_status("verified", action_id=pending_id)
    )
    run.record_action_outcome(
        admitted, lifecycle_from_legacy_status("verified", action_id="tool_" + "3" * 32)
    )
    run.record_action_outcome(
        admitted, lifecycle_from_legacy_status("attempted_unverified", action_id=pending_id)
    )
    run.record_action_outcome(
        admitted, lifecycle_from_legacy_status("verified", action_id=pending_id)
    )
    run.close()
    assert AgentRunStore(root=tmp_path).recent_for_agent(definition.agent_id, **key) == (
        (admitted, 2, (None, ActionState.UNVERIFIED), None),
    )


@pytest.mark.parametrize("target", ["owner", "database", "sidecar", "holder_directory", "holder"])
def test_agent_run_admission_refuses_redirected_journal_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    definition = _definition()
    with closing(AgentRunStore(root=tmp_path)) as runs:
        owner = tmp_path / OWNER
        agents = owner / "agents"
        holders = agents / "holders"
        redirected = {
            "owner": owner,
            "database": agents / "runs.sqlite3",
            "sidecar": agents / "runs.sqlite3-wal",
            "holder_directory": holders,
            "holder": holders / f"{runs.holder_id}.lock",
        }[target]
        monkeypatch.setattr("rex.agents.run.is_redirected_path", lambda path: path == redirected)

        with pytest.raises(OSError, match="redirected"):
            runs.start(definition, _context(), workspace_scope=definition.workspace_scope)
        assert not (agents / "runs.sqlite3").exists()
        assert not holders.exists()


def test_agent_run_rolls_back_admission_if_journal_path_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition()
    context = _context()
    redirected = False
    path = tmp_path / OWNER / "agents" / "runs.sqlite3"

    def retire_storage() -> None:
        nonlocal redirected
        redirected = True

    monkeypatch.setattr(
        "rex.agents.run.is_redirected_path", lambda entry: entry == path and redirected
    )
    with closing(AgentRunStore(root=tmp_path)) as runs, pytest.raises(OSError, match="redirected"):
        runs.start(
            definition,
            context,
            workspace_scope=definition.workspace_scope,
            check_admission=retire_storage,
        )

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM agent_runs").fetchone() == (0,)


def test_agent_run_orphan_recovery_does_not_trust_redirected_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition()
    with closing(AgentRunStore(root=tmp_path)) as runs:
        admitted = runs.start(definition, _context(), workspace_scope=definition.workspace_scope)
        holder = tmp_path / OWNER / "agents" / "holders" / f"{runs.holder_id}.lock"

    with closing(AgentRunStore(root=tmp_path)) as recovered:
        monkeypatch.setattr("rex.agents.run.is_redirected_path", lambda path: path == holder)
        assert recovered.reconcile_interrupted(actor_user_id=OWNER) == ()
        observed = recovered.get(
            admitted.run_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
        )
        assert observed == admitted
        assert holder.is_file()


@pytest.mark.parametrize(
    "path_kind", ["root", "owner", "agents", "database", "journal", "wal", "shm", "during_read"]
)
def test_agent_history_refuses_redirected_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_kind: str
) -> None:
    import rex.agents.run as run_module

    definition = _definition()
    with closing(AgentRunStore(root=tmp_path)) as runs:
        runs.start(definition, _context(), workspace_scope=definition.workspace_scope)

    owner = tmp_path / OWNER
    directory = owner / "agents"
    database = directory / "runs.sqlite3"
    paths = {
        "root": tmp_path,
        "owner": owner,
        "agents": directory,
        "database": database,
        "journal": directory / "runs.sqlite3-journal",
        "wal": directory / "runs.sqlite3-wal",
        "shm": directory / "runs.sqlite3-shm",
    }
    redirected = paths.get(path_kind)
    connects = 0
    connect = sqlite3.connect

    def observed_connect(*args, **kwargs):
        nonlocal connects
        connects += 1
        return connect(*args, **kwargs)

    def read_columns(connection):
        nonlocal redirected
        redirected = directory
        return action_columns(connection)

    action_columns = AgentRunStore._action_columns
    if path_kind == "during_read":
        monkeypatch.setattr(AgentRunStore, "_action_columns", staticmethod(read_columns))
    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    monkeypatch.setattr(
        run_module, "is_redirected_path", lambda path: path == redirected, raising=False
    )
    with closing(AgentRunStore(root=tmp_path)) as runs, pytest.raises(OSError, match="redirected"):
        runs.recent_for_agent(
            definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
        )
    assert connects == (1 if path_kind == "during_read" else 0)


@pytest.mark.parametrize("retire_at", ["before_open", "action_schema"])
def test_agent_history_stops_private_reads_on_visit_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire_at: str
) -> None:
    definition = _definition()
    with closing(AgentRunStore(root=tmp_path)) as runs:
        admitted = runs.start(definition, _context(), workspace_scope=definition.workspace_scope)
        runs.record_action(admitted, "tool_" + "a" * 32)

    active = retire_at != "before_open"
    queries = []
    opened = []
    connect = sqlite3.connect
    read_columns = AgentRunStore._action_columns

    def observed_connect(*args, **kwargs):
        opened.append(True)
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(queries.append)
        return connection

    def retiring_columns(connection):
        nonlocal active
        result = read_columns(connection)
        active = False
        return result

    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    monkeypatch.setattr(AgentRunStore, "_action_columns", staticmethod(retiring_columns))
    with closing(AgentRunStore(root=tmp_path)) as runs, pytest.raises(PermissionError):
        runs.recent_for_agent(
            definition.agent_id,
            actor_user_id=OWNER,
            workspace_scope=definition.workspace_scope,
            is_current_visit=lambda: active,
        )
    assert len(opened) == (1 if retire_at == "action_schema" else 0)
    assert not any("SELECT COUNT(*) FROM agent_run_actions" in query for query in queries)


@pytest.mark.parametrize("read_retries", [0, 1])
async def test_agent_dispatch_uses_the_read_retry_limit(tmp_path: Path, read_retries: int) -> None:
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = _definition(retry_policy={"max_read_retries": read_retries})
    definitions.save(definition, actor_user_id=OWNER)
    attempts = 0

    def read_status():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("synthetic transient error")
        return "ready"

    tools = ToolRegistry()
    tools.register(Tool("read_status", "Read synthetic status", [], [], read_status))
    dispatcher = ToolDispatcher(tools)

    async def pipeline(_events, _definition, _authorize):
        return dispatcher.dispatch("read_status", {}, {"user_id": OWNER})

    runtime = AgentRuntime(
        definitions=definitions,
        runs=AgentRunStore(root=tmp_path),
        engine=TurnEngine(clock=lambda: 10_000_000),
        registry=tools.capability_registry,
        tools=tools,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    _, result = await runtime.invoke(
        definition.agent_id, _context(), workspace_scope=definition.workspace_scope
    )
    assert attempts == 1 + read_retries
    assert result.status == ("completed" if read_retries else "failed")


async def test_agent_retry_rechecks_revocation_and_closed_scope(tmp_path: Path) -> None:
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = _definition()
    definitions.save(definition, actor_user_id=OWNER)
    calls = []
    tools = ToolRegistry()

    def revoke_on_first_attempt():
        calls.append("called")
        definitions.save(
            replace(definition, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
        )
        raise ConnectionError("synthetic transient error")

    tools.register(Tool("read_status", "Read synthetic status", [], [], revoke_on_first_attempt))
    dispatcher = ToolDispatcher(tools)
    owner = {"user_id": OWNER}
    release = asyncio.Event()

    async def late_dispatch():
        await release.wait()
        return dispatcher.dispatch("read_status", {}, owner)

    async def pipeline(_events, _definition, _authorize):
        assert dispatcher.dispatch("read_status", {}, owner).status == "denied"
        assert calls == ["called"]
        definitions.save(definition, actor_user_id=OWNER)
        return asyncio.create_task(late_dispatch())

    runtime = AgentRuntime(
        definitions=definitions,
        runs=AgentRunStore(root=tmp_path),
        engine=TurnEngine(clock=lambda: 10_000_000),
        registry=tools.capability_registry,
        tools=tools,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    _, late = await runtime.invoke(
        definition.agent_id, _context(), workspace_scope=definition.workspace_scope
    )
    release.set()
    assert (await asyncio.wait_for(late, timeout=2)).status == "denied"
    assert calls == ["called"]


@pytest.mark.parametrize(
    "change", ["permission_revoked", "tool_replaced", "permission_revoked_during_review"]
)
async def test_agent_tool_rechecks_authority_after_journaling(tmp_path, monkeypatch, change):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = _definition()
    definitions.save(definition, actor_user_id=OWNER)
    calls = []
    permissions = {"status.read"}
    monkeypatch.setattr("rex.permissions.get_permissions", lambda _owner: list(permissions))
    tools = ToolRegistry()
    original = tools.register(
        Tool(
            "read_status",
            "Read synthetic status",
            [],
            [],
            lambda: calls.append("read"),
            required_permissions=("status.read",),
        )
    )
    dispatcher = ToolDispatcher(tools)
    runs = AgentRunStore(root=tmp_path)
    record_action = runs.record_action
    journaled = False
    replaced = False

    def record_then_arm(*args):
        nonlocal journaled
        record_action(*args)
        journaled = True

    def read_permissions(_owner):
        nonlocal replaced
        if journaled:
            if change == "permission_revoked":
                permissions.clear()
            elif change == "tool_replaced" and not replaced:
                tools.register(
                    replace(original, handler=lambda: calls.append("replacement")), replace=True
                )
                replaced = True
        return frozenset(permissions)

    monkeypatch.setattr(runs, "record_action", record_then_arm)

    def review_registration(candidate):
        if journaled:
            permissions.clear()
        return candidate is original

    async def pipeline(_events, _definition, _authorize):
        return dispatcher.dispatch(
            "read_status",
            {},
            {"user_id": OWNER},
            registration_guard=(
                review_registration if change == "permission_revoked_during_review" else None
            ),
        ).status

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        tools=tools,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
        read_permissions=read_permissions,
        pipeline=pipeline,
    )
    try:
        _, status = await runtime.invoke(
            definition.agent_id, _context(), workspace_scope=definition.workspace_scope
        )
        assert status == "denied"
        assert journaled
        assert replaced == (change == "tool_replaced")
        assert bool(permissions) == (change == "tool_replaced")
        assert calls == []
    finally:
        runs.close()


@pytest.mark.parametrize(
    "change",
    [
        "permission_revoked",
        "tool_replaced",
        "tool_disabled",
        "tool_disabled_during_final_scope_check",
        "policy_unavailable",
        None,
    ],
)
async def test_agent_read_rechecks_authority_after_recording_outcome(tmp_path, monkeypatch, change):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = _definition()
    definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    tools = ToolRegistry()
    permissions = {"status.read"}
    policy_unavailable = False
    outcome_writes = []
    calls = []

    def read_status():
        calls.append("read")
        return {"status": "completed", "message": "synthetic private result"}

    original = tools.register(
        Tool(
            "read_status",
            "Read synthetic status",
            [],
            [],
            read_status,
            required_permissions=("status.read",),
        )
    )
    dispatcher = ToolDispatcher(tools)
    record_outcome = runs.record_action_outcome
    disable_during_scope_check = False

    def intersect_then_arm(*args, **kwargs):
        nonlocal disable_during_scope_check
        decision = intersect_agent_policy(*args, **kwargs)
        if change == "tool_disabled_during_final_scope_check" and outcome_writes:
            assert decision.allowed
            disable_during_scope_check = True
        return decision

    def read_workspaces(_owner):
        if disable_during_scope_check:
            tools.capability_registry.update_runtime_state("read_status", enabled=False)
        return frozenset({definition.workspace_scope})

    def record_then_change(run, lifecycle):
        nonlocal policy_unavailable
        outcome_writes.append(lifecycle)
        record_outcome(run, lifecycle)
        if change == "permission_revoked":
            permissions.clear()
        elif change == "tool_replaced":
            tools.register(replace(original), replace=True)
        elif change == "tool_disabled":
            tools.capability_registry.update_runtime_state("read_status", enabled=False)
        elif change == "policy_unavailable":
            policy_unavailable = True

    def read_permissions(_owner):
        if policy_unavailable:
            raise OSError("synthetic unavailable permissions store")
        return frozenset(permissions)

    monkeypatch.setattr(
        "rex.permissions.get_permissions", lambda owner: list(read_permissions(owner))
    )
    monkeypatch.setattr(runs, "record_action_outcome", record_then_change)
    monkeypatch.setattr("rex.agents.runtime.intersect_agent_policy", intersect_then_arm)

    async def pipeline(_events, _definition, _authorize):
        return dispatcher.dispatch("read_status", {}, {"user_id": OWNER})

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        tools=tools,
        read_workspaces=read_workspaces,
        read_permissions=read_permissions,
        pipeline=pipeline,
    )
    try:
        run, result = await runtime.invoke(
            definition.agent_id, _context(), workspace_scope=definition.workspace_scope
        )
        assert calls == ["read"]
        assert len(outcome_writes) == 1
        assert disable_during_scope_check == (change == "tool_disabled_during_final_scope_check")
        assert result.request_id == outcome_writes[0].correlation.action_id
        assert runs.recent_for_agent(
            definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
        ) == (
            (run, 1, (ActionState.COMPLETED,), None),
        )
        if change is None:
            assert result.status == "completed"
            assert result.output["message"] == "synthetic private result"
        else:
            assert result.status == "denied"
            assert result.output is None
            assert "synthetic private result" not in result.detail
    finally:
        runs.close()


@pytest.mark.parametrize(
    "expires_at",
    ["journal", "handler", "normalization", "handler_timeout", "outcome_journal", None],
)
async def test_agent_read_respects_the_tool_deadline(tmp_path, monkeypatch, expires_at):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = _definition(resource_policy={"max_wall_seconds": 300})
    definitions.save(definition, actor_user_id=OWNER)
    # Keep the enclosing turn active while exercising the separate tool clock.
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: 1_000_000)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", lambda: 1_000_000)
    finished = Event()
    clock = 0.0
    calls = []
    caller_thread = get_ident()
    expired_policy_reads = []
    dispatching = False

    def monotonic():
        nonlocal clock
        if expires_at == "handler_timeout" and calls:
            clock += 0.125
        return clock

    class ObservedExecutor(futures.ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            future.add_done_callback(lambda _future: finished.set())
            if expires_at == "handler_timeout":
                assert isinstance(future.exception(timeout=10), TimeoutError)
            return future

    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr(
        execution,
        "concurrent",
        SimpleNamespace(
            futures=SimpleNamespace(
                ThreadPoolExecutor=ObservedExecutor, TimeoutError=TimeoutError, wait=futures.wait
            )
        ),
    )

    def read_status():
        nonlocal clock
        calls.append("read")
        if expires_at == "handler":
            clock = 1.0
        if expires_at == "handler_timeout":
            raise TimeoutError("synthetic tool timeout")
        return "ready"

    normalize = execution.ToolExecutionLifecycle._normalize_handler_result

    def normalize_then_expire(output):
        nonlocal clock
        result = normalize(output)
        if expires_at == "normalization":
            clock = 1.0
        return result

    monkeypatch.setattr(
        execution.ToolExecutionLifecycle,
        "_normalize_handler_result",
        staticmethod(normalize_then_expire),
    )

    tools = ToolRegistry()
    tools.register(Tool("read_status", "Read synthetic status", [], [], read_status))
    dispatcher = ToolDispatcher(tools, config=SimpleNamespace(tool_timeout_seconds=1.0))
    runs = AgentRunStore(root=tmp_path)
    record_action = runs.record_action

    def record_then_expire(*args):
        nonlocal clock
        record_action(*args)
        if expires_at == "journal":
            clock = 1.0

    monkeypatch.setattr(runs, "record_action", record_then_expire)

    record_outcome = runs.record_action_outcome

    def record_outcome_then_expire(*args):
        nonlocal clock
        record_outcome(*args)
        if expires_at == "outcome_journal":
            clock = 1.0

    monkeypatch.setattr(runs, "record_action_outcome", record_outcome_then_expire)

    def read_workspaces(_owner):
        if clock >= 1.0 and (
            (expires_at == "journal" and get_ident() != caller_thread)
            or (expires_at in {"normalization", "outcome_journal"} and dispatching)
        ):
            expired_policy_reads.append("workspace")
        return frozenset({definition.workspace_scope})

    async def pipeline(_events, _definition, _authorize):
        nonlocal dispatching
        dispatching = True
        try:
            result = dispatcher.dispatch("read_status", {}, {"user_id": OWNER})
        finally:
            dispatching = False
        assert finished.wait(timeout=10)
        return result

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        tools=tools,
        read_workspaces=read_workspaces,
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    try:
        run, result = await runtime.invoke(
            definition.agent_id, _context(), workspace_scope=definition.workspace_scope
        )
        assert calls == ([] if expires_at == "journal" else ["read"])
        if expires_at is None:
            assert result.status == "completed"
            assert result.output == "ready"
        else:
            assert result.status == "failed"
            assert result.error == (
                "Tool result arrived after its deadline"
                if expires_at == "outcome_journal"
                else "Execution timed out"
            )
            assert result.output is None
        if expires_at in {"outcome_journal", None}:
            history = runs.recent_for_agent(
                definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
            )
            assert history == ((run, 1, (ActionState.COMPLETED,), None),)
        assert expired_policy_reads == []
        if expires_at == "handler_timeout":
            assert clock < 1.0
    finally:
        runs.close()
