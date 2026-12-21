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

import hashlib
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

from rex.agents.definition import _require_identifier, validate_workspace_scope
from rex.agents.run import (
    FILE_AGENT_SOURCE,
    REPOSITORY_AGENT_SOURCE,
    TIMER_AGENT_SOURCE,
    WEBHOOK_AGENT_SOURCE,
)
from rex.file_transactions import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    FileLockTimeoutError,
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.github_observation import RepositoryArchiveTarget, _valid_provider_id
from rex.github_policy import GitHubGrant, GrantKind
from rex.identity import validate_user_id
from rex.proactivity.file_source import MAX_FILE_SOURCE_RECORD_CHARS, FileSourceReview
from rex.proactivity.webhook_binding import WebhookSender
from rex.runtime_paths import user_data_dir, users_data_dir

logger = logging.getLogger(__name__)

_LEGACY_SCHEMA_VERSION = 1
_BOUND_SCHEMA_VERSION = 2
_SCHEDULED_WORKFLOW = "scheduled_workflow"
_LIGHT_ACTION = "home_assistant.light"
_SCHEDULED_LIGHT_LIFETIME = timedelta(hours=24)
_CALENDAR_SOURCE = "calendar"
_CALENDAR_CONSENT_LIFETIME = timedelta(hours=24)
_CALENDAR_AGENT_SOURCE = "calendar_agent"
CALENDAR_AGENT_START_WINDOW = timedelta(minutes=10)
_INBOX_AGENT_SOURCE = "email_inbox_agent"
_INBOX_AGENT_LIFETIME = timedelta(hours=24)
_HOME_LIGHT_AGENT_SOURCE = "home_assistant_light_agent"
_HOME_LIGHT_AGENT_LIFETIME = timedelta(hours=24)
_REPOSITORY_AGENT_LIFETIME = timedelta(hours=24)
TIMER_AGENT_RECOVERY_WINDOW = timedelta(minutes=10)
_TIMER_AGENT_MAX_LEAD = timedelta(hours=24)
_FILE_AGENT_LIFETIME = timedelta(hours=1)
_FILE_AGENT_REVIEW_WINDOW = timedelta(minutes=2)
_WEBHOOK_AGENT_LIFETIME = timedelta(hours=1)
_WEBHOOK_AGENT_REVIEW_WINDOW = timedelta(minutes=1)
_MONITOR_INBOX_SOURCE = "agent_monitor"
_MONITOR_INBOX_LIFETIME = timedelta(hours=24)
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
class AgentConsentTarget:
    agent_id: str
    workspace_scope: str
    definition_digest: str

    def __post_init__(self) -> None:
        _require_identifier(self.agent_id, "agent_id")
        validate_workspace_scope(self.workspace_scope)
        if not _valid_digest(self.definition_digest):
            raise ValueError("invalid agent consent definition")

    @classmethod
    def from_json(cls, value: object) -> AgentConsentTarget | None:
        if value is None:
            return None
        if not isinstance(value, list) or len(value) != 3:
            raise ValueError("invalid agent consent target")
        return cls(*value)

    def to_json(self) -> list[str]:
        return [self.agent_id, self.workspace_scope, self.definition_digest]


CalendarAgentTarget = AgentConsentTarget


@dataclass(frozen=True, slots=True)
class HomeLightAgentTarget:
    agent: AgentConsentTarget
    entity_id: str
    connection_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.agent, AgentConsentTarget):
            raise ValueError("invalid Home Assistant light agent definition")
        if not isinstance(self.entity_id, str) or not re.fullmatch(
            r"light\.[a-z0-9_]{1,64}", self.entity_id
        ):
            raise ValueError("an exact Home Assistant light is required")
        if not _valid_digest(self.connection_digest):
            raise ValueError("invalid Home Assistant connection binding")

    @classmethod
    def from_json(cls, value: object) -> HomeLightAgentTarget | None:
        if value is None:
            return None
        if not isinstance(value, list) or len(value) != 3:
            raise ValueError("invalid Home Assistant light agent target")
        agent = AgentConsentTarget.from_json(value[0])
        if agent is None:
            raise ValueError("invalid Home Assistant light agent definition")
        return cls(agent, value[1], value[2])

    def to_json(self) -> list[object]:
        return [self.agent.to_json(), self.entity_id, self.connection_digest]

    def binding(self, owner: str) -> str:
        value = ["askrex-home-light-agent/v1", owner, self.to_json()]
        return hashlib.sha256(
            json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class RepositoryAgentTarget:
    agent: AgentConsentTarget
    repository: RepositoryArchiveTarget
    installation_id: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.agent, AgentConsentTarget) or not isinstance(
            self.repository, RepositoryArchiveTarget
        ):
            raise ValueError("an exact repository and agent definition are required")
        if self.installation_id is not None and not _valid_provider_id(self.installation_id):
            raise ValueError("an exact GitHub App installation ID is required")

    @classmethod
    def from_json(cls, value: object) -> RepositoryAgentTarget | None:
        if value is None:
            return None
        if not isinstance(value, list) or len(value) not in (5, 6):
            raise ValueError("invalid repository agent target")
        agent = AgentConsentTarget.from_json(value[0])
        if agent is None:
            raise ValueError("invalid repository agent definition")
        if len(value) == 6 and not _valid_provider_id(value[5]):
            raise ValueError("invalid repository App installation")
        return cls(agent, RepositoryArchiveTarget(*value[1:5]), *value[5:])

    def to_json(self) -> list[object]:
        fields: list[object] = [
            self.agent.to_json(),
            self.repository.repository,
            self.repository.repository_id,
            self.repository.credential_ref,
            self.repository.policy_revision,
        ]
        if self.installation_id is not None:
            fields.append(self.installation_id)
        return fields

    def binding(self, owner: str) -> str:
        value = ["askrex-repository-agent/v1", owner, self.to_json()]
        return hashlib.sha256(
            json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class TimerAgentTarget:
    agent: AgentConsentTarget
    timer_id: str
    deadline: datetime
    schedule_revision: int

    def __post_init__(self) -> None:
        if not isinstance(self.agent, AgentConsentTarget):
            raise ValueError("an exact timer agent definition is required")
        if not isinstance(self.timer_id, str) or not re.fullmatch(
            r"tmr_[0-9a-f]{12}", self.timer_id
        ):
            raise ValueError("an exact timer ID is required")
        if type(self.schedule_revision) is not int or self.schedule_revision < 0:
            raise ValueError("an exact timer schedule revision is required")
        object.__setattr__(self, "deadline", _aware(self.deadline, "timer deadline"))

    @classmethod
    def from_json(cls, value: object) -> TimerAgentTarget | None:
        if value is None:
            return None
        if not isinstance(value, list) or len(value) != 4 or not isinstance(value[2], str):
            raise ValueError("invalid timer agent target")
        agent = AgentConsentTarget.from_json(value[0])
        if agent is None:
            raise ValueError("invalid timer agent definition")
        return cls(agent, value[1], datetime.fromisoformat(value[2]), value[3])

    def to_json(self) -> list[object]:
        return [
            self.agent.to_json(),
            self.timer_id,
            self.deadline.isoformat(),
            self.schedule_revision,
        ]

    def binding(self, owner: str) -> str:
        value = ["askrex-timer-agent/v1", owner, self.to_json()]
        return hashlib.sha256(
            json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()

    def occurrence_key(self, owner: str) -> str:
        value = f"askrex-timer-occurrence/v1:{validate_user_id(owner)}:{self.timer_id}"
        return hashlib.sha256(value.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class WebhookAgentRegistration:
    sender: WebhookSender
    target: AgentConsentTarget

    @classmethod
    def from_json(cls, owner: str, value: object) -> WebhookAgentRegistration | None:
        if value is None:
            return None
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError("invalid private webhook registration")
        target = AgentConsentTarget.from_json(value[1])
        if target is None:
            raise ValueError("private webhook registration requires an exact target")
        return cls(WebhookSender.from_json(owner, value[0]), target)

    def to_json(self) -> list[list[str]]:
        return [self.sender.to_json(), self.target.to_json()]


@dataclass(frozen=True, slots=True, repr=False)
class WebhookAgentReview:
    binding: str
    revision: int
    expires_at: datetime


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
    calendar_agent_target: CalendarAgentTarget | None = None
    inbox_agent_target: AgentConsentTarget | None = None
    home_light_agent_target: HomeLightAgentTarget | None = None
    repository_agent_target: RepositoryAgentTarget | None = None
    timer_agent_target: TimerAgentTarget | None = None
    file_source_record: str | None = field(default=None, repr=False)
    webhook_registration: WebhookAgentRegistration | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner_user_id", validate_user_id(self.owner_user_id))
        object.__setattr__(self, "kind", UnattendedKind(self.kind))
        object.__setattr__(self, "source", _token(self.source, "source"))
        registration = self.webhook_registration
        if registration is not None and (
            self.source != WEBHOOK_AGENT_SOURCE
            or registration.sender.owner_user_id != self.owner_user_id
            or registration.sender.consent_binding(registration.target) != self.binding_digest
        ):
            raise ValueError("invalid private webhook registration binding")
        object.__setattr__(self, "created_at", _aware(self.created_at, "created_at"))
        object.__setattr__(self, "expires_at", _aware(self.expires_at, "expires_at"))
        if self.revoked_at is not None:
            object.__setattr__(self, "revoked_at", _aware(self.revoked_at, "revoked_at"))
        if self.kind is UnattendedKind.NOTIFY:
            if self.channel not in OWNER_CHANNELS and not (
                self.source == _MONITOR_INBOX_SOURCE and self.channel == "inbox"
            ):
                raise ValueError("notify grants require an owner channel")
        elif self.channel is not None:
            raise ValueError("only notify grants name a channel")
        if self.kind is UnattendedKind.ACT:
            object.__setattr__(
                self, "action_class", _token(self.action_class or "", "action_class")
            )
        elif self.action_class is not None:
            raise ValueError("only act grants name an action class")
        if self.calendar_agent_target is not None and self.source != _CALENDAR_AGENT_SOURCE:
            raise ValueError("only calendar agent grants name an agent target")
        if self.inbox_agent_target is not None and self.source != _INBOX_AGENT_SOURCE:
            raise ValueError("only Inbox agent grants name an Inbox agent target")
        if self.home_light_agent_target is not None and self.source != _HOME_LIGHT_AGENT_SOURCE:
            raise ValueError("only Home Assistant light agent grants name a light target")
        if self.repository_agent_target is not None and self.source != REPOSITORY_AGENT_SOURCE:
            raise ValueError("only repository agent grants name a repository target")
        if self.timer_agent_target is not None and self.source != TIMER_AGENT_SOURCE:
            raise ValueError("only timer agent grants name a timer target")
        if self.file_source_record is not None and (
            self.source != FILE_AGENT_SOURCE
            or not isinstance(self.file_source_record, str)
            or not 0 < len(self.file_source_record) <= MAX_FILE_SOURCE_RECORD_CHARS
            or not self.file_source_record.isascii()
        ):
            raise ValueError("invalid protected file agent source")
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
        elif self.source == _MONITOR_INBOX_SOURCE:
            if (
                self.kind is not UnattendedKind.NOTIFY
                or self.channel != "inbox"
                or not _valid_digest(self.binding_digest)
                or not timedelta(0) < self.expires_at - self.created_at <= _MONITOR_INBOX_LIFETIME
            ):
                raise ValueError("monitor Inbox grants require exact schedule consent")
        elif self.source == _CALENDAR_AGENT_SOURCE:
            if (
                self.kind is not UnattendedKind.MONITOR
                or not _valid_digest(self.binding_digest)
                or not timedelta(0)
                < self.expires_at - self.created_at
                <= _CALENDAR_CONSENT_LIFETIME
            ):
                raise ValueError("calendar agent grants require exact bounded consent")
        elif self.source == _INBOX_AGENT_SOURCE:
            if (
                self.kind is not UnattendedKind.MONITOR
                or self.inbox_agent_target is None
                or not _valid_digest(self.binding_digest)
                or not timedelta(0) < self.expires_at - self.created_at <= _INBOX_AGENT_LIFETIME
            ):
                raise ValueError("Inbox agent grants require exact bounded consent")
        elif self.source == _HOME_LIGHT_AGENT_SOURCE:
            if (
                self.kind is not UnattendedKind.MONITOR
                or self.home_light_agent_target is None
                or self.binding_digest != self.home_light_agent_target.binding(self.owner_user_id)
                or not timedelta(0)
                < self.expires_at - self.created_at
                <= _HOME_LIGHT_AGENT_LIFETIME
            ):
                raise ValueError("Home Assistant light agent grants require exact bounded consent")
        elif self.source == REPOSITORY_AGENT_SOURCE:
            if (
                self.kind is not UnattendedKind.MONITOR
                or self.repository_agent_target is None
                or self.binding_digest != self.repository_agent_target.binding(self.owner_user_id)
                or not timedelta(0)
                < self.expires_at - self.created_at
                <= (
                    _REPOSITORY_AGENT_LIFETIME
                    if self.repository_agent_target.installation_id is None
                    else timedelta(hours=1)
                )
            ):
                raise ValueError("repository agent grants require exact bounded consent")
        elif self.source == TIMER_AGENT_SOURCE:
            target = self.timer_agent_target
            if (
                self.kind is not UnattendedKind.MONITOR
                or target is None
                or self.binding_digest != target.binding(self.owner_user_id)
                or not timedelta(0) < target.deadline - self.created_at <= _TIMER_AGENT_MAX_LEAD
                or self.expires_at != target.deadline + TIMER_AGENT_RECOVERY_WINDOW
            ):
                raise ValueError("timer agent grants require exact bounded consent")
        elif self.source == FILE_AGENT_SOURCE:
            if (
                self.kind is not UnattendedKind.MONITOR
                or not _valid_digest(self.binding_digest)
                or self.expires_at - self.created_at != _FILE_AGENT_LIFETIME
            ):
                raise ValueError("file agent grants require exact bounded consent")
        elif self.source == WEBHOOK_AGENT_SOURCE:
            if (
                self.kind is not UnattendedKind.MONITOR
                or not _valid_digest(self.binding_digest)
                or not timedelta(0) < self.expires_at - self.created_at <= _WEBHOOK_AGENT_LIFETIME
            ):
                raise ValueError("webhook agent grants require exact bounded consent")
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
        record: dict[str, Any] = {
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
        if self.calendar_agent_target is not None:
            record["calendar_agent_target"] = self.calendar_agent_target.to_json()
        if self.inbox_agent_target is not None:
            record["inbox_agent_target"] = self.inbox_agent_target.to_json()
        if self.home_light_agent_target is not None:
            record["home_light_agent_target"] = self.home_light_agent_target.to_json()
        if self.repository_agent_target is not None:
            record["repository_agent_target"] = self.repository_agent_target.to_json()
        if self.timer_agent_target is not None:
            record["timer_agent_target"] = self.timer_agent_target.to_json()
        return record


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _inbox_agent_binding(owner: str, target: AgentConsentTarget, mailbox_key: str) -> str:
    if not _valid_digest(mailbox_key):
        raise ValueError("invalid Inbox mailbox key")
    fields = ["email-inbox-agent/v1", owner, *target.to_json(), mailbox_key]
    return hashlib.sha256(json.dumps(fields).encode("ascii")).hexdigest()


def _inbox_review_digest(binding: str, revision: int) -> str:
    return hashlib.sha256(f"{binding}:{revision}".encode("ascii")).hexdigest()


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


@dataclass(frozen=True, slots=True)
class InboxAgentApproval:
    """Exact owner review and the live unattended state that admitted it."""

    grant: UnattendedGrant
    revision: int

    @property
    def cursor_binding(self) -> str:
        return f"{self.grant.grant_id}-{self.revision}"


@dataclass(frozen=True, slots=True)
class HomeLightAgentApproval:
    """An exact light consent and the current owner-store revision."""

    grant: UnattendedGrant
    revision: int


@dataclass(frozen=True, slots=True)
class RepositoryAgentApproval:
    """An exact repository consent and the current owner-store revision."""

    grant: UnattendedGrant
    revision: int


@dataclass(frozen=True, slots=True)
class TimerAgentApproval:
    grant: UnattendedGrant
    revision: int


@dataclass(frozen=True, slots=True)
class FileAgentConsentReview:
    """Short-lived server-side review for one selection and owner state."""

    binding: str = field(repr=False)
    revision: int = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class FileAgentApproval:
    grant: UnattendedGrant
    revision: int
    source: FileSourceReview = field(repr=False)


def _file_record_entropy(grant: UnattendedGrant) -> bytes:
    fields = [
        "askrex-private-file-record/v1",
        grant.owner_user_id,
        grant.grant_id,
        grant.binding_digest,
        grant.created_at.isoformat(),
        grant.expires_at.isoformat(),
    ]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("ascii")).digest()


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

    def existing_owners(self) -> tuple[str, ...]:
        """Find candidate grant owners without creating state or opening profiles."""
        root = self._root if self._root is not None else users_data_dir()
        try:
            entries = sorted(root.iterdir())
        except FileNotFoundError:
            return ()
        owners = []
        for entry in entries:
            try:
                owner = validate_user_id(entry.name)
                if self._path(owner).is_file():
                    owners.append(owner)
            except (OSError, ValueError):
                continue
        return tuple(owners)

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
                calendar_agent_target=CalendarAgentTarget.from_json(
                    item.get("calendar_agent_target")
                ),
                inbox_agent_target=AgentConsentTarget.from_json(item.get("inbox_agent_target")),
                home_light_agent_target=HomeLightAgentTarget.from_json(
                    item.get("home_light_agent_target")
                ),
                repository_agent_target=RepositoryAgentTarget.from_json(
                    item.get("repository_agent_target")
                ),
                timer_agent_target=TimerAgentTarget.from_json(item.get("timer_agent_target")),
                file_source_record=item.get("file_source_record"),
                webhook_registration=WebhookAgentRegistration.from_json(
                    owner, item.get("webhook_registration")
                ),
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
        rows = []
        for grant in state.grants:
            row = grant.to_json()
            if grant.file_source_record is not None:
                row["file_source_record"] = grant.file_source_record
            if grant.webhook_registration is not None:
                row["webhook_registration"] = grant.webhook_registration.to_json()
            rows.append(row)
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
            "grants": rows,
        }

    def save(
        self,
        state: OwnerState,
        *,
        expected_revision: int,
        before_replace: Callable[[], None] | None = None,
    ) -> OwnerState:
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
            encoded = json.dumps(payload, indent=2)
            if before_replace is None:
                atomic_write_text(path, encoded)
            else:
                atomic_write_text(path, encoded, before_replace=before_replace)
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

    def mutate(
        self,
        owner_user_id: str,
        change: Any,
        *,
        before_replace: Callable[[], None] | None = None,
    ) -> OwnerState:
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
                before_replace=before_replace,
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

        state = self._store.mutate(owner, change, before_replace=require_current_consent)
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

    @staticmethod
    def calendar_agent_review_digest(
        definition_digest: str,
        monitor: UnattendedTicket,
        *,
        target: CalendarAgentTarget | None = None,
    ) -> str:
        """Bind confirmation to one exact agent definition and current feed read grant."""
        if (
            not _valid_digest(definition_digest)
            or monitor.kind is not UnattendedKind.MONITOR
            or monitor.source != _CALENDAR_SOURCE
            or monitor.channel is not None
            or monitor.action_class is not None
            or not _valid_digest(monitor.binding_digest)
        ):
            raise ValueError("calendar agent review requires an exact feed read grant")
        fields = [
            monitor.owner_user_id,
            definition_digest,
            monitor.binding_digest,
            monitor.grant_id,
        ]
        if target is not None:
            if target.definition_digest != definition_digest:
                raise ValueError("calendar agent target does not match the reviewed definition")
            fields.extend(["run-on-event-start/v1", target.agent_id, target.workspace_scope])
        return hashlib.sha256(json.dumps(fields).encode("ascii")).hexdigest()

    def set_calendar_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        definition_digest: str,
        monitor: UnattendedTicket,
        confirmed_digest: str,
        require_current_review: Callable[[], None],
        target: CalendarAgentTarget | None = None,
    ) -> UnattendedGrant:
        """Save one owner's exact calendar-to-agent review without running the agent."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        binding = self.calendar_agent_review_digest(definition_digest, monitor, target=target)
        if monitor.owner_user_id != owner or confirmed_digest != binding:
            raise PermissionError("current calendar agent review required")

        def require_current_consent() -> None:
            if not self.recheck(monitor).allowed:
                raise PermissionError("calendar feed read grant changed after review")
            require_current_review()
            if not self.recheck(monitor).allowed:
                raise PermissionError("calendar feed read grant changed after review")

        def change(state: OwnerState) -> OwnerState:
            require_current_consent()
            now = self._now()
            read_grant = next(grant for grant in state.grants if grant.grant_id == monitor.grant_id)
            if not read_grant.active(now):
                raise PermissionError("calendar feed read grant expired after review")
            grant = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.MONITOR,
                source=_CALENDAR_AGENT_SOURCE,
                channel=None,
                action_class=None,
                created_at=now,
                expires_at=min(read_grant.expires_at, now + _CALENDAR_CONSENT_LIFETIME),
                binding_digest=binding,
                calendar_agent_target=target,
            )
            grants = tuple(
                (
                    replace(prior, revoked_at=now)
                    if prior.source == _CALENDAR_AGENT_SOURCE and prior.active(now)
                    else prior
                )
                for prior in state.grants
            )
            return replace(state, grants=(*grants, grant))

        saved = self._store.mutate(owner, change, before_replace=require_current_consent)
        return saved.grants[-1]

    def admit_calendar_agent(
        self, monitor: UnattendedTicket, *, occurrence_due_at: datetime | None = None
    ) -> UnattendedGrant | None:
        """Resolve current approval and optionally check a start before its journal claim."""
        try:
            owner = validate_user_id(monitor.owner_user_id)
            binding = monitor.binding_digest
            if (
                monitor.source != _CALENDAR_SOURCE
                or monitor.kind is not UnattendedKind.MONITOR
                or monitor.channel is not None
                or monitor.action_class is not None
                or binding is None
            ):
                return None
            state, now = self._store.load(owner), self._now()
            if occurrence_due_at is not None:
                due_at = _aware(occurrence_due_at, "calendar occurrence")
                if not timedelta() <= now - due_at <= CALENDAR_AGENT_START_WINDOW:
                    return None
            current = self._check_calendar(
                owner, monitor.kind, None, binding, grant_id=monitor.grant_id, snapshot=(state, now)
            )
            if not current.allowed or current.revision != monitor.revision:
                return None
        except (FileLockTimeoutError, ValueError, OSError, KeyError, TypeError):
            return None
        approved = [
            grant
            for grant in state.grants
            if grant.source == _CALENDAR_AGENT_SOURCE
            and (target := grant.calendar_agent_target) is not None
            and grant.created_at <= now
            and grant.active(now)
            and grant.binding_digest
            == self.calendar_agent_review_digest(target.definition_digest, monitor, target=target)
        ]
        return approved[0] if len(approved) == 1 else None

    def clear_calendar_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, require_current_review: Callable[[], None]
    ) -> None:
        """Revoke the owner's calendar agent consent even if the source is gone."""
        owner = self._require_owner(owner_user_id, actor_user_id)

        def change(state: OwnerState) -> OwnerState:
            require_current_review()
            now = self._now()
            return replace(
                state,
                grants=tuple(
                    (
                        replace(grant, revoked_at=now)
                        if grant.source == _CALENDAR_AGENT_SOURCE and grant.active(now)
                        else grant
                    )
                    for grant in state.grants
                ),
            )

        self._store.mutate(owner, change, before_replace=require_current_review)

    def review_inbox_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        target: AgentConsentTarget,
        mailbox_key: str,
    ) -> str:
        """Prepare one native owner review, invalidated by a later grant change."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        binding = _inbox_agent_binding(owner, target, mailbox_key)
        state = self._store.load(owner)
        if state.paused:
            raise PermissionError("unattended assistance is paused")
        return _inbox_review_digest(binding, state.revision)

    def set_inbox_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        target: AgentConsentTarget,
        mailbox_key: str,
        confirmed_digest: str,
        require_current_review: Callable[[], None],
    ) -> UnattendedGrant:
        """Store a native-reviewed mailbox binding without opening the mailbox."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        binding = _inbox_agent_binding(owner, target, mailbox_key)

        def change(state: OwnerState) -> OwnerState:
            if state.paused or confirmed_digest != _inbox_review_digest(binding, state.revision):
                raise PermissionError("current Inbox agent review required")
            require_current_review()
            now = self._now()
            grant = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.MONITOR,
                source=_INBOX_AGENT_SOURCE,
                channel=None,
                action_class=None,
                created_at=now,
                expires_at=now + _INBOX_AGENT_LIFETIME,
                binding_digest=binding,
                inbox_agent_target=target,
            )
            retired = self._revoke_inbox_agent_consent(state, now)
            return replace(retired, grants=(*retired.grants, grant))

        saved = self._store.mutate(owner, change, before_replace=require_current_review)
        return saved.grants[-1]

    @staticmethod
    def _revoke_inbox_agent_consent(state: OwnerState, now: datetime) -> OwnerState:
        grants = tuple(
            (
                replace(grant, revoked_at=now)
                if grant.source == _INBOX_AGENT_SOURCE and grant.active(now)
                else grant
            )
            for grant in state.grants
        )
        return replace(state, grants=grants)

    def clear_inbox_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, require_current_review: Callable[[], None]
    ) -> None:
        """Clear Inbox agent consent even after the mailbox assignment changes."""
        owner = self._require_owner(owner_user_id, actor_user_id)

        def change(state: OwnerState) -> OwnerState:
            require_current_review()
            return self._revoke_inbox_agent_consent(state, self._now())

        self._store.mutate(owner, change, before_replace=require_current_review)

    def admit_inbox_agent(self, owner_user_id: str, mailbox_key: str) -> UnattendedGrant | None:
        """Find the unique current approval for the exact owner mailbox key."""
        approval = self.inbox_agent_approval(owner_user_id, mailbox_key)
        return approval.grant if approval is not None else None

    def inbox_agent_approval(
        self,
        owner_user_id: str,
        mailbox_key: str,
        *,
        observation_since: datetime | None = None,
    ) -> InboxAgentApproval | None:
        """Also bind a poll to live state and optionally require a recent observation."""
        from rex.email_service import INBOX_ARRIVAL_WINDOW

        try:
            owner = validate_user_id(owner_user_id)
            if not _valid_digest(mailbox_key):
                return None
            if observation_since is not None:
                observation_since = _aware(observation_since, "observation_since")
            state, now = self._store.load(owner), self._now()
        except (FileLockTimeoutError, ValueError, OSError, KeyError, TypeError):
            return None
        if state.paused:
            return None
        approved = [
            grant
            for grant in state.grants
            if grant.source == _INBOX_AGENT_SOURCE
            and (target := grant.inbox_agent_target) is not None
            and grant.created_at <= now
            and grant.active(now)
            and grant.binding_digest == _inbox_agent_binding(owner, target, mailbox_key)
            and (
                observation_since is None
                or (
                    grant.created_at <= observation_since <= now
                    and now - observation_since < INBOX_ARRIVAL_WINDOW
                )
            )
        ]
        return InboxAgentApproval(approved[0], state.revision) if len(approved) == 1 else None

    @staticmethod
    def _home_light_review_digest(owner: str, target: HomeLightAgentTarget, revision: int) -> str:
        value = f"askrex-home-light-agent-review/v1:{target.binding(owner)}:{revision}"
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    def review_home_light_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, target: HomeLightAgentTarget
    ) -> str:
        """Prepare review data for a trusted UI without opening Home Assistant."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        state = self._store.load(owner)
        if state.paused:
            raise PermissionError("unattended assistance is paused")
        return self._home_light_review_digest(owner, target, state.revision)

    @staticmethod
    def _retire_home_light_agent_grants(state: OwnerState, now: datetime) -> OwnerState:
        return replace(
            state,
            grants=tuple(
                (
                    replace(grant, revoked_at=now)
                    if grant.source == _HOME_LIGHT_AGENT_SOURCE and grant.active(now)
                    else grant
                )
                for grant in state.grants
            ),
        )

    def set_home_light_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        target: HomeLightAgentTarget,
        confirmed_digest: str,
        require_current_review: Callable[[], None],
    ) -> HomeLightAgentApproval:
        """Save one exact bounded read-only consent after a trusted native review."""
        owner = self._require_owner(owner_user_id, actor_user_id)

        def change(state: OwnerState) -> OwnerState:
            if state.paused or confirmed_digest != self._home_light_review_digest(
                owner, target, state.revision
            ):
                raise PermissionError("current Home Assistant light agent review required")
            require_current_review()
            now = self._now()
            grant = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.MONITOR,
                source=_HOME_LIGHT_AGENT_SOURCE,
                channel=None,
                action_class=None,
                created_at=now,
                expires_at=now + _HOME_LIGHT_AGENT_LIFETIME,
                binding_digest=target.binding(owner),
                home_light_agent_target=target,
            )
            retired = self._retire_home_light_agent_grants(state, now)
            return replace(retired, grants=(*retired.grants, grant))

        saved = self._store.mutate(owner, change, before_replace=require_current_review)
        return HomeLightAgentApproval(saved.grants[-1], saved.revision)

    def clear_home_light_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, require_current_review: Callable[[], None]
    ) -> None:
        """Revoke approval even if Home Assistant is down or reconfigured."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        self._store.mutate(
            owner,
            lambda state: self._retire_home_light_agent_grants(state, self._now()),
            before_replace=require_current_review,
        )

    def home_light_agent_approval(self, owner_user_id: str) -> HomeLightAgentApproval | None:
        """Find the unique live approval before contacting an approved source."""
        try:
            owner = validate_user_id(owner_user_id)
            state, now = self._store.load(owner), self._now()
        except (FileLockTimeoutError, ValueError, OSError, KeyError, TypeError):
            return None
        if state.paused:
            return None
        approved = [
            grant
            for grant in state.grants
            if grant.source == _HOME_LIGHT_AGENT_SOURCE
            and grant.created_at <= now
            and grant.active(now)
        ]
        return HomeLightAgentApproval(approved[0], state.revision) if len(approved) == 1 else None

    @staticmethod
    def _timer_agent_review_digest(owner: str, target: TimerAgentTarget, revision: int) -> str:
        value = f"askrex-timer-agent-review/v1:{target.binding(owner)}:{revision}"
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    @staticmethod
    def _require_future_timer(target: TimerAgentTarget, now: datetime) -> None:
        if not timedelta(0) < target.deadline - now <= _TIMER_AGENT_MAX_LEAD:
            raise PermissionError("the timer must be due within the next 24 hours")

    def review_timer_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, target: TimerAgentTarget
    ) -> str:
        owner = self._require_owner(owner_user_id, actor_user_id)
        state = self._store.load(owner)
        if state.paused:
            raise PermissionError("unattended assistance is paused")
        self._require_future_timer(target, self._now())
        return self._timer_agent_review_digest(owner, target, state.revision)

    @staticmethod
    def _remove_timer_agent_grants(state: OwnerState) -> OwnerState:
        # Removing the dedicated record allows a rollback to a reader that predates it.
        return replace(
            state,
            grants=tuple(grant for grant in state.grants if grant.source != TIMER_AGENT_SOURCE),
        )

    def set_timer_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        target: TimerAgentTarget,
        confirmed_digest: str,
        require_current_review: Callable[[], None],
    ) -> TimerAgentApproval:
        owner = self._require_owner(owner_user_id, actor_user_id)

        def require_current() -> None:
            require_current_review()
            self._require_future_timer(target, self._now())

        def change(state: OwnerState) -> OwnerState:
            if state.paused or confirmed_digest != self._timer_agent_review_digest(
                owner, target, state.revision
            ):
                raise PermissionError("current timer agent review required")
            require_current_review()
            now = self._now()
            self._require_future_timer(target, now)
            grant = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.MONITOR,
                source=TIMER_AGENT_SOURCE,
                channel=None,
                action_class=None,
                created_at=now,
                expires_at=target.deadline + TIMER_AGENT_RECOVERY_WINDOW,
                binding_digest=target.binding(owner),
                timer_agent_target=target,
            )
            retired = self._remove_timer_agent_grants(state)
            return replace(retired, grants=(*retired.grants, grant))

        saved = self._store.mutate(owner, change, before_replace=require_current)
        return TimerAgentApproval(saved.grants[-1], saved.revision)

    def clear_timer_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, require_current_review: Callable[[], None]
    ) -> None:
        owner = self._require_owner(owner_user_id, actor_user_id)
        require_current_review()
        self._store.mutate(
            owner, self._remove_timer_agent_grants, before_replace=require_current_review
        )

    def timer_agent_approval(self, owner_user_id: str) -> TimerAgentApproval | None:
        owner = validate_user_id(owner_user_id)
        state, now = self._store.load(owner), self._now()
        if state.paused:
            return None
        approved = [
            grant
            for grant in state.grants
            if grant.source == TIMER_AGENT_SOURCE and grant.created_at <= now and grant.active(now)
        ]
        return TimerAgentApproval(approved[0], state.revision) if len(approved) == 1 else None

    def timer_agent_candidates(self) -> tuple[str, ...]:
        return self._store.existing_owners()

    def review_file_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        source: FileSourceReview,
        is_current: Callable[[], bool],
    ) -> FileAgentConsentReview:
        owner = self._require_owner(owner_user_id, actor_user_id)
        if source.owner_id != owner or is_current() is not True:
            raise PermissionError("current file agent review required")
        state = self._store.load(owner)
        if state.paused or source.observe(owner, source.target, is_current=is_current) is None:
            raise PermissionError("current file agent review required")
        return FileAgentConsentReview(
            source.consent_binding(), state.revision, self._now() + _FILE_AGENT_REVIEW_WINDOW
        )

    def set_file_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        source: FileSourceReview,
        confirmed_review: FileAgentConsentReview,
        is_current: Callable[[], bool],
    ) -> UnattendedGrant:
        """Persist consent from a trusted caller after exact owner confirmation."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        binding = source.consent_binding()
        if source.owner_id != owner or binding != confirmed_review.binding:
            raise PermissionError("current file agent review required")

        def review_open() -> bool:
            return (
                is_current() is True
                and timedelta(0)
                < confirmed_review.expires_at - self._now()
                <= _FILE_AGENT_REVIEW_WINDOW
            )

        def require_current() -> None:
            if not review_open():
                raise PermissionError("current file agent review required")

        def require_publication() -> None:
            if source.observe(owner, source.target, is_current=review_open) is None:
                raise PermissionError("reviewed file unavailable")

        def change(state: OwnerState) -> OwnerState:
            if state.paused or state.revision != confirmed_review.revision:
                raise PermissionError("current file agent review required")
            require_current()
            now = self._now()
            grant = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.MONITOR,
                source=FILE_AGENT_SOURCE,
                channel=None,
                action_class=None,
                created_at=now,
                expires_at=now + _FILE_AGENT_LIFETIME,
                binding_digest=binding,
            )
            grant = replace(grant, file_source_record=source.seal(_file_record_entropy(grant)))
            retired = self._remove_file_agent_grants(state)
            return replace(retired, grants=(*retired.grants, grant))

        require_current()
        return self._store.mutate(owner, change, before_replace=require_publication).grants[-1]

    def file_agent_approval(
        self,
        owner_user_id: str,
        *,
        is_current: Callable[[], bool],
        respect_quiet_hours: bool = True,
    ) -> FileAgentApproval | None:
        """Read one current resident source record without opening the selected path."""
        owner = validate_user_id(owner_user_id)
        if is_current() is not True:
            return None
        state = self._store.load(owner)
        if is_current() is not True:
            return None
        now = self._now()
        grant = self._active_file_grant(state, now, respect_quiet_hours=respect_quiet_hours)
        if grant is None:
            return None
        binding, record = grant.binding_digest, grant.file_source_record
        if binding is None or record is None or is_current() is not True:
            return None
        source = FileSourceReview.open_record(owner, binding, record, _file_record_entropy(grant))
        if (
            source is None
            or is_current() is not True
            or self._store.load(owner) != state
            or is_current() is not True
        ):
            return None
        now = self._now()
        if (
            self._active_file_grant(state, now, respect_quiet_hours=respect_quiet_hours) != grant
            or is_current() is not True
        ):
            return None
        return FileAgentApproval(grant, state.revision, source)

    @staticmethod
    def _active_file_grant(
        state: OwnerState, now: datetime, *, respect_quiet_hours: bool = True
    ) -> UnattendedGrant | None:
        if state.paused or (
            respect_quiet_hours
            and state.quiet_hours is not None
            and state.quiet_hours.contains(now)
        ):
            return None
        grants = [
            grant
            for grant in state.grants
            if grant.source == FILE_AGENT_SOURCE and grant.created_at <= now and grant.active(now)
        ]
        return grants[0] if len(grants) == 1 else None

    def file_agent_approval_is_current(self, owner: str, approval: FileAgentApproval) -> bool:
        """Recheck the exact saved grant without decrypting its identity again."""
        if (
            approval.source.owner_id != owner
            or approval.grant.owner_user_id != owner
            or approval.grant.file_source_record is None
            or approval.grant.binding_digest != approval.source.consent_binding()
        ):
            return False
        state = self._store.load(validate_user_id(owner))
        return (
            state.revision == approval.revision
            and self._active_file_grant(state, self._now()) == approval.grant
        )

    def file_agent_candidates(self) -> tuple[str, ...]:
        return self._store.existing_owners()

    def file_agent_consent_expiry(
        self, owner_user_id: str, *, is_current: Callable[[], bool]
    ) -> datetime | None:
        """Project saved consent only, without opening either the record or the file."""
        owner = validate_user_id(owner_user_id)
        if is_current() is not True:
            return None
        state = self._store.load(owner)
        grant = self._active_file_grant(state, self._now(), respect_quiet_hours=False)
        if grant is None or grant.file_source_record is None or is_current() is not True:
            return None
        return grant.expires_at

    def expire_file_agent_consent(
        self, owner_user_id: str, *, is_current: Callable[[], bool]
    ) -> None:
        """Remove retired protected records without opening the file or changing fresh consent."""
        owner = validate_user_id(owner_user_id)
        if is_current() is not True:
            return
        state = self._store.load(owner)
        now = self._now()
        retired = tuple(
            grant
            for grant in state.grants
            if grant.source == FILE_AGENT_SOURCE and not grant.active(now)
        )
        if not retired:
            return

        def require_current() -> None:
            if is_current() is not True or any(grant.active(self._now()) for grant in retired):
                raise PermissionError("file consent cleanup retired")

        require_current()
        self._store.save(
            replace(
                state,
                revision=state.revision + 1,
                grants=tuple(grant for grant in state.grants if grant not in retired),
            ),
            expected_revision=state.revision,
            before_replace=require_current,
        )

    @staticmethod
    def _remove_file_agent_grants(state: OwnerState) -> OwnerState:
        return replace(
            state,
            grants=tuple(grant for grant in state.grants if grant.source != FILE_AGENT_SOURCE),
        )

    def clear_file_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, require_current_review: Callable[[], None]
    ) -> None:
        owner = self._require_owner(owner_user_id, actor_user_id)
        require_current_review()
        self._store.mutate(
            owner, self._remove_file_agent_grants, before_replace=require_current_review
        )

    @staticmethod
    def _repository_agent_review_digest(
        owner: str, target: RepositoryAgentTarget, revision: int
    ) -> str:
        value = f"askrex-repository-agent-review/v1:{target.binding(owner)}:{revision}"
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    def repository_agent_review_revision(self, *, owner_user_id: str, actor_user_id: str) -> int:
        owner = self._require_owner(owner_user_id, actor_user_id)
        state = self._store.load(owner)
        if state.paused:
            raise PermissionError("unattended assistance is paused")
        return state.revision

    def review_repository_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        target: RepositoryAgentTarget,
        expected_revision: int | None = None,
    ) -> str:
        """Prepare the exact binding for trusted owner review without a source read."""
        revision = self.repository_agent_review_revision(
            owner_user_id=owner_user_id, actor_user_id=actor_user_id
        )
        if expected_revision is not None and revision != expected_revision:
            raise PermissionError("repository agent review is out of date")
        return self._repository_agent_review_digest(owner_user_id, target, revision)

    def set_repository_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        target: RepositoryAgentTarget,
        confirmed_digest: str,
        require_current_review: Callable[[], None],
        enrollment_grant: GitHubGrant | None = None,
    ) -> RepositoryAgentApproval:
        """Persist one exact repository consent after a trusted native review."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        source = target.repository
        if target.installation_id is not None or enrollment_grant is not None:
            if (
                enrollment_grant is None
                or target.installation_id is None
                or enrollment_grant.kind is not GrantKind.APP_INSTALLATION
                or enrollment_grant.revoked is not False
                or enrollment_grant.rex_owner_user_id != owner
                or enrollment_grant.owner != source.repository.split("/", 1)[0]
                or enrollment_grant.repositories != frozenset({source.repository})
                or not _valid_provider_id(enrollment_grant.observation_repository_id)
                or enrollment_grant.observation_repository_id != source.repository_id
                or enrollment_grant.credential_ref != source.credential_ref
                or not _valid_provider_id(enrollment_grant.installation_id)
                or enrollment_grant.installation_id != target.installation_id
                or enrollment_grant.permissions != {"metadata": "read"}
            ):
                raise PermissionError("exact repository App scope was not verified")

        def require_publication() -> None:
            require_current_review()
            now = self._now()
            if enrollment_grant is not None and not (
                now < enrollment_grant.expires_at <= now + timedelta(hours=1)
            ):
                raise PermissionError("repository App grant is expired or invalid")

        def change(state: OwnerState) -> OwnerState:
            if state.paused or confirmed_digest != self._repository_agent_review_digest(
                owner, target, state.revision
            ):
                raise PermissionError("current repository agent review required")
            require_publication()
            now = self._now()
            expires_at = now + _REPOSITORY_AGENT_LIFETIME
            if enrollment_grant is not None:
                expires_at = min(expires_at, enrollment_grant.expires_at)
            retired = tuple(
                (
                    replace(grant, revoked_at=now)
                    if grant.source == REPOSITORY_AGENT_SOURCE and grant.active(now)
                    else grant
                )
                for grant in state.grants
            )
            grant = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.MONITOR,
                source=REPOSITORY_AGENT_SOURCE,
                channel=None,
                action_class=None,
                created_at=now,
                expires_at=expires_at,
                binding_digest=target.binding(owner),
                repository_agent_target=target,
            )
            return replace(state, grants=(*retired, grant))

        saved = self._store.mutate(owner, change, before_replace=require_publication)
        return RepositoryAgentApproval(saved.grants[-1], saved.revision)

    def repository_agent_candidates(self) -> tuple[str, ...]:
        """Find candidate owners for Core's poll. Each still needs current consent."""
        return self._store.existing_owners()

    def repository_agent_approval(self, owner_user_id: str) -> RepositoryAgentApproval | None:
        """Find the one eligible repository approval for this owner."""
        try:
            owner = validate_user_id(owner_user_id)
            state, now = self._store.load(owner), self._now()
        except (FileLockTimeoutError, ValueError, OSError, KeyError, TypeError):
            return None
        if state.paused:
            return None
        approved = [
            grant
            for grant in state.grants
            if grant.source == REPOSITORY_AGENT_SOURCE
            and grant.created_at <= now
            and grant.active(now)
        ]
        return RepositoryAgentApproval(approved[0], state.revision) if len(approved) == 1 else None

    def clear_repository_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, require_current_review: Callable[[], None]
    ) -> None:
        """Retire this owner's repository consent and invalidate outstanding previews."""
        owner = self._require_owner(owner_user_id, actor_user_id)

        def change(state: OwnerState) -> OwnerState:
            now = self._now()
            grants = tuple(
                (
                    replace(grant, revoked_at=now)
                    if grant.source == REPOSITORY_AGENT_SOURCE and grant.active(now)
                    else grant
                )
                for grant in state.grants
            )
            return replace(state, grants=grants)

        self._store.mutate(owner, change, before_replace=require_current_review)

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

        def change(state: OwnerState) -> OwnerState:
            # A one-shot timer can expire during the pause. A later resume must not replay it.
            if paused:
                state = self._remove_timer_agent_grants(state)
                state = self._remove_file_agent_grants(state)
            return replace(state, paused=paused)

        return self._store.mutate(owner, change).paused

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

    def set_monitor_inbox_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        binding_digest: str,
        allowed: bool,
        require_current_consent: Callable[[], None],
    ) -> datetime | None:
        """Set the separately reviewed Inbox grant for one exact monitor registration."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        if type(allowed) is not bool or not _valid_digest(binding_digest):
            raise ValueError("invalid monitor Inbox consent")

        def change(state: OwnerState) -> OwnerState:
            require_current_consent()
            now = self._now()
            if allowed and state.paused:
                raise PermissionError("unattended work is paused")
            grants = tuple(
                (
                    replace(grant, revoked_at=now)
                    if grant.source == _MONITOR_INBOX_SOURCE
                    and grant.binding_digest == binding_digest
                    and grant.active(now)
                    else grant
                )
                for grant in state.grants
            )
            if allowed:
                grants += (
                    UnattendedGrant(
                        grant_id=f"ugrant-{secrets.token_hex(12)}",
                        owner_user_id=owner,
                        kind=UnattendedKind.NOTIFY,
                        source=_MONITOR_INBOX_SOURCE,
                        channel="inbox",
                        action_class=None,
                        created_at=now,
                        expires_at=now + _MONITOR_INBOX_LIFETIME,
                        binding_digest=binding_digest,
                    ),
                )
            return replace(state, grants=grants)

        state = self._store.mutate(owner, change, before_replace=require_current_consent)
        return self._monitor_inbox_deadlines(state).get(binding_digest)

    def monitor_inbox_consent_deadlines(
        self, owner_user_id: str, *, actor_user_id: str
    ) -> dict[str, datetime]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        return self._monitor_inbox_deadlines(self._store.load(owner))

    def _monitor_inbox_deadlines(self, state: OwnerState) -> dict[str, datetime]:
        now = self._now()
        return {
            grant.binding_digest: grant.expires_at
            for grant in state.grants
            if grant.source == _MONITOR_INBOX_SOURCE
            and grant.binding_digest is not None
            and grant.created_at <= now
            and grant.active(now)
        }

    def set_scheduled_monitoring(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        allowed: bool,
        require_current_visit: Callable[[], None] | None = None,
    ) -> ScheduledMonitoringStatus:
        """Set the owner's explicit 24-hour consent for the schedule monitor source only."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        if type(allowed) is not bool:
            raise ValueError("scheduled monitoring decision must be boolean")

        def change(state: OwnerState) -> OwnerState:
            if require_current_visit is not None:
                require_current_visit()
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

        saved = self._store.mutate(owner, change, before_replace=require_current_visit)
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
        snapshot: tuple[OwnerState, datetime] | None = None,
    ) -> GateResult:
        def deny(reason: str, revision: int | None = None) -> GateResult:
            return GateResult(GateDecision.DENY, reason, owner, kind, source, revision=revision)

        try:
            state = self._store.load(owner) if snapshot is None else snapshot[0]
        except FileLockTimeoutError:
            return deny("grants_busy")
        except (ValueError, OSError, KeyError, TypeError):
            return deny("grants_unreadable")
        if state.paused:
            return deny("paused", state.revision)
        if (
            kind is UnattendedKind.NOTIFY
            and channel not in OWNER_CHANNELS
            and not (
                source == _MONITOR_INBOX_SOURCE
                and channel == "inbox"
                and binding_digest is not None
            )
        ):
            # Out-of-turn delivery goes only to the owner's private channels;
            # disclosure to anyone else is never unattended.
            return deny("channel_not_owner_private", state.revision)
        if source == "location" and not self._location_assist(owner):
            return deny("location_assist_not_granted", state.revision)
        now = self._now() if snapshot is None else snapshot[1]
        for grant in state.grants:
            if (
                grant.kind is kind
                and grant.source == source
                and grant.channel == (channel if kind is UnattendedKind.NOTIFY else None)
                and grant.action_class == (action_class if kind is UnattendedKind.ACT else None)
                and grant.binding_digest == binding_digest
                and (grant_id is None or grant.grant_id == grant_id)
                and (binding_digest is None or grant.created_at <= now)
                and (source != WEBHOOK_AGENT_SOURCE or grant.webhook_registration is not None)
                and grant.active(now)
            ):
                if (
                    (
                        kind is UnattendedKind.NOTIFY
                        or source in {_SCHEDULED_WORKFLOW, WEBHOOK_AGENT_SOURCE}
                    )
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

    def review_webhook_agent_consent(
        self, *, owner_user_id: str, actor_user_id: str, binding_digest: str
    ) -> WebhookAgentReview:
        owner = self._require_owner(owner_user_id, actor_user_id)
        state = self._store.load(owner)
        if (
            not _valid_digest(binding_digest)
            or state.paused
            or any(grant.webhook_registration is not None for grant in state.grants)
        ):
            raise PermissionError("private webhook sender is unavailable for review")
        return WebhookAgentReview(
            binding_digest, state.revision, self._now() + _WEBHOOK_AGENT_REVIEW_WINDOW
        )

    def set_webhook_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        registration: WebhookAgentRegistration,
        review: WebhookAgentReview,
        require_current: Callable[[], None],
    ) -> UnattendedGrant:
        owner = self._require_owner(owner_user_id, actor_user_id)
        if registration.sender.owner_user_id != owner:
            raise PermissionError("owner authorization required")
        binding_digest = registration.sender.consent_binding(registration.target)

        def review_open() -> None:
            if review.binding != binding_digest or self._now() >= review.expires_at:
                raise PermissionError("current private webhook review required")
            require_current()
            if not timedelta(0) < review.expires_at - self._now() <= _WEBHOOK_AGENT_REVIEW_WINDOW:
                raise PermissionError("current private webhook review required")

        def change(state: OwnerState) -> OwnerState:
            if (
                state.paused
                or state.revision != review.revision
                or any(grant.webhook_registration is not None for grant in state.grants)
            ):
                raise PermissionError("current private webhook review required")
            review_open()
            now = self._now()
            grant = UnattendedGrant(
                grant_id=f"ugrant-{secrets.token_hex(12)}",
                owner_user_id=owner,
                kind=UnattendedKind.MONITOR,
                source=WEBHOOK_AGENT_SOURCE,
                channel=None,
                action_class=None,
                created_at=now,
                expires_at=now + _WEBHOOK_AGENT_LIFETIME,
                binding_digest=binding_digest,
                webhook_registration=registration,
            )
            # Older in-process grants can lack an enrolled sender. Replace them
            # only when a fresh owner review publishes a complete registration.
            grants = tuple(item for item in state.grants if item.source != WEBHOOK_AGENT_SOURCE)
            return replace(state, grants=(*grants, grant))

        return self._store.mutate(owner, change, before_replace=review_open).grants[-1]

    def read_webhook_agent_registration(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        require_current: Callable[[], None],
        expected_grant: UnattendedGrant | None = None,
    ) -> tuple[str, WebhookAgentRegistration] | None:
        """Read enrollment for cleanup or confirm an exact current grant after a save."""
        owner = self._require_owner(owner_user_id, actor_user_id)
        require_current()
        state = self._store.load(owner)
        require_current()
        matching = [grant for grant in state.grants if grant.webhook_registration is not None]
        if len(matching) != 1:
            return None
        (grant,) = matching
        if expected_grant is not None and (
            grant != expected_grant or state.paused or not grant.active(self._now())
        ):
            return None
        registration = grant.webhook_registration
        return (grant.grant_id, registration) if registration is not None else None

    def retire_webhook_agent_consent(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        grant_id: str,
        binding_digest: str,
        require_current: Callable[[], None],
        retire_key: Callable[[], None],
    ) -> None:
        """Close admission durably, then remove the exact key and the retired grant."""
        owner = self._require_owner(owner_user_id, actor_user_id)

        def exact_grant(state: OwnerState) -> UnattendedGrant:
            require_current()
            matches = [
                grant
                for grant in state.grants
                if grant.source == WEBHOOK_AGENT_SOURCE
                and grant.grant_id == grant_id
                and grant.binding_digest == binding_digest
            ]
            if len(matches) != 1:
                raise PermissionError("exact private webhook grant required")
            return matches[0]

        def revoke(state: OwnerState) -> OwnerState:
            grant = exact_grant(state)
            retired = (
                grant if grant.revoked_at is not None else replace(grant, revoked_at=self._now())
            )
            return replace(
                state, grants=tuple(retired if item == grant else item for item in state.grants)
            )

        def finish(state: OwnerState) -> OwnerState:
            grant = exact_grant(state)
            if grant.revoked_at is None:
                raise PermissionError("private webhook retirement is not current")
            retire_key()
            return replace(state, grants=tuple(item for item in state.grants if item != grant))

        self._store.mutate(owner, revoke, before_replace=require_current)
        self._store.mutate(owner, finish, before_replace=require_current)

    def admit_webhook_agent(self, owner: str, binding_digest: str) -> UnattendedTicket | None:
        """Admit only one exact reviewed sender and target under current consent."""
        owner = validate_user_id(owner)
        if not _valid_digest(binding_digest):
            return None
        result = self._decide(
            owner,
            UnattendedKind.MONITOR,
            WEBHOOK_AGENT_SOURCE,
            None,
            None,
            False,
            binding_digest=binding_digest,
        )
        return self._admission(result, None, None, binding_digest)[1]

    def can_publish_calendar_notice(
        self, monitor: UnattendedTicket, notify: UnattendedTicket
    ) -> bool:
        """Recheck both exact calendar tickets against one owner state and clock sample."""
        binding = monitor.binding_digest
        if (
            monitor.kind is not UnattendedKind.MONITOR
            or notify.kind is not UnattendedKind.NOTIFY
            or notify.owner_user_id != monitor.owner_user_id
            or binding is None
            or notify.binding_digest != binding
            or any(
                t.source != _CALENDAR_SOURCE or t.action_class is not None
                for t in (monitor, notify)
            )
        ):
            return False
        try:
            owner = validate_user_id(monitor.owner_user_id)
            snapshot = self._store.load(owner), self._now()
        except (FileLockTimeoutError, ValueError, OSError, KeyError, TypeError):
            return False
        for ticket in (monitor, notify):
            current = self._check_calendar(
                owner,
                ticket.kind,
                ticket.channel,
                binding,
                grant_id=ticket.grant_id,
                snapshot=snapshot,
            )
            if (
                not current.allowed
                or current.grant_id != ticket.grant_id
                or current.revision != ticket.revision
            ):
                return False
        return True

    def admit_monitor_inbox(self, owner: str, binding_digest: str) -> UnattendedTicket | None:
        result = self._check_monitor_inbox(owner, binding_digest)
        return self._admission(result, "inbox", None, binding_digest)[1]

    def _check_monitor_inbox(
        self, owner: str, binding_digest: str, *, grant_id: str | None = None
    ) -> GateResult:
        try:
            owner = validate_user_id(owner)
            if not _valid_digest(binding_digest):
                raise ValueError("invalid monitor Inbox binding")
        except ValueError:
            return GateResult(
                GateDecision.DENY,
                "invalid_request",
                owner,
                UnattendedKind.NOTIFY,
                _MONITOR_INBOX_SOURCE,
            )
        return self._decide(
            owner,
            UnattendedKind.NOTIFY,
            _MONITOR_INBOX_SOURCE,
            "inbox",
            None,
            False,
            binding_digest=binding_digest,
            grant_id=grant_id,
        )

    def _check_calendar(
        self,
        owner: str,
        kind: UnattendedKind,
        channel: str | None,
        binding_digest: str,
        *,
        grant_id: str | None = None,
        snapshot: tuple[OwnerState, datetime] | None = None,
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
            snapshot=snapshot,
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
            ticket.source == _MONITOR_INBOX_SOURCE
            and ticket.kind is UnattendedKind.NOTIFY
            and ticket.channel == "inbox"
            and ticket.action_class is None
            and ticket.binding_digest is not None
        ):
            current = self._check_monitor_inbox(
                ticket.owner_user_id, ticket.binding_digest, grant_id=ticket.grant_id
            )
        elif (
            ticket.source == WEBHOOK_AGENT_SOURCE
            and ticket.kind is UnattendedKind.MONITOR
            and ticket.channel is None
            and ticket.action_class is None
            and _valid_digest(ticket.binding_digest)
        ):
            current = self._decide(
                ticket.owner_user_id,
                ticket.kind,
                ticket.source,
                None,
                None,
                False,
                binding_digest=ticket.binding_digest,
                grant_id=ticket.grant_id,
            )
        elif (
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
