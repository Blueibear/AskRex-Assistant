"""R3 legacy store migration and R5 truthful uncertain-save reporting."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from rex.suggestions.engine import AcceptanceStatus, SuggestionEngine
from rex.suggestions.migration import migrate_suggestion_stores

KEY = "light.kitchen_ceiling:turn_on"


def _pattern(entity: str = "light.kitchen_ceiling") -> dict[str, Any]:
    return {
        "pattern": "turn on kitchen ceiling around 07:00",
        "frequency": 5,
        "suggested_automation": f"Automate: turn_on {entity} daily at 07:00",
        "entity_id": entity,
        "service": "turn_on",
        "start_hour": 7,
    }


@pytest.fixture()
def layout(tmp_path: Path) -> dict[str, Path]:
    legacy = tmp_path / "data"
    household = legacy / "household"
    legacy.mkdir()
    return {
        "legacy": legacy,
        "dismissed": household / "dismissed_suggestions.json",
        "automations": household / "automations.json",
    }


def _engine(layout: dict[str, Path]) -> SuggestionEngine:
    return SuggestionEngine(
        dismissed_path=layout["dismissed"],
        automations_path=layout["automations"],
        legacy_data_dir=layout["legacy"],
    )


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


# --------------------------------------------------------------------- R3


def test_recent_legacy_dismissal_stays_suppressed_after_migration_and_restart(layout) -> None:
    _write(
        layout["legacy"] / "dismissed_suggestions.json", {"users": {"alice": {KEY: time.time()}}}
    )

    assert _engine(layout).is_dismissed(KEY, "alice")
    restarted = _engine(layout)
    assert restarted.is_dismissed(KEY, "alice")
    assert not restarted.is_dismissed(KEY, "bob")
    assert {r.status for r in restarted.migration_results} <= {"already_migrated", "missing"}


def test_legacy_flat_dismissals_belong_only_to_the_default_user(layout) -> None:
    _write(layout["legacy"] / "dismissed_suggestions.json", {KEY: time.time()})

    engine = _engine(layout)
    assert engine.is_dismissed(KEY, "default")
    assert not engine.is_dismissed(KEY, "alice")


def test_merge_keeps_both_owners_and_the_later_timestamp(layout) -> None:
    old, new = time.time() - 40 * 86400, time.time()
    _write(layout["legacy"] / "dismissed_suggestions.json", {"users": {"alice": {KEY: new}}})
    _write(layout["dismissed"], {"users": {"alice": {KEY: old}, "bob": {"x:y": new}}})

    engine = _engine(layout)
    merged = json.loads(layout["dismissed"].read_text(encoding="utf-8"))["users"]
    assert merged["alice"][KEY] == new
    assert merged["bob"] == {"x:y": new}
    assert engine.is_dismissed(KEY, "alice")


def test_legacy_accepted_records_become_owned_inactive_history(layout) -> None:
    legacy = [
        {"key": KEY, "automation": "Automate: x", "user_id": "alice", "created_at": 1.0},
        {"key": "light.hall:turn_on", "automation": "Automate: y", "created_at": 2.0},
    ]
    _write(layout["legacy"] / "automations.json", legacy)

    _engine(layout)
    saved = json.loads(layout["automations"].read_text(encoding="utf-8"))
    assert len(saved) == 2
    assert all(item["activation"] == "inactive" for item in saved)
    assert all(item["status"] == "legacy_accepted" for item in saved)
    owners = {item["key"]: item.get("user_id") for item in saved}
    assert owners[KEY] == "alice"
    assert owners["light.hall:turn_on"] is None  # never guessed


def test_rerun_is_idempotent_and_preserves_the_original(layout) -> None:
    source = layout["legacy"] / "automations.json"
    _write(source, [{"key": KEY, "user_id": "alice", "created_at": 1.0}])
    original = source.read_bytes()

    first = migrate_suggestion_stores(
        layout["legacy"],
        dismissed_target=layout["dismissed"],
        automations_target=layout["automations"],
    )
    second = migrate_suggestion_stores(
        layout["legacy"],
        dismissed_target=layout["dismissed"],
        automations_target=layout["automations"],
    )

    assert first[1].status == "migrated" and first[1].added == 1
    assert second[1].status == "already_migrated"
    assert source.read_bytes() == original
    assert source.with_name(source.name + ".pre-household-migration.bak").read_bytes() == original
    assert len(json.loads(layout["automations"].read_text(encoding="utf-8"))) == 1


@pytest.mark.parametrize(
    "where, payload",
    [("legacy", "{not json"), ("destination", "{not json"), ("destination", '{"users": 3}')],
)
def test_malformed_stores_are_reported_and_never_overwritten(layout, where, payload) -> None:
    legacy = layout["legacy"] / "dismissed_suggestions.json"
    if where == "legacy":
        legacy.write_text(payload, encoding="utf-8")
    else:
        _write(legacy, {"users": {"alice": {KEY: time.time()}}})
        layout["dismissed"].parent.mkdir(parents=True, exist_ok=True)
        layout["dismissed"].write_text(payload, encoding="utf-8")

    results = migrate_suggestion_stores(
        layout["legacy"],
        dismissed_target=layout["dismissed"],
        automations_target=layout["automations"],
    )

    assert results[0].status == "conflict"
    if where == "destination":
        assert layout["dismissed"].read_text(encoding="utf-8") == payload
    else:
        assert legacy.read_text(encoding="utf-8") == payload


def test_missing_and_empty_legacy_stores(layout) -> None:
    results = migrate_suggestion_stores(
        layout["legacy"],
        dismissed_target=layout["dismissed"],
        automations_target=layout["automations"],
    )
    assert [r.status for r in results] == ["missing", "missing"]
    (layout["legacy"] / "automations.json").write_text("", encoding="utf-8")
    results = migrate_suggestion_stores(
        layout["legacy"],
        dismissed_target=layout["dismissed"],
        automations_target=layout["automations"],
    )
    assert results[1].status in {"migrated", "already_migrated"}


def test_interrupted_destination_write_reports_failure_and_keeps_source(
    layout, monkeypatch
) -> None:
    source = layout["legacy"] / "dismissed_suggestions.json"
    _write(source, {"users": {"alice": {KEY: time.time()}}})

    def broken_replace(src, dst):
        raise OSError("simulated power loss")

    monkeypatch.setattr("rex.suggestions.migration.os.replace", broken_replace)
    results = migrate_suggestion_stores(
        layout["legacy"],
        dismissed_target=layout["dismissed"],
        automations_target=layout["automations"],
    )

    assert results[0].status == "failed"
    assert not layout["dismissed"].exists()
    assert json.loads(source.read_text(encoding="utf-8"))["users"]["alice"]


def test_same_location_is_already_canonical(tmp_path: Path) -> None:
    store = tmp_path / "dismissed_suggestions.json"
    _write(store, {"users": {"alice": {KEY: time.time()}}})
    results = migrate_suggestion_stores(
        tmp_path, dismissed_target=store, automations_target=tmp_path / "automations.json"
    )
    assert results[0].status == "already_canonical"


# --------------------------------------------------------------------- R5


def test_readback_failure_after_commit_is_unconfirmed_and_retry_does_not_duplicate(
    layout, monkeypatch
) -> None:
    engine = _engine(layout)
    engine.get_suggestion([_pattern()], "alice")
    real_read_text = Path.read_text
    target = layout["automations"]
    state = {"fail": True}

    def flaky_read_text(self, *args, **kwargs):
        if state["fail"] and self == target and target.exists():
            state["fail"] = False
            raise OSError("simulated transient read failure")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    # Fail only the post-commit readback: the store does not exist beforehand.
    first = engine.accept_pending("alice")
    monkeypatch.setattr(Path, "read_text", real_read_text)

    assert first.status is AcceptanceStatus.SAVE_UNCONFIRMED
    assert first.draft_id
    assert "nothing was saved" not in first.message.lower()
    assert "not been activated" in first.message
    persisted = json.loads(target.read_text(encoding="utf-8"))
    assert [item["draft_id"] for item in persisted] == [first.draft_id]

    retry = engine.accept_pending("alice")
    assert retry.status is AcceptanceStatus.DRAFT_SAVED
    assert retry.draft_id == first.draft_id
    assert len(json.loads(target.read_text(encoding="utf-8"))) == 1


def test_malformed_readback_is_unconfirmed(layout, monkeypatch) -> None:
    engine = _engine(layout)
    engine.get_suggestion([_pattern()], "alice")
    real_replace = __import__("os").replace

    def replace_then_corrupt(src, dst):
        real_replace(src, dst)
        Path(dst).write_text('{"not": "a list"}', encoding="utf-8")

    monkeypatch.setattr("rex.suggestions.engine.os.replace", replace_then_corrupt)
    outcome = engine.accept_pending("alice")
    assert outcome.status is AcceptanceStatus.SAVE_UNCONFIRMED
    assert outcome.reason == "readback_malformed"


def test_definite_write_failure_says_nothing_saved_and_allows_retry(layout, monkeypatch) -> None:
    engine = _engine(layout)
    engine.get_suggestion([_pattern()], "alice")

    def no_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("rex.suggestions.engine.os.replace", no_replace)
    failed = engine.accept_pending("alice")
    assert failed.status is AcceptanceStatus.FAILED
    assert failed.reason == "write_failed"
    assert not layout["automations"].exists()

    monkeypatch.undo()
    saved = engine.accept_pending("alice")
    assert saved.status is AcceptanceStatus.DRAFT_SAVED
    assert len(json.loads(layout["automations"].read_text(encoding="utf-8"))) == 1


def test_retry_after_restart_with_same_suggestion_reconciles_by_owner(layout) -> None:
    # F5: a real restart loses process memory.  No private state is copied:
    # each engine is fresh and only shares the on-disk stores.
    engine = _engine(layout)
    engine.get_suggestion([_pattern()], "alice")
    first = engine.accept_pending("alice")
    del engine

    restarted = _engine(layout)
    restarted.get_suggestion([_pattern()], "alice")
    second = restarted.accept_pending("alice")
    restarted.get_suggestion([_pattern()], "bob")
    third = restarted.accept_pending("bob")

    assert first.status is second.status is third.status is AcceptanceStatus.DRAFT_SAVED
    assert first.draft_id == second.draft_id
    assert third.draft_id != first.draft_id  # another owner never reuses alice's draft
    owners = [item["user_id"] for item in json.loads(layout["automations"].read_text("utf-8"))]
    assert sorted(owners) == ["alice", "bob"]


def test_concurrent_acceptance_keeps_every_owner_draft(layout) -> None:
    users = [f"user{index}" for index in range(8)]
    engines = []
    for user in users:
        engine = _engine(layout)
        engine.get_suggestion([_pattern(f"light.room_{user}")], user)
        engines.append(engine)
    barrier = threading.Barrier(len(users))
    statuses: list[AcceptanceStatus] = []

    def run(engine, user):
        barrier.wait()
        statuses.append(engine.accept_pending(user).status)

    threads = [threading.Thread(target=run, args=pair) for pair in zip(engines, users, strict=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert set(statuses) == {AcceptanceStatus.DRAFT_SAVED}
    saved = json.loads(layout["automations"].read_text(encoding="utf-8"))
    assert sorted(item["user_id"] for item in saved) == sorted(users)


def test_acceptance_never_schedules_a_job(layout, tmp_path) -> None:
    from rex.scheduler import Scheduler

    engine = _engine(layout)
    engine.get_suggestion([_pattern()], "alice")
    assert engine.accept_pending("alice").activation == "inactive"
    assert Scheduler(jobs_file=tmp_path / "jobs.json").list_jobs() == []
