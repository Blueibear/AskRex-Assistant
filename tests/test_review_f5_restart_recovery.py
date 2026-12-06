"""F5: an unconfirmed draft save is reconciled after a real restart.

Every "restart" here builds a new engine from disk only: no ``_pending`` or
other in-memory object from the old engine is copied or reused.  All data is
synthetic and lives under ``tmp_path``.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from rex.suggestions.engine import AcceptanceStatus, SuggestionEngine


def _pattern(entity: str = "light.kitchen", hour: int = 7) -> dict:
    return {
        "pattern": f"turn on {entity} at {hour:02d}:00",
        "frequency": 5,
        "suggested_automation": f"Automate: turn_on {entity} daily at {hour:02d}:00",
        "entity_id": entity,
        "service": "turn_on",
        "start_hour": hour,
    }


@pytest.fixture()
def paths(tmp_path):
    return {"dismissed": tmp_path / "dismissed.json", "store": tmp_path / "automations.json"}


def _engine(paths) -> SuggestionEngine:
    return SuggestionEngine(dismissed_path=paths["dismissed"], automations_path=paths["store"])


def _drafts(paths) -> list[dict]:
    return json.loads(paths["store"].read_text(encoding="utf-8"))


def _accept_with_readback_failure(engine: SuggestionEngine, store: Path, user: str):
    real_read = Path.read_text
    state = {"failed": False}

    def flaky(path, *args, **kwargs):
        if path == store and store.exists() and not state["failed"]:
            state["failed"] = True
            raise OSError("synthetic readback failure")
        return real_read(path, *args, **kwargs)

    with patch.object(Path, "read_text", flaky):
        return engine.accept_pending(user)


def test_bare_yes_after_restart_reconciles_the_committed_draft(paths) -> None:
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    first = _accept_with_readback_failure(original, paths["store"], "alice")
    assert first.status is AcceptanceStatus.SAVE_UNCONFIRMED
    assert first.activation == "inactive"
    del original

    restarted = _engine(paths)
    assert not restarted._pending  # nothing was carried over in memory
    retry = restarted.accept_pending("alice")
    assert retry.status is AcceptanceStatus.DRAFT_SAVED
    assert retry.draft_id == first.draft_id
    assert retry.activation == "inactive"
    drafts = _drafts(paths)
    assert len(drafts) == 1
    assert drafts[0]["user_id"] == "alice" and drafts[0]["activation"] == "inactive"
    # The journal entry is consumed: a second yes has nothing pending.
    assert _engine(paths).accept_pending("alice").status is AcceptanceStatus.NO_PENDING


def test_regenerated_suggestion_after_restart_does_not_duplicate(paths) -> None:
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    first = _accept_with_readback_failure(original, paths["store"], "alice")
    del original

    restarted = _engine(paths)
    restarted.get_suggestion([_pattern()], "alice")
    again = restarted.accept_pending("alice")
    assert again.status is AcceptanceStatus.DRAFT_SAVED
    assert again.draft_id == first.draft_id
    assert len(_drafts(paths)) == 1


def test_a_different_suggestion_is_a_new_draft(paths) -> None:
    engine = _engine(paths)
    engine.get_suggestion([_pattern()], "alice")
    first = engine.accept_pending("alice")
    restarted = _engine(paths)
    restarted.get_suggestion([_pattern(hour=8)], "alice")
    second = restarted.accept_pending("alice")
    assert first.draft_id != second.draft_id
    assert len(_drafts(paths)) == 2


def test_recovery_is_owner_scoped(paths) -> None:
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    _accept_with_readback_failure(original, paths["store"], "alice")
    restarted = _engine(paths)
    assert restarted.accept_pending("bob").status is AcceptanceStatus.NO_PENDING
    assert restarted.accept_pending("../alice").status is AcceptanceStatus.NO_PENDING
    assert restarted.accept_pending("alice").status is AcceptanceStatus.DRAFT_SAVED


def test_uncommitted_draft_is_written_on_retry_with_the_same_identity(paths, monkeypatch) -> None:
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    real_replace = __import__("os").replace

    def replace_then_remove(src, dst):
        # Commit, then lose the file, so readback fails and nothing remains.
        real_replace(src, dst)
        if Path(dst) == paths["store"]:
            Path(dst).unlink()

    monkeypatch.setattr("rex.suggestions.engine.os.replace", replace_then_remove)
    first = original.accept_pending("alice")
    assert first.status is AcceptanceStatus.SAVE_UNCONFIRMED
    monkeypatch.undo()
    del original

    retry = _engine(paths).accept_pending("alice")
    assert retry.status is AcceptanceStatus.DRAFT_SAVED
    assert retry.draft_id == first.draft_id
    assert len(_drafts(paths)) == 1


def test_stale_journal_entries_are_not_revived(paths) -> None:
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    _accept_with_readback_failure(original, paths["store"], "alice")
    journal = paths["store"].with_name("automations.unconfirmed.json")
    data = json.loads(journal.read_text(encoding="utf-8"))
    data["users"]["alice"]["recorded_at"] = time.time() - 3 * 24 * 60 * 60
    journal.write_text(json.dumps(data), encoding="utf-8")
    assert _engine(paths).accept_pending("alice").status is AcceptanceStatus.NO_PENDING


def test_tampered_journal_cannot_activate_or_reassign_a_draft(paths) -> None:
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    _accept_with_readback_failure(original, paths["store"], "alice")
    journal = paths["store"].with_name("automations.unconfirmed.json")
    data = json.loads(journal.read_text(encoding="utf-8"))
    data["users"]["alice"]["draft"]["activation"] = "active"
    journal.write_text(json.dumps(data), encoding="utf-8")
    assert _engine(paths).accept_pending("alice").status is AcceptanceStatus.NO_PENDING
    data["users"]["alice"]["draft"]["activation"] = "inactive"
    data["users"]["alice"]["draft"]["user_id"] = "bob"
    journal.write_text(json.dumps(data), encoding="utf-8")
    assert _engine(paths).accept_pending("alice").status is AcceptanceStatus.NO_PENDING


def test_concurrent_retries_after_restart_keep_one_draft(paths) -> None:
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    first = _accept_with_readback_failure(original, paths["store"], "alice")
    del original
    engines = [_engine(paths) for _ in range(6)]
    barrier = threading.Barrier(len(engines))
    results = []

    def run(engine):
        barrier.wait()
        results.append(engine.accept_pending("alice"))

    threads = [threading.Thread(target=run, args=(engine,)) for engine in engines]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    saved = [r for r in results if r.status is AcceptanceStatus.DRAFT_SAVED]
    assert saved and all(r.draft_id == first.draft_id for r in saved)
    assert all(
        r.status in {AcceptanceStatus.DRAFT_SAVED, AcceptanceStatus.NO_PENDING} for r in results
    )
    assert len(_drafts(paths)) == 1
    assert all(d["activation"] == "inactive" for d in _drafts(paths))


def test_unreadable_journal_is_never_overwritten(paths) -> None:
    journal = paths["store"].with_name("automations.unconfirmed.json")
    journal.write_text("not json", encoding="utf-8")
    original = _engine(paths)
    original.get_suggestion([_pattern()], "alice")
    outcome = _accept_with_readback_failure(original, paths["store"], "alice")
    assert outcome.status is AcceptanceStatus.SAVE_UNCONFIRMED
    assert journal.read_text(encoding="utf-8") == "not json"
    # The deterministic identity still prevents a duplicate on regeneration.
    restarted = _engine(paths)
    restarted.get_suggestion([_pattern()], "alice")
    assert restarted.accept_pending("alice").draft_id == outcome.draft_id
    assert len(_drafts(paths)) == 1
