"""Tests for US-036: Surface proactive suggestions to the user.

Covers:
- At most one suggestion per user per session
- Spoken text format
- Accept flow (yes → automation saved, tagged with the accepting user)
- Dismiss flow (no thanks → dismissal recorded per user, not re-suggested for 30 days)
- Already-dismissed pattern is skipped
- Legacy flat dismissed-file format is attributed to the "default" user
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from rex.file_transactions import file_transaction
from rex.suggestions.engine import SuggestionEngine, _build_spoken_text, _pattern_key
from rex.suggestions.pattern_detector import PatternEntry, detect_patterns

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_pattern(
    entity_id: str = "light.kitchen_ceiling",
    service: str = "turn_on",
    start_hour: int = 7,
    frequency: int = 5,
) -> dict[str, Any]:
    """Build a minimal pattern dict matching detect_patterns() output."""
    return {
        "pattern": f"{service.replace('_', ' ')} {entity_id.split('.')[-1].replace('_', ' ')} around {start_hour:02d}:00",
        "frequency": frequency,
        "suggested_automation": f"Automate: {service} {entity_id} daily at {start_hour:02d}:00",
        "entity_id": entity_id,
        "service": service,
        "start_hour": start_hour,
    }


def _make_engine(tmp_path: Path) -> SuggestionEngine:
    return SuggestionEngine(
        dismissed_path=tmp_path / "dismissed.json",
        automations_path=tmp_path / "automations.json",
    )


# ---------------------------------------------------------------------------
# _build_spoken_text
# ---------------------------------------------------------------------------


class TestBuildSpokenText:
    def test_7am_format(self) -> None:
        pattern = _make_pattern(
            entity_id="light.kitchen_ceiling",
            service="turn_on",
            start_hour=7,
        )
        text = _build_spoken_text(pattern)
        assert "turn on" in text
        assert "kitchen ceiling" in text
        assert "7am" in text
        assert "Want me to automate that?" in text

    def test_pm_format(self) -> None:
        pattern = _make_pattern(start_hour=14)
        text = _build_spoken_text(pattern)
        assert "2pm" in text

    def test_noon(self) -> None:
        pattern = _make_pattern(start_hour=12)
        text = _build_spoken_text(pattern)
        assert "noon" in text

    def test_midnight(self) -> None:
        pattern = _make_pattern(start_hour=0)
        text = _build_spoken_text(pattern)
        assert "midnight" in text


# ---------------------------------------------------------------------------
# _pattern_key
# ---------------------------------------------------------------------------


class TestPatternKey:
    def test_uses_entity_and_service(self) -> None:
        pattern = _make_pattern(entity_id="light.kitchen", service="turn_on")
        key = _pattern_key(pattern)
        assert key == "light.kitchen:turn_on"

    def test_fallback_to_automation_string(self) -> None:
        # Pattern dict without direct entity_id / service fields
        pattern = {
            "pattern": "whatever",
            "frequency": 3,
            "suggested_automation": "Automate: turn_off light.bedroom_lamp daily at 22:00",
        }
        key = _pattern_key(pattern)
        assert "light.bedroom_lamp" in key
        assert "turn_off" in key


# ---------------------------------------------------------------------------
# SuggestionEngine.get_suggestion
# ---------------------------------------------------------------------------


class TestGetSuggestion:
    def test_returns_key_and_spoken_text(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        patterns = [_make_pattern()]
        result = engine.get_suggestion(patterns, "alice")
        assert result is not None
        key, spoken = result
        assert "light.kitchen_ceiling" in key
        assert "turn on" in spoken
        assert "Want me to automate that?" in spoken

    def test_at_most_one_suggestion_per_session(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        patterns = [_make_pattern(), _make_pattern(entity_id="light.bedroom")]
        engine.get_suggestion(patterns, "alice")
        # Second call in the same session must return None for the same user
        result2 = engine.get_suggestion(patterns, "alice")
        assert result2 is None

    def test_empty_patterns_returns_none(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        assert engine.get_suggestion([], "alice") is None

    def test_sets_has_pending(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        assert not engine.has_pending("alice")
        engine.get_suggestion([_make_pattern()], "alice")
        assert engine.has_pending("alice")

    def test_missing_user_returns_none(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        assert engine.get_suggestion([_make_pattern()], None) is None
        assert engine.get_suggestion([_make_pattern()], "") is None

    def test_invalid_user_returns_none(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        assert engine.get_suggestion([_make_pattern()], "../evil") is None
        assert not engine.has_pending("../evil")


def test_suggestion_diagnostics_omit_private_values(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="rex.suggestions.engine")
    engine = _make_engine(tmp_path)
    owner = "synthetic-private-owner"
    malformed = "../synthetic-invalid-owner"
    target = "light.synthetic_private_target"
    storage_detail = "synthetic-private-storage-error"
    pattern = _make_pattern(entity_id=target)

    assert engine.get_suggestion([pattern], malformed) is None
    assert engine.get_suggestion([pattern], owner) is not None
    assert "draft" in engine.handle_yes(owner).lower()
    engine.reset_session(owner)
    assert engine.get_suggestion([pattern], owner) is not None
    assert "won't suggest" in engine.handle_dismiss(owner)

    engine.reset_session(owner)
    different_pattern = _make_pattern(entity_id="light.other_fixture")
    assert engine.get_suggestion([different_pattern], owner) is not None
    dismissed_path = tmp_path / "dismissed.json"
    before = dismissed_path.read_bytes()

    def fail_replace(_source, _target):
        raise OSError(storage_detail)

    monkeypatch.setattr("rex.file_transactions.os.replace", fail_replace)
    result = engine.handle_dismiss(owner)
    for value in (owner, malformed, target, storage_detail):
        assert value not in caplog.text
    assert "Could not save dismissed suggestions: OSError" in caplog.text
    assert "couldn't confirm" in result
    assert dismissed_path.read_bytes() == before


# ---------------------------------------------------------------------------
# Accept flow
# ---------------------------------------------------------------------------


class TestAcceptFlow:
    def test_yes_saves_automation(self, tmp_path: Path) -> None:
        automations_path = tmp_path / "automations.json"
        engine = _make_engine(tmp_path)
        patterns = [_make_pattern()]
        engine.get_suggestion(patterns, "alice")

        reply = engine.handle_yes("alice")

        assert "draft" in reply.lower() and "not running" in reply.lower()
        assert "set that up" not in reply.lower()
        assert automations_path.exists()
        saved = json.loads(automations_path.read_text())
        assert len(saved) == 1
        assert "light.kitchen_ceiling" in saved[0]["key"]
        assert saved[0]["user_id"] == "alice"

    def test_yes_clears_pending(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        engine.get_suggestion([_make_pattern()], "alice")
        engine.handle_yes("alice")
        assert not engine.has_pending("alice")

    def test_is_accept_recognises_yes(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        assert engine.is_accept("yes")
        assert engine.is_accept("Yeah")
        assert engine.is_accept("Sure")
        assert not engine.is_accept("no thanks")


# ---------------------------------------------------------------------------
# Dismiss flow
# ---------------------------------------------------------------------------


class TestDismissFlow:
    @pytest.mark.parametrize("malformed", [b'{"users": {"bob": "invalid"}}', b"null"])
    def test_dismiss_preserves_unreadable_store(self, tmp_path: Path, malformed: bytes) -> None:
        engine = _make_engine(tmp_path)
        assert engine.get_suggestion([_make_pattern()], "alice")
        path = tmp_path / "dismissed.json"
        path.write_bytes(malformed)

        assert "couldn't confirm" in engine.handle_dismiss("alice")
        assert path.read_bytes() == malformed

    def test_dismiss_respects_another_process_holding_the_store(self, tmp_path: Path) -> None:
        path = tmp_path / "dismissed.json"
        existing = json.dumps({"users": {"bob": {"persisted": time.time()}}})
        path.write_text(existing, encoding="utf-8")
        child = """
from functools import partial
from pathlib import Path
import sys
from rex.file_transactions import file_transaction
from rex.suggestions import engine as suggestions

path = Path(sys.argv[1])
suggestions.file_transaction = partial(file_transaction, timeout=0.1)
engine = suggestions.SuggestionEngine(dismissed_path=path, automations_path=path.with_suffix(".drafts"))
assert engine.get_suggestion([{
    "entity_id": "light.kitchen", "service": "turn_on", "start_hour": 7,
    "frequency": 5, "pattern": "fixture", "suggested_automation": "fixture",
}], "alice")
print(engine.handle_dismiss("alice"))
"""
        with file_transaction(path):
            result = subprocess.run(
                [sys.executable, "-c", child, str(path)],
                capture_output=True,
                text=True,
                timeout=20,
                check=True,
            )
        assert "couldn't confirm" in result.stdout
        assert path.read_text(encoding="utf-8") == existing

    def test_dismiss_records_to_disk(self, tmp_path: Path) -> None:
        dismissed_path = tmp_path / "dismissed.json"
        engine = _make_engine(tmp_path)
        patterns = [_make_pattern()]
        engine.get_suggestion(patterns, "alice")

        reply = engine.handle_dismiss("alice")

        assert "won't suggest" in reply.lower() or "got it" in reply.lower()
        assert dismissed_path.exists()
        data = json.loads(dismissed_path.read_text())
        assert any("light.kitchen_ceiling" in k for k in data["users"]["alice"])

    def test_dismissed_pattern_not_re_suggested(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        patterns = [_make_pattern()]
        engine.get_suggestion(patterns, "alice")
        engine.handle_dismiss("alice")

        # New session (reset the per-user session flag)
        engine.reset_session("alice")
        result = engine.get_suggestion(patterns, "alice")
        assert result is None

    def test_dismissed_pattern_re_suggested_after_window(self, tmp_path: Path) -> None:
        dismissed_path = tmp_path / "dismissed.json"
        engine = _make_engine(tmp_path)
        pattern = _make_pattern()
        key = _pattern_key(pattern)

        # Write a dismissal timestamp 31 days in the past
        old_ts = time.time() - (31 * 86400)
        dismissed_path.parent.mkdir(parents=True, exist_ok=True)
        dismissed_path.write_text(json.dumps({"users": {"alice": {key: old_ts}}}))

        result = engine.get_suggestion([pattern], "alice")
        assert result is not None

    def test_legacy_flat_dismissed_file_maps_to_default_user(self, tmp_path: Path) -> None:
        """Pre-per-user flat files belong to "default", not to everyone."""
        dismissed_path = tmp_path / "dismissed.json"
        engine = _make_engine(tmp_path)
        pattern = _make_pattern()
        key = _pattern_key(pattern)

        dismissed_path.parent.mkdir(parents=True, exist_ok=True)
        dismissed_path.write_text(json.dumps({key: time.time()}))

        # The legacy dismissal suppresses the suggestion for "default" ...
        assert engine.get_suggestion([pattern], "default") is None
        # ... but not for other users
        assert engine.get_suggestion([pattern], "alice") is not None

    def test_is_dismiss_recognises_no_thanks(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        assert engine.is_dismiss("no thanks")
        assert engine.is_dismiss("No Thanks")
        assert engine.is_dismiss("nope")
        assert engine.is_dismiss("not now")
        assert not engine.is_dismiss("yes")

    def test_dismiss_clears_pending(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        engine.get_suggestion([_make_pattern()], "alice")
        engine.handle_dismiss("alice")
        assert not engine.has_pending("alice")


# ---------------------------------------------------------------------------
# Integration with detect_patterns
# ---------------------------------------------------------------------------


class TestPatternDetectorIntegration:
    def test_detect_patterns_returns_new_fields(self) -> None:
        """detect_patterns result dicts must include entity_id, service, start_hour."""
        from datetime import date

        # Use local midnight so datetime.fromtimestamp() yields consistent hours
        midnight = time.mktime(date.today().timetuple())
        entries = [
            PatternEntry(
                entity_id="light.kitchen_ceiling",
                service="turn_on",
                timestamp=midnight + 7 * 3600 + i * 86400,
            )
            for i in range(3)
        ]
        patterns = detect_patterns(entries, min_occurrences=3, time_window_hours=2.0)
        assert len(patterns) >= 1
        p = patterns[0]
        assert p["entity_id"] == "light.kitchen_ceiling"
        assert p["service"] == "turn_on"
        assert "start_hour" in p

    def test_engine_suggest_from_detected_patterns(self, tmp_path: Path) -> None:
        from datetime import date

        # Use local midnight so datetime.fromtimestamp() yields the expected hour
        midnight = time.mktime(date.today().timetuple())
        entries = [
            PatternEntry(
                entity_id="light.kitchen_ceiling",
                service="turn_on",
                timestamp=midnight + 7 * 3600 + i * 86400,
            )
            for i in range(3)
        ]
        patterns = detect_patterns(entries, min_occurrences=3, time_window_hours=1.0)
        engine = _make_engine(tmp_path)
        result = engine.get_suggestion(patterns, "alice")
        assert result is not None
        _, spoken = result
        assert "kitchen ceiling" in spoken
        assert "7am" in spoken


# ---------------------------------------------------------------------------
# Contextual proactive candidates (US-123)
# ---------------------------------------------------------------------------


def _make_contextual_candidate(user_id: str = "alice"):
    from rex.proactivity.models import ProactiveCandidate

    return ProactiveCandidate(
        key="commute:weather-delay",
        user_id=user_id,
        spoken_text="Traffic and storms could slow you down. Leaving 20 minutes early would help.",
        source_ids=("integration:calendar", "integration:traffic", "integration:weather"),
        freshness_seconds=60.0,
        confidence=0.9,
        benefit=0.9,
        urgency=0.85,
        suggested_action="show_route",
    )


def test_contextual_suggestion_reuses_session_and_pending_state(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()

    result = engine.get_contextual_suggestion(
        [candidate], user_id="alice", still_authorized=lambda _: True
    )

    assert result == (candidate.key, candidate.spoken_text)
    assert not engine.has_pending("alice")
    assert engine.handle_yes("alice") == "No pending suggestion to accept."
    assert engine.handle_dismiss("alice") == "No pending suggestion."
    assert engine.take_contextual_text("alice") == candidate.spoken_text
    assert engine.has_pending("alice")
    assert (
        engine.get_contextual_suggestion(
            [candidate], user_id="alice", still_authorized=lambda _: True
        )
        is None
    )


def test_contextual_suggestion_rejects_foreign_candidate(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)

    assert (
        engine.get_contextual_suggestion(
            [_make_contextual_candidate(user_id="bob")],
            user_id="alice",
            still_authorized=lambda _: True,
        )
        is None
    )


@pytest.mark.parametrize("expire_during_source_check", [False, True])
def test_pending_contextual_advice_expires_before_reserving_an_interruption(
    tmp_path: Path, expire_during_source_check: bool
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = _make_engine(tmp_path)
    now = datetime.now(UTC)
    deadline = now + timedelta(seconds=1)
    candidate = replace(_make_contextual_candidate(), expires_at=deadline)
    presenting = False

    def read_source(_candidate) -> bool:
        nonlocal now
        if presenting and expire_during_source_check:
            now = deadline
        return True

    assert engine.get_contextual_suggestion(
        [candidate], user_id="alice", still_authorized=read_source, current_time=lambda: now
    )
    presenting = True
    if not expire_during_source_check:
        now = deadline
    assert engine.take_contextual_text("alice") is None
    assert engine.pending_contextual_text("alice") is None
    assert engine._contextual_slot("alice", key=candidate.interruption_key, for_review=True)


def test_pending_contextual_advice_honors_dismissal_before_source_read(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    writer = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    checked = []

    def guard(advice) -> bool:
        checked.append(advice)
        return True

    assert engine.get_contextual_suggestion([candidate], user_id="alice", still_authorized=guard)
    checked.clear()
    assert writer._save_dismissed("alice", candidate.key)
    assert engine.take_contextual_text("alice") is None
    assert checked == []
    assert engine.can_offer_contextual_suggestion("bob")


def test_pending_contextual_advice_honors_dismissal_during_source_read(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    writer = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    presenting = False

    def guard(advice) -> bool:
        if presenting:
            assert writer._save_dismissed("alice", advice.key)
        return True

    assert engine.get_contextual_suggestion([candidate], user_id="alice", still_authorized=guard)
    presenting = True
    assert engine.take_contextual_text("alice") is None
    assert not engine.has_pending("alice")
    assert engine._contextual_slot("alice", key=candidate.interruption_key, for_review=True)


def test_contextual_ranking_skips_expired_highest_ranked_duplicate(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 11, 27, tzinfo=UTC)
    engine = _make_engine(tmp_path)
    current = replace(_make_contextual_candidate(), expires_at=now + timedelta(minutes=1))
    expired = replace(current, benefit=1, expires_at=now, spoken_text="Expired advice")
    checked = []

    def guard(candidate) -> bool:
        checked.append(candidate)
        return True

    assert engine.get_contextual_suggestion(
        [current, expired], user_id="alice", still_authorized=guard, current_time=lambda: now
    ) == (current.key, current.spoken_text)
    assert checked == [current, current]


def test_contextual_ranking_keeps_deferred_advice_if_preferred_item_expires(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 11, 27, tzinfo=UTC)
    engine = _make_engine(tmp_path)
    preferred_deadline = now + timedelta(seconds=1)
    preferred = replace(_make_contextual_candidate(), expires_at=preferred_deadline)
    deferred = replace(
        preferred, occurrence="other", benefit=0.6, expires_at=now + timedelta(minutes=1)
    )
    checked = []

    def guard(candidate) -> bool:
        nonlocal now
        checked.append(candidate)
        if candidate is deferred and now < preferred_deadline:
            now = preferred_deadline
        return candidate.expires_at is not None and now < candidate.expires_at

    assert (
        engine.get_contextual_suggestion(
            [preferred, deferred], user_id="alice", still_authorized=guard, current_time=lambda: now
        )
        is None
    )
    assert checked == [preferred, deferred]
    assert engine.pending_contextual_text("alice") is None
    assert engine.review_deferred_contextual("alice") == (deferred.spoken_text,)


def test_deferred_review_withholds_a_batch_replaced_during_authorization(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    deadline = datetime.now(UTC) + timedelta(minutes=10)
    previous = replace(candidate, occurrence="previous", benefit=0.3, expires_at=deadline)
    replacement = replace(previous, occurrence="replacement", spoken_text="New advice")
    replace_batch = False

    def guard(_candidate) -> bool:
        if replace_batch:
            engine.reset_session("alice")
            engine.get_contextual_suggestion(
                [candidate, replacement], user_id="alice", still_authorized=lambda _: True
            )
        return True

    engine.get_contextual_suggestion([candidate, previous], user_id="alice", still_authorized=guard)
    assert engine.review_deferred_contextual("alice") == (previous.spoken_text,)

    replace_batch = True
    assert engine.review_deferred_contextual("alice") == ()
    assert engine.review_deferred_contextual("alice") == (replacement.spoken_text,)


def test_deferred_review_omits_advice_that_expires_during_another_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    import rex.suggestions.engine as engine_module

    now = datetime.now(UTC)
    clock = now

    class ReviewClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(engine_module, "datetime", ReviewClock)
    engine = _make_engine(tmp_path)
    interrupt = _make_contextual_candidate()
    deferred = replace(interrupt, occurrence="earlier", expires_at=now + timedelta(seconds=1))
    calendar = replace(
        deferred,
        key="calendar:overlap",
        spoken_text="Two upcoming events overlap.",
        benefit=0.7,
        expires_at=now + timedelta(minutes=5),
    )

    def check_turn(candidate) -> bool:
        return candidate.expires_at is None or clock < candidate.expires_at

    engine.get_contextual_suggestion(
        [interrupt, deferred], user_id="alice", still_authorized=check_turn
    )

    def check_calendar(_candidate) -> bool:
        nonlocal clock
        if reviewing:
            clock = now + timedelta(seconds=1)
        return True

    reviewing = False
    engine.update_calendar_review("alice", calendar, still_authorized=check_calendar)
    assert engine.review_deferred_contextual("alice") == (
        deferred.spoken_text,
        calendar.spoken_text,
    )
    reviewing = True
    assert engine.review_deferred_contextual("alice") == (calendar.spoken_text,)


@pytest.mark.parametrize("expires_before_review", [False, True])
def test_deferred_review_skips_source_checks_for_expired_advice(
    tmp_path: Path, expires_before_review: bool
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = _make_engine(tmp_path)
    clock = datetime.now(UTC)
    deadline = clock + timedelta(seconds=1)
    interrupt = _make_contextual_candidate()
    held = replace(interrupt, occurrence="expires", benefit=0.4, expires_at=deadline)
    reads: list[str] = []

    def check_source(_candidate) -> bool:
        reads.append("source")
        return True

    engine.get_contextual_suggestion(
        [interrupt, held],
        user_id="alice",
        still_authorized=check_source,
        current_time=lambda: clock,
    )
    reads.clear()

    def check_policy() -> bool:
        nonlocal clock
        reads.append("policy")
        clock = deadline
        return True

    if expires_before_review:
        clock = deadline
    assert engine.review_deferred_contextual("alice", can_review=check_policy) == ()
    assert reads == ([] if expires_before_review else ["policy"])


def test_deferred_review_ranks_unique_current_occurrences_across_sources(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = _make_engine(tmp_path)
    now = datetime.now(UTC)
    clock = now
    interrupt = _make_contextual_candidate()
    held = replace(
        interrupt, occurrence="same-event", benefit=0.6, expires_at=now + timedelta(seconds=1)
    )
    passive = replace(
        held,
        spoken_text="A calendar update for that event.",
        benefit=0.4,
        expires_at=now + timedelta(minutes=5),
    )
    other = replace(
        passive, occurrence="other-event", spoken_text="A separate calendar event.", benefit=0.1
    )

    engine.get_contextual_suggestion(
        [interrupt, held, other],
        user_id="alice",
        still_authorized=lambda _: True,
        current_time=lambda: clock,
    )
    engine.update_calendar_review("alice", passive, still_authorized=lambda _: True)

    assert engine.review_deferred_contextual("bob") == ()
    assert engine.review_deferred_contextual("alice") == (held.spoken_text, other.spoken_text)
    clock = now + timedelta(seconds=1)
    assert engine.review_deferred_contextual("alice") == (passive.spoken_text, other.spoken_text)


@pytest.mark.parametrize("dismiss_on_final_policy", [False, True])
def test_deferred_review_omits_advice_dismissed_during_policy_read(
    tmp_path: Path, dismiss_on_final_policy: bool
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = _make_engine(tmp_path)
    writer = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    held = replace(candidate, key="dismissed", occurrence="held", benefit=0.4, expires_at=deadline)
    calendar = replace(held, key="calendar", occurrence="calendar", spoken_text="Calendar advice")
    assert engine.get_contextual_suggestion(
        [candidate, held], user_id="alice", still_authorized=lambda _: True
    )
    reviewing = False
    policy_reads = 0

    def read_calendar(_candidate) -> bool:
        if reviewing and not dismiss_on_final_policy:
            assert writer._save_dismissed("alice", held.key)
        return True

    def read_policy() -> bool:
        nonlocal policy_reads
        policy_reads += 1
        if policy_reads == 3:
            assert writer._save_dismissed("alice", held.key)
        return True

    engine.update_calendar_review("alice", calendar, still_authorized=read_calendar)
    reviewing = True
    assert engine.review_deferred_contextual(
        "alice", can_review=read_policy if dismiss_on_final_policy else None
    ) == (calendar.spoken_text,)
    assert engine.review_deferred_contextual("alice") == (calendar.spoken_text,)


def test_deferred_review_stops_private_reads_after_visit_retirement(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    advice = replace(candidate, occurrence="first", benefit=0.4, expires_at=deadline)
    calendar = replace(advice, occurrence="second", spoken_text="Synthetic calendar advice")
    visit_current = True
    should_retire = False
    reads: list[str] = []

    def read_turn(_candidate) -> bool:
        nonlocal visit_current
        reads.append("turn")
        if should_retire:
            visit_current = False
        return True

    def read_calendar(_candidate) -> bool:
        reads.append("calendar")
        return True

    def read_preferences() -> bool:
        reads.append("preferences")
        return True

    engine.get_contextual_suggestion(
        [candidate, advice], user_id="alice", still_authorized=read_turn
    )
    engine.update_calendar_review("alice", calendar, still_authorized=read_calendar)
    reads.clear()
    should_retire = True
    assert (
        engine.review_deferred_contextual(
            "alice", can_review=read_preferences, is_current_visit=lambda: visit_current
        )
        == ()
    )
    assert reads == ["preferences", "turn"]
    visit_current = True
    should_retire = False
    reads.clear()
    assert engine.review_deferred_contextual(
        "alice", can_review=read_preferences, is_current_visit=lambda: visit_current
    ) == (advice.spoken_text, calendar.spoken_text)
    assert reads == [
        "preferences",
        "turn",
        "preferences",
        "calendar",
        "preferences",
        "turn",
        "calendar",
    ]


@pytest.mark.parametrize("withdraw_during_read", [False, True])
def test_deferred_review_checks_policy_before_each_source(
    tmp_path: Path, withdraw_during_read: bool
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    held = replace(candidate, occurrence="turn", benefit=0.4, expires_at=deadline)
    calendar = replace(held, occurrence="calendar")
    allowed = True
    reviewing = False
    reads: list[str] = []

    def turn_guard(_candidate) -> bool:
        nonlocal allowed
        reads.append("turn")
        if reviewing:
            allowed = False
        return True

    def calendar_guard(_candidate) -> bool:
        reads.append("calendar")
        return True

    engine.get_contextual_suggestion(
        [candidate, held], user_id="alice", still_authorized=turn_guard
    )
    engine.update_calendar_review("alice", calendar, still_authorized=calendar_guard)
    reads.clear()
    reviewing = True
    allowed = withdraw_during_read
    assert engine.review_deferred_contextual("alice", can_review=lambda: allowed) == ()
    assert reads == (["turn"] if withdraw_during_read else [])


def test_deferred_review_pruning_preserves_later_quota_deferral(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    engine = SuggestionEngine(
        dismissed_path=tmp_path / "dismissed.json",
        automations_path=tmp_path / "automations.json",
        contextual_daily_limit=1,
    )
    other_session = SuggestionEngine(
        dismissed_path=tmp_path / "dismissed.json",
        automations_path=tmp_path / "automations.json",
        contextual_daily_limit=1,
    )
    deadline = datetime.now(UTC) + timedelta(minutes=10)
    candidate = replace(_make_contextual_candidate(), expires_at=deadline)
    withdrawn = replace(candidate, occurrence="withdrawn", benefit=0.3)
    eligible = {candidate, withdrawn}
    engine.get_contextual_suggestion(
        [candidate, withdrawn], user_id="alice", still_authorized=eligible.__contains__
    )
    eligible.remove(withdrawn)
    assert engine.review_deferred_contextual("alice") == ()
    other = replace(candidate, occurrence="other-session")
    other_session.get_contextual_suggestion(
        [other], user_id="alice", still_authorized=lambda _: True
    )
    assert other_session.take_contextual_text("alice") == other.spoken_text
    assert engine.take_contextual_text("alice") is None
    assert engine.review_deferred_contextual("alice") == (candidate.spoken_text,)


def test_contextual_acceptance_does_not_create_automation(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    engine.get_contextual_suggestion([candidate], user_id="alice", still_authorized=lambda _: True)
    assert engine.take_contextual_text("alice") == candidate.spoken_text

    reply = engine.handle_yes("alice")

    assert "noted" in reply.lower() or "okay" in reply.lower()
    assert not (tmp_path / "automations.json").exists()
    assert not engine.has_pending("alice")


def test_contextual_quota_ranks_candidates_across_restarts_and_uses_owner_day(
    tmp_path: Path, monkeypatch
) -> None:
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone

    from rex.output_routing import runtime

    now = datetime(2026, 11, 26, 23, 58, tzinfo=timezone(timedelta(hours=-6)))
    monkeypatch.setattr(runtime, "user_local_now", lambda _: now)
    candidate = _make_contextual_candidate()
    candidates = [
        replace(candidate, occurrence=str(i), benefit=i / 15, spoken_text=f"Advice {i}")
        for i in range(15)
    ]
    for expected in ("Advice 14", "Advice 13"):
        engine = _make_engine(tmp_path)
        assert engine.get_contextual_suggestion(
            candidates, user_id="alice", still_authorized=lambda _: True
        ) == (candidate.key, expected)
        assert engine.take_contextual_text("alice") == expected

    engine = _make_engine(tmp_path)
    assert not engine.can_offer_contextual_suggestion("alice")
    assert (
        engine.get_contextual_suggestion(
            candidates, user_id="alice", still_authorized=lambda _: True
        )
        is None
    )
    assert (
        engine.get_contextual_suggestion(
            [replace(candidates[-1], user_id="bob")], user_id="bob", still_authorized=lambda _: True
        )
        is not None
    )
    assert engine.take_contextual_text("bob") == "Advice 14"

    now += timedelta(minutes=3)
    assert engine.can_offer_contextual_suggestion("alice")
    assert engine.get_contextual_suggestion(
        candidates, user_id="alice", still_authorized=lambda _: True
    ) == (candidate.key, "Advice 12")
    assert engine.take_contextual_text("alice") == "Advice 12"


def test_contextual_budget_admits_one_parallel_presentation_of_the_same_occurrence(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    candidate = _make_contextual_candidate()
    engines = [_make_engine(tmp_path), _make_engine(tmp_path)]
    for engine in engines:
        assert (
            engine.get_contextual_suggestion(
                [candidate], user_id="alice", still_authorized=lambda _: True
            )
            is not None
        )
    with ThreadPoolExecutor(max_workers=2) as pool:
        texts = list(pool.map(lambda engine: engine.take_contextual_text("alice"), engines))
    assert texts.count(candidate.spoken_text) == 1
    assert texts.count(None) == 1


def test_deferred_review_omits_an_occurrence_presented_in_another_session(tmp_path: Path) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from rex.proactivity.models import ProactiveCandidate

    engine = _make_engine(tmp_path)
    other_session = _make_engine(tmp_path)
    candidate = replace(
        _make_contextual_candidate(),
        occurrence="deferred-event",
        spoken_text="Deferred advice",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    higher_ranked = replace(candidate, occurrence="other-event", benefit=1.0)

    def guard(_: ProactiveCandidate) -> bool:
        return True

    engine.get_contextual_suggestion(
        [higher_ranked, candidate], user_id="alice", still_authorized=guard
    )
    assert engine.review_deferred_contextual("alice") == (candidate.spoken_text,)
    other_session.get_contextual_suggestion([candidate], user_id="alice", still_authorized=guard)
    assert other_session.take_contextual_text("alice") == candidate.spoken_text
    assert engine.review_deferred_contextual("alice") == ()


@pytest.mark.parametrize("present_on_final_check", [False, True])
def test_deferred_review_omits_an_occurrence_presented_during_source_check(
    tmp_path: Path, present_on_final_check: bool
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from rex.proactivity.models import ProactiveCandidate

    engine = _make_engine(tmp_path)
    other_session = _make_engine(tmp_path)
    candidate = replace(
        _make_contextual_candidate(),
        occurrence="presented-during-review",
        spoken_text="Already presented advice",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    sibling = replace(candidate, occurrence="unrelated", spoken_text="Unrelated advice")
    higher_ranked = replace(candidate, occurrence="priority", benefit=1.0)
    checking_source = False
    source_checks = 0
    presented = []

    def guard(item: ProactiveCandidate) -> bool:
        nonlocal source_checks
        if checking_source and item is candidate:
            source_checks += 1
            if source_checks == (2 if present_on_final_check else 1):
                presented.append(other_session.take_contextual_text("alice"))
        return True

    assert engine.get_contextual_suggestion(
        [higher_ranked, candidate, sibling], user_id="alice", still_authorized=guard
    )
    assert other_session.get_contextual_suggestion(
        [candidate], user_id="alice", still_authorized=lambda _: True
    )
    checking_source = True
    assert engine.review_deferred_contextual("alice", can_review=lambda: True) == (
        sibling.spoken_text,
    )
    assert presented == [candidate.spoken_text]
    assert engine.review_deferred_contextual("alice") == (sibling.spoken_text,)


def test_contextual_quota_is_charged_at_presentation_and_fails_closed_when_unreadable(
    tmp_path: Path,
) -> None:
    import hashlib

    engine = _make_engine(tmp_path)
    candidate = _make_contextual_candidate()
    authorized = True
    assert (
        engine.get_contextual_suggestion(
            [candidate], user_id="alice", still_authorized=lambda _: authorized
        )
        is not None
    )
    authorized = False
    assert engine.take_contextual_text("alice") is None
    owner_token = hashlib.sha256(b"alice").hexdigest()
    store = tmp_path / "alice" / f"contextual-presentations-{owner_token}.sqlite3"
    assert not store.exists()

    engine.reset_session("alice")
    authorized = True
    assert (
        engine.get_contextual_suggestion(
            [candidate], user_id="alice", still_authorized=lambda _: authorized
        )
        is not None
    )
    store.parent.mkdir()
    store.write_bytes(b"invalid database")
    assert engine.take_contextual_text("alice") is None
    assert store.read_bytes() == b"invalid database"
    engine.reset_session("alice")
    assert not engine.can_offer_contextual_suggestion("alice")


@pytest.mark.parametrize("preference_unreadable", [False, True])
def test_first_denied_reservation_does_not_disable_future_contextual_advice(
    tmp_path: Path, preference_unreadable: bool
) -> None:
    from rex.suggestions.interruption_budget import contextual_slot_available

    path = tmp_path / "presentations.sqlite3"

    def deny() -> int:
        if preference_unreadable:
            raise ValueError("preference unavailable")
        return 0

    assert not contextual_slot_available(path, "alice", deny, key="event", reserve=True)
    assert contextual_slot_available(path, "alice", lambda: 2)
    assert contextual_slot_available(path, "alice", lambda: 2, key="event", reserve=True)
    assert not contextual_slot_available(path, "alice", lambda: 2, key="event")


def test_full_interruption_budget_never_holds_back_due_timers_or_alarms(
    tmp_path: Path, monkeypatch
) -> None:
    """C10: the daily advice quota governs suggestions only, never owner obligations."""
    from dataclasses import replace
    from datetime import UTC, datetime, time, timedelta, timezone

    from rex.output_routing import runtime
    from rex.timekeeping.service import TimekeepingService

    now = datetime(2026, 11, 26, 9, 0, tzinfo=timezone(timedelta(hours=-6)))
    monkeypatch.setattr(runtime, "user_local_now", lambda _: now)
    candidates = [
        replace(_make_contextual_candidate(), occurrence=str(i), spoken_text=f"Advice {i}")
        for i in range(2)
    ]
    for _ in range(2):
        engine = _make_engine(tmp_path)
        assert engine.get_contextual_suggestion(
            candidates, user_id="alice", still_authorized=lambda _: True
        )
        assert engine.take_contextual_text("alice")
    assert not _make_engine(tmp_path).can_offer_contextual_suggestion("alice")

    clock = [now.astimezone(UTC)]
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=lambda: clock[0])
    timer = service.create_timer("alice", 60, name="tea")
    alarm = service.create_alarm(
        "alice", local_time=time(9, 1), timezone_name="America/Chicago", name="call"
    )
    clock[0] += timedelta(minutes=2)
    due = {(event.kind, event.record_id) for event in service.claim_due_events()}
    assert due == {("timer", timer.timer_id), ("alarm", alarm.alarm_id)}
