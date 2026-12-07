"""PRX-01: accepting a suggestion is truthful about what was created."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from rex.suggestions.engine import AcceptanceStatus, SuggestionEngine

_FORBIDDEN_SUCCESS = ("set that up", "set up for you", "i've set", "is now active", "is running")


def _pattern(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "pattern": "turn on kitchen ceiling around 07:00",
        "frequency": 5,
        "suggested_automation": "Automate: turn_on light.kitchen_ceiling daily at 07:00",
        "entity_id": "light.kitchen_ceiling",
        "service": "turn_on",
        "start_hour": 7,
    }
    values.update(overrides)
    return values


def _engine(tmp_path: Path, automations: Path | None = None) -> SuggestionEngine:
    return SuggestionEngine(
        dismissed_path=tmp_path / "dismissed.json",
        automations_path=automations or tmp_path / "automations.json",
    )


def _assert_no_false_success(message: str) -> None:
    lowered = message.lower()
    for phrase in _FORBIDDEN_SUCCESS:
        assert phrase not in lowered, phrase


def test_accepting_saves_an_inactive_owner_scoped_draft_with_structured_status(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern()], "alice")

    outcome = engine.accept_pending("alice")

    assert outcome.status is AcceptanceStatus.DRAFT_SAVED
    assert outcome.owner_user_id == "alice"
    assert outcome.draft_id and outcome.draft_id.startswith("draft-")
    assert outcome.activation == "inactive"
    assert outcome.approval == "required_before_activation"
    assert outcome.verifier == "home_assistant_state_readback"
    assert outcome.trigger == {"type": "daily_time", "hour": 7, "minute": 0, "timezone": None}
    assert outcome.action == {
        "domain": "light",
        "service": "turn_on",
        "entity_id": "light.kitchen_ceiling",
    }
    assert "draft" in outcome.message.lower() and "not running" in outcome.message.lower()
    _assert_no_false_success(outcome.message)

    saved = json.loads((tmp_path / "automations.json").read_text(encoding="utf-8"))
    assert len(saved) == 1
    assert saved[0]["draft_id"] == outcome.draft_id
    assert saved[0]["user_id"] == "alice"
    assert saved[0]["status"] == "draft"
    assert saved[0]["activation"] == "inactive"
    # Legacy fields remain for existing readers.
    assert saved[0]["key"] == "light.kitchen_ceiling:turn_on"


def test_write_failure_reports_failed_and_never_claims_success(tmp_path: Path) -> None:
    blocked = tmp_path / "automations.json"
    blocked.mkdir()  # A directory cannot be replaced by the draft file.
    engine = _engine(tmp_path, automations=blocked)
    engine.get_suggestion([_pattern()], "alice")

    outcome = engine.accept_pending("alice")

    assert outcome.status is AcceptanceStatus.FAILED
    assert outcome.reason in {"store_unreadable", "write_failed"}
    assert outcome.draft_id is None
    assert "couldn't save" in outcome.message.lower()
    _assert_no_false_success(outcome.message)
    # The suggestion stays pending so the owner can retry without a duplicate.
    assert engine.has_pending("alice")


def test_corrupt_store_is_not_overwritten(tmp_path: Path) -> None:
    store = tmp_path / "automations.json"
    store.write_text("{not json", encoding="utf-8")
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern()], "alice")

    outcome = engine.accept_pending("alice")

    assert outcome.status is AcceptanceStatus.FAILED
    assert outcome.reason == "store_unreadable"
    assert store.read_text(encoding="utf-8") == "{not json"
    _assert_no_false_success(outcome.message)


def test_non_list_store_is_not_overwritten(tmp_path: Path) -> None:
    store = tmp_path / "automations.json"
    store.write_text('{"users": {}}', encoding="utf-8")
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern()], "alice")

    outcome = engine.accept_pending("alice")

    assert outcome.status is AcceptanceStatus.FAILED
    assert json.loads(store.read_text(encoding="utf-8")) == {"users": {}}


def test_readback_mismatch_reports_unconfirmed_not_unsaved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern()], "alice")
    real_replace = __import__("os").replace

    def lossy_replace(src: str, dst: str) -> None:
        real_replace(src, dst)
        Path(dst).write_text("[]", encoding="utf-8")  # the write did not persist

    monkeypatch.setattr("rex.suggestions.engine.os.replace", lossy_replace)
    outcome = engine.accept_pending("alice")

    # R5: the replace committed, so the result is unconfirmed, never "unsaved".
    assert outcome.status is AcceptanceStatus.SAVE_UNCONFIRMED
    assert outcome.reason == "readback_mismatch"
    assert outcome.draft_id
    assert "nothing was saved" not in outcome.message.lower()
    _assert_no_false_success(outcome.message)


@pytest.mark.parametrize(
    "overrides",
    [
        {"start_hour": 24},
        {"start_hour": -1},
        {"start_hour": True},
        {"entity_id": "../../etc", "suggested_automation": ""},
        {"service": "turn on; rm", "suggested_automation": ""},
        {"entity_id": "", "service": "", "start_hour": None, "suggested_automation": "garbage"},
    ],
)
def test_invalid_schedule_fails_closed_without_writing(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern(**overrides)], "alice")

    outcome = engine.accept_pending("alice")

    assert outcome.status is AcceptanceStatus.FAILED
    assert outcome.reason == "invalid_schedule"
    assert not (tmp_path / "automations.json").exists()
    _assert_no_false_success(outcome.message)


def test_another_user_cannot_accept_and_unknown_identity_is_no_pending(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern()], "alice")

    assert engine.accept_pending("bob").status is AcceptanceStatus.NO_PENDING
    assert engine.accept_pending(None).status is AcceptanceStatus.NO_PENDING
    assert engine.accept_pending("../alice").status is AcceptanceStatus.NO_PENDING
    assert engine.has_pending("alice")
    assert not (tmp_path / "automations.json").exists()


def test_drafts_survive_restart_and_no_executable_job_is_created(tmp_path: Path) -> None:
    from rex.scheduler import Scheduler

    first = _engine(tmp_path)
    first.get_suggestion([_pattern()], "alice")
    draft_id = first.accept_pending("alice").draft_id

    second = _engine(tmp_path)
    second.get_suggestion([_pattern(entity_id="light.bedroom")], "bob")
    second.accept_pending("bob")

    saved = json.loads((tmp_path / "automations.json").read_text(encoding="utf-8"))
    assert [entry["user_id"] for entry in saved] == ["alice", "bob"]
    assert saved[0]["draft_id"] == draft_id
    assert all(entry["activation"] == "inactive" for entry in saved)

    # Acceptance does not touch the executable scheduler.
    scheduler = Scheduler(jobs_file=tmp_path / "jobs.json")
    assert scheduler.list_jobs() == []


def test_legacy_handle_yes_returns_the_same_truthful_text(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern()], "alice")
    reply = engine.handle_yes("alice")
    assert "draft" in reply.lower()
    _assert_no_false_success(reply)


def test_default_store_resolves_through_runtime_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    household = tmp_path / "household"
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(household))
    monkeypatch.chdir(tmp_path)
    engine = SuggestionEngine()
    engine.get_suggestion([_pattern()], "alice")

    outcome = engine.accept_pending("alice")

    assert outcome.status is AcceptanceStatus.DRAFT_SAVED
    assert (household / "automations.json").exists()
    assert not (tmp_path / "data" / "automations.json").exists()


def test_concurrent_acceptances_do_not_lose_drafts(tmp_path: Path) -> None:
    import threading

    users = [f"user{index}" for index in range(12)]
    engines = []
    for user in users:
        engine = _engine(tmp_path)
        engine.get_suggestion([_pattern(entity_id=f"light.room_{user}")], user)
        engines.append(engine)
    barrier = threading.Barrier(len(users))
    outcomes: dict[str, AcceptanceStatus] = {}

    def accept(engine: SuggestionEngine, user: str) -> None:
        barrier.wait()
        outcomes[user] = engine.accept_pending(user).status

    threads = [
        threading.Thread(target=accept, args=(engine, user))
        for engine, user in zip(engines, users, strict=True)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert set(outcomes.values()) == {AcceptanceStatus.DRAFT_SAVED}
    saved = json.loads((tmp_path / "automations.json").read_text(encoding="utf-8"))
    assert sorted(entry["user_id"] for entry in saved) == sorted(users)


def test_empty_store_file_is_treated_as_empty(tmp_path: Path) -> None:
    (tmp_path / "automations.json").write_text("", encoding="utf-8")
    engine = _engine(tmp_path)
    engine.get_suggestion([_pattern()], "alice")

    outcome = engine.accept_pending("alice")

    assert outcome.status is AcceptanceStatus.DRAFT_SAVED
