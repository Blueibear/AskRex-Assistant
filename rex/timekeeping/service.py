"""Persistent, identity-scoped timer and alarm service."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rex.file_transactions import (
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.identity import validate_user_id
from rex.runtime_paths import household_data_dir

from .models import AlarmRecord, DueEvent, TimerRecord, ensure_utc, utc_now

_RecordT = TypeVar("_RecordT", TimerRecord, AlarmRecord)


class TimerNameInUseError(ValueError):
    """The owner already has a running or paused timer with this name."""


class AlarmNameInUseError(ValueError):
    """The owner already has a scheduled or ringing alarm with this name."""


@dataclass
class _Snapshot:
    timers: dict[str, TimerRecord]
    alarms: dict[str, AlarmRecord]
    changed: bool = False


class TimekeepingService:
    """Own canonical timer/alarm state without owning a polling thread."""

    def __init__(
        self,
        storage_path: Path | str | None = None,
        *,
        now_func: Callable[[], datetime] | None = None,
    ) -> None:
        path = Path(storage_path) if storage_path else household_data_dir() / "timekeeping.json"
        self.storage_path = path.parent.resolve() / path.name
        self._now = now_func or utc_now
        self._callback_lock = threading.Lock()
        self._change_callback: Callable[[], None] | None = None

    def now_utc(self) -> datetime:
        """Read the service clock for calculations against a returned snapshot."""
        return ensure_utc(self._now())

    def _check_storage(self) -> None:
        path = self.storage_path
        if (
            path.parent.resolve() != path.parent
            or is_redirected_path(path)
            or is_redirected_path(lock_path_for(path))
        ):
            raise OSError("timekeeping storage is redirected")

    @contextmanager
    def _transaction(self) -> Iterator[_Snapshot]:
        self._check_storage()
        with file_transaction(self.storage_path):
            self._check_storage()
            snapshot = self._load_snapshot()
            self._check_storage()
            yield snapshot
            if snapshot.changed:
                self._save_snapshot(snapshot)
        if snapshot.changed:
            self._notify_change()

    def _load_snapshot(self) -> _Snapshot:
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _Snapshot({}, {})
        if not isinstance(raw, dict) or raw.get("version", 1) != 1:
            raise ValueError("invalid timekeeping store")
        timer_data = raw.get("timers", [])
        alarm_data = raw.get("alarms", [])
        if not isinstance(timer_data, list) or not isinstance(alarm_data, list):
            raise ValueError("invalid timekeeping records")
        timers = (TimerRecord.model_validate(value) for value in timer_data)
        alarms = (AlarmRecord.model_validate(value) for value in alarm_data)
        return _Snapshot(
            {item.timer_id: item for item in timers},
            {item.alarm_id: item for item in alarms},
        )

    def _save_snapshot(self, snapshot: _Snapshot) -> None:
        payload = {
            "version": 1,
            "timers": [record.model_dump(mode="json") for record in snapshot.timers.values()],
            "alarms": [record.model_dump(mode="json") for record in snapshot.alarms.values()],
        }
        atomic_write_text(
            self.storage_path, json.dumps(payload, indent=2), before_replace=self._check_storage
        )

    def set_change_callback(self, callback: Callable[[], None] | None) -> None:
        with self._callback_lock:
            self._change_callback = callback

    def _notify_change(self) -> None:
        with self._callback_lock:
            callback = self._change_callback
        if callback is not None:
            callback()

    def storage_revision(self) -> tuple[int, int, int, int] | None:
        """Read a cheap change hint for the deadline worker."""
        self._check_storage()
        try:
            info = self.storage_path.stat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    def next_deadline(self) -> datetime | None:
        with self._transaction() as snapshot:
            deadlines = [
                record.deadline_at
                for record in snapshot.timers.values()
                if record.status == "active" and record.deadline_at is not None
            ]
            deadlines.extend(
                record.next_fire_at
                for record in snapshot.alarms.values()
                if record.enabled and record.status == "active" and record.next_fire_at is not None
            )
            return min(deadlines) if deadlines else None

    @staticmethod
    def _owned(record: _RecordT | None, owner: str) -> _RecordT | None:
        if record is None or record.user_id != owner:
            return None
        return record

    def create_timer(
        self,
        user_id: str,
        duration_seconds: float,
        *,
        name: str | None = None,
        output_target_id: str | None = None,
        unique_name: bool = False,
    ) -> TimerRecord:
        """Create a timer.

        With ``unique_name``, a name already used by one of the owner's running or
        paused timers is refused under the store lock, so later spoken references
        stay resolvable. Stores written before this rule may still hold duplicates.
        """
        owner = validate_user_id(user_id)
        duration = float(duration_seconds)
        if duration <= 0:
            raise ValueError("timer duration must be greater than zero")
        now = self.now_utc()
        timer = TimerRecord(
            user_id=owner,
            name=name.strip() if isinstance(name, str) and name.strip() else None,
            created_at=now,
            deadline_at=now + timedelta(seconds=duration),
            original_duration_seconds=duration,
            output_target_id=output_target_id,
        )
        with self._transaction() as snapshot:
            if unique_name:
                self._require_unused_timer_name(snapshot.timers, owner, timer.name)
            snapshot.timers[timer.timer_id] = timer
            snapshot.changed = True
        return timer.model_copy(deep=True)

    @staticmethod
    def _require_unused_timer_name(
        timers: dict[str, TimerRecord],
        owner: str,
        name: str | None,
        *,
        except_timer_id: str | None = None,
    ) -> None:
        if name is None:
            return
        wanted = name.casefold()
        for record in timers.values():
            if (
                record.user_id == owner
                and record.timer_id != except_timer_id
                and record.status in {"active", "paused"}
                and record.name is not None
                and record.name.casefold() == wanted
            ):
                raise TimerNameInUseError(
                    "A timer with that name is already running or paused. "
                    "Choose a different name."
                )

    def get_timer(self, timer_id: str, user_id: str) -> TimerRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.timers.get(timer_id), owner)
            return record.model_copy(deep=True) if record is not None else None

    def list_timers(self, user_id: str, *, include_inactive: bool = False) -> list[TimerRecord]:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            records = [record for record in snapshot.timers.values() if record.user_id == owner]
            if not include_inactive:
                records = [record for record in records if record.status in {"active", "paused"}]
            records.sort(key=lambda record: record.created_at)
            return [record.model_copy(deep=True) for record in records]

    def remaining_seconds(self, timer_id: str, user_id: str) -> float | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.timers.get(timer_id), owner)
            return record.remaining_seconds(self.now_utc()) if record is not None else None

    def pause_timer(self, timer_id: str, user_id: str) -> TimerRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.timers.get(timer_id), owner)
            if record is None or record.status != "active":
                return None
            record.paused_remaining_seconds = record.remaining_seconds(self.now_utc())
            record.deadline_at = None
            record.status = "paused"
            record.schedule_revision += 1
            snapshot.changed = True
            return record.model_copy(deep=True)

    def resume_timer(self, timer_id: str, user_id: str) -> TimerRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.timers.get(timer_id), owner)
            if record is None or record.status != "paused":
                return None
            remaining = max(0.0, float(record.paused_remaining_seconds or 0.0))
            record.deadline_at = self.now_utc() + timedelta(seconds=remaining)
            record.paused_remaining_seconds = None
            record.status = "active"
            record.schedule_revision += 1
            snapshot.changed = True
            return record.model_copy(deep=True)

    def adjust_timer(self, timer_id: str, user_id: str, delta_seconds: float) -> TimerRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.timers.get(timer_id), owner)
            if record is None or record.status not in {"active", "paused"}:
                return None
            if record.status == "paused":
                current = float(record.paused_remaining_seconds or 0.0)
                record.paused_remaining_seconds = max(0.0, current + float(delta_seconds))
            else:
                assert record.deadline_at is not None
                record.deadline_at = max(
                    self.now_utc(), record.deadline_at + timedelta(seconds=float(delta_seconds))
                )
            record.schedule_revision += 1
            snapshot.changed = True
            return record.model_copy(deep=True)

    def rename_timer(
        self, timer_id: str, user_id: str, name: str, *, unique_name: bool = False
    ) -> TimerRecord | None:
        normalized = name.strip()
        if not normalized:
            raise ValueError("timer name cannot be blank")
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.timers.get(timer_id), owner)
            if record is None:
                return None
            if unique_name:
                self._require_unused_timer_name(
                    snapshot.timers, record.user_id, normalized, except_timer_id=record.timer_id
                )
            record.name = normalized
            snapshot.changed = True
            return record.model_copy(deep=True)

    def cancel_timer(self, timer_id: str, user_id: str) -> bool:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.timers.get(timer_id), owner)
            if record is None or record.status in {"fired", "canceled"}:
                return False
            record.status = "canceled"
            record.canceled_at = self.now_utc()
            record.deadline_at = None
            record.paused_remaining_seconds = None
            snapshot.changed = True
            return True

    @staticmethod
    def _zone(timezone_name: str) -> ZoneInfo:
        try:
            return ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown timezone: {timezone_name}") from exc

    @classmethod
    def _local_candidate(cls, local_date: date, local_time: time, timezone_name: str) -> datetime:
        zone = cls._zone(timezone_name)
        local = datetime.combine(local_date, local_time, tzinfo=zone)
        return local.astimezone(UTC)

    @classmethod
    def _next_recurring_occurrence(
        cls,
        *,
        local_time: time,
        timezone_name: str,
        weekdays: tuple[int, ...],
        after: datetime,
    ) -> datetime:
        if not weekdays:
            raise ValueError("recurring alarms require at least one weekday")
        threshold = ensure_utc(after)
        local_threshold = threshold.astimezone(cls._zone(timezone_name))
        for offset in range(8):
            candidate_date = local_threshold.date() + timedelta(days=offset)
            if candidate_date.weekday() not in weekdays:
                continue
            candidate = cls._local_candidate(candidate_date, local_time, timezone_name)
            if candidate > threshold:
                return candidate
        raise RuntimeError("could not calculate next recurring alarm occurrence")

    def create_alarm(
        self,
        user_id: str,
        *,
        local_time: time,
        timezone_name: str,
        local_date: date | None = None,
        weekdays: tuple[int, ...] = (),
        name: str | None = None,
        output_target_id: str | None = None,
        unique_name: bool = False,
    ) -> AlarmRecord:
        owner = validate_user_id(user_id)
        self._zone(timezone_name)
        weekdays = tuple(sorted(set(weekdays)))
        if any(day < 0 or day > 6 for day in weekdays):
            raise ValueError("weekdays must use Monday=0 through Sunday=6")
        if local_date is not None and weekdays:
            raise ValueError("alarm cannot be both one-shot dated and recurring")

        now = self.now_utc()
        resolved_date = local_date
        if weekdays:
            next_fire = self._next_recurring_occurrence(
                local_time=local_time,
                timezone_name=timezone_name,
                weekdays=weekdays,
                after=now,
            )
        else:
            if resolved_date is None:
                local_now = now.astimezone(self._zone(timezone_name))
                resolved_date = local_now.date()
                candidate = self._local_candidate(resolved_date, local_time, timezone_name)
                if candidate <= now:
                    resolved_date += timedelta(days=1)
            next_fire = self._local_candidate(resolved_date, local_time, timezone_name)
            if next_fire <= now:
                raise ValueError("one-shot alarm must be scheduled in the future")

        alarm = AlarmRecord(
            user_id=owner,
            name=name.strip() if isinstance(name, str) and name.strip() else None,
            timezone_name=timezone_name,
            local_time=local_time.isoformat(),
            local_date=resolved_date.isoformat() if resolved_date is not None else None,
            weekdays=weekdays,
            created_at=now,
            next_fire_at=next_fire,
            output_target_id=output_target_id,
        )
        with self._transaction() as snapshot:
            if unique_name:
                self._require_unused_alarm_name(snapshot.alarms, owner, alarm.name)
            snapshot.alarms[alarm.alarm_id] = alarm
            snapshot.changed = True
        return alarm.model_copy(deep=True)

    @staticmethod
    def _require_unused_alarm_name(
        alarms: dict[str, AlarmRecord],
        owner: str,
        name: str | None,
        *,
        except_alarm_id: str | None = None,
    ) -> None:
        """Refuse a name used by one of the owner's scheduled or ringing alarms."""
        if name is None:
            return
        wanted = name.casefold()
        for record in alarms.values():
            if (
                record.user_id == owner
                and record.alarm_id != except_alarm_id
                and record.status in {"active", "ringing"}
                and record.name is not None
                and record.name.casefold() == wanted
            ):
                raise AlarmNameInUseError(
                    "An alarm with that name is already scheduled. Choose a different name."
                )

    def get_alarm(self, alarm_id: str, user_id: str) -> AlarmRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.alarms.get(alarm_id), owner)
            return record.model_copy(deep=True) if record is not None else None

    def list_alarms(self, user_id: str, *, include_inactive: bool = False) -> list[AlarmRecord]:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            records = [record for record in snapshot.alarms.values() if record.user_id == owner]
            if not include_inactive:
                records = [
                    record
                    for record in records
                    if record.status not in {"dismissed", "canceled"} and record.enabled
                ]
            records.sort(key=lambda record: record.next_fire_at or datetime.max.replace(tzinfo=UTC))
            return [record.model_copy(deep=True) for record in records]

    def dismiss_alarm(self, alarm_id: str, user_id: str) -> AlarmRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.alarms.get(alarm_id), owner)
            if record is None or record.status != "ringing":
                return None
            now = self.now_utc()
            record.dismissed_at = now
            if record.recurring:
                record.status = "active"
                record.next_fire_at = self._next_recurring_occurrence(
                    local_time=time.fromisoformat(record.local_time),
                    timezone_name=record.timezone_name,
                    weekdays=record.weekdays,
                    after=now,
                )
            else:
                record.status = "dismissed"
                record.enabled = False
                record.next_fire_at = None
            snapshot.changed = True
            return record.model_copy(deep=True)

    def snooze_alarm(
        self, alarm_id: str, user_id: str, duration_seconds: float = 600
    ) -> AlarmRecord | None:
        duration = float(duration_seconds)
        if duration <= 0:
            raise ValueError("snooze duration must be greater than zero")
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.alarms.get(alarm_id), owner)
            if record is None or record.status != "ringing":
                return None
            record.status = "active"
            record.enabled = True
            record.snooze_count += 1
            record.next_fire_at = self.now_utc() + timedelta(seconds=duration)
            snapshot.changed = True
            return record.model_copy(deep=True)

    def disable_alarm(self, alarm_id: str, user_id: str) -> AlarmRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.alarms.get(alarm_id), owner)
            if record is None or record.status in {"dismissed", "canceled"}:
                return None
            record.enabled = False
            snapshot.changed = True
            return record.model_copy(deep=True)

    def enable_alarm(self, alarm_id: str, user_id: str) -> AlarmRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.alarms.get(alarm_id), owner)
            if record is None or record.status in {"dismissed", "canceled"}:
                return None
            now = self.now_utc()
            if record.next_fire_at is None or record.next_fire_at <= now:
                if record.recurring:
                    record.next_fire_at = self._next_recurring_occurrence(
                        local_time=time.fromisoformat(record.local_time),
                        timezone_name=record.timezone_name,
                        weekdays=record.weekdays,
                        after=now,
                    )
                elif record.local_date is not None:
                    candidate = self._local_candidate(
                        date.fromisoformat(record.local_date),
                        time.fromisoformat(record.local_time),
                        record.timezone_name,
                    )
                    if candidate <= now:
                        return None
                    record.next_fire_at = candidate
            record.status = "active"
            record.enabled = True
            snapshot.changed = True
            return record.model_copy(deep=True)

    def edit_alarm(
        self,
        alarm_id: str,
        user_id: str,
        *,
        local_time: time | None = None,
        timezone_name: str | None = None,
        local_date: date | None = None,
        weekdays: tuple[int, ...] | None = None,
        name: str | None = None,
        unique_name: bool = False,
    ) -> AlarmRecord | None:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.alarms.get(alarm_id), owner)
            if record is None or record.status in {"dismissed", "canceled"}:
                return None
            # Validate the name before any field changes, so a refusal leaves the record intact.
            normalized_name = name.strip() if name is not None else None
            if normalized_name == "":
                raise ValueError("alarm name cannot be blank")
            if unique_name:
                self._require_unused_alarm_name(
                    snapshot.alarms,
                    record.user_id,
                    normalized_name,
                    except_alarm_id=record.alarm_id,
                )
            next_zone = timezone_name or record.timezone_name
            self._zone(next_zone)
            next_time = local_time or time.fromisoformat(record.local_time)
            next_weekdays = (
                tuple(sorted(set(weekdays))) if weekdays is not None else record.weekdays
            )
            if any(day < 0 or day > 6 for day in next_weekdays):
                raise ValueError("weekdays must use Monday=0 through Sunday=6")
            next_date = local_date
            if weekdays is None and local_date is None and not next_weekdays and record.local_date:
                next_date = date.fromisoformat(record.local_date)
            if next_date is not None and next_weekdays:
                raise ValueError("alarm cannot be both one-shot dated and recurring")
            now = self.now_utc()
            if next_weekdays:
                next_fire = self._next_recurring_occurrence(
                    local_time=next_time,
                    timezone_name=next_zone,
                    weekdays=next_weekdays,
                    after=now,
                )
                next_date = None
            else:
                if next_date is None:
                    local_now = now.astimezone(self._zone(next_zone))
                    next_date = local_now.date()
                    if self._local_candidate(next_date, next_time, next_zone) <= now:
                        next_date += timedelta(days=1)
                next_fire = self._local_candidate(next_date, next_time, next_zone)
                if next_fire <= now:
                    raise ValueError("one-shot alarm must be scheduled in the future")
            record.timezone_name = next_zone
            record.local_time = next_time.isoformat()
            record.local_date = next_date.isoformat() if next_date is not None else None
            record.weekdays = next_weekdays
            record.next_fire_at = next_fire
            record.status = "active"
            if normalized_name is not None:
                record.name = normalized_name
            snapshot.changed = True
            return record.model_copy(deep=True)

    def cancel_alarm(self, alarm_id: str, user_id: str) -> bool:
        owner = validate_user_id(user_id)
        with self._transaction() as snapshot:
            record = self._owned(snapshot.alarms.get(alarm_id), owner)
            if record is None or record.status == "canceled":
                return False
            record.status = "canceled"
            record.enabled = False
            record.canceled_at = self.now_utc()
            record.next_fire_at = None
            snapshot.changed = True
            return True

    def claim_due_events(self, now: datetime | None = None) -> list[DueEvent]:
        check_time = ensure_utc(now) if now is not None else self.now_utc()
        events: list[DueEvent] = []
        with self._transaction() as snapshot:
            for timer in snapshot.timers.values():
                if (
                    timer.status == "active"
                    and timer.deadline_at is not None
                    and timer.deadline_at <= check_time
                ):
                    timer.status = "fired"
                    timer.fired_at = check_time
                    timer.fired_deadline_at = timer.deadline_at
                    timer.deadline_at = None
                    events.append(
                        DueEvent(
                            kind="timer",
                            record_id=timer.timer_id,
                            user_id=timer.user_id,
                            name=timer.name,
                            fired_at=check_time,
                            output_target_id=timer.output_target_id,
                        )
                    )
            for alarm in snapshot.alarms.values():
                if (
                    alarm.enabled
                    and alarm.status == "active"
                    and alarm.next_fire_at is not None
                    and alarm.next_fire_at <= check_time
                ):
                    alarm.status = "ringing"
                    alarm.last_fired_at = check_time
                    alarm.next_fire_at = None
                    events.append(
                        DueEvent(
                            kind="alarm",
                            record_id=alarm.alarm_id,
                            user_id=alarm.user_id,
                            name=alarm.name,
                            fired_at=check_time,
                            output_target_id=alarm.output_target_id,
                        )
                    )
            snapshot.changed = bool(events)
        events.sort(key=lambda event: (event.fired_at, event.kind, event.record_id))
        return events


__all__ = ["TimekeepingService"]
