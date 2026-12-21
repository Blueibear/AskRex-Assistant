"""Delegated runs inherit authority and pay from their parent's budgets."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from rex.agents.invocation import current_agent_invocation
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import AgentRunStatus, AgentRunStore
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore
from rex.policy import PolicyDecision
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn_engine import TurnEngine
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _context, _definition


async def test_delegation_intersects_authority_and_shares_budget(tmp_path):
    parent = _definition(
        delegation_policy={"allowed_targets": ["synthetic-child"]},
        resource_policy={"max_tool_calls": 2},
        retry_policy={"max_read_retries": 0},
    )
    child = _definition(
        agent_id="synthetic-child",
        delegation_policy={"allowed_targets": [parent.agent_id]},
        capability_bindings=(
            *parent.capability_bindings,
            {"capability_id": "child_only", "effect": "allow"},
        ),
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    for definition in (parent, child):
        definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    tools = ToolRegistry()
    calls = []
    permission_reads = []

    def read_status(*, _user_id):
        calls.append(_user_id)
        if len(calls) == 1:
            raise ConnectionError("synthetic transient read error")
        return "ready"

    for name in ("read_status", "child_only"):
        tools.register(Tool(name, "Synthetic read", [], [], read_status))
    dispatcher = ToolDispatcher(tools)
    owner = {"user_id": OWNER}
    canonical = PolicyDecision(allowed=True, reason="synthetic canonical policy")

    def read_permissions(user_id):
        permission_reads.append(user_id)
        return frozenset()

    async def pipeline(events, definition, authorize):
        if definition.agent_id == child.agent_id:
            assert events.context.user_id == OWNER
            reads_before = len(permission_reads)
            assert authorize("child_only", canonical, True).denied
            assert permission_reads[reads_before:] == [OWNER]
            assert dispatcher.dispatch("child_only", {}, owner).status == "denied"
            with pytest.raises(PermissionError, match="not authorized"):
                await runtime.delegate(parent.agent_id)
            failed = dispatcher.dispatch("read_status", {}, owner)
            assert failed.status == "failed"
            result = dispatcher.dispatch("read_status", {}, owner)
            assert result.success
            return (failed.request_id, result.request_id)
        with pytest.raises(PermissionError, match="not authorized"):
            await runtime.delegate(parent.agent_id)
        with pytest.raises(PermissionError, match="not authorized"):
            await runtime.delegate("unlisted-agent")
        with pytest.raises(PermissionError, match="authorized delegation"):
            await runtime.invoke(child.agent_id, _context(), workspace_scope=child.workspace_scope)
        delegated = await runtime.delegate(child.agent_id)
        with pytest.raises(PermissionError, match="budget exhausted"):
            await runtime.delegate(child.agent_id)
        assert dispatcher.dispatch("read_status", {}, owner).status == "denied"
        return delegated

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=lambda user: (
            frozenset({parent.workspace_scope}) if user == OWNER else frozenset()
        ),
        read_permissions=read_permissions,
        tools=tools,
        pipeline=pipeline,
    )
    with pytest.raises(PermissionError, match="live parent"):
        await runtime.delegate(child.agent_id)
    root_run, (child_run, action_ids) = await runtime.invoke(
        parent.agent_id, _context(), workspace_scope=parent.workspace_scope
    )
    assert child_run.parent_run_id == child_run.root_run_id == root_run.run_id
    assert child_run.owner_user_id == root_run.owner_user_id == OWNER
    assert child_run.turn_id != root_run.turn_id
    assert (
        runs.action_ids(
            child_run.run_id, actor_user_id=OWNER, workspace_scope=parent.workspace_scope
        )
        == action_ids
    )
    assert (
        runs.get(child_run.run_id, actor_user_id=OTHER, workspace_scope=parent.workspace_scope)
        is None
    )
    assert calls == [OWNER, OWNER]


async def test_parent_revocation_cancels_delegated_run(tmp_path):
    parent = _definition(delegation_policy={"allowed_targets": ["synthetic-child"]})
    child = _definition(agent_id="synthetic-child")
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    for definition in (parent, child):
        definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    tools = ToolRegistry()
    ready = asyncio.Event()
    finished = asyncio.Event()

    async def pipeline(_events, definition, _authorize):
        if definition.agent_id == parent.agent_id:
            return await runtime.delegate(child.agent_id)
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=lambda _owner: frozenset({parent.workspace_scope}),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    task = asyncio.create_task(
        runtime.invoke(parent.agent_id, _context(), workspace_scope=parent.workspace_scope)
    )
    child_ready = asyncio.create_task(ready.wait())
    try:
        # Admission includes two durable journal writes. Start the cancellation
        # assertion only once the child is actually running.
        done, _ = await asyncio.wait(
            (task, child_ready), timeout=10, return_when=asyncio.FIRST_COMPLETED
        )
        if task in done:
            await task
            pytest.fail("the parent run ended before the child started")
        # The signal can be set before its waiter gets an event-loop turn.
        assert ready.is_set(), "the child did not enter its pipeline"
        definitions.save(
            replace(parent, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
        )
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await asyncio.wait_for(task, timeout=3)
        await asyncio.wait_for(finished.wait(), timeout=1)
    finally:
        child_ready.cancel()
        if not task.done():
            task.cancel()
        await asyncio.gather(child_ready, task, return_exceptions=True)

    async def terminal_states():
        while True:
            with runs._connect(OWNER) as connection:
                states = connection.execute(
                    "SELECT status FROM agent_runs ORDER BY rowid"
                ).fetchall()
            if all(row[0] != AgentRunStatus.RUNNING for row in states):
                return tuple(row[0] for row in states)
            await asyncio.sleep(0.01)

    assert await asyncio.wait_for(terminal_states(), timeout=1) == (
        AgentRunStatus.CANCELLED,
        AgentRunStatus.CANCELLED,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("interruption", ["cancelled", "deadline", "revoked"])
async def test_parent_interruption_stops_child_admission_reads(tmp_path, monkeypatch, interruption):
    parent = _definition(
        delegation_policy={"allowed_targets": ["synthetic-child"]},
        resource_policy={"max_wall_seconds": 1},
    )
    child = _definition(agent_id="synthetic-child")
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    for definition in (parent, child):
        definitions.save(definition, actor_user_id=OWNER)
    context = _context()
    get_definition = definitions.get
    child_admission = False
    delegation_workspace_reads = 0
    child_definition_reads = []
    now = 1_000_000
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: now)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", lambda: now)

    def read_definition(owner, agent_id, *, actor_user_id, require_current_access=None):
        if agent_id == child.agent_id:
            child_definition_reads.append(agent_id)
        return get_definition(
            owner,
            agent_id,
            actor_user_id=actor_user_id,
            require_current_access=require_current_access,
        )

    def read_workspaces(_owner):
        nonlocal delegation_workspace_reads, now
        if child_admission:
            delegation_workspace_reads += 1
            # The first read rechecks the parent's delegation authority.
            if delegation_workspace_reads == 2:
                if interruption == "deadline":
                    now += 1_000_000_000
                elif interruption == "revoked":
                    definitions.save(
                        replace(parent, lifecycle_status=AgentLifecycle.REVOKED),
                        actor_user_id=OWNER,
                    )
                else:
                    context.cancellation.cancel("parent_cancelled")
        return frozenset({parent.workspace_scope})

    async def pipeline(_events, definition, _authorize):
        nonlocal child_admission
        assert definition.agent_id == parent.agent_id
        child_admission = True
        await runtime.delegate(child.agent_id)

    monkeypatch.setattr(definitions, "get", read_definition)
    runs = AgentRunStore(root=tmp_path)
    try:
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=ToolRegistry().capability_registry,
            read_workspaces=read_workspaces,
            read_permissions=lambda _owner: frozenset(),
            pipeline=pipeline,
        )
        reason = {
            "cancelled": "parent_cancelled",
            "deadline": "agent_deadline_exceeded",
            "revoked": "agent_authority_changed",
        }[interruption]
        with pytest.raises(TurnCancelledError, match=reason):
            await runtime.invoke(parent.agent_id, context, workspace_scope=parent.workspace_scope)
        assert child_definition_reads == []
        with runs._connect(OWNER) as connection:
            assert connection.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 1
    finally:
        runs.close()


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ["running", "result", "revoked_before_result"])
async def test_parent_revocation_stops_live_child_definition_read(tmp_path, monkeypatch, boundary):
    parent = _definition(delegation_policy={"allowed_targets": ["synthetic-child"]})
    child = _definition(agent_id="synthetic-child")
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    for definition in (parent, child):
        definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    context = _context()
    get_definition = definitions.get
    finish_run = runs.finish
    revoke_on_workspace_read = False
    revoked = False
    reads_after_revocation = []
    authority_reads_after_revocation = []

    def read_workspaces(_owner):
        nonlocal revoked
        if revoked:
            authority_reads_after_revocation.append("workspace")
        if revoke_on_workspace_read and not revoked:
            definitions.save(
                replace(parent, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
            )
            revoked = True
        return frozenset({parent.workspace_scope})

    def read_definition(owner, agent_id, *, actor_user_id, require_current_access=None):
        if revoked:
            authority_reads_after_revocation.append(agent_id)
            if agent_id == child.agent_id:
                reads_after_revocation.append(agent_id)
        return get_definition(
            owner,
            agent_id,
            actor_user_id=actor_user_id,
            require_current_access=require_current_access,
        )

    def finish_and_arm_revocation(*args, **kwargs):
        nonlocal revoke_on_workspace_read, revoked
        finished = finish_run(*args, **kwargs)
        if finished.agent_id == child.agent_id:
            if boundary == "result":
                revoke_on_workspace_read = True
            elif boundary == "revoked_before_result":
                definitions.save(
                    replace(parent, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
                )
                revoked = True
        return finished

    async def pipeline(_events, definition, _authorize):
        nonlocal revoke_on_workspace_read
        if definition.agent_id == parent.agent_id:
            return await runtime.delegate(child.agent_id)
        if boundary == "running":
            revoke_on_workspace_read = True
            invocation = current_agent_invocation()
            assert invocation is not None
            invocation.check_current()
        return "synthetic child response"

    monkeypatch.setattr(definitions, "get", read_definition)
    monkeypatch.setattr(runs, "finish", finish_and_arm_revocation)
    try:
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=ToolRegistry().capability_registry,
            read_workspaces=read_workspaces,
            read_permissions=lambda _owner: frozenset(),
            pipeline=pipeline,
        )
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await runtime.invoke(parent.agent_id, context, workspace_scope=parent.workspace_scope)
        assert revoked
        assert reads_after_revocation == []
        if boundary == "revoked_before_result":
            # The parent's definition read checks membership on both sides of the
            # open. Discovering the parent's revocation stops the child lookup.
            assert authority_reads_after_revocation == [
                "workspace",
                parent.agent_id,
                "workspace",
                "workspace",
            ]
    finally:
        runs.close()
