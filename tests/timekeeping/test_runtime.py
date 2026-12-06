from __future__ import annotations

import os
import threading
import time as wall_time
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from unittest.mock import Mock

from rex.timekeeping.runtime import TimekeepingRuntime
from rex.timekeeping.service import TimekeepingService


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


def test_process_due_once_reconciles_overdue_restart_once(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    path = tmp_path / "timekeeping.json"
    first = TimekeepingService(path, now_func=clock)
    timer = first.create_timer("james", 30, name="tea")
    clock.advance(seconds=45)

    restarted = TimekeepingService(path, now_func=clock)
    delivered = []
    runtime = TimekeepingRuntime(restarted, event_handler=delivered.append, now_func=clock)

    assert runtime.process_due_once() == 1
    assert [event.record_id for event in delivered] == [timer.timer_id]
    assert runtime.process_due_once() == 0


def test_due_event_failure_logs_no_private_delivery_details(tmp_path, caplog) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)
    timer = service.create_timer("private-owner", 10, name="private reminder")
    clock.advance(seconds=10)
    handler = Mock(side_effect=RuntimeError("private provider error"))
    runtime = TimekeepingRuntime(service, event_handler=handler, now_func=clock)

    assert runtime.process_due_once() == 1
    assert runtime.process_due_once() == 0
    handler.assert_called_once()
    (record,) = caplog.records
    assert record.getMessage() == "timekeeping event delivery failed kind=timer error=RuntimeError"
    assert record.exc_info is None
    for value in ("private-owner", timer.timer_id, "private reminder", "private provider error"):
        assert value not in caplog.text


def test_runtime_retries_an_overdue_claim_after_a_failed_save(
    tmp_path, monkeypatch, caplog
) -> None:
    clock = MutableClock(datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
    service = TimekeepingService(tmp_path / "timekeeping.json", now_func=clock)
    timer = service.create_timer("james", 10)
    clock.advance(seconds=10)
    attempts = []
    delivered = []
    fired = threading.Event()
    replace_file = os.replace

    def replace(source, target):
        attempts.append(wall_time.monotonic())
        if len(attempts) <= 2:
            raise OSError("synthetic replacement failure")
        return replace_file(source, target)

    def handle(event):
        delivered.append(event.record_id)
        fired.set()

    monkeypatch.setattr("rex.file_transactions.os.replace", replace)
    monkeypatch.setattr("rex.timekeeping.runtime._CLAIM_RETRY_SECONDS", 0.05, raising=False)
    runtime = TimekeepingRuntime(service, event_handler=handle, now_func=clock)
    try:
        runtime.start()
        assert fired.wait(2.0)
        assert delivered == [timer.timer_id]
        assert runtime.process_due_once() == 0
        assert len(attempts) == 3
        for previous, current in pairwise(attempts):
            assert current - previous >= 0.04
        (record,) = caplog.records
        assert record.getMessage() == "timekeeping due event save failed error=OSError"
    finally:
        runtime.stop()


def test_runtime_wakes_at_nearest_deadline_without_polling(tmp_path) -> None:
    service = TimekeepingService(tmp_path / "timekeeping.json")
    fired = threading.Event()
    delivered = []
    runtime = TimekeepingRuntime(
        service,
        event_handler=lambda event: (delivered.append(event), fired.set()),
    )
    runtime.start()
    try:
        started = wall_time.monotonic()
        timer = service.create_timer("james", 0.15, name="quick")
        assert fired.wait(1.0)
        elapsed = wall_time.monotonic() - started
        assert delivered[0].record_id == timer.timer_id
        assert 0.08 <= elapsed < 0.8
    finally:
        runtime.stop()


def test_runtime_reorders_wait_when_earlier_timer_is_added(tmp_path) -> None:
    service = TimekeepingService(tmp_path / "timekeeping.json")
    delivered = []
    both = threading.Event()

    def handle(event) -> None:
        delivered.append(event)
        if len(delivered) == 2:
            both.set()

    runtime = TimekeepingRuntime(service, event_handler=handle)
    runtime.start()
    try:
        later = service.create_timer("james", 0.30, name="later")
        earlier = service.create_timer("james", 0.08, name="earlier")
        assert both.wait(1.5)
        assert [event.record_id for event in delivered] == [earlier.timer_id, later.timer_id]
    finally:
        runtime.stop()


def test_runtime_notices_a_timer_committed_by_an_independent_writer(tmp_path, monkeypatch) -> None:
    path = tmp_path / "timekeeping.json"
    resident = TimekeepingService(path)
    writer = TimekeepingService(path)
    fired = threading.Event()
    scheduled = threading.Event()
    delivered = []
    read_deadline = resident.next_deadline

    def next_deadline():
        deadline = read_deadline()
        scheduled.set()
        return deadline

    monkeypatch.setattr(resident, "next_deadline", next_deadline)
    monkeypatch.setattr("rex.timekeeping.runtime._STORE_CHECK_SECONDS", 0.05)
    runtime = TimekeepingRuntime(
        resident,
        event_handler=lambda event: (delivered.append(event), fired.set()),
    )
    runtime.start()
    try:
        assert scheduled.wait(2)
        writer.create_timer("james", 30)
        earlier = writer.create_timer("cole", 0.10)
        assert fired.wait(2)
        assert [event.record_id for event in delivered] == [earlier.timer_id]
        assert writer.claim_due_events() == []
    finally:
        runtime.stop()


def test_default_due_event_handler_uses_existing_notifier(monkeypatch) -> None:
    from rex.timekeeping.models import DueEvent
    from rex.timekeeping.runtime import deliver_due_event_notification

    sent = []

    class FakeNotifier:
        def send(self, request) -> None:
            sent.append(request)

    monkeypatch.setattr("rex.notification.get_notifier", lambda: FakeNotifier())
    event = DueEvent(
        kind="timer",
        record_id="tmr_test",
        user_id="james",
        name="pasta",
        fired_at=datetime(2026, 8, 16, 12, 0, tzinfo=UTC),
    )

    deliver_due_event_notification(event)

    assert len(sent) == 1
    assert sent[0].title == "Timer"
    assert "pasta" in sent[0].body
    assert sent[0].metadata["timer_id"] == "tmr_test"
    assert sent[0].metadata["user_id"] == "james"


def test_target_delivery_fallback_keeps_private_ids_out_of_diagnostics(monkeypatch, caplog) -> None:
    from rex.output_routing.delivery import DeliveryResult
    from rex.timekeeping.models import DueEvent
    from rex.timekeeping.runtime import deliver_due_event_notification

    notifier = Mock()
    delivery = Mock()
    delivery.return_value.deliver_due_event.return_value = DeliveryResult(
        False, None, "target_required"
    )
    monkeypatch.setattr("rex.notification.get_notifier", lambda: notifier)
    monkeypatch.setattr("rex.output_routing.runtime.get_output_routing_service", object)
    monkeypatch.setattr("rex.output_routing.delivery.OutputDeliveryService", delivery)
    event = DueEvent(
        kind="alarm",
        record_id="alm_private",
        user_id="private-owner",
        name="private reminder",
        fired_at=datetime(2026, 8, 16, 12, 0, tzinfo=UTC),
    )

    deliver_due_event_notification(event)

    notifier.send.assert_called_once()
    request = notifier.send.call_args.args[0]
    assert request.channel_preferences == ["dashboard"]
    assert request.metadata == {"alarm_id": "alm_private", "user_id": "private-owner"}
    (record,) = caplog.records
    assert (
        record.getMessage()
        == "timekeeping due event was not target-delivered kind=alarm reason=target_required"
    )
    for value in (event.record_id, event.user_id, event.name):
        assert value not in caplog.text
