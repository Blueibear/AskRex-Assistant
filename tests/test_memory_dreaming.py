import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from rex import memory, memory_dreaming
from rex.context.source_policy import (
    DREAMING_SOURCE_ID,
    AudienceScope,
    ContextSourcePolicyStore,
    ContextSourceType,
)
from rex.file_transactions import (
    FileLockTimeoutError,
    file_transaction,
    holds_file_transaction,
    lock_path_for,
)
from rex.memory import LongTermMemory, MemoryEntry
from rex.runtime import turn_engine
from rex.runtime.foreground import ForegroundActivity
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.runtime.turn_engine import TurnEngine, capture_turn_idle
from rex.scheduler import DREAMING_JOB_ID, Scheduler


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr("rex.memory._DATA_DIR", tmp_path / "memory")
    monkeypatch.setattr(memory_dreaming, "_BATCH_SIZE", 2)
    monkeypatch.setattr(memory_dreaming, "monotonic", lambda: 0.0)
    store = ContextSourcePolicyStore(tmp_path / "policies")
    owner = LongTermMemory(user_id="alice")
    checkpoint = owner.storage_path.with_name("dreaming_checkpoint.json")
    return store, owner, checkpoint


def _consent(store, *, owner="alice", enabled=True, audience=AudienceScope.PRIVATE):
    return store.register_source(
        DREAMING_SOURCE_ID,
        ContextSourceType.MEMORY,
        context_enabled=enabled,
        owner_user_id=owner,
        audience_scope=audience,
    )


def _batch(store, *, owner=lambda: True, idle=lambda: True):
    return memory_dreaming.run_dreaming_batch(
        user_id="alice", is_current_owner=owner, is_runtime_idle=idle, source_policy_store=store
    )


def _turn():
    return TurnContext.create(
        user_id="bob",
        scope=TurnScope.USER,
        source=TurnSource.ELECTRON,
        device_id="fixture",
        response_mode=ResponseMode.SCREEN,
        authorization=AuthorizationSnapshotRef("policy:test", "permissions:test"),
    )


def test_absent_other_and_shared_consent_block_all_snapshot_reads(state, monkeypatch):
    store, _, checkpoint = state
    monkeypatch.setattr(LongTermMemory, "_read_context_snapshot", lambda **_: pytest.fail("read"))
    assert _batch(store) == "deferred"
    assert not _consent(store, enabled=None).context_enabled
    assert _batch(store) == "deferred"
    _consent(store, owner="bob")
    _consent(store, audience=AudienceScope.HOUSEHOLD)
    assert _batch(store) == "deferred"
    _consent(store)
    assert _batch(store, owner=lambda: False) == "deferred"
    assert _batch(store, idle=lambda: False) == "deferred"
    assert not checkpoint.exists()


@pytest.mark.parametrize("expires_during", ["idle capture", "owner read"])
def test_expired_rehearsal_skips_later_authority_reads(state, monkeypatch, expires_during):
    store, _, checkpoint = state
    elapsed = 0.0
    reads = []
    capture_idle = memory_dreaming.capture_turn_idle

    def capture():
        nonlocal elapsed
        if expires_during == "idle capture":
            elapsed = memory_dreaming._TIME_BUDGET_SECONDS
        return capture_idle()

    def owner():
        nonlocal elapsed
        reads.append("owner")
        elapsed = memory_dreaming._TIME_BUDGET_SECONDS
        return True

    def idle():
        reads.append("runtime idle")
        return True

    monkeypatch.setattr(memory_dreaming, "capture_turn_idle", capture)
    monkeypatch.setattr(memory_dreaming, "monotonic", lambda: elapsed)
    monkeypatch.setattr(store, "get_dreaming_consent", lambda _: pytest.fail("read after deadline"))

    assert _batch(store, owner=owner, idle=idle) == "deferred"
    assert reads == ([] if expires_during == "idle capture" else ["owner"])
    assert not checkpoint.exists()


@pytest.mark.parametrize("slow_read", ["snapshot", "checkpoint"])
def test_deadline_after_storage_read_stops_the_next_rehearsal_stage(state, monkeypatch, slow_read):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    elapsed = 0.0
    monkeypatch.setattr(memory_dreaming, "monotonic", lambda: elapsed)

    def expire_after(read):
        def expired_read(*args, **kwargs):
            nonlocal elapsed
            result = read(*args, **kwargs)
            elapsed = memory_dreaming._TIME_BUDGET_SECONDS
            return result

        return expired_read

    def reject_next_stage(*args, **kwargs):
        pytest.fail("rehearsal started another stage after its deadline")

    if slow_read == "snapshot":
        monkeypatch.setattr(
            LongTermMemory,
            "_read_context_snapshot",
            staticmethod(expire_after(LongTermMemory._read_context_snapshot)),
        )
        monkeypatch.setattr(memory_dreaming, "file_transaction", reject_next_stage)
    else:
        monkeypatch.setattr(
            memory_dreaming, "_read_checkpoint", expire_after(memory_dreaming._read_checkpoint)
        )
        monkeypatch.setattr(LongTermMemory, "_context_snapshot_rows", reject_next_stage)

    assert _batch(store) == "deferred"
    assert checkpoint.read_bytes() == previous


@pytest.mark.parametrize("retired", ["owner", "idle"])
def test_retirement_during_consent_check_prevents_snapshot_read(state, monkeypatch, retired):
    store, _, checkpoint = state
    _consent(store)
    get_consent = store.get_dreaming_consent
    checks = 0
    current_owner = True
    idle = True
    reads = []

    def read_consent(owner_id):
        nonlocal checks, current_owner, idle
        consent = get_consent(owner_id)
        checks += 1
        if checks == 2:
            current_owner = retired != "owner"
            idle = retired != "idle"
        return consent

    monkeypatch.setattr(store, "get_dreaming_consent", read_consent)
    monkeypatch.setattr(LongTermMemory, "_read_context_snapshot", lambda **_: reads.append(True))

    assert _batch(store, owner=lambda: current_owner, idle=lambda: idle) == "deferred"
    assert reads == []
    assert not checkpoint.exists()


@pytest.mark.parametrize("read", ["source", "checkpoint"])
@pytest.mark.parametrize("change", ["owner", "idle", "consent"])
def test_rehearsal_rechecks_authority_before_processing_private_reads(
    state, monkeypatch, read, change
):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "private"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    source = owner.storage_path.read_bytes()
    current = True

    def retire_after(storage_read):
        def retire(*args, **kwargs):
            nonlocal current
            result = storage_read(*args, **kwargs)
            current = False
            if change == "consent":
                _consent(store, enabled=False)
            return result

        return retire

    def unexpected_processing(*_args, **_kwargs):
        pytest.fail("processed private storage after rehearsal authority changed")

    if read == "source":
        monkeypatch.setattr(
            LongTermMemory,
            "_read_context_snapshot",
            staticmethod(retire_after(LongTermMemory._read_context_snapshot)),
        )
        monkeypatch.setattr(memory_dreaming, "sha256", unexpected_processing)
    else:
        monkeypatch.setattr(
            memory_dreaming, "_read_checkpoint", retire_after(memory_dreaming._read_checkpoint)
        )
        monkeypatch.setattr(LongTermMemory, "_context_snapshot_rows", unexpected_processing)

    assert (
        _batch(
            store,
            owner=lambda: current or change != "owner",
            idle=lambda: current or change != "idle",
        )
        == "deferred"
    )
    assert not current
    assert checkpoint.read_bytes() == previous
    assert owner.storage_path.read_bytes() == source


@pytest.mark.parametrize("snapshot", ["source", "checkpoint"])
def test_rehearsal_does_not_open_private_snapshot_after_consent_withdrawal(
    state, monkeypatch, snapshot
):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "private"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    target = owner.storage_path if snapshot == "source" else checkpoint
    checked_path = memory._check_snapshot_path
    open_path = type(target).open
    target_checks = 0
    withdrawn = False

    def check_then_withdraw(path, expected):
        nonlocal target_checks, withdrawn
        checked_path(path, expected)
        if path == target:
            target_checks += 1
            # The checkpoint has an additional path check before acquiring its lock.
            if target_checks == (1 if snapshot == "source" else 2):
                withdrawn = True
                _consent(store, enabled=False)

    def open_with_consent(path, *args, **kwargs):
        if path == target and withdrawn:
            pytest.fail("opened private rehearsal storage after consent withdrawal")
        return open_path(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(memory, "_check_snapshot_path", check_then_withdraw)
        patch.setattr(memory_dreaming, "_check_snapshot_path", check_then_withdraw)
        patch.setattr(type(target), "open", open_with_consent)
        assert _batch(store) == "deferred"
    assert withdrawn
    assert checkpoint.read_bytes() == previous


def test_resume_preserves_source_and_records_only_exact_private_duplicate_positions(state):
    store, owner, checkpoint = state
    _consent(store)
    other = LongTermMemory(user_id="bob")
    other.add_entry("facts", {"fixture": "cross-owner"})
    owner.add_entry("facts", {"fixture": "private-canary", "version": 1})
    owner.add_entry("facts", {"fixture": "private-canary", "version": 1}, sensitive=True)
    owner.add_entry("facts", {"version": 1, "fixture": "private-canary"})
    owner.add_entry("user_preferences", {"fixture": "private-canary", "version": 1})
    original = owner.storage_path.read_bytes()
    assert _batch(store) == "advanced"
    assert json.loads(checkpoint.read_bytes())["cursor"] == 2
    assert _batch(ContextSourcePolicyStore(store._root)) == "complete"
    saved = checkpoint.read_bytes()
    document = json.loads(saved)
    assert document["cursor"] == 4
    assert document["duplicate_links"] == [[0, 2]]
    assert _batch(store) == "unchanged"
    assert checkpoint.read_bytes() == saved
    assert owner.storage_path.read_bytes() == original
    assert not other.storage_path.with_name(checkpoint.name).exists()
    assert b"private-canary" not in saved


def test_rehearsal_links_only_different_values_for_the_same_sourced_field(state):
    store, owner, checkpoint = state
    _consent(store)
    other = LongTermMemory(user_id="bob")
    other.add_entry("user_preferences", {"display_palette": "other-owner"}, creation_source="cli")
    entries = [
        ("user_preferences", {"display_palette": "private-blue"}, "cli", False),
        ("user_preferences", {"display_palette": "private-red"}, None, False),
        ("user_preferences", {"display_palette": "private-red"}, "cli", True),
        ("user_preferences", {"display_palette": "private-blue"}, "cli", False),
        ("user_preferences", {"display_palette": "private-red"}, "cli", False),
        ("facts", {"topic": "desk", "height_cm": 1}, "cli", False),
        ("facts", {"topic": "desk", "width_cm": 2}, "cli", False),
        ("facts", {"topic": "chair", "height_cm": 2}, "cli", False),
        ("facts", {"topic": "desk", "height_cm": True}, "cli", False),
        ("facts", {"text": "private-note", "updated_at": "fixture"}, "desktop", False),
        ("facts", {"text": "another-note", "updated_at": "fixture"}, "desktop", False),
    ]
    for category, fields, source, sensitive in entries:
        owner.add_entry(category, fields, creation_source=source, sensitive=sensitive)
    original = owner.storage_path.read_bytes()

    for _ in range(5):
        assert _batch(ContextSourcePolicyStore(store._root)) == "advanced"
    assert _batch(store) == "complete"
    saved = checkpoint.read_bytes()
    assert json.loads(saved)["conflict_links"] == [[0, 4], [5, 8]]
    for text in (
        b"display_palette",
        b"private-blue",
        b"private-red",
        b"private-note",
        b"height_cm",
    ):
        assert text not in saved
    assert owner.storage_path.read_bytes() == original
    assert not other.storage_path.with_name(checkpoint.name).exists()
    assert _batch(store) == "unchanged"


def test_rehearsal_discards_retired_conflicts_and_retains_verified_ones(state):
    store, owner, checkpoint = state
    _consent(store)
    entries = [
        owner.add_entry("user_preferences", {"theme": value}, creation_source="cli")
        for value in ("light", "dark", "blue", "green")
    ]
    assert [_batch(store) for _ in range(2)] == ["advanced", "complete"]
    assert json.loads(checkpoint.read_bytes())["conflict_links"] == [[0, 1], [0, 2], [0, 3]]

    assert owner.forget(entries[2].entry_id)
    owner.add_entry("user_preferences", {"theme": "light"}, creation_source="cli")
    assert _batch(store) == "complete"
    assert json.loads(checkpoint.read_bytes())["conflict_links"] == [[0, 1], [0, 2]]


def test_rehearsal_rejects_checkpoint_anchor_to_sensitive_record(state):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("user_preferences", {"theme": "hidden"}, creation_source="cli", sensitive=True)
    owner.add_entry("user_preferences", {"theme": "light"}, creation_source="cli")
    owner.add_entry("user_preferences", {"theme": "dark"}, creation_source="cli")
    assert _batch(store) == "advanced"
    saved = json.loads(checkpoint.read_bytes())
    (identity,) = saved["first_structured"]
    saved["first_structured"][identity] = 0
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    compromised = checkpoint.read_bytes()
    original = owner.storage_path.read_bytes()

    assert _batch(store) == "unavailable"
    assert checkpoint.read_bytes() == compromised
    assert owner.storage_path.read_bytes() == original


def _review(store, check_owner=lambda: None):
    return memory_dreaming.review_dreaming_conflicts(
        user_id="alice", source_policy_store=store, check_owner=check_owner
    )


def test_owner_review_rejects_old_source_and_preserves_both_memories(state):
    store, owner, checkpoint = state
    _consent(store)
    assert _review(store)["status"] == "pending"
    earlier = owner.add_entry("facts", {"topic": "desk", "height": 1}, creation_source="cli")
    owner.add_entry("facts", {"topic": "desk", "height": 2}, creation_source="desktop")
    assert _batch(store) == "complete"
    original = owner.storage_path.read_bytes()
    derived = checkpoint.read_bytes()

    result = _review(store)
    assert result["status"] == "ready" and result["complete"]
    (pair,) = result["conflicts"]
    assert [json.loads(row["text"])["height"] for row in pair] == [1, 2]
    assert [row["source"] for row in pair] == ["cli", "desktop"]
    assert pair[0]["created_at"] == earlier.created_at.isoformat()
    assert owner.storage_path.read_bytes() == original
    assert checkpoint.read_bytes() == derived

    assert owner.forget(earlier.entry_id)
    assert _review(store)["status"] == "pending"
    assert _batch(store) == "complete"
    assert _review(store)["conflicts"] == []


def test_owner_review_limits_count_and_text_and_rechecks_consent(state, monkeypatch):
    store, owner, _ = state
    _consent(store)
    for index in range(12):
        owner.add_entry("user_preferences", {"theme": str(index) * 300}, creation_source="cli")
    for _ in range(5):
        assert _batch(store) == "advanced"
    assert not _review(store)["complete"]
    assert _batch(store) == "complete"
    result = _review(store)
    assert result["has_more"] and len(result["conflicts"]) == 10
    assert all(len(row["text"]) == 243 for pair in result["conflicts"] for row in pair)

    original = LongTermMemory._read_context_snapshot

    def retire_before_delivery(**kwargs):
        value = original(**kwargs)
        _consent(store, enabled=False)
        _consent(store)
        return value

    monkeypatch.setattr(LongTermMemory, "_read_context_snapshot", retire_before_delivery)
    with pytest.raises(PermissionError):
        _review(store)


def test_owner_review_refuses_sensitive_rows_even_if_checkpoint_links_to_them(state):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("user_preferences", {"theme": "blue"}, creation_source="cli")
    owner.add_entry(
        "user_preferences", {"theme": "private-canary"}, creation_source="cli", sensitive=True
    )
    assert _batch(store) == "complete"
    saved = json.loads(checkpoint.read_bytes())
    saved["conflict_links"] = [[0, 1]]
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid rehearsal observation"):
        _review(store)


def test_resident_rehearsal_defers_when_busy_and_withdrawal_prevents_publication(
    state, tmp_path, monkeypatch
):
    store, owner, checkpoint = state
    foreground = ForegroundActivity(tmp_path / "background")
    now = datetime.now(UTC)
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
    install = memory_dreaming.install_resident_dreaming
    install(
        scheduler,
        owner_user_id="alice",
        foreground=foreground,
        is_stopping=lambda: False,
        source_policy_store=store,
    )
    first = scheduler.get_job(DREAMING_JOB_ID)
    assert first is not None and first.next_run == now + timedelta(days=1)
    owner.add_entry("facts", {"fixture": "private-canary"})
    owner.add_entry("facts", {"fixture": "private-canary"})
    original = owner.storage_path.read_bytes()
    _consent(store, owner="bob")
    now = first.next_run
    with monkeypatch.context() as patch:
        patch.setattr(LongTermMemory, "_read_context_snapshot", lambda **_: pytest.fail("read"))
        scheduler.add_job(job_id="forged", callback_name=DREAMING_JOB_ID)
        assert not scheduler.run_job(DREAMING_JOB_ID, force=True)
        assert scheduler.run_due_jobs(owner_automation_only=True) == [DREAMING_JOB_ID]
        assert not checkpoint.exists()
        now += timedelta(days=1)
        assert scheduler.run_due_jobs() == [DREAMING_JOB_ID], "alias cannot dispatch"
        now += timedelta(days=1)
        _consent(store)
        with foreground.enter():
            assert not scheduler.run_due_jobs(owner_automation_only=True)
        assert not checkpoint.exists()

    real_write = memory_dreaming.atomic_write_text

    def withdraw(path, text, *, before_replace):
        if path == checkpoint:
            assert store.set_dreaming_consent("alice", False) is False
        real_write(path, text, before_replace=before_replace)

    now += timedelta(minutes=1)
    with monkeypatch.context() as patch:
        patch.setattr(memory_dreaming, "atomic_write_text", withdraw)
        assert not scheduler.run_due_jobs(owner_automation_only=True)
    assert not checkpoint.exists()
    assert owner.storage_path.read_bytes() == original

    _consent(store)
    now += timedelta(minutes=1)
    reopened = Scheduler(scheduler.jobs_file, now_func=lambda: now)
    assert not reopened.run_due_jobs(owner_automation_only=True), "a default Core cannot dispatch"
    install(
        reopened,
        owner_user_id="alice",
        foreground=foreground,
        is_stopping=lambda: False,
        source_policy_store=store,
    )
    assert reopened.run_due_jobs(owner_automation_only=True) == [DREAMING_JOB_ID]
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1]]
    assert owner.storage_path.read_bytes() == original


def test_resident_rehearsal_defers_when_shutdown_starts_during_final_schedule_read(
    state, tmp_path, monkeypatch
):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "existing"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "new"})
    source = owner.storage_path.read_bytes()

    now = datetime.now(UTC)
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
    stopping = Event()
    memory_dreaming.install_resident_dreaming(
        scheduler,
        owner_user_id="alice",
        foreground=ForegroundActivity(tmp_path / "background"),
        is_stopping=stopping.is_set,
        source_policy_store=store,
    )
    job = scheduler.get_job(DREAMING_JOB_ID)
    assert job is not None
    now = job.next_run
    hold_consent = store.hold_dreaming_consent
    verify_occurrence = scheduler.resident_occurrence_is_current
    holding_consent = False

    @contextmanager
    def mark_final_consent(owner_id):
        nonlocal holding_consent
        with hold_consent(owner_id) as consent:
            holding_consent = True
            try:
                yield consent
            finally:
                holding_consent = False

    def start_shutdown_during_read(occurrence):
        current = verify_occurrence(occurrence)
        if holding_consent:
            assert current
            stopping.set()
        return current

    monkeypatch.setattr(store, "hold_dreaming_consent", mark_final_consent)
    monkeypatch.setattr(scheduler, "resident_occurrence_is_current", start_shutdown_during_read)

    assert not scheduler.run_due_jobs(owner_automation_only=True)
    assert stopping.is_set()
    assert checkpoint.read_bytes() == previous
    assert owner.storage_path.read_bytes() == source


def test_resident_rehearsal_does_not_adopt_another_owners_schedule(state, tmp_path, monkeypatch):
    store, _, _ = state
    now = datetime.now(UTC)
    foreground = ForegroundActivity(tmp_path / "background")
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)

    def install(rehearsal_scheduler, owner):
        memory_dreaming.install_resident_dreaming(
            rehearsal_scheduler,
            owner_user_id=owner,
            foreground=foreground,
            is_stopping=lambda: False,
            source_policy_store=store,
        )

    install(scheduler, "alice")
    job = scheduler.get_job(DREAMING_JOB_ID)
    assert job is not None
    now = job.next_run
    reopened = Scheduler(scheduler.jobs_file, now_func=lambda: now)
    _consent(store, owner="bob")
    read_consent = store.get_dreaming_consent
    checked_owners = []

    def observe_consent(owner):
        checked_owners.append(owner)
        return read_consent(owner)

    monkeypatch.setattr(store, "get_dreaming_consent", observe_consent)
    install(reopened, "bob")
    assert not reopened.run_due_jobs(owner_automation_only=True)
    assert reopened.get_job(DREAMING_JOB_ID) == job
    assert not checked_owners

    install(reopened, "alice")
    assert reopened.run_due_jobs(owner_automation_only=True) == [DREAMING_JOB_ID]
    assert checked_owners == ["alice"]


def test_resident_rehearsal_restarts_an_unbound_legacy_occurrence(state, tmp_path):
    store, _, checkpoint = state
    now = datetime.now(UTC)
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
    legacy = scheduler.add_job(
        job_id=DREAMING_JOB_ID,
        name="Private memory rehearsal",
        schedule="interval:86400",
        callback_name=DREAMING_JOB_ID,
    )
    now = legacy.next_run
    _consent(store)
    memory_dreaming.install_resident_dreaming(
        scheduler,
        owner_user_id="alice",
        foreground=ForegroundActivity(tmp_path / "background"),
        is_stopping=lambda: False,
        source_policy_store=store,
    )
    current = scheduler.get_job(DREAMING_JOB_ID)
    assert current is not None
    assert current.next_run == now + timedelta(days=1)
    assert current._generation != legacy._generation
    assert not scheduler.run_due_jobs(owner_automation_only=True)
    assert not checkpoint.exists()


def test_resident_rehearsal_authority_check_does_not_wait_for_scheduler_store(tmp_path):
    scheduler = Scheduler(tmp_path / "jobs.json")
    job = scheduler.add_job(job_id=DREAMING_JOB_ID, callback_name=DREAMING_JOB_ID)
    locked = Event()
    release = Event()

    def hold_store():
        with file_transaction(scheduler.jobs_file):
            locked.set()
            assert release.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(hold_store)
        try:
            assert locked.wait(timeout=5)
            check = pool.submit(scheduler.resident_occurrence_is_current, job)
            assert check.result(timeout=2) is False
        finally:
            release.set()
        owner.result(timeout=5)


def test_resident_rehearsal_holds_current_occurrence_through_checkpoint_replace(
    state, tmp_path, monkeypatch
):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "original"})
    original = owner.storage_path.read_bytes()
    now = datetime.now(UTC)
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
    memory_dreaming.install_resident_dreaming(
        scheduler,
        owner_user_id="alice",
        foreground=ForegroundActivity(tmp_path / "background"),
        is_stopping=lambda: False,
        source_policy_store=store,
    )
    job = scheduler.get_job(DREAMING_JOB_ID)
    assert job is not None
    now = job.next_run
    real_replace = os.replace

    def verify_claim_lock(source, target):
        if target == checkpoint:
            assert holds_file_transaction(scheduler.jobs_file)
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", verify_claim_lock)
    assert scheduler.run_due_jobs(owner_automation_only=True) == [DREAMING_JOB_ID]
    assert checkpoint.exists()
    assert owner.storage_path.read_bytes() == original


def test_resident_rehearsal_defers_when_scheduler_retires_occurrence_before_save(
    state, tmp_path, monkeypatch
):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "original"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "new"})
    original = owner.storage_path.read_bytes()
    now = datetime.now(UTC)
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
    memory_dreaming.install_resident_dreaming(
        scheduler,
        owner_user_id="alice",
        foreground=ForegroundActivity(tmp_path / "background"),
        is_stopping=lambda: False,
        source_policy_store=store,
    )
    job = scheduler.get_job(DREAMING_JOB_ID)
    assert job is not None
    now = job.next_run
    other_scheduler = Scheduler(scheduler.jobs_file)
    check_path = memory_dreaming._check_snapshot_path
    consent_hold = store.hold_dreaming_consent
    at_publication = False
    removed = False

    @contextmanager
    def mark_publication(owner_id):
        nonlocal at_publication
        with consent_hold(owner_id) as consent:
            at_publication = True
            yield consent

    def retire_after_authority_read(path, expected):
        nonlocal removed
        check_path(path, expected)
        if at_publication and path == checkpoint and not removed:
            removed = other_scheduler.remove_job(DREAMING_JOB_ID)

    monkeypatch.setattr(store, "hold_dreaming_consent", mark_publication)
    monkeypatch.setattr(memory_dreaming, "_check_snapshot_path", retire_after_authority_read)
    scheduler.run_due_jobs(owner_automation_only=True)
    assert removed
    assert checkpoint.read_bytes() == previous
    assert owner.storage_path.read_bytes() == original


def test_future_dated_duplicates_become_eligible_without_a_source_edit(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    now = datetime.now(UTC)
    owner.add_entry("facts", {"fixture": "same"})
    owner.add_entry("facts", {"fixture": "same"}, expires_in=timedelta(minutes=3))
    original = json.loads(owner.storage_path.read_bytes())
    future = now + timedelta(minutes=2)
    original["entries"].append(
        original["entries"][0] | {"entry_id": "mem_future", "created_at": future.isoformat()}
    )
    owner.storage_path.write_text(json.dumps(original), encoding="utf-8")
    source = owner.storage_path.read_bytes()
    now += timedelta(seconds=1)

    monkeypatch.setattr("rex.memory._utc_now", lambda: now)
    assert [_batch(store), _batch(store)] == ["advanced", "complete"]
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == []
    assert _batch(store) == "unchanged"

    now = future
    assert [_batch(store), _batch(store)] == ["advanced", "complete"]
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 2]]
    assert _batch(store) == "unchanged"

    now -= timedelta(seconds=1)
    assert [_batch(store), _batch(store)] == ["advanced", "complete"]
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == []
    assert owner.storage_path.read_bytes() == source


def test_dreaming_defers_if_a_future_record_becomes_eligible_before_replacement(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    now = datetime.now(UTC)
    future = now + timedelta(seconds=10)
    owner.add_entry("facts", {"fixture": "same"})
    source = json.loads(owner.storage_path.read_bytes())
    source["entries"][-1]["created_at"] = future.isoformat()
    owner.storage_path.write_text(json.dumps(source), encoding="utf-8")
    monkeypatch.setattr("rex.memory._utc_now", lambda: now)
    write = memory_dreaming.atomic_write_text

    def advance_clock(path, text, *, before_replace):
        nonlocal now
        now = future
        write(path, text, before_replace=before_replace)

    monkeypatch.setattr(memory_dreaming, "atomic_write_text", advance_clock)
    assert _batch(store) == "deferred"
    assert checkpoint.read_bytes() == previous
    assert _batch(store) == "complete"
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1]]


def test_append_resumes_without_processing_the_checked_prefix_again(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    owner.add_entry("facts", {"fixture": "other"})
    assert _batch(store) == "complete"
    appended = owner.add_entry("facts", {"fixture": "same"})
    original = owner.storage_path.read_bytes()
    checked_ids = []
    validate = MemoryEntry.model_validate

    def observe(row):
        checked_ids.append(row["entry_id"])
        return validate(row)

    monkeypatch.setattr(MemoryEntry, "model_validate", observe)
    assert _batch(ContextSourcePolicyStore(store._root)) == "complete"
    assert checked_ids == [appended.entry_id]
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 2]]
    assert owner.storage_path.read_bytes() == original


def test_expensive_idle_probe_does_not_starve_append_to_completed_prefix(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    monkeypatch.setattr(memory_dreaming, "_BATCH_SIZE", 32)
    for position in range(96):
        owner.add_entry("facts", {"fixture": position})
    assert [_batch(store) for _ in range(3)] == ["advanced", "advanced", "complete"]
    owner.add_entry("facts", {"fixture": 0})
    elapsed = 0.0

    def check_idle():
        nonlocal elapsed
        elapsed += 0.015
        return True

    monkeypatch.setattr(memory_dreaming, "monotonic", lambda: elapsed)
    assert _batch(store, idle=check_idle) == "complete"
    saved = json.loads(checkpoint.read_bytes())
    assert saved["cursor"] == 97 and saved["duplicate_links"] == [[0, 96]]


def test_edit_of_a_processed_record_restarts_and_drops_obsolete_links(state):
    store, owner, checkpoint = state
    _consent(store)
    first = owner.add_entry("facts", {"fixture": "same"})
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1]]
    owner.add_entry("facts", {"fixture": "corrected"}, entry_id=first.entry_id)
    owner.add_entry("facts", {"fixture": "same"})

    assert _batch(store) == "advanced"
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == []
    assert _batch(store) == "complete"
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[1, 2]]


def test_edit_reuses_verified_batches_and_drops_links_from_changed_suffix(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    entries = [
        owner.add_entry("facts", {"fixture": value})
        for value in ("same", "same", "other", "other", "same", "other")
    ]
    assert [_batch(store) for _ in range(3)] == ["advanced", "advanced", "complete"]
    owner.add_entry("facts", {"fixture": "corrected"}, entry_id=entries[4].entry_id)
    source = owner.storage_path.read_bytes()
    checked_ids = []
    validate = MemoryEntry.model_validate

    def observe(row):
        checked_ids.append(row["entry_id"])
        return validate(row)

    monkeypatch.setattr(MemoryEntry, "model_validate", observe)
    assert _batch(ContextSourcePolicyStore(store._root)) == "complete"
    assert checked_ids == [entry.entry_id for entry in entries[4:]]
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1], [2, 3], [2, 5]]
    assert owner.storage_path.read_bytes() == source


def test_truncation_preserves_links_in_remaining_verified_batches(state):
    store, owner, checkpoint = state
    _consent(store)
    entries = [
        owner.add_entry("facts", {"fixture": value})
        for value in ("same", "same", "other", "other", "same")
    ]
    assert [_batch(store) for _ in range(3)] == ["advanced", "advanced", "complete"]
    assert owner.forget(entries[-1].entry_id)

    assert _batch(store) == "complete"
    saved = json.loads(checkpoint.read_bytes())
    assert saved["cursor"] == 4
    assert saved["duplicate_links"] == [[0, 1], [2, 3]]
    assert _batch(store) == "unchanged"


def test_renewed_consent_starts_a_new_checkpoint(state):
    store, owner, checkpoint = state
    _consent(store)
    for _ in range(3):
        owner.add_entry("facts", {"fixture": "same"})
    source = owner.storage_path.read_bytes()
    assert _batch(store) == "advanced"
    assert _batch(store) == "complete"
    old_checkpoint = checkpoint.read_bytes()

    store.set_context_enabled("alice", DREAMING_SOURCE_ID, False)
    assert _batch(store) == "deferred"
    assert checkpoint.read_bytes() == old_checkpoint
    renewed = store.set_context_enabled("alice", DREAMING_SOURCE_ID, True)

    assert _batch(ContextSourcePolicyStore(store._root)) == "advanced"
    saved = json.loads(checkpoint.read_bytes())
    assert saved["policy_revision"] == renewed.policy_revision
    assert saved["duplicate_links"] == [[0, 1]]
    assert _batch(store) == "complete"
    assert owner.storage_path.read_bytes() == source


def test_owner_can_clear_only_derived_checkpoint_after_withdrawing_consent(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    original = owner.storage_path.read_bytes()
    saved = checkpoint.read_bytes()
    other = LongTermMemory(user_id="bob")
    other.add_entry("facts", {"fixture": "other"})
    other_checkpoint = other.storage_path.with_name(checkpoint.name)
    other_checkpoint.write_bytes(b"other")
    stage = checkpoint.with_name(f".{checkpoint.name}.syntheti.tmp")
    stage.write_bytes(saved)
    other_stage = other_checkpoint.with_name(stage.name)
    other_stage.write_bytes(b"other stage")

    def unexpected_read(**_):
        pytest.fail("reset must not read source memory")

    def reset():
        memory_dreaming.reset_dreaming_checkpoint(user_id="alice", source_policy_store=store)

    def check_owner():
        if holds_file_transaction(checkpoint):
            raise ValueError("Owner changed")

    with monkeypatch.context() as patch:
        patch.setattr(LongTermMemory, "_read_context_snapshot", unexpected_read)
        with pytest.raises(ValueError, match="Turn off private memory rehearsal"):
            reset()
        assert checkpoint.read_bytes() == saved
        assert stage.read_bytes() == saved
        store.set_dreaming_consent("alice", False)
        with pytest.raises(ValueError, match="Owner changed"):
            memory_dreaming.reset_dreaming_checkpoint(
                user_id="alice", source_policy_store=store, check_owner=check_owner
            )
        assert stage.read_bytes() == saved
        reset()
        reset()
    assert not checkpoint.exists()
    assert not stage.exists()
    assert owner.storage_path.read_bytes() == original
    assert other_checkpoint.read_bytes() == b"other"
    assert other_stage.read_bytes() == b"other stage"
    assert _batch(store) == "deferred"
    store.set_dreaming_consent("alice", True)
    assert _batch(store) == "complete"


def test_reset_does_not_erase_a_checkpoint_under_another_transaction(state):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    store.set_dreaming_consent("alice", False)
    with ThreadPoolExecutor(max_workers=1) as executor, file_transaction(checkpoint):
        reset = executor.submit(
            memory_dreaming.reset_dreaming_checkpoint, user_id="alice", source_policy_store=store
        )
        with pytest.raises(FileLockTimeoutError):
            reset.result(timeout=5)
    assert checkpoint.read_bytes() == previous


def test_checkpoint_defers_while_another_process_owns_source_transaction(state):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "same"})

    command = """
import sys
from pathlib import Path

from rex import memory, memory_dreaming
from rex.context.source_policy import ContextSourcePolicyStore

memory._DATA_DIR = Path(sys.argv[1])
memory_dreaming.monotonic = lambda: 0.0
print(memory_dreaming.run_dreaming_batch(
    user_id="alice",
    is_current_owner=lambda: True,
    is_runtime_idle=lambda: True,
    source_policy_store=ContextSourcePolicyStore(Path(sys.argv[2])),
))
"""
    with file_transaction(owner.storage_path):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                command,
                str(owner.storage_path.parent.parent),
                str(store._root),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )

    assert result.stdout.strip() == "deferred"
    assert checkpoint.read_bytes() == previous
    assert _batch(store) == "complete"
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1]]


@pytest.mark.parametrize(
    "legacy_field", ["prefix_digest", "policy_revision", "scanned_at", "first_structured"]
)
def test_original_checkpoint_rebuilds_the_processed_prefix_once(state, legacy_field):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    original_format = json.loads(checkpoint.read_bytes())
    original_format.pop(legacy_field, None)
    checkpoint.write_text(json.dumps(original_format), encoding="utf-8")

    assert _batch(store) == "complete"
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1]]
    assert _batch(store) == "unchanged"


def test_process_exit_before_replacement_leaves_a_resumable_checkpoint(state):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    owner.add_entry("facts", {"fixture": "other"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "same"})
    source = owner.storage_path.read_bytes()
    child = r"""
import os
import sys
from pathlib import Path

from rex import memory, memory_dreaming
from rex.context.source_policy import ContextSourcePolicyStore

memory._DATA_DIR = Path(sys.argv[1])
memory_dreaming.monotonic = lambda: 0.0
write = memory_dreaming.atomic_write_text

def exit_before_replace(path, text, *, before_replace):
    def interrupt():
        before_replace()
        os._exit(23)
    write(path, text, before_replace=interrupt)

memory_dreaming.atomic_write_text = exit_before_replace
memory_dreaming.run_dreaming_batch(
    user_id="alice",
    is_current_owner=lambda: True,
    is_runtime_idle=lambda: True,
    source_policy_store=ContextSourcePolicyStore(Path(sys.argv[2])),
)
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(owner.storage_path.parent.parent), str(store._root)],
        check=False,
        timeout=30,
    )

    assert result.returncode == 23
    assert checkpoint.read_bytes() == previous
    stages = list(checkpoint.parent.glob(f".{checkpoint.name}.*.tmp"))
    assert len(stages) == 1
    assert _batch(ContextSourcePolicyStore(store._root)) == "complete"
    assert not stages[0].exists()
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 2]]
    assert owner.storage_path.read_bytes() == source


@pytest.mark.parametrize(
    "interruption", ["revoke", "replace_grant", "busy", "turn", "source", "deadline", "write"]
)
def test_late_interruption_preserves_previous_checkpoint(state, monkeypatch, interruption, caplog):
    store, owner, checkpoint = state
    _consent(store)
    for position in range(3):
        owner.add_entry("facts", {"fixture": "private-canary", "position": position})
    assert _batch(store) == "advanced"
    previous = checkpoint.read_bytes()
    original_write = memory_dreaming.atomic_write_text
    busy = False
    elapsed = 0.0
    monkeypatch.setattr(memory_dreaming, "monotonic", lambda: elapsed)

    def interrupted_write(path, text, *, before_replace):
        def interrupt():
            nonlocal busy, elapsed
            if interruption in {"revoke", "replace_grant"}:
                _consent(store, enabled=interruption == "replace_grant")
            elif interruption == "busy":
                busy = True
            elif interruption == "turn":
                TurnEngine().execute(_turn(), lambda _: None)
            elif interruption == "source":
                owner.add_entry("facts", {"fixture": "edit during review"})
            elif interruption == "deadline":
                elapsed = memory_dreaming._TIME_BUDGET_SECONDS
            else:
                raise OSError("private-canary")
            before_replace()

        return original_write(path, text, before_replace=interrupt)

    monkeypatch.setattr(memory_dreaming, "atomic_write_text", interrupted_write)
    assert _batch(store, idle=lambda: not busy) == (
        "unavailable" if interruption == "write" else "deferred"
    )
    assert checkpoint.read_bytes() == previous
    assert list(checkpoint.parent.glob(f".{checkpoint.name}.*.tmp")) == []
    assert "private-canary" not in caplog.text
    monkeypatch.setattr(memory_dreaming, "atomic_write_text", original_write)
    elapsed = 0.0
    if interruption == "revoke":
        _consent(store)
    if interruption in {"revoke", "replace_grant"}:
        assert _batch(store) == "advanced"
    assert _batch(store) == "complete"


def test_withdrawal_during_the_final_idle_observation_preserves_checkpoint(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "same"})
    original_check = memory_dreaming._check_snapshot_path
    final_check = False

    def observe_path(path, expected):
        nonlocal final_check
        original_check(path, expected)
        if path == checkpoint and list(path.parent.glob(f".{path.name}.*.tmp")):
            final_check = True

    def observe_idle():
        if final_check:
            store.set_context_enabled("alice", DREAMING_SOURCE_ID, False)
        return True

    monkeypatch.setattr(memory_dreaming, "_check_snapshot_path", observe_path)
    assert _batch(store, idle=observe_idle) == "deferred"
    assert checkpoint.read_bytes() == previous


def test_withdrawal_during_empty_snapshot_read_defers(state, monkeypatch):
    store, _, checkpoint = state
    _consent(store)

    def observe_empty_snapshot(**_):
        store.set_context_enabled("alice", DREAMING_SOURCE_ID, False)
        return None

    monkeypatch.setattr(LongTermMemory, "_read_context_snapshot", observe_empty_snapshot)
    assert _batch(store) == "deferred"
    assert not checkpoint.exists()


def test_deadline_during_locked_consent_read_preserves_previous_checkpoint(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "same"})
    elapsed = 0.0
    hold_consent = store.hold_dreaming_consent

    @contextmanager
    def slow_consent(owner_id):
        nonlocal elapsed
        with hold_consent(owner_id) as consent:
            elapsed = memory_dreaming._TIME_BUDGET_SECONDS
            yield consent

    monkeypatch.setattr(memory_dreaming, "monotonic", lambda: elapsed)
    monkeypatch.setattr(store, "hold_dreaming_consent", slow_consent)
    assert _batch(store) == "deferred"
    assert checkpoint.read_bytes() == previous


@pytest.mark.parametrize("target", ["checkpoint", "source"])
@pytest.mark.parametrize("lock", [False, True])
def test_final_consent_read_preserves_checkpoint_when_snapshot_path_redirects(
    state, monkeypatch, target, lock
):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "same"})
    path = checkpoint if target == "checkpoint" else owner.storage_path
    redirected_path = lock_path_for(path) if lock else path
    hold_consent = store.hold_dreaming_consent
    is_redirected = memory.is_redirected_path
    redirected = False

    @contextmanager
    def changed_path(owner_id):
        nonlocal redirected
        with hold_consent(owner_id) as consent:
            redirected = True
            yield consent

    def detect_redirect(path):
        return (redirected and path == redirected_path) or is_redirected(path)

    monkeypatch.setattr(store, "hold_dreaming_consent", changed_path)
    monkeypatch.setattr(memory, "is_redirected_path", detect_redirect)
    assert _batch(store) == "unavailable"
    assert checkpoint.read_bytes() == previous


@pytest.mark.parametrize("retired", ["owner", "idle"])
def test_retirement_during_locked_consent_read_preserves_previous_checkpoint(
    state, monkeypatch, retired
):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "same"})
    current_owner = True
    idle = True
    hold_consent = store.hold_dreaming_consent

    @contextmanager
    def changed_visit(owner_id):
        nonlocal current_owner, idle
        with hold_consent(owner_id) as consent:
            current_owner = retired != "owner"
            idle = retired != "idle"
            yield consent

    monkeypatch.setattr(store, "hold_dreaming_consent", changed_visit)
    assert _batch(store, owner=lambda: current_owner, idle=lambda: idle) == "deferred"
    assert checkpoint.read_bytes() == previous
    monkeypatch.setattr(store, "hold_dreaming_consent", hold_consent)
    assert _batch(store) == "complete"


def test_local_turn_admission_is_serialized_with_checkpoint_replacement(state, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    original_replace = os.replace
    admission_lock_available = []

    def observe_replace(source, target):
        if target == checkpoint:
            acquired = turn_engine._activity_lock.acquire(blocking=False)
            if acquired:
                turn_engine._activity_lock.release()
            admission_lock_available.append(acquired)
        return original_replace(source, target)

    monkeypatch.setattr("rex.file_transactions.os.replace", observe_replace)
    assert _batch(store) == "complete"
    assert admission_lock_available == [False]
    assert TurnEngine().execute(_turn(), lambda _: "admitted") == "admitted"


def test_foreground_turn_invalidates_process_local_idle_window(state):
    store, _, _ = state
    _consent(store)
    idle = capture_turn_idle()
    assert idle is not None and idle()

    def operation(_events):
        assert capture_turn_idle() is None
        assert _batch(store) == "deferred"
        raise RuntimeError("fixture")

    with pytest.raises(RuntimeError, match="fixture"):
        TurnEngine().execute(_turn(), operation)
    assert not idle()
    recovered = capture_turn_idle()
    assert recovered is not None and recovered()


def test_short_foreground_in_another_process_defers_staged_checkpoint(state, tmp_path, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    previous = checkpoint.read_bytes()
    owner.add_entry("facts", {"fixture": "same"})
    activity = ForegroundActivity(tmp_path / "runtime")
    idle = activity.capture_idle()
    assert idle is not None and idle()
    foreground = """
import sys
from pathlib import Path
from rex.runtime.foreground import ForegroundActivity

with ForegroundActivity(Path(sys.argv[1])).enter():
    pass
"""
    write = memory_dreaming.atomic_write_text

    def stage_then_interrupt(path, text, *, before_replace):
        def interrupt():
            subprocess.run(
                [sys.executable, "-c", foreground, str(tmp_path / "runtime")],
                check=True,
                timeout=10,
            )
            before_replace()

        write(path, text, before_replace=interrupt)

    with monkeypatch.context() as patch:
        patch.setattr(memory_dreaming, "atomic_write_text", stage_then_interrupt)
        assert _batch(store, idle=idle) == "deferred"

    assert checkpoint.read_bytes() == previous
    recovered = activity.capture_idle()
    assert recovered is not None and _batch(store, idle=recovered) == "complete"
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1]]


def test_foreground_admission_and_checkpoint_replace_are_ordered(state, tmp_path, monkeypatch):
    store, owner, checkpoint = state
    _consent(store)
    owner.add_entry("facts", {"fixture": "same"})
    assert _batch(store) == "complete"
    owner.add_entry("facts", {"fixture": "same"})
    runtime = tmp_path / "runtime"
    activity = ForegroundActivity(runtime)
    idle = activity.capture_idle()
    assert idle is not None
    replace = os.replace
    admission: list[str] = []
    try_consent_write_lock = """
import sys
from rex.file_transactions import FileLockTimeoutError, file_transaction

try:
    with file_transaction(sys.argv[1], timeout=0):
        sys.exit(0)
except FileLockTimeoutError:
    sys.exit(17)
"""

    def try_foreground() -> str:
        try:
            with file_transaction(runtime / "foreground" / "idle", timeout=0), activity.enter():
                return "admitted"
        except FileLockTimeoutError:
            return "busy"

    with ThreadPoolExecutor(max_workers=1) as executor:

        def observe_replace(source, target):
            if target == checkpoint:
                admission.append(executor.submit(try_foreground).result(timeout=2))
                result = subprocess.run(
                    [sys.executable, "-c", try_consent_write_lock, str(store._path("alice"))],
                    timeout=3,
                    check=False,
                )
                assert result.returncode == 17
            return replace(source, target)

        with monkeypatch.context() as patch:
            patch.setattr("rex.file_transactions.os.replace", observe_replace)
            assert _batch(store, idle=idle) == "complete"
        assert admission == ["busy"]
        assert executor.submit(try_foreground).result(timeout=2) == "admitted"

    assert not idle()
    assert json.loads(checkpoint.read_bytes())["duplicate_links"] == [[0, 1]]
    assert store.set_dreaming_consent("alice", False) is False
    assert _batch(store) == "deferred"
