from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest


def _commute_snapshot(*, weather_age_seconds: float = 60.0, traffic_age_seconds: float = 45.0):
    from rex.context.situational import SituationalFact, SituationalSnapshot

    now = datetime(2026, 8, 22, 18, 0, tzinfo=UTC)
    return SituationalSnapshot(
        user_id="james",
        assembled_at=now,
        facts=(
            SituationalFact(
                key="calendar.next.destination",
                value="work",
                source_id="integration:calendar",
                observed_at=now - timedelta(seconds=120),
            ),
            SituationalFact(
                key="calendar.next.start_in_minutes",
                value=50.0,
                source_id="integration:calendar",
                observed_at=now - timedelta(seconds=120),
            ),
            SituationalFact(
                key="traffic.delay_minutes",
                value=18.0,
                source_id="integration:traffic",
                observed_at=now - timedelta(seconds=traffic_age_seconds),
            ),
            SituationalFact(
                key="weather.storm_probability",
                value=0.8,
                source_id="integration:weather",
                observed_at=now - timedelta(seconds=weather_age_seconds),
            ),
        ),
    )


def test_commute_weather_candidate_combines_authorized_sources():
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    candidate = ProactiveOpportunityEvaluator().evaluate(snapshot)[0]

    assert candidate.key == "commute:weather-delay"
    assert "leave" in candidate.spoken_text.lower()
    assert candidate.source_ids == (
        "integration:calendar",
        "integration:traffic",
        "integration:weather",
    )
    assert candidate.score >= 0.70
    assert candidate.expires_at == snapshot.assembled_at + timedelta(minutes=14)


def test_commute_candidate_expires_at_an_earlier_calendar_start():
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    snapshot = snapshot.with_facts(
        tuple(
            replace(fact, value=5.0) if fact.key == "calendar.next.start_in_minutes" else fact
            for fact in snapshot.facts
        )
    )
    candidate = ProactiveOpportunityEvaluator().evaluate(snapshot)[0]

    assert candidate.expires_at == snapshot.assembled_at + timedelta(minutes=3)


@pytest.mark.parametrize("case", ["expired", "different_observations", "future"])
def test_commute_requires_a_current_calendar_observation(case):
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    destination = snapshot.fact("calendar.next.destination")
    start = snapshot.fact("calendar.next.start_in_minutes")
    assert destination is not None and start is not None
    if case == "expired":
        start = replace(start, value=1.0)
    elif case == "different_observations":
        destination = replace(destination, observed_at=snapshot.assembled_at)
    else:
        observed_at = snapshot.assembled_at + timedelta(seconds=1)
        start = replace(start, observed_at=observed_at)
        destination = replace(destination, observed_at=observed_at)
    evaluator = ProactiveOpportunityEvaluator()
    assert evaluator.required_current_info(snapshot.with_facts((destination, start))) == ()
    assert evaluator.evaluate(snapshot.merged((destination, start))) == ()


def test_stale_weather_disqualifies_commute_candidate():
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    result = ProactiveOpportunityEvaluator().evaluate(_commute_snapshot(weather_age_seconds=3600.0))

    assert result == ()


@pytest.mark.parametrize("key", ["traffic.delay_minutes", "weather.storm_probability"])
def test_commute_uses_evaluation_time_for_current_information(key):
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot(traffic_age_seconds=0, weather_age_seconds=0)
    fact = snapshot.fact(key)
    assert fact is not None
    # A provider may observe conditions after the initial calendar read.
    observed = snapshot.assembled_at + timedelta(seconds=10)
    snapshot = snapshot.merged((replace(fact, observed_at=observed),))
    evaluator = ProactiveOpportunityEvaluator()
    assert evaluator.evaluate(snapshot) == ()
    candidate = evaluator.evaluate(snapshot, at=observed)[0]
    assert candidate.expires_at == snapshot.assembled_at + timedelta(minutes=15)
    assert evaluator.evaluate(snapshot, at=candidate.expires_at) == ()


def test_commute_evaluation_after_event_start_returns_no_candidate():
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    start = snapshot.fact("calendar.next.start_in_minutes")
    assert start is not None
    snapshot = snapshot.merged((replace(start, value=3),))
    evaluated_at = snapshot.assembled_at + timedelta(minutes=1)
    assert ProactiveOpportunityEvaluator().evaluate(snapshot, at=evaluated_at) == ()


def test_low_signal_commute_does_not_cross_threshold():
    from rex.context.situational import SituationalFact
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    facts = tuple(
        SituationalFact(
            key=fact.key,
            value=(2.0 if fact.key == "traffic.delay_minutes" else fact.value),
            source_id=fact.source_id,
            observed_at=fact.observed_at,
        )
        for fact in snapshot.facts
    )
    snapshot = snapshot.with_facts(facts)

    assert ProactiveOpportunityEvaluator().evaluate(snapshot) == ()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("calendar.next.destination", " "),
        ("calendar.next.start_in_minutes", True),
        ("calendar.next.start_in_minutes", 0.0),
        ("calendar.next.start_in_minutes", 10**400),
    ],
)
def test_invalid_calendar_observation_does_not_trigger_enrichment(key, value):
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    calendar = tuple(
        replace(fact, value=value) if fact.key == key else fact
        for fact in snapshot.facts
        if fact.source_id == "integration:calendar"
    )
    evaluator = ProactiveOpportunityEvaluator()
    assert evaluator.required_current_info(snapshot.with_facts(calendar)) == ()
    assert evaluator.evaluate(snapshot.merged(calendar)) == ()


@pytest.mark.parametrize(
    "key",
    [
        "calendar.next.destination",
        "calendar.next.start_in_minutes",
        "traffic.delay_minutes",
        "weather.storm_probability",
    ],
)
def test_wrong_source_commute_fact_cannot_read_more_or_stage_advice(key):
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    fact = snapshot.fact(key)
    assert fact is not None
    invalid = snapshot.merged((replace(fact, source_id="integration:unrelated"),))
    evaluator = ProactiveOpportunityEvaluator()
    assert evaluator.evaluate(invalid) == ()
    missing = (
        "weather.storm_probability" if key == "traffic.delay_minutes" else "traffic.delay_minutes"
    )
    incomplete = invalid.with_facts(tuple(item for item in invalid.facts if item.key != missing))
    assert evaluator.required_current_info(incomplete) == ()


@pytest.mark.parametrize(
    ("key", "value"),
    [("traffic.delay_minutes", 10**400), ("weather.storm_probability", 1.01)],
)
def test_out_of_domain_travel_observation_cannot_stage_a_suggestion(key, value):
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    snapshot = _commute_snapshot()
    fact = snapshot.fact(key)
    assert fact is not None
    invalid = snapshot.merged((replace(fact, value=value),))
    assert ProactiveOpportunityEvaluator().evaluate(invalid) == ()
