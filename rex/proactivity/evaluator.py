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


def _upcoming_commute(snapshot: SituationalSnapshot) -> tuple[str, datetime] | None:
    # Use the same source requirements for enrichment and presentation.
    if any(
        fact.source_id != _COMMUTE_SOURCES[fact.key]
        for fact in snapshot.facts
        if fact.key in _COMMUTE_SOURCES
    ):
        return None
    destination_fact = snapshot.fact("calendar.next.destination")
    start_fact = snapshot.fact("calendar.next.start_in_minutes")
    if (
        destination_fact is None
        or start_fact is None
        or destination_fact.observed_at != start_fact.observed_at
        or start_fact.observed_at > snapshot.assembled_at
    ):
        return None
    destination = destination_fact.value
    starts_in = start_fact.value
    if not isinstance(destination, str) or not destination.strip():
        return None
    if isinstance(starts_in, bool) or not isinstance(starts_in, (int, float)):
        return None
    if not 0 < starts_in <= _COMMUTE_WINDOW_MINUTES:
        return None
    # The countdown is relative to the calendar read, even if assembly happens later.
    starts_at = start_fact.observed_at + timedelta(minutes=starts_in)
    return (destination, starts_at) if starts_at > snapshot.assembled_at else None


class ProactiveOpportunityEvaluator:
    """Turn authorized situational facts into ranked, truthful opportunities."""

    def calendar_overlap(
        self, user_id: str, events: list[CalendarEvent], *, observed_at: datetime
    ) -> ProactiveCandidate | None:
        """Summarize distinct conflict groups in an already observed calendar."""
        horizon = observed_at + _CALENDAR_REVIEW_HORIZON
        latest_ending: CalendarEvent | None = None
        first_conflict: tuple[datetime, datetime] | None = None
        conflict_groups = 0
        in_conflict = False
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
            if latest_ending is None or not latest_ending.overlaps_with(event):
                latest_ending = event
                in_conflict = False
                continue
            if not in_conflict:
                conflict_groups += 1
                in_conflict = True
                if first_conflict is None:
                    first_conflict = (latest_ending.start_time, event.start_time)
            if event.end_time > latest_ending.end_time:
                latest_ending = event

        if first_conflict is None:
            return None
        first_start, overlap_start = first_conflict
        if conflict_groups == 1:
            message = "Your last calendar check found two upcoming events that overlap."
        else:
            message = (
                f"Your last calendar check found {conflict_groups} separate groups "
                "of overlapping upcoming events."
            )
        return ProactiveCandidate(
            key="calendar:overlap",
            user_id=user_id,
            spoken_text=message,
            source_ids=("integration:calendar",),
            freshness_seconds=0,
            confidence=1,
            benefit=0.8,
            urgency=0.6,
            occurrence=overlap_start.astimezone(UTC).isoformat(),
            expires_at=min(first_start, observed_at + _CALENDAR_REVIEW_MAX_AGE),
        )

    def current_info_deadline(self, snapshot: SituationalSnapshot) -> datetime | None:
        """Return the event start after which its destination is no longer needed."""
        commute = _upcoming_commute(snapshot)
        return commute[1] if commute is not None else None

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

    def evaluate(
        self, snapshot: SituationalSnapshot, *, at: datetime | None = None
    ) -> tuple[ProactiveCandidate, ...]:
        candidates: list[ProactiveCandidate] = []
        commute = self._commute_weather(snapshot, at=at or snapshot.assembled_at)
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
        if not 0 <= age < _CURRENT_INFO_MAX_AGE_SECONDS:
            return None
        try:
            delay = float(value)
        except OverflowError:
            return None
        return delay if delay >= _MIN_TRAFFIC_DELAY_MINUTES else None

    def _commute_weather(
        self, snapshot: SituationalSnapshot, *, at: datetime
    ) -> ProactiveCandidate | None:
        commute = _upcoming_commute(snapshot)
        if commute is None or at < snapshot.assembled_at:
            return None
        destination, event_start = commute
        if at >= event_start:
            return None
        starts = (event_start - at).total_seconds() / 60
        delay_minutes = self.traffic_delay_for_advice(snapshot, at=at)
        storm = snapshot.value("weather.storm_probability")
        if delay_minutes is None:
            return None
        if isinstance(storm, bool) or not isinstance(storm, (int, float)):
            return None
        if not 0.60 <= storm <= 1.0:
            return None
        storm_probability = float(storm)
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
        weather_age = (at - weather_fact.observed_at).total_seconds()
        if not 0 <= weather_age < _CURRENT_INFO_MAX_AGE_SECONDS:
            return None

        benefit = min(1.0, 0.55 + delay_minutes / 40.0 + storm_probability * 0.15)
        urgency = min(1.0, max(0.0, 1.0 - starts / _COMMUTE_WINDOW_MINUTES + 0.25))
        confidence = min(1.0, 0.80 + 0.10 * storm_probability)
        leave_early = max(10, round(delay_minutes / 5.0) * 5)
        spoken = (
            f"Traffic and the weather could slow your trip to {destination}. "
            f"You should leave about {leave_early} minutes earlier."
        )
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
                (at - calendar_fact.observed_at).total_seconds(),
                (at - traffic_fact.observed_at).total_seconds(),
                weather_age,
            ),
            confidence=confidence,
            benefit=benefit,
            urgency=urgency,
            suggested_action="show_route",
            occurrence=event_start.astimezone(UTC).isoformat(),
            expires_at=min(
                event_start,
                min(traffic_fact.observed_at, weather_fact.observed_at)
                + timedelta(seconds=_CURRENT_INFO_MAX_AGE_SECONDS),
            ),
        )


__all__ = ["ProactiveOpportunityEvaluator"]
