"""Deterministic high-signal proactive opportunity evaluation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from rex.context.situational import SituationalSnapshot

from .models import ProactiveCandidate

if TYPE_CHECKING:
    from rex.calendar_service import CalendarEvent

_SCORE_THRESHOLD = 0.70
_CURRENT_INFO_MAX_AGE_SECONDS = 900.0
_MIN_TRAFFIC_DELAY_MINUTES = 10.0
_COMMUTE_WINDOW_MINUTES = 180.0
_CALENDAR_REVIEW_HORIZON = timedelta(hours=3)
_CALENDAR_REVIEW_MAX_AGE = timedelta(minutes=5)
_COMMUTE_SOURCES = {
    "calendar.next.destination": "integration:calendar",
    "calendar.next.start_in_minutes": "integration:calendar",
    "traffic.delay_minutes": "integration:traffic",
    "weather.storm_probability": "integration:weather",
}


def _upcoming_commute(snapshot: SituationalSnapshot) -> tuple[str, float] | None:
    # Use the same source requirements for enrichment and presentation.
    if any(
        fact.source_id != _COMMUTE_SOURCES[fact.key]
        for fact in snapshot.facts
        if fact.key in _COMMUTE_SOURCES
    ):
        return None
    destination = snapshot.value("calendar.next.destination")
    starts_in = snapshot.value("calendar.next.start_in_minutes")
    if not isinstance(destination, str) or not destination.strip():
        return None
    if isinstance(starts_in, bool) or not isinstance(starts_in, (int, float)):
        return None
    if not 0 < starts_in <= _COMMUTE_WINDOW_MINUTES:
        return None
    return destination, float(starts_in)


class ProactiveOpportunityEvaluator:
    """Turn authorized situational facts into ranked, truthful opportunities."""

    def calendar_overlap(
        self, user_id: str, events: list[CalendarEvent], *, observed_at: datetime
    ) -> ProactiveCandidate | None:
        """Find the first upcoming overlap in an already observed calendar."""
        horizon = observed_at + _CALENDAR_REVIEW_HORIZON
        previous: CalendarEvent | None = None
        seen: set[str] = set()
        for event in sorted(events, key=lambda entry: entry.start_time):
            if event.start_time > horizon:
                break
            if (
                event.all_day
                or event.start_time <= observed_at
                or event.start_time >= event.end_time
                or event.event_id in seen
            ):
                continue
            seen.add(event.event_id)
            if previous is not None and previous.overlaps_with(event):
                return ProactiveCandidate(
                    key="calendar:overlap",
                    user_id=user_id,
                    spoken_text="Your last calendar check found two upcoming events that overlap.",
                    source_ids=("integration:calendar",),
                    freshness_seconds=0,
                    confidence=1,
                    benefit=0.8,
                    urgency=0.6,
                    occurrence=event.start_time.astimezone(UTC).isoformat(),
                    expires_at=min(previous.start_time, observed_at + _CALENDAR_REVIEW_MAX_AGE),
                )
            previous = event
        return None

    def current_info_deadline(self, snapshot: SituationalSnapshot) -> datetime | None:
        """Return the event start after which its destination is no longer needed."""
        commute = _upcoming_commute(snapshot)
        if commute is None:
            return None
        _, starts_in = commute
        return snapshot.assembled_at + timedelta(minutes=starts_in)

    def required_current_info(
        self, snapshot: SituationalSnapshot, *, at: datetime | None = None
    ) -> tuple[str, ...]:
        deadline = self.current_info_deadline(snapshot)
        if deadline is None or (at is not None and at >= deadline):
            return ()
        required: list[str] = []
        if snapshot.fact("traffic.delay_minutes") is None:
            required.append("traffic")
        if snapshot.fact("weather.storm_probability") is None:
            required.append("weather")
        return tuple(required)

    def evaluate(self, snapshot: SituationalSnapshot) -> tuple[ProactiveCandidate, ...]:
        candidates: list[ProactiveCandidate] = []
        commute = self._commute_weather(snapshot)
        if commute is not None and commute.score >= _SCORE_THRESHOLD:
            candidates.append(commute)
        candidates.sort(key=lambda candidate: (-candidate.score, candidate.key))
        return tuple(candidates)

    def traffic_delay_for_advice(
        self, snapshot: SituationalSnapshot, *, at: datetime | None = None
    ) -> float | None:
        """Return the observed delay only when it can support commute advice."""
        fact = snapshot.fact("traffic.delay_minutes")
        if fact is None or fact.source_id != _COMMUTE_SOURCES["traffic.delay_minutes"]:
            return None
        value = fact.value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        age = ((at or snapshot.assembled_at) - fact.observed_at).total_seconds()
        if age >= _CURRENT_INFO_MAX_AGE_SECONDS or (at is not None and age < 0):
            return None
        try:
            delay = float(value)
        except OverflowError:
            return None
        return delay if delay >= _MIN_TRAFFIC_DELAY_MINUTES else None

    def _commute_weather(self, snapshot: SituationalSnapshot) -> ProactiveCandidate | None:
        commute = _upcoming_commute(snapshot)
        if commute is None:
            return None
        destination, starts = commute
        delay_minutes = self.traffic_delay_for_advice(snapshot)
        storm = snapshot.value("weather.storm_probability")
        if delay_minutes is None:
            return None
        if isinstance(storm, bool) or not isinstance(storm, (int, float)):
            return None
        if not 0.60 <= storm <= 1.0:
            return None
        storm_probability = float(storm)
        traffic_age = snapshot.freshness_seconds("traffic.delay_minutes")
        weather_age = snapshot.freshness_seconds("weather.storm_probability")
        if traffic_age is None or weather_age is None:
            return None
        if weather_age > _CURRENT_INFO_MAX_AGE_SECONDS:
            return None

        calendar_fact = snapshot.fact("calendar.next.destination")
        start_fact = snapshot.fact("calendar.next.start_in_minutes")
        traffic_fact = snapshot.fact("traffic.delay_minutes")
        weather_fact = snapshot.fact("weather.storm_probability")
        if (
            calendar_fact is None
            or start_fact is None
            or traffic_fact is None
            or weather_fact is None
        ):
            return None

        benefit = min(1.0, 0.55 + delay_minutes / 40.0 + storm_probability * 0.15)
        urgency = min(1.0, max(0.0, 1.0 - starts / _COMMUTE_WINDOW_MINUTES + 0.25))
        confidence = min(1.0, 0.80 + 0.10 * storm_probability)
        leave_early = max(10, round(delay_minutes / 5.0) * 5)
        spoken = (
            f"Traffic and the weather could slow your trip to {destination}. "
            f"You should leave about {leave_early} minutes earlier."
        )
        event_start = snapshot.assembled_at + timedelta(minutes=starts)
        return ProactiveCandidate(
            key="commute:weather-delay",
            user_id=snapshot.user_id,
            spoken_text=spoken,
            source_ids=tuple(
                dict.fromkeys(
                    (
                        calendar_fact.source_id,
                        start_fact.source_id,
                        traffic_fact.source_id,
                        weather_fact.source_id,
                    )
                )
            ),
            freshness_seconds=max(
                snapshot.freshness_seconds("calendar.next.destination") or 0.0,
                traffic_age,
                weather_age,
            ),
            confidence=confidence,
            benefit=benefit,
            urgency=urgency,
            suggested_action="show_route",
            occurrence=event_start.astimezone(UTC).isoformat(),
            expires_at=min(
                event_start,
                min(snapshot.assembled_at, traffic_fact.observed_at, weather_fact.observed_at)
                + timedelta(seconds=_CURRENT_INFO_MAX_AGE_SECONDS),
            ),
        )


__all__ = ["ProactiveOpportunityEvaluator"]
