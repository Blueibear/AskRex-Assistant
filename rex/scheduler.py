"""
Scheduler module for Rex AI Assistant.

This file is a merge-resolved, compatibility-first scheduler that supports both
older "JobDefinition" style jobs and newer "ScheduledJob" style jobs.

Supported APIs (both):
- Legacy:
    scheduler.register_handler(name, handler)
    job = scheduler.add_job(name, interval_seconds, handler_name, job_id=..., enabled=..., metadata=...)
    scheduler.list_jobs() -> list[JobDefinition/ScheduledJob]
    scheduler.run_job(job_id, manual=True|False) -> bool
    scheduler.run_due_jobs() -> list[str]
    scheduler.get_job(job_id) -> JobDefinition|None

- Newer:
    scheduler.register_callback(name, callback)
    job = scheduler.add_job(job_id=..., name=..., schedule="interval:600", callback_name=..., workflow_id=..., ...)
    scheduler.run_job(job_id, force=True|False) -> bool
    scheduler.start() / scheduler.stop() for background loop (optional)
    scheduler.update_job(job_id, **updates)

Persistence:
- Defaults to: scheduler/jobs.json in the canonical runtime data directory
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as local_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rex.file_transactions import (
    FileLockTimeoutError,
    atomic_write_text,
    file_transaction,
    holds_file_transaction,
)
from rex.identity import validate_user_id
from rex.runtime_paths import data_dir

logger = logging.getLogger(__name__)

# Handler signature used by both styles:
# We pass the job object itself to the callback.
JobCallback = Callable[["ScheduledJob"], None]
_DEFERRED_RECHECK = timedelta(minutes=1)
AGENT_MONITOR_CALLBACK = "owner_agent_monitor"
SCHEDULED_LIGHT_CALLBACK = "owner_scheduled_light"
_OWNER_CALLBACKS = {AGENT_MONITOR_CALLBACK, SCHEDULED_LIGHT_CALLBACK}
CALENDAR_MONITOR_JOB_ID = "resident_calendar_monitor"
INBOX_AGENT_JOB_ID = "resident_inbox_agent"
HOME_LIGHT_AGENT_JOB_ID = "resident_home_light_agent"
REPOSITORY_AGENT_JOB_ID = "resident_repository_agent"
TIMER_AGENT_JOB_ID = "resident_timer_agent"
FILE_AGENT_JOB_ID = "resident_file_agent"
DREAMING_JOB_ID = "resident_memory_dreaming"
_RESIDENT_CALLBACKS = {
    CALENDAR_MONITOR_JOB_ID,
    DREAMING_JOB_ID,
    INBOX_AGENT_JOB_ID,
    HOME_LIGHT_AGENT_JOB_ID,
    REPOSITORY_AGENT_JOB_ID,
    TIMER_AGENT_JOB_ID,
    FILE_AGENT_JOB_ID,
}
_DREAMING_NAME = "Private memory rehearsal"
_DREAMING_SCHEDULE = "interval:86400"
_DREAMING_OWNER_KEY = "rehearsal_owner"
_LIGHT_OCCURRENCE_WINDOW = timedelta(minutes=1)


class ScheduledJobDeferred(Exception):
    """The callback confirmed that it did not start the occurrence."""


class ScheduledJobInterrupted(Exception):
    """The occurrence must advance, but its result is unavailable."""


class MonitorScheduleConflict(ValueError):
    """A general scheduler edit would change an owner-approved monitor binding."""


class SchedulerStorageError(OSError):
    """The scheduler could not load or persist managed jobs."""

    def __init__(self, *, reading: bool = False) -> None:
        super().__init__(
            "Could not read scheduled jobs." if reading else "Could not save scheduled jobs."
        )


@dataclass
class SchedulerMetrics:
    """Cumulative metrics for scheduler execution."""

    total_runs: int = 0
    successful_runs: int = 0
    failed_runs: int = 0
    interrupted_runs: int = 0
    last_run_at: datetime | None = None
    last_failure_at: datetime | None = None


def _utc_now() -> datetime:
    return datetime.now()


def _ensure_tz(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_tz(value)
    if isinstance(value, str) and value.strip():
        try:
            return _ensure_tz(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def _schedule_from_interval(interval_seconds: int) -> str:
    return f"interval:{int(interval_seconds)}"


def _interval_from_schedule(schedule: str) -> int:
    s = (schedule or "").strip().lower()
    if s.startswith("interval:"):
        try:
            return int(s.split(":", 1)[1].strip())
        except ValueError:
            return 3600
    return 3600


def _calculate_next_run(schedule: str, from_time: datetime | None = None) -> datetime:
    base = _ensure_tz(from_time or _utc_now())
    seconds = _interval_from_schedule(schedule)
    return base + timedelta(seconds=seconds)


@dataclass(frozen=True, slots=True)
class DailyMonitorSchedule:
    """A reviewed wall-clock time that belongs to an explicitly selected IANA zone."""

    at: local_time
    zone: ZoneInfo

    @classmethod
    def parse(cls, schedule: str) -> DailyMonitorSchedule:
        match = re.fullmatch(
            r"daily:([01][0-9]|2[0-3]):([0-5][0-9])@([A-Za-z0-9_+/-]{1,100})", schedule
        )
        if match is None:
            raise ValueError("invalid daily monitor schedule")
        hour, minute, key = match.groups()
        try:
            return cls(local_time(int(hour), int(minute)), ZoneInfo(key))
        except ZoneInfoNotFoundError:
            raise ValueError("unknown daily monitor time zone") from None

    @property
    def label(self) -> str:
        return f"Every day at {self.at:%H:%M} ({self.zone.key})"

    def _occurrence(self, day: date) -> datetime | None:
        wall_clock = datetime.combine(day, self.at)
        # Pick the first instant when a local time repeats. Skip a missing local time.
        instant = wall_clock.replace(tzinfo=self.zone, fold=0).astimezone(UTC)
        return instant if instant.astimezone(self.zone).replace(tzinfo=None) == wall_clock else None

    def includes(self, instant: datetime) -> bool:
        return self._occurrence(instant.astimezone(self.zone).date()) == instant

    def next_after(self, instant: datetime) -> datetime:
        day = instant.astimezone(self.zone).date()
        for offset in range(8):
            occurrence = self._occurrence(day + timedelta(days=offset))
            if occurrence is not None and occurrence > instant:
                return occurrence
        raise ValueError("no upcoming daily monitor occurrence")


@dataclass(frozen=True, slots=True)
class AgentMonitorBinding:
    owner_user_id: str
    agent_id: str
    workspace_scope: str
    definition_digest: str

    def __post_init__(self) -> None:
        from rex.agents.definition import _require_identifier, validate_workspace_scope

        validate_user_id(self.owner_user_id)
        _require_identifier(self.agent_id, "agent_id")
        validate_workspace_scope(self.workspace_scope)
        digest = self.definition_digest
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            raise ValueError("invalid monitor definition digest")


@dataclass(frozen=True, slots=True)
class ScheduledLightBinding:
    approval_id: str
    step_digest: str
    first_run: datetime
    interval_seconds: int
    connection_digest: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.approval_id, str)
            or re.fullmatch(r"apr_[0-9a-f]{32}", self.approval_id) is None
            or not isinstance(self.step_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", self.step_digest) is None
            or not isinstance(self.first_run, datetime)
            or self.first_run.utcoffset() is None
            or type(self.interval_seconds) is not int
            or not 3600 <= self.interval_seconds <= 86400
            or (
                self.connection_digest is not None
                and (
                    not isinstance(self.connection_digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", self.connection_digest) is None
                )
            )
        ):
            raise ValueError("A valid reviewed step and hourly or slower schedule are required")
        object.__setattr__(self, "first_run", self.first_run.astimezone(UTC))

    def digest(self) -> str:
        fields: list[str | int] = [
            "scheduled-light/v1",
            self.approval_id,
            self.step_digest,
            self.first_run.isoformat(),
            self.interval_seconds,
        ]
        if self.connection_digest is not None:
            fields[0] = "scheduled-light/v2"
            fields.append(self.connection_digest)
        payload = json.dumps(
            fields,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("ascii")).hexdigest()

    def includes(self, due_at: datetime) -> bool:
        interval = timedelta(seconds=self.interval_seconds)
        return due_at >= self.first_run and (due_at - self.first_run) % interval == timedelta()

    def next_after(self, now: datetime) -> datetime:
        interval = timedelta(seconds=self.interval_seconds)
        return self.first_run + interval * ((now - self.first_run) // interval + 1)


@dataclass(frozen=True, slots=True)
class ScheduledLightRegistration:
    owner_user_id: str
    grant_id: str
    binding: ScheduledLightBinding

    def __post_init__(self) -> None:
        validate_user_id(self.owner_user_id)
        if not isinstance(self.grant_id, str) or not re.fullmatch(
            r"ugrant-[0-9a-f]{24}", self.grant_id
        ):
            raise ValueError("invalid scheduled light grant")

    @property
    def job_id(self) -> str:
        return f"light-{self.grant_id}"


@dataclass
class ScheduledJob:
    """
    Unified job model.

    Fields cover the newer scheduler, but we provide legacy-compatible aliases:
    - interval_seconds property (derived from schedule)
    - handler_name alias for callback_name
    - next_run_at alias for next_run
    - last_run_at used by legacy systems
    """

    # Required
    job_id: str
    name: str

    # Scheduling
    schedule: str = field(default_factory=lambda: "interval:3600")
    enabled: bool = True
    next_run: datetime = field(default_factory=_utc_now)
    last_run_at: datetime | None = None
    last_scheduled_run: datetime | None = None

    # Execution
    callback_name: str | None = None
    workflow_id: str | None = None

    # Limits and stats
    max_runs: int | None = None
    run_count: int = 0

    # Extra
    metadata: dict[str, Any] = field(default_factory=dict)
    deferred_until: datetime | None = None
    last_interrupted_at: datetime | None = None
    agent_monitor: AgentMonitorBinding | None = None
    _generation: str | None = field(default=None, repr=False)
    _dispatch_claimed: bool = field(default=False, repr=False)
    scheduled_light: ScheduledLightRegistration | None = None

    # ---------- Legacy compatibility aliases ----------

    @property
    def owner_user_id(self) -> str | None:
        if self.agent_monitor is not None:
            return self.agent_monitor.owner_user_id
        if self.scheduled_light is not None:
            return self.scheduled_light.owner_user_id
        owner = self.metadata.get("owner_user_id")
        return owner if isinstance(owner, str) and owner else None

    def _matches_due_scope(self, *, agent_monitors_only: bool, owner_automation_only: bool) -> bool:
        return (not agent_monitors_only or self.agent_monitor is not None) and (
            not owner_automation_only
            or self.callback_name in _OWNER_CALLBACKS
            or self._is_resident_maintenance()
        )

    def _is_resident_maintenance(self) -> bool:
        return (
            self.job_id in _RESIDENT_CALLBACKS
            and self.callback_name == self.job_id
            and self.owner_user_id is None
            and self.workflow_id is None
        )

    def is_resident_dreaming_for(self, owner_user_id: str) -> bool:
        return (
            self.job_id == DREAMING_JOB_ID
            and self._is_resident_maintenance()
            and self.schedule == _DREAMING_SCHEDULE
            and self.metadata == {_DREAMING_OWNER_KEY: owner_user_id}
        )

    @property
    def interval_seconds(self) -> int:
        return (
            86400
            if self.daily_monitor_schedule is not None
            else _interval_from_schedule(self.schedule)
        )

    @property
    def daily_monitor_schedule(self) -> DailyMonitorSchedule | None:
        if self.agent_monitor is not None and self.schedule.startswith("daily:"):
            return DailyMonitorSchedule.parse(self.schedule)
        return None

    @property
    def handler_name(self) -> str:
        # Legacy expects a string handler_name. Prefer callback_name; fallback to empty.
        return self.callback_name or ""

    @property
    def next_run_at(self) -> datetime:
        return self.next_run

    @next_run_at.setter
    def next_run_at(self, value: datetime) -> None:
        self.next_run = _ensure_tz(value)

    # ---------- Serialization ----------

    def to_dict(self) -> dict[str, Any]:
        record = {
            "job_id": self.job_id,
            "name": self.name,
            "schedule": self.schedule,
            "enabled": self.enabled,
            "next_run": _ensure_tz(self.next_run).isoformat(),
            "last_run_at": _ensure_tz(self.last_run_at).isoformat() if self.last_run_at else None,
            "last_scheduled_run": (
                _ensure_tz(self.last_scheduled_run).isoformat() if self.last_scheduled_run else None
            ),
            "max_runs": self.max_runs,
            "run_count": self.run_count,
            "callback_name": self.callback_name,
            "workflow_id": self.workflow_id,
            "metadata": self.metadata or {},
        }
        if self.deferred_until is not None:
            record["deferred_until"] = self.deferred_until.isoformat()
        if self._generation is not None:
            record["generation"] = self._generation
        if self._dispatch_claimed:
            record["dispatch_claimed"] = True
        if self.last_interrupted_at is not None:
            record["last_interrupted_at"] = _ensure_tz(self.last_interrupted_at).isoformat()
        if self.agent_monitor is not None:
            binding = self.agent_monitor
            record["agent_monitor"] = {
                "owner_user_id": binding.owner_user_id,
                "agent_id": binding.agent_id,
                "workspace_scope": binding.workspace_scope,
                "definition_digest": binding.definition_digest,
                # Older Core versions reject the unfamiliar binding instead of
                # interpreting the new cadence as their default hourly interval.
                **({"daily_schedule": self.schedule} if self.schedule.startswith("daily:") else {}),
            }
        if self.scheduled_light is not None:
            registration = self.scheduled_light
            light_record = {
                "owner_user_id": registration.owner_user_id,
                "grant_id": registration.grant_id,
                "approval_id": registration.binding.approval_id,
                "step_digest": registration.binding.step_digest,
                "first_run": registration.binding.first_run.isoformat(),
                "interval_seconds": registration.binding.interval_seconds,
            }
            if registration.binding.connection_digest is not None:
                light_record["connection_digest"] = registration.binding.connection_digest
            record["scheduled_light"] = light_record
        return record

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScheduledJob:
        # Accept both legacy and newer keys.
        job_id = data.get("job_id") or data.get("id") or str(uuid.uuid4())
        name = data.get("name") or "Unnamed Job"

        # Legacy: interval_seconds + handler_name + next_run_at
        interval_seconds = data.get("interval_seconds")
        handler_name = data.get("handler_name")
        next_run_at = data.get("next_run_at")

        # New: schedule + callback_name + next_run
        schedule = data.get("schedule")
        callback_name = data.get("callback_name")

        enabled = bool(data.get("enabled", True))
        metadata = dict(data.get("metadata", {}) or {})

        # Decide schedule
        if not schedule:
            if interval_seconds is not None:
                schedule = _schedule_from_interval(int(interval_seconds))
            else:
                schedule = "interval:3600"

        # Decide callback_name
        if not callback_name:
            if handler_name:
                callback_name = str(handler_name)
        if callback_name is not None and not isinstance(callback_name, str):
            raise ValueError("invalid scheduled callback")
        raw_binding = data.get("agent_monitor")
        binding = None
        if raw_binding is not None:
            if not isinstance(raw_binding, dict):
                raise ValueError("invalid scheduled monitor binding")
            fields = dict(raw_binding)
            if schedule.startswith("daily:"):
                if fields.pop("daily_schedule", None) != schedule:
                    raise ValueError("invalid daily monitor binding")
            binding = AgentMonitorBinding(**fields)
        if (callback_name == AGENT_MONITOR_CALLBACK) != (binding is not None):
            raise ValueError("invalid scheduled monitor binding")

        # Parse times
        next_run = _parse_dt(data.get("next_run")) or _parse_dt(next_run_at)
        last_run = _parse_dt(data.get("last_run_at"))
        last_scheduled_run = _parse_dt(data.get("last_scheduled_run"))

        scheduled_light = None
        raw_light = data.get("scheduled_light")
        if (callback_name == SCHEDULED_LIGHT_CALLBACK) != (raw_light is not None):
            raise ValueError("invalid scheduled light binding")
        if raw_light is not None:
            legacy_fields = {
                "owner_user_id",
                "grant_id",
                "approval_id",
                "step_digest",
                "first_run",
                "interval_seconds",
            }
            if (
                not isinstance(raw_light, dict)
                or set(raw_light) not in (legacy_fields, legacy_fields | {"connection_digest"})
                or ("connection_digest" in raw_light and raw_light["connection_digest"] is None)
                or (first_run := _parse_dt(raw_light["first_run"])) is None
            ):
                raise ValueError("invalid scheduled light binding")
            light = ScheduledLightBinding(
                raw_light["approval_id"],
                raw_light["step_digest"],
                first_run,
                raw_light["interval_seconds"],
                raw_light.get("connection_digest"),
            )
            scheduled_light = ScheduledLightRegistration(
                raw_light["owner_user_id"], raw_light["grant_id"], light
            )
            if (
                job_id != scheduled_light.job_id
                or schedule != _schedule_from_interval(light.interval_seconds)
                or (stored_next := _parse_dt(data.get("next_run"))) is None
                or stored_next.utcoffset() is None
                or not light.includes(stored_next)
                or type(data.get("enabled")) is not bool
                or data.get("workflow_id") is not None
                or data.get("max_runs") is not None
                or not data.get("generation")
            ):
                raise ValueError("invalid scheduled light occurrence")

        # If next_run missing, compute it
        if next_run is None:
            next_run = _calculate_next_run(schedule)
        if binding is not None and (
            _parse_dt(data.get("next_run")) is None
            or next_run.utcoffset() is None
            or type(data.get("enabled")) is not bool
            or data.get("workflow_id") is not None
            or not data.get("generation")
        ):
            raise ValueError("invalid scheduled monitor occurrence")
        if (
            binding is not None
            and schedule.startswith("daily:")
            and not DailyMonitorSchedule.parse(schedule).includes(next_run)
        ):
            raise ValueError("invalid daily monitor occurrence")

        return cls(
            job_id=str(job_id),
            name=str(name),
            schedule=str(schedule),
            enabled=enabled,
            next_run=_ensure_tz(next_run),
            last_run_at=_ensure_tz(last_run) if last_run else None,
            last_scheduled_run=_ensure_tz(last_scheduled_run) if last_scheduled_run else None,
            max_runs=data.get("max_runs"),
            run_count=int(data.get("run_count", 0) or 0),
            callback_name=callback_name,
            workflow_id=data.get("workflow_id"),
            metadata=metadata,
            deferred_until=_parse_dt(data.get("deferred_until")),
            last_interrupted_at=_parse_dt(data.get("last_interrupted_at")),
            agent_monitor=binding,
            _generation=data.get("generation"),
            _dispatch_claimed=data.get("dispatch_claimed", False),
            scheduled_light=scheduled_light,
        )


# Backwards-compatible export name used in older code
JobDefinition = ScheduledJob


def task_schedule_statuses(
    owner: str, jobs: Sequence[ScheduledJob], *, now: datetime | None = None
) -> Iterator[tuple[ScheduledJob, bool]]:
    """Project owned schedule rows without settling or dispatching occurrences."""
    from rex.proactivity.unattended import UnattendedAuthority
    from rex.workflow import Workflow

    now = now if now is not None else _utc_now()
    consent = None
    for job in jobs:
        if job.owner_user_id != owner:
            continue
        registration = job.scheduled_light
        enabled = job.enabled
        if enabled and registration is not None:
            binding = registration.binding
            if binding.connection_digest is None:
                enabled = False
            else:
                if consent is None:
                    consent = UnattendedAuthority().scheduled_light_consent_deadlines(owner)
                expiry = consent.get((registration.grant_id, binding.digest()))
                next_run = job.next_run
                if now - next_run >= _LIGHT_OCCURRENCE_WINDOW:
                    next_run = binding.next_after(now)
                enabled = expiry is not None and next_run < expiry
                if enabled:
                    try:
                        Workflow.load_approved_single_step(
                            binding.approval_id, binding.step_digest, actor_user_id=owner
                        )
                    except ValueError:
                        enabled = False
                if enabled and next_run != job.next_run:
                    job = replace(job, next_run=next_run)
        yield job, enabled


def scheduler_jobs_path() -> Path:
    """Locate the shared scheduler store independently of the process directory."""
    return data_dir() / "scheduler" / "jobs.json"


class Scheduler:
    """
    Job scheduler with persistent storage.

    You can use it in two ways:
    - Manually: call run_due_jobs() periodically.
    - Background: call start() to run due jobs in a daemon thread.

    Execution requires a registered callback. Jobs without a handler retain
    their pending occurrence with a short recheck delay.
    """

    def __init__(
        self,
        jobs_file: Path | None = None,
        *,
        storage_path: Path | None = None,
        now_func: Callable[[], datetime] | None = None,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        if jobs_file is None and storage_path is not None:
            jobs_file = storage_path
        self.jobs_file = jobs_file if jobs_file is not None else scheduler_jobs_path()
        self.jobs_file.parent.mkdir(parents=True, exist_ok=True)

        self._now = now_func or _utc_now
        self._poll_interval = float(poll_interval_seconds)

        self._lock = threading.RLock()
        self._jobs: dict[str, ScheduledJob] = {}
        self._stored_rows: dict[str, dict[str, Any]] = {}
        self._snapshot: str | None = None
        self._callbacks: dict[str, JobCallback] = {}
        self._admit_scheduled_light: Callable[[ScheduledJob], bool] | None = None
        self._metrics = SchedulerMetrics()

        self._running = False
        self._thread: threading.Thread | None = None

        if self.jobs_file.exists():
            with self.store_transaction(reading=True):
                pass

    # -------------------------
    # Persistence
    # -------------------------

    @contextmanager
    def store_transaction(self, *, reading: bool = False) -> Iterator[None]:
        """Hold the shared store lock for a read or a read-check-write operation."""
        with self._lock:
            try:
                with file_transaction(self.jobs_file):
                    self._refresh_jobs()
                    yield
            except SchedulerStorageError:
                raise
            except OSError as exc:
                logger.error("Could not access the scheduler store (%s)", type(exc).__name__)
                raise SchedulerStorageError(reading=reading) from None

    def _refresh_jobs(self) -> None:
        try:
            try:
                snapshot = self.jobs_file.read_text(encoding="utf-8")
            except FileNotFoundError:
                snapshot = "[]"
            if snapshot == self._snapshot:
                return
            raw = json.loads(snapshot)
            # Accept both the legacy object wrapper and the current array.
            items = raw.get("jobs") if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                raise ValueError("invalid scheduler snapshot")
            jobs: dict[str, ScheduledJob] = {}
            rows: dict[str, dict[str, Any]] = {}
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("invalid scheduled job")
                schedule = item.get("schedule")
                if schedule is not None and not isinstance(schedule, str):
                    raise ValueError("invalid scheduled job")
                generation = item.get("generation")
                if generation is not None and not isinstance(generation, str):
                    raise ValueError("invalid scheduled job")
                if not isinstance(item.get("dispatch_claimed", False), bool):
                    raise ValueError("invalid scheduler claim")
                job = ScheduledJob.from_dict(item)
                if job.job_id in jobs:
                    raise ValueError("duplicate scheduled job")
                jobs[job.job_id] = job
                rows[job.job_id] = item
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            logger.error("Could not load scheduler state (%s)", type(exc).__name__)
            raise SchedulerStorageError(reading=True) from None
        for job_id, job in jobs.items():
            local = self._jobs.get(job_id)
            if local is not None and local._generation == job._generation:
                # Preserve local references and only apply changes committed by another writer.
                if rows[job_id] != self._stored_rows.get(job_id):
                    vars(local).update(vars(job))
                jobs[job_id] = local
        self._jobs = jobs
        self._stored_rows = rows
        self._snapshot = snapshot

    def _write_jobs(self, *, before_replace: Callable[[], None] | None = None) -> None:
        rows = {job_id: job.to_dict() for job_id, job in self._jobs.items()}
        snapshot = json.dumps(list(rows.values()), indent=2)
        if before_replace is None:
            atomic_write_text(self.jobs_file, snapshot)
        else:
            atomic_write_text(self.jobs_file, snapshot, before_replace=before_replace)
        self._stored_rows = deepcopy(rows)
        self._snapshot = snapshot

    def _save_jobs(self) -> bool:
        try:
            with self.store_transaction():
                self._write_jobs()
        except Exception as exc:
            # Dispatch may already have happened. Keep the settled state in
            # memory so a write failure does not immediately run it again.
            logger.error("Could not persist scheduler state (%s)", type(exc).__name__)
            return False
        return True

    @contextmanager
    def _edit_job(
        self, job_id: str, *, before_replace: Callable[[], None] | None = None
    ) -> Iterator[ScheduledJob | None]:
        with self.store_transaction():
            original = self._jobs.get(job_id)
            # Keep the original object for any in-flight callback using it.
            original_fields = vars(original).copy() if original is not None else {}
            try:
                yield original
                if original is not None or job_id in self._jobs:
                    try:
                        self._write_jobs(before_replace=before_replace)
                    except MonitorScheduleConflict:
                        raise
                    except Exception as exc:
                        logger.error(
                            "Could not persist scheduled job edit (%s)", type(exc).__name__
                        )
                        raise SchedulerStorageError() from None
            except BaseException:
                if original is None:
                    self._jobs.pop(job_id, None)
                else:
                    vars(original).update(original_fields)
                    self._jobs[job_id] = original
                raise

    # -------------------------
    # Registration
    # -------------------------

    def register_handler(self, name: str, handler: JobCallback) -> None:
        """Legacy name for registering callbacks."""
        self.register_callback(name, handler)

    def register_callback(self, name: str, callback: JobCallback) -> None:
        with self._lock:
            self._callbacks[str(name)] = callback
            logger.debug("Registered scheduler callback: %s", name)

    def register_scheduled_light_callback(
        self, callback: JobCallback, *, check_admission: Callable[[ScheduledJob], bool]
    ) -> None:
        with self._lock:
            self.register_callback(SCHEDULED_LIGHT_CALLBACK, callback)
            self._admit_scheduled_light = check_admission

    @property
    def callbacks(self) -> dict[str, JobCallback]:
        """Expose registered callbacks for compatibility with older tests."""
        return self._callbacks

    def _calculate_next_run(self, schedule: str, *, from_time: datetime | None = None) -> datetime:
        """Compatibility wrapper for test suites expecting this method."""
        return _calculate_next_run(schedule, from_time=from_time)

    def _job_now(self, job: ScheduledJob) -> datetime:
        now = self._now()
        return now.astimezone(UTC) if job.callback_name in _OWNER_CALLBACKS else _ensure_tz(now)

    def _next_occurrence(self, job: ScheduledJob, now: datetime) -> datetime:
        after = max(now, job.next_run)
        if job.scheduled_light is not None:
            return job.scheduled_light.binding.next_after(after)
        if daily := job.daily_monitor_schedule:
            return daily.next_after(after)
        return _calculate_next_run(job.schedule, from_time=after)

    def monitor_clock(self) -> datetime:
        return self._now().astimezone(UTC)

    def update_next_run(self, job_id: str) -> None:
        """Recalculate and update a job's next_run based on its schedule."""
        with self._edit_job(job_id) as job:
            if job is not None:
                if job.callback_name in _OWNER_CALLBACKS:
                    raise MonitorScheduleConflict("bound schedules require owner registration")
                next_run = _calculate_next_run(job.schedule, from_time=self._now())
                if job.next_run != next_run:
                    job._dispatch_claimed = False
                job.next_run = next_run

    # -------------------------
    # CRUD
    # -------------------------

    def bind_resident_dreaming(self, owner_user_id: str) -> bool:
        """Register the private rehearsal without reassigning an existing owner."""
        owner = validate_user_id(owner_user_id)
        with self.store_transaction():
            existing = self._jobs.get(DREAMING_JOB_ID)
            if existing is not None:
                if existing.is_resident_dreaming_for(owner):
                    return True
                if (
                    not existing._is_resident_maintenance()
                    or existing.name != _DREAMING_NAME
                    or existing.schedule != _DREAMING_SCHEDULE
                    or existing.metadata
                    or existing.max_runs is not None
                ):
                    return False

            # An ownerless legacy row has no attributable occurrence to resume.
            with self._edit_job(DREAMING_JOB_ID):
                self._jobs[DREAMING_JOB_ID] = ScheduledJob(
                    job_id=DREAMING_JOB_ID,
                    name=_DREAMING_NAME,
                    schedule=_DREAMING_SCHEDULE,
                    enabled=existing.enabled if existing is not None else True,
                    next_run=_calculate_next_run(_DREAMING_SCHEDULE, from_time=self._now()),
                    callback_name=DREAMING_JOB_ID,
                    metadata={_DREAMING_OWNER_KEY: owner},
                    _generation=uuid.uuid4().hex,
                )
        return True

    def add_agent_monitor(
        self,
        binding: AgentMonitorBinding,
        *,
        name: str,
        interval_seconds: int,
        check_registration: Callable[[], bool],
        confirmed_pause: tuple[str, str] | None = None,
        confirmed_replacement: tuple[str, str] | None = None,
        daily_schedule: str | None = None,
    ) -> ScheduledJob | None:
        """Persist a Core binding only while its registration authority is current."""
        if type(interval_seconds) is not int or not 60 <= interval_seconds <= 86400:
            raise ValueError("monitor interval must be between 60 and 86400 seconds")
        daily = DailyMonitorSchedule.parse(daily_schedule) if daily_schedule is not None else None
        schedule = (
            daily_schedule
            if daily_schedule is not None
            else _schedule_from_interval(interval_seconds)
        )
        if confirmed_pause is not None and confirmed_replacement is not None:
            raise ValueError("ambiguous monitor registration")
        review = confirmed_pause or confirmed_replacement
        job_id = str(uuid.uuid4()) if review is None else review[0]

        def require_registration() -> None:
            if self._jobs.get(job_id) is not collision and not check_registration():
                raise MonitorScheduleConflict(
                    "monitor registration authority changed before saving"
                )

        with self._edit_job(job_id, before_replace=require_registration) as collision:
            if review is not None:
                if collision is None or collision.schedule != schedule or not check_registration():
                    return None
                if confirmed_replacement is not None:
                    if self.monitor_replacement_revision(collision, binding) != review[1] or any(
                        other.job_id != job_id
                        and other.agent_monitor is not None
                        and other.agent_monitor.owner_user_id == binding.owner_user_id
                        and other.agent_monitor.agent_id == binding.agent_id
                        for other in self._jobs.values()
                    ):
                        return None
                elif (
                    collision.agent_monitor != binding
                    or self.monitor_pause_revision(collision) != review[1]
                ):
                    return None
                # A callback for the previous binding or pause cannot claim
                # or settle this new occurrence.
                now = self.monitor_clock()
                if daily is not None:
                    if collision._dispatch_claimed:
                        now = max(now, collision.next_run)
                    if collision.last_scheduled_run is not None:
                        now = max(now, collision.last_scheduled_run)
                    next_run = daily.next_after(now)
                else:
                    next_run = max(
                        _calculate_next_run(schedule, from_time=now),
                        collision.next_run + timedelta(microseconds=1),
                    )
                job = replace(
                    collision,
                    name=name if confirmed_replacement is not None else collision.name,
                    agent_monitor=binding,
                    enabled=True,
                    next_run=next_run,
                    deferred_until=None,
                    _generation=uuid.uuid4().hex,
                    _dispatch_claimed=False,
                )
                self._jobs[job_id] = job
                return job
            if collision is not None:
                raise MonitorScheduleConflict("monitor job identity already exists")
            if not check_registration():
                return None
            for existing in self._jobs.values():
                prior = existing.agent_monitor
                if prior is None or (prior.owner_user_id, prior.agent_id) != (
                    binding.owner_user_id,
                    binding.agent_id,
                ):
                    continue
                if prior == binding and existing.enabled and existing.schedule == schedule:
                    return existing
                raise MonitorScheduleConflict(
                    "remove the existing monitor schedule before registering"
                )
            now = self.monitor_clock()
            job = ScheduledJob(
                job_id=job_id,
                name=name,
                schedule=schedule,
                next_run=(
                    daily.next_after(now) if daily else _calculate_next_run(schedule, from_time=now)
                ),
                callback_name=AGENT_MONITOR_CALLBACK,
                agent_monitor=binding,
                _generation=uuid.uuid4().hex,
            )
            self._jobs[job_id] = job
        return job

    @staticmethod
    def monitor_replacement_revision(job: ScheduledJob, binding: AgentMonitorBinding) -> str | None:
        """Bind fresh owner review to a stale schedule and its replacement definition."""
        prior = job.agent_monitor
        if (
            prior is None
            or job.callback_name != AGENT_MONITOR_CALLBACK
            or (prior.owner_user_id, prior.agent_id, prior.workspace_scope)
            != (binding.owner_user_id, binding.agent_id, binding.workspace_scope)
            or prior.definition_digest == binding.definition_digest
            or (job.max_runs is not None and job.run_count >= job.max_runs)
        ):
            return None
        # Routine settlement or deferral does not change the reviewed binding.
        record = json.dumps(
            [
                "monitor-replacement/v1",
                job.job_id,
                job._generation,
                job.enabled,
                job.schedule,
                prior.definition_digest,
                binding.definition_digest,
            ],
            ensure_ascii=True,
        )
        return hashlib.sha256(record.encode("ascii")).hexdigest()

    @staticmethod
    def monitor_pause_revision(job: ScheduledJob) -> str | None:
        """Identify the exact paused scheduler record approved for resumption."""
        if (
            job.agent_monitor is None
            or job.enabled
            or (job.max_runs is not None and job.run_count >= job.max_runs)
        ):
            return None
        record = json.dumps(job.to_dict(), sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(record.encode("ascii")).hexdigest()

    @staticmethod
    def monitor_inbox_revision(job: ScheduledJob) -> str | None:
        """Bind Inbox consent to one active configuration across its occurrences."""
        binding = job.agent_monitor
        if (
            binding is None
            or job.callback_name != AGENT_MONITOR_CALLBACK
            or not job.enabled
            or not job._generation
            or (job.max_runs is not None and job.run_count >= job.max_runs)
        ):
            return None
        record = json.dumps(
            [
                job.job_id,
                job._generation,
                job.schedule,
                binding.owner_user_id,
                binding.workspace_scope,
                binding.agent_id,
                binding.definition_digest,
            ],
            ensure_ascii=True,
        )
        return hashlib.sha256(record.encode("ascii")).hexdigest()

    def monitor_occurrence_is_current(self, occurrence: ScheduledJob) -> bool:
        """Check the persisted scheduler claim using the stable callback snapshot."""
        with self.store_transaction(reading=True):
            job = self._jobs.get(occurrence.job_id)
            return bool(
                job is not None
                and job.enabled
                and job._dispatch_claimed
                and job._generation == occurrence._generation
                and job.agent_monitor is not None
                and job.agent_monitor == occurrence.agent_monitor
                and job.next_run == occurrence.next_run
                and job.schedule == occurrence.schedule
                and (job.max_runs is None or job.run_count < job.max_runs)
            )

    def calendar_poll_is_current(self, occurrence: ScheduledJob) -> bool:
        """Verify that the resident calendar callback still owns this poll."""
        return self._resident_poll_is_current(CALENDAR_MONITOR_JOB_ID, occurrence)

    def inbox_poll_generation(self, occurrence: ScheduledJob) -> str | None:
        """Read the generation of the Inbox callback's current claimed poll."""
        if self._resident_poll_is_current(INBOX_AGENT_JOB_ID, occurrence):
            return occurrence._generation
        return None

    def home_light_poll_generation(self, occurrence: ScheduledJob) -> str | None:
        """Read the generation of the resident Home Assistant callback's claimed poll."""
        if self._resident_poll_is_current(HOME_LIGHT_AGENT_JOB_ID, occurrence):
            return occurrence._generation
        return None

    def _resident_poll_is_current(self, job_id: str, occurrence: ScheduledJob) -> bool:
        return (
            occurrence.job_id == job_id
            and occurrence.enabled
            and occurrence._dispatch_claimed
            and occurrence._is_resident_maintenance()
            and self.resident_occurrence_is_current(occurrence)
        )

    def repository_poll_generation(self, occurrence: ScheduledJob) -> str | None:
        """Read the generation of the repository callback's current claimed poll."""
        if self._resident_poll_is_current(REPOSITORY_AGENT_JOB_ID, occurrence):
            return occurrence._generation
        return None

    def timer_poll_is_current(self, occurrence: ScheduledJob) -> bool:
        """Verify that the resident timer callback still owns this poll."""
        return self._resident_poll_is_current(TIMER_AGENT_JOB_ID, occurrence)

    def file_poll_generation(self, occurrence: ScheduledJob) -> str | None:
        """Read the generation of the file callback's current claimed poll."""
        if self._resident_poll_is_current(FILE_AGENT_JOB_ID, occurrence):
            return occurrence._generation
        return None

    def resident_occurrence_is_current(self, occurrence: ScheduledJob) -> bool:
        """Check a resident callback without waiting under another store's lock."""
        with self.hold_resident_occurrence(occurrence) as current:
            return current

    def resident_registration_is_current(self, occurrence: ScheduledJob) -> bool:
        """Check whether an observation still belongs to the active resident registration."""
        with self.store_transaction(reading=True):
            job = self._jobs.get(occurrence.job_id)
            return (
                occurrence._is_resident_maintenance()
                and job is not None
                and job.enabled
                and job._is_resident_maintenance()
                and job._generation == occurrence._generation
                and job.schedule == occurrence.schedule
            )

    @contextmanager
    def hold_resident_occurrence(self, occurrence: ScheduledJob) -> Iterator[bool]:
        """Keep a matching scheduler record stable through a short local write."""
        if not self._lock.acquire(blocking=False):
            yield False
            return
        try:
            with ExitStack() as stack:
                try:
                    stack.enter_context(file_transaction(self.jobs_file, timeout=0))
                except FileLockTimeoutError:
                    yield False
                    return
                self._refresh_jobs()
                yield self._jobs.get(occurrence.job_id) == occurrence
        finally:
            self._lock.release()

    def add_scheduled_light(
        self, registration: ScheduledLightRegistration, *, check_registration: Callable[[], bool]
    ) -> ScheduledJob | None:
        binding = registration.binding
        job = ScheduledJob(
            job_id=registration.job_id,
            name="Reviewed light schedule",
            schedule=_schedule_from_interval(binding.interval_seconds),
            next_run=binding.first_run,
            callback_name=SCHEDULED_LIGHT_CALLBACK,
            metadata={"data_scope": "private"},
            scheduled_light=registration,
            _generation=uuid.uuid4().hex,
        )
        with self._edit_job(job.job_id) as existing:
            if not check_registration():
                return None
            if self.monitor_clock() >= binding.first_run:
                raise ValueError("The approved first run must still be in the future")
            if existing is not None:
                if existing.scheduled_light == registration and existing.enabled:
                    job = replace(existing)
                else:
                    raise MonitorScheduleConflict("The scheduled light registration already exists")
            else:
                for prior in self._jobs.values():
                    if (
                        prior.scheduled_light is not None
                        and prior.scheduled_light.owner_user_id == registration.owner_user_id
                        and prior.scheduled_light.binding.approval_id == binding.approval_id
                    ):
                        raise MonitorScheduleConflict("Remove the previous light schedule first")
                self._jobs[job.job_id] = job
            expected = replace(job, metadata=job.metadata.copy())
        saved = self.get_job(job.job_id)
        if saved != expected:
            raise SchedulerStorageError()
        return saved

    def light_occurrence_is_current(self, occurrence: ScheduledJob, *, for_dispatch: bool) -> bool:
        """Match the current persisted claim to the exact callback and approved cadence."""
        with self.store_transaction(reading=True):
            job = self._jobs.get(occurrence.job_id)
            return bool(
                job is not None
                and job.enabled
                and job._dispatch_claimed
                and job._generation == occurrence._generation
                and job.callback_name == SCHEDULED_LIGHT_CALLBACK
                and self._stored_rows.get(job.job_id) == job.to_dict()
                and job.scheduled_light is not None
                and job.scheduled_light == occurrence.scheduled_light
                and job.next_run == occurrence.next_run
                and job.schedule == occurrence.schedule
                and (
                    not for_dispatch
                    or job.next_run
                    <= self.monitor_clock()
                    < job.next_run + _LIGHT_OCCURRENCE_WINDOW
                )
            )

    def _insert_job(self, job: ScheduledJob) -> None:
        with self._edit_job(job.job_id) as existing:
            if existing is not None and existing.callback_name in _OWNER_CALLBACKS:
                raise MonitorScheduleConflict("bound job identity already exists")
            self._jobs[job.job_id] = job

    def add_job(
        self,
        *args,
        **kwargs,
    ) -> ScheduledJob:
        """
        Supports both call styles.

        Legacy style:
            add_job(name, interval_seconds, handler_name, job_id=None, enabled=True, metadata=None)

        New style:
            add_job(
                job_id="...",
                name="...",
                schedule="interval:600",
                enabled=True,
                callback_name="...",
                workflow_id=None,
                max_runs=None,
                metadata=None,
            )
        """
        # Detect legacy positional signature
        if (
            len(args) >= 3
            and isinstance(args[0], str)
            and isinstance(args[1], (int, float))
            and isinstance(args[2], str)
        ):
            name = args[0]
            interval_seconds = int(args[1])
            handler_name = args[2]

            job_id = kwargs.get("job_id") or str(uuid.uuid4())
            enabled = bool(kwargs.get("enabled", True))
            metadata = kwargs.get("metadata") or {}

            schedule = _schedule_from_interval(interval_seconds)
            now = _ensure_tz(self._now())
            job = ScheduledJob(
                job_id=str(job_id),
                name=str(name),
                schedule=schedule,
                enabled=enabled,
                next_run=_calculate_next_run(schedule, from_time=now),
                last_run_at=None,
                callback_name=str(handler_name) if handler_name else None,
                workflow_id=None,
                max_runs=None,
                run_count=0,
                metadata=dict(metadata),
                _generation=uuid.uuid4().hex,
            )

            if job.callback_name in _OWNER_CALLBACKS:
                raise MonitorScheduleConflict("bound schedules require owner registration")
            self._insert_job(job)
            return job

        # New style kwargs
        job_id = str(kwargs.get("job_id") or str(uuid.uuid4()))
        name = str(kwargs.get("name") or "Unnamed Job")
        schedule = str(kwargs.get("schedule") or "interval:3600")
        enabled = bool(kwargs.get("enabled", True))
        callback_name = kwargs.get("callback_name")
        workflow_id = kwargs.get("workflow_id")
        max_runs = kwargs.get("max_runs")
        metadata = kwargs.get("metadata") or {}

        now = _ensure_tz(self._now())
        job = ScheduledJob(
            job_id=job_id,
            name=name,
            schedule=schedule,
            enabled=enabled,
            next_run=_calculate_next_run(schedule, from_time=now),
            last_run_at=None,
            callback_name=str(callback_name) if callback_name else None,
            workflow_id=str(workflow_id) if workflow_id else None,
            max_runs=max_runs,
            run_count=0,
            metadata=dict(metadata),
            _generation=uuid.uuid4().hex,
        )

        if job.callback_name in _OWNER_CALLBACKS:
            raise MonitorScheduleConflict("bound schedules require owner registration")
        self._insert_job(job)
        return job

    def remove_job(self, job_id: str) -> bool:
        with self._edit_job(job_id) as job:
            if job is not None:
                del self._jobs[job_id]
        return job is not None

    def list_jobs(self) -> list[ScheduledJob]:
        with self.store_transaction(reading=True):
            return list(self._jobs.values())

    def get_job(self, job_id: str) -> ScheduledJob | None:
        with self.store_transaction(reading=True):
            return self._jobs.get(job_id)

    def find_job_by_name(self, name: str) -> ScheduledJob | None:
        with self.store_transaction(reading=True):
            for job in self._jobs.values():
                if job.name == name:
                    return job
        return None

    def update_job(self, job_id: str, **updates: Any) -> ScheduledJob | None:
        with self._edit_job(job_id) as job:
            if not job:
                return None

            if (job.callback_name in _OWNER_CALLBACKS and updates != {"enabled": False}) or (
                isinstance(callback := updates.get("callback_name"), str)
                and callback in _OWNER_CALLBACKS
            ):
                raise MonitorScheduleConflict("bound schedules require owner registration")
            previous_occurrence = (job.schedule, job.next_run, job.callback_name, job.workflow_id)
            previous_enabled = job.enabled
            was_resident = job._is_resident_maintenance()
            # Apply updates conservatively to known public fields.
            for key, value in updates.items():
                if (
                    key.startswith("_")
                    or key
                    in {
                        "agent_monitor",
                        "scheduled_light",
                        "deferred_until",
                        "job_id",
                        "last_interrupted_at",
                    }
                    or not hasattr(job, key)
                ):
                    continue
                if key in {"next_run", "last_run_at"} and isinstance(value, str):
                    parsed = _parse_dt(value)
                    if parsed:
                        setattr(job, key, parsed)
                    continue
                setattr(job, key, value)

            # If schedule changed, recompute next_run from now
            if "schedule" in updates:
                job.next_run = _calculate_next_run(job.schedule, from_time=self._now())
            if {"schedule", "next_run", "next_run_at", "callback_name"} & updates.keys():
                job.deferred_until = None
            occurrence_changed = previous_occurrence != (
                job.schedule,
                job.next_run,
                job.callback_name,
                job.workflow_id,
            )
            if was_resident and (
                occurrence_changed
                or previous_enabled != job.enabled
                or not job._is_resident_maintenance()
            ):
                job._generation = uuid.uuid4().hex
                job._dispatch_claimed = False
            elif occurrence_changed:
                job._dispatch_claimed = False

        return job

    # -------------------------
    # Execution
    # -------------------------

    def run_job(self, job_id: str, *, manual: bool = False, force: bool = False) -> bool:
        """
        Execute a job immediately.

        Compatibility:
        - Legacy callers pass manual=True.
        - New callers pass force=True.

        Rules:
        - If force or manual, ignore enabled and max_runs checks.
        - Otherwise, skip if disabled or max_runs reached.
        """
        return self._run_job(job_id, bypass=bool(force or manual), require_due=False)

    def _run_job(
        self,
        job_id: str,
        *,
        bypass: bool,
        require_due: bool,
        agent_monitors_only: bool = False,
        owner_automation_only: bool = False,
    ) -> bool:
        # Management can still edit jobs during a callback. Competing runners
        # cannot simultaneously dispatch the same job, even in another process.
        digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()
        lease = self.jobs_file.with_name(f"{self.jobs_file.name}.running-{digest}")
        if holds_file_transaction(lease):
            return False
        with ExitStack() as stack:
            try:
                stack.enter_context(file_transaction(lease, timeout=0))
            except FileLockTimeoutError:
                return False
            except OSError as exc:
                logger.error("Could not claim scheduled job (%s)", type(exc).__name__)
                raise SchedulerStorageError() from None
            return self._run_claimed_job(
                job_id,
                bypass=bypass,
                require_due=require_due,
                agent_monitors_only=agent_monitors_only,
                owner_automation_only=owner_automation_only,
            )

    def _run_claimed_job(
        self,
        job_id: str,
        *,
        bypass: bool,
        require_due: bool,
        agent_monitors_only: bool = False,
        owner_automation_only: bool = False,
    ) -> bool:
        with self.store_transaction():
            job = self._jobs.get(job_id)
            if not job:
                if not require_due:
                    logger.warning("Scheduled job was not found")
                return False
            if not job._matches_due_scope(
                agent_monitors_only=agent_monitors_only, owner_automation_only=owner_automation_only
            ):
                return False
            resident = job._is_resident_maintenance()
            if job.callback_name in _RESIDENT_CALLBACKS and not resident:
                return False
            if (job.callback_name in _OWNER_CALLBACKS or resident) and (
                not require_due or job.callback_name not in self._callbacks
            ):
                return False
            now = self._job_now(job)
            scheduled_for = _ensure_tz(job.next_run)
            if require_due and scheduled_for > now:
                return False
            if job.deferred_until is not None and now < job.deferred_until:
                return False

            if not bypass:
                if not job.enabled:
                    return False
                if job.max_runs is not None and job.run_count >= job.max_runs:
                    return False
                if job.last_scheduled_run and _ensure_tz(job.last_scheduled_run) == scheduled_for:
                    logger.info("Skipping an already settled scheduled occurrence")
                    return False
            if job._dispatch_claimed and job.agent_monitor is None:
                # The lease is now ours. The previous runner did not settle this
                # occurrence, so its outcome is unknown and it must not replay.
                with self._edit_job(job_id):
                    job._dispatch_claimed = False
                    job.deferred_until = None
                    job.last_interrupted_at = now
                    job.next_run = self._next_occurrence(job, now)
                logger.warning("An interrupted scheduled occurrence was skipped")
                return False
            callback_name = job.callback_name
            callback = self._callbacks.get(callback_name) if callback_name else None
            if callback is None:
                logger.warning("Scheduled occurrence has no registered handler")
                job.deferred_until = now + _DEFERRED_RECHECK
                self._save_jobs()
                return False
            if job.scheduled_light is not None:
                if now >= scheduled_for + _LIGHT_OCCURRENCE_WINDOW:
                    with self._edit_job(job_id):
                        job.next_run = self._next_occurrence(job, now)
                        job.deferred_until = None
                    return False
                admit = self._admit_scheduled_light
                candidate = replace(job, metadata={})
                if admit is None or not admit(candidate):
                    return False
                self._refresh_jobs()
                if (
                    self._jobs.get(job_id) is not job
                    or not job.enabled
                    or job._dispatch_claimed
                    or job.scheduled_light != candidate.scheduled_light
                    or job.next_run != scheduled_for
                    or self._job_now(job) >= scheduled_for + _LIGHT_OCCURRENCE_WINDOW
                ):
                    return False
            if not job._dispatch_claimed:
                with self._edit_job(job_id):
                    job._dispatch_claimed = True
            # Bound monitors consult the Agent Runtime journal. The scheduler
            # flag alone cannot establish that their execution was admitted.
            occurrence = replace(job, metadata=job.metadata.copy())

        return self._dispatch_job(job, occurrence, callback, bypass=bypass)

    def _dispatch_job(
        self,
        job: ScheduledJob,
        occurrence: ScheduledJob,
        callback: JobCallback,
        *,
        bypass: bool,
    ) -> bool:
        # Keep the dispatched occurrence stable while the schedule can be edited.
        job_id = occurrence.job_id
        scheduled_for = _ensure_tz(occurrence.next_run)
        callback_name = occurrence.callback_name
        workflow_id = occurrence.workflow_id
        schedule = occurrence.schedule
        ok = True
        deferred = False
        interrupted = False
        persisted = True
        try:
            callback(occurrence)
        except ScheduledJobDeferred:
            deferred = True
        except ScheduledJobInterrupted:
            interrupted = True
            logger.warning("Scheduled occurrence ended without an available result")
        except Exception as exc:
            ok = False
            logger.error("Scheduled callback failed (%s)", type(exc).__name__)

        with self.store_transaction():
            # An old callback cannot settle an occurrence that was replaced.
            current = (
                self._jobs.get(job_id) is job
                and job._dispatch_claimed
                and job._generation == occurrence._generation
                and job.callback_name == callback_name
                and job.workflow_id == workflow_id
                and job.agent_monitor == occurrence.agent_monitor
                and job.scheduled_light == occurrence.scheduled_light
                and job.schedule == schedule
                and _ensure_tz(job.next_run) == scheduled_for
            )
            if callback_name in _OWNER_CALLBACKS and (not current or not job.enabled):
                interrupted = True
            now = self._job_now(occurrence)
            if current:
                job._dispatch_claimed = False
                if deferred:
                    job.deferred_until = now + _DEFERRED_RECHECK
                else:
                    job.deferred_until = None
                    if interrupted:
                        job.last_interrupted_at = now
                    else:
                        job.last_run_at = now
                    if not bypass:
                        job.last_scheduled_run = scheduled_for
                    job.run_count += 1
                    job.next_run = self._next_occurrence(job, now)
                persisted = self._save_jobs()
            if not deferred:
                self._metrics.total_runs += 1
                # Legacy callers receive callback completion even after an edit.
                # Metrics require settlement of the original occurrence.
                if interrupted or not current or not persisted:
                    self._metrics.interrupted_runs += 1
                elif ok:
                    self._metrics.successful_runs += 1
                    self._metrics.last_run_at = now
                else:
                    self._metrics.failed_runs += 1
                    self._metrics.last_failure_at = now

        return ok and not deferred and not interrupted and persisted

    def run_due_jobs(
        self, *, agent_monitors_only: bool = False, owner_automation_only: bool = False
    ) -> list[str]:
        """Run all jobs whose next_run is due. Returns list of job_ids that were executed."""
        with self.store_transaction(reading=True):
            job_ids = [
                job_id
                for job_id, job in self._jobs.items()
                if job.enabled
                and job._matches_due_scope(
                    agent_monitors_only=agent_monitors_only,
                    owner_automation_only=owner_automation_only,
                )
                and _ensure_tz(job.next_run) <= self._job_now(job)
                and (job.deferred_until is None or job.deferred_until <= self._job_now(job))
                and (job.max_runs is None or job.run_count < job.max_runs)
            ]
        return [
            job_id
            for job_id in job_ids
            if self._run_job(
                job_id,
                bypass=False,
                require_due=True,
                agent_monitors_only=agent_monitors_only,
                owner_automation_only=owner_automation_only,
            )
        ]

    def get_metrics(self) -> dict[str, Any]:
        """Return scheduler metrics and queue depth."""
        with self.store_transaction(reading=True):
            due_jobs = [
                job
                for job in self._jobs.values()
                if job.enabled
                and (job.max_runs is None or job.run_count < job.max_runs)
                and _ensure_tz(job.next_run) <= self._job_now(job)
            ]
            return {
                "total_jobs": len(self._jobs),
                "enabled_jobs": sum(1 for job in self._jobs.values() if job.enabled),
                "due_jobs": len(due_jobs),
                "total_runs": self._metrics.total_runs,
                "successful_runs": self._metrics.successful_runs,
                "failed_runs": self._metrics.failed_runs,
                "interrupted_runs": self._metrics.interrupted_runs,
                "last_run_at": (
                    self._metrics.last_run_at.isoformat() if self._metrics.last_run_at else None
                ),
                "last_failure_at": (
                    self._metrics.last_failure_at.isoformat()
                    if self._metrics.last_failure_at
                    else None
                ),
            }

    # -------------------------
    # Background loop (optional)
    # -------------------------

    def start(self) -> None:
        if self._running:
            logger.warning("Scheduler already running")
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="RexScheduler")
        self._thread.start()
        logger.info("Scheduler started")

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        t = self._thread
        if t:
            t.join(timeout=5.0)
        logger.info("Scheduler stopped")

    def _run_loop(self) -> None:
        logger.info("Scheduler loop starting")
        while self._running:
            try:
                self.run_due_jobs()
                time.sleep(self._poll_interval)
            except Exception as e:
                logger.error("Scheduler loop error: %s", e, exc_info=True)
                time.sleep(max(self._poll_interval, 5.0))
        logger.info("Scheduler loop exiting")


# Global scheduler instance
_SCHEDULER: Scheduler | None = None
_SCHEDULER_LOCK = threading.Lock()


def get_scheduler() -> Scheduler:
    """Get the global scheduler instance."""
    global _SCHEDULER
    if _SCHEDULER is None:
        with _SCHEDULER_LOCK:
            if _SCHEDULER is None:
                _SCHEDULER = Scheduler()
    return _SCHEDULER


def set_scheduler(scheduler: Scheduler) -> None:
    """Set the global scheduler instance (for testing)."""
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        _SCHEDULER = scheduler


__all__ = [
    "ScheduledJob",
    "JobDefinition",
    "Scheduler",
    "SchedulerStorageError",
    "get_scheduler",
    "scheduler_jobs_path",
    "set_scheduler",
]
