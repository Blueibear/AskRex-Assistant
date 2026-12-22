from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from rex.assistant import Assistant
from rex.calendar_service import CalendarEvent
from rex.context.privacy import ContextPrivacyPreferenceStore
from rex.context.situational import CurrentInfoReader, SituationalAssembler, SituationalFact
from rex.context.source_policy import ContextSourcePolicyStore, ContextSourceType
from rex.media.registry import AudioTargetRegistry
from rex.output_routing import OutputRoutingService, QuietHours, UserOutputPolicy
from rex.output_routing import runtime as routing_runtime
from rex.proactivity.evaluator import ProactiveOpportunityEvaluator
from rex.suggestions.engine import SuggestionEngine


@pytest.fixture
def output_routing(tmp_path, monkeypatch):
    registry = AudioTargetRegistry((), authorized_target_ids={})
    routing = OutputRoutingService(registry, root=tmp_path)
    monkeypatch.setattr(routing_runtime, "OutputRoutingService", lambda _registry: routing)
    return routing


@pytest.fixture
def commute(tmp_path, monkeypatch, output_routing):
    from types import SimpleNamespace

    now = datetime(2026, 8, 22, 18, 0, tzinfo=UTC)
    elapsed = timedelta()
    monkeypatch.setattr(routing_runtime, "user_local_now", lambda _owner: now + elapsed)
    current_calls: list[str] = []
    preferences = ContextPrivacyPreferenceStore(tmp_path / "preferences")
    preferences.set_proactive_assistance(owner_user_id="james", enabled=True, actor_user_id="james")
    policy = ContextSourcePolicyStore(tmp_path / "policy")
    hooks = {}

    class Calendar:
        def get_upcoming_events(self, days=7, *, user_id=None):
            hooks.get("calendar", lambda: None)()
            event = CalendarEvent(
                event_id="work",
                title="Work",
                start_time=now + timedelta(minutes=50),
                end_time=now + timedelta(hours=2),
                location="work",
            )
            return hooks.get("calendar_events", lambda event: [event])(event)

    def traffic(destination):
        assert destination == "work"
        current_calls.append("traffic")
        hooks.get("traffic", lambda: None)()
        if hooks.get("empty_traffic"):
            return ()
        return (
            SituationalFact(
                "traffic.delay_minutes",
                hooks.get("traffic_delay", 18.0),
                "integration:traffic",
                now - timedelta(minutes=hooks.get("traffic_age", 0)),
            ),
        )

    def weather(destination):
        assert destination == "work"
        current_calls.append("weather")
        hooks.get("weather", lambda: None)()
        if "weather_observations" in hooks:
            return hooks["weather_observations"](now + elapsed)
        return (SituationalFact("weather.storm_probability", 0.8, "integration:weather", now),)

    readers = {
        "traffic": CurrentInfoReader("synthetic_traffic", traffic, "a" * 64),
        "weather": CurrentInfoReader("synthetic_weather", weather, "b" * 64),
    }
    for name, reader in readers.items():
        policy.register_source(
            reader.destination_consent_id(name),
            ContextSourceType.LOCATION,
            owner_user_id="james",
            context_enabled=True,
        )
    assembler = SituationalAssembler(
        source_policy_store=policy,
        calendar_service=Calendar(),
        current_info_readers=readers,
        clock=lambda: now + elapsed,
    )
    assistant = Assistant.__new__(Assistant)
    engine = SuggestionEngine(
        dismissed_path=tmp_path / "dismissed.json",
        automations_path=tmp_path / "automations.json",
        contextual_limit_for_owner=assistant._contextual_daily_limit_for_owner,
    )
    assistant._situational_assembler = assembler
    assistant._proactive_evaluator = ProactiveOpportunityEvaluator()
    assistant._suggestion_engine = engine
    assistant._context_privacy_service = SimpleNamespace(preference_store=preferences)

    def disable(target):
        if target == "preference":
            preferences.set_proactive_assistance(
                owner_user_id="james", enabled=False, actor_user_id="james"
            )
        else:
            policy.set_context_enabled(
                source_id=(
                    readers[target.split(":")[1]].destination_consent_id(target.split(":")[1])
                    if target.startswith("consent:")
                    else f"integration:{target}"
                ),
                owner_user_id="james",
                enabled=False,
            )

    def advance(minutes):
        nonlocal elapsed
        elapsed += timedelta(minutes=minutes)

    return assistant, engine, current_calls, hooks, disable, advance


def test_assistant_builds_and_queues_contextual_candidate_lazily(commute):
    assistant, engine, current_calls, _, _, _ = commute

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == ["traffic", "weather"]
    pending = engine.pending_contextual_text("james")
    assert pending is not None and "leave" in pending.lower()


@pytest.mark.parametrize("missing", ["reviewed-reader", "destination-consent"])
def test_commute_skips_private_calendar_when_provider_path_is_unavailable(commute, missing):
    assistant, engine, current_calls, hooks, disable, _ = commute
    calendar_reads = []
    hooks["calendar"] = lambda: calendar_reads.append(True)
    if missing == "reviewed-reader":
        assistant._situational_assembler._current_info.pop("weather")
    else:
        disable("consent:weather")

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert calendar_reads == []
    assert current_calls == []
    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("target", ["consent:traffic", "weather"])
def test_commute_rechecks_provider_authority_before_calendar_access(commute, monkeypatch, target):
    assistant, engine, current_calls, hooks, disable, _ = commute
    calendar_reads = []
    hooks["calendar"] = lambda: calendar_reads.append(True)
    assembler = assistant._situational_assembler
    source_is_eligible = assembler.sources_are_eligible
    withdrawn = False

    def read_source_policy(owner, source_ids):
        nonlocal withdrawn
        allowed = source_is_eligible(owner, source_ids)
        if not withdrawn and source_ids == ("integration:calendar",):
            disable(target)
            withdrawn = True
        return allowed

    monkeypatch.setattr(assembler, "sources_are_eligible", read_source_policy)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert withdrawn
    assert calendar_reads == []
    assert current_calls == []
    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("provider", ["traffic", "weather"])
def test_commute_consent_replacement_requires_fresh_calendar_read(commute, monkeypatch, provider):
    assistant, engine, current_calls, hooks, disable, _ = commute
    assembler = assistant._situational_assembler
    original_build = assembler.build_for_commute
    calendar_reads = []
    hooks["calendar"] = lambda: calendar_reads.append(True)
    consent_id = assembler._current_info[provider].destination_consent_id(provider)
    replaced = False

    def build_then_replace_consent(**kwargs):
        nonlocal replaced
        snapshot = original_build(**kwargs)
        if not replaced:
            replaced = True
            disable(f"consent:{provider}")
            assembler._policy.set_context_enabled(
                source_id=consent_id, owner_user_id="james", enabled=True
            )
        return snapshot

    monkeypatch.setattr(assembler, "build_for_commute", build_then_replace_consent)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert calendar_reads == [True]
    assert current_calls == []
    assert engine.pending_contextual_text("james") is None

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert calendar_reads == [True, True]
    assert current_calls == ["traffic", "weather"]
    assert engine.pending_contextual_text("james") is not None


@pytest.mark.parametrize(
    "observation",
    [{"empty_traffic": True}, {"traffic_delay": 2.0}, {"traffic_age": 16}],
    ids=["missing", "minor-delay", "stale"],
)
def test_commute_withholds_destination_from_weather_without_useful_traffic(commute, observation):
    assistant, engine, current_calls, hooks, _, _ = commute
    hooks.update(observation)

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == ["traffic"]
    assert engine.pending_contextual_text("james") is None
    assert engine.review_deferred_contextual("james") == ()


@pytest.mark.parametrize("elapsed", [0.5, 1])
def test_commute_rechecks_traffic_freshness_at_weather_dispatch(commute, monkeypatch, elapsed):
    assistant, engine, current_calls, hooks, _, advance = commute
    assembler = assistant._situational_assembler
    check_consent = assembler.current_info_consents_are_current
    checks_after_traffic = 0
    hooks["traffic_age"] = 14

    def slow_consent(snapshot):
        nonlocal checks_after_traffic
        allowed = check_consent(snapshot)
        if snapshot.fact("traffic.delay_minutes") is not None:
            checks_after_traffic += 1
            if checks_after_traffic == 2:
                advance(elapsed)
        return allowed

    monkeypatch.setattr(assembler, "current_info_consents_are_current", slow_consent)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    if elapsed < 1:
        assert current_calls == ["traffic", "weather"]
        assert engine.pending_contextual_text("james") is not None
    else:
        assert current_calls == ["traffic"]
        assert engine.pending_contextual_text("james") is None


def test_commute_does_not_read_unrelated_private_context(commute, monkeypatch):
    assistant, engine, current_calls, _, _, _ = commute
    assembler = assistant._situational_assembler
    evaluator = assistant._proactive_evaluator
    unrelated_reads = []
    evaluated_keys = []
    original_evaluate = evaluator.evaluate

    def record_unrelated_read(*_args):
        unrelated_reads.append(True)
        return ()

    for reader in ("_upload_facts", "_memory_facts", "_active_facts"):
        monkeypatch.setattr(assembler, reader, record_unrelated_read)

    def evaluate(snapshot, *, at):
        evaluated_keys.extend(fact.key for fact in snapshot.facts)
        return original_evaluate(snapshot, at=at)

    monkeypatch.setattr(evaluator, "evaluate", evaluate)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert unrelated_reads == []
    assert set(evaluated_keys) == {
        "calendar.next.start_in_minutes",
        "calendar.next.destination",
        "traffic.delay_minutes",
        "weather.storm_probability",
    }
    assert current_calls == ["traffic", "weather"]
    assert engine.pending_contextual_text("james") is not None


@pytest.mark.parametrize(
    ("other_location", "minutes_later", "should_read"),
    [("other", 0, False), (None, 0, False), ("work", 0, True), ("other", 5, True)],
)
def test_commute_discloses_only_an_unambiguous_next_destination(
    commute, other_location, minutes_later, should_read
):
    assistant, engine, current_calls, hooks, _, _ = commute
    hooks["calendar_events"] = lambda event: [
        event,
        replace(
            event,
            event_id="other",
            start_time=event.start_time + timedelta(minutes=minutes_later),
            location=other_location,
        ),
    ]

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == (["traffic", "weather"] if should_read else [])
    assert (engine.pending_contextual_text("james") is not None) is should_read


@pytest.mark.parametrize("invalid", ["future", "duplicate"])
def test_commute_refuses_unreliable_observation_batch(commute, invalid):
    assistant, engine, current_calls, hooks, _, _ = commute

    def observations(now):
        probability = SituationalFact("weather.storm_probability", 0.8, "integration:weather", now)
        if invalid == "future":
            return (replace(probability, observed_at=now + timedelta(hours=1)),)
        return (
            SituationalFact("weather.storm_probability", 0.1, "integration:weather", now),
            probability,
        )

    hooks["weather_observations"] = observations
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == ["traffic", "weather"]
    assert engine.pending_contextual_text("james") is None


def test_commute_accepts_an_observation_made_after_snapshot_assembly(commute):
    assistant, engine, current_calls, hooks, _, advance = commute
    hooks["weather"] = lambda: advance(1)
    hooks["weather_observations"] = lambda current: (
        SituationalFact("weather.storm_probability", 0.8, "integration:weather", current),
    )

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == ["traffic", "weather"]
    assert engine.pending_contextual_text("james") is not None


def test_commute_destination_withdrawn_during_read_stops_later_readers(commute):
    assistant, engine, current_calls, hooks, disable, _ = commute
    hooks["traffic"] = lambda: disable("consent:traffic")

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == ["traffic"]
    assert engine.pending_contextual_text("james") is None


def test_commute_does_not_share_destination_when_a_required_provider_lacks_consent(commute):
    assistant, engine, current_calls, _, disable, _ = commute
    disable("consent:weather")

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == []
    assert engine.pending_contextual_text("james") is None


def test_empty_commute_provider_consent_is_still_required_when_later_read_finishes(commute):
    assistant, _, current_calls, hooks, disable, _ = commute
    hooks["empty_traffic"] = True
    hooks["weather"] = lambda: disable("consent:traffic")
    assembler = assistant._situational_assembler

    snapshot = assembler.enrich_current_info(
        assembler.build(user_id="james"), required=("traffic", "weather")
    )

    assert current_calls == ["traffic", "weather"]
    assert snapshot.facts == ()


def test_empty_commute_provider_consent_is_retained_with_observations(commute):
    assistant, _, _, hooks, disable, _ = commute
    hooks["empty_traffic"] = True
    assembler = assistant._situational_assembler

    snapshot = assembler.enrich_current_info(
        assembler.build(user_id="james"), required=("traffic", "weather")
    )

    assert snapshot.fact("weather.storm_probability") is not None
    assert assembler.current_info_consents_are_current(snapshot)
    disable("consent:traffic")
    assert not assembler.current_info_consents_are_current(snapshot)


def test_commute_rechecks_later_provider_consent_before_first_disclosure(commute):
    assistant, _, current_calls, _, disable, _ = commute
    assembler = assistant._situational_assembler

    def can_continue():
        disable("consent:weather")
        return True

    snapshot = assembler.enrich_current_info(
        assembler.build(user_id="james"),
        required=("traffic", "weather"),
        can_continue=can_continue,
    )

    assert current_calls == []
    assert snapshot.facts == ()


def test_commute_stops_before_first_disclosure_when_later_source_is_disabled(commute):
    assistant, _, current_calls, _, disable, _ = commute
    assembler = assistant._situational_assembler

    def can_continue():
        disable("weather")
        return True

    snapshot = assembler.enrich_current_info(
        assembler.build(user_id="james"),
        required=("traffic", "weather"),
        can_continue=can_continue,
    )

    assert current_calls == []
    assert snapshot.facts == ()


def test_commute_rejects_results_after_empty_source_is_disabled(commute):
    assistant, _, current_calls, hooks, disable, _ = commute
    hooks["empty_traffic"] = True
    hooks["weather"] = lambda: disable("traffic")
    assembler = assistant._situational_assembler

    snapshot = assembler.enrich_current_info(
        assembler.build(user_id="james"), required=("traffic", "weather")
    )

    assert current_calls == ["traffic", "weather"]
    assert snapshot.facts == ()


def test_commute_destination_withdrawal_retires_pending_advice(commute):
    assistant, engine, current_calls, _, disable, _ = commute
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert current_calls == ["traffic", "weather"]

    disable("consent:weather")

    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("retire", ["opt-out", "expiry", "during-source-check"])
def test_pending_commute_checks_assistance_and_expiry_before_private_policy_reads(
    commute, monkeypatch, retire
):
    assistant, engine, _, _, disable, advance = commute
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert engine.pending_contextual_text("james") is not None
    assembler = assistant._situational_assembler
    reads = []

    def read_sources(_owner, _source_ids):
        reads.append("source")
        if retire == "during-source-check":
            disable("preference")
        return True

    def read_consents(_snapshot):
        reads.append("consent")
        return True

    monkeypatch.setattr(assembler, "sources_are_eligible", read_sources)
    monkeypatch.setattr(assembler, "current_info_consents_are_current", read_consents)
    if retire == "opt-out":
        disable("preference")
    elif retire == "expiry":
        advance(15)

    assert engine.pending_contextual_text("james") is None
    assert reads == (["source"] if retire == "during-source-check" else [])


def test_commute_assembly_reads_only_sources_used_for_advice(commute, monkeypatch):
    from rex import knowledge_base, user_facts

    assistant, engine, current_reads, hooks, _, _ = commute
    calendar_reads: list[bool] = []
    unrelated_reads: list[str] = []
    hooks["calendar"] = lambda: calendar_reads.append(True)
    now = assistant._situational_assembler.current_time()
    monkeypatch.setattr(SituationalAssembler, "current_time", lambda _assembler: now)
    assistant._calendar_service = assistant._situational_assembler._calendar
    assistant._situational_current_info_readers = assistant._situational_assembler._current_info
    policy = assistant._situational_assembler._policy
    del assistant._situational_assembler
    monkeypatch.setattr(assistant, "_get_or_create_context_source_policy", lambda: policy)
    monkeypatch.setattr(
        knowledge_base, "get_knowledge_base", lambda: unrelated_reads.append("uploads")
    )
    monkeypatch.setattr(
        user_facts, "recall_records", lambda _owner: unrelated_reads.append("memory") or {}
    )
    monkeypatch.setattr(
        assistant, "_get_or_create_active_context_store", lambda: unrelated_reads.append("active")
    )

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert calendar_reads == [True]
    assert unrelated_reads == []
    assert current_reads == ["traffic", "weather"]
    assert engine.pending_contextual_text("james") is not None


@pytest.mark.parametrize("withdraw", ["calendar", "traffic", "preference", "expiry"])
def test_deferred_advice_rechecks_owner_sources_and_expiry(commute, withdraw):
    from dataclasses import replace

    assistant, engine, current_calls, _, disable, advance = commute
    evaluator = assistant._proactive_evaluator
    evaluate = evaluator.evaluate

    def multiple(snapshot, *, at):
        (candidate,) = evaluate(snapshot, at=at)
        return (
            (replace(candidate, benefit=1),)
            + tuple(
                replace(candidate, occurrence=str(i), benefit=i / 20, spoken_text=f"Deferred {i}")
                for i in range(9)
            )
            + (replace(candidate, occurrence="8", benefit=0.3, spoken_text="Duplicate"),)
        )

    evaluator.evaluate = multiple
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert engine.review_deferred_contextual("cole") == ()
    assert engine.review_deferred_contextual(None) == ()
    assert engine.review_deferred_contextual("james") == tuple(
        f"Deferred {i}" for i in (8, 7, 6, 5, 4)
    )
    assert not engine.has_pending("james")
    presented = engine.take_contextual_text("james")
    assert presented is not None and "leave" in presented.lower()
    assert current_calls == ["traffic", "weather"]

    if withdraw == "expiry":
        advance(15)
    else:
        disable(withdraw)
    assert engine.review_deferred_contextual("james") == ()


def test_assistant_skips_context_reads_when_owner_suggestion_slot_is_used(commute):
    assistant, engine, current_calls, hooks, _, _ = commute
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert engine.take_contextual_text("james") is not None
    assert engine.handle_yes("james") == "Okay, noted."
    calendar_reads = []
    hooks["calendar"] = lambda: calendar_reads.append(True)

    assistant._prepare_contextual_suggestion("james", response_text="Done again.")

    assert calendar_reads == []
    assert current_calls == ["traffic", "weather"]
    assert not engine.has_pending("james")


def test_deferred_commute_advice_rechecks_destination_grant_after_final_policy_read(
    commute, monkeypatch
):
    assistant, _, current_calls, _, disable, _ = commute
    evaluator = assistant._proactive_evaluator
    evaluate = evaluator.evaluate

    def with_deferred_advice(snapshot, *, at):
        (candidate,) = evaluate(snapshot, at=at)
        return candidate, replace(candidate, occurrence="other", benefit=0.5)

    monkeypatch.setattr(evaluator, "evaluate", with_deferred_advice)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert len(assistant.review_deferred_contextual_suggestions("james")) == 1

    read_limit = assistant._contextual_daily_limit_for_owner
    policy_reads = 0

    def withdraw_on_final_policy_read(user_id):
        nonlocal policy_reads
        policy_reads += 1
        if policy_reads == 2:
            disable("consent:traffic")
        return read_limit(user_id)

    monkeypatch.setattr(
        assistant, "_contextual_daily_limit_for_owner", withdraw_on_final_policy_read
    )
    assert assistant.review_deferred_contextual_suggestions("james") == ()
    assert policy_reads == 2
    assert current_calls == ["traffic", "weather"]


def test_deferred_review_stops_before_quiet_hours_if_owner_visit_retires(monkeypatch):
    from rex.output_routing import runtime

    assistant = Assistant.__new__(Assistant)
    visit_current = True
    quiet_hour_reads = []

    def read_limit(_owner):
        nonlocal visit_current
        visit_current = False
        return 2

    class ReviewEngine:
        def review_deferred_contextual(self, owner, *, can_review, is_current_visit):
            assert owner == "james"
            assert is_current_visit()
            assert not can_review()
            return ()

    assistant._suggestion_engine = ReviewEngine()
    monkeypatch.setattr(assistant, "_contextual_daily_limit_for_owner", read_limit)
    monkeypatch.setattr(
        runtime, "optional_output_in_quiet_hours", lambda _owner: quiet_hour_reads.append(True)
    )

    assert (
        assistant.review_deferred_contextual_suggestions(
            "james", is_current_visit=lambda: visit_current
        )
        == ()
    )
    assert quiet_hour_reads == []


def test_reducing_daily_limit_withholds_a_candidate_already_queued(commute):
    from dataclasses import replace

    assistant, engine, current_calls, _, _, _ = commute
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert engine.take_contextual_text("james") is not None
    assert engine.handle_yes("james") == "Okay, noted."
    engine.reset_session("james")

    evaluator = assistant._proactive_evaluator
    evaluate = evaluator.evaluate
    evaluator.evaluate = lambda snapshot, *, at: tuple(
        replace(candidate, occurrence="next-event") for candidate in evaluate(snapshot, at=at)
    )
    assistant._prepare_contextual_suggestion("james", response_text="Done again.")
    assert engine.pending_contextual_text("james") is not None

    preferences = assistant._context_privacy_service.preference_store
    preferences.set_contextual_daily_limit(owner_user_id="james", actor_user_id="james", limit=1)
    assert engine.take_contextual_text("james") is None
    assert not engine.has_pending("james")
    assert len(engine.review_deferred_contextual("james")) == 1

    engine.reset_session("james")
    assistant._prepare_contextual_suggestion("james", response_text="Still done.")
    assert current_calls == ["traffic", "weather", "traffic", "weather"]

    preferences.set_contextual_daily_limit(owner_user_id="james", actor_user_id="james", limit=2)
    assistant._prepare_contextual_suggestion("james", response_text="Finally done.")
    assert engine.take_contextual_text("james") is not None


@pytest.mark.parametrize("after_reader", ["traffic", "weather"])
def test_final_observations_can_be_deferred_when_the_quota_fills_during_enrichment(
    commute, after_reader
):
    from dataclasses import replace

    assistant, engine, current_calls, hooks, disable, _ = commute
    evaluator = assistant._proactive_evaluator
    evaluate = evaluator.evaluate
    evaluator.evaluate = lambda snapshot, *, at: tuple(
        replace(candidate, occurrence="prior-event") for candidate in evaluate(snapshot, at=at)
    )
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert engine.take_contextual_text("james") is not None
    assert engine.handle_yes("james") == "Okay, noted."
    engine.reset_session("james")
    current_calls.clear()
    evaluator.evaluate = evaluate

    preferences = assistant._context_privacy_service.preference_store
    hooks[after_reader] = lambda: preferences.set_contextual_daily_limit(
        owner_user_id="james", actor_user_id="james", limit=1
    )
    assistant._prepare_contextual_suggestion("james", response_text="Done again.")

    assert engine.take_contextual_text("james") is None
    assert not engine.has_pending("james")
    assert engine.review_deferred_contextual("cole") == ()
    if after_reader == "traffic":
        assert current_calls == ["traffic"]
        assert engine.review_deferred_contextual("james") == ()
    else:
        assert current_calls == ["traffic", "weather"]
        assert len(engine.review_deferred_contextual("james")) == 1
        disable("weather")
        assert engine.review_deferred_contextual("james") == ()


def test_existing_observations_survive_quota_filling_during_assembly(commute, monkeypatch):
    assistant, engine, current_calls, _, disable, _ = commute
    assembler = assistant._situational_assembler
    snapshot = assembler.build(user_id="james")
    snapshot = assembler.enrich_current_info(snapshot, required=("traffic", "weather"))
    current_calls.clear()
    can_interrupt = True

    def build_for_commute(*, user_id, can_read_calendar):
        nonlocal can_interrupt
        assert user_id == "james"
        assert can_read_calendar is not None and can_read_calendar()
        can_interrupt = False
        return snapshot

    monkeypatch.setattr(assembler, "build_for_commute", build_for_commute)
    monkeypatch.setattr(engine, "can_offer_contextual_suggestion", lambda _owner: can_interrupt)

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == []
    assert engine.take_contextual_text("james") is None
    assert engine.review_deferred_contextual("cole") == ()
    assert len(engine.review_deferred_contextual("james")) == 1
    disable("consent:traffic")
    assert engine.review_deferred_contextual("james") == ()


@pytest.mark.parametrize("end", ["opt-out", "quiet hours"])
def test_commute_rechecks_preference_and_quiet_hours_after_budget_read(
    commute, monkeypatch, output_routing, end
):
    assistant, engine, current_calls, hooks, disable, advance = commute
    calendar_reads = []
    hooks["calendar"] = lambda: calendar_reads.append(True)
    if end == "quiet hours":
        quiet = QuietHours(enabled=True, start_local_time=time(18, 5), end_local_time=time(19))
        output_routing.save_policy("james", UserOutputPolicy(quiet_hours=quiet))

    def read_budget(_owner):
        if end == "quiet hours":
            advance(5)
        else:
            disable("preference")
        return True

    monkeypatch.setattr(engine, "can_offer_contextual_suggestion", read_budget)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert calendar_reads == []
    assert current_calls == []
    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("end", ["opt-out", "quiet hours"])
@pytest.mark.parametrize("policy_read", [1, 2])
def test_commute_rechecks_preference_and_quiet_hours_after_calendar_policy_read(
    commute, monkeypatch, output_routing, end, policy_read
):
    assistant, engine, current_calls, hooks, disable, advance = commute
    calendar_reads = []
    hooks["calendar"] = lambda: calendar_reads.append(True)
    if end == "quiet hours":
        quiet = QuietHours(enabled=True, start_local_time=time(18, 5), end_local_time=time(19))
        output_routing.save_policy("james", UserOutputPolicy(quiet_hours=quiet))

    assembler = assistant._situational_assembler
    original_eligibility = assembler.sources_are_eligible
    policy_reads = 0

    def read_source_policy(user_id, source_ids):
        nonlocal policy_reads
        allowed = original_eligibility(user_id, source_ids)
        if source_ids == ("integration:calendar",):
            policy_reads += 1
            if policy_reads == policy_read:
                if end == "quiet hours":
                    advance(5)
                else:
                    disable("preference")
        return allowed

    monkeypatch.setattr(assembler, "sources_are_eligible", read_source_policy)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert calendar_reads == []
    assert current_calls == []
    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize(
    ("when", "target", "expected_reads"),
    [
        ("calendar", "calendar", []),
        ("calendar", "preference", []),
        ("traffic", "calendar", ["traffic"]),
        ("traffic", "traffic", ["traffic"]),
        ("traffic", "preference", ["traffic"]),
        ("weather", "traffic", ["traffic", "weather"]),
        ("weather", "preference", ["traffic", "weather"]),
    ],
)
def test_commute_stops_when_authority_changes_during_reads(commute, when, target, expected_reads):
    assistant, engine, current_calls, hooks, disable, _ = commute
    hooks[when] = lambda: disable(target)

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == expected_reads
    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("target", ["calendar", "traffic", "weather", "preference"])
@pytest.mark.parametrize("getter", ["pending_contextual_text", "pending_spoken_text"])
def test_pending_commute_checks_authority_at_text_read(commute, target, getter):
    assistant, engine, _, _, disable, _ = commute
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert engine.pending_contextual_text("james") is not None
    disable(target)

    assert getattr(engine, getter)("james") is None
    assert not engine.has_pending("james")


def test_pending_commute_expires_when_current_observations_age_out(commute):
    assistant, engine, _, _, _, advance = commute
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    advance(14)
    assert engine.pending_contextual_text("james") is not None
    advance(1)
    assert engine.pending_contextual_text("james") is None
    assert not engine.has_pending("james")


def test_commute_is_not_queued_after_slow_enrichment_ages_out(commute):
    assistant, engine, _, hooks, _, advance = commute
    hooks["weather"] = lambda: advance(16)

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("phase", ["reader", "result authorization"])
def test_commute_drops_observations_when_the_enrichment_deadline_elapses(
    commute, monkeypatch, phase
):
    assistant, _, current_calls, hooks, _, advance = commute
    assembler = assistant._situational_assembler
    snapshot = assembler.build(user_id="james")
    deadline = snapshot.assembled_at + timedelta(minutes=1)

    if phase == "reader":
        hooks["traffic"] = lambda: advance(1)
    else:
        check_consent = assembler.current_info_consents_are_current

        def recheck(snapshot):
            if current_calls:
                advance(1)
            return check_consent(snapshot)

        monkeypatch.setattr(assembler, "current_info_consents_are_current", recheck)

    result = assembler.enrich_current_info(snapshot, required=("traffic",), read_before=deadline)

    assert current_calls == ["traffic"]
    assert result.facts == ()


@pytest.mark.parametrize(("phase", "expected_reads"), [("calendar", []), ("traffic", ["traffic"])])
def test_commute_stops_optional_reads_when_the_event_starts(commute, phase, expected_reads):
    assistant, engine, current_calls, hooks, _, advance = commute
    hooks[phase] = lambda: advance(50)

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == expected_reads
    assert engine.pending_contextual_text("james") is None
    assert engine.review_deferred_contextual("james") == ()


@pytest.mark.parametrize("ends", ["calendar lead time", "quiet hours"])
def test_commute_rechecks_window_after_reading_destination_consent(
    commute, output_routing, monkeypatch, ends
):
    assistant, engine, current_calls, _, _, advance = commute
    assembler = assistant._situational_assembler
    check_consent = assembler.current_info_consents_are_current

    if ends == "quiet hours":
        quiet = QuietHours(enabled=True, start_local_time=time(18, 5), end_local_time=time(19))
        output_routing.save_policy("james", UserOutputPolicy(quiet_hours=quiet))

    def late_consent(snapshot):
        advance(5 if ends == "quiet hours" else 50)
        return check_consent(snapshot)

    monkeypatch.setattr(assembler, "current_info_consents_are_current", late_consent)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == []
    assert engine.pending_contextual_text("james") is None
    assert engine.review_deferred_contextual("james") == ()


def test_commute_rechecks_budget_after_reading_destination_consent(commute, monkeypatch):
    assistant, engine, current_calls, _, _, _ = commute
    assembler = assistant._situational_assembler
    check_consent = assembler.current_info_consents_are_current
    remaining = True

    def consume_budget(snapshot):
        nonlocal remaining
        remaining = False
        return check_consent(snapshot)

    monkeypatch.setattr(assembler, "current_info_consents_are_current", consume_budget)
    monkeypatch.setattr(engine, "can_offer_contextual_suggestion", lambda _owner: remaining)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == []
    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("end", ["event start", "quiet hours", "opt-out"])
def test_commute_stops_when_final_consent_read_closes_the_window(
    commute, output_routing, monkeypatch, end
):
    assistant, engine, current_calls, _, disable, advance = commute
    assembler = assistant._situational_assembler
    check_consent = assembler.current_info_consents_are_current
    checks = 0
    if end == "quiet hours":
        quiet = QuietHours(enabled=True, start_local_time=time(18, 5), end_local_time=time(19))
        output_routing.save_policy("james", UserOutputPolicy(quiet_hours=quiet))

    def slow_final_consent(snapshot):
        nonlocal checks
        checks += 1
        allowed = check_consent(snapshot)
        if checks == 3:
            if end == "opt-out":
                disable("preference")
            else:
                advance(5 if end == "quiet hours" else 50)
        return allowed

    monkeypatch.setattr(assembler, "current_info_consents_are_current", slow_final_consent)
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == []
    assert checks == 3
    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("target", ["calendar", "weather", "consent:weather"])
def test_commute_rechecks_source_authority_after_read_budget(commute, target):
    assistant, _, current_calls, _, disable, _ = commute
    assembler = assistant._situational_assembler

    def check_budget(_source, _observations):
        disable(target)
        return True

    result = assembler.enrich_current_info(
        assembler.build(user_id="james"),
        required=("traffic", "weather"),
        can_read_more=check_budget,
    )

    assert current_calls == []
    assert result.facts == ()


@pytest.mark.parametrize("target", ["calendar", "weather", "consent:weather"])
def test_commute_rechecks_source_authority_after_final_continuation_check(commute, target):
    assistant, _, current_calls, _, disable, _ = commute
    assembler = assistant._situational_assembler
    checks = 0

    def can_continue():
        nonlocal checks
        checks += 1
        if checks == 2:
            disable(target)
        return True

    result = assembler.enrich_current_info(
        assembler.build(user_id="james"),
        required=("traffic", "weather"),
        can_continue=can_continue,
        can_read_more=lambda _source, _observations: True,
    )

    assert current_calls == []
    assert result.facts == ()


def test_quiet_hours_prevent_enrichment_for_the_current_owner(commute, output_routing, monkeypatch):
    assistant, engine, current_calls, hooks, _, _ = commute
    calendar_reads = []
    hooks["calendar"] = lambda: calendar_reads.append(True)
    local = datetime(2026, 8, 23, 3, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
    monkeypatch.setattr(routing_runtime, "user_local_now", lambda _owner: local)
    quiet = QuietHours(
        enabled=True, start_local_time=time(22), end_local_time=time(4), days_of_week=(6,)
    )
    output_routing.save_policy("cole", UserOutputPolicy(quiet_hours=quiet))
    output_routing.save_policy("james", UserOutputPolicy(quiet_hours=quiet))

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert not calendar_reads
    assert not current_calls
    assert engine.pending_contextual_text("james") is None

    output_routing.save_policy("james", UserOutputPolicy())
    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == ["traffic", "weather"]
    assert engine.pending_contextual_text("james") is not None


def test_quiet_hours_beginning_during_enrichment_stop_the_next_read(commute, output_routing):
    assistant, engine, current_calls, hooks, _, advance = commute
    quiet = QuietHours(enabled=True, start_local_time=time(18, 5), end_local_time=time(19))
    output_routing.save_policy("james", UserOutputPolicy(quiet_hours=quiet))
    hooks["traffic"] = lambda: advance(5)

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert current_calls == ["traffic"]
    assert engine.pending_contextual_text("james") is None


def test_pending_commute_is_withheld_when_quiet_hours_begin(commute, output_routing):
    assistant, engine, _, _, _, advance = commute
    quiet = QuietHours(enabled=True, start_local_time=time(18, 5), end_local_time=time(19))
    output_routing.save_policy("james", UserOutputPolicy(quiet_hours=quiet))
    assistant._prepare_contextual_suggestion("james", response_text="Done.")
    assert engine.pending_contextual_text("james") is not None

    advance(5)

    assert engine.pending_spoken_text("james") is None
    assert not engine.has_pending("james")


def test_assistant_does_not_queue_contextual_candidate_while_asking_question(tmp_path):
    assistant = Assistant.__new__(Assistant)
    engine = SuggestionEngine(
        dismissed_path=tmp_path / "dismissed.json",
        automations_path=tmp_path / "automations.json",
    )
    assistant._suggestion_engine = engine
    assistant._situational_assembler = object()
    assistant._proactive_evaluator = object()

    assistant._prepare_contextual_suggestion("james", response_text="Which timer did you mean?")

    assert engine.pending_contextual_text("james") is None


@pytest.mark.parametrize("saved", [None, False])
def test_disabled_or_unset_proactive_preference_prevents_context_reads(tmp_path, saved):
    from types import SimpleNamespace

    assistant = Assistant.__new__(Assistant)
    assistant._suggestion_engine = SuggestionEngine()
    preferences = ContextPrivacyPreferenceStore(tmp_path / "preferences")
    if saved is not None:
        preferences.set_proactive_assistance(
            owner_user_id="james", enabled=saved, actor_user_id="james"
        )
    assistant._context_privacy_service = SimpleNamespace(preference_store=preferences)

    reads: list[str] = []

    class ForbiddenAssembler:
        def build_for_commute(self, *, user_id, can_read_calendar):
            reads.append(user_id)
            raise AssertionError("disabled proactivity must short-circuit before context reads")

    assistant._situational_assembler = ForbiddenAssembler()
    assistant._proactive_evaluator = ProactiveOpportunityEvaluator()

    assistant._prepare_contextual_suggestion("james", response_text="Done.")

    assert reads == []
    assert assistant._suggestion_engine.pending_contextual_text("james") is None
