"""Synthetic monitoring admission and tool-time grant checks."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic_ns

import pytest

from rex.agents.run import AgentOccurrenceClaimed, AgentRunStatus, AgentRunStore
from rex.agents.runtime import (
    AgentAdmissionDenied,
    AgentMonitorAdmissionCancelled,
    AgentMonitorGrantDenied,
    AgentRuntime,
)
from rex.agents.store import AgentDefinitionStore
from rex.proactivity.unattended import UnattendedAuthority, UnattendedGrantStore, UnattendedKind
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import ResponseMode
from rex.runtime.turn_engine import TurnEngine
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _context, _definition


async def test_monitor_grant_must_match_owner_source_and_remain_live(tmp_path):
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    tools = ToolRegistry()
    calls = []

    def read_status(*, _user_id):
        calls.append(_user_id)
        return "ready"

    tools.register(Tool("read_status", "Synthetic status", [], [], read_status))
    dispatcher = ToolDispatcher(tools)

    async def pipeline(_events, _definition, _authorize):
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        assert authority.revoke(owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id)
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).status == "denied"
        return "stale reply"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
        read_permissions=lambda _owner: frozenset(),
        tools=tools,
        unattended_authority=authority,
        pipeline=pipeline,
    )
    context = replace(_context(), response_mode=ResponseMode.AUTOMATION)
    args = {
        "workspace_scope": definition.workspace_scope,
        "trigger_id": "synthetic-schedule",
        "due_at": datetime(2026, 11, 22, 16, tzinfo=UTC),
    }
    with pytest.raises(PermissionError, match="explicit owner authorization"):
        await runtime.invoke(
            definition.agent_id, context, workspace_scope=definition.workspace_scope
        )
    with pytest.raises(PermissionError, match="unavailable"):
        await runtime.invoke_unattended_monitor(
            definition.agent_id, _context(), source="schedule", **args
        )

    authority.grant(
        owner_user_id=OTHER,
        actor_user_id=OTHER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    with pytest.raises(PermissionError, match="grant denied"):
        await runtime.invoke_unattended_monitor(
            definition.agent_id, context, source="schedule", **args
        )
    grant = authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    with pytest.raises(PermissionError, match="grant denied"):
        await runtime.invoke_unattended_monitor(
            definition.agent_id, context, source="webhook", **args
        )
    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        await runtime.invoke_unattended_monitor(
            definition.agent_id, context, source="schedule", **args
        )
    assert calls == [OWNER]
    with runs._connect(OWNER) as connection:
        assert (
            connection.execute("SELECT status FROM agent_runs").fetchall()[0][0]
            == AgentRunStatus.CANCELLED
        )

    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    restarted_runtime = AgentRuntime(
        definitions=AgentDefinitionStore(users_data_dir=tmp_path),
        runs=AgentRunStore(root=tmp_path),
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
        read_permissions=lambda _owner: frozenset(),
        tools=tools,
        unattended_authority=UnattendedAuthority(UnattendedGrantStore(root=tmp_path)),
        pipeline=pipeline,
    )
    with pytest.raises(AgentOccurrenceClaimed):
        await restarted_runtime.invoke_unattended_monitor(
            definition.agent_id,
            replace(_context(), response_mode=ResponseMode.AUTOMATION),
            **{**args, "due_at": args["due_at"].astimezone(timezone(timedelta(hours=-6)))},
            source="schedule",
        )
    assert calls == [OWNER]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case, expected_error",
    [
        (" Calendar ", AgentMonitorGrantDenied),
        ("stale-schedule", AgentAdmissionDenied),
        ("schedule-store-failed", AgentAdmissionDenied),
        ("revoked-at-schedule-check", AgentMonitorAdmissionCancelled),
    ],
)
async def test_unreviewed_monitor_cannot_read_live_permissions_or_claim(
    tmp_path, case, expected_error
):
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    calendar = case == " Calendar "
    source = case if calendar else "schedule"
    grant = authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source=source,
        lifetime=timedelta(hours=1),
    )
    permission_reads = []

    def read_permissions(owner):
        permission_reads.append(owner)
        return frozenset()

    def check_schedule(_definition):
        if case == "schedule-store-failed":
            raise OSError("fixture schedule store unavailable")
        if case == "revoked-at-schedule-check":
            assert authority.revoke(
                owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
            )
            return True
        return calendar

    async def pipeline(*_args):
        return "ran without an exact review"

    runs = AgentRunStore(root=tmp_path)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=ToolRegistry().capability_registry,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
        read_permissions=read_permissions,
        unattended_authority=authority,
        pipeline=pipeline,
    )
    with pytest.raises(expected_error):
        await runtime.invoke_unattended_monitor(
            definition.agent_id,
            replace(_context(), response_mode=ResponseMode.AUTOMATION),
            workspace_scope=definition.workspace_scope,
            source=source,
            trigger_id="synthetic-registration",
            due_at=datetime(2026, 11, 24, 13, tzinfo=UTC),
            check_schedule=check_schedule,
        )
    assert permission_reads == []
    with runs._connect(OWNER) as db:
        assert db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0] == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "when, retire_registration",
    [
        ("engine_admission", False),
        ("journal_write", False),
        ("journal_commit", False),
        ("journal_commit", True),
    ],
)
async def test_revocation_before_durable_admission_leaves_occurrence_unclaimed(
    tmp_path, monkeypatch, when, retire_registration
):
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    tools = ToolRegistry()

    def grant_monitoring():
        return authority.grant(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind=UnattendedKind.MONITOR,
            source="schedule",
            lifetime=timedelta(hours=1),
        )

    grant = grant_monitoring()
    revoke_on_admission = True
    retrying = False
    private_path = definitions.path_for(OWNER, definition.agent_id)
    read_text = Path.read_text

    def require_authorized_read(path, *args, **kwargs):
        if path == private_path:
            assert (
                revoke_on_admission or retrying
            ), "a revoked monitor reopened its private definition"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", require_authorized_read)

    def revoke_before_claim(phase):
        nonlocal revoke_on_admission
        if revoke_on_admission and when == phase:
            if not retire_registration:
                assert authority.revoke(
                    owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
                )
            revoke_on_admission = False

    class AdmissionEngine(TurnEngine):
        async def execute_async(self, context, operation, *, on_event=None):
            async def run(events):
                revoke_before_claim("engine_admission")
                return await operation(events)

            return await super().execute_async(context, run, on_event=on_event)

    class AdmissionStore(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as connection:
                revoke_before_claim("journal_write")
                yield connection
                revoke_before_claim("journal_commit")

    runs = AdmissionStore(root=tmp_path)
    observed = []

    async def pipeline(_events, _definition, _authorize):
        observed.append("invoked")
        return "ready"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=AdmissionEngine(),
        registry=tools.capability_registry,
        read_workspaces=lambda _: frozenset({definition.workspace_scope}),
        read_permissions=lambda _: frozenset(),
        unattended_authority=authority,
        pipeline=pipeline,
    )

    async def invoke():
        return await runtime.invoke_unattended_monitor(
            definition.agent_id,
            replace(_context(), response_mode=ResponseMode.AUTOMATION),
            workspace_scope=definition.workspace_scope,
            source="schedule",
            trigger_id="verified-schedule",
            due_at=datetime(2026, 11, 24, 13, tzinfo=UTC),
            check_schedule=lambda _: not retire_registration or revoke_on_admission or retrying,
        )

    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        await invoke()
    assert observed == []
    with runs._connect(OWNER) as db:
        assert db.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0] == 0
    if not retire_registration:
        grant_monitoring()
    retrying = True
    _, result = await invoke()
    assert result == "ready"
    assert observed == ["invoked"]


@pytest.mark.anyio
@pytest.mark.parametrize("interrupt", ["cancel", "deadline"])
async def test_interruption_during_journal_insert_leaves_occurrence_unclaimed(
    tmp_path, monkeypatch, interrupt
):
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    context = replace(_context(), response_mode=ResponseMode.AUTOMATION)
    clock_offset = 0
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: monotonic_ns() + clock_offset)
    reason = "test_cancelled" if interrupt == "cancel" else "agent_deadline_exceeded"
    pipeline_calls = []

    async def pipeline(_events, _definition, _authorize):
        pipeline_calls.append("invoked")
        return "ready"

    def interrupt_insert(statement):
        nonlocal clock_offset
        if not statement.startswith("INSERT INTO agent_runs"):
            return
        if interrupt == "deadline":
            clock_offset = 3_600_000_000_000
        else:
            context.cancellation.cancel("test_cancelled")

    class CancellingStore(AgentRunStore):
        interrupt = True

        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as connection:
                if self.interrupt:
                    connection.set_trace_callback(interrupt_insert)
                yield connection

    registry = ToolRegistry().capability_registry
    with closing(CancellingStore(root=tmp_path)) as runs:
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=registry,
            read_workspaces=lambda _: frozenset({definition.workspace_scope}),
            read_permissions=lambda _: frozenset(),
            unattended_authority=authority,
            pipeline=pipeline,
        )
        args = {
            "workspace_scope": definition.workspace_scope,
            "trigger_id": "synthetic-schedule",
            "due_at": datetime(2026, 11, 24, 13, tzinfo=UTC),
            "source": "schedule",
        }
        with pytest.raises(AgentMonitorAdmissionCancelled, match=reason):
            await runtime.invoke_unattended_monitor(definition.agent_id, context, **args)
        assert pipeline_calls == []
        with runs._connect(OWNER) as connection:
            assert connection.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 0
            assert (
                connection.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0]
                == 0
            )

        runs.interrupt = False
        clock_offset = 0
        retry = replace(_context(), response_mode=ResponseMode.AUTOMATION)
        finished, result = await runtime.invoke_unattended_monitor(
            definition.agent_id, retry, **args
        )
        assert finished.status is AgentRunStatus.COMPLETED
        assert result == "ready"
        assert pipeline_calls == ["invoked"]


@pytest.mark.anyio
@pytest.mark.parametrize("retire_during", ["workspace", "path", "live_path"])
async def test_revoked_monitor_cannot_open_private_definition(tmp_path, monkeypatch, retire_during):
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    private_path = definitions.path_for(OWNER, definition.agent_id)
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    grant = authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    check_path = definitions._check_path
    read_text = Path.read_text
    opened_after_revocation = False
    revoked = False
    live = False

    class LiveEngine(TurnEngine):
        async def execute_async(self, context, operation, *, on_event=None):
            nonlocal live
            live = True
            return await super().execute_async(context, operation, on_event=on_event)

    def revoke(phase):
        nonlocal revoked
        if phase == retire_during and not revoked:
            assert authority.revoke(
                owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
            )
            revoked = True

    def check_and_revoke(path):
        check_path(path)
        if path == private_path:
            revoke("live_path" if live else "path")

    def record_read(path, *args, **kwargs):
        nonlocal opened_after_revocation
        if path == private_path and revoked:
            opened_after_revocation = True
        return read_text(path, *args, **kwargs)

    def read_workspaces(_owner):
        revoke("workspace")
        return frozenset({definition.workspace_scope})

    def read_permissions(_owner):
        assert not revoked, "a revoked monitor read permissions"
        return frozenset()

    async def pipeline(*_args):
        pytest.fail("a revoked monitor ran the pipeline")

    monkeypatch.setattr(definitions, "_check_path", check_and_revoke)
    monkeypatch.setattr(Path, "read_text", record_read)
    runs = AgentRunStore(root=tmp_path)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=LiveEngine(),
        registry=ToolRegistry().capability_registry,
        read_workspaces=read_workspaces,
        read_permissions=read_permissions,
        unattended_authority=authority,
        pipeline=pipeline,
    )
    with pytest.raises(AgentMonitorAdmissionCancelled, match="agent_authority_changed"):
        await runtime.invoke_unattended_monitor(
            definition.agent_id,
            replace(_context(), response_mode=ResponseMode.AUTOMATION),
            workspace_scope=definition.workspace_scope,
            source="schedule",
            trigger_id="fixture-monitor-consent",
            due_at=datetime(2026, 11, 24, 13, tzinfo=UTC),
        )
    assert revoked and not opened_after_revocation
    with runs._connect(OWNER) as db:
        assert db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0] == 0
