"""Owner-scoped permission gate for unattended proactive work (PRX-02).

In-conversation contextual suggestions are governed by the owner's
``proactive_assistance`` preference (``rex.context.privacy``).  Work that runs
without a live request is a separate, stricter decision.  Three kinds exist:

* ``monitor``: read an authorized source in the background (calendar,
  weather, Home Assistant state, host health...).
* ``notify``: deliver a message out of turn to one of the owner's own private
  channels (``desktop``, ``mobile``).
* ``act``: perform a pre-approved, bounded action class (for example
  ``home_assistant.light``) without a new prompt.

Each needs its own explicit grant, issued only by the owner.  A suggestion,
calendar entry, inferred habit, repeated approval, admin role, or household
membership never creates one.  Missing or unreadable grant data means deny.

Decisions are made twice: at trigger time (:meth:`UnattendedAuthority.check`)
and again at the action boundary (:meth:`UnattendedAuthority.recheck`), which
compares the store revision captured at admission with the current one so a
grant revoked, expired, or paused while work was queued, running, or waiting
for approval stops it.  ``location`` monitoring additionally requires the
owner's live ``location_assist`` grant; disclosure to another person is never
an unattended channel.

Audit records are content-free: grant IDs, kinds, sources, decision and
reason codes, never source data or message text.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rex.file_transactions import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    FileLockTimeoutError,
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.identity import validate_user_id
from rex.runtime_paths import user_data_dir

logger = logging.getLogger(__name__)

_LEGACY_SCHEMA_VERSION = 1
_BOUND_SCHEMA_VERSION = 2
_SCHEDULED_WORKFLOW = "scheduled_workflow"
_LIGHT_ACTION = "home_assistant.light"
_SCHEDULED_LIGHT_LIFETIME = timedelta(hours=24)
_CALENDAR_SOURCE = "calendar"
_CALENDAR_CONSENT_LIFETIME = timedelta(hours=24)
MAX_GRANT_LIFETIME = timedelta(days=365)
_TOKEN_PATTERN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_.-")
OWNER_CHANNELS = frozenset({"desktop", "mobile"})


class UnattendedKind(StrEnum):
    MONITOR = "monitor"
    NOTIFY = "notify"
    ACT = "act"


class GateDecision(StrEnum):
    ALLOW = "allow"
    DEFER = "defer"  # allowed later, for example after quiet hours
    DENY = "deny"


def _token(value: str, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    token = value.strip().lower()
    if not token or len(token) > 64 or not set(token) <= _TOKEN_PATTERN_CHARS:
        raise ValueError(f"{name} is invalid")
    return token


def _aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class UnattendedGrant:
    grant_id: str
    owner_user_id: str
    kind: UnattendedKind
    source: str
    channel: str | None
    action_class: str | None
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    binding_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner_user_id", validate_user_id(self.owner_user_id))
        object.__setattr__(self, "kind", UnattendedKind(self.kind))
        object.__setattr__(self, "source", _token(self.source, "source"))
        object.__setattr__(self, "created_at", _aware(self.created_at, "created_at"))
        object.__setattr__(self, "expires_at", _aware(self.expires_at, "expires_at"))
        if self.revoked_at is not None:
            object.__setattr__(self, "revoked_at", _aware(self.revoked_at, "revoked_at"))
        if self.kind is UnattendedKind.NOTIFY:
            if self.channel not in OWNER_CHANNELS:
                raise ValueError("notify grants require an owner channel")
        elif self.channel is not None:
            raise ValueError("only notify grants name a channel")
        if self.kind is UnattendedKind.ACT:
            object.__setattr__(
                self, "action_class", _token(self.action_class or "", "action_class")
            )
        elif self.action_class is not None:
            raise ValueError("only act grants name an action class")
        if self.source == _SCHEDULED_WORKFLOW:
            if (
                self.kind is not UnattendedKind.ACT
                or self.action_class != _LIGHT_ACTION
                or not _valid_digest(self.binding_digest)
                or not isinstance(self.grant_id, str)
                or re.fullmatch(r"ugrant-[0-9a-f]{24}", self.grant_id) is None
                or not timedelta(0) < self.expires_at - self.created_at <= _SCHEDULED_LIGHT_LIFETIME
            ):
                raise ValueError("scheduled light grants require an exact bounded binding")
        elif self.binding_digest is not None and (
            self.source != _CALENDAR_SOURCE
            or not _valid_digest(self.binding_digest)
            or not _is_calendar_permission(self.kind, self.channel)
            or not timedelta(0) < self.expires_at - self.created_at <= _CALENDAR_CONSENT_LIFETIME
        ):
            raise ValueError("invalid exact calendar grant")

    def active(self, now: datetime) -> bool:
        return self.revoked_at is None and self.expires_at > now

    def to_json(self) -> dict[str, Any]:
        record = {
            "grant_id": self.grant_id,
            "kind": self.kind.value,
            "source": self.source,
            "channel": self.channel,
            "action_class": self.action_class,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
        }
        if self.binding_digest is not None:
            record["binding_digest"] = self.binding_digest
        return record


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _is_calendar_permission(kind: UnattendedKind, channel: str | None) -> bool:
    return (kind is UnattendedKind.MONITOR and channel is None) or (
        kind is UnattendedKind.NOTIFY and channel == "mobile"
    )


@dataclass(frozen=True, slots=True)
class QuietHours:
    start: time
    end: time
    timezone: str

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
            raise ValueError("quiet hours need a valid IANA timezone") from exc
        if self.start == self.end:
            raise ValueError("quiet hours must not be empty")

    def contains(self, now: datetime) -> bool:
        local = now.astimezone(ZoneInfo(self.timezone)).time()
        if self.start < self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end  # spans midnight


@dataclass(frozen=True, slots=True)
class OwnerState:
    owner_user_id: str
    revision: int = 0
    paused: bool = False
    quiet_hours: QuietHours | None = None
    grants: tuple[UnattendedGrant, ...] = ()


@dataclass(frozen=True, slots=True)
class ScheduledMonitoringStatus:
    expires_at: datetime | None
    paused: bool


def _active_scheduled_monitor(grant: UnattendedGrant, now: datetime) -> bool:
    return grant.kind is UnattendedKind.MONITOR and grant.source == "schedule" and grant.active(now)


def _scheduled_monitoring_status(state: OwnerState, now: datetime) -> ScheduledMonitoringStatus:
    expires_at = max(
        (grant.expires_at for grant in state.grants if _active_scheduled_monitor(grant, now)),
        default=None,
    )
    return ScheduledMonitoringStatus(expires_at, state.paused)


@dataclass(frozen=True, slots=True)
class GateResult:
    decision: GateDecision
    reason: str
    owner_user_id: str
    kind: UnattendedKind
    source: str
    grant_id: str | None = None
    revision: int | None = None

    @property
    def allowed(self) -> bool:
        return self.decision is GateDecision.ALLOW

    def audit_record(self) -> dict[str, object]:
        """Content-free diagnostics; never source data or message text."""
        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "kind": self.kind.value,
            "source": self.source,
            "grant_id": self.grant_id,
            "revision": self.revision,
        }


@dataclass(frozen=True, slots=True)
class UnattendedTicket:
    """Admission record for queued work; rechecked at the action boundary."""

    owner_user_id: str
    kind: UnattendedKind
    source: str
    channel: str | None
    action_class: str | None
    grant_id: str
    revision: int
    admitted_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    binding_digest: str | None = None


class UnattendedGrantStore:
    """Owner-scoped persistence of unattended grants and controls.

    Every read and every load/change/save transaction holds the owner file's
    cross-process lock (:func:`rex.file_transactions.file_transaction`), so
    independently constructed stores, threads, and processes serialize.
    Writes compare the on-disk revision with the one the change was derived
    from, write atomically, and accept the result only when the complete
    saved content reads back equal to what was committed.  A lock timeout,
    corrupt file, or readback mismatch raises and never overwrites state.
    """

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self._root = Path(root) if root is not None else None
        self._lock_timeout = lock_timeout

    def _path(self, owner: str) -> Path:
        parts: tuple[Path, ...]
        if self._root is not None:
            path = self._root / owner / "unattended_grants.json"
            parts = (path.parent,)
        else:
            path = user_data_dir(owner) / "proactivity" / "unattended_grants.json"
            parts = (path.parent.parent, path.parent)
        if any(is_redirected_path(part) for part in (*parts, path, lock_path_for(path))):
            raise ValueError("invalid unattended grant path")
        return path

    def load(self, owner_user_id: str) -> OwnerState:
        owner = validate_user_id(owner_user_id)
        path = self._path(owner)
        with file_transaction(path, timeout=self._lock_timeout):
            if self._path(owner) != path:
                raise ValueError("unattended grant path changed")
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                if self._path(owner) != path:
                    raise ValueError("unattended grant path changed") from None
                return OwnerState(owner)
            except (OSError, ValueError) as exc:
                raise ValueError("unattended grants are unreadable") from exc
            if self._path(owner) != path:
                raise ValueError("unattended grant path changed")
        return self._parse(owner, payload)

    @staticmethod
    def _parse(owner: str, payload: Any) -> OwnerState:
        if (
            not isinstance(payload, dict)
            or type(payload.get("version")) is not int
            or payload.get("version") not in {_LEGACY_SCHEMA_VERSION, _BOUND_SCHEMA_VERSION}
            or payload.get("owner_user_id") != owner
            or not isinstance(payload.get("revision"), int)
            or not isinstance(payload.get("paused"), bool)
            or not isinstance(payload.get("grants"), list)
        ):
            raise ValueError("unattended grants have an invalid schema or owner")
        quiet = payload.get("quiet_hours")
        quiet_hours = (
            QuietHours(
                time.fromisoformat(quiet["start"]),
                time.fromisoformat(quiet["end"]),
                quiet["timezone"],
            )
            if isinstance(quiet, dict)
            else None
        )
        grants = tuple(
            UnattendedGrant(
                grant_id=str(item["grant_id"]),
                owner_user_id=owner,
                kind=UnattendedKind(item["kind"]),
                source=item["source"],
                channel=item.get("channel"),
                action_class=item.get("action_class"),
                created_at=datetime.fromisoformat(item["created_at"]),
                expires_at=datetime.fromisoformat(item["expires_at"]),
                revoked_at=(
                    datetime.fromisoformat(item["revoked_at"]) if item.get("revoked_at") else None
                ),
                binding_digest=item.get("binding_digest"),
            )
            for item in payload["grants"]
        )
        if payload["version"] == _LEGACY_SCHEMA_VERSION and any(
            grant.binding_digest is not None for grant in grants
        ):
            raise ValueError("legacy unattended grants cannot carry exact bindings")
        return OwnerState(owner, payload["revision"], payload["paused"], quiet_hours, grants)

    @staticmethod
    def _payload(state: OwnerState) -> dict[str, Any]:
        return {
            "version": (
                _BOUND_SCHEMA_VERSION
                if any(grant.binding_digest is not None for grant in state.grants)
                else _LEGACY_SCHEMA_VERSION
            ),
            "owner_user_id": state.owner_user_id,
            "revision": state.revision,
            "paused": state.paused,
            "quiet_hours": (
                {
                    "start": state.quiet_hours.start.isoformat(),
                    "end": state.quiet_hours.end.isoformat(),
                    "timezone": state.quiet_hours.timezone,
                }
                if state.quiet_hours
                else None
            ),
            "grants": [grant.to_json() for grant in state.grants],
        }

    def save(self, state: OwnerState, *, expected_revision: int) -> OwnerState:
        """Compare-and-swap: write *state* only if disk still holds *expected_revision*."""
        owner = validate_user_id(state.owner_user_id)
        if state.revision != expected_revision + 1:
            raise ValueError("revision must advance by exactly one")
        path = self._path(owner)
        payload = self._payload(state)
        with file_transaction(path, timeout=self._lock_timeout):
            if self.load(owner).revision != expected_revision:
                raise OSError("unattended grants changed concurrently")
            if self._path(owner) != path:
                raise ValueError("unattended grant path changed")
            atomic_write_text(path, json.dumps(payload, indent=2))
            saved = self.load(owner)
        if self._payload(saved) != payload:
            raise OSError("unattended grants did not read back as committed")
        return saved

    def _apply(self, current: OwnerState, change: Any) -> OwnerState:
        """Derive the next state; a seam for deterministic interleaving tests."""
        updated = change(current)
        if not isinstance(updated, OwnerState) or updated.owner_user_id != current.owner_user_id:
            raise ValueError("change must return the same owner's state")
        return updated

    def mutate(self, owner_user_id: str, change: Any) -> OwnerState:
        """Apply *change* to the freshest state inside one cross-process transaction."""
        owner = validate_user_id(owner_user_id)
        path = self._path(owner)
        with file_transaction(path, timeout=self._lock_timeout):
            current = self.load(owner)
            updated = self._apply(current, change)
            if self._path(owner) != path:
                raise ValueError("unattended grant path changed")
            return self.save(
                replace(updated, revision=current.revision + 1),
                expected_revision=current.revision,
            )


class UnattendedAuthority:
    """Grant, revoke, pause, and decide unattended proactive work."""

    def __init__(
        self,
        store: UnattendedGrantStore | None = None,
        *,
        location_grants: Any = None,
        clock=lambda: datetime.now(UTC),
    ) -> None:
        self._store = store or UnattendedGrantStore()
        self._location_grants = location_grants
        self._clock = clock

    def _now(self) -> datetime:
        return _aware(self._clock(), "clock")

    @staticmethod
    def _require_owner(owner_user_id: str, actor_user_id: str) -> str:
        owner = validate_user_id(owner_user_id)
        if validate_user_id(actor_user_id) != owner:
            raise PermissionError("owner authorization required")
        return owner

    # -- owner controls -------------------------------------------------

    def grant(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        kind: UnattendedKind | str,
        source: str,
        lifetime: timedelta,
        channel: str | None = None,
        action_class: str | None = None,
    ) -> UnattendedGrant:
        owner = self._require_owner(owner_user_id, actor_user_id)
        if lifetime <= timedelta(0) or lifetime > MAX_GRANT_LIFETIME:
            raise ValueError("grant lifetime is out of bounds")
        now = self._now()
        grant = UnattendedGrant(
            grant_id=f"ugrant-{secrets.token_hex(12)}",
            owner_user_id=owner,
            kind=UnattendedKind(kind),
            source=source,
            channel=channel,
            action_class=action_class,
            created_at=now,
            expires_at=now + lifetime,
        )
        self._store.mutate(owner, lambda state: replace(state, grants=(*state.grants, grant)))
        logger.info("proactivity: unattended %s grant issued", grant.kind.value)
        return grant

    def revoke(self, *, owner_user_id: str, actor_user_id: str, grant_id: str) -> bool:
        owner = self._require_owner(owner_user_id, actor_user_id)
        now = self._now()
        found = {"hit": False}

        def change(state: OwnerState) -> OwnerState:
            grants = []
            for grant in state.grants:
                if grant.grant_id == grant_id and grant.revoked_at is None:
                    found["hit"] = True
                    grant = replace(grant, revoked_at=now)
                grants.append(grant)
            return replace(state, grants=tuple(grants))

        self._store.mutate(owner, change)
        return found["hit"]

    def set_calendar_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        kind: UnattendedKind,
        binding_digest: str | None,
        allowed: bool,
        require_current_consent: Callable[[], None],
    ) -> datetime | None:
        """Set one calendar permission for the reviewed local feed."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        channel = "mobile" if kind is UnattendedKind.NOTIFY else None
        if (
            type(allowed) is not bool
            or not _is_calendar_permission(kind, channel)
            or (allowed and not _valid_digest(binding_digest))
        ):
            raise ValueError("invalid calendar consent")

        def change(state: OwnerState) -> OwnerState:
            require_current_consent()
            now = self._now()
            if allowed and state.paused:
                raise PermissionError("unattended work is paused")
            grants = []
            existing = None
            for grant in state.grants:
                if (
                    grant.source == _CALENDAR_SOURCE
                    and grant.kind is kind
                    and grant.channel == channel
                ):
                    if grant.active(now):
                        if (
                            allowed
                            and grant.binding_digest == binding_digest
                            and grant.created_at <= now
                        ):
                            existing = grant
                        else:
                            grant = replace(grant, revoked_at=now)
                grants.append(grant)
            if allowed and existing is None:
                grants.append(
                    UnattendedGrant(
                        grant_id=f"ugrant-{secrets.token_hex(12)}",
                        owner_user_id=owner,
                        kind=kind,
                        source=_CALENDAR_SOURCE,
                        channel=channel,
                        action_class=None,
                        created_at=now,
                        expires_at=now + _CALENDAR_CONSENT_LIFETIME,
                        binding_digest=binding_digest,
                    )
                )
            return replace(state, grants=tuple(grants))

        state = self._store.mutate(owner, change)
        return self._calendar_consent_expiry(state, self._now(), kind, binding_digest)

    @staticmethod
    def _calendar_consent_expiry(
        state: OwnerState, now: datetime, kind: UnattendedKind, binding_digest: str | None
    ) -> datetime | None:
        return max(
            (
                grant.expires_at
                for grant in state.grants
                if grant.source == _CALENDAR_SOURCE
                and grant.kind is kind
                and binding_digest is not None
                and grant.binding_digest == binding_digest
                and grant.created_at <= now
                and grant.active(now)
            ),
            default=None,
        )

    def calendar_consent_status(
        self, owner_user_id: str, *, actor_user_id: str, binding_digest: str | None
    ) -> tuple[datetime | None, datetime | None, bool]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        state = self._store.load(owner)
        now = self._now()
        return (
            self._calendar_consent_expiry(state, now, UnattendedKind.MONITOR, binding_digest),
            self._calendar_consent_expiry(state, now, UnattendedKind.NOTIFY, binding_digest),
            state.paused,
        )

    def grant_scheduled_light(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        binding_digest: str,
        first_run: datetime,
        require_current_consent: Callable[[], None],
    ) -> UnattendedGrant:
        """Record separate consent from a trusted owner caller for a reviewed binding."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        first_run = _aware(first_run, "first_run")

        def change(state: OwnerState) -> OwnerState:
            if state.paused:
                raise PermissionError("unattended work is paused")
            if not _valid_digest(binding_digest):
                raise ValueError("scheduled light grants require an exact bounded binding")
            require_current_consent()
            now = self._now()
            if not now < first_run < now + _SCHEDULED_LIGHT_LIFETIME:
                raise ValueError("The first run must be in the future and before consent expires")
            candidate = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.ACT,
                source=_SCHEDULED_WORKFLOW,
                channel=None,
                action_class=_LIGHT_ACTION,
                created_at=now,
                expires_at=now + _SCHEDULED_LIGHT_LIFETIME,
                binding_digest=binding_digest,
            )
            return replace(state, grants=(*state.grants, candidate))

        saved = self._store.mutate(owner, change)
        logger.info("proactivity: exact scheduled light grant issued")
        return saved.grants[-1]

    def set_paused(self, *, owner_user_id: str, actor_user_id: str, paused: bool) -> bool:
        owner = self._require_owner(owner_user_id, actor_user_id)
        if not isinstance(paused, bool):
            raise ValueError("paused must be boolean")
        return self._store.mutate(owner, lambda s: replace(s, paused=paused)).paused

    def set_quiet_hours(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        quiet_hours: QuietHours | None,
    ) -> QuietHours | None:
        owner = self._require_owner(owner_user_id, actor_user_id)
        return self._store.mutate(owner, lambda s: replace(s, quiet_hours=quiet_hours)).quiet_hours

    def list_grants(self, owner_user_id: str, *, actor_user_id: str) -> list[dict[str, Any]]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        now = self._now()
        return [
            {**grant.to_json(), "active": grant.active(now)}
            for grant in self._store.load(owner).grants
        ]

    def scheduled_monitoring_status(
        self, owner_user_id: str, *, actor_user_id: str
    ) -> ScheduledMonitoringStatus:
        owner = self._require_owner(owner_user_id, actor_user_id)
        return _scheduled_monitoring_status(self._store.load(owner), self._now())

    def set_scheduled_monitoring(
        self, *, owner_user_id: str, actor_user_id: str, allowed: bool
    ) -> ScheduledMonitoringStatus:
        """Set the owner's explicit 24-hour consent for the schedule monitor source only."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        if type(allowed) is not bool:
            raise ValueError("scheduled monitoring decision must be boolean")

        def change(state: OwnerState) -> OwnerState:
            now = self._now()
            if allowed:
                if state.paused:
                    raise PermissionError("unattended work is paused")
                if any(_active_scheduled_monitor(grant, now) for grant in state.grants):
                    return state
                grant = UnattendedGrant(
                    grant_id=f"ugrant-{secrets.token_hex(12)}",
                    owner_user_id=owner,
                    kind=UnattendedKind.MONITOR,
                    source="schedule",
                    channel=None,
                    action_class=None,
                    created_at=now,
                    expires_at=now + timedelta(hours=24),
                )
                return replace(state, grants=(*state.grants, grant))
            return replace(
                state,
                grants=tuple(
                    (
                        replace(grant, revoked_at=now)
                        if _active_scheduled_monitor(grant, now)
                        else grant
                    )
                    for grant in state.grants
                ),
            )

        saved = self._store.mutate(owner, change)
        return _scheduled_monitoring_status(saved, self._now())

    # -- decisions ------------------------------------------------------

    def check(
        self,
        owner_user_id: str,
        kind: UnattendedKind | str,
        source: str,
        *,
        channel: str | None = None,
        action_class: str | None = None,
        urgent: bool = False,
    ) -> GateResult:
        """Decide unattended work at trigger time.  Every failure denies."""
        try:
            owner = validate_user_id(owner_user_id)
            work_kind = UnattendedKind(kind)
            work_source = _token(source, "source")
            work_action = _token(action_class, "action_class") if action_class else None
        except ValueError:
            return GateResult(
                GateDecision.DENY,
                "invalid_request",
                str(owner_user_id),
                UnattendedKind.MONITOR,
                str(source)[:64],
            )
        result = self._decide(owner, work_kind, work_source, channel, work_action, urgent)
        logger.info(
            "proactivity: unattended %s %s (%s)",
            result.kind.value,
            result.decision.value,
            result.reason,
        )
        return result

    def _decide(
        self,
        owner: str,
        kind: UnattendedKind,
        source: str,
        channel: str | None,
        action_class: str | None,
        urgent: bool,
        *,
        binding_digest: str | None = None,
        grant_id: str | None = None,
    ) -> GateResult:
        def deny(reason: str, revision: int | None = None) -> GateResult:
            return GateResult(GateDecision.DENY, reason, owner, kind, source, revision=revision)

        try:
            state = self._store.load(owner)
        except FileLockTimeoutError:
            return deny("grants_busy")
        except (ValueError, OSError, KeyError, TypeError):
            return deny("grants_unreadable")
        if state.paused:
            return deny("paused", state.revision)
        if kind is UnattendedKind.NOTIFY and channel not in OWNER_CHANNELS:
            # Out-of-turn delivery goes only to the owner's private channels;
            # disclosure to anyone else is never unattended.
            return deny("channel_not_owner_private", state.revision)
        if source == "location" and not self._location_assist(owner):
            return deny("location_assist_not_granted", state.revision)
        now = self._now()
        for grant in state.grants:
            if (
                grant.kind is kind
                and grant.source == source
                and grant.channel == (channel if kind is UnattendedKind.NOTIFY else None)
                and grant.action_class == (action_class if kind is UnattendedKind.ACT else None)
                and grant.binding_digest == binding_digest
                and (grant_id is None or grant.grant_id == grant_id)
                and (binding_digest is None or grant.created_at <= now)
                and grant.active(now)
            ):
                if (
                    (kind is UnattendedKind.NOTIFY or source == _SCHEDULED_WORKFLOW)
                    and not urgent
                    and state.quiet_hours is not None
                    and state.quiet_hours.contains(now)
                ):
                    return GateResult(
                        GateDecision.DEFER,
                        "quiet_hours",
                        owner,
                        kind,
                        source,
                        grant.grant_id,
                        state.revision,
                    )
                return GateResult(
                    GateDecision.ALLOW,
                    "granted",
                    owner,
                    kind,
                    source,
                    grant.grant_id,
                    state.revision,
                )
        return deny("no_active_grant", state.revision)

    def _location_assist(self, owner: str) -> bool:
        if self._location_grants is None:
            return False
        try:
            return bool(self._location_grants.is_assist_enabled(owner))
        except Exception:  # noqa: BLE001 - any failure denies
            return False

    def admit(
        self,
        owner_user_id: str,
        kind: UnattendedKind | str,
        source: str,
        *,
        channel: str | None = None,
        action_class: str | None = None,
    ) -> tuple[GateResult, UnattendedTicket | None]:
        """Check at trigger time and, when allowed, return a ticket to recheck."""
        result = self.check(owner_user_id, kind, source, channel=channel, action_class=action_class)
        return self._admission(result, channel, action_class)

    def admit_calendar(
        self, owner: str, kind: UnattendedKind, binding_digest: str
    ) -> tuple[GateResult, UnattendedTicket | None]:
        channel = "mobile" if kind is UnattendedKind.NOTIFY else None
        result = self._check_calendar(owner, kind, channel, binding_digest)
        return self._admission(result, channel, None, binding_digest)

    def _check_calendar(
        self,
        owner: str,
        kind: UnattendedKind,
        channel: str | None,
        binding_digest: str,
        *,
        grant_id: str | None = None,
    ) -> GateResult:
        try:
            owner = validate_user_id(owner)
            if not _valid_digest(binding_digest) or not _is_calendar_permission(kind, channel):
                raise ValueError("invalid calendar binding")
        except ValueError:
            return GateResult(GateDecision.DENY, "invalid_request", owner, kind, _CALENDAR_SOURCE)
        return self._decide(
            owner,
            kind,
            _CALENDAR_SOURCE,
            channel,
            None,
            False,
            binding_digest=binding_digest,
            grant_id=grant_id,
        )

    def _check_scheduled_light(self, owner: str, grant_id: str, binding_digest: str) -> GateResult:
        try:
            owner = validate_user_id(owner)
            if (
                not _valid_digest(binding_digest)
                or not isinstance(grant_id, str)
                or re.fullmatch(r"ugrant-[0-9a-f]{24}", grant_id) is None
            ):
                raise ValueError("invalid scheduled light binding")
        except ValueError:
            return GateResult(
                GateDecision.DENY, "invalid_request", owner, UnattendedKind.ACT, _SCHEDULED_WORKFLOW
            )
        return self._decide(
            owner,
            UnattendedKind.ACT,
            _SCHEDULED_WORKFLOW,
            None,
            _LIGHT_ACTION,
            False,
            binding_digest=binding_digest,
            grant_id=grant_id,
        )

    def scheduled_light_consent_deadlines(self, owner: str) -> dict[tuple[str, str], datetime]:
        """Read one owner consent snapshot for task lists, regardless of quiet hours."""
        try:
            state = self._store.load(owner)
        except (FileLockTimeoutError, ValueError, OSError, KeyError, TypeError):
            return {}
        if state.paused:
            return {}
        now = self._now()
        return {
            (grant.grant_id, grant.binding_digest): grant.expires_at
            for grant in state.grants
            if grant.source == _SCHEDULED_WORKFLOW
            and grant.binding_digest is not None
            and grant.created_at <= now
            and grant.active(now)
        }

    def admit_scheduled_light(
        self, owner: str, grant_id: str, binding_digest: str
    ) -> tuple[GateResult, UnattendedTicket | None]:
        """Admit only the exact grant and binding named by a scheduled occurrence."""
        result = self._check_scheduled_light(owner, grant_id, binding_digest)
        return self._admission(result, None, _LIGHT_ACTION, binding_digest)

    def _admission(
        self,
        result: GateResult,
        channel: str | None,
        action_class: str | None,
        binding_digest: str | None = None,
    ) -> tuple[GateResult, UnattendedTicket | None]:
        if not result.allowed or result.grant_id is None or result.revision is None:
            return result, None
        return result, UnattendedTicket(
            owner_user_id=result.owner_user_id,
            kind=result.kind,
            source=result.source,
            channel=channel,
            action_class=_token(action_class, "action_class") if action_class else None,
            grant_id=result.grant_id,
            revision=result.revision,
            admitted_at=self._now(),
            binding_digest=binding_digest,
        )

    def recheck(self, ticket: UnattendedTicket, *, urgent: bool = False) -> GateResult:
        """Re-decide at the action boundary; any authority change since admission denies."""
        if (
            ticket.source == _CALENDAR_SOURCE
            and ticket.binding_digest is not None
            and ticket.action_class is None
        ):
            current = self._check_calendar(
                ticket.owner_user_id,
                ticket.kind,
                ticket.channel,
                ticket.binding_digest,
                grant_id=ticket.grant_id,
            )
        elif ticket.binding_digest is not None:
            if (
                ticket.kind is not UnattendedKind.ACT
                or ticket.source != _SCHEDULED_WORKFLOW
                or ticket.action_class != _LIGHT_ACTION
                or ticket.channel is not None
            ):
                return GateResult(
                    GateDecision.DENY,
                    "invalid_request",
                    ticket.owner_user_id,
                    UnattendedKind.ACT,
                    _SCHEDULED_WORKFLOW,
                )
            current = self._check_scheduled_light(
                ticket.owner_user_id, ticket.grant_id, ticket.binding_digest
            )
        else:
            current = self.check(
                ticket.owner_user_id,
                ticket.kind,
                ticket.source,
                channel=ticket.channel,
                action_class=ticket.action_class,
                urgent=urgent,
            )
        if current.decision is GateDecision.DENY:
            return current
        if current.grant_id != ticket.grant_id or current.revision != ticket.revision:
            # Revocation, re-grant, pause/resume, or quiet-hours change while
            # queued: the admission no longer reflects current authority.
            return replace(current, decision=GateDecision.DENY, reason="authority_changed")
        return current


__all__ = [
    "MAX_GRANT_LIFETIME",
    "OWNER_CHANNELS",
    "GateDecision",
    "GateResult",
    "OwnerState",
    "QuietHours",
    "UnattendedAuthority",
    "UnattendedGrant",
    "UnattendedGrantStore",
    "UnattendedKind",
    "UnattendedTicket",
]
