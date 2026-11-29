"""Authorized, provenance-preserving situational context assembly."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, TypeAlias

from rex.context.active import ActiveContextStore
from rex.context.source_policy import (
    COMMUTE_DESTINATION_CONSENT_PREFIX,
    AudienceScope,
    ContextSourcePolicy,
    ContextSourcePolicyStore,
    ContextSourceType,
)
from rex.identity import validate_user_id

logger = logging.getLogger(__name__)

FactValue: TypeAlias = str | int | float | bool | None
_COMMUTE_READERS = ("traffic", "weather")


def _is_bounded_fact_text(value: str) -> bool:
    return len(value) <= 512 and not any(ord(character) < 32 for character in value)


def _calendar_destination(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class CurrentInfoReader:
    """A trusted provider that receives only the approved calendar destination."""

    provider_id: str
    read: Callable[[str], tuple[SituationalFact, ...]]
    # The trusted adapter supplies the digest of its exact reviewed configuration.
    configuration_digest: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.provider_id):
            raise ValueError("Current information provider ID is invalid")
        if not re.fullmatch(r"[a-f0-9]{64}", self.configuration_digest):
            raise ValueError("Current information configuration digest is invalid")

    def destination_consent_id(self, name: str) -> str:
        if name not in _COMMUTE_READERS:
            raise ValueError("Unsupported commute reader")
        return (
            f"{COMMUTE_DESTINATION_CONSENT_PREFIX}{name}:{self.provider_id}:"
            f"{self.configuration_digest}"
        )


# Only shipped, reviewed adapters belong here. Runtime and desktop use the same
# entries, and the desktop cannot register adapters or supply their configuration.
REVIEWED_COMMUTE_READERS: Mapping[str, CurrentInfoReader] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class SituationalFact:
    """One normalized fact plus source provenance and observation time."""

    key: str
    value: FactValue
    source_id: str
    observed_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip() or len(self.key) > 128:
            raise ValueError("situational fact key is invalid")
        if not isinstance(self.source_id, str) or not self.source_id.strip():
            raise ValueError("situational fact source_id is invalid")
        value = self.value
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("situational fact value must be a bounded scalar")
        if isinstance(value, str) and not _is_bounded_fact_text(value):
            raise ValueError("situational fact value must be a bounded scalar")
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise ValueError("situational fact value must be a bounded scalar")
        if self.observed_at.tzinfo is None:
            raise ValueError("situational fact observed_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class SituationalSnapshot:
    """One user's bounded situational facts at a single assembly time."""

    user_id: str
    assembled_at: datetime
    facts: tuple[SituationalFact, ...] = ()
    current_info_consents: tuple[ContextSourcePolicy, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_id", validate_user_id(self.user_id))
        if self.assembled_at.tzinfo is None:
            raise ValueError("situational snapshot assembled_at must be timezone-aware")
        keys = [fact.key for fact in self.facts]
        if len(keys) != len(set(keys)):
            raise ValueError("situational snapshot fact keys must be unique")

    @property
    def source_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(fact.source_id for fact in self.facts))

    def fact(self, key: str) -> SituationalFact | None:
        return next((fact for fact in self.facts if fact.key == key), None)

    def value(self, key: str, default: FactValue = None) -> FactValue:
        fact = self.fact(key)
        return default if fact is None else fact.value

    def freshness_seconds(self, key: str) -> float | None:
        fact = self.fact(key)
        if fact is None:
            return None
        age = (self.assembled_at - fact.observed_at).total_seconds()
        return max(0.0, age)

    def with_facts(self, facts: tuple[SituationalFact, ...]) -> SituationalSnapshot:
        return SituationalSnapshot(self.user_id, self.assembled_at, facts)

    def merged(self, facts: tuple[SituationalFact, ...]) -> SituationalSnapshot:
        by_key = {fact.key: fact for fact in self.facts}
        by_key.update({fact.key: fact for fact in facts})
        return replace(self, facts=tuple(by_key.values()))


class SituationalAssembler:
    """Build normalized context only from sources authorized for the current user."""

    def __init__(
        self,
        *,
        source_policy_store: ContextSourcePolicyStore,
        calendar_service: Any = None,
        knowledge_base: Any = None,
        active_context_store: ActiveContextStore | None = None,
        memory_reader: Callable[[str], Mapping[str, str]] | None = None,
        current_info_readers: Mapping[str, CurrentInfoReader] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._policy = source_policy_store
        self._calendar = calendar_service
        self._knowledge = knowledge_base
        self._active = active_context_store
        self._memory_reader = memory_reader
        self._current_info = dict(
            REVIEWED_COMMUTE_READERS if current_info_readers is None else current_info_readers
        )
        self._clock = clock or (lambda: datetime.now(UTC))

    def _allows(self, source_id: str, source_type: ContextSourceType, user_id: str) -> bool:
        policy = self._policy.get(source_id, subject_user_id=user_id)
        if policy is None:
            policy = self._policy.register_source(
                source_id,
                source_type,
                owner_user_id=user_id,
                audience_scope=AudienceScope.PRIVATE,
            )
        return self.sources_are_eligible(user_id, (source_id,))

    def sources_are_eligible(self, user_id: str, source_ids: tuple[str, ...]) -> bool:
        """Check live source authority without registering or reading source data."""
        return all(
            self._policy.is_context_eligible(
                source_id, subject_user_id=user_id, requester_user_id=user_id
            )
            for source_id in source_ids
        )

    def current_info_consents_are_current(self, snapshot: SituationalSnapshot) -> bool:
        """Refuse reused observations after the original private grant changes."""
        return all(
            self._policy.get_commute_destination_consent(snapshot.user_id, consent.source_id)
            == consent
            for consent in snapshot.current_info_consents
        )

    def _destination_consent(
        self, owner: str, name: str, reader: CurrentInfoReader
    ) -> ContextSourcePolicy | None:
        return self._policy.get_commute_destination_consent(
            owner, reader.destination_consent_id(name)
        )

    def _calendar_facts(
        self,
        user_id: str,
        now: datetime,
        can_read: Callable[[], bool] | None,
        *,
        include_title: bool = True,
    ) -> tuple[SituationalFact, ...]:
        source_id = "integration:calendar"
        if self._calendar is None or not self._allows(
            source_id, ContextSourceType.INTEGRATION, user_id
        ):
            return ()
        if can_read is not None:
            # Source eligibility can take long enough for the owner's read window to close.
            if (
                not can_read()
                or not self.sources_are_eligible(user_id, (source_id,))
                or not can_read()
            ):
                return ()
        events = self._calendar.get_upcoming_events(days=1, user_id=user_id)
        if not self.sources_are_eligible(user_id, (source_id,)):
            return ()
        # The range can include ongoing events and reversed intervals. Neither
        # should select a destination or make a valid departure ambiguous.
        upcoming = (
            entry
            for entry in events
            if not entry.all_day and now < entry.start_time <= entry.end_time
        )
        event = next(upcoming, None)
        if event is None:
            return ()
        minutes = (event.start_time - now).total_seconds() / 60.0
        facts = []
        if include_title:
            title = str(event.title)
            if _is_bounded_fact_text(title):
                facts.append(SituationalFact("calendar.next.title", title, source_id, now))
        facts.append(SituationalFact("calendar.next.start_in_minutes", minutes, source_id, now))
        destination = _calendar_destination(event.location)
        # Equally early events must agree before a private address can leave Core.
        if (
            destination
            and _is_bounded_fact_text(destination)
            and not any(
                other.start_time == event.start_time
                and _calendar_destination(other.location) != destination
                for other in upcoming
            )
        ):
            facts.append(SituationalFact("calendar.next.destination", destination, source_id, now))
        return tuple(facts)

    def _upload_facts(self, user_id: str) -> tuple[SituationalFact, ...]:
        if self._knowledge is None:
            return ()
        facts: list[SituationalFact] = []
        for doc in self._knowledge.list_documents_for_user(
            user_id,
            context_only=True,
            limit=5,
        ):
            if not self._policy.is_context_eligible(
                doc.source_id,
                subject_user_id=user_id,
                requester_user_id=user_id,
            ):
                continue
            facts.append(
                SituationalFact(
                    key=f"upload.{doc.doc_id}.title",
                    value=str(doc.title)[:256],
                    source_id=doc.source_id,
                    observed_at=doc.created_at,
                )
            )
        return tuple(facts)

    def _memory_facts(self, user_id: str, now: datetime) -> tuple[SituationalFact, ...]:
        source_id = f"memory:{user_id}"
        if self._memory_reader is None:
            return ()
        if not self._allows(source_id, ContextSourceType.MEMORY, user_id):
            return ()
        try:
            raw = self._memory_reader(user_id)
        except (OSError, ValueError) as exc:
            # Unreadable memory yields no facts rather than guessed ones.
            logger.debug("Situational memory unavailable: %s", type(exc).__name__)
            return ()
        facts: list[SituationalFact] = []
        for key, value in list(raw.items())[:10]:
            facts.append(
                SituationalFact(
                    key=f"memory.{str(key)[:64]}",
                    value=str(value)[:256],
                    source_id=source_id,
                    observed_at=now,
                )
            )
        return tuple(facts)

    def _active_facts(self, user_id: str, now: datetime) -> tuple[SituationalFact, ...]:
        source_id = "capability:active_context"
        if self._active is None or not self._allows(
            source_id, ContextSourceType.CAPABILITY, user_id
        ):
            return ()
        facts: list[SituationalFact] = []
        for ref in self._active.list_for_user(user_id)[:8]:
            facts.append(
                SituationalFact(
                    key=f"active.{ref.domain}.{ref.key}",
                    value=str(ref.payload.get("status") or ref.key)[:256],
                    source_id=source_id,
                    observed_at=now,
                )
            )
        return tuple(facts)

    def current_time(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("situational assembler clock must be timezone-aware")
        return now

    def build(
        self, *, user_id: str, can_read_calendar: Callable[[], bool] | None = None
    ) -> SituationalSnapshot:
        owner = validate_user_id(user_id)
        now = self.current_time()
        facts = (
            self._calendar_facts(owner, now, can_read_calendar)
            + self._upload_facts(owner)
            + self._memory_facts(owner, now)
            + self._active_facts(owner, now)
        )
        return SituationalSnapshot(owner, now, facts)

    def build_for_commute(
        self, *, user_id: str, can_read_calendar: Callable[[], bool]
    ) -> SituationalSnapshot:
        """Read the next event's time and destination for optional commute advice."""
        owner = validate_user_id(user_id)
        now = self.current_time()
        reviewed: list[tuple[str, CurrentInfoReader, ContextSourcePolicy]] = []
        for name in _COMMUTE_READERS:
            reader = self._current_info.get(name)
            if reader is None:
                return SituationalSnapshot(owner, now)
            consent = self._destination_consent(owner, name, reader)
            if consent is None or not self._allows(
                f"integration:{name}", ContextSourceType.INTEGRATION, owner
            ):
                return SituationalSnapshot(owner, now)
            reviewed.append((name, reader, consent))

        provider_sources = tuple(f"integration:{name}" for name, _, _ in reviewed)

        def can_read_with_reviewed_providers() -> bool:
            return (
                self.sources_are_eligible(owner, provider_sources)
                and all(
                    self._destination_consent(owner, name, reader) == consent
                    for name, reader, consent in reviewed
                )
                and can_read_calendar()
            )

        facts = self._calendar_facts(
            owner, now, can_read_with_reviewed_providers, include_title=False
        )
        if not facts or not can_read_with_reviewed_providers():
            return SituationalSnapshot(owner, now)
        return SituationalSnapshot(
            owner, now, facts, current_info_consents=tuple(consent for _, _, consent in reviewed)
        )

    def enrich_current_info(
        self,
        snapshot: SituationalSnapshot,
        *,
        required: tuple[str, ...],
        can_continue: Callable[[], bool] | None = None,
        can_read_more: Callable[[str, SituationalSnapshot], bool] | None = None,
        read_before: datetime | None = None,
        observation_is_current: Callable[[str, SituationalSnapshot, datetime], bool] | None = None,
    ) -> SituationalSnapshot:
        """Enrich with source-owned facts within the authority, read budget and deadline."""
        owner = validate_user_id(snapshot.user_id)
        destination = snapshot.fact("calendar.next.destination")
        if (
            destination is None
            or destination.source_id != "integration:calendar"
            or not isinstance(destination.value, str)
            or not destination.value.strip()
        ):
            return snapshot
        readers: dict[str, CurrentInfoReader] = {}
        consents = list(snapshot.current_info_consents)
        for name in dict.fromkeys(required):
            reader = self._current_info.get(name)
            if reader is None or name not in _COMMUTE_READERS:
                return snapshot
            consent = self._destination_consent(owner, name, reader)
            # A replacement grant or reviewed reader needs a fresh calendar read.
            prefix = f"{COMMUTE_DESTINATION_CONSENT_PREFIX}{name}:"
            if any(
                previous.source_id.startswith(prefix) and previous != consent
                for previous in snapshot.current_info_consents
            ):
                return snapshot.with_facts(())
            if consent is None or not self._allows(
                f"integration:{name}", ContextSourceType.INTEGRATION, owner
            ):
                return snapshot
            readers[name] = reader
            if consent not in consents:
                consents.append(consent)

        # Retain every required grant, including when a reader returns no usable facts.
        enriched = replace(snapshot, current_info_consents=tuple(consents))
        required_sources = tuple(
            dict.fromkeys((*snapshot.source_ids, *(f"integration:{name}" for name in readers)))
        )

        def readers_are_authorized() -> bool:
            return self.sources_are_eligible(owner, required_sources) and (
                self.current_info_consents_are_current(enriched)
            )

        for name, reader in readers.items():
            source_id = f"integration:{name}"
            if can_continue is not None and not can_continue():
                return snapshot.with_facts(())
            if not readers_are_authorized():
                return snapshot.with_facts(())
            if can_read_more is not None:
                should_read = can_read_more(name, enriched)
                if not readers_are_authorized():
                    return snapshot.with_facts(())
                if not should_read:
                    break
            # Policy and budget reads may cross into quiet hours or the event start.
            # The continuation check can also outlive the current source grants.
            if can_continue is not None and (
                not can_continue() or not readers_are_authorized() or not can_continue()
            ):
                return snapshot.with_facts(())
            if read_before is not None or observation_is_current is not None:
                dispatch_at = self.current_time()
                if read_before is not None and dispatch_at >= read_before:
                    return snapshot.with_facts(())
                if observation_is_current is not None and not observation_is_current(
                    name, enriched, dispatch_at
                ):
                    break
            facts = reader.read(destination.value)
            observed_by = self.current_time()
            if read_before is not None and observed_by >= read_before:
                return snapshot.with_facts(())
            if (can_continue is not None and not can_continue()) or not readers_are_authorized():
                return snapshot.with_facts(())
            if read_before is not None and self.current_time() >= read_before:
                return snapshot.with_facts(())
            # A reader's own provenance does not make it authoritative for another
            # integration's keys or for any fact already observed from another source.
            existing_facts = {fact.key: fact for fact in enriched.facts}
            owned_facts = tuple(
                fact
                for fact in facts
                if fact.source_id == source_id
                and fact.key.startswith(f"{name}.")
                and existing_facts.get(fact.key, fact).source_id == source_id
            )
            if len({fact.key for fact in owned_facts}) != len(owned_facts) or any(
                fact.observed_at > observed_by for fact in owned_facts
            ):
                return snapshot.with_facts(())
            current_facts = tuple(
                fact
                for fact in owned_facts
                if fact.observed_at >= existing_facts.get(fact.key, fact).observed_at
            )
            if current_facts:
                enriched = enriched.merged(current_facts)
        return enriched


__all__ = [
    "CurrentInfoReader",
    "FactValue",
    "SituationalAssembler",
    "SituationalFact",
    "SituationalSnapshot",
]
