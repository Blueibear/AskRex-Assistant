import asyncio
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta, timezone
from io import StringIO
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

import rex.workflow as workflow_store
from bridge import rex_ha_mutation_bridge, rex_memories_bridge, rex_tasks_bridge
from rex.capabilities.registry import get_capability_registry
from rex.contracts import ToolCall
from rex.ha.configured import HAConnection
from rex.ha.mutation_service import HAMutation, HAMutationService, HAOutcome
from rex.ha.workflow_activation import (
    ScheduledLightBinding,
    execute_approved_light_step,
    execute_learned_light_step,
    grant_reviewed_light_schedule,
    install_scheduled_light_callback,
    learn_approved_light_step,
    match_learned_light_step,
    register_reviewed_light_schedule,
    resolve_learned_light_step,
)
from rex.permissions import Permission, grant_permission, revoke_permission
from rex.planner import Planner
from rex.proactivity.unattended import QuietHours, UnattendedAuthority
from rex.procedural_memory import ProceduralMemory, ProcedurePromotionError, ProcedureStatus
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    IdentityResolution,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import (
    MonitorScheduleConflict,
    ScheduledLightRegistration,
    Scheduler,
    SchedulerStorageError,
    task_schedule_statuses,
)
from rex.workflow import Workflow, WorkflowApproval, WorkflowStep
from rex.workflow_runner import WorkflowRunner, approve_workflow, list_pending_approvals


def _desktop_turn(**changes) -> TurnContext:
    return TurnContext.create(
        **(
            {
                "user_id": "alice",
                "scope": TurnScope.USER,
                "source": TurnSource.ELECTRON,
                "device_id": None,
                "response_mode": "screen",
                "authorization": AuthorizationSnapshotRef("policy", "permissions"),
            }
            | changes
        )
    )


def test_draft_publication_rechecks_turn_cancellation(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    context = _desktop_turn()
    plan = Workflow(title="Check inventory", steps=[WorkflowStep(description="Inspect stock")])
    write_text = workflow_store.atomic_write_text

    def cancel_before_replace(path, text, *, before_replace=None):
        def retire():
            context.cancellation.cancel("visit_retired")
            if before_replace is not None:
                before_replace()

        return write_text(path, text, before_replace=retire)

    monkeypatch.setattr(workflow_store, "atomic_write_text", cancel_before_replace)
    with pytest.raises(TurnCancelledError, match="visit_retired"):
        TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))
    assert not list(tmp_path.rglob("*.json"))
    assert not list(tmp_path.rglob("*.tmp"))


def test_desktop_draft_uses_current_owner_and_is_hidden_from_legacy_store(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    plan = Workflow(
        title="Check inventory",
        requested_by="bob",
        steps=[WorkflowStep(description="Inspect inventory")],
    )
    context = _desktop_turn()
    draft = TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))

    assert plan.status == "queued"
    assert draft.workflow_id != plan.workflow_id
    assert draft.owner_user_id == "alice"
    assert draft.requested_by is None
    assert draft.status == "draft"
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice") == draft
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="bob") is None

    folder = tmp_path / "alice" / "workflows"
    path = Workflow.record_path(draft.workflow_id, folder)
    assert Workflow.load(draft.workflow_id, folder) is None
    assert Workflow.list_workflows(folder) == []
    with pytest.raises(ValueError, match="Private workflow drafts"):
        draft.save(folder)
    with pytest.raises(ValueError, match="Private workflow drafts"):
        Workflow.load_from_file(path)

    runner = WorkflowRunner(draft, workflow_dir=tmp_path / "legacy")
    with pytest.raises(ValueError, match="Private workflow drafts"):
        runner.run()
    with pytest.raises(ValueError, match="Private workflow drafts"):
        runner.resume()
    assert not (tmp_path / "legacy").exists()

    copied = Workflow.record_path(draft.workflow_id, tmp_path / "bob" / "workflows")
    copied.parent.mkdir(parents=True)
    copied.write_bytes(path.read_bytes())
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="bob") is None


@pytest.mark.parametrize(
    "changes",
    [
        {"source": TurnSource.MOBILE},
        {"scope": TurnScope.HOUSEHOLD},
        {"identity_resolution": IdentityResolution.FALLBACK},
        {"response_mode": "automation"},
    ],
)
def test_draft_creation_rejects_untrusted_or_unattended_turns(tmp_path: Path, monkeypatch, changes):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    plan = Workflow(title="Check inventory")
    context = _desktop_turn(**changes)
    with pytest.raises(PermissionError):
        TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))
    assert not list(tmp_path.iterdir())


def test_draft_creation_rejects_cancelled_or_previously_started_plans(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    plan = Workflow(title="Check inventory")
    context = _desktop_turn()
    with pytest.raises(PermissionError):
        plan.save_owned_draft(context)

    def cancelled(_events):
        context.cancellation.cancel()
        return plan.save_owned_draft(context)

    with pytest.raises(TurnCancelledError):
        TurnEngine().execute(context, cancelled)
    assert not list(tmp_path.iterdir())

    started = Workflow(title="Check inventory", status="running")
    live_context = _desktop_turn()
    with pytest.raises(ValueError, match="new workflow plan"):
        TurnEngine().execute(live_context, lambda _: started.save_owned_draft(live_context))
    assert not list(tmp_path.iterdir())

    with_approval = Workflow(
        title="Check inventory",
        steps=[WorkflowStep(description="Inspect inventory", approval_id="apr_prior")],
    )
    live_context = _desktop_turn()
    with pytest.raises(ValueError, match="new workflow plan"):
        TurnEngine().execute(live_context, lambda _: with_approval.save_owned_draft(live_context))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("redirect", ["lock", "directory_after_wait"])
def test_owned_draft_refuses_redirected_storage(tmp_path, monkeypatch, redirect):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    original_transaction = workflow_store.file_transaction
    checks = []
    acquired = False

    def is_redirected(path):
        return (redirect == "lock" and path.name.endswith(".lock")) or (
            redirect == "directory_after_wait" and acquired and path.name == "workflows"
        )

    @contextmanager
    def transaction(path):
        nonlocal acquired
        checks.append(path)
        with original_transaction(path):
            acquired = True
            yield

    monkeypatch.setattr(workflow_store, "is_redirected_path", is_redirected, raising=False)
    monkeypatch.setattr(workflow_store, "file_transaction", transaction)
    plan = Workflow(title="Check inventory")
    context = _desktop_turn()
    with pytest.raises(ValueError, match="invalid private workflow path"):
        TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))
    assert bool(checks) == (redirect == "directory_after_wait")
    assert not list(tmp_path.rglob("*.json"))


def _draft_with_tool():
    plan = Workflow(
        title="Check inventory",
        steps=[WorkflowStep(description="Check stock", tool_call=ToolCall(tool="stock", args={}))],
    )
    context = _desktop_turn()
    return TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))


class _LightClient:
    def __init__(self, observed):
        self.observed = observed
        self.calls = []
        self.reads = []

    def call_service(self, domain, service, data):
        self.calls.append((domain, service, data))

    def get_state(self, entity_id):
        self.reads.append(entity_id)
        return {"state": self.observed}


@pytest.fixture
def approved_light(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path / "household"))
    grant_permission("alice", Permission.ha_control)
    context = _desktop_turn()
    plan = Workflow(
        title="Reading lamp", steps=[Planner.light_power_draft_step("light.reading", "on")]
    )
    draft = TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))
    return draft, _decide_review(_request_review(draft))


def _light_service(client, tmp_path):
    return HAMutationService(
        client,
        confirmation_secret=b"synthetic",
        state_db=tmp_path / "requests.db",
        audit_path=tmp_path / "audit.jsonl",
        verification_attempts=1,
    )


def _home_connection_digest():
    return "a" * 64


def _run_light_step(context, approval_id, step_digest, *, service, is_current_owner):
    return execute_approved_light_step(
        context,
        approval_id,
        step_digest,
        service=service,
        is_current_owner=is_current_owner,
        expected_connection=_home_connection_digest(),
        current_connection=_home_connection_digest,
    )


def test_scheduled_light_consent_binds_review_and_schedule(approved_light):
    draft, approval = approved_light
    now = datetime(2026, 11, 26, tzinfo=UTC)
    authority = UnattendedAuthority(clock=lambda: now)
    binding = ScheduledLightBinding(
        approval.approval_id,
        approval.step_digest,
        now + timedelta(hours=2),
        3600,
        _home_connection_digest(),
    )
    visits = []

    def confirm(exact):
        visits.append(exact)
        return True

    grant = grant_reviewed_light_schedule(
        _desktop_turn(),
        binding,
        authority=authority,
        has_current_consent=confirm,
        current_connection=_home_connection_digest,
    )
    assert visits == [binding, binding]
    assert grant.binding_digest == binding.digest()
    same_in_local_time = replace(
        binding, first_run=binding.first_run.astimezone(timezone(timedelta(hours=-6)))
    )
    assert same_in_local_time.digest() == binding.digest()
    for changed in (
        replace(binding, first_run=binding.first_run + timedelta(seconds=1)),
        replace(binding, interval_seconds=7200),
        replace(binding, step_digest="0" * 64),
        replace(binding, approval_id="apr_" + "0" * 32),
        replace(binding, connection_digest="b" * 64),
        replace(binding, connection_digest=None),
    ):
        assert authority.admit_scheduled_light("alice", grant.grant_id, changed.digest())[1] is None
    assert authority.admit_scheduled_light("alice", grant.grant_id, binding.digest())[1] is not None
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice") == draft
    assert (
        Workflow.load_owned_step_review(
            approval.approval_id, actor_user_id="alice", status="approved"
        )
        == approval
    )


@pytest.mark.parametrize(
    "denial", ["consent", "visit", "permission", "owner", "step", "connection", "unbound"]
)
def test_scheduled_light_refusal_records_no_grant(approved_light, denial):
    draft, approval = approved_light
    now = datetime(2026, 11, 26, tzinfo=UTC)
    authority = UnattendedAuthority(clock=lambda: now)
    context = _desktop_turn(user_id="bob" if denial == "owner" else "alice")
    if denial == "owner":
        grant_permission("bob", Permission.ha_control)
    binding = ScheduledLightBinding(
        approval.approval_id,
        approval.step_digest,
        now + timedelta(hours=2),
        3600,
        None if denial == "unbound" else _home_connection_digest(),
    )

    def confirm(_):
        if denial == "visit":
            context.cancellation.cancel("desktop_visit_retired")
        if denial == "permission":
            revoke_permission("alice", Permission.ha_control)
        if denial == "step":
            draft.steps[0] = Planner.light_power_draft_step("light.other", "on")
            Workflow._owned_path("alice", draft.workflow_id).write_text(
                draft.model_dump_json(), encoding="utf-8"
            )
        return denial != "consent"

    error = {
        "consent": PermissionError,
        "visit": TurnCancelledError,
        "permission": PermissionError,
        "owner": ValueError,
        "step": ValueError,
        "connection": PermissionError,
        "unbound": PermissionError,
    }[denial]
    with pytest.raises(error):
        grant_reviewed_light_schedule(
            context,
            binding,
            authority=authority,
            has_current_consent=confirm,
            current_connection=lambda: (
                None if denial == "connection" else _home_connection_digest()
            ),
        )
    assert authority.list_grants("alice", actor_user_id="alice") == []
    assert authority.list_grants("bob", actor_user_id="bob") == []


@pytest.mark.parametrize("changed_authority", ["visit", "connection"])
def test_scheduled_light_consent_changes_during_review_read(
    approved_light, monkeypatch, changed_authority
):
    _, approval = approved_light
    now = datetime(2026, 11, 26, tzinfo=UTC)
    authority = UnattendedAuthority(clock=lambda: now)
    binding = ScheduledLightBinding(
        approval.approval_id,
        approval.step_digest,
        now + timedelta(hours=2),
        3600,
        _home_connection_digest(),
    )
    read_review = Workflow.load_approved_single_step
    current = True
    connection = binding.connection_digest

    def read_then_change(*args, **kwargs):
        nonlocal current, connection
        step = read_review(*args, **kwargs)
        if changed_authority == "visit":
            current = False
        else:
            connection = "b" * 64
        return step

    monkeypatch.setattr(Workflow, "load_approved_single_step", read_then_change)
    with pytest.raises(PermissionError):
        grant_reviewed_light_schedule(
            _desktop_turn(),
            binding,
            authority=authority,
            has_current_consent=lambda _: current,
            current_connection=lambda: connection,
        )
    assert authority.list_grants("alice", actor_user_id="alice") == []


@pytest.fixture
def reviewed_light_schedule(approved_light, tmp_path):
    _, approval = approved_light
    clock = [datetime(2026, 11, 26, tzinfo=UTC)]
    authority = UnattendedAuthority(clock=lambda: clock[0])
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: clock[0])
    binding = ScheduledLightBinding(
        approval.approval_id,
        approval.step_digest,
        clock[0] + timedelta(hours=2),
        3600,
        _home_connection_digest(),
    )
    grant = grant_reviewed_light_schedule(
        _desktop_turn(),
        binding,
        authority=authority,
        has_current_consent=lambda _: True,
        current_connection=_home_connection_digest,
    )
    return clock, authority, scheduler, binding, grant


def _register_light(
    fixture,
    *,
    context=None,
    binding=None,
    current=lambda: True,
    current_connection=_home_connection_digest,
):
    _, authority, scheduler, original, grant = fixture
    return register_reviewed_light_schedule(
        context or _desktop_turn(),
        binding or original,
        grant.grant_id,
        authority=authority,
        scheduler=scheduler,
        is_current_owner=current,
        current_connection=current_connection,
    )


def test_reviewed_light_schedule_is_persisted_and_cannot_be_run_manually(
    reviewed_light_schedule, tmp_path
):
    clock, authority, scheduler, binding, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    assert _register_light(reviewed_light_schedule) == job
    assert job.owner_user_id == "alice"
    with pytest.raises(MonitorScheduleConflict):
        scheduler.update_job(job.job_id, schedule="interval:7200")
    with pytest.raises(MonitorScheduleConflict):
        scheduler.add_job(job_id=job.job_id, name="Replacement")

    restored = Scheduler(scheduler.jobs_file, now_func=lambda: clock[0])
    client = _LightClient("on")
    install_scheduled_light_callback(
        restored,
        authority,
        service=lambda owner, digest: _light_service(client, tmp_path),
        current_connection=_home_connection_digest,
    )
    clock[0] = binding.first_run + timedelta(seconds=5)
    assert restored.get_job(job.job_id).scheduled_light == job.scheduled_light
    assert not restored.run_job(job.job_id, force=True)
    assert not restored.run_job(job.job_id)
    assert restored.run_due_jobs(agent_monitors_only=True) == []
    assert not client.calls
    assert restored.run_due_jobs(owner_automation_only=True) == [job.job_id]
    assert restored.run_due_jobs() == []
    assert restored.get_job(job.job_id).next_run == binding.first_run + timedelta(hours=1)
    assert len(client.calls) == len(client.reads) == 1


def test_desktop_light_schedule_status_follows_exact_consent(reviewed_light_schedule, monkeypatch):
    clock, authority, scheduler, _, grant = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)
    monkeypatch.setattr("rex.proactivity.unattended.UnattendedAuthority", lambda: authority)

    def listed():
        return rex_tasks_bridge._handle_list("alice")["tasks"][0]

    assert listed()["status"] == "active"
    assert rex_tasks_bridge._handle_list("bob")["tasks"] == []
    clock[0] = grant.expires_at
    assert listed()["status"] == "paused"
    assert listed()["nextRun"] == ""
    assert scheduler.get_job(job.job_id) == job


def test_desktop_light_schedule_readback_skips_missed_slot(reviewed_light_schedule, monkeypatch):
    clock, authority, scheduler, binding, grant = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    restored = Scheduler(scheduler.jobs_file, now_func=lambda: clock[0])
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: restored)
    monkeypatch.setattr("rex.proactivity.unattended.UnattendedAuthority", lambda: authority)
    monkeypatch.setattr(rex_tasks_bridge, "_utc_now", lambda: clock[0])

    def listed():
        return rex_tasks_bridge._handle_list("alice")["tasks"][0]

    clock[0] = binding.first_run + timedelta(seconds=59)
    assert listed()["nextRun"] == "Overdue"
    clock[0] = binding.first_run + timedelta(minutes=1)
    assert listed()["nextRun"] == "In 59 min"
    clock[0] = grant.expires_at - timedelta(minutes=30)
    assert listed()["status"] == "paused"
    assert listed()["nextRun"] == ""
    assert rex_tasks_bridge._handle_list("bob")["tasks"] == []
    assert restored.get_job(job.job_id) == job


def test_desktop_light_schedule_status_follows_current_review(
    reviewed_light_schedule, monkeypatch, change_light_capability
):
    _, authority, scheduler, _, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)
    monkeypatch.setattr("rex.proactivity.unattended.UnattendedAuthority", lambda: authority)

    assert rex_tasks_bridge._handle_list("alice")["tasks"][0]["status"] == "active"
    change_light_capability("version")
    row = rex_tasks_bridge._handle_list("alice")["tasks"][0]
    assert row["status"] == "paused"
    assert row["nextRun"] == ""
    assert scheduler.get_job(job.job_id) == job


def test_light_task_status_reads_one_owner_snapshot(reviewed_light_schedule, monkeypatch):
    clock, authority, scheduler, binding, _ = reviewed_light_schedule
    authorized = _register_light(reviewed_light_schedule)
    separate = authority.grant_scheduled_light(
        owner_user_id="alice",
        actor_user_id="alice",
        binding_digest=binding.digest(),
        first_run=binding.first_run,
        require_current_consent=lambda: None,
    )
    other_binding = replace(binding, approval_id="apr_" + "1" * 32)
    mismatched = scheduler.add_scheduled_light(
        ScheduledLightRegistration("alice", separate.grant_id, other_binding),
        check_registration=lambda: True,
    )
    assert mismatched is not None
    reads = []
    load = authority._store.load

    def read(owner):
        reads.append(owner)
        return load(owner)

    monkeypatch.setattr(authority._store, "load", read)
    monkeypatch.setattr("rex.proactivity.unattended.UnattendedAuthority", lambda: authority)
    jobs = [authorized, mismatched]
    assert list(task_schedule_statuses("bob", jobs, now=clock[0])) == []
    assert list(task_schedule_statuses("alice", jobs, now=clock[0])) == [
        (authorized, True),
        (mismatched, False),
    ]
    assert reads == ["alice"]


def test_reviewed_light_registration_requires_exact_current_owner_and_grant(
    reviewed_light_schedule,
):
    _, _, scheduler, binding, _ = reviewed_light_schedule
    for kwargs in (
        {"context": _desktop_turn(user_id="bob")},
        {"context": _desktop_turn(source=TurnSource.MOBILE)},
        {"binding": replace(binding, interval_seconds=7200)},
        {"current": lambda: False},
        {"current_connection": lambda: "b" * 64},
    ):
        with pytest.raises((PermissionError, ValueError)):
            _register_light(reviewed_light_schedule, **kwargs)
    assert not scheduler.list_jobs()


def test_scheduled_light_registration_skips_review_for_retired_visit(
    reviewed_light_schedule, monkeypatch
):
    _, _, scheduler, _, _ = reviewed_light_schedule

    def unexpected_review(*args, **kwargs):
        pytest.fail("A retired visit cannot reopen a private workflow review")

    monkeypatch.setattr(Workflow, "load_approved_single_step", unexpected_review)
    with pytest.raises(PermissionError):
        _register_light(reviewed_light_schedule, current=lambda: False)
    assert not scheduler.list_jobs()


def test_run_once_cannot_consume_a_review_with_a_saved_schedule(
    reviewed_light_schedule, tmp_path, monkeypatch
):
    _, _, scheduler, binding, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)
    client = _LightClient("on")
    service = _light_service(client, tmp_path)

    def run_once():
        return _run_light_step(
            _desktop_turn(),
            binding.approval_id,
            binding.step_digest,
            service=service,
            is_current_owner=lambda: True,
        )

    with pytest.raises(PermissionError, match="Remove the existing light schedule"):
        run_once()
    assert client.calls == client.reads == []
    assert scheduler.get_job(job.job_id) == job
    assert (
        Workflow.load_owned_step_review(
            binding.approval_id, actor_user_id="alice", status="approved"
        )
        is not None
    )
    assert scheduler.remove_job(job.job_id)
    assert run_once().status is HAOutcome.VERIFIED


def test_scheduled_light_does_not_claim_during_quiet_hours(reviewed_light_schedule, tmp_path):
    clock, authority, scheduler, binding, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    client = _LightClient("on")
    install_scheduled_light_callback(
        scheduler,
        authority,
        service=lambda owner, digest: _light_service(client, tmp_path),
        current_connection=_home_connection_digest,
    )
    authority.set_quiet_hours(
        owner_user_id="alice",
        actor_user_id="alice",
        quiet_hours=QuietHours(time(1), time(3), "UTC"),
    )
    clock[0] = binding.first_run
    assert scheduler.run_due_jobs() == []
    saved = scheduler.get_job(job.job_id)
    assert not saved._dispatch_claimed and saved.next_run == binding.first_run
    clock[0] += timedelta(minutes=2)
    assert scheduler.run_due_jobs() == []
    assert scheduler.get_job(job.job_id).next_run == binding.first_run + timedelta(hours=1)
    assert not client.calls and not client.reads


@pytest.mark.parametrize(
    "change",
    [
        "permission",
        "grant",
        "pause",
        "draft",
        "during_read",
        "unverified",
        "connection_at_admission",
        "connection_before_write",
        "connection_during_read",
        "permission_during_connection_read",
        "pause_during_connection_read",
        "grant_during_connection_read",
    ],
)
def test_scheduled_light_rechecks_claim_and_authority_at_write_and_readback(
    reviewed_light_schedule, approved_light, tmp_path, change
):
    clock, authority, scheduler, binding, grant = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    draft, _ = approved_light
    connection = ["b" * 64 if change == "connection_at_admission" else binding.connection_digest]
    connection_checks = 0
    provider_opened = False
    provider_connection_checks = 0

    def current_connection():
        nonlocal connection_checks, provider_connection_checks
        connection_checks += 1
        if change == "permission_during_connection_read" and connection_checks == 3:
            revoke_permission("alice", Permission.ha_control)
        if provider_opened:
            provider_connection_checks += 1
            if provider_connection_checks == 2:
                if change == "pause_during_connection_read":
                    scheduler.update_job(job.job_id, enabled=False)
                if change == "grant_during_connection_read":
                    authority.revoke(
                        owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id
                    )
        return connection[0]

    class Light(_LightClient):
        def get_state(self, entity_id):
            if change == "during_read":
                revoke_permission("alice", Permission.ha_control)
            if change == "connection_during_read":
                connection[0] = "b" * 64
            return super().get_state(entity_id)

    client = Light("off" if change == "unverified" else "on")

    def service(owner, digest):
        nonlocal provider_opened
        provider_opened = True
        assert owner == "alice"
        assert digest == _home_connection_digest()
        if change == "connection_before_write":
            connection[0] = "b" * 64
        if change == "permission":
            revoke_permission(owner, Permission.ha_control)
        if change == "grant":
            authority.revoke(owner_user_id=owner, actor_user_id=owner, grant_id=grant.grant_id)
        if change == "pause":
            scheduler.update_job(job.job_id, enabled=False)
        if change == "draft":
            draft.steps[0].description = "Turn off light.reading"
            Workflow._owned_path(owner, draft.workflow_id).write_text(
                draft.model_dump_json(), encoding="utf-8"
            )
        return _light_service(client, tmp_path)

    install_scheduled_light_callback(
        scheduler, authority, service=service, current_connection=current_connection
    )
    clock[0] = binding.first_run
    assert scheduler.run_due_jobs() == []
    saved = scheduler.get_job(job.job_id)
    attempted = change in {"during_read", "unverified", "connection_during_read"}
    assert bool(client.calls) is attempted
    assert bool(client.reads) is attempted
    assert (saved.last_interrupted_at is not None) is attempted
    if attempted:
        assert saved.last_scheduled_run == binding.first_run
    assert saved.last_run_at is None
    assert scheduler.get_metrics()["successful_runs"] == 0


def test_scheduled_light_claim_survives_restart_without_replay(
    reviewed_light_schedule, tmp_path, monkeypatch
):
    clock, authority, scheduler, binding, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    client = _LightClient("on")
    install_scheduled_light_callback(
        scheduler,
        authority,
        service=lambda owner, digest: _light_service(client, tmp_path),
        current_connection=_home_connection_digest,
    )

    def crash(*args, **kwargs):
        raise SystemExit

    monkeypatch.setattr(scheduler, "_dispatch_job", crash)
    clock[0] = binding.first_run
    with pytest.raises(SystemExit):
        scheduler.run_due_jobs()
    restored = Scheduler(scheduler.jobs_file, now_func=lambda: clock[0])
    install_scheduled_light_callback(
        restored,
        authority,
        service=lambda owner, digest: _light_service(client, tmp_path),
        current_connection=_home_connection_digest,
    )
    assert restored.get_job(job.job_id)._dispatch_claimed
    assert restored.run_due_jobs() == []
    assert restored.get_job(job.job_id).last_interrupted_at == clock[0]
    assert restored.get_job(job.job_id).next_run == binding.first_run + timedelta(hours=1)
    assert not client.calls and not client.reads


@pytest.mark.parametrize("stage", ["dispatch", "readback"])
@pytest.mark.parametrize("changed_authority", ["grant", "connection", "schedule", "shutdown"])
def test_scheduled_light_authority_changes_during_review_read(
    reviewed_light_schedule, tmp_path, monkeypatch, stage, changed_authority
):
    clock, authority, scheduler, binding, grant = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    read_review = Workflow.load_approved_single_step
    connection = binding.connection_digest
    stopping = False
    service_opened = False
    changed = False

    def open_service(owner, digest):
        nonlocal service_opened
        service_opened = True
        return service

    def read_then_change(*args, **kwargs):
        nonlocal connection, stopping, changed
        step = read_review(*args, **kwargs)
        if service_opened and not changed and bool(client.calls) == (stage == "readback"):
            changed = True
            if changed_authority == "grant":
                authority.revoke(
                    owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id
                )
            elif changed_authority == "connection":
                connection = "b" * 64
            elif changed_authority == "schedule":
                scheduler.update_job(job.job_id, enabled=False)
            else:
                stopping = True
        return step

    monkeypatch.setattr(Workflow, "load_approved_single_step", read_then_change)
    install_scheduled_light_callback(
        scheduler,
        authority,
        service=open_service,
        current_connection=lambda: connection,
        is_stopping=lambda: stopping,
    )
    clock[0] = binding.first_run
    assert scheduler.run_due_jobs() == []
    assert changed
    assert len(client.calls) == (1 if stage == "readback" else 0)
    assert not client.reads
    assert scheduler.get_job(job.job_id).last_run_at is None
    assert scheduler.get_metrics()["successful_runs"] == 0


@pytest.fixture
def change_light_capability(monkeypatch):
    registry = get_capability_registry()
    get_card = registry.get
    card = get_card("home_assistant_call_service")
    assert card is not None

    def change(field):
        replacements = {
            "version": replace(card, procedure_version="changed-version"),
            "schema": replace(card, output_schema={"new_result": "boolean"}),
            "missing": None,
        }
        monkeypatch.setattr(
            registry,
            "get",
            lambda name: replacements[field] if name == card.id else get_card(name),
        )

    return change


@pytest.mark.parametrize("changed_dependency", ["draft", "connection", "capability"])
def test_scheduled_light_rechecks_binding_during_grant_recheck(
    reviewed_light_schedule,
    approved_light,
    tmp_path,
    monkeypatch,
    changed_dependency,
    change_light_capability,
):
    clock, authority, scheduler, binding, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    draft, _ = approved_light
    client = _LightClient("on")
    connection = binding.connection_digest
    recheck = authority.recheck
    checks = 0

    def recheck_grant(ticket):
        nonlocal checks, connection
        verdict = recheck(ticket)
        checks += 1
        if checks == 2:
            if changed_dependency == "draft":
                changed = draft.model_copy(update={"title": "Replaced workflow title"})
                Workflow._owned_path("alice", draft.workflow_id).write_text(
                    changed.model_dump_json(), encoding="utf-8"
                )
            elif changed_dependency == "connection":
                connection = "b" * 64
            else:
                change_light_capability("version")
        return verdict

    monkeypatch.setattr(authority, "recheck", recheck_grant)
    install_scheduled_light_callback(
        scheduler,
        authority,
        service=lambda owner, digest: _light_service(client, tmp_path),
        current_connection=lambda: connection,
    )
    clock[0] = binding.first_run
    assert scheduler.run_due_jobs() == []
    assert not client.calls and not client.reads
    saved = scheduler.get_job(job.job_id)
    assert saved.last_interrupted_at is None and saved.last_run_at is None
    assert saved.next_run == binding.first_run


def test_scheduled_light_refuses_a_scheduler_row_outside_its_cadence(reviewed_light_schedule):
    _, _, scheduler, binding, _ = reviewed_light_schedule
    _register_light(reviewed_light_schedule)
    (record,) = json.loads(scheduler.jobs_file.read_text(encoding="utf-8"))
    record["next_run"] = (binding.first_run + timedelta(minutes=15)).isoformat()
    scheduler.jobs_file.write_text(json.dumps([record]), encoding="utf-8")
    with pytest.raises(SchedulerStorageError):
        scheduler.list_jobs()


def test_legacy_light_schedule_stays_readable_without_dispatch(reviewed_light_schedule, tmp_path):
    clock, authority, scheduler, binding, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    (record,) = json.loads(scheduler.jobs_file.read_text(encoding="utf-8"))
    del record["scheduled_light"]["connection_digest"]
    scheduler.jobs_file.write_text(json.dumps([record]), encoding="utf-8")

    restored = Scheduler(scheduler.jobs_file, now_func=lambda: clock[0])
    client = _LightClient("on")
    install_scheduled_light_callback(
        restored,
        authority,
        service=lambda owner, digest: _light_service(client, tmp_path),
        current_connection=_home_connection_digest,
    )
    clock[0] = binding.first_run
    assert restored.get_job(job.job_id).scheduled_light.binding.connection_digest is None
    assert restored.run_due_jobs(owner_automation_only=True) == []
    assert not client.calls and not client.reads


def test_resident_light_callback_uses_current_connection_snapshot(
    reviewed_light_schedule, tmp_path, monkeypatch
):
    from rex.background.core_server import CoreServer
    from rex.background.paths import BackgroundPaths
    from rex.ha.configured import HAConnection

    clock, authority, scheduler, binding, _ = reviewed_light_schedule
    job = _register_light(reviewed_light_schedule)
    client = _LightClient("on")

    class Connection:
        def digest(self):
            return _home_connection_digest()

        def mutation_service(self, *, expected_connection):
            assert expected_connection == self.digest()
            return _light_service(client, tmp_path)

    connection = [None]
    monkeypatch.setattr(HAConnection, "read_current", lambda: connection[0])
    monkeypatch.setattr("rex.proactivity.unattended.UnattendedAuthority", lambda: authority)
    core = CoreServer(assistant_factory=object, paths=BackgroundPaths.from_runtime_root(tmp_path))
    core._install_scheduled_lights(scheduler)

    clock[0] = binding.first_run
    assert scheduler.run_due_jobs(owner_automation_only=True) == []
    assert client.calls == client.reads == []
    connection[0] = Connection()
    assert scheduler.run_due_jobs(owner_automation_only=True) == [job.job_id]
    assert len(client.calls) == len(client.reads) == 1


@pytest.mark.parametrize(
    "decision",
    [
        "confirm",
        "cancel",
        "connection-changed",
        "owner-retired",
        "write-failed",
        "retired-after-save",
    ],
)
def test_desktop_resident_light_requires_confirmation_of_current_preview(
    approved_light, tmp_path, monkeypatch, decision
):
    from rex.background import desktop_agent
    from rex.background.core_server import CoreServer
    from rex.background.paths import BackgroundPaths
    from rex.credential_vault import InMemoryCredentialVault
    from rex.ha.configured import HAConnection

    _, approval = approved_light
    owner = ("alice", "visit-1")
    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    monkeypatch.setattr(desktop_agent, "get_desktop_owner_snapshot", lambda: owner)
    connection = HAConnection("https://synthetic.invalid:8123", "synthetic", 5, True)
    monkeypatch.setattr(HAConnection, "read_current", lambda: connection)
    scheduler_path = tmp_path / "jobs.json"
    scheduler = Scheduler(scheduler_path)
    authority = UnattendedAuthority()
    if decision == "write-failed":

        def fail_registration(*args, **kwargs):
            raise OSError("synthetic storage failure")

        monkeypatch.setattr(scheduler, "add_scheduled_light", fail_registration)
    if decision == "retired-after-save":
        add_scheduled_light = scheduler.add_scheduled_light

        def retire_after_save(*args, **kwargs):
            nonlocal owner
            job = add_scheduled_light(*args, **kwargs)
            owner = ("alice", "visit-2")
            return job

        monkeypatch.setattr(scheduler, "add_scheduled_light", retire_after_save)

    async def run():
        nonlocal owner, connection
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        key = desktop_agent.provision_desktop_listener_key(paths.state_dir)
        server = CoreServer(
            assistant_factory=object,
            paths=paths,
            desktop_agent_key=key,
            read_desktop_owner=lambda: owner,
        )
        await server.start()
        server._light_scheduler = scheduler
        previews = []

        async def confirm(payload):
            nonlocal owner, connection
            preview = json.loads(payload)
            previews.append(preview)
            assert preview["description"] == "Turn on light.reading"
            assert preview["connection"] == "https://synthetic.invalid:8123"
            assert preview["intervalSeconds"] == 3600
            assert preview["tlsVerified"] is True
            assert authority.list_grants("alice", actor_user_id="alice") == []
            assert scheduler.list_jobs() == []
            if decision == "connection-changed":
                connection = replace(connection, token="synthetic replacement")
            if decision == "owner-retired":
                owner = ("alice", "visit-2")
            return decision != "cancel"

        try:
            request = desktop_agent.schedule_resident_light(
                paths.state_dir,
                owner="alice",
                approval=approval.approval_id,
                digest=approval.step_digest,
                confirm=confirm,
            )
            if decision in (
                "connection-changed",
                "owner-retired",
                "write-failed",
                "retired-after-save",
            ):
                with pytest.raises(PermissionError):
                    await request
                assert Scheduler(scheduler_path).list_jobs() == []
            else:
                assert await request == ("scheduled" if decision == "confirm" else "cancelled")
            assert len(previews) == 1
            grants = authority.list_grants("alice", actor_user_id="alice")
            if decision == "confirm":
                [job] = Scheduler(scheduler_path).list_jobs()
                assert job.next_run == datetime.fromisoformat(previews[0]["firstRun"])
                registration = job.scheduled_light
                assert registration is not None
                assert registration.owner_user_id == "alice"
                assert registration.binding.approval_id == approval.approval_id
                assert registration.binding.connection_digest == connection.digest()
                [grant] = grants
                assert grant["active"] is True
            elif decision in ("write-failed", "retired-after-save"):
                [grant] = grants
                assert grant["active"] is False
            else:
                assert grants == []
        finally:
            await server.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "observed, outcome", [("on", HAOutcome.VERIFIED), ("off", HAOutcome.ATTEMPTED_UNVERIFIED)]
)
def test_approved_light_dispatch_requires_independent_readback(
    approved_light, tmp_path, observed, outcome
):
    draft, approval = approved_light
    client = _LightClient(observed)
    service = _light_service(client, tmp_path)
    context = _desktop_turn()

    def run(turn):
        return _run_light_step(
            turn,
            approval.approval_id,
            approval.step_digest,
            service=service,
            is_current_owner=lambda: True,
        )

    assert run(context).status is outcome
    mutation = HAMutation(
        "alice",
        "light.reading",
        "light",
        "turn_on",
        {},
        f"workflow:{context.turn_id}",
        review_binding=f"{approval.approval_id}:{approval.step_digest}:{_home_connection_digest()}",
        review_plan_id=approval.approval_id,
    )
    receipt = service.read_review_verification(mutation)
    if outcome is HAOutcome.VERIFIED:
        assert receipt is not None
        assert (receipt.owner_id, receipt.action_id, receipt.plan_id) == (
            "alice",
            mutation.request_id,
            approval.approval_id,
        )
        assert _light_service(client, tmp_path).read_review_verification(mutation) == receipt
        with sqlite3.connect(tmp_path / "requests.db") as conn:
            raw = conn.execute(
                "SELECT result_json FROM ha_requests WHERE request_id = ?", (mutation.request_id,)
            ).fetchone()[0]
            changed = json.loads(raw)
            changed["review_verification"]["verified_at"] = "2026-11-01T00:00:00+00:00"
            conn.execute(
                "UPDATE ha_requests SET result_json = ? WHERE request_id = ?",
                (json.dumps(changed), mutation.request_id),
            )
        assert service.read_review_verification(mutation) is None
    else:
        assert receipt is None
    for change in (
        {"user_id": "bob"},
        {"request_id": "workflow:other"},
        {"review_plan_id": "apr_other"},
        {"review_binding": "other-review"},
        {"service": "turn_off"},
    ):
        assert service.read_review_verification(replace(mutation, **change)) is None
    with pytest.raises(ValueError, match="Approved private workflow review"):
        run(_desktop_turn())
    assert client.calls == [("light", "turn_on", {"entity_id": "light.reading"})]
    assert client.reads == ["light.reading"]
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice") == draft


def test_status_alone_does_not_issue_review_verification(tmp_path):
    service = _light_service(_LightClient("on"), tmp_path)
    mutation = HAMutation(
        "alice",
        "light.reading",
        "light",
        "turn_on",
        {},
        "workflow:one",
        review_binding="binding",
        review_plan_id="plan",
    )

    assert service.execute(mutation).status is HAOutcome.VERIFIED
    assert service.read_review_verification(mutation) is None


@pytest.mark.parametrize("observed", ["on", "off"])
def test_learn_approved_light_requires_exact_verified_owner_action(
    approved_light, tmp_path, observed, monkeypatch
):
    _, approval = approved_light
    client = _LightClient(observed)
    service = _light_service(client, tmp_path)
    memory = ProceduralMemory(base_dir=tmp_path / "memory")
    execution = _run_light_step(
        _desktop_turn(),
        approval.approval_id,
        approval.step_digest,
        service=service,
        is_current_owner=lambda: True,
    )

    def learn(*, owner="alice", action=execution.request_id, consent=lambda: True, store=memory):
        return learn_approved_light_step(
            _desktop_turn(user_id=owner),
            approval.approval_id,
            approval.step_digest,
            action,
            service=service,
            memory=store,
            has_current_learning_consent=consent,
            expected_connection=_home_connection_digest(),
            current_connection=_home_connection_digest,
        )

    with pytest.raises(PermissionError, match="consent"):
        learn(consent=lambda: False)
    with pytest.raises(PermissionError):
        learn(owner="bob")
    with pytest.raises(ProcedurePromotionError, match="independent verification"):
        learn(action="workflow:other")
    if observed == "off":
        with pytest.raises(ProcedurePromotionError, match="independent verification"):
            learn()
        assert not list((tmp_path / "memory").rglob("*.json"))
    else:
        stale = ProceduralMemory(
            base_dir=tmp_path / "stale", clock=lambda: datetime.now(UTC) + timedelta(days=31)
        )
        with pytest.raises(ProcedurePromotionError, match="stale"):
            learn(store=stale)
        with monkeypatch.context() as late_revocation:
            read_verification = service.read_review_verification

            def read_then_revoke(mutation):
                result = read_verification(mutation)
                revoke_permission("alice", Permission.ha_control)
                return result

            def unexpected_store_read(*args, **kwargs):
                pytest.fail("revoked learning must not open private procedural memory")

            late_revocation.setattr(service, "read_review_verification", read_then_revoke)
            late_revocation.setattr(memory, "_load", unexpected_store_read)
            with pytest.raises(PermissionError, match="control permission"):
                learn()
            assert not list((tmp_path / "memory").rglob("*.json"))
        grant_permission("alice", Permission.ha_control)
        record = learn()
        assert learn() == record
        assert record.status is ProcedureStatus.PENDING_APPROVAL
        assert record.owner_id == "alice"
        assert record.required_permissions == ("ha_control",)
        assert record.provenance.action_id == execution.request_id
        assert record.provenance.plan_id == approval.approval_id
        assert record.provenance.intent_digest and len(record.provenance.intent_digest) == 64
        assert "light.reading" not in record.model_dump_json()
    assert len(client.calls) == len(client.reads) == 1


@pytest.mark.parametrize("change", ["expire_verification", "withdraw_consent"])
def test_learn_approved_light_rechecks_authority_before_publication(
    approved_light, tmp_path, monkeypatch, change
):
    _, approval = approved_light
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    execution = _run_light_step(
        _desktop_turn(),
        approval.approval_id,
        approval.step_digest,
        service=service,
        is_current_owner=lambda: True,
    )
    memory_dir = tmp_path / "memory"
    now = datetime.now(UTC)
    consent = True
    memory = ProceduralMemory(base_dir=memory_dir, clock=lambda: now)
    from rex import procedural_memory

    original_write = procedural_memory.atomic_write_text

    def write_then_change_authority(path, text, *, before_replace):
        def change_authority():
            nonlocal now, consent
            if change == "expire_verification":
                now += timedelta(days=8)
            else:
                consent = False
            before_replace()

        return original_write(path, text, before_replace=change_authority)

    monkeypatch.setattr(procedural_memory, "atomic_write_text", write_then_change_authority)
    error, message = (
        (ProcedurePromotionError, "verification is stale")
        if change == "expire_verification"
        else (PermissionError, "consent")
    )
    with pytest.raises(error, match=message):
        learn_approved_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            execution.request_id,
            service=service,
            memory=memory,
            has_current_learning_consent=lambda: consent,
            expected_connection=_home_connection_digest(),
            current_connection=_home_connection_digest,
        )
    assert not list(memory_dir.rglob("*.json"))
    assert not list(memory_dir.rglob("*.tmp"))
    assert len(client.calls) == len(client.reads) == 1


def test_learned_light_preview_and_approval_bind_the_current_verified_action(
    approved_light, tmp_path, monkeypatch
):
    _, approval = approved_light
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    memory = ProceduralMemory()
    execution = _run_light_step(
        _desktop_turn(),
        approval.approval_id,
        approval.step_digest,
        service=service,
        is_current_owner=lambda: True,
    )
    current_digest = _home_connection_digest()

    class LocalConnection:
        def digest(self):
            return current_digest

        def mutation_service(self, *, expected_connection):
            assert expected_connection == current_digest
            return service

    monkeypatch.setattr(HAConnection, "read_current", LocalConnection)
    record = learn_approved_light_step(
        _desktop_turn(),
        approval.approval_id,
        approval.step_digest,
        execution.request_id,
        service=service,
        memory=memory,
        has_current_learning_consent=lambda: True,
        expected_connection=current_digest,
        current_connection=_home_connection_digest,
    )
    assert record.reviewed_light is not None
    assert record.reviewed_light.step_digest == approval.step_digest
    assert record.reviewed_light.connection_digest == current_digest
    assert "light.reading" not in record.model_dump_json()

    action = rex_memories_bridge._handle_procedure_action
    with pytest.raises(PermissionError, match="private desktop"):
        action("alice", record.procedure_id, "procedures-review")
    with pytest.raises((PermissionError, ValueError)):
        action("bob", record.procedure_id, "procedures-review", private_session=True)
    preview = action("alice", record.procedure_id, "procedures-review", private_session=True)
    assert preview["reviewedLight"] == "Turn on light.reading"
    assert "reviewedLight" not in preview["procedure"]

    def confirm():
        return action(
            "alice",
            record.procedure_id,
            "procedures-approve",
            confirmed=True,
            expected_revision=preview["revision"],
            private_session=True,
        )

    current_digest = "b" * 64
    with pytest.raises(PermissionError, match="connection is no longer current"):
        confirm()
    current_digest = _home_connection_digest()
    with monkeypatch.context() as retired:
        from rex import procedural_memory

        original_write = procedural_memory.atomic_write_text

        def write_then_revoke(path, text, *, before_replace):
            def retire():
                revoke_permission("alice", Permission.ha_control)
                before_replace()

            return original_write(path, text, before_replace=retire)

        retired.setattr(procedural_memory, "atomic_write_text", write_then_revoke)
        with pytest.raises(PermissionError, match="control permission"):
            confirm()
    assert memory.get(record.procedure_id, requester_user_id="alice") == record
    grant_permission("alice", Permission.ha_control)
    assert confirm()["procedure"]["status"] == "active"
    assert len(client.calls) == len(client.reads) == 1


def test_approved_light_refuses_evidence_from_an_unreviewed_action(approved_light, tmp_path):
    _, approval = approved_light
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    context = _desktop_turn()
    earlier = HAMutation(
        "alice", "light.reading", "light", "turn_on", {}, f"workflow:{context.turn_id}"
    )
    assert service.execute(earlier).status is HAOutcome.VERIFIED

    result = _run_light_step(
        context,
        approval.approval_id,
        approval.step_digest,
        service=service,
        is_current_owner=lambda: True,
    )

    assert result.status is HAOutcome.DENIED
    assert result.actual is None
    assert client.calls == [("light", "turn_on", {"entity_id": "light.reading"})]
    assert client.reads == ["light.reading"]


@pytest.mark.parametrize("retirement", ["permission", "connection"])
def test_light_reflex_matches_only_current_approved_exact_intents(
    approved_light, tmp_path, monkeypatch, capsys, retirement
):
    _, approval = approved_light
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    memory = ProceduralMemory()
    execution = _run_light_step(
        _desktop_turn(),
        approval.approval_id,
        approval.step_digest,
        service=service,
        is_current_owner=lambda: True,
    )
    record = learn_approved_light_step(
        _desktop_turn(),
        approval.approval_id,
        approval.step_digest,
        execution.request_id,
        service=service,
        memory=memory,
        has_current_learning_consent=lambda: True,
        expected_connection=_home_connection_digest(),
        current_connection=_home_connection_digest,
    )

    def match(
        query="turn on light.reading",
        *,
        current_owner=lambda: True,
        current_connection=_home_connection_digest,
        **changes,
    ):
        context = _desktop_turn(**changes)
        return TurnEngine().execute(
            context,
            lambda _: match_learned_light_step(
                context,
                query,
                memory=memory,
                service=service,
                current_connection=current_connection,
                is_current_owner=current_owner,
            ),
        )

    assert match() is None
    _, revision = memory.review_approval(record.procedure_id, requester_user_id="alice")
    context = _desktop_turn()
    active = TurnEngine().execute(
        context,
        lambda _: memory.approve(
            record.procedure_id,
            requester_user_id="alice",
            approver_user_id="alice",
            confirmed=True,
            expected_revision=revision,
            require_current_authority=lambda pending: resolve_learned_light_step(
                context,
                pending,
                service=service,
                current_connection=_home_connection_digest,
            ),
        ),
    )

    for query in ("turn on light.reading", "Turn LIGHT.READING ON", "\tturn on light.reading "):
        matched = match(query)
        assert matched is not None
        assert matched[0] == active
        assert (matched[1].power, matched[1].entity_id) == ("on", "light.reading")

    for query in (
        "turn off light.reading",
        "turn on light.reading_room",
        "turn on the reading lamp",
        "turn on switch.reading",
        "don't turn on light.reading",
        "turn on light.reading?",
        "turn on light.reading\nturn off light.reading",
        "turn on light.reading" + " " * 161,
    ):
        assert match(query) is None, query

    assert match(current_owner=lambda: False) is None
    assert match(source=TurnSource.MOBILE) is None
    grant_permission("bob", Permission.ha_control)
    assert match(user_id="bob") is None

    with monkeypatch.context() as ambiguous:
        duplicate = active.model_copy(update={"procedure_id": "another-candidate"})
        ambiguous.setattr(memory, "read_reviewed_light_candidates", lambda **_: (active, duplicate))
        assert match() is None

    connection = _home_connection_digest()
    candidate_reads = 0
    read_candidates = memory.read_reviewed_light_candidates

    def read_then_retire(**kwargs):
        nonlocal candidate_reads, connection
        candidates = read_candidates(**kwargs)
        candidate_reads += 1
        if candidate_reads == 2:
            if retirement == "permission":
                revoke_permission("alice", Permission.ha_control)
            else:
                connection = None
        return candidates

    with monkeypatch.context() as retiring:
        retiring.setattr(memory, "read_reviewed_light_candidates", read_then_retire)
        assert match(current_connection=lambda: connection) is None
        assert candidate_reads == 2
    grant_permission("alice", Permission.ha_control)

    def execute(confirm, *, context=None, query="turn on light.reading"):
        return execute_learned_light_step(
            context or _desktop_turn(),
            query,
            memory=memory,
            service=service,
            current_connection=_home_connection_digest,
            is_current_owner=lambda: True,
            confirm_execution=confirm,
        )

    confirmations = []

    def decline(action):
        confirmations.append((action.entity_id, action.power))
        return False

    assert execute(decline, query="turn on light.unknown") is None
    assert confirmations == []
    with pytest.raises(PermissionError, match="not approved"):
        execute(decline)
    assert confirmations == [("light.reading", "on")]
    assert len(client.calls) == len(client.reads) == 1

    def withdraw_permission(_action):
        revoke_permission("alice", Permission.ha_control)
        return True

    with pytest.raises(PermissionError, match="no longer current"):
        execute(withdraw_permission)
    assert len(client.calls) == len(client.reads) == 1
    grant_permission("alice", Permission.ha_control)

    context = _desktop_turn()
    fresh = execute(lambda _: True, context=context)
    replay = execute(lambda _: True, context=context)
    assert fresh.status is HAOutcome.VERIFIED
    assert fresh.request_id == replay.request_id == f"learned-light:{context.turn_id}"
    assert fresh.request_id != execution.request_id
    assert len(client.calls) == len(client.reads) == 2

    client.observed = "off"
    unverified = execute(lambda _: True)
    assert unverified.status is HAOutcome.ATTEMPTED_UNVERIFIED
    assert unverified.request_id != fresh.request_id
    assert len(client.calls) == len(client.reads) == 3

    connection = SimpleNamespace(
        digest=_home_connection_digest,
        mutation_service=lambda *, expected_connection: service,
    )
    payload = json.dumps(
        {
            "user": "alice",
            "data_scope": "private",
            "session_id": "fixture",
            "query": "turn on light.reading",
        }
    )

    def run_worker(confirmation, *, retire=False):
        frames = []
        has_confirmed = False
        capsys.readouterr()

        def read_reply(_limit):
            nonlocal has_confirmed
            frame = capsys.readouterr().out.strip()
            if not frame:
                return payload
            frames.append(frame)
            if frame == "check-owner":
                return "" if has_confirmed and retire else "authorized\n"
            assert json.loads(frame) == {"confirm": "Turn on light.reading"}
            has_confirmed = True
            return confirmation

        with monkeypatch.context() as worker:
            worker.setattr(sys, "stdin", SimpleNamespace(readline=read_reply))
            worker.setattr(
                rex_ha_mutation_bridge,
                "HAConnection",
                SimpleNamespace(read_current=lambda: connection),
            )
            rex_ha_mutation_bridge._run_learned_light()
        assert has_confirmed
        assert 1 < frames.count("check-owner") <= 256
        return json.loads(capsys.readouterr().out)

    assert run_worker("decline\n") == {"status": "cancelled"}
    assert run_worker("confirm\n", retire=True) == {"status": "unknown"}
    assert len(client.calls) == len(client.reads) == 3
    assert run_worker("confirm\n") == {"status": "attempted_unverified"}
    client.observed = "on"
    worker_result = run_worker("confirm\n")
    assert worker_result["status"] == "verified"
    assert worker_result["action_id"].startswith("learned-light:")
    assert worker_result["action_id"] != fresh.request_id

    read_verification = service.read_review_verification

    def read_then_revoke(mutation):
        verification = read_verification(mutation)
        memory.revoke(active.procedure_id, requester_user_id="alice")
        return verification

    monkeypatch.setattr(service, "read_review_verification", read_then_revoke)
    assert match() is None
    assert (
        memory.get(active.procedure_id, requester_user_id="alice").status is ProcedureStatus.REVOKED
    )
    assert client.calls == [("light", "turn_on", {"entity_id": "light.reading"})] * 5
    assert client.reads == ["light.reading"] * 5


def test_approved_light_requires_current_owner_after_claim(approved_light, tmp_path):
    _, approval = approved_light
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    current = iter((True, False))
    with pytest.raises(PermissionError, match="current authenticated desktop owner"):
        _run_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            service=service,
            is_current_owner=lambda: next(current),
        )
    with pytest.raises(ValueError, match="Approved private workflow review"):
        _claim_review(approval)
    assert not client.calls and not client.reads


def test_approved_light_without_home_permission_does_not_claim(approved_light, tmp_path):
    _, approval = approved_light
    revoke_permission("alice", Permission.ha_control)
    grant_permission("bob", Permission.ha_control)
    client = _LightClient("on")
    with pytest.raises(PermissionError, match="Home Assistant control"):
        _run_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            service=_light_service(client, tmp_path),
            is_current_owner=lambda: True,
        )
    assert not client.calls and not client.reads
    assert _claim_review(approval).description == "Turn on light.reading"


@pytest.mark.parametrize(
    "withdraw", ["desktop owner", "Home Assistant control", "Home Assistant connection"]
)
def test_approved_light_stops_on_authority_change_during_claimed_review(
    approved_light, tmp_path, monkeypatch, withdraw
):
    _, approval = approved_light
    client = _LightClient("on")
    current_owner = True
    connection = _home_connection_digest()
    read_claimed = Workflow.require_current_claimed_step

    def read_then_withdraw(*args, **kwargs):
        nonlocal current_owner, connection
        step = read_claimed(*args, **kwargs)
        if withdraw == "desktop owner":
            current_owner = False
        elif withdraw == "Home Assistant control":
            revoke_permission("alice", Permission.ha_control)
        else:
            connection = "b" * 64
        return step

    monkeypatch.setattr(Workflow, "require_current_claimed_step", read_then_withdraw)
    with pytest.raises(PermissionError, match=withdraw):
        execute_approved_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            service=_light_service(client, tmp_path),
            is_current_owner=lambda: current_owner,
            expected_connection=_home_connection_digest(),
            current_connection=lambda: connection,
        )

    assert not client.calls and not client.reads
    with pytest.raises(ValueError, match="Approved private workflow review"):
        _claim_review(approval)


@pytest.mark.parametrize(
    "revoke_at", ["dispatch", "before_readback", "during_readback", "delivery"]
)
def test_approved_light_rechecks_home_permission(approved_light, tmp_path, revoke_at):
    _, approval = approved_light

    class Light(_LightClient):
        def get_state(self, entity_id):
            if revoke_at == "during_readback":
                revoke_permission("alice", Permission.ha_control)
            return super().get_state(entity_id)

    client = Light("on")
    checks = 0

    def current_owner():
        nonlocal checks
        checks += 1
        if checks == {"dispatch": 2, "before_readback": 4, "delivery": 8}.get(revoke_at):
            revoke_permission("alice", Permission.ha_control)
        return True

    with pytest.raises(PermissionError, match="Home Assistant control"):
        _run_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            service=_light_service(client, tmp_path),
            is_current_owner=current_owner,
        )
    assert bool(client.calls) is (revoke_at != "dispatch")
    assert bool(client.reads) is (revoke_at in {"during_readback", "delivery"})
    audit = tmp_path / "audit.jsonl"
    assert audit.exists() is (revoke_at == "delivery")
    with pytest.raises(ValueError, match="Approved private workflow review"):
        _claim_review(approval)


def test_approved_light_rejects_draft_changed_during_authorization(approved_light, tmp_path):
    draft, approval = approved_light
    client = _LightClient("on")

    def current_owner():
        draft.steps[0].description = "Turn off light.reading"
        path = Workflow._owned_path("alice", draft.workflow_id)
        path.write_text(draft.model_dump_json(), encoding="utf-8")
        return True

    with pytest.raises(ValueError, match="Approved private workflow review"):
        _run_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            service=_light_service(client, tmp_path),
            is_current_owner=current_owner,
        )
    record = Workflow._owned_review_path("alice", approval.approval_id)
    assert WorkflowApproval.model_validate_json(record.read_bytes()).used_at is None
    assert not client.calls and not client.reads


@pytest.mark.parametrize("change_at", ["dispatch", "readback"])
@pytest.mark.parametrize("dependency", ["draft", "capability"])
def test_approved_light_rechecks_claimed_revision(
    approved_light, tmp_path, change_at, dependency, change_light_capability
):
    draft, approval = approved_light
    changed = draft.model_copy(update={"title": "Different workflow title"})
    assert changed.steps[0].approval_digest() == approval.step_digest

    def change_dependency():
        if dependency == "capability":
            change_light_capability("version")
        else:
            path = Workflow._owned_path("alice", draft.workflow_id)
            path.write_text(changed.model_dump_json(), encoding="utf-8")

    class Light(_LightClient):
        def get_state(self, entity_id):
            if change_at == "readback":
                change_dependency()
            return super().get_state(entity_id)

    checks = 0

    def current_owner():
        nonlocal checks
        checks += 1
        if change_at == "dispatch" and checks == 2:
            change_dependency()
        return True

    client = Light("on")
    with pytest.raises(PermissionError, match="Claimed private workflow review"):
        _run_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            service=_light_service(client, tmp_path),
            is_current_owner=current_owner,
        )

    assert bool(client.calls) is (change_at == "readback")
    assert bool(client.reads) is (change_at == "readback")
    assert not (tmp_path / "audit.jsonl").exists()


def test_approved_light_rejects_other_tools_without_claiming(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    approval = _decide_review(_request_review(_draft_with_tool()))
    client = _LightClient("on")
    with pytest.raises(ValueError, match="Only the reviewed single light power step"):
        _run_light_step(
            _desktop_turn(),
            approval.approval_id,
            approval.step_digest,
            service=_light_service(client, tmp_path),
            is_current_owner=lambda: True,
        )
    assert _claim_review(approval).description == "Check stock"
    assert not client.calls and not client.reads


@pytest.mark.parametrize("changed_field", ["version", "schema", "missing"])
def test_light_review_retires_after_capability_change(
    approved_light, changed_field, change_light_capability
):
    draft, approved = approved_light
    change_light_capability(changed_field)

    assert (
        Workflow.load_owned_step_review(
            approved.approval_id, actor_user_id="alice", status="approved"
        )
        is None
    )
    with pytest.raises(ValueError, match="Approved private workflow review"):
        _claim_review(approved)

    if changed_field == "missing":
        with pytest.raises(ValueError, match="capability"):
            _request_review(draft)
    else:
        replacement = _request_review(draft)
        assert replacement.approval_id != approved.approval_id
        assert replacement.step_digest == approved.step_digest
        assert _decide_review(replacement).status == "approved"


@pytest.mark.parametrize("lost_authority", [None, "visit", "connection"])
def test_desktop_light_bridge_checks_current_owner(
    approved_light, tmp_path, monkeypatch, capsys, lost_authority
):
    from rex.ha.configured import HAConnection

    _, approval = approved_light
    client = _LightClient("on")
    reviewed = HAConnection("https://reviewed.invalid", "synthetic", 1, True)
    current = [reviewed]
    monkeypatch.setattr(HAConnection, "read_current", lambda: current[0])

    def mutation_service(connection, *, expected_connection):
        assert connection is reviewed and expected_connection == reviewed.digest()
        return _light_service(client, tmp_path)

    monkeypatch.setattr(HAConnection, "mutation_service", mutation_service)
    payload = {
        "user": "alice",
        "session_id": "desktop-fixture",
        "data_scope": "private",
        "approval_id": approval.approval_id,
        "digest": approval.step_digest,
        "connection_digest": reviewed.digest(),
    }
    assert (
        len(rex_tasks_bridge._handle_list_workflow_reviews("alice", "", approved=True)["reviews"])
        == 1
    )
    assert rex_tasks_bridge._handle_list_workflow_reviews("bob", "", approved=True)["reviews"] == []
    assert rex_tasks_bridge._handle_workflow_review(
        "alice", "get_approved_light_review", approval.approval_id, approval.step_digest, None
    ) == {
        "ok": True,
        "description": "Turn on light.reading",
        "connection_digest": reviewed.digest(),
    }

    answers = "authorized\n" if lost_authority == "visit" else "authorized\n" * 9
    payload_line = json.dumps(payload) + "\n"
    dispatch_line_end = len(payload_line) + len("authorized\n" * 2)

    class DesktopInput(StringIO):
        def readline(self, size=-1):
            line = super().readline(size)
            if lost_authority == "connection" and self.tell() == dispatch_line_end:
                current[0] = HAConnection("https://changed.invalid", "synthetic", 1, True)
            return line

    monkeypatch.setattr(sys, "stdin", DesktopInput(payload_line + answers))
    rex_ha_mutation_bridge._run_approved_light()
    *checks, result = capsys.readouterr().out.splitlines()
    assert checks == ["check-owner"] * (2 if lost_authority else 9)
    receipt = json.loads(result)
    assert receipt.pop("status") == ("unknown" if lost_authority else "verified")
    if lost_authority:
        assert not receipt
    else:
        assert receipt["action_id"].startswith("workflow:")
    assert client.calls == (
        [] if lost_authority else [("light", "turn_on", {"entity_id": "light.reading"})]
    )
    assert (
        rex_tasks_bridge._handle_list_workflow_reviews("alice", "", approved=True)["reviews"] == []
    )


@pytest.mark.parametrize(
    "change", [None, "no_consent", "wrong_owner", "wrong_action", "changed_connection"]
)
def test_desktop_learning_bridge_requires_exact_saved_readback(
    approved_light, tmp_path, monkeypatch, capsys, change
):
    from rex.ha.configured import HAConnection

    _, approval = approved_light
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    reviewed = HAConnection("https://reviewed.invalid", "synthetic", 1, True)
    current = [reviewed]
    monkeypatch.setattr(HAConnection, "read_current", lambda: current[0])

    def mutation_service(connection, *, expected_connection):
        if connection.digest() != expected_connection:
            raise PermissionError("Changed connection")
        return service

    monkeypatch.setattr(HAConnection, "mutation_service", mutation_service)
    payload = {
        "user": "alice",
        "session_id": "desktop-fixture",
        "data_scope": "private",
        "approval_id": approval.approval_id,
        "digest": approval.step_digest,
        "connection_digest": reviewed.digest(),
    }

    def invoke(*, learn, consent):
        monkeypatch.setattr(
            sys, "stdin", StringIO(json.dumps(payload) + "\n" + "authorized\n" * consent)
        )
        rex_ha_mutation_bridge._run_approved_light(learn=learn)
        lines = capsys.readouterr().out.splitlines()
        assert all(line == "check-owner" for line in lines[:-1])
        return json.loads(lines[-1])

    execution = invoke(learn=False, consent=9)
    assert execution["status"] == "verified"
    payload["action_id"] = execution["action_id"]
    assert not ProceduralMemory().list(requester_user_id="alice")
    if change == "wrong_owner":
        payload["user"] = "bob"
    elif change == "wrong_action":
        payload["action_id"] = "workflow:" + "0" * 32
    elif change == "changed_connection":
        current[0] = HAConnection("https://changed.invalid", "synthetic", 1, True)

    assert invoke(learn=True, consent=0 if change == "no_consent" else 11) == {
        "status": "unknown" if change else "learning_pending"
    }
    records = ProceduralMemory().list(requester_user_id="alice")
    assert not ProceduralMemory().list(requester_user_id="bob")
    if change:
        assert not records
    else:
        assert len(records) == 1
        assert records[0].status is ProcedureStatus.PENDING_APPROVAL
        assert records[0].provenance.action_id == execution["action_id"]
        assert records[0].provenance.plan_id == approval.approval_id
    assert client.calls == [("light", "turn_on", {"entity_id": "light.reading"})]
    assert client.reads == ["light.reading"]


def test_desktop_one_time_light_refuses_changed_connection(
    approved_light, tmp_path, monkeypatch, capsys
):
    from rex.ha.configured import HAConnection

    _, approval = approved_light
    reviewed = HAConnection("https://reviewed.invalid", "synthetic", 1, True)
    changed = HAConnection("https://changed.invalid", "synthetic", 1, True)
    client = _LightClient("on")
    service = _light_service(client, tmp_path)
    monkeypatch.setattr(rex_ha_mutation_bridge, "_configured_service", lambda: service)
    monkeypatch.setattr(HAConnection, "read_current", lambda: changed)

    def mutation_service(connection, *, expected_connection):
        assert connection is changed
        assert expected_connection == reviewed.digest()
        raise PermissionError("Changed connection")

    monkeypatch.setattr(HAConnection, "mutation_service", mutation_service)
    payload = {
        "user": "alice",
        "session_id": "desktop-fixture",
        "data_scope": "private",
        "approval_id": approval.approval_id,
        "digest": approval.step_digest,
        "connection_digest": reviewed.digest(),
    }
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(payload) + "\n" + "authorized\n" * 5))
    rex_ha_mutation_bridge._run_approved_light()
    assert capsys.readouterr().out.splitlines() == ['{"status":"unknown"}']
    assert not client.calls and not client.reads
    assert _claim_review(approval).description == "Turn on light.reading"


def _request_review(draft, **identity):
    context = _desktop_turn(**identity)
    return TurnEngine().execute(
        context,
        lambda _: Workflow.request_owned_step_review(
            draft.workflow_id, draft.steps[0].step_id, context
        ),
    )


def test_owner_can_request_one_review_of_the_saved_step(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    approval = _request_review(draft)
    assert _request_review(draft) == approval
    assert approval.owner_user_id == "alice"
    assert approval.status == "pending"
    assert Workflow.load_owned_step_review(approval.approval_id, actor_user_id="alice") == approval
    assert Workflow.load_owned_step_review(approval.approval_id, actor_user_id="bob") is None
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice") == draft

    owner_approvals = tmp_path / "alice" / "approvals"
    assert len(list(owner_approvals.glob("*.json"))) == 1
    assert WorkflowApproval.load(approval.approval_id, owner_approvals) is None
    assert list_pending_approvals(owner_approvals) == []
    assert (
        approve_workflow(approval.approval_id, decided_by="alice", approval_dir=owner_approvals)
        is False
    )
    assert Workflow.load_owned_step_review(approval.approval_id, actor_user_id="alice") == approval


def test_review_rejects_wrong_owner_wrong_step_and_untrusted_context(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    with pytest.raises(PermissionError):
        _request_review(draft, source=TurnSource.MOBILE)
    with pytest.raises(ValueError, match="Current private workflow step"):
        _request_review(draft, user_id="bob")
    draft.steps[0].step_id = "step_other"
    with pytest.raises(ValueError, match="Current private workflow step"):
        _request_review(draft)
    assert not list(tmp_path.rglob("apr_*.json"))


def test_review_is_withheld_when_the_saved_step_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    approval = _request_review(draft)
    path = Workflow.record_path(draft.workflow_id, tmp_path / "alice" / "workflows")
    draft.steps[0].postcondition = "different_check"
    path.write_text(draft.model_dump_json(), encoding="utf-8")

    assert Workflow.load_owned_step_review(approval.approval_id, actor_user_id="alice") is None
    assert _request_review(draft).approval_id != approval.approval_id


@pytest.mark.parametrize("approved", [False, True])
def test_private_review_requires_the_exact_saved_draft_revision(tmp_path, monkeypatch, approved):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    review = _request_review(draft)
    if approved:
        review = _decide_review(review)

    path = Workflow.record_path(draft.workflow_id, tmp_path / "alice" / "workflows")
    draft.title = "Changed draft title"
    path.write_text(draft.model_dump_json(), encoding="utf-8")
    status = "approved" if approved else "pending"
    assert (
        Workflow.load_owned_step_review(review.approval_id, actor_user_id="alice", status=status)
        is None
    )
    if approved:
        with pytest.raises(ValueError, match="Approved private workflow review"):
            _claim_review(review)
    else:
        with pytest.raises(ValueError, match="Current private workflow review"):
            _decide_review(review)

    replacement = _request_review(draft)
    assert replacement.step_digest == review.step_digest
    assert replacement.approval_id != review.approval_id
    assert _request_review(draft) == replacement


def _decide_review(approval, decision="approved", digest=None, **identity):
    context = _desktop_turn(**identity)
    return TurnEngine().execute(
        context,
        lambda _: Workflow.record_owned_step_review_decision(
            approval.approval_id,
            context,
            expected_digest=approval.step_digest if digest is None else digest,
            decision=decision,
        ),
    )


def test_copied_pending_review_cannot_override_a_decision(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    review = _request_review(draft)
    denied = _decide_review(review, "denied")
    alias_id = "apr_" + "f" * 32
    alias = review.model_copy(update={"approval_id": alias_id})
    alias_path = tmp_path / "alice" / "approvals" / f"{alias_id}.json"
    alias_path.write_text(alias.model_dump_json(), encoding="utf-8")

    assert Workflow.load_owned_step_review(alias_id, actor_user_id="alice") is None
    assert Workflow.list_owned_step_reviews(actor_user_id="alice") == []
    with pytest.raises(ValueError, match="Current private workflow review"):
        _decide_review(alias, "approved")
    assert _request_review(draft) == denied


@pytest.mark.parametrize("decision", ["approved", "denied"])
def test_owner_records_exact_review_once_without_activating_draft(tmp_path, monkeypatch, decision):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    approval = _request_review(draft)
    with pytest.raises(PermissionError):
        _decide_review(approval, decision, source=TurnSource.MOBILE)
    with pytest.raises(ValueError, match="Current private workflow review"):
        _decide_review(approval, decision, user_id="bob")
    with pytest.raises(ValueError, match="Current private workflow review"):
        _decide_review(approval, decision, digest="f" * 64)
    assert Workflow.load_owned_step_review(approval.approval_id, actor_user_id="alice") == approval

    saved = _decide_review(approval, decision)
    other = "denied" if decision == "approved" else "approved"
    with pytest.raises(ValueError, match="Current private workflow review"):
        _decide_review(approval, other)
    assert _request_review(draft) == saved
    assert saved.status == decision
    assert saved.decided_by == "alice"
    assert saved.decided_at is not None
    assert saved.used_at is None
    assert Workflow.list_owned_step_reviews(actor_user_id="alice") == []
    assert WorkflowApproval.load(approval.approval_id, tmp_path / "alice" / "approvals") is None
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice") == draft


def test_changed_step_invalidates_review_inside_decision_transaction(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    approval = _request_review(draft)
    original_transaction = workflow_store.file_transaction

    @contextmanager
    def change_step_after_lock(path):
        with original_transaction(path):
            if path.parent.name == "approvals":
                draft.steps[0].postcondition = "another_check"
                stored = Workflow.record_path(draft.workflow_id, tmp_path / "alice" / "workflows")
                stored.write_text(draft.model_dump_json(), encoding="utf-8")
            yield

    monkeypatch.setattr(workflow_store, "file_transaction", change_step_after_lock)
    with pytest.raises(ValueError, match="Current private workflow review"):
        _decide_review(approval)
    stored = tmp_path / "alice" / "approvals" / f"{approval.approval_id}.json"
    assert WorkflowApproval.model_validate_json(stored.read_text(encoding="utf-8")) == approval


def _claim_review(approval, digest=None, **identity):
    context = _desktop_turn(**identity)
    return TurnEngine().execute(
        context,
        lambda _: Workflow.claim_owned_step_review(
            approval.approval_id,
            context,
            expected_digest=approval.step_digest if digest is None else digest,
        ),
    )


def test_approved_private_step_can_be_claimed_once_by_its_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    review = _request_review(draft)
    with pytest.raises(ValueError, match="Approved private workflow review"):
        _claim_review(review)
    approved = _decide_review(review)
    with pytest.raises(PermissionError):
        _claim_review(approved, source=TurnSource.MOBILE)
    for kwargs in ({"user_id": "bob"}, {"digest": "f" * 64}):
        with pytest.raises(ValueError, match="Approved private workflow review"):
            _claim_review(approved, **kwargs)

    assert _claim_review(approved) == draft.steps[0]
    claimed = _request_review(draft)
    assert claimed.status == "approved"
    assert claimed.used_at is not None
    with pytest.raises(ValueError, match="Approved private workflow review"):
        _claim_review(approved)
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice") == draft


@pytest.mark.parametrize("change", ["step", "append", "state"])
def test_private_claim_rechecks_the_draft_under_lock(tmp_path, monkeypatch, change):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    approved = _decide_review(_request_review(draft))
    original = workflow_store.file_transaction

    @contextmanager
    def change_draft_after_lock(path):
        with original(path):
            if change == "step":
                draft.steps[0].postcondition = "changed"
            elif change == "append":
                draft.steps.append(WorkflowStep(description="Another step"))
            else:
                draft.state["prior"] = True
            stored = Workflow.record_path(draft.workflow_id, tmp_path / "alice" / "workflows")
            stored.write_text(draft.model_dump_json(), encoding="utf-8")
            yield

    monkeypatch.setattr(workflow_store, "file_transaction", change_draft_after_lock)
    with pytest.raises(ValueError, match="Approved private workflow review"):
        _claim_review(approved)
    path = tmp_path / "alice" / "approvals" / f"{approved.approval_id}.json"
    assert WorkflowApproval.model_validate_json(path.read_text(encoding="utf-8")) == approved


def test_private_claim_requires_exact_persisted_readback(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    approved = _decide_review(_request_review(draft))
    with monkeypatch.context() as writer:
        writer.setattr(workflow_store, "atomic_write_text", lambda *_args: None)
        with pytest.raises(OSError, match="claim readback"):
            _claim_review(approved)
    assert _claim_review(approved) == draft.steps[0]


def test_concurrent_private_claims_admit_only_one_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    approved = _decide_review(_request_review(draft))
    start = Barrier(2, timeout=5)

    def claim():
        start.wait()
        try:
            return _claim_review(approved)
        except ValueError as error:
            assert str(error) == "Approved private workflow review is unavailable"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(claim), pool.submit(claim)
        claims = [result for result in (first.result(), second.result()) if result is not None]
    assert claims == [draft.steps[0]]


@pytest.mark.parametrize("fault", ["cancel", "redirect", "replace_step"])
def test_review_rechecks_authority_and_step_under_the_approval_lock(tmp_path, monkeypatch, fault):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    draft = _draft_with_tool()
    context = _desktop_turn()
    original_transaction = workflow_store.file_transaction
    original_redirect = workflow_store.is_redirected_path
    locked = False

    @contextmanager
    def transaction(path):
        nonlocal locked
        with original_transaction(path):
            if path.parent.name == "approvals":
                locked = True
                if fault == "cancel":
                    context.cancellation.cancel()
                if fault == "replace_step":
                    draft.steps[0].postcondition = "different_check"
                    workflow_path = Workflow.record_path(
                        draft.workflow_id, tmp_path / "alice" / "workflows"
                    )
                    workflow_path.write_text(draft.model_dump_json(), encoding="utf-8")
            yield

    def redirected(path):
        return (fault == "redirect" and locked and path.name == "approvals") or original_redirect(
            path
        )

    monkeypatch.setattr(workflow_store, "file_transaction", transaction)
    monkeypatch.setattr(workflow_store, "is_redirected_path", redirected)
    with pytest.raises(TurnCancelledError if fault == "cancel" else ValueError):
        TurnEngine().execute(
            context,
            lambda _: Workflow.request_owned_step_review(
                draft.workflow_id, draft.steps[0].step_id, context
            ),
        )
    assert locked
    assert not list(tmp_path.rglob("apr_*.json"))
