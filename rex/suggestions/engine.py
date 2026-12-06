"""Proactive suggestion engine — surfaces one automation suggestion per session.

Workflow:
1. Caller passes a list of detected patterns (from :func:`detect_patterns`)
   together with the ``user_id`` whose command history produced them.
2. :meth:`SuggestionEngine.get_suggestion` returns ``(key, spoken_text)`` for
   the first eligible pattern, or ``None`` if nothing is due.
3. The assistant speaks *spoken_text* and waits for the user to reply.
4. On "yes" → :meth:`handle_yes` saves the automation entry.
   On "no thanks" → :meth:`handle_dismiss` records the dismissal so the same
   pattern is skipped for the next 30 days.

Per-user isolation (issue #303): all session state (pending suggestion,
one-per-session flag) and persisted dismissals are keyed by ``user_id`` so one
user can never see, accept, or dismiss another user's suggestion.  A missing
or invalid ``user_id`` fails closed: no suggestion is surfaced and no pending
state is consumed.

Persisted file formats:

- ``dismissed_suggestions.json`` — ``{"users": {"<user_id>": {"<key>": ts}}}``.
  The legacy flat format ``{"<key>": ts}`` predates per-user scoping and is
  read as belonging to the ``"default"`` user (never silently shared with
  other users).
- ``automations.json`` — list of entries; entries now carry a ``"user_id"``
  field recording who accepted the suggestion.  Legacy entries without the
  field are left untouched and treated as unattributed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from rex.file_transactions import atomic_write_text, file_transaction
from rex.proactivity.models import ProactiveCandidate

from .interruption_budget import DEFAULT_CONTEXTUAL_DAILY_LIMIT, contextual_slot_available
from .migration import parse_dismissals

logger = logging.getLogger(__name__)

_DISMISS_WINDOW_DAYS: int = 30
_DISMISSED_FILENAME = "dismissed_suggestions.json"
_AUTOMATION_DRAFTS_FILENAME = "automations.json"
_MAX_CONTEXTUAL_REVIEW_ITEMS = 5

# PRX-01: acceptance never claims an automation is running.  These texts are
# the only user-facing outcomes of accepting an automation suggestion.
_NO_PENDING_TEXT = "No pending suggestion to accept."
_DRAFT_SAVED_TEXT = (
    "I saved that as a draft automation for you to review. It is not running yet, "
    "so nothing will happen automatically until it is activated."
)
_PERSISTENCE_FAILED_TEXT = (
    "I couldn't save that automation draft, so nothing was saved and nothing will "
    "run automatically. Please try again later."
)
_INVALID_SCHEDULE_TEXT = (
    "I couldn't build a valid schedule from that suggestion, so nothing was saved "
    "and nothing will run automatically."
)
# R5: the write may have committed but could not be read back.  Never claim
# either success or absence; the draft is inactive either way.
_SAVE_UNCONFIRMED_TEXT = (
    "I tried to save that as a draft automation, but I couldn't confirm that it was "
    "saved. It has not been activated, so nothing will run automatically. Say yes "
    "again to retry; I will not create a duplicate."
)
# How long an unconfirmed save may be retried with a bare "yes" after a
# restart.  Older entries are ignored so a stale prompt is never revived.
_UNCONFIRMED_RETRY_SECONDS = 24 * 60 * 60
_ENTITY_ID_PATTERN = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_SERVICE_PATTERN = re.compile(r"^[a-z_]+$")


class AcceptanceStatus(StrEnum):
    """Outcome of accepting a pending suggestion."""

    NO_PENDING = "no_pending"
    NOTED = "noted"
    DRAFT_SAVED = "draft_saved"
    # The replace may have committed but readback failed or disagreed.
    SAVE_UNCONFIRMED = "save_unconfirmed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class SuggestionAcceptance:
    """Structured, truthful acceptance outcome (PRX-01).

    ``activation`` is ``inactive`` for every saved draft: there is no
    owner-aware executable automation runtime yet, so no suggestion becomes an
    active automation from this path.
    """

    status: AcceptanceStatus
    message: str
    draft_id: str | None = None
    owner_user_id: str | None = None
    trigger: dict[str, Any] | None = None
    action: dict[str, Any] | None = None
    approval: str | None = None
    verifier: str | None = None
    activation: str = "inactive"
    reason: str | None = None


class _DraftPersistenceError(Exception):
    """``committed`` is True when the atomic replace succeeded but could not
    be verified, so the draft may exist on disk."""

    def __init__(self, reason: str, *, committed: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.committed = committed


_STORE_LOCKS: dict[str, threading.Lock] = {}
_STORE_LOCKS_GUARD = threading.Lock()


def _store_lock(path: Path) -> threading.Lock:
    """Return the in-process lock serializing writes to one draft store."""
    key = os.path.normcase(os.path.abspath(path))
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = _STORE_LOCKS[key] = threading.Lock()
        return lock


def _default_store_path(filename: str) -> Path:
    # Resolve through rex.runtime_paths, never the process working directory.
    from rex.runtime_paths import household_data_path  # noqa: PLC0415

    return household_data_path(filename)


# Top-level key of the per-user dismissed-suggestions file format.  Pattern
# keys always contain a ":" (``"<entity_id>:<service>"``) so a bare "users"
# key can never collide with a legacy flat entry.
_DISMISSED_USERS_KEY = "users"

# Lowercased words/phrases that count as acceptance
_ACCEPT_WORDS: frozenset[str] = frozenset(
    {"yes", "yeah", "yep", "sure", "ok", "okay", "do it", "automate it", "please do"}
)
# Lowercased words/phrases that count as dismissal
_DISMISS_WORDS: frozenset[str] = frozenset(
    {"no", "no thanks", "nope", "not now", "skip", "dismiss", "cancel", "don't"}
)


@dataclass(frozen=True, slots=True)
class _ContextualReviewBatch:
    token: object
    candidates: tuple[ProactiveCandidate, ...]
    guard: Callable[[ProactiveCandidate], bool]
    current_time: Callable[[], datetime]


_TURN_REVIEW = "turn"
_CALENDAR_REVIEW = "calendar"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SuggestionEngine:
    """Surfaces proactive automation suggestions, one per user per session.

    All stateful methods take an explicit ``user_id`` and operate only on that
    user's slice of state, mirroring :class:`rex.followup_engine.FollowupEngine`.

    Args:
        dismissed_path: Path to JSON file that persists dismissed pattern keys
            per user with their dismissal timestamps.  Created on first write.
        automations_path: Path to JSON file that persists accepted automations.
            Created on first write.
    """

    def __init__(
        self,
        dismissed_path: Path | str | None = None,
        automations_path: Path | str | None = None,
        *,
        legacy_data_dir: Path | str | None = None,
        contextual_daily_limit: int = DEFAULT_CONTEXTUAL_DAILY_LIMIT,
        contextual_limit_for_owner: Callable[[str], int] | None = None,
    ) -> None:
        if type(contextual_daily_limit) is not int or contextual_daily_limit < 0:
            raise ValueError("contextual daily limit must be a nonnegative integer")
        self._dismissed_path = Path(dismissed_path or _default_store_path(_DISMISSED_FILENAME))
        self._automations_path = Path(
            automations_path or _default_store_path(_AUTOMATION_DRAFTS_FILENAME)
        )
        self._contextual_daily_limit = contextual_daily_limit
        self._contextual_limit_for_owner = contextual_limit_for_owner
        explicit_store = dismissed_path or automations_path
        self._contextual_store_dir = (
            Path(explicit_store).absolute().parent if explicit_store else None
        )
        # At most one suggestion per user per session, keyed by user_id
        self._suggested_this_session: dict[str, bool] = {}
        # Active pending suggestion awaiting a response, keyed by user_id
        self._pending: dict[str, dict[str, Any]] = {}
        self._contextual_review: dict[tuple[str, str], _ContextualReviewBatch] = {}
        self._contextual_review_lock = threading.Lock()
        self.migration_results: list[Any] = []
        if legacy_data_dir is not None or (dismissed_path is None and automations_path is None):
            self._migrate_legacy_stores(legacy_data_dir)

    def _migrate_legacy_stores(self, legacy_data_dir: Path | str | None) -> None:
        """R3: merge the pre-household flat stores into the canonical ones.

        Conflict-safe and repeatable; see ``rex.suggestions.migration``.  A
        failure is logged with a content-free status and never blocks startup.
        """
        from rex.runtime_paths import data_dir  # noqa: PLC0415
        from rex.suggestions.migration import migrate_suggestion_stores  # noqa: PLC0415

        legacy = Path(legacy_data_dir) if legacy_data_dir is not None else data_dir()
        with _store_lock(self._automations_path):
            try:
                self.migration_results = migrate_suggestion_stores(
                    legacy,
                    dismissed_target=self._dismissed_path,
                    automations_target=self._automations_path,
                )
            except Exception as exc:
                logger.warning(
                    "suggestions: legacy store migration failed (%s)", type(exc).__name__
                )
                return
        for result in self.migration_results:
            if result.status in {"migrated", "conflict", "failed"}:
                logger.info(
                    "suggestions: legacy %s store migration %s (added=%d)",
                    result.store,
                    result.status,
                    result.added,
                )

    # ------------------------------------------------------------------
    # Identity guard
    # ------------------------------------------------------------------

    @staticmethod
    def _valid_user(user_id: str | None) -> str | None:
        """Return a validated user ID, or ``None`` to fail closed.

        Missing, empty, or malformed identities must never fall through to a
        default or another user's state (issue #303).
        """
        if not isinstance(user_id, str) or not user_id:
            return None
        # Lazy import: rex.identity loads rex.config.settings at module import
        # time; deferring keeps this module free of config side effects.
        from rex.identity import validate_user_id

        try:
            return validate_user_id(user_id)
        except ValueError:
            logger.warning("suggestions: ignoring invalid owner")
            return None

    # ------------------------------------------------------------------
    # Public query API
    # ------------------------------------------------------------------

    @staticmethod
    def _contextual_authorized(
        candidate: ProactiveCandidate,
        guard: Callable[[ProactiveCandidate], bool],
    ) -> bool:
        try:
            return guard(candidate)
        except Exception as exc:
            logger.debug("Contextual suggestion authorization unavailable: %s", type(exc).__name__)
            return False

    def _current_pending(
        self, uid: str, *, consume: bool = False, awaiting_reply: bool = False
    ) -> dict[str, Any] | None:
        pending = self._pending.get(uid)
        if pending is None:
            return None
        if (
            (consume or awaiting_reply)
            and pending.get("kind") == "contextual"
            and not pending.get("presented")
        ):
            return None
        if consume:
            self._pending.pop(uid, None)
        if pending.get("still_authorized") is None:
            return pending
        candidate = pending["candidate"]

        def current() -> bool:
            return candidate.expires_at is None or pending["current_time"]() < candidate.expires_at

        # Another process may dismiss this advice while its source is being checked.
        authorized = (
            current()
            and not self.is_dismissed(candidate.key, uid)
            and current()
            and self._contextual_authorized(candidate, pending["still_authorized"])
            and current()
            and not self.is_dismissed(candidate.key, uid)
            and current()
        )
        if consume:
            return pending if authorized else None
        if self._pending.get(uid) is not pending:
            return None
        if not authorized:
            self._pending.pop(uid, None)
            return None
        return pending

    def has_pending(self, user_id: str | None) -> bool:
        """True when a suggestion was spoken to *user_id* and awaits their response."""
        uid = self._valid_user(user_id)
        return uid is not None and self._current_pending(uid, awaiting_reply=True) is not None

    def pending_spoken_text(
        self, user_id: str | None, *, include_contextual: bool = True
    ) -> str | None:
        """Return the spoken text of *user_id*'s pending suggestion, if any."""
        uid = self._valid_user(user_id)
        if uid is None:
            return None
        pending = self._current_pending(uid)
        if pending is None or (not include_contextual and pending.get("kind") == "contextual"):
            return None
        spoken = pending.get("spoken_text")
        return str(spoken) if spoken else None

    def pending_contextual_text(self, user_id: str | None) -> str | None:
        """Return pending contextual proactive text only for its owning user."""
        uid = self._valid_user(user_id)
        if uid is None:
            return None
        pending = self._current_pending(uid)
        if pending is None or pending.get("kind") != "contextual":
            return None
        spoken = pending.get("spoken_text")
        return str(spoken) if spoken else None

    def take_contextual_text(self, user_id: str) -> str | None:
        """Reserve one presentation and keep the suggestion available for a response."""
        uid = self._valid_user(user_id)
        if uid is None:
            return None
        pending = self._current_pending(uid)
        if pending is None or pending.get("kind") != "contextual":
            return None
        if not pending.pop("unpresented", False):
            return None
        candidate: ProactiveCandidate = pending["candidate"]
        admitted = self._contextual_slot(uid, key=candidate.interruption_key, reserve=True)
        if self._current_pending(uid) is not pending:
            return None
        if not admitted:
            eligible_for_review = candidate.expires_at is not None and self._contextual_slot(
                uid, key=candidate.interruption_key, for_review=True
            )
            with self._contextual_review_lock:
                if self._pending.get(uid) is not pending:
                    return None
                self._pending.pop(uid, None)
                collection = (uid, _TURN_REVIEW)
                current_batch = self._contextual_review.get(collection)
                if (
                    eligible_for_review
                    and current_batch is not None
                    and current_batch.token is pending["review_batch_token"]
                ):
                    self._contextual_review[collection] = replace(
                        current_batch,
                        candidates=(candidate, *current_batch.candidates)[
                            :_MAX_CONTEXTUAL_REVIEW_ITEMS
                        ],
                    )
            return None
        pending["presented"] = True
        return str(pending["spoken_text"])

    def is_dismissed(
        self,
        key: str,
        user_id: str | None,
        window_days: int = _DISMISS_WINDOW_DAYS,
    ) -> bool:
        """Return ``True`` if *user_id* dismissed *key* within *window_days* days.

        An invalid owner or an unreadable store suppresses the suggestion.
        """
        uid = self._valid_user(user_id)
        if uid is None:
            return True
        try:
            ts = self._load_dismissed_all().get(uid, {}).get(key)
        except (OSError, OverflowError, TypeError, ValueError) as exc:
            logger.warning("Could not load dismissed suggestions: %s", type(exc).__name__)
            return True
        if ts is None:
            return False
        age_days = (time.time() - float(ts)) / 86400.0
        return age_days < window_days

    def is_accept(self, transcript: str) -> bool:
        """Return ``True`` if *transcript* looks like a yes/accept response."""
        return transcript.strip().lower() in _ACCEPT_WORDS

    def is_dismiss(self, transcript: str) -> bool:
        """Return ``True`` if *transcript* looks like a no/dismiss response."""
        t = transcript.strip().lower()
        return t in _DISMISS_WORDS or t.startswith("no ")

    # ------------------------------------------------------------------
    # Suggestion lifecycle
    # ------------------------------------------------------------------

    def can_offer_suggestion(self, user_id: str | None) -> bool:
        """Whether this owner still has a suggestion slot in this session."""
        uid = self._valid_user(user_id)
        return uid is not None and not self._suggested_this_session.get(uid, False)

    def _contextual_slot(
        self, uid: str, *, key: str | None = None, reserve: bool = False, for_review: bool = False
    ) -> bool:
        from rex.runtime_paths import user_data_path

        def read_limit() -> int:
            if self._contextual_limit_for_owner is None:
                return self._contextual_daily_limit
            return min(self._contextual_daily_limit, self._contextual_limit_for_owner(uid))

        # Keep exact owner IDs distinct even on case-insensitive filesystems.
        owner_token = hashlib.sha256(uid.encode("utf-8")).hexdigest()
        filename = f"contextual-presentations-{owner_token}.sqlite3"
        if self._contextual_store_dir is None:
            path = user_data_path(uid, filename)
        else:
            path = self._contextual_store_dir / uid / filename
        return contextual_slot_available(
            path, uid, read_limit, key=key, reserve=reserve, for_review=for_review
        )

    def can_offer_contextual_suggestion(self, user_id: str | None) -> bool:
        """Skip optional context reads if this owner has no presentation slot."""
        uid = self._valid_user(user_id)
        return uid is not None and self.can_offer_suggestion(uid) and self._contextual_slot(uid)

    def get_suggestion(
        self,
        patterns: list[dict[str, Any]],
        user_id: str | None,
    ) -> tuple[str, str] | None:
        """Return ``(key, spoken_text)`` for the first eligible pattern.

        Returns ``None`` when:
        - *user_id* is missing or invalid (fail closed).
        - A suggestion was already made to *user_id* this session.
        - All patterns were dismissed by *user_id* within the last 30 days.
        - *patterns* is empty.

        Side effect: marks *user_id* in *_suggested_this_session* and stores
        their *_pending* entry so a subsequent :meth:`handle_yes` or
        :meth:`handle_dismiss` for the same user knows which pattern is being
        answered.
        """
        uid = self._valid_user(user_id)
        if uid is None:
            return None
        if self._suggested_this_session.get(uid) or not patterns:
            return None

        for pattern in patterns:
            key = _pattern_key(pattern)
            if self.is_dismissed(key, uid):
                continue
            spoken = _build_spoken_text(pattern)
            self._suggested_this_session[uid] = True
            self._pending[uid] = {
                "kind": "automation",
                # Deterministic logical operation identity (F5): the same
                # owner accepting the same suggested automation is one
                # operation, so a retry after a restart reconciles with the
                # draft already on disk instead of creating a second one.
                "suggestion_id": _suggestion_id(uid, key, pattern),
                "key": key,
                "spoken_text": spoken,
                "automation": pattern.get("suggested_automation", ""),
                "entity_id": pattern.get("entity_id"),
                "service": pattern.get("service"),
                "start_hour": pattern.get("start_hour"),
            }
            return key, spoken

        return None

    def get_contextual_suggestion(
        self,
        candidates: list[ProactiveCandidate] | tuple[ProactiveCandidate, ...],
        *,
        user_id: str | None,
        still_authorized: Callable[[ProactiveCandidate], bool],
        current_time: Callable[[], datetime] = _utc_now,
    ) -> tuple[str, str] | None:
        """Prepare one interruption and hold other already evaluated advice for review."""
        uid = self._valid_user(user_id)
        if uid is None:
            return None

        def expired(candidate: ProactiveCandidate) -> bool:
            return candidate.expires_at is not None and current_time() >= candidate.expires_at

        def authorized_now(candidate: ProactiveCandidate) -> bool:
            return (
                not expired(candidate)
                and self._contextual_authorized(candidate, still_authorized)
                and not expired(candidate)
            )

        can_interrupt = self.can_offer_contextual_suggestion(uid)
        ordered = sorted(candidates, key=lambda item: (-item.score, item.key))
        seen: set[str] = set()
        selected: ProactiveCandidate | None = None
        deferred: list[ProactiveCandidate] = []
        for candidate in ordered:
            if (
                candidate.user_id != uid
                or expired(candidate)
                or self.is_dismissed(candidate.key, uid)
            ):
                continue
            key = candidate.interruption_key
            if key in seen or not self._contextual_slot(uid, key=key, for_review=True):
                continue
            if not authorized_now(candidate):
                continue
            seen.add(key)
            if can_interrupt and selected is None:
                selected = candidate
            elif candidate.expires_at is not None:
                deferred.append(candidate)
                if len(deferred) == _MAX_CONTEXTUAL_REVIEW_ITEMS:
                    break
        if selected is not None and not authorized_now(selected):
            selected = None
        current_deferred = tuple(candidate for candidate in deferred if not expired(candidate))
        if selected is None and not current_deferred:
            return None
        batch = _ContextualReviewBatch(object(), current_deferred, still_authorized, current_time)
        with self._contextual_review_lock:
            if selected is None:
                self._contextual_review[uid, _TURN_REVIEW] = batch
                return None
            if self._suggested_this_session.get(uid):
                return None
            self._suggested_this_session[uid] = True
            self._pending[uid] = {
                "kind": "contextual",
                "unpresented": True,
                "key": selected.key,
                "spoken_text": selected.spoken_text,
                "suggested_action": selected.suggested_action,
                "candidate": selected,
                "still_authorized": still_authorized,
                "current_time": current_time,
                "review_batch_token": batch.token,
            }
            self._contextual_review[uid, _TURN_REVIEW] = batch
        return selected.key, selected.spoken_text

    def update_calendar_review(
        self,
        user_id: str,
        candidate: ProactiveCandidate | None,
        *,
        still_authorized: Callable[[ProactiveCandidate], bool],
    ) -> None:
        """Replace the last passive calendar observation for this owner."""
        uid = self._valid_user(user_id)
        if uid is None:
            return
        if candidate is not None and (
            candidate.user_id != uid
            or candidate.expires_at is None
            or not self._contextual_authorized(candidate, still_authorized)
        ):
            candidate = None
        with self._contextual_review_lock:
            if candidate is not None:
                self._contextual_review[uid, _CALENDAR_REVIEW] = _ContextualReviewBatch(
                    object(), (candidate,), still_authorized, _utc_now
                )
            else:
                self._contextual_review.pop((uid, _CALENDAR_REVIEW), None)

    def review_deferred_contextual(
        self,
        user_id: str | None,
        *,
        can_review: Callable[[], bool] | None = None,
        is_current_visit: Callable[[], bool] = lambda: True,
    ) -> tuple[str, ...]:
        """Read held advice for a validated owner without using an interruption slot."""
        uid = self._valid_user(user_id)
        if uid is None or not is_current_visit():
            return ()
        collections = ((uid, _TURN_REVIEW), (uid, _CALENDAR_REVIEW))
        with self._contextual_review_lock:
            snapshots = tuple(self._contextual_review.get(key) for key in collections)
        reviewed = []
        for collection, batch in zip(collections, snapshots, strict=True):
            if batch is None:
                continue
            eligible_candidates: list[ProactiveCandidate] = []
            for candidate in batch.candidates:
                if not is_current_visit():
                    return ()
                expires_at = candidate.expires_at
                if expires_at is None or batch.current_time() >= expires_at:
                    continue
                if self.is_dismissed(candidate.key, uid):
                    continue
                if not is_current_visit():
                    return ()
                if not self._contextual_slot(uid, key=candidate.interruption_key, for_review=True):
                    continue
                if not is_current_visit():
                    return ()
                if can_review is not None and not can_review():
                    return ()
                if not is_current_visit():
                    return ()
                if batch.current_time() >= expires_at:
                    continue
                if self._contextual_authorized(candidate, batch.guard):
                    eligible_candidates.append(candidate)
            reviewed.append((collection, batch, tuple(eligible_candidates)))
        if not is_current_visit():
            return ()
        if can_review is not None and any(current for _, _, current in reviewed):
            if not can_review():
                return ()
            # The final owner policy lookup can outlive a candidate's source grant.
            for index, (collection, batch, eligible) in enumerate(reviewed):
                authorized = []
                for candidate in eligible:
                    if not is_current_visit():
                        return ()
                    expires_at = candidate.expires_at
                    if (
                        expires_at is not None
                        and batch.current_time() < expires_at
                        and self._contextual_authorized(candidate, batch.guard)
                    ):
                        authorized.append(candidate)
                reviewed[index] = (collection, batch, tuple(authorized))
        # Another session can present or dismiss advice during the final
        # policy or source check. Recheck both before exposing it in review.
        for index, (collection, batch, eligible) in enumerate(reviewed):
            available = []
            for candidate in eligible:
                if not is_current_visit():
                    return ()
                if not self._contextual_slot(uid, key=candidate.interruption_key, for_review=True):
                    continue
                if not is_current_visit():
                    return ()
                if not self.is_dismissed(candidate.key, uid):
                    available.append(candidate)
            reviewed[index] = (collection, batch, tuple(available))
        if not is_current_visit():
            return ()
        candidates: list[tuple[ProactiveCandidate, Callable[[], datetime]]] = []
        with self._contextual_review_lock:
            for collection, batch, current in reviewed:
                if self._contextual_review.get(collection) is not batch:
                    continue
                if current != batch.candidates:
                    # Pruning preserves the identity of the pending interruption's collection.
                    self._contextual_review[collection] = replace(batch, candidates=current)
                candidates.extend((candidate, batch.current_time) for candidate in current)
        candidates.sort(key=lambda entry: (-entry[0].score, entry[0].key))
        # A later source authorization may have outlasted an earlier candidate.
        seen: set[str] = set()
        messages: list[str] = []
        for candidate, current_time in candidates:
            key = candidate.interruption_key
            if (
                key in seen
                or candidate.expires_at is None
                or current_time() >= candidate.expires_at
            ):
                continue
            seen.add(key)
            messages.append(candidate.spoken_text)
            if len(messages) == _MAX_CONTEXTUAL_REVIEW_ITEMS:
                break
        return tuple(messages)

    def handle_yes(self, user_id: str | None) -> str:
        """Accept *user_id*'s pending suggestion; return truthful TTS text.

        Compatibility wrapper over :meth:`accept_pending`.  The text never says
        an automation was set up: no owner-aware executable automation runtime
        exists yet (PRX-03), so acceptance saves a verified draft only.
        """
        return self.accept_pending(user_id).message

    def accept_pending(self, user_id: str | None) -> SuggestionAcceptance:
        """Accept *user_id*'s pending suggestion and return a structured outcome.

        No-op when *user_id* is invalid or has no pending suggestion; another
        user's pending state is never consumed.  An automation suggestion is
        persisted as an inactive, owner-scoped draft and read back before the
        outcome reports ``draft_saved``.  Invalid schedules, unreadable stores,
        and write or read-back failures report ``failed`` and never claim that
        anything will run.
        """
        uid = self._valid_user(user_id)
        if uid is None:
            return SuggestionAcceptance(AcceptanceStatus.NO_PENDING, _NO_PENDING_TEXT)
        pending = self._current_pending(uid, consume=True)
        if pending is None:
            # F5: after a restart, process memory is gone.  Only an
            # unconfirmed save this owner was explicitly told to retry is
            # recovered, from the durable owner-scoped journal.
            pending = self._recover_unconfirmed(uid)
        if pending is None:
            return SuggestionAcceptance(AcceptanceStatus.NO_PENDING, _NO_PENDING_TEXT)
        if pending.get("kind") == "contextual":
            return SuggestionAcceptance(AcceptanceStatus.NOTED, "Okay, noted.", owner_user_id=uid)

        draft = pending.get("draft") or _draft_from_pending(pending, uid)
        if draft is None:
            logger.info("suggestions: pending suggestion had no valid schedule")
            return SuggestionAcceptance(
                AcceptanceStatus.FAILED,
                _INVALID_SCHEDULE_TEXT,
                owner_user_id=uid,
                reason="invalid_schedule",
            )
        try:
            draft_id = self._persist_draft(draft)
        except _DraftPersistenceError as exc:
            # Keep the suggestion pending with the same draft so a retry
            # reconciles by suggestion_id instead of creating a duplicate.
            self._pending[uid] = {**pending, "draft": draft}
            if exc.committed:
                logger.warning("suggestions: automation draft save unconfirmed (%s)", exc.reason)
                self._journal_unconfirmed(uid, {**pending, "draft": draft})
                return SuggestionAcceptance(
                    AcceptanceStatus.SAVE_UNCONFIRMED,
                    _SAVE_UNCONFIRMED_TEXT,
                    draft_id=draft["draft_id"],
                    owner_user_id=uid,
                    trigger=draft["trigger"],
                    action=draft["action"],
                    approval=draft["approval"],
                    verifier=draft["verifier"],
                    reason=exc.reason,
                )
            logger.warning("suggestions: automation draft not saved (%s)", exc.reason)
            return SuggestionAcceptance(
                AcceptanceStatus.FAILED,
                _PERSISTENCE_FAILED_TEXT,
                owner_user_id=uid,
                trigger=draft["trigger"],
                action=draft["action"],
                reason=exc.reason,
            )
        logger.info("suggestions: automation draft saved")
        self._clear_unconfirmed(uid, pending.get("suggestion_id"))
        return SuggestionAcceptance(
            AcceptanceStatus.DRAFT_SAVED,
            _DRAFT_SAVED_TEXT,
            draft_id=draft_id,
            owner_user_id=uid,
            trigger=draft["trigger"],
            action=draft["action"],
            approval=draft["approval"],
            verifier=draft["verifier"],
            activation=draft["activation"],
        )

    # ------------------------------------------------------------------
    # Durable unconfirmed-save journal (F5)
    # ------------------------------------------------------------------

    @property
    def _journal_path(self) -> Path:
        path = self._automations_path
        return path.with_name(f"{path.stem}.unconfirmed.json")

    def _read_journal_locked(self) -> dict[str, Any] | None:
        """Return the journal map, ``{}`` when absent, ``None`` when unreadable."""
        path = self._journal_path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        users = data.get(_DISMISSED_USERS_KEY) if isinstance(data, dict) else None
        return users if isinstance(users, dict) else None

    def _write_journal_locked(self, users: dict[str, Any]) -> None:
        path = self._journal_path
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps({_DISMISSED_USERS_KEY: users}, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

    def _journal_unconfirmed(self, uid: str, pending: dict[str, Any]) -> None:
        """Durably record an unconfirmed save so a fresh engine can reconcile it."""
        entry = {
            "suggestion_id": pending.get("suggestion_id"),
            "key": pending.get("key"),
            "automation": pending.get("automation", ""),
            "entity_id": pending.get("entity_id"),
            "service": pending.get("service"),
            "start_hour": pending.get("start_hour"),
            "draft": pending.get("draft"),
            "recorded_at": time.time(),
        }
        with _store_lock(self._journal_path):
            users = self._read_journal_locked()
            if users is None:
                # Never overwrite an unreadable journal; the deterministic
                # suggestion identity still prevents a duplicate draft.
                logger.warning("suggestions: unconfirmed-save journal unreadable")
                return
            users[uid] = entry
            try:
                self._write_journal_locked(users)
            except OSError:
                logger.warning("suggestions: could not record unconfirmed save")

    def _clear_unconfirmed(self, uid: str, suggestion_id: object) -> None:
        if not self._journal_path.exists():
            return
        with _store_lock(self._journal_path):
            users = self._read_journal_locked()
            entry = users.get(uid) if users else None
            if not isinstance(entry, dict) or entry.get("suggestion_id") != suggestion_id:
                return
            users.pop(uid, None)  # type: ignore[union-attr]
            try:
                self._write_journal_locked(users)  # type: ignore[arg-type]
            except OSError:
                logger.warning("suggestions: could not clear unconfirmed save")

    def _recover_unconfirmed(self, uid: str) -> dict[str, Any] | None:
        """Rebuild *uid*'s pending retry from the journal, or ``None``.

        Only the owner's own entry is read, it expires after
        ``_UNCONFIRMED_RETRY_SECONDS``, and its draft must still be an
        inactive draft owned by *uid*.  Anything else is ignored.
        """
        if not self._journal_path.exists():
            return None
        with _store_lock(self._journal_path):
            users = self._read_journal_locked()
        entry = users.get(uid) if users else None
        if not isinstance(entry, dict):
            return None
        draft = entry.get("draft")
        recorded = entry.get("recorded_at")
        if (
            not isinstance(draft, dict)
            or draft.get("user_id") != uid
            or draft.get("activation") != "inactive"
            or draft.get("suggestion_id") != entry.get("suggestion_id")
            or not isinstance(recorded, int | float)
            or time.time() - float(recorded) > _UNCONFIRMED_RETRY_SECONDS
        ):
            return None
        return {
            "kind": "automation",
            "suggestion_id": entry.get("suggestion_id"),
            "key": entry.get("key"),
            "spoken_text": None,
            "automation": entry.get("automation", ""),
            "entity_id": entry.get("entity_id"),
            "service": entry.get("service"),
            "start_hour": entry.get("start_hour"),
            "draft": draft,
        }

    def _persist_draft(self, draft: dict[str, Any]) -> str:
        """Append *draft* atomically, verify by readback, return its draft ID.

        The read-modify-write is serialized per store path so concurrent
        acceptances in one process cannot overwrite each other's drafts.  An
        existing record for the same owner and suggestion is reconciled
        instead of duplicated.
        """
        path = self._automations_path
        with _store_lock(path):
            return self._persist_draft_locked(path, draft)

    def _persist_draft_locked(self, path: Path, draft: dict[str, Any]) -> str:
        entries: list[Any] = []
        if path.exists():
            try:
                text = path.read_text(encoding="utf-8")
                raw = json.loads(text) if text.strip() else []
            except (OSError, ValueError) as exc:
                # A corrupt or unreadable store must never be overwritten.
                raise _DraftPersistenceError("store_unreadable") from exc
            if not isinstance(raw, list):
                raise _DraftPersistenceError("store_unreadable")
            entries = raw
        existing = _matching_draft(entries, draft)
        if existing is not None:
            return str(existing.get("draft_id") or draft["draft_id"])
        entries.append(draft)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(entries, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise _DraftPersistenceError("write_failed") from exc
        # The replace committed: from here on, failures are "unconfirmed",
        # never "nothing was saved".
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _DraftPersistenceError("readback_failed", committed=True) from exc
        if not isinstance(saved, list):
            raise _DraftPersistenceError("readback_malformed", committed=True)
        if _matching_draft(saved, draft) is None:
            raise _DraftPersistenceError("readback_mismatch", committed=True)
        return str(draft["draft_id"])

    def handle_dismiss(self, user_id: str | None) -> str:
        """Dismiss *user_id*'s pending suggestion for 30 days.

        Returns a confirmation string suitable for TTS.  No-op when *user_id*
        is invalid or has no pending suggestion — another user's pending state
        is never consumed, and the dismissal only applies to *user_id*.
        """
        uid = self._valid_user(user_id)
        if uid is None:
            return "No pending suggestion."
        pending = self._current_pending(uid, consume=True)
        if pending is None:
            return "No pending suggestion."

        if not self._save_dismissed(uid, pending["key"]):
            return "I couldn't confirm that I saved that dismissal."
        logger.info("suggestions: dismissal saved")

        return "Got it, I won't suggest that again for a while."

    def reset_session(self, user_id: str | None) -> None:
        """Clear the one-per-session flag for *user_id* (e.g. on a new session)."""
        uid = self._valid_user(user_id)
        if uid is not None:
            self._suggested_this_session.pop(uid, None)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load_dismissed_all(self) -> dict[str, dict[str, float]]:
        """Load the full per-user dismissal map, migrating the legacy format.

        Legacy flat files (``{"<key>": ts}``) predate per-user scoping and are
        attributed to the ``"default"`` user rather than shared across users.
        """
        try:
            contents = self._dismissed_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        return parse_dismissals(json.loads(contents))

    def _save_dismissed(self, user_id: str, key: str) -> bool:
        try:
            with file_transaction(self._dismissed_path):
                all_users = self._load_dismissed_all()
                dismissed = all_users.setdefault(user_id, {})
                now = time.time()
                dismissed[key] = max(dismissed.get(key, now), now)
                atomic_write_text(
                    self._dismissed_path,
                    json.dumps({_DISMISSED_USERS_KEY: all_users}, indent=2),
                )
                if self._load_dismissed_all() != all_users:
                    logger.warning("Could not confirm dismissed suggestions readback")
                    return False
        except (OSError, OverflowError, TypeError, ValueError) as exc:
            logger.warning("Could not save dismissed suggestions: %s", type(exc).__name__)
            return False
        return True


# ------------------------------------------------------------------
# Module-level helpers
# ------------------------------------------------------------------


def _matching_draft(entries: list[Any], draft: dict[str, Any]) -> dict[str, Any] | None:
    """Return the stored record for the same owner and draft or suggestion."""
    for item in entries:
        if not isinstance(item, dict) or item.get("user_id") != draft["user_id"]:
            continue
        if item.get("draft_id") == draft["draft_id"]:
            return item
        if draft.get("suggestion_id") and item.get("suggestion_id") == draft["suggestion_id"]:
            return item
    return None


def _draft_from_pending(pending: dict[str, Any], user_id: str) -> dict[str, Any] | None:
    """Build an inactive owner-scoped draft, or ``None`` for an invalid schedule."""
    entity_id = pending.get("entity_id")
    service = pending.get("service")
    hour = pending.get("start_hour")
    if not (entity_id and service) or hour is None:
        parts = str(pending.get("automation") or "").split()
        if len(parts) >= 5:
            service, entity_id = parts[1], parts[2]
            with contextlib.suppress(ValueError, IndexError):
                hour = int(parts[-1].split(":")[0])
    if (
        not isinstance(entity_id, str)
        or not _ENTITY_ID_PATTERN.fullmatch(entity_id)
        or not isinstance(service, str)
        or not _SERVICE_PATTERN.fullmatch(service)
        or isinstance(hour, bool)
        or not isinstance(hour, int)
        or not 0 <= hour <= 23
    ):
        return None
    return {
        # Legacy readers rely on key/automation/user_id/created_at.
        "key": pending["key"],
        "automation": pending.get("automation", ""),
        "user_id": user_id,
        "created_at": time.time(),
        "draft_id": f"draft-{uuid.uuid4()}",
        "suggestion_id": pending.get("suggestion_id"),
        "status": "draft",
        "activation": "inactive",
        # Wall-clock schedules need the owner's IANA timezone when activated;
        # a draft does not guess one.
        "trigger": {"type": "daily_time", "hour": hour, "minute": 0, "timezone": None},
        "action": {
            "domain": entity_id.split(".", 1)[0],
            "service": service,
            "entity_id": entity_id,
        },
        "approval": "required_before_activation",
        "verifier": "home_assistant_state_readback",
        "saved_at": datetime.now(UTC).isoformat(),
    }


def _suggestion_id(user_id: str, key: str, pattern: dict[str, Any]) -> str:
    """Deterministic identity of one owner's acceptance of one suggestion (F5)."""
    material = json.dumps(
        {
            "user_id": user_id,
            "key": key,
            "automation": pattern.get("suggested_automation", ""),
            "start_hour": pattern.get("start_hour"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "suggestion-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _pattern_key(pattern: dict[str, Any]) -> str:
    """Derive a stable string key from a pattern result dict."""
    entity_id: str = pattern.get("entity_id", "")
    service: str = pattern.get("service", "")
    if not entity_id or not service:
        # Fall back to parsing suggested_automation
        # Format: "Automate: turn_on light.kitchen_ceiling daily at 07:00"
        parts = (pattern.get("suggested_automation") or "").split()
        if len(parts) >= 3:
            service = parts[1]
            entity_id = parts[2]
    return f"{entity_id}:{service}"


def _build_spoken_text(pattern: dict[str, Any]) -> str:
    """Build a natural-language suggestion from a pattern result dict."""
    entity_id: str = pattern.get("entity_id", "")
    service: str = pattern.get("service", "")
    start_hour = pattern.get("start_hour")

    if not entity_id or not service or start_hour is None:
        # Fall back to parsing suggested_automation
        automation = pattern.get("suggested_automation", "")
        parts = automation.split()
        # "Automate: turn_on light.kitchen_ceiling daily at 07:00"
        if len(parts) >= 5:
            service = parts[1]
            entity_id = parts[2]
            try:
                start_hour = int(parts[-1].split(":")[0])
            except (ValueError, IndexError):
                start_hour = 0

    # "light.kitchen_ceiling" → "kitchen ceiling"
    if "." in entity_id:
        entity_name = entity_id.split(".", 1)[1].replace("_", " ")
    else:
        entity_name = entity_id.replace("_", " ")

    # "turn_on" → "turn on"
    friendly_service = service.replace("_", " ")

    # 7 → "7am", 14 → "2pm", 0 → "midnight", 12 → "noon"
    hour_int = int(start_hour) if start_hour is not None else 0
    if hour_int == 0:
        time_label = "midnight"
    elif hour_int < 12:
        time_label = f"{hour_int}am"
    elif hour_int == 12:
        time_label = "noon"
    else:
        time_label = f"{hour_int - 12}pm"

    return (
        f"I noticed you {friendly_service} the {entity_name} at {time_label} most days. "
        f"Want me to automate that?"
    )
