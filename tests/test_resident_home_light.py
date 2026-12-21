"""Verify the isolated resident Home light trigger and its durable run boundary."""

import asyncio
import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from rex.agents.run import HOME_LIGHT_AGENT_SOURCE, AgentRunStore, MonitorOccurrence
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.ha.configured import HAConnection
from rex.permissions import Permission, grant_permission, list_home_permission_owners
from rex.proactivity import home_light_monitor as monitor
from rex.proactivity.unattended import (
    AgentConsentTarget,
    HomeLightAgentTarget,
    UnattendedAuthority,
    UnattendedGrantStore,
)
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import HOME_LIGHT_AGENT_JOB_ID, Scheduler
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _definition


@pytest.mark.anyio
@pytest.mark.parametrize(
    "retire_at",
    [
        None,
        "journal",
        "recovery-lock",
        "workspace",
        "retry-claim",
        "retry-recovery",
        "retry-stale",
        "retry-restart",
        "retry-superseded",
        "retry-gap",
        "worker-timeout",
        "wait-timeout",
        "wait-before-claim",
        "wait-after-explicit-cancel",
    ],
)
async def test_resident_light_baselines_and_claims_only_a_fresh_authorized_transition(
    tmp_path, monkeypatch, retire_at
):
    now = datetime.now(UTC)
    scheduler_clock = Mock(return_value=now - timedelta(seconds=120))
    observation_clock = Mock(return_value=0.0)
    monkeypatch.setattr(monitor, "monotonic", observation_clock)
    definition = _definition(
        capability_bindings=(
            {"capability_id": "write_status", "effect": "allow"},
            {"capability_id": "read_status", "effect": "allow"},
        )
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path), clock=lambda: scheduler_clock())
    connection = HAConnection("https://home.example.invalid", "fixture-token", 2, True)
    selection = {
        "owner_user_id": OWNER,
        "actor_user_id": OWNER,
        "target": HomeLightAgentTarget(
            AgentConsentTarget(
                definition.agent_id, definition.workspace_scope, definition_revision(definition)
            ),
            "light.fixture",
            connection.digest(),
        ),
    }
    approval = authority.set_home_light_agent_consent(
        **selection,
        confirmed_digest=authority.review_home_light_agent_consent(**selection),
        require_current_review=lambda: None,
    )
    monkeypatch.setattr(HAConnection, "read_current", lambda: connection)
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "permissions.db")
    grant_permission(OWNER, Permission.ha_control)
    grant_permission(OWNER, Permission.admin)
    grant_permission(OTHER, Permission.ha_control)
    grant_permission("email-only", Permission.email_send)
    assert list_home_permission_owners() == (OWNER, OTHER)
    client = Mock()
    monkeypatch.setattr(HAConnection, "client", lambda _self: client)
    effects = []
    tools = ToolRegistry()
    tools.register(
        Tool("read_status", "Fixture read", [], [], lambda **_: effects.append("read") or "ready")
    )
    tools.register(
        Tool(
            "write_status",
            "Fixture write",
            [],
            [],
            lambda **_: effects.append("write"),
            operation="mutation",
        )
    )
    dispatcher = ToolDispatcher(tools)
    attempts = []
    recovery_reads = []
    pending_failure = retire_at is not None and retire_at.startswith("retry-")

    class Runs(AgentRunStore):
        def reconcile_interrupted(
            self, *, actor_user_id, workspace_scope=None, require_current=None
        ):
            assert workspace_scope == definition.workspace_scope
            if retire_at == "retry-recovery" and not attempts:
                attempts.append("recovery")
                raise sqlite3.OperationalError("fixture recovery failure")
            return super().reconcile_interrupted(
                actor_user_id=actor_user_id,
                workspace_scope=workspace_scope,
                require_current=require_current,
            )

        def start(self, *args, **kwargs):
            if pending_failure and not attempts:
                attempts.append("claim")
                raise sqlite3.OperationalError("fixture claim failure")
            attempts.append("start")
            return super().start(*args, **kwargs)

        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:
                if retire_at in {"journal", "recovery-lock"}:

                    def retire(statement):
                        if "FROM agent_runs" in statement and "ORDER BY rowid" in statement:
                            recovery_reads.append(statement)
                        if (
                            retire_at == "journal"
                            and statement.startswith("INSERT INTO agent_runs")
                        ) or (retire_at == "recovery-lock" and statement == "BEGIN IMMEDIATE"):
                            authority.clear_home_light_agent_consent(
                                owner_user_id=owner,
                                actor_user_id=owner,
                                require_current_review=lambda: None,
                            )

                    db.set_trace_callback(retire)
                yield db

    contexts = []
    started = Event()
    finished = asyncio.Event()
    cancellation_at_future_cancel = []
    wait_before_claim = retire_at in {"wait-before-claim", "wait-after-explicit-cancel"}

    async def pipeline(*_args):
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        if retire_at == "worker-timeout":
            raise TimeoutError("synthetic worker timeout")
        if retire_at == "wait-timeout":
            started.set()
            await asyncio.Future()
        return "ready"

    if retire_at == "wait-timeout" or wait_before_claim:
        submit_to_core = asyncio.run_coroutine_threadsafe

        def submit(work, loop):
            if started.is_set():
                return submit_to_core(work, loop)

            async def observe_finish():
                try:
                    return await work
                finally:
                    finished.set()

            future = submit_to_core(observe_finish(), loop)

            def wait_for_worker(timeout):
                assert timeout == 35
                # Allow the live authorization checks to finish before simulating a timeout.
                assert started.wait(timeout=timeout)
                return future.exception(timeout=0)

            def cancel_future():
                cancellation_at_future_cancel.append(contexts[0].cancellation.reason)
                return future.cancel()

            observed = Mock(wraps=future)
            observed.exception.side_effect = wait_for_worker
            observed.cancel.side_effect = cancel_future
            return observed

        monkeypatch.setattr(monitor.asyncio, "run_coroutine_threadsafe", submit)

    definition_reads = []
    definition_path = definitions.path_for(OWNER, definition.agent_id)
    read_text = Path.read_text

    def observe_definition_read(path, *args, **kwargs):
        if path == definition_path:
            definition_reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", observe_definition_read)
    workspace_checks = 0

    def workspaces(owner):
        nonlocal workspace_checks
        workspace_checks += 1
        if retire_at == "workspace" and owner == OWNER and workspace_checks == 2:
            authority.clear_home_light_agent_consent(
                owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
            )
        return frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()

    runs = Runs(root=tmp_path)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=workspaces,
        read_permissions=lambda _: frozenset({"ha_control"}),
        tools=tools,
        unattended_authority=authority,
        pipeline=pipeline,
    )
    invoke_monitor = runtime.invoke_home_light_monitor

    async def invoke(context, **kwargs):
        contexts.append(context)
        if wait_before_claim and len(contexts) == 1:
            if retire_at == "wait-after-explicit-cancel":
                context.cancellation.cancel("explicit_cancel")
            started.set()
            await asyncio.Future()
        return await invoke_monitor(context, **kwargs)

    monkeypatch.setattr(runtime, "invoke_home_light_monitor", invoke)
    scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=scheduler_clock)

    def install():
        monitor.install_resident_home_light_monitor(
            scheduler,
            asyncio.get_running_loop(),
            runtime,
            runs,
            definitions,
            authority,
            read_workspaces=workspaces,
            is_stopping=lambda: False,
        )

    async def poll(state, changed_at, seconds=60):
        scheduler_clock.return_value += timedelta(seconds=seconds)
        observation_clock.return_value += seconds
        client.get_state.return_value = (
            None if state is None else {"state": state, "last_changed": changed_at.isoformat()}
        )
        await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)

    def counts():
        with runs._connect(OWNER) as db:
            return (
                db.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0],
            )

    try:
        install()
        assert not scheduler.run_job(HOME_LIGHT_AGENT_JOB_ID, manual=True)
        old_change = now - timedelta(hours=1)
        await poll("off", old_change)
        assert effects == [] and counts() == (0, 0)
        if retire_at == "workspace":
            assert authority.home_light_agent_approval(OWNER) is None
            assert definition_reads == []
            client.get_state.assert_not_called()
            return

        first_sample_wall_time = datetime.now(UTC)
        transition = first_sample_wall_time + timedelta(milliseconds=1)
        await asyncio.sleep(0.007)
        await poll("on", transition)
        if retire_at == "wait-timeout":
            await asyncio.wait_for(finished.wait(), timeout=5)
            assert cancellation_at_future_cancel == ["home_light_monitor_timeout"]
            with runs._connect(OWNER) as db:
                assert db.execute("SELECT status FROM agent_runs").fetchone()[0] == "cancelled"
        if wait_before_claim:
            await asyncio.wait_for(finished.wait(), timeout=5)
            assert counts() == (0, 0) and effects == []
            await poll("on", transition)
            await poll("on", transition)
            if retire_at == "wait-after-explicit-cancel":
                assert cancellation_at_future_cancel == ["explicit_cancel"]
                assert counts() == (0, 0) and effects == []
                return
            assert cancellation_at_future_cancel == ["home_light_monitor_timeout"]
            assert counts() == (1, 1) and effects == ["read"]
        if retire_at and retire_at.startswith("retry-"):
            assert counts() == (0, 0) and effects == []
            assert attempts == ["recovery" if retire_at == "retry-recovery" else "claim"]
            if retire_at == "retry-restart":
                install()
            if retire_at == "retry-stale":
                clock = Mock(wraps=datetime)
                clock.now.return_value = transition + timedelta(seconds=151)
                monkeypatch.setattr(monitor, "datetime", clock)
            await poll(
                "on",
                datetime.now(UTC) if retire_at == "retry-superseded" else transition,
                seconds=180 if retire_at == "retry-gap" else 60,
            )
            if retire_at in {"retry-stale", "retry-restart", "retry-superseded", "retry-gap"}:
                assert len(attempts) == 1
                assert counts() == (0, 0) and effects == []
                return
            assert attempts[-1] == "start"
        revoked = retire_at in {"journal", "recovery-lock"}
        claimed = 0 if revoked else 1
        assert counts() == (claimed, claimed)
        assert effects == ([] if revoked else ["read"])
        if revoked:
            if retire_at == "recovery-lock":
                assert not recovery_reads
            assert authority.home_light_agent_approval(OWNER) is None
            return

        assert approval == authority.home_light_agent_approval(OWNER)
        key = hashlib.sha256(
            f"{selection['target'].binding(OWNER)}:{transition.isoformat()}:on".encode("ascii")
        ).hexdigest()
        assert runs.has_monitor_occurrence(
            MonitorOccurrence(HOME_LIGHT_AGENT_SOURCE, key, transition),
            actor_user_id=OWNER,
            workspace_scope=definition.workspace_scope,
        )
        if retire_at == "worker-timeout":
            next_transition = datetime.now(UTC) + timedelta(milliseconds=1)
            await asyncio.sleep(0.007)
            await poll("off", next_transition)
            await poll("off", next_transition)
            assert counts() == (2, 2) and effects == ["read", "read"]
            assert all(context.cancellation.reason is None for context in contexts)
            with runs._connect(OWNER) as db:
                assert [row[0] for row in db.execute("SELECT status FROM agent_runs")] == [
                    "failed",
                    "failed",
                ]
            return
        await poll("on", transition)
        await poll(None, None)
        await poll("off", datetime.now(UTC))
        await poll("on", datetime.now(UTC), seconds=240)
        install()  # Resident restart discards the old in-memory baseline.
        await poll("off", datetime.now(UTC))
        authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=True)
        authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=False)
        await poll("on", datetime.now(UTC))
        await poll("off", transition)  # A reordered old observation is not admitted.
        assert counts() == (1, 1) and effects == ["read"]
        client.get_state.assert_called_with("light.fixture")
    finally:
        runs.close()
