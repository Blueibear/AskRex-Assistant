from __future__ import annotations

import json
import subprocess
import sys
import time as wall_time
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch

import pytest

from rex.file_transactions import file_transaction
from rex.timekeeping.service import TimekeepingService


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


def test_concurrent_timers_are_isolated_by_owner(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)

    james = service.create_timer("james", 600, name="pasta")
    cole = service.create_timer("cole", 300, name="pasta")
    laundry = service.create_timer("james", 1200, name="laundry")

    assert james.timer_id != cole.timer_id != laundry.timer_id
    assert [t.name for t in service.list_timers("james")] == ["pasta", "laundry"]
    assert [t.name for t in service.list_timers("cole")] == ["pasta"]
    assert service.get_timer(james.timer_id, "cole") is None
    assert service.remaining_seconds(james.timer_id, "james") == pytest.approx(600)


@pytest.mark.parametrize("method", ["get_timer", "get_alarm", "cancel_timer", "cancel_alarm"])
def test_invalid_owner_is_rejected_before_opening_the_store(tmp_path, method) -> None:
    service = TimekeepingService(tmp_path / "timekeeping.json")
    with pytest.raises(ValueError, match="Invalid user_id"):
        getattr(service, method)("record", "..")
    assert list(tmp_path.iterdir()) == []


def test_timer_pause_resume_adjust_rename_and_cancel(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)
    timer = service.create_timer("james", 600, name="pasta")

    clock.advance(seconds=90)
    paused = service.pause_timer(timer.timer_id, "james")
    assert paused is not None and paused.status == "paused"
    assert service.remaining_seconds(timer.timer_id, "james") == pytest.approx(510)

    clock.advance(minutes=5)
    assert service.remaining_seconds(timer.timer_id, "james") == pytest.approx(510)
    resumed = service.resume_timer(timer.timer_id, "james")
    assert resumed is not None and resumed.status == "active"

    adjusted = service.adjust_timer(timer.timer_id, "james", 120)
    assert adjusted is not None
    assert service.remaining_seconds(timer.timer_id, "james") == pytest.approx(630)
    assert service.rename_timer(timer.timer_id, "james", "sauce") is not None
    assert service.cancel_timer(timer.timer_id, "james") is True
    assert service.list_timers("james") == []


def test_timer_persists_and_overdue_timer_reconciles_once(tmp_path) -> None:
    path = tmp_path / "timekeeping.json"
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    first = TimekeepingService(path, now_func=clock)
    timer = first.create_timer("james", 30, name="tea")

    clock.advance(seconds=45)
    restarted = TimekeepingService(path, now_func=clock)
    pending = restarted.get_timer(timer.timer_id, "james")
    assert pending is not None and pending.status == "active"

    due = restarted.claim_due_events()
    assert [(event.kind, event.record_id) for event in due] == [("timer", timer.timer_id)]
    assert restarted.claim_due_events() == []

    reopened = TimekeepingService(path, now_func=clock)
    assert reopened.get_timer(timer.timer_id, "cole") is None
    fired = reopened.get_timer(timer.timer_id, "james")
    assert fired is not None and fired.status == "fired"
    assert fired.deadline_at is None
    assert fired.fired_deadline_at == timer.deadline_at
    assert fired.fired_at == clock.value
    assert fired.fired_deadline_at < fired.fired_at
    assert reopened.claim_due_events() == []


def test_legacy_fired_timer_does_not_supply_an_unrecorded_deadline(tmp_path) -> None:
    path = tmp_path / "timekeeping.json"
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(path, now_func=clock)
    timer = service.create_timer("james", 30)
    clock.advance(seconds=45)
    service.claim_due_events()
    stored = json.loads(path.read_text(encoding="utf-8"))
    del stored["timers"][0]["fired_deadline_at"]
    path.write_text(json.dumps(stored), encoding="utf-8")

    reopened = TimekeepingService(path, now_func=clock)
    fired = reopened.get_timer(timer.timer_id, "james")
    assert fired is not None and fired.fired_at == clock.value
    assert fired.fired_deadline_at is None
    assert reopened.claim_due_events() == []


def test_independent_instances_claim_each_timer_and_alarm_once(tmp_path) -> None:
    path = tmp_path / "timekeeping.json"
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    first = TimekeepingService(path, now_func=clock)
    timer = first.create_timer("james", 30, name="tea")
    alarm = first.create_alarm("cole", local_time=time(12, 1), timezone_name="UTC")
    second = TimekeepingService(path, now_func=clock)
    clock.advance(minutes=1)

    assert {event.record_id for event in first.claim_due_events()} == {
        timer.timer_id,
        alarm.alarm_id,
    }
    assert second.claim_due_events() == []
    assert second.get_timer(timer.timer_id, "james").status == "fired"
    assert second.get_alarm(alarm.alarm_id, "cole").status == "ringing"


def test_independent_writes_preserve_cancellation_and_other_owner_records(tmp_path) -> None:
    path = tmp_path / "timekeeping.json"
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    first = TimekeepingService(path, now_func=clock)
    timer = first.create_timer("james", 30, name="tea")
    alarm = first.create_alarm("james", local_time=time(12, 1), timezone_name="UTC")
    second = TimekeepingService(path, now_func=clock)
    other = second.create_timer("cole", 300, name="tea")
    assert first.cancel_timer(timer.timer_id, "james")
    assert first.cancel_alarm(alarm.alarm_id, "james")
    clock.advance(minutes=1)

    assert second.claim_due_events() == []
    assert second.get_timer(timer.timer_id, "james").status == "canceled"
    assert second.get_alarm(alarm.alarm_id, "james").status == "canceled"
    assert second.get_timer(other.timer_id, "james") is None
    assert TimekeepingService(path).get_timer(other.timer_id, "cole") == other


def test_other_process_waits_for_the_canonical_claim(tmp_path) -> None:
    path = tmp_path / "timekeeping.json"
    ready = tmp_path / "ready"
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(path, now_func=clock)
    timer = service.create_timer("james", 30)
    clock.advance(seconds=30)
    script = """
import sys
from datetime import datetime
from pathlib import Path
from rex.timekeeping.service import TimekeepingService

service = TimekeepingService(sys.argv[1])
Path(sys.argv[2]).touch()
print(len(service.claim_due_events(datetime.fromisoformat(sys.argv[3]))))
"""
    child = None
    try:
        with file_transaction(path):
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    script,
                    str(path),
                    str(ready),
                    clock.value.isoformat(),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            until = wall_time.monotonic() + 10
            while not ready.exists() and child.poll() is None and wall_time.monotonic() < until:
                wall_time.sleep(0.01)
            assert ready.exists()
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=0.15)
            assert [event.record_id for event in service.claim_due_events()] == [timer.timer_id]
        stdout, stderr = child.communicate(timeout=10)
        assert child.returncode == 0, stderr
        assert stdout.strip() == "0"
    finally:
        if child is not None:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)


@pytest.mark.parametrize("leaf", ["timekeeping.json", "timekeeping.json.lock"])
def test_refuses_redirected_timer_source_or_lock_before_loading(tmp_path, leaf) -> None:
    path = tmp_path / "timekeeping.json"
    with (
        patch("rex.timekeeping.service.is_redirected_path", side_effect=lambda p: p.name == leaf),
        patch.object(TimekeepingService, "_load_snapshot") as load,
    ):
        service = TimekeepingService(path)
        with pytest.raises(OSError, match="storage is redirected"):
            service.get_timer("tmr_123456789abc", "fixture-owner")
        load.assert_not_called()


def test_failed_due_save_preserves_both_deadlines_for_retry(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    path = tmp_path / "timekeeping.json"
    service = TimekeepingService(path, now_func=clock)
    timer = service.create_timer("james", 30)
    alarm = service.create_alarm("cole", local_time=time(12, 1), timezone_name="UTC")
    original = path.read_bytes()
    clock.advance(minutes=1)

    with patch(
        "rex.file_transactions.os.replace", side_effect=OSError("synthetic replacement failure")
    ):
        with pytest.raises(OSError, match="synthetic replacement failure"):
            service.claim_due_events()
        with pytest.raises(OSError, match="synthetic replacement failure"):
            service.cancel_timer(timer.timer_id, "james")

    assert path.read_bytes() == original
    assert service.get_timer(timer.timer_id, "james") == timer
    assert service.get_alarm(alarm.alarm_id, "cole") == alarm
    assert service.next_deadline() == timer.deadline_at
    assert [(event.kind, event.record_id) for event in service.claim_due_events()] == [
        ("alarm", alarm.alarm_id),
        ("timer", timer.timer_id),
    ]
    assert service.claim_due_events() == []
    restarted = TimekeepingService(path, now_func=clock)
    assert restarted.get_timer(timer.timer_id, "james").status == "fired"
    assert restarted.get_alarm(alarm.alarm_id, "cole").status == "ringing"
    assert restarted.claim_due_events() == []


def test_one_shot_alarm_fires_and_can_be_dismissed(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)
    alarm = service.create_alarm(
        "james",
        local_time=time(7, 30),
        timezone_name="America/Chicago",
        local_date=date(2026, 8, 17),
        name="morning",
    )

    assert alarm.next_fire_at == datetime(2026, 8, 17, 12, 30, tzinfo=UTC)
    clock.value = alarm.next_fire_at
    due = service.claim_due_events()
    assert [(event.kind, event.record_id) for event in due] == [("alarm", alarm.alarm_id)]
    assert service.get_alarm(alarm.alarm_id, "james").status == "ringing"

    dismissed = service.dismiss_alarm(alarm.alarm_id, "james")
    assert dismissed is not None and dismissed.status == "dismissed"
    assert dismissed.next_fire_at is None


def test_recurring_alarm_recalculates_across_dst(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 10, 30, 15, 0, tzinfo=UTC))  # Friday, CDT
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)
    alarm = service.create_alarm(
        "james",
        local_time=time(7, 0),
        timezone_name="America/Chicago",
        weekdays=(0, 1, 2, 3, 4),
        name="weekday",
    )

    # DST ends Sunday Nov 1, so Monday 07:00 Chicago is 13:00 UTC.
    assert alarm.next_fire_at == datetime(2026, 11, 2, 13, 0, tzinfo=UTC)
    clock.value = alarm.next_fire_at
    assert len(service.claim_due_events()) == 1
    dismissed = service.dismiss_alarm(alarm.alarm_id, "james")
    assert dismissed is not None and dismissed.status == "active"
    assert dismissed.next_fire_at == datetime(2026, 11, 3, 13, 0, tzinfo=UTC)


def test_alarm_snooze_refires_then_recurring_dismisses_to_next_schedule(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 8, 17, 11, 55, tzinfo=UTC))
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)
    alarm = service.create_alarm(
        "james",
        local_time=time(7, 0),
        timezone_name="America/Chicago",
        weekdays=(0, 1, 2, 3, 4),
        name="workday",
    )

    clock.value = alarm.next_fire_at
    assert len(service.claim_due_events()) == 1
    snoozed = service.snooze_alarm(alarm.alarm_id, "james", 600)
    assert snoozed is not None and snoozed.status == "active"
    assert snoozed.snooze_count == 1
    assert snoozed.next_fire_at == clock.value + timedelta(minutes=10)

    clock.value = snoozed.next_fire_at
    assert len(service.claim_due_events()) == 1
    dismissed = service.dismiss_alarm(alarm.alarm_id, "james")
    assert dismissed is not None and dismissed.status == "active"
    assert dismissed.next_fire_at > clock.value


def test_alarm_edit_enable_disable_and_owner_isolation(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)
    james = service.create_alarm(
        "james",
        local_time=time(7, 0),
        timezone_name="America/Chicago",
        local_date=date(2026, 8, 17),
        name="morning",
    )
    cole = service.create_alarm(
        "cole",
        local_time=time(7, 0),
        timezone_name="America/Chicago",
        local_date=date(2026, 8, 17),
        name="morning",
    )

    assert service.get_alarm(james.alarm_id, "cole") is None
    assert [a.alarm_id for a in service.list_alarms("cole")] == [cole.alarm_id]
    assert service.disable_alarm(james.alarm_id, "james") is not None
    assert service.list_alarms("james") == []

    enabled = service.enable_alarm(james.alarm_id, "james")
    assert enabled is not None and enabled.enabled is True
    edited = service.edit_alarm(
        james.alarm_id,
        "james",
        local_time=time(8, 15),
        name="late morning",
    )
    assert edited is not None and edited.name == "late morning"
    assert edited.next_fire_at == datetime(2026, 8, 17, 13, 15, tzinfo=UTC)
