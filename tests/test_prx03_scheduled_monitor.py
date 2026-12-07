"""The existing scheduler can deliver an authorized monitor occurrence."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from sqlite3 import OperationalError
from threading import Event
from time import monotonic_ns
from unittest.mock import Mock

import pytest

from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import AgentRunStore, MonitorOccurrence
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore
from rex.capabilities.registry import CapabilityRegistry
from rex.file_transactions import lock_path_for
from rex.file_transactions import os as transaction_os
from rex.notification import Notifier
from rex.notifications.models import NotificationStore
from rex.proactivity.scheduled_monitor import (
    OwnerAgentMonitors,
    ScheduledAgentMonitor,
    monitor_registration_binding,
    register_owner_monitor,
    set_owner_monitor_inbox_consent,
)
from rex.proactivity.unattended import QuietHours, UnattendedAuthority, UnattendedGrantStore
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
    DailyMonitorSchedule,
    MonitorScheduleConflict,
    ScheduledJob,
    Scheduler,
    SchedulerStorageError,
)
from tests.test_agent_run import OTHER, OWNER, _definition


@pytest.mark.parametrize(
    "scenario",
    [
        "allowed",
        "ordinary-grants",
        "revoked",
        "revoked-during-workspace-read",
        "definition-changed-during-workspace-read",
        "definition-changed-during-consent-save",
        "quiet-hours",
        "store-failed",
        "paused",
    ],
)
def test_bound_schedule_publishes_only_current_status_with_exact_inbox_consent(
    tmp_path, monkeypatch, scenario
):
    async def exercise():
        now = datetime(2026, 11, 22, 16, tzinfo=UTC)

        def clock():
            return now

        monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path / "household"))
        definitions = AgentDefinitionStore(users_data_dir=tmp_path)
        definition = _definition()
        definitions.save(definition, actor_user_id=OWNER)
        authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path), clock=clock)
        for kind, channel in [("monitor", None), ("notify", "desktop"), ("notify", "mobile")]:
            authority.grant(
                owner_user_id=OWNER,
                actor_user_id=OWNER,
                kind=kind,
                source="schedule",
                channel=channel,
                lifetime=timedelta(hours=1),
            )
        calls = []
        in_inbox_gate = False
        definition_read = False
        revoked_during_workspace_read = False
        definition_changed = False
        checking_consent_write = False

        async def pipeline(*_):
            calls.append(True)
            return "fixture model reply that must stay private"

        def read_workspaces(owner):
            nonlocal revoked_during_workspace_read, definition_changed
            if (
                scenario == "revoked-during-workspace-read"
                and in_inbox_gate
                and definition_read
                and not revoked_during_workspace_read
            ):
                revoked_during_workspace_read = True
                assert change_consent(False) is None
            if (
                (
                    scenario == "definition-changed-during-workspace-read"
                    and in_inbox_gate
                    or checking_consent_write
                )
                and definition_read
                and not definition_changed
            ):
                definition_changed = True
                definitions.save(replace(definition, name="Changed monitor"), actor_user_id=OWNER)
            return frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()

        scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=clock)
        runtime = AgentRuntime(
            definitions=definitions,
            runs=AgentRunStore(root=tmp_path),
            engine=TurnEngine(),
            registry=CapabilityRegistry(),
            read_workspaces=read_workspaces,
            read_permissions=lambda _: frozenset(),
            unattended_authority=authority,
            pipeline=pipeline,
        )
        binding = OwnerAgentMonitors(
            scheduler, runtime, definitions, authority, read_workspaces=read_workspaces
        )
        job = binding.register(
            actor_user_id=OWNER, agent_id=definition.agent_id, interval_seconds=60
        )
        digest = scheduler.monitor_inbox_revision(job)
        args = {
            "job_id": job.job_id,
            "confirmed_digest": digest,
            "visit_open": lambda: True,
            "read_workspaces": read_workspaces,
        }

        def change_consent(allowed, actor=OWNER, **overrides):
            return set_owner_monitor_inbox_consent(
                scheduler,
                definitions,
                authority,
                actor_user_id=actor,
                allowed=allowed,
                **(args | overrides),
            )

        if scenario == "definition-changed-during-consent-save":
            from rex.proactivity import unattended

            write = unattended.atomic_write_text
            read_definition = definitions.get

            def observe_definition(*args, **kwargs):
                nonlocal definition_read
                result = read_definition(*args, **kwargs)
                definition_read = True
                return result

            def check_before_replace(path, data, *, before_replace):
                def check():
                    nonlocal checking_consent_write, definition_read
                    checking_consent_write = True
                    definition_read = False
                    before_replace()

                write(path, data, before_replace=check)

            monkeypatch.setattr(definitions, "get", observe_definition)
            monkeypatch.setattr(unattended, "atomic_write_text", check_before_replace)
            with pytest.raises(PermissionError):
                change_consent(True)
            assert definition_changed
            assert authority.monitor_inbox_consent_deadlines(OWNER, actor_user_id=OWNER) == {}
            return

        if scenario == "allowed":
            with pytest.raises(PermissionError):
                change_consent(True, OTHER)
            with pytest.raises(PermissionError):
                change_consent(True, confirmed_digest="0" * 64)
            with pytest.raises(PermissionError):
                change_consent(True, visit_open=lambda: False)
        if scenario != "ordinary-grants":
            assert change_consent(True) == now + timedelta(hours=24)
        if scenario == "paused":
            scheduler.update_job(job.job_id, enabled=False)
            paused = scheduler.get_job(job.job_id)
            assert paused is not None
            job = register_owner_monitor(
                scheduler,
                definitions,
                authority,
                actor_user_id=OWNER,
                agent_id=definition.agent_id,
                interval_seconds=60,
                read_workspaces=read_workspaces,
                confirmed_pause=(job.job_id, scheduler.monitor_pause_revision(paused)),
            )
            assert scheduler.monitor_inbox_revision(job) != digest

        add = NotificationStore.add
        definition_path = definitions.path_for(OWNER, definition.agent_id)
        read_text = Path.read_text

        def observe_definition_read(path, *args, **kwargs):
            nonlocal definition_read
            data = read_text(path, *args, **kwargs)
            if in_inbox_gate and path == definition_path:
                definition_read = True
            return data

        monkeypatch.setattr(Path, "read_text", observe_definition_read)

        def change_before_gate(store, notice, *, skip_duplicate=False, may_publish=None):
            def gate():
                nonlocal in_inbox_gate
                if scenario == "revoked":
                    assert change_consent(False) is None
                if scenario == "quiet-hours":
                    authority.set_quiet_hours(
                        owner_user_id=OWNER,
                        actor_user_id=OWNER,
                        quiet_hours=QuietHours(time(16), time(17), "UTC"),
                    )
                in_inbox_gate = True
                try:
                    return may_publish()
                finally:
                    in_inbox_gate = False

            if scenario == "store-failed":
                raise OperationalError("fixture write failure")
            return add(store, notice, skip_duplicate=skip_duplicate, may_publish=gate)

        monkeypatch.setattr(NotificationStore, "add", change_before_gate)
        binding.install_callback(asyncio.get_running_loop())
        now = job.next_run
        assert await asyncio.to_thread(scheduler.run_due_jobs) == [job.job_id]
        assert await asyncio.to_thread(scheduler.run_due_jobs) == []
        assert calls == [True]
        assert scheduler.get_metrics()["successful_runs"] == 1
        notices = NotificationStore(owner_user_id=OWNER).get_unread()
        assert NotificationStore(owner_user_id=OTHER).get_unread() == []
        if scenario == "definition-changed-during-workspace-read":
            assert definition_changed
        if scenario == "allowed":
            assert len(notices) == 1
            assert (notices[0].channel, notices[0].source, notices[0].body) == (
                "inbox",
                "agent_monitor",
                "A scheduled monitor run completed.",
            )
        else:
            assert notices == []
        if scenario == "revoked-during-workspace-read":
            assert revoked_during_workspace_read

    asyncio.run(exercise())


def test_completed_monitor_notice_deduplicates_utc_occurrence_without_unreading(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path / "household"))
    owner_store = NotificationStore(owner_user_id=OWNER)
    due_at = datetime(2026, 11, 22, 16, tzinfo=UTC)
    Notifier.record_completed_monitor_inbox(
        OWNER, "fixture-monitor", due_at, may_publish=lambda: True
    )
    (first,) = owner_store.get_unread()
    assert owner_store.mark_read(first.id)
    Notifier.record_completed_monitor_inbox(
        OWNER, "fixture-monitor", due_at, may_publish=lambda: True
    )
    assert owner_store.get_unread() == []
    assert owner_store.get(first.id).read_at is not None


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


@pytest.mark.parametrize("change", ["monitoring", "workspace", "definition"])
def test_monitor_registration_rechecks_authority_during_final_write(tmp_path, monkeypatch, change):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path / "users")
    definition = definitions.save(_definition(), actor_user_id=OWNER)
    now = datetime(2026, 11, 25, 6, tzinfo=UTC)

    def clock():
        return now

    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path / "grants"), clock=clock)
    grant = authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=clock)
    write_jobs = scheduler._write_jobs
    get_definition = definitions.get
    writing = False
    changed = False
    workspaces = frozenset({definition.workspace_scope})

    def during_write(*, before_replace=None):
        nonlocal writing
        writing = True
        write_jobs(before_replace=before_replace)

    def read_definition(*args, **kwargs):
        nonlocal changed, workspaces
        selected = get_definition(*args, **kwargs)
        if writing and not changed:
            changed = True
            if change == "definition":
                definitions.save(replace(definition, name="Changed agent"), actor_user_id=OWNER)
            elif change == "workspace":
                workspaces = frozenset()
            else:
                assert authority.revoke(
                    owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
                )
        return selected

    monkeypatch.setattr(scheduler, "_write_jobs", during_write)
    monkeypatch.setattr(definitions, "get", read_definition)
    with pytest.raises(MonitorScheduleConflict, match="authority changed"):
        register_owner_monitor(
            scheduler,
            definitions,
            authority,
            actor_user_id=OWNER,
            agent_id=definition.agent_id,
            interval_seconds=3600,
            read_workspaces=lambda _: workspaces,
        )
    assert changed
    assert scheduler.list_jobs() == []
    assert Scheduler(scheduler.jobs_file, now_func=clock).list_jobs() == []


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
    ("wall_schedule", "after", "expected"),
    [
        ("daily:09:00@America/Chicago", (2026, 3, 7, 15), (2026, 3, 8, 14)),
        ("daily:02:30@America/Chicago", (2026, 3, 8, 0), (2026, 3, 9, 7, 30)),
        ("daily:01:30@America/Chicago", (2026, 11, 1, 0), (2026, 11, 1, 6, 30)),
        ("daily:01:30@America/Chicago", (2026, 11, 1, 6, 30), (2026, 11, 2, 7, 30)),
    ],
)
def test_daily_monitor_uses_reviewed_wall_time_across_clock_changes(wall_schedule, after, expected):
    daily = DailyMonitorSchedule.parse(wall_schedule)
    assert daily.next_after(datetime(*after, tzinfo=UTC)) == datetime(*expected, tzinfo=UTC)


def test_daily_monitor_persists_and_settles_one_due_occurrence_after_restart(tmp_path):
    now = datetime(2026, 10, 31, 16, tzinfo=UTC)
    jobs = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs, now_func=lambda: now)
    registered = scheduler.add_agent_monitor(
        monitor_registration_binding(_definition()),
        name="Fixture daily monitor",
        interval_seconds=3600,
        check_registration=lambda: True,
        daily_schedule="daily:01:30@America/Chicago",
    )
    assert registered is not None
    assert registered.next_run == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    now = datetime(2026, 11, 1, 7, 30, tzinfo=UTC)
    restarted = Scheduler(jobs, now_func=lambda: now)
    ran = []
    restarted.register_callback(AGENT_MONITOR_CALLBACK, lambda job: ran.append(job.next_run))
    assert restarted.run_due_jobs(agent_monitors_only=True) == [registered.job_id]
    assert restarted.run_due_jobs(agent_monitors_only=True) == []
    assert ran == [registered.next_run]
    saved = Scheduler(jobs, now_func=lambda: now).get_job(registered.job_id)
    assert saved is not None
    assert saved.next_run == datetime(2026, 11, 2, 7, 30, tzinfo=UTC)


@pytest.mark.parametrize("binding", [None, "daily:09:00@UTC"])
def test_daily_monitor_rejects_a_missing_or_different_cadence_binding(tmp_path, binding):
    now = datetime(2026, 12, 4, tzinfo=UTC)
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
    job = scheduler.add_agent_monitor(
        monitor_registration_binding(_definition()),
        name="Fixture daily monitor",
        interval_seconds=3600,
        check_registration=lambda: True,
        daily_schedule="daily:10:00@UTC",
    )
    assert job is not None
    record = job.to_dict()
    assert record["agent_monitor"].pop("daily_schedule", None) == job.schedule
    if binding is not None:
        record["agent_monitor"]["daily_schedule"] = binding
    with pytest.raises(ValueError, match="invalid daily monitor binding"):
        ScheduledJob.from_dict(record)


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
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as connection:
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
        "journal-unavailable-at-commit",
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


@pytest.mark.parametrize("settlement", ["wait-timeout", "cancelled", "worker-timeout"])
def test_scheduler_records_the_result_it_can_observe(tmp_path, monkeypatch, settlement):
    now = datetime(2026, 11, 22, 16, tzinfo=UTC)
    scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=lambda: now)
    definition = _definition()
    job = scheduler.add_agent_monitor(
        monitor_registration_binding(definition),
        name=definition.name,
        interval_seconds=60,
        check_registration=lambda: True,
    )
    assert job is not None
    now = job.next_run + timedelta(seconds=1)

    class ImmediateWaitFuture(Future):
        def result(self, timeout=None):
            return super().result(timeout=0)

        def exception(self, timeout=None):
            return super().exception(timeout=0)

    future = ImmediateWaitFuture()
    if settlement == "cancelled":
        future.cancel()
    elif settlement == "worker-timeout":
        future.set_exception(TimeoutError("synthetic error returned by the worker"))

    def submit(work, _loop):
        work.close()
        return future

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", submit)
    runtime = Mock(spec=AgentRuntime)
    runtime.monitor_was_claimed.return_value = False
    loop = Mock(spec=asyncio.AbstractEventLoop)
    loop.is_running.return_value = True
    OwnerAgentMonitors(scheduler, runtime, Mock(), Mock()).install_callback(loop)

    assert scheduler.run_due_jobs() == []
    unknown = settlement != "worker-timeout"
    assert future.cancelled() is unknown
    metrics = scheduler.get_metrics()
    assert metrics["successful_runs"] == 0
    assert metrics["failed_runs"] == int(not unknown)
    assert metrics["interrupted_runs"] == int(unknown)
    saved = Scheduler(jobs_file=scheduler.jobs_file, now_func=lambda: now).get_job(job.job_id)
    assert saved is not None and saved.run_count == 1 and saved.next_run > now
    assert saved.last_interrupted_at == (now if unknown else None)
    assert saved.last_run_at == (None if unknown else now)
    assert scheduler.run_due_jobs() == []
    runtime.invoke_unattended_monitor.assert_called_once()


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
    journal_commit_unavailable = grant_state == "journal-unavailable-at-commit"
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
        def _connect(self, owner, **kwargs):
            nonlocal grant, admission_time_offset, expire_in_journal
            with super()._connect(owner, **kwargs) as connection:
                if self._starting and expire_in_journal:
                    expire_in_journal = False
                    admission_time_offset += 301_000_000_000
                if self._starting and grant_state == "revoked-in-journal" and grant is not None:
                    assert authority.revoke(
                        owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
                    )
                    grant = None
                yield connection
                if self._starting and journal_commit_unavailable:
                    raise OperationalError("synthetic journal commit failure")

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
        if journal_commit_unavailable:
            assert not runs.has_monitor_occurrence(
                MonitorOccurrence("schedule", job.job_id, due_at),
                actor_user_id=OWNER,
                workspace_scope=definition.workspace_scope,
            )

        # The original occurrence and retry delay survive a scheduler restart.
        scheduler = Scheduler(jobs_file=jobs_file, now_func=clock)
        if grant_state == "core-loop-not-running":
            callback = build_monitor(core_loop)
        scheduler.register_callback("agent_monitor", callback)
        workspace_allowed = True
        workspace_unavailable = False
        journal_unavailable = False
        journal_commit_unavailable = False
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
