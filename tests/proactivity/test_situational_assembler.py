from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from rex.context.source_policy import (
    AudienceScope,
    ContextSourcePolicyStore,
    ContextSourceType,
)


def test_disabled_calendar_policy_prevents_source_read(tmp_path):
    from rex.context.situational import SituationalAssembler

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    policy.register_source(
        "integration:calendar",
        ContextSourceType.INTEGRATION,
        owner_user_id="james",
        audience_scope=AudienceScope.PRIVATE,
        context_enabled=False,
    )

    class ForbiddenCalendar:
        def get_upcoming_events(self, days=7, *, user_id=None):
            raise AssertionError("disabled source must be filtered before retrieval")

    assembler = SituationalAssembler(
        source_policy_store=policy,
        calendar_service=ForbiddenCalendar(),
    )
    snapshot = assembler.build(user_id="james")
    assert "integration:calendar" not in snapshot.source_ids


@pytest.mark.parametrize("withdraw_during", ["admission", "retrieval"])
def test_calendar_policy_withdrawal_stops_private_context(tmp_path, withdraw_during):
    from rex.calendar_service import CalendarEvent
    from rex.context.situational import SituationalAssembler

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    source = "integration:calendar"
    owner = "synthetic-owner"
    policy.register_source(source, ContextSourceType.INTEGRATION, owner_user_id=owner)
    now = datetime(2026, 8, 22, 18, 0, tzinfo=UTC)
    reads = []

    def can_read_calendar():
        if withdraw_during == "admission":
            policy.set_context_enabled(owner, source, False)
        return True

    class Calendar:
        def get_upcoming_events(self, days=7, *, user_id=None):
            reads.append(user_id)
            if withdraw_during == "retrieval":
                policy.set_context_enabled(owner, source, False)
            return [
                CalendarEvent(
                    title="Synthetic meeting",
                    start_time=now + timedelta(minutes=30),
                    end_time=now + timedelta(hours=1),
                    location="Synthetic destination",
                )
            ]

    snapshot = SituationalAssembler(
        source_policy_store=policy,
        calendar_service=Calendar(),
        clock=lambda: now,
    ).build(user_id=owner, can_read_calendar=can_read_calendar)

    assert reads == ([owner] if withdraw_during == "retrieval" else [])
    assert snapshot.facts == ()


def test_private_upload_for_other_user_never_enters_snapshot(tmp_path):
    from rex.context.situational import SituationalAssembler
    from rex.knowledge_base import KnowledgeBase

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    kb = KnowledgeBase(
        tmp_path / "docs.json",
        tmp_path / "index.json",
        source_policy_store=policy,
    )
    james_doc = kb.ingest_text(
        "James-only travel plan",
        "Private Trip",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )
    kb.ingest_text(
        "Cole's notes",
        "Cole Notes",
        owner_user_id="cole",
        audience_scope="private",
        context_enabled=True,
    )

    snapshot = SituationalAssembler(
        source_policy_store=policy,
        knowledge_base=kb,
    ).build(user_id="cole")

    assert james_doc.source_id not in snapshot.source_ids
    assert all(fact.source_id != james_doc.source_id for fact in snapshot.facts)


def test_calendar_reader_is_user_bound_and_preserves_provenance(tmp_path):
    from rex.calendar_service import CalendarEvent
    from rex.context.situational import SituationalAssembler

    seen: list[str] = []
    now = datetime.now(UTC)

    class Calendar:
        def get_upcoming_events(self, days=7, *, user_id=None):
            seen.append(user_id)
            return [
                CalendarEvent(
                    event_id="evt-work",
                    title="Work",
                    start_time=now + timedelta(minutes=45),
                    end_time=now + timedelta(hours=2),
                    location="Office",
                )
            ]

    snapshot = SituationalAssembler(
        source_policy_store=ContextSourcePolicyStore(tmp_path / "policy"),
        calendar_service=Calendar(),
        clock=lambda: now,
    ).build(user_id="james")

    assert seen == ["james"]
    assert snapshot.value("calendar.next.destination") == "Office"
    fact = snapshot.fact("calendar.next.destination")
    assert fact is not None and fact.source_id == "integration:calendar"


@pytest.mark.parametrize(
    ("invalid_field", "invalid_text"),
    [
        ("title", "Line one\nLine two"),
        ("title", "X" * 513),
        ("location", "Line one\nLine two"),
        ("location", "X" * 513),
        ("location", 42),
    ],
)
def test_invalid_calendar_text_does_not_discard_valid_facts(tmp_path, invalid_text, invalid_field):
    from rex.calendar_service import CalendarEvent
    from rex.context.situational import SituationalAssembler
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    now = datetime(2026, 8, 22, 18, 0, tzinfo=UTC)
    text = {"title": "Meeting", "location": "Meeting location"}
    text[invalid_field] = invalid_text

    class Calendar:
        def get_upcoming_events(self, days=7, *, user_id=None):
            return [
                CalendarEvent(
                    title=text["title"],
                    location=text["location"],
                    start_time=now + timedelta(minutes=30),
                    end_time=now + timedelta(hours=1),
                )
            ]

    snapshot = SituationalAssembler(
        source_policy_store=ContextSourcePolicyStore(tmp_path / "policy"),
        calendar_service=Calendar(),
        clock=lambda: now,
    ).build(user_id="james")

    assert snapshot.value("calendar.next.start_in_minutes") == 30.0
    assert snapshot.value("calendar.next.title") == (
        None if invalid_field == "title" else "Meeting"
    )
    assert snapshot.value("calendar.next.destination") == (
        None if invalid_field == "location" else "Meeting location"
    )
    assert ProactiveOpportunityEvaluator().required_current_info(snapshot) == (
        () if invalid_field == "location" else ("traffic", "weather")
    )


@pytest.mark.parametrize("upcoming", [False, True])
def test_commute_uses_only_a_timed_calendar_event_that_has_yet_to_start(tmp_path, upcoming):
    from rex.calendar_service import CalendarEvent
    from rex.context.situational import SituationalAssembler
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    now = datetime(2026, 8, 22, 18, 0, tzinfo=UTC)
    events = [
        CalendarEvent(
            event_id="ongoing",
            title="Already started",
            start_time=now - timedelta(minutes=20),
            end_time=now + timedelta(minutes=10),
            location="Old location",
        ),
        CalendarEvent(
            event_id="all-day",
            title="All-day reminder",
            start_time=now + timedelta(minutes=5),
            end_time=now + timedelta(days=1),
            location="Reminder location",
            all_day=True,
        ),
    ]
    if upcoming:
        events.append(
            CalendarEvent(
                event_id="next",
                title="Upcoming meeting",
                start_time=now + timedelta(minutes=30),
                end_time=now + timedelta(hours=1),
                location="Meeting location",
            )
        )

    class Calendar:
        def get_upcoming_events(self, days=7, *, user_id=None):
            return events

    snapshot = SituationalAssembler(
        source_policy_store=ContextSourcePolicyStore(tmp_path / "policy"),
        calendar_service=Calendar(),
        clock=lambda: now,
    ).build(user_id="james")

    assert snapshot.value("calendar.next.destination") == ("Meeting location" if upcoming else None)
    assert snapshot.value("calendar.next.start_in_minutes") == (30.0 if upcoming else None)
    assert ProactiveOpportunityEvaluator().required_current_info(snapshot) == (
        ("traffic", "weather") if upcoming else ()
    )


@pytest.mark.parametrize(("valid_start", "valid_end"), [(None, None), (20, 60), (30, 60), (30, 30)])
def test_reversed_calendar_interval_cannot_supply_or_veto_commute(tmp_path, valid_start, valid_end):
    from rex.calendar_service import CalendarEvent
    from rex.context.situational import SituationalAssembler
    from rex.proactivity.evaluator import ProactiveOpportunityEvaluator

    now = datetime(2026, 8, 22, 18, 0, tzinfo=UTC)
    events = [
        CalendarEvent(
            title="Invalid interval",
            start_time=now + timedelta(minutes=20),
            end_time=now + timedelta(minutes=15),
            location="Invalid destination",
        )
    ]
    if valid_start is not None and valid_end is not None:
        events.append(
            CalendarEvent(
                title="Appointment",
                start_time=now + timedelta(minutes=valid_start),
                end_time=now + timedelta(minutes=valid_end),
                location="Appointment location",
            )
        )

    class Calendar:
        def get_upcoming_events(self, days=7, *, user_id=None):
            return events

    snapshot = SituationalAssembler(
        source_policy_store=ContextSourcePolicyStore(tmp_path / "policy"),
        calendar_service=Calendar(),
        clock=lambda: now,
    ).build(user_id="james")

    assert snapshot.value("calendar.next.start_in_minutes") == valid_start
    assert snapshot.value("calendar.next.destination") == (
        None if valid_start is None else "Appointment location"
    )
    assert ProactiveOpportunityEvaluator().required_current_info(snapshot) == (
        () if valid_start is None else ("traffic", "weather")
    )


def test_current_info_receives_no_private_facts_without_its_own_grant(tmp_path):
    from rex.context.situational import (
        CurrentInfoReader,
        SituationalAssembler,
        SituationalFact,
        SituationalSnapshot,
    )

    now = datetime.now(UTC)
    policy = ContextSourcePolicyStore(tmp_path / "policy")
    policy.register_source(
        "integration:calendar", ContextSourceType.INTEGRATION, owner_user_id="james"
    )
    calls = []

    def read(destination):
        calls.append(destination)
        return ()

    reader = CurrentInfoReader("weather_a", read, "a" * 64)
    other_provider = CurrentInfoReader("weather_b", read, "a" * 64)
    other_configuration = CurrentInfoReader("weather_a", read, "b" * 64)
    assembler = SituationalAssembler(
        source_policy_store=policy,
        current_info_readers={"weather": reader},
    )
    snapshot = SituationalSnapshot(
        "james",
        now,
        (
            SituationalFact(
                "calendar.next.destination", "Private address", "integration:calendar", now
            ),
        ),
    )

    assert assembler.enrich_current_info(snapshot, required=("weather",)) == snapshot
    for owner, consent_id, audience in (
        ("cole", reader.destination_consent_id("weather"), AudienceScope.PRIVATE),
        ("james", reader.destination_consent_id("traffic"), AudienceScope.PRIVATE),
        ("james", other_provider.destination_consent_id("weather"), AudienceScope.PRIVATE),
        ("james", other_configuration.destination_consent_id("weather"), AudienceScope.PRIVATE),
        ("james", "location:commute_destination:weather:weather_a", AudienceScope.PRIVATE),
        ("james", reader.destination_consent_id("weather"), AudienceScope.HOUSEHOLD),
    ):
        policy.register_source(
            consent_id,
            ContextSourceType.LOCATION,
            owner_user_id=owner,
            audience_scope=audience,
            context_enabled=True,
        )
        assert assembler.enrich_current_info(snapshot, required=("weather",)) == snapshot
    assert calls == []
    policy.register_source(
        reader.destination_consent_id("weather"),
        ContextSourceType.LOCATION,
        owner_user_id="james",
        context_enabled=True,
    )
    assembler.enrich_current_info(snapshot, required=("weather",))
    assert calls == ["Private address"]


def test_current_info_readers_are_lazy_and_explicit(tmp_path):
    from rex.context.situational import (
        CurrentInfoReader,
        SituationalAssembler,
        SituationalFact,
        SituationalSnapshot,
    )

    calls: list[str] = []
    now = datetime.now(UTC)

    def weather(destination: str):
        calls.append(destination)
        return (
            SituationalFact(
                key="weather.storm_probability",
                value=0.8,
                source_id="integration:weather",
                observed_at=now,
            ),
        )

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    reader = CurrentInfoReader("weather_a", weather, "a" * 64)
    policy.register_source(
        "integration:calendar", ContextSourceType.INTEGRATION, owner_user_id="james"
    )
    consent_id = reader.destination_consent_id("weather")
    policy.register_source(
        consent_id, ContextSourceType.LOCATION, owner_user_id="james", context_enabled=True
    )
    assembler = SituationalAssembler(
        source_policy_store=policy,
        current_info_readers={"weather": reader},
        clock=lambda: now,
    )
    base = SituationalSnapshot(
        "james",
        now,
        (
            SituationalFact(
                "calendar.next.destination", "Test destination", "integration:calendar", now
            ),
            SituationalFact("calendar.next.title", "Private title", "integration:calendar", now),
        ),
    )
    assert calls == []

    enriched = assembler.enrich_current_info(base, required=("weather",))
    assert calls == ["Test destination"]
    assert enriched.value("weather.storm_probability") == 0.8
    policy.set_context_enabled("james", consent_id, False)
    assert not assembler.current_info_consents_are_current(enriched)
    assert assembler.enrich_current_info(base, required=("weather",)) == base
    assert calls == ["Test destination"]
    policy.set_context_enabled("james", consent_id, True)
    assert not assembler.current_info_consents_are_current(enriched)


def test_commute_consent_cannot_merge_two_policy_revisions(tmp_path, monkeypatch):
    from rex.context.situational import CurrentInfoReader, SituationalAssembler, SituationalSnapshot

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    reader = CurrentInfoReader("fixture", lambda _: (), "a" * 64)
    traffic_id = reader.destination_consent_id("traffic")
    weather_id = reader.destination_consent_id("weather")
    for consent_id in (traffic_id, weather_id):
        assert policy.set_commute_destination_consent("james", consent_id, True)
    traffic = policy.get_commute_destination_consent("james", traffic_id)
    weather = policy.get_commute_destination_consent("james", weather_id)
    assert traffic is not None and weather is not None

    assembler = SituationalAssembler(source_policy_store=policy)
    snapshot = SituationalSnapshot(
        "james", datetime.now(UTC), current_info_consents=(traffic, weather)
    )
    assert assembler.current_info_consents_are_current(snapshot)
    assert not assembler.current_info_consents_are_current(replace(snapshot, user_id="cole"))

    reads = iter(
        [
            (1, (traffic, replace(weather, context_enabled=False))),
            (2, (replace(traffic, context_enabled=False), weather)),
        ]
    )

    def changing_partition(owner):
        assert owner == "james"
        return next(reads)

    monkeypatch.setattr(policy, "_read_partition", changing_partition)
    assert not assembler.current_info_consents_are_current(snapshot)


def test_situational_fact_rejects_nested_values():
    from rex.context.situational import SituationalFact

    with pytest.raises(ValueError, match="scalar"):
        SituationalFact(
            key="weather.raw",
            value={"nested": "not allowed"},  # type: ignore[arg-type]
            source_id="integration:weather",
            observed_at=datetime.now(UTC),
        )


@pytest.mark.parametrize("offset_seconds", [-60, 0, 60])
def test_current_info_reader_only_updates_facts_it_owns(tmp_path, offset_seconds):
    from rex.context.situational import (
        CurrentInfoReader,
        SituationalAssembler,
        SituationalFact,
        SituationalSnapshot,
    )

    now = datetime.now(UTC)
    calendar_minutes = SituationalFact(
        "calendar.next.start_in_minutes", 40, "integration:calendar", now
    )
    owned_probability = SituationalFact(
        "weather.storm_probability", 0.1, "integration:weather", now
    )
    traffic_delay = SituationalFact("weather.road_delay", 5, "integration:traffic", now)
    destination = SituationalFact(
        "calendar.next.destination", "Office", "integration:calendar", now
    )
    snapshot = SituationalSnapshot(
        "james", now, (calendar_minutes, owned_probability, traffic_delay, destination)
    )
    provider_calls = []

    def weather(place):
        provider_calls.append(place)
        return (
            SituationalFact(calendar_minutes.key, 2, "integration:weather", now),
            SituationalFact(
                "calendar.next.destination", "Unverified venue", "integration:weather", now
            ),
            SituationalFact("traffic.delay_minutes", 50, "integration:weather", now),
            SituationalFact("weather.wrong_source", True, "integration:traffic", now),
            SituationalFact(traffic_delay.key, 50, "integration:weather", now),
            SituationalFact(
                owned_probability.key,
                0.8,
                "integration:weather",
                now + timedelta(seconds=offset_seconds),
            ),
        )

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    for source in snapshot.source_ids:
        policy.register_source(source, ContextSourceType.INTEGRATION, owner_user_id="james")
    reader = CurrentInfoReader("weather_a", weather, "a" * 64)
    policy.register_source(
        reader.destination_consent_id("weather"),
        ContextSourceType.LOCATION,
        owner_user_id="james",
        context_enabled=True,
    )
    assembler = SituationalAssembler(
        source_policy_store=policy,
        current_info_readers={"weather": reader},
        clock=lambda: now + timedelta(minutes=1),
    )

    enriched = assembler.enrich_current_info(snapshot, required=("weather",))

    assert provider_calls == ["Office"]
    assert enriched.fact(calendar_minutes.key) == calendar_minutes
    assert enriched.fact(destination.key) == destination
    assert enriched.fact(traffic_delay.key) == traffic_delay
    if offset_seconds < 0:
        assert enriched.fact(owned_probability.key) == owned_probability
    else:
        assert enriched.value(owned_probability.key) == 0.8
    assert len(enriched.facts) == 4
