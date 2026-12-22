"""Verify the isolated resident Home light trigger and its durable run boundary."""

import asyncio
import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, current_thread
from time import monotonic
from unittest.mock import Mock

import pytest

from rex import permissions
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


def _light_journal(tmp_path, retire_at, definition, authority, attempts, recovery_reads):
    pending_failure = retire_at is not None and retire_at.startswith("retry-")

    def set_workspace(allowed):
        permissions.set_agent_workspace_grant(
            OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=allowed
        )

    if retire_at == "workspace_handoff":
        set_workspace(True)

    class Runs(AgentRunStore):
        renewed = False

        def reconcile_interrupted(
            self, *, actor_user_id, workspace_scope=None, require_current=None
        ):
            assert workspace_scope == definition.workspace_scope
            if retire_at == "retry-recovery" and not attempts:
                attempts.append("recovery")
                raise sqlite3.OperationalError("fixture recovery failure")
            result = super().reconcile_interrupted(
                actor_user_id=actor_user_id,
                workspace_scope=workspace_scope,
                require_current=require_current,
            )
            if retire_at == "workspace_handoff" and not self.renewed:
                set_workspace(False)
                set_workspace(True)
                self.renewed = True
            return result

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

    return Runs(root=tmp_path)


def _observe_worker_timeout(
    monkeypatch, started, finished, contexts, cancellation_at_future_cancel
):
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


def _workspace_readers(
    monkeypatch, retire_at, definition, definitions, authority, definition_reads
):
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

    def read_workspace_revision(owner, scope):
        if retire_at == "workspace_handoff":
            return permissions.read_agent_workspace_grant_revision(owner, scope)
        return "membership" if scope in workspaces(owner) else None

    return workspaces, read_workspace_revision


class _LightMonitor:
    def __init__(self, tmp_path, monkeypatch, retire_at):
        self.retire_at = retire_at
        self.now = now = datetime.now(UTC)
        self.scheduler_clock = Mock(return_value=now - timedelta(seconds=120))
        self.observation_offset = 0
        monkeypatch.setattr(monitor, "monotonic", lambda: monotonic() + self.observation_offset)
        self.definition = definition = _definition(
            capability_bindings=(
                {"capability_id": "write_status", "effect": "allow"},
                {"capability_id": "read_status", "effect": "allow"},
            ),
            retry_policy={"max_read_retries": True} if retire_at == "unsupported_policy" else {},
        )
        self.definitions = definitions = AgentDefinitionStore(users_data_dir=tmp_path)
        definitions.save(definition, actor_user_id=OWNER)
        self.authority = authority = UnattendedAuthority(
            UnattendedGrantStore(tmp_path), clock=lambda: self.scheduler_clock()
        )
        transport_timeout = 4 if retire_at == "shutdown-during-transport" else 2
        connection = HAConnection(
            "https://home.example.invalid", "fixture-token", transport_timeout, True
        )
        self.selection = selection = {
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
        self.approval = authority.set_home_light_agent_consent(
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
        self.client = client = Mock()
        monkeypatch.setattr(HAConnection, "client", lambda _self: client)

        def read_in_process(connection, entity_id, *, may_dispatch, **_):
            if may_dispatch():
                return connection.client().get_state(entity_id)
            return None

        monkeypatch.setattr(monitor, "read_home_light_state", read_in_process)
        self.effects = effects = []
        tools = ToolRegistry()
        tools.register(
            Tool(
                "read_status", "Fixture read", [], [], lambda **_: effects.append("read") or "ready"
            )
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
        self.attempts = []
        self.recovery_reads = []
        self.runs = _light_journal(
            tmp_path, retire_at, definition, authority, self.attempts, self.recovery_reads
        )
        self._prepare_runtime(monkeypatch, tools, dispatcher)
        self.scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=self.scheduler_clock)
        self.stopping = Event()

    def _prepare_runtime(self, monkeypatch, tools, dispatcher):
        retire_at = self.retire_at
        self.contexts = []
        self.started = Event()
        self.finished = asyncio.Event()
        self.cancellation_at_future_cancel = []
        self.wait_before_claim = retire_at in {"wait-before-claim", "wait-after-explicit-cancel"}

        async def pipeline(*_args):
            assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
            assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
            if retire_at == "worker-timeout":
                raise TimeoutError("synthetic worker timeout")
            if retire_at == "wait-timeout":
                self.started.set()
                await asyncio.Future()
            return "ready"

        if retire_at == "wait-timeout" or self.wait_before_claim:
            _observe_worker_timeout(
                monkeypatch,
                self.started,
                self.finished,
                self.contexts,
                self.cancellation_at_future_cancel,
            )
        self.definition_reads = []
        workspaces, self.read_workspace_revision = _workspace_readers(
            monkeypatch,
            retire_at,
            self.definition,
            self.definitions,
            self.authority,
            self.definition_reads,
        )
        self.runtime = runtime = AgentRuntime(
            definitions=self.definitions,
            runs=self.runs,
            engine=TurnEngine(),
            registry=tools.capability_registry,
            **({} if retire_at == "workspace_handoff" else {"read_workspaces": workspaces}),
            read_permissions=lambda _: frozenset({"ha_control"}),
            tools=tools,
            unattended_authority=self.authority,
            pipeline=pipeline,
        )
        invoke_monitor = runtime.invoke_home_light_monitor

        async def invoke(context, **kwargs):
            self.contexts.append(context)
            if self.wait_before_claim and len(self.contexts) == 1:
                if retire_at == "wait-after-explicit-cancel":
                    context.cancellation.cancel("explicit_cancel")
                self.started.set()
                await asyncio.Future()
            return await invoke_monitor(context, **kwargs)

        monkeypatch.setattr(runtime, "invoke_home_light_monitor", invoke)

    def install(self):
        monitor.install_resident_home_light_monitor(
            self.scheduler,
            asyncio.get_running_loop(),
            self.runtime,
            self.runs,
            self.definitions,
            self.authority,
            read_workspace_revision=self.read_workspace_revision,
            is_stopping=self.stopping.is_set,
        )

    async def poll(self, state, changed_at, seconds=60):
        self.scheduler_clock.return_value += timedelta(seconds=seconds)
        self.observation_offset += seconds
        self.client.get_state.return_value = (
            None if state is None else {"state": state, "last_changed": changed_at.isoformat()}
        )
        await asyncio.to_thread(self.scheduler.run_due_jobs, owner_automation_only=True)

    def counts(self):
        with self.runs._connect(OWNER) as db:
            return (
                db.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0],
            )

    async def baseline(self):
        self.install()
        assert not self.scheduler.run_job(HOME_LIGHT_AGENT_JOB_ID, manual=True)
        old_change = self.now - timedelta(hours=1)
        await self.poll("off", old_change)
        assert self.effects == [] and self.counts() == (0, 0)
        if self.retire_at == "unsupported_policy":
            self.client.get_state.assert_not_called()
            return False
        if self.retire_at == "workspace":
            assert self.authority.home_light_agent_approval(OWNER) is None
            assert self.definition_reads == []
            self.client.get_state.assert_not_called()
            return False
        return True

    async def check_transport(self, transition):
        release = Event()
        readers = []

        def stalled_read(_entity):
            readers.append(current_thread())
            self.started.set()
            assert release.wait(timeout=10)
            return {"state": "on", "last_changed": transition.isoformat()}

        self.client.get_state.side_effect = stalled_read
        stalled_poll = asyncio.create_task(self.poll("on", transition))
        try:
            assert await asyncio.to_thread(self.started.wait, 10)
            if self.retire_at == "shutdown-during-transport":
                self.stopping.set()
                await asyncio.wait_for(asyncio.shield(stalled_poll), timeout=2)
                self.stopping.clear()
            else:
                await asyncio.wait_for(asyncio.shield(stalled_poll), timeout=5)
            assert readers[0].daemon and readers[0].is_alive()
            await self.poll("on", transition)
            assert self.client.get_state.call_count == 2
            assert self.effects == [] and self.counts() == (0, 0)
        finally:
            release.set()
            await stalled_poll
            if readers and readers[0].daemon:
                await asyncio.to_thread(readers[0].join, 5)
                assert not readers[0].is_alive()

        self.client.get_state.side_effect = None
        await self.poll("on", transition)
        assert self.client.get_state.call_count == 3
        assert self.effects == [] and self.counts() == (0, 0)
        transition = datetime.now(UTC) + timedelta(milliseconds=1)
        await asyncio.sleep(0.007)
        await self.poll("off", transition)
        assert self.effects == ["read"] and self.counts() == (1, 1)

    async def claim_transition(self, transition):
        await self.poll("on", transition)
        if self.retire_at == "workspace_handoff":
            assert self.runs.renewed and self.counts() == (0, 0) and self.effects == []
            await self.poll("on", transition)
            await self.poll("on", transition)
        if self.retire_at == "wait-timeout":
            await asyncio.wait_for(self.finished.wait(), timeout=5)
            assert self.cancellation_at_future_cancel == ["home_light_monitor_timeout"]
            with self.runs._connect(OWNER) as db:
                assert db.execute("SELECT status FROM agent_runs").fetchone()[0] == "cancelled"
        if self.wait_before_claim:
            await asyncio.wait_for(self.finished.wait(), timeout=5)
            assert self.counts() == (0, 0) and self.effects == []
            await self.poll("on", transition)
            await self.poll("on", transition)
            if self.retire_at == "wait-after-explicit-cancel":
                assert self.cancellation_at_future_cancel == ["explicit_cancel"]
                assert self.counts() == (0, 0) and self.effects == []
                return False
            assert self.cancellation_at_future_cancel == ["home_light_monitor_timeout"]
            assert self.counts() == (1, 1) and self.effects == ["read"]
        return True

    async def retry_claim(self, transition, monkeypatch):
        assert self.counts() == (0, 0) and self.effects == []
        assert self.attempts == ["recovery" if self.retire_at == "retry-recovery" else "claim"]
        if self.retire_at == "retry-restart":
            self.install()
        if self.retire_at == "retry-stale":
            clock = Mock(wraps=datetime)
            clock.now.return_value = transition + timedelta(seconds=151)
            monkeypatch.setattr(monitor, "datetime", clock)
        await self.poll(
            "on",
            datetime.now(UTC) if self.retire_at == "retry-superseded" else transition,
            seconds=180 if self.retire_at == "retry-gap" else 60,
        )
        if self.retire_at in {"retry-stale", "retry-restart", "retry-superseded", "retry-gap"}:
            assert len(self.attempts) == 1
            assert self.counts() == (0, 0) and self.effects == []
            return False
        assert self.attempts[-1] == "start"
        return True

    def check_approval(self, transition):
        revoked = self.retire_at in {"journal", "recovery-lock"}
        claimed = 0 if revoked else 1
        assert self.counts() == (claimed, claimed)
        assert self.effects == ([] if revoked else ["read"])
        if revoked:
            if self.retire_at == "recovery-lock":
                assert not self.recovery_reads
            assert self.authority.home_light_agent_approval(OWNER) is None
            return False

        assert self.approval == self.authority.home_light_agent_approval(OWNER)
        key = hashlib.sha256(
            f"{self.selection['target'].binding(OWNER)}:{transition.isoformat()}:on".encode("ascii")
        ).hexdigest()
        assert self.runs.has_monitor_occurrence(
            MonitorOccurrence(HOME_LIGHT_AGENT_SOURCE, key, transition),
            actor_user_id=OWNER,
            workspace_scope=self.definition.workspace_scope,
        )
        return True

    async def check_later_samples(self, transition):
        if self.retire_at == "worker-timeout":
            next_transition = datetime.now(UTC) + timedelta(milliseconds=1)
            await asyncio.sleep(0.007)
            await self.poll("off", next_transition)
            await self.poll("off", next_transition)
            assert self.counts() == (2, 2) and self.effects == ["read", "read"]
            assert all(context.cancellation.reason is None for context in self.contexts)
            with self.runs._connect(OWNER) as db:
                assert [row[0] for row in db.execute("SELECT status FROM agent_runs")] == [
                    "failed",
                    "failed",
                ]
            return
        await self.poll("on", transition)
        await self.poll(None, None)
        await self.poll("off", datetime.now(UTC))
        await self.poll("on", datetime.now(UTC), seconds=240)
        self.install()  # Resident restart discards the old in-memory baseline.
        await self.poll("off", datetime.now(UTC))
        self.authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=True)
        self.authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=False)
        await self.poll("on", datetime.now(UTC))
        await self.poll("off", transition)  # A reordered old observation is not admitted.
        assert self.counts() == (1, 1) and self.effects == ["read"]
        self.client.get_state.assert_called_with("light.fixture")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "retire_at",
    [
        None,
        "journal",
        "recovery-lock",
        "workspace",
        "workspace_handoff",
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
        "transport-stall",
        "shutdown-during-transport",
        "unsupported_policy",
    ],
)
async def test_resident_light_baselines_and_claims_only_a_fresh_authorized_transition(
    tmp_path, monkeypatch, retire_at
):
    light = _LightMonitor(tmp_path, monkeypatch, retire_at)
    try:
        if not await light.baseline():
            return

        first_sample_wall_time = datetime.now(UTC)
        transition = first_sample_wall_time + timedelta(milliseconds=1)
        await asyncio.sleep(0.007)
        if retire_at in {"transport-stall", "shutdown-during-transport"}:
            await light.check_transport(transition)
            return
        if not await light.claim_transition(transition):
            return
        if retire_at and retire_at.startswith("retry-"):
            if not await light.retry_claim(transition, monkeypatch):
                return
        if light.check_approval(transition):
            await light.check_later_samples(transition)
    finally:
        light.runs.close()
