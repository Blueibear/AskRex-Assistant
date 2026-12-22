"""The existing scheduler can deliver an authorized monitor occurrence."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from sqlite3 import OperationalError
from threading import Event
from time import monotonic_ns
from unittest.mock import Mock

import pytest

from rex import permissions
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import INBOX_AGENT_SOURCE, AgentRunStatus, AgentRunStore, MonitorOccurrence
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.capabilities.registry import CapabilityRegistry
from rex.file_transactions import lock_path_for
from rex.file_transactions import os as transaction_os
from rex.notification import Notifier
from rex.notifications.models import NotificationStore
from rex.proactivity import scheduled_monitor
from rex.proactivity.inbox_monitor import _run_agent as run_inbox_agent
from rex.proactivity.scheduled_monitor import (
    OwnerAgentMonitors,
    ScheduledAgentMonitor,
    monitor_registration_binding,
    register_owner_monitor,
    set_owner_monitor_inbox_consent,
)
from rex.proactivity.unattended import (
    AgentConsentTarget,
    CalendarAgentTarget,
    QuietHours,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)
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
from tests.test_agent_run import OTHER, OWNER, _context, _definition


@pytest.mark.parametrize(
    "policy, available",
    [
        ({}, True),
        ({"approval_policy": {"requires_approval": True}}, False),
        ({"resource_policy": {"max_tool_calls": -1}}, False),
    ],
)
def test_owner_monitor_readiness_agrees_with_runtime_policy(
    tmp_path, monkeypatch, policy, available
):
    from bridge import rex_agent_workspaces_bridge, rex_tasks_bridge

    definition = _definition(**policy)
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))
    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    workspaces = frozenset({definition.workspace_scope})
    scheduler = Scheduler(tmp_path / "jobs.json")
    monkeypatch.setattr(scheduled_monitor, "UnattendedAuthority", lambda: authority)
    monkeypatch.setattr(scheduled_monitor, "AgentDefinitionStore", lambda: definitions)
    monkeypatch.setattr(scheduled_monitor, "read_agent_workspace_grants", lambda _: workspaces)
    monkeypatch.setattr(rex_agent_workspaces_bridge, "get_scheduler", lambda: scheduler)
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)

    candidates, _ = rex_agent_workspaces_bridge._monitor_candidates(
        OWNER, [definition], workspaces, authority, require_current=lambda: None, can_schedule=True
    )
    assert bool(candidates) is available
    registration = {
        "actor_user_id": OWNER,
        "agent_id": definition.agent_id,
        "interval_seconds": 3600,
        "read_workspaces": lambda _: workspaces,
    }
    if available:
        job = register_owner_monitor(scheduler, definitions, authority, **registration)
    else:
        with pytest.raises(PermissionError, match="execution policy"):
            register_owner_monitor(scheduler, definitions, authority, **registration)
        assert scheduler.list_jobs() == []
        # Older registrations are still visible and manageable in Tasks.
        job = scheduler.add_agent_monitor(
            monitor_registration_binding(definition),
            name=definition.name,
            interval_seconds=3600,
            check_registration=lambda: True,
        )
    assert job is not None
    (task,) = rex_tasks_bridge._handle_list(OWNER)["tasks"]
    assert bool(task["nextRun"]) is available
    assert task.get("monitorBlocked", False) is not available

    if available:

        def unavailable(*_args, **_kwargs):
            raise OSError("synthetic consent read failure")

        monkeypatch.setattr(authority, "admit", unavailable)
        (blocked,) = rex_tasks_bridge._handle_list(OWNER)["tasks"]
        assert blocked["monitorBlocked"] is True and blocked["nextRun"] == ""


def test_scheduled_inbox_consent_rejects_replaced_workspace_grant(tmp_path, monkeypatch):
    from rex.proactivity import unattended

    monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "users.db")
    definition = _definition()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    scheduler = Scheduler(tmp_path / "jobs.json")
    job = scheduler.add_agent_monitor(
        monitor_registration_binding(definition),
        name=definition.name,
        interval_seconds=3600,
        check_registration=lambda: True,
    )
    digest = scheduler.monitor_inbox_revision(job)
    assert digest is not None
    authority = UnattendedAuthority(UnattendedGrantStore(root=tmp_path))

    def set_workspace(allowed):
        permissions.set_agent_workspace_grant(
            OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=allowed
        )

    def change_consent(allowed):
        return set_owner_monitor_inbox_consent(
            scheduler,
            definitions,
            authority,
            actor_user_id=OWNER,
            job_id=job.job_id,
            confirmed_digest=digest,
            allowed=allowed,
            visit_open=lambda: True,
        )

    set_workspace(True)
    write = unattended.atomic_write_text

    def renew_before_replace(path, data, *, before_replace):
        def check():
            set_workspace(False)
            set_workspace(True)
            before_replace()

        write(path, data, before_replace=check)

    with monkeypatch.context() as patch:
        patch.setattr(unattended, "atomic_write_text", renew_before_replace)
        with pytest.raises(PermissionError):
            change_consent(True)
    assert authority.admit_monitor_inbox(OWNER, digest) is None
    assert change_consent(True) is not None
    set_workspace(False)
    assert change_consent(False) is None
    assert authority.admit_monitor_inbox(OWNER, digest) is None


@pytest.mark.parametrize(
    "scenario",
    [
        "allowed",
        "ordinary-grants",
        "revoked",
        "monitoring-renewed-before-inbox-write",
        "monitoring-renewed-before-agent-admission",
        "workspace-renewed-before-inbox-write",
        "workspace-renewed-before-agent-admission",
        "revoked-during-workspace-read",
        "workspace-revoked-during-inbox-schedule-check",
        "consent-revoked-during-final-workspace-check",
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
        monitor_grant = authority.grant(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind="monitor",
            source="schedule",
            lifetime=timedelta(hours=1),
        )
        for channel in ("desktop", "mobile"):
            authority.grant(
                owner_user_id=OWNER,
                actor_user_id=OWNER,
                kind="notify",
                source="schedule",
                channel=channel,
                lifetime=timedelta(hours=1),
            )
        calls = []
        replacement_grant = None
        in_inbox_gate = False
        definition_read = False
        revoked_during_workspace_read = False
        definition_changed = False
        checking_consent_write = False
        workspace_allowed = True
        exact_definition_read = False
        workspace_checked_after_exact_read = False
        renewed_workspace = False
        after_claim_lookup = False

        def set_workspace(allowed: bool) -> None:
            permissions.set_agent_workspace_grant(
                OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=allowed
            )

        def renew_workspace() -> None:
            nonlocal renewed_workspace
            set_workspace(False)
            set_workspace(True)
            renewed_workspace = True

        async def pipeline(*_):
            calls.append(True)
            return "fixture model reply that must stay private"

        def read_workspaces(owner):
            nonlocal revoked_during_workspace_read, definition_changed
            nonlocal workspace_checked_after_exact_read
            if exact_definition_read:
                workspace_checked_after_exact_read = True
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
            if owner != OWNER or not workspace_allowed:
                return frozenset()
            return frozenset({definition.workspace_scope})

        workspace_reader = {"read_workspaces": read_workspaces}
        if scenario in {
            "workspace-renewed-before-inbox-write",
            "workspace-renewed-before-agent-admission",
        }:
            monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "users.db")
            set_workspace(True)
            workspace_reader = {}
        scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=clock)
        runtime = AgentRuntime(
            definitions=definitions,
            runs=AgentRunStore(root=tmp_path),
            engine=TurnEngine(),
            registry=CapabilityRegistry(),
            read_permissions=lambda _: frozenset(),
            unattended_authority=authority,
            pipeline=pipeline,
            **workspace_reader,
        )
        binding = OwnerAgentMonitors(scheduler, runtime, definitions, authority, **workspace_reader)
        changed_after_claim_lookup = scenario in {
            "workspace-renewed-before-agent-admission",
            "monitoring-renewed-before-agent-admission",
        }
        if changed_after_claim_lookup:
            was_claimed = runtime.monitor_was_claimed

            def renew_after_lookup(*args, **kwargs):
                nonlocal after_claim_lookup, replacement_grant
                claimed = was_claimed(*args, **kwargs)
                if not after_claim_lookup:
                    after_claim_lookup = True
                    if scenario == "workspace-renewed-before-agent-admission":
                        renew_workspace()
                    else:
                        assert authority.revoke(
                            owner_user_id=OWNER,
                            actor_user_id=OWNER,
                            grant_id=monitor_grant.grant_id,
                        )
                        replacement_grant = authority.grant(
                            owner_user_id=OWNER,
                            actor_user_id=OWNER,
                            kind="monitor",
                            source="schedule",
                            lifetime=timedelta(hours=1),
                        )
                return claimed

            monkeypatch.setattr(runtime, "monitor_was_claimed", renew_after_lookup)
        job = binding.register(
            actor_user_id=OWNER, agent_id=definition.agent_id, interval_seconds=60
        )
        digest = scheduler.monitor_inbox_revision(job)
        args = {
            "job_id": job.job_id,
            "confirmed_digest": digest,
            "visit_open": lambda: True,
            **workspace_reader,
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
        definition_reads_after_claim_lookup = 0

        def observe_definition_read(path, *args, **kwargs):
            nonlocal definition_read, definition_reads_after_claim_lookup
            data = read_text(path, *args, **kwargs)
            if after_claim_lookup and path == definition_path:
                definition_reads_after_claim_lookup += 1
            if in_inbox_gate and path == definition_path:
                definition_read = True
            return data

        monkeypatch.setattr(Path, "read_text", observe_definition_read)

        if scenario == "workspace-revoked-during-inbox-schedule-check":
            read_definition = definitions.get
            schedule_current = scheduler.resident_occurrence_is_current
            definition_reads = 0

            def track_exact_read(*args, **kwargs):
                nonlocal definition_reads, exact_definition_read
                result = read_definition(*args, **kwargs)
                if in_inbox_gate:
                    definition_reads += 1
                    exact_definition_read = definition_reads == 2
                return result

            def revoke_after_schedule_read(occurrence):
                nonlocal workspace_allowed
                current = schedule_current(occurrence)
                if in_inbox_gate and workspace_checked_after_exact_read:
                    workspace_allowed = False
                return current

            monkeypatch.setattr(definitions, "get", track_exact_read)
            monkeypatch.setattr(
                scheduler, "resident_occurrence_is_current", revoke_after_schedule_read
            )

        if scenario == "consent-revoked-during-final-workspace-check":
            read_definition = definitions.get
            definition_reads = 0
            workspace_checks_after_readback = 0

            def track_readback(*args, **kwargs):
                nonlocal definition_reads, exact_definition_read
                result = read_definition(*args, **kwargs)
                if in_inbox_gate:
                    definition_reads += 1
                    exact_definition_read = definition_reads == 2
                return result

            def revoke_on_workspace_read(owner):
                nonlocal workspace_checks_after_readback, revoked_during_workspace_read
                workspaces = read_workspaces(owner)
                if in_inbox_gate and exact_definition_read:
                    workspace_checks_after_readback += 1
                    if workspace_checks_after_readback == 2:
                        assert change_consent(False) is None
                        revoked_during_workspace_read = True
                return workspaces

            monkeypatch.setattr(definitions, "get", track_readback)
            monkeypatch.setattr(binding, "_read_workspaces", revoke_on_workspace_read)

        def change_before_gate(store, notice, *, skip_duplicate=False, may_publish=None):
            def gate():
                nonlocal in_inbox_gate, replacement_grant
                if scenario == "revoked":
                    assert change_consent(False) is None
                if (
                    scenario == "monitoring-renewed-before-inbox-write"
                    and replacement_grant is None
                ):
                    assert authority.revoke(
                        owner_user_id=OWNER, actor_user_id=OWNER, grant_id=monitor_grant.grant_id
                    )
                    replacement_grant = authority.grant(
                        owner_user_id=OWNER,
                        actor_user_id=OWNER,
                        kind="monitor",
                        source="schedule",
                        lifetime=timedelta(hours=1),
                    )
                if scenario == "workspace-renewed-before-inbox-write" and not renewed_workspace:
                    renew_workspace()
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
        if changed_after_claim_lookup:
            assert await asyncio.to_thread(scheduler.run_due_jobs) == []
            retained = scheduler.get_job(job.job_id)
            assert retained is not None and retained.next_run == now
            assert after_claim_lookup and definition_reads_after_claim_lookup == 0
            assert calls == []
            now += timedelta(minutes=1)
        assert await asyncio.to_thread(scheduler.run_due_jobs) == [job.job_id]
        assert await asyncio.to_thread(scheduler.run_due_jobs) == []
        assert calls == [True]
        assert scheduler.get_metrics()["successful_runs"] == 1
        if scenario == "monitoring-renewed-before-inbox-write":
            assert replacement_grant is not None
            assert (
                authority.check(OWNER, "monitor", "schedule").grant_id == replacement_grant.grant_id
            )
        notices = NotificationStore(owner_user_id=OWNER).get_unread()
        assert NotificationStore(owner_user_id=OTHER).get_unread() == []
        if scenario == "definition-changed-during-workspace-read":
            assert definition_changed
        if scenario == "allowed" or changed_after_claim_lookup:
            assert len(notices) == 1
            assert (notices[0].channel, notices[0].source, notices[0].body) == (
                "inbox",
                "agent_monitor",
                "A scheduled monitor run completed.",
            )
        else:
            assert notices == []
        if scenario in {
            "monitoring-renewed-before-inbox-write",
            "workspace-renewed-before-inbox-write",
        }:
            next_job = scheduler.get_job(job.job_id)
            assert next_job is not None and next_job.next_run > now
            now = next_job.next_run
            assert await asyncio.to_thread(scheduler.run_due_jobs) == [job.job_id]
            assert calls == [True, True]
            assert len(NotificationStore(owner_user_id=OWNER).get_unread()) == 1
        if scenario in {
            "revoked-during-workspace-read",
            "consent-revoked-during-final-workspace-check",
        }:
            assert revoked_during_workspace_read
        if scenario == "workspace-revoked-during-inbox-schedule-check":
            assert not workspace_allowed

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
    [
        None,
        "pause",
        "remove",
        "definition",
        "unsupported-approval-policy",
        "invalid-resource-policy",
        "workspace",
        "grant",
        "crash-before",
        "crash-after",
        "pause-during-recovery",
        "workspace-during-recovery",
        "grant-during-recovery",
        "pause-in-final-recovery-workspace-check",
        "definition-in-final-recovery-workspace-check",
        "orphan-in-other-workspace",
    ],
)
def test_registered_owner_monitor_reloads_and_checks_authority_at_claim(tmp_path, change):
    asyncio.run(_exercise_registered_monitor(tmp_path, change))


def _recovery_definitions(tmp_path, in_recovery_transaction, retire_on_workspace_check):
    class Definitions(AgentDefinitionStore):
        def get(self, *args, require_current_access=None, **kwargs):
            if not in_recovery_transaction.is_set() or require_current_access is None:
                return super().get(*args, require_current_access=require_current_access, **kwargs)
            checks = 0

            def observe_readback():
                nonlocal checks
                checks += 1
                if checks == 2:
                    retire_on_workspace_check.set()
                require_current_access()

            return super().get(*args, require_current_access=observe_readback, **kwargs)

    definitions = Definitions(users_data_dir=tmp_path / "users")
    return definitions


def _registered_monitor_journal(
    tmp_path,
    change,
    recovery_changes,
    in_recovery_transaction,
    claim_edit,
    recovery_reads,
    journal_opens,
):
    retire_during_workspace_check = change in {
        "pause-in-final-recovery-workspace-check",
        "definition-in-final-recovery-workspace-check",
    }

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
            before_open = kwargs.get("before_open")
            if before_open is not None and not self.starting:

                def record_open():
                    before_open()
                    journal_opens.append(owner)

                kwargs["before_open"] = record_open
            with super()._connect(owner, **kwargs) as connection:
                if change in recovery_changes or retire_during_workspace_check:

                    def trace(statement):
                        if statement == "BEGIN IMMEDIATE":
                            if retire_during_workspace_check:
                                in_recovery_transaction.set()
                            else:
                                recovery_changes.pop(change)()
                        if "FROM agent_runs" in statement and "ORDER BY rowid" in statement:
                            recovery_reads.append(statement)

                    connection.set_trace_callback(trace)
                if self.starting and claim_edit:
                    claim_edit.pop()()
                yield connection

    journal = Journal(root=tmp_path / "runs")
    if change in recovery_changes or retire_during_workspace_check:
        with journal._connect(OWNER):
            pass
    return journal


def _register_and_check_binding(monitors, scheduler, management, definition, policy):
    with pytest.raises(PermissionError):
        monitors.register(actor_user_id=OTHER, agent_id=definition.agent_id, interval_seconds=60)
    if policy:
        # Simulate an exact registration saved before the policy check on creation.
        job = scheduler.add_agent_monitor(
            monitor_registration_binding(definition),
            name=definition.name,
            interval_seconds=60,
            check_registration=lambda: True,
        )
    else:
        job = monitors.register(
            actor_user_id=OWNER, agent_id=definition.agent_id, interval_seconds=60
        )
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
    return job, legacy


async def _crash_after_claim(change, runtime, definition, job, now, scheduler):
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
                        authorization=AuthorizationSnapshotRef("agent-monitor", "live-owner-grant"),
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


def _change_before_claim(
    change, definitions, definition, workspaces, revoke_grant, claim_edit, management, job
):
    if change == "definition":
        definitions.save(
            replace(definition, instructions="Changed instructions"), actor_user_id=OWNER
        )
    elif change == "workspace":
        workspaces.clear()
    elif change == "grant":
        revoke_grant()
    else:
        if change == "pause":
            claim_edit.append(lambda: management.update_job(job.job_id, enabled=False))
        if change == "remove":
            claim_edit.append(lambda: management.remove_job(job.job_id))


def _assert_blocked_schedule(
    change, persisted, now, policy, recovery_reads, journal_opens, restarted
):
    assert restarted.get_metrics()["total_runs"] == 0
    if change in {"pause-during-recovery", "pause-in-final-recovery-workspace-check"}:
        assert not persisted.enabled
    if change in {
        "pause-during-recovery",
        "workspace-during-recovery",
        "grant-during-recovery",
        "pause-in-final-recovery-workspace-check",
        "definition-in-final-recovery-workspace-check",
    }:
        assert not recovery_reads
    if policy or change in {"workspace", "grant", "definition"}:
        assert not journal_opens
    if change != "remove":
        assert persisted.next_run == now and persisted.run_count == 0


def _assert_orphan_scope(journal, current_orphan, other_orphan):
    current = journal.get(
        current_orphan.run_id,
        actor_user_id=OWNER,
        workspace_scope=current_orphan.workspace_scope,
    )
    other = journal.get(
        other_orphan.run_id, actor_user_id=OWNER, workspace_scope=other_orphan.workspace_scope
    )
    assert current is not None and current.status is AgentRunStatus.INTERRUPTED
    assert other is not None and other.status is AgentRunStatus.RUNNING
    assert journal.reconcile_interrupted(actor_user_id=OWNER) == (
        replace(other, status=AgentRunStatus.INTERRUPTED),
    )


async def _check_interrupted_claim(restarted, management, job, now, seen):
    assert await asyncio.to_thread(restarted.run_due_jobs, agent_monitors_only=True) == []
    recovered = management.get_job(job.job_id)
    assert recovered.run_count == 1 and recovered.next_run > now
    assert recovered.last_interrupted_at == now and seen == [OWNER]


async def _exercise_registered_monitor(tmp_path, change):
    now = datetime(2026, 11, 24, 14, tzinfo=UTC)

    def clock():
        return now

    in_recovery_transaction = Event()
    retire_on_workspace_check = Event()
    definitions = _recovery_definitions(
        tmp_path, in_recovery_transaction, retire_on_workspace_check
    )
    policy = {
        "unsupported-approval-policy": {"approval_policy": {"requires_approval": True}},
        "invalid-resource-policy": {"resource_policy": {"max_tool_calls": -1}},
    }.get(change, {})
    definition = definitions.save(_definition(**policy), actor_user_id=OWNER)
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
        if retire_on_workspace_check.is_set():
            retire_on_workspace_check.clear()
            in_recovery_transaction.clear()
            if change == "pause-in-final-recovery-workspace-check":
                management.update_job(job.job_id, enabled=False)
            else:
                definitions.save(
                    replace(definition, instructions="Changed during recovery"), actor_user_id=OWNER
                )
        return workspaces.get(owner, frozenset())

    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file, now_func=clock)
    management = Scheduler(jobs_file, now_func=clock)
    seen = []
    recovery_reads = []
    journal_opens = []

    def revoke_grant():
        authority.revoke(owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id)

    recovery_changes = {
        "pause-during-recovery": lambda: management.update_job(job.job_id, enabled=False),
        "workspace-during-recovery": workspaces.clear,
        "grant-during-recovery": revoke_grant,
    }

    claim_edit = []

    async def pipeline(events, admitted_definition, _authorize):
        assert admitted_definition == definition
        seen.append(events.context.user_id)

    journal = _registered_monitor_journal(
        tmp_path,
        change,
        recovery_changes,
        in_recovery_transaction,
        claim_edit,
        recovery_reads,
        journal_opens,
    )
    runtime = AgentRuntime(
        definitions=definitions,
        runs=journal,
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
    job, legacy = _register_and_check_binding(monitors, scheduler, management, definition, policy)

    now = job.next_run
    if change == "orphan-in-other-workspace":
        with closing(AgentRunStore(root=tmp_path / "runs")) as previous:
            current_orphan = previous.start(
                definition,
                replace(_context(), response_mode=ResponseMode.AUTOMATION),
                workspace_scope=definition.workspace_scope,
                monitor_occurrence=MonitorOccurrence("schedule", "previous-schedule", now),
            )
            other_definition = replace(definition, workspace_scope="other-workspace")
            other_orphan = previous.start(
                other_definition,
                replace(_context(), response_mode=ResponseMode.AUTOMATION),
                workspace_scope=other_definition.workspace_scope,
                monitor_occurrence=MonitorOccurrence("schedule", "other-schedule", now),
            )
    if change in {"crash-before", "crash-after"}:
        await _crash_after_claim(change, runtime, definition, job, now, scheduler)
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
    _change_before_claim(
        change, definitions, definition, workspaces, revoke_grant, claim_edit, management, job
    )

    executed = await asyncio.to_thread(restarted.run_due_jobs, agent_monitors_only=True)
    persisted = management.get_job(job.job_id)
    if change in {None, "crash-before", "orphan-in-other-workspace"}:
        assert executed == [job.job_id] and seen == [OWNER]
        assert persisted.run_count == 1
    elif change == "crash-after":
        assert executed == [] and seen == [OWNER]
        assert persisted.run_count == 0 and persisted.next_run == now
        assert not journal_opens
        authority.grant(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind="monitor",
            source="schedule",
            lifetime=timedelta(hours=1),
        )
        now += timedelta(minutes=1)
        await _check_interrupted_claim(restarted, management, job, now, seen)
    else:
        assert executed == [] and seen == []
        _assert_blocked_schedule(
            change, persisted, now, policy, recovery_reads, journal_opens, restarted
        )
    assert management.get_job(legacy.job_id).run_count == 0
    if change == "orphan-in-other-workspace":
        _assert_orphan_scope(journal, current_orphan, other_orphan)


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
        "terminal-write-unavailable",
        "terminal-confirmation-unavailable",
        "worker-failed",
        "failed-terminal-write-unavailable",
        "failed-terminal-confirmation-unavailable",
        "core-loop-not-running",
        "core-loop-refused-submission",
        "definition-unreadable",
        "permissions-unavailable",
        "malformed-permission-grants",
        "inactive-agent",
        "unsupported-agent-policy",
        "invalid-agent-budget",
        "revoked-after-run",
        "workspace-revoked-after-claim",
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
    definitions = AgentDefinitionStore(users_data_dir=tmp_path / "users")
    definition = definitions.save(_definition(), actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path / "grants"), clock=lambda: now)
    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=1),
    )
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
    cancel = future.cancel
    reasons_at_cancel = []

    def observe_cancel():
        context = runtime.invoke_unattended_monitor.call_args.args[1]
        reasons_at_cancel.append(context.cancellation.reason)
        return cancel()

    monkeypatch.setattr(future, "cancel", observe_cancel)
    loop = Mock(spec=asyncio.AbstractEventLoop)
    loop.is_running.return_value = True
    OwnerAgentMonitors(
        scheduler,
        runtime,
        definitions,
        authority,
        read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
    ).install_callback(loop)

    assert scheduler.run_due_jobs() == []
    unknown = settlement != "worker-timeout"
    assert future.cancelled() is unknown
    expected_cancellation = ["scheduled_monitor_timeout"] if settlement == "wait-timeout" else []
    assert reasons_at_cancel == expected_cancellation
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


@pytest.mark.parametrize("source", ["calendar", "inbox"])
@pytest.mark.parametrize("worker_timeout", [False, True], ids=["wait-expiry", "worker-timeout"])
def test_event_monitor_distinguishes_wait_expiry_and_worker_timeout(
    tmp_path, monkeypatch, source, worker_timeout
):
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path), clock=lambda: now)
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = definitions.save(_definition(), actor_user_id=OWNER)
    workspace = definition.workspace_scope
    binding = "a" * 64
    revision = definition_revision(definition)
    if source == "calendar":
        authority.set_calendar_consent(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind=UnattendedKind.MONITOR,
            binding_digest=binding,
            allowed=True,
            require_current_consent=lambda: None,
        )
        _, monitor = authority.admit_calendar(OWNER, UnattendedKind.MONITOR, binding)
        assert monitor is not None
        target = CalendarAgentTarget(definition.agent_id, workspace, revision)
        authority.set_calendar_agent_consent(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            definition_digest=revision,
            monitor=monitor,
            confirmed_digest=authority.calendar_agent_review_digest(
                revision, monitor, target=target
            ),
            require_current_review=lambda: None,
            target=target,
        )
    else:
        review = {
            "owner_user_id": OWNER,
            "actor_user_id": OWNER,
            "target": AgentConsentTarget(definition.agent_id, workspace, revision),
            "mailbox_key": binding,
        }
        authority.set_inbox_agent_consent(
            **review,
            confirmed_digest=authority.review_inbox_agent_consent(**review),
            require_current_review=lambda: None,
        )

    due_at = now
    now += timedelta(seconds=1)
    runs = AgentRunStore(root=tmp_path)
    started = Event()
    contexts = []
    cancellation_at_future_cancel = []
    submit_to_core = asyncio.run_coroutine_threadsafe

    async def exercise():
        finished = asyncio.Event()

        async def pipeline(events, _active, _authorize):
            contexts.append(events.context)
            started.set()
            if worker_timeout:
                raise TimeoutError("synthetic worker timeout")
            await asyncio.Future()

        def submit(work, loop):
            async def observe_finish():
                try:
                    return await work
                finally:
                    finished.set()

            future = submit_to_core(observe_finish(), loop)

            def bounded_wait(method, timeout):
                assert timeout == 35
                assert started.wait(timeout=5)
                return method(timeout=5 if worker_timeout else 0)

            def wait_result(timeout=None):
                if timeout is None:
                    return future.result(timeout=0)
                return bounded_wait(future.result, timeout)

            def cancel_future():
                cancellation_at_future_cancel.append(contexts[0].cancellation.reason)
                return future.cancel()

            return Mock(
                result=wait_result,
                exception=lambda timeout: bounded_wait(future.exception, timeout),
                cancel=cancel_future,
            )

        monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", submit)

        def workspaces(_owner):
            return frozenset({workspace})

        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=CapabilityRegistry(),
            read_workspaces=workspaces,
            read_permissions=lambda _owner: frozenset(),
            unattended_authority=authority,
            pipeline=pipeline,
        )
        loop = asyncio.get_running_loop()
        if source == "calendar":
            _, current_monitor = authority.admit_calendar(OWNER, UnattendedKind.MONITOR, binding)
            assert current_monitor is not None
            scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
            monitors = OwnerAgentMonitors(
                scheduler, runtime, definitions, authority, read_workspaces=workspaces
            )
            call = asyncio.to_thread(
                monitors.run_calendar_events,
                loop,
                current_monitor,
                [("fixture", due_at)],
                lambda: True,
            )
        else:
            approval = authority.inbox_agent_approval(OWNER, binding, observation_since=due_at)
            assert approval is not None
            workspace_revision = runtime._workspace_grant_revision(OWNER, workspace)
            assert workspace_revision is not None
            call = asyncio.to_thread(
                run_inbox_agent,
                loop,
                runtime,
                OWNER,
                approval,
                binding,
                MonitorOccurrence(INBOX_AGENT_SOURCE, "b" * 64, due_at),
                lambda: True,
                workspace_revision,
            )
        if worker_timeout:
            with pytest.raises(TimeoutError, match="synthetic worker timeout"):
                await call
        else:
            assert await call is (None if source == "calendar" else False)
        await asyncio.wait_for(finished.wait(), timeout=5)

    try:
        asyncio.run(exercise())
        assert cancellation_at_future_cancel == (
            [] if worker_timeout else [f"{source}_monitor_timeout"]
        )
        assert contexts[0].cancellation.reason == (
            None if worker_timeout else f"{source}_monitor_timeout"
        )
        with runs._connect(OWNER) as db:
            expected_status = "failed" if worker_timeout else "cancelled"
            assert [row[0] for row in db.execute("SELECT status FROM agent_runs")] == [
                expected_status
            ]
            assert db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0] == 1
    finally:
        runs.close()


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

        def reconcile_interrupted(
            self, *, actor_user_id, workspace_scope=None, require_current=None
        ):
            if journal_unavailable:
                raise OperationalError("synthetic journal unavailable during recovery")
            return super().reconcile_interrupted(
                actor_user_id=actor_user_id,
                workspace_scope=workspace_scope,
                require_current=require_current,
            )

        def start(self, *args, **kwargs):
            nonlocal workspace_allowed
            self._starting = True
            try:
                run = super().start(*args, **kwargs)
                if grant_state == "workspace-revoked-after-claim":
                    workspace_allowed = False
                return run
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
            if grant_state in {"terminal-write-unavailable", "failed-terminal-write-unavailable"}:
                raise OperationalError("synthetic terminal write failure")
            saved = super().finish(*args, **kwargs)
            if grant_state in {
                "terminal-confirmation-unavailable",
                "failed-terminal-confirmation-unavailable",
            }:
                raise OSError("synthetic terminal confirmation failure")
            if grant_state == "revoked-after-run" and grant is not None:
                assert authority.revoke(
                    owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id
                )
                grant = None
            return saved

    async def pipeline(events, _definition, _authorize):
        assert events.context.response_mode is ResponseMode.AUTOMATION
        seen.append(events.context.user_id)
        if grant_state == "worker-failed" or grant_state.startswith("failed-terminal-"):
            raise RuntimeError("synthetic worker failure")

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
    cancelled_after_claim = grant_state == "workspace-revoked-after-claim"
    terminal_unavailable = grant_state in {
        "terminal-write-unavailable",
        "terminal-confirmation-unavailable",
        "failed-terminal-write-unavailable",
        "failed-terminal-confirmation-unavailable",
    }
    worker_failed = grant_state == "worker-failed"
    withheld = grant_state == "revoked-after-run" or cancelled_after_claim or terminal_unavailable
    if grant_state != "granted" and not withheld and not worker_failed:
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

    succeeded = not withheld and not worker_failed
    assert await asyncio.to_thread(scheduler.run_due_jobs) == ([job.job_id] if succeeded else [])
    expected_pipeline_owners = [] if cancelled_after_claim else [OWNER]
    assert seen == expected_pipeline_owners
    metrics = scheduler.get_metrics()
    assert metrics["successful_runs"] == int(succeeded)
    assert metrics["failed_runs"] == int(worker_failed)
    assert metrics["total_runs"] == 1
    assert metrics["interrupted_runs"] == int(withheld)
    saved = Scheduler(jobs_file=jobs_file, now_func=clock).get_job(job.job_id)
    assert saved is not None and saved.run_count == 1 and saved.next_run > now
    assert saved.last_interrupted_at == (now if withheld else None)
    assert saved.last_run_at == (None if withheld else now)
    if terminal_unavailable or worker_failed:
        with runs._connect(OWNER) as connection:
            statuses = connection.execute("SELECT status FROM agent_runs").fetchall()
        if grant_state.endswith("terminal-write-unavailable"):
            expected_status = AgentRunStatus.RUNNING
        elif worker_failed or grant_state == "failed-terminal-confirmation-unavailable":
            expected_status = AgentRunStatus.FAILED
        else:
            expected_status = AgentRunStatus.COMPLETED
        assert [row["status"] for row in statuses] == [expected_status]

    # Simulate a restart where the previous scheduler save was interrupted
    # after AgentRuntime had already committed its occurrence and run.
    jobs_file.write_bytes(before_dispatch)
    if grant_state == "revoked-after-run":
        grant_monitoring()
    workspace_allowed = True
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
    assert seen == expected_pipeline_owners
