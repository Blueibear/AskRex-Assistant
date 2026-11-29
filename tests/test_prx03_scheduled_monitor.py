"""The existing scheduler can deliver an authorized monitor occurrence."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from sqlite3 import OperationalError
from threading import Event
from time import monotonic_ns

import pytest

from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import AgentRunStore
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore
from rex.capabilities.registry import CapabilityRegistry
from rex.file_transactions import lock_path_for
from rex.file_transactions import os as transaction_os
from rex.proactivity.scheduled_monitor import (
    OwnerAgentMonitors,
    ScheduledAgentMonitor,
    register_owner_monitor,
)
from rex.proactivity.unattended import UnattendedAuthority, UnattendedGrantStore
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import (
    AGENT_MONITOR_CALLBACK,
    MonitorScheduleConflict,
    Scheduler,
    SchedulerStorageError,
)
from tests.test_agent_run import OTHER, OWNER, _definition


@pytest.mark.parametrize("change", ["definition", "workspace", "monitoring"])
def test_monitor_registration_rechecks_authority_after_scheduler_wait(tmp_path, change):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path / "users")
    definition = definitions.save(_definition(), actor_user_id=OWNER)

    def clock():
        return datetime(2026, 11, 25, 6, tzinfo=UTC)

    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path / "grants"), clock=clock)
    grant = authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    workspaces = {definition.workspace_scope}
    changed = False

    class ChangedAuthorityScheduler(Scheduler):
        @contextmanager
        def store_transaction(self, *, reading=False):
            nonlocal changed
            with super().store_transaction(reading=reading):
                if not reading and not changed:
                    changed = True
                    if change == "definition":
                        definitions.save(
                            replace(definition, name="Changed agent"), actor_user_id=OWNER
                        )
                    elif change == "workspace":
                        workspaces.clear()
                    else:
                        assert authority.revoke(
                            owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
                        )
                yield

    scheduler = ChangedAuthorityScheduler(tmp_path / "jobs.json", now_func=clock)
    with pytest.raises(PermissionError):
        register_owner_monitor(
            scheduler,
            definitions,
            authority,
            actor_user_id=OWNER,
            agent_id=definition.agent_id,
            interval_seconds=3600,
            read_workspaces=lambda _: frozenset(workspaces),
        )
    assert scheduler.list_jobs() == []


def test_new_monitor_first_run_is_relative_to_current_registration(tmp_path):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path / "users")
    definition = definitions.save(_definition(), actor_user_id=OWNER)
    now = datetime(2026, 11, 25, 6, tzinfo=UTC)

    def clock():
        return now

    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path / "grants"), clock=clock)
    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=4),
    )

    class DelayedScheduler(Scheduler):
        @contextmanager
        def store_transaction(self, *, reading=False):
            nonlocal now
            with super().store_transaction(reading=reading):
                if not reading:
                    now += timedelta(hours=1)
                yield

    scheduler = DelayedScheduler(tmp_path / "jobs.json", now_func=clock)
    registration = register_owner_monitor(
        scheduler,
        definitions,
        authority,
        actor_user_id=OWNER,
        agent_id=definition.agent_id,
        interval_seconds=3600,
        read_workspaces=lambda _: frozenset({definition.workspace_scope}),
    )
    assert registration.next_run == now + timedelta(hours=1)
    reopened = Scheduler(scheduler.jobs_file, now_func=clock)
    saved = reopened.get_job(registration.job_id)
    assert saved is not None and saved.next_run == registration.next_run


@pytest.mark.parametrize(
    "change",
    [None, "pause", "remove", "definition", "workspace", "grant", "crash-before", "crash-after"],
)
def test_registered_owner_monitor_reloads_and_checks_authority_at_claim(tmp_path, change):
    asyncio.run(_exercise_registered_monitor(tmp_path, change))


async def _exercise_registered_monitor(tmp_path, change):
    now = datetime(2026, 11, 24, 14, tzinfo=UTC)

    def clock():
        return now

    definitions = AgentDefinitionStore(users_data_dir=tmp_path / "users")
    definition = definitions.save(_definition(), actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path / "grants"), clock=clock)
    grant = authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    workspaces = {OWNER: frozenset({definition.workspace_scope})}

    def read_workspaces(owner):
        return workspaces.get(owner, frozenset())

    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file, now_func=clock)
    management = Scheduler(jobs_file, now_func=clock)
    seen = []

    class Journal(AgentRunStore):
        starting = False

        def start(self, *args, **kwargs):
            self.starting = True
            try:
                return super().start(*args, **kwargs)
            finally:
                self.starting = False

        @contextmanager
        def _connect(self, owner):
            with super()._connect(owner) as connection:
                if self.starting and claim_edit:
                    claim_edit.pop()()
                yield connection

    claim_edit = []

    async def pipeline(events, admitted_definition, _authorize):
        assert admitted_definition == definition
        seen.append(events.context.user_id)

    runtime = AgentRuntime(
        definitions=definitions,
        runs=Journal(root=tmp_path / "runs"),
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_permissions=lambda _owner: frozenset(),
        read_workspaces=read_workspaces,
        unattended_authority=authority,
        pipeline=pipeline,
    )
    monitors = OwnerAgentMonitors(
        scheduler, runtime, definitions, authority, read_workspaces=read_workspaces
    )
    with pytest.raises(PermissionError):
        monitors.register(actor_user_id=OTHER, agent_id=definition.agent_id, interval_seconds=60)
    job = monitors.register(actor_user_id=OWNER, agent_id=definition.agent_id, interval_seconds=60)
    assert (
        monitors.register(
            actor_user_id=OWNER, agent_id=definition.agent_id, interval_seconds=60
        ).job_id
        == job.job_id
    )
    with pytest.raises(MonitorScheduleConflict):
        management.update_job(job.job_id, metadata={"owner_user_id": OTHER})
    with pytest.raises(MonitorScheduleConflict):
        management.add_job(job_id=job.job_id, name="Replacement")
    with pytest.raises(MonitorScheduleConflict):
        management.add_job(job_id="unbound", callback_name=AGENT_MONITOR_CALLBACK)
    legacy = management.add_job(name="Legacy", schedule="interval:60", callback_name="legacy")

    now = job.next_run
    if change in {"crash-before", "crash-after"}:

        class SimulatedCrash(BaseException):
            pass

        def crash_after_scheduler_claim(_job):
            if change == "crash-after":
                future = asyncio.run_coroutine_threadsafe(
                    runtime.invoke_unattended_monitor(
                        definition.agent_id,
                        TurnContext.create(
                            user_id=OWNER,
                            scope=TurnScope.USER,
                            source=TurnSource.ASSISTANT,
                            device_id=None,
                            response_mode=ResponseMode.AUTOMATION,
                            authorization=AuthorizationSnapshotRef(
                                "agent-monitor", "live-owner-grant"
                            ),
                        ),
                        workspace_scope=definition.workspace_scope,
                        source="schedule",
                        trigger_id=job.job_id,
                        due_at=now,
                    ),
                    loop,
                )
                future.result(timeout=5)
            raise SimulatedCrash

        loop = asyncio.get_running_loop()
        scheduler.register_callback(AGENT_MONITOR_CALLBACK, crash_after_scheduler_claim)
        with pytest.raises(SimulatedCrash):
            await asyncio.to_thread(scheduler.run_due_jobs, agent_monitors_only=True)
        if change == "crash-after":
            authority.revoke(owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id)

    restarted = Scheduler(jobs_file, now_func=clock)
    OwnerAgentMonitors(
        restarted, runtime, definitions, authority, read_workspaces=read_workspaces
    ).install_callback(asyncio.get_running_loop())
    restarted.register_callback(
        "legacy", lambda _job: pytest.fail("monitor runner ran legacy work")
    )
    assert not await asyncio.to_thread(restarted.run_job, job.job_id, force=True)
    if change == "definition":
        definitions.save(
            replace(definition, instructions="Changed instructions"), actor_user_id=OWNER
        )
    elif change == "workspace":
        workspaces.clear()
    elif change == "grant":
        authority.revoke(owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id)
    else:
        if change == "pause":
            claim_edit.append(lambda: management.update_job(job.job_id, enabled=False))
        if change == "remove":
            claim_edit.append(lambda: management.remove_job(job.job_id))

    executed = await asyncio.to_thread(restarted.run_due_jobs, agent_monitors_only=True)
    persisted = management.get_job(job.job_id)
    if change in {None, "crash-before"}:
        assert executed == [job.job_id] and seen == [OWNER]
        assert persisted.run_count == 1
    elif change == "crash-after":
        assert executed == [] and seen == [OWNER]
        assert persisted.run_count == 1 and persisted.next_run > now
        assert persisted.last_interrupted_at == now
    else:
        assert executed == [] and seen == []
        assert restarted.get_metrics()["total_runs"] == 0
        if change != "remove":
            assert persisted.next_run == now and persisted.run_count == 0
    assert management.get_job(legacy.job_id).run_count == 0


def test_failed_schedule_save_preserves_previous_readable_occurrence(tmp_path, monkeypatch):
    now = datetime(2026, 11, 24, 14, tzinfo=UTC)
    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file=jobs_file, now_func=lambda: now)
    job = scheduler.add_job(job_id="monitor", name="Monitor", schedule="interval:60")
    persisted = jobs_file.read_bytes()

    def fail_replace(_source, _target):
        raise OSError("synthetic replacement failure")

    with monkeypatch.context() as patch:
        patch.setattr(transaction_os, "replace", fail_replace)
        with pytest.raises(SchedulerStorageError, match="Could not save scheduled jobs"):
            scheduler.update_job(job.job_id, enabled=False)

    assert jobs_file.read_bytes() == persisted
    reopened = Scheduler(jobs_file=jobs_file, now_func=lambda: now)
    original = reopened.get_job(job.job_id)
    assert original is not None and original.enabled and original.next_run == job.next_run
    assert set(tmp_path.iterdir()) == {jobs_file, lock_path_for(jobs_file)}


@pytest.mark.parametrize("reschedule", [False, True])
def test_due_job_claim_survives_overlap_and_preserves_schedule_edits(tmp_path, reschedule):
    now = datetime(2026, 11, 24, 14, tzinfo=UTC)
    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file=jobs_file, now_func=lambda: now)
    job = scheduler.add_job(
        job_id="monitor", name="Monitor", schedule="interval:60", callback_name="monitor"
    )
    now = job.next_run
    entered = Event()
    release = Event()
    snapshots = []
    calls = []

    def run(scheduled):
        snapshots.append(scheduled)
        calls.append(scheduled.next_run)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)

    scheduler.register_callback("monitor", run)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(scheduler.run_due_jobs)
        try:
            assert entered.wait(5)
            assert scheduler.run_job(job.job_id, force=True) is False
            if reschedule:
                scheduler.update_job(job.job_id, next_run=now + timedelta(minutes=10))
        finally:
            release.set()
        assert running.result(timeout=5) == [job.job_id]

    assert calls == [now]
    assert [snapshot.next_run for snapshot in snapshots] == [now]
    reopened = Scheduler(jobs_file=jobs_file, now_func=lambda: now)
    persisted = reopened.get_job(job.job_id)
    assert persisted is not None
    if reschedule:
        assert persisted.next_run == now + timedelta(minutes=10)
        assert persisted.run_count == 0
    else:
        assert persisted.next_run == now + timedelta(minutes=1)
        assert persisted.run_count == 1


@pytest.mark.parametrize("workflow_id", [None, "synthetic-workflow"])
def test_due_job_without_handler_is_deferred_until_registration(tmp_path, workflow_id):
    now = datetime(2026, 11, 24, 14, tzinfo=UTC)
    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file=jobs_file, now_func=lambda: now)
    job = scheduler.add_job(
        job_id="monitor",
        name="Monitor",
        schedule="interval:60",
        callback_name="monitor",
        workflow_id=workflow_id,
        max_runs=1,
    )
    due_at = now = job.next_run

    assert scheduler.run_due_jobs() == []
    assert scheduler.get_metrics()["successful_runs"] == 0
    reopened = Scheduler(jobs_file=jobs_file, now_func=lambda: now)
    persisted = reopened.get_job(job.job_id)
    assert persisted is not None
    assert persisted.next_run == due_at
    assert persisted.run_count == 0

    calls = []
    reopened.register_callback("monitor", lambda scheduled: calls.append(scheduled.next_run))
    now += timedelta(minutes=1)
    assert reopened.run_due_jobs() == [job.job_id]
    assert calls == [due_at]
    assert persisted.run_count == 1


@pytest.mark.parametrize(
    "grant_state",
    [
        "granted",
        "missing",
        "deadline-in-journal",
        "revoked-in-journal",
        "missing-workspace",
        "workspace-unavailable",
        "workspace-unavailable-in-journal",
        "malformed-workspace-grants",
        "journal-unavailable-on-restart",
        "core-loop-not-running",
        "core-loop-refused-submission",
        "definition-unreadable",
        "permissions-unavailable",
        "malformed-permission-grants",
        "inactive-agent",
        "unsupported-agent-policy",
        "invalid-agent-budget",
        "revoked-after-run",
    ],
)
def test_scheduler_delivers_once_under_bound_owner_after_crash_replay(
    tmp_path, grant_state, monkeypatch
):
    asyncio.run(_exercise_schedule(tmp_path, grant_state, monkeypatch))


async def _exercise_schedule(tmp_path, grant_state, monkeypatch):
    now = datetime(2026, 11, 22, 16, tzinfo=UTC)
    admission_time_offset = 0
    expire_in_journal = grant_state == "deadline-in-journal"
    monkeypatch.setattr(
        "rex.agents.runtime.monotonic_ns", lambda: monotonic_ns() + admission_time_offset
    )

    def clock():
        return now

    definition = _definition(
        lifecycle_status=(
            AgentLifecycle.PAUSED if grant_state == "inactive-agent" else AgentLifecycle.ACTIVE
        ),
        resource_policy={"max_tool_calls": -1} if grant_state == "invalid-agent-budget" else {},
        approval_policy=(
            {"requires_approval": True} if grant_state == "unsupported-agent-policy" else {}
        ),
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    if grant_state == "definition-unreadable":
        definitions.path_for(OWNER, definition.agent_id).write_bytes(b"\xff")
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path), clock=clock)

    def grant_monitoring():
        return authority.grant(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind="monitor",
            source="schedule",
            lifetime=timedelta(hours=1),
        )

    grant = None if grant_state == "missing" else grant_monitoring()
    workspace_allowed = grant_state != "missing-workspace"
    workspace_unavailable = grant_state in {
        "workspace-unavailable",
        "workspace-unavailable-in-journal",
    }
    journal_unavailable = grant_state == "journal-unavailable-on-restart"
    permissions_unavailable = grant_state == "permissions-unavailable"
    malformed_workspaces = grant_state == "malformed-workspace-grants"
    malformed_permissions = grant_state == "malformed-permission-grants"
    seen = []

    class AdmissionStore(AgentRunStore):
        _starting = False

        def reconcile_interrupted(self, *, actor_user_id):
            if journal_unavailable:
                raise OperationalError("synthetic journal unavailable during recovery")
            return super().reconcile_interrupted(actor_user_id=actor_user_id)

        def start(self, *args, **kwargs):
            self._starting = True
            try:
                return super().start(*args, **kwargs)
            finally:
                self._starting = False

        @contextmanager
        def _connect(self, owner):
            nonlocal grant, admission_time_offset, expire_in_journal
            with super()._connect(owner) as connection:
                if self._starting and expire_in_journal:
                    expire_in_journal = False
                    admission_time_offset += 301_000_000_000
                if self._starting and grant_state == "revoked-in-journal" and grant is not None:
                    assert authority.revoke(
                        owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
                    )
                    grant = None
                yield connection

        def finish(self, *args, **kwargs):
            nonlocal grant
            saved = super().finish(*args, **kwargs)
            if grant_state == "revoked-after-run" and grant is not None:
                assert authority.revoke(
                    owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
                )
                grant = None
            return saved

    async def pipeline(events, _definition, _authorize):
        assert events.context.response_mode is ResponseMode.AUTOMATION
        seen.append(events.context.user_id)

    runs = AdmissionStore(root=tmp_path)

    def read_workspaces(user):
        if workspace_unavailable and (grant_state == "workspace-unavailable" or runs._starting):
            raise OSError("synthetic workspace authority read failure")
        if malformed_workspaces:
            return f"{definition.workspace_scope}-different"
        return (
            frozenset({definition.workspace_scope})
            if workspace_allowed and user == OWNER
            else frozenset()
        )

    def read_permissions(_owner):
        if permissions_unavailable:
            raise OperationalError("synthetic permission store unavailable")
        if malformed_permissions:
            return frozenset({42})
        return frozenset()

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=read_workspaces,
        read_permissions=read_permissions,
        unattended_authority=authority,
        pipeline=pipeline,
    )
    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file=jobs_file, now_func=clock)
    job = scheduler.add_job(
        job_id="synthetic-monitor",
        name="Synthetic status monitor",
        schedule="interval:30",
        callback_name="agent_monitor",
        metadata={"owner_user_id": OTHER},
    )
    core_loop = asyncio.get_running_loop()

    def build_monitor(loop):
        return ScheduledAgentMonitor(
            runtime,
            core_loop=loop,
            job_id=job.job_id,
            owner_user_id=OWNER,
            agent_id=definition.agent_id,
            workspace_scope=definition.workspace_scope,
            clock=clock,
        )

    callback_loop = core_loop
    if grant_state == "core-loop-not-running":
        callback_loop = asyncio.new_event_loop()
        callback_loop.close()
    callback = build_monitor(callback_loop)
    scheduler.register_callback("agent_monitor", callback)
    before_dispatch = jobs_file.read_bytes()
    assert await asyncio.to_thread(scheduler.run_due_jobs) == []
    now += timedelta(seconds=31)
    if grant_state not in {"granted", "revoked-after-run"}:
        due_at = job.next_run
        refused = []

        def refuse_submission(work, loop):
            assert loop is core_loop
            refused.append(work)
            raise RuntimeError("synthetic Core loop closed before submission")

        with monkeypatch.context() as submission:
            if grant_state == "core-loop-refused-submission":
                submission.setattr(asyncio, "run_coroutine_threadsafe", refuse_submission)
            assert await asyncio.to_thread(scheduler.run_due_jobs) == []
        if grant_state == "core-loop-refused-submission":
            assert len(refused) == 1 and refused[0].cr_frame is None
        assert job.next_run == due_at and job.run_count == 0
        assert scheduler.get_metrics()["total_runs"] == 0
        assert seen == []

        # The original occurrence and retry delay survive a scheduler restart.
        scheduler = Scheduler(jobs_file=jobs_file, now_func=clock)
        if grant_state == "core-loop-not-running":
            callback = build_monitor(core_loop)
        scheduler.register_callback("agent_monitor", callback)
        workspace_allowed = True
        workspace_unavailable = False
        journal_unavailable = False
        permissions_unavailable = False
        malformed_workspaces = False
        malformed_permissions = False
        if grant_state in {
            "inactive-agent",
            "definition-unreadable",
            "unsupported-agent-policy",
            "invalid-agent-budget",
        }:
            definitions.save(_definition(), actor_user_id=OWNER)
        if grant is None:
            grant_monitoring()
        assert await asyncio.to_thread(scheduler.run_due_jobs) == []
        now += timedelta(seconds=61)
        assert scheduler.get_job(job.job_id).next_run == due_at

    withheld = grant_state == "revoked-after-run"
    assert await asyncio.to_thread(scheduler.run_due_jobs) == ([] if withheld else [job.job_id])
    assert seen == [OWNER]
    metrics = scheduler.get_metrics()
    assert metrics["successful_runs"] == (0 if withheld else 1)
    assert metrics["failed_runs"] == 0
    assert metrics["total_runs"] == 1
    assert metrics["interrupted_runs"] == int(withheld)
    saved = Scheduler(jobs_file=jobs_file, now_func=clock).get_job(job.job_id)
    assert saved is not None and saved.run_count == 1 and saved.next_run > now
    assert saved.last_interrupted_at == (now if withheld else None)
    assert saved.last_run_at == (None if withheld else now)

    # Simulate a restart where the previous scheduler save was interrupted
    # after AgentRuntime had already committed its occurrence and run.
    jobs_file.write_bytes(before_dispatch)
    if grant_state == "revoked-after-run":
        grant_monitoring()
    reopened = Scheduler(jobs_file=jobs_file, now_func=clock)
    reopened.register_callback("agent_monitor", callback)
    assert await asyncio.to_thread(reopened.run_due_jobs) == []
    assert reopened.get_metrics()["successful_runs"] == 0
    assert reopened.get_metrics()["failed_runs"] == 0
    assert reopened.get_metrics()["interrupted_runs"] == 1
    saved = Scheduler(jobs_file=jobs_file, now_func=clock).get_job(job.job_id)
    assert saved is not None and saved.run_count == 1 and saved.next_run > now
    assert saved.last_interrupted_at == now
    assert saved.last_run_at is None
    assert await asyncio.to_thread(reopened.run_due_jobs) == []
    assert seen == [OWNER]
