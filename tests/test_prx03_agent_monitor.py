"""Synthetic monitoring admission and tool-time grant checks."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from rex.agents.run import AgentOccurrenceClaimed, AgentRunStatus, AgentRunStore
from rex.agents.runtime import AgentRuntime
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
@pytest.mark.parametrize("when", ["engine_admission", "journal_write"])
async def test_revocation_before_durable_admission_leaves_occurrence_unclaimed(tmp_path, when):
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

    def revoke_before_claim(phase):
        nonlocal revoke_on_admission
        if revoke_on_admission and when == phase:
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
        def _connect(self, owner):
            with super()._connect(owner) as connection:
                revoke_before_claim("journal_write")
                yield connection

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
        )

    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        await invoke()
    assert observed == []
    with runs._connect(OWNER) as db:
        assert db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0] == 0
    grant_monitoring()
    _, result = await invoke()
    assert result == "ready"
    assert observed == ["invoked"]
