from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from rex.capabilities.registry import CapabilityRegistry
from rex.context.active import ActiveContextStore
from rex.timekeeping.runtime import set_timekeeping_service, shutdown_timekeeping_runtime
from rex.timekeeping.service import TimekeepingService
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import _build_default_registry


@pytest.fixture
def service(tmp_path, monkeypatch):
    instance = TimekeepingService(tmp_path / "timekeeping.json")
    set_timekeeping_service(instance)
    monkeypatch.setattr(
        "rex.timekeeping.tools.resolve_user_timezone", lambda user_id: "America/Chicago"
    )
    yield instance
    shutdown_timekeeping_runtime()
    set_timekeeping_service(None)


def test_timekeeping_tools_have_canonical_security_metadata() -> None:
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    read = registry.get("timekeeping_read")
    manage = registry.get("timekeeping_manage")

    assert read is not None and read.operation == "read" and read.requires_identity is True
    assert manage is not None and manage.operation == "mutation"
    assert manage.requires_identity is True
    assert manage.verifier is not None

    read_card = registry.capability_registry.get("timekeeping_read")
    manage_card = registry.capability_registry.get("timekeeping_manage")
    assert read_card is not None and read_card.verification_supported is False
    assert manage_card is not None and manage_card.verification_supported is True


def test_manage_tool_creates_verified_timer_and_read_tool_reports_remaining(service) -> None:
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    created = dispatcher.dispatch(
        "timekeeping_manage",
        {"transcript": "set a 10-minute pasta timer"},
        {"user_id": "james", "request_id": "create-pasta"},
    )
    assert created.success is True
    assert created.status == "verified"
    assert created.output["record_type"] == "timer"
    assert created.output["name"] == "pasta"

    queried = dispatcher.dispatch(
        "timekeeping_read",
        {"transcript": "how much time is left on the pasta timer"},
        {"user_id": "james"},
    )
    assert queried.success is True
    assert queried.output["timer"]["name"] == "pasta"
    assert 590 <= queried.output["timer"]["remaining_seconds"] <= 600


def test_read_tool_does_not_leak_other_users_timer(service) -> None:
    service.create_timer("james", 600, name="private")
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_read",
        {"transcript": "how much time is left on the private timer"},
        {"user_id": "cole"},
    )

    assert result.success is True
    assert result.output["found"] is False
    assert "private" not in result.output.get("details", "")


def test_timer_list_uses_one_owner_snapshot(service, monkeypatch) -> None:
    active = service.create_timer("james", 600, name="tea")
    paused = service.create_timer("james", 300, name="pasta")
    paused = service.pause_timer(paused.timer_id, "james")
    service.create_timer("cole", 300, name="private")
    load = Mock(wraps=service._load_snapshot)
    monkeypatch.setattr(service, "_load_snapshot", load)
    dispatcher = ToolDispatcher(_build_default_registry(capability_registry=CapabilityRegistry()))

    result = dispatcher.dispatch(
        "timekeeping_read", {"action": "list_timers"}, {"user_id": "james"}
    )

    assert result.success is True
    first, second = result.output["timers"]
    assert first["timer_id"] == active.timer_id
    assert first["status"] == "active"
    assert 590 <= first["remaining_seconds"] <= 600
    assert paused is not None and second["timer_id"] == paused.timer_id
    assert second["status"] == "paused"
    assert second["remaining_seconds"] == paused.paused_remaining_seconds
    load.assert_called_once()


def test_read_tool_surfaces_ambiguous_same_name_without_guessing(service) -> None:
    service.create_timer("james", 300, name="pasta")
    service.create_timer("james", 600, name="pasta")
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_read",
        {"transcript": "how much time is left on the pasta timer"},
        {"user_id": "james"},
    )

    assert result.success is True
    assert result.output["ambiguous"] is True
    assert len(result.output["matches"]) == 2
    # Two legacy timers share one name, so names cannot tell them apart.
    assert result.output["clarification"]["question"] == (
        "Which timer do you mean? You have 2 matching timers."
    )


def test_ambiguous_manage_request_changes_nothing_and_asks_which(service) -> None:
    pasta = service.create_timer("james", 600, name="pasta")
    tea = service.create_timer("james", 900, name="tea")
    unnamed = service.create_timer("james", 300)
    cole = service.create_timer("cole", 900, name="cole private")
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_manage", {"transcript": "cancel the timer"}, {"user_id": "james"}
    )

    assert result.success is False
    assert result.status == "failed"
    assert result.output["clarification"] == {
        "record_type": "timer",
        "question": "Which timer do you mean: pasta, tea or an unnamed timer?",
    }
    assert "cole private" not in result.output["clarification"]["question"]
    for record in (pasta, tea, unnamed, cole):
        assert service.get_timer(record.timer_id, record.user_id).status == "active"


def test_cancel_the_timer_with_one_running_timer_is_verified(service) -> None:
    pasta = service.create_timer("james", 600, name="pasta")
    service.create_timer("cole", 600, name="cole")
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_manage", {"transcript": "cancel the timer"}, {"user_id": "james"}
    )

    assert result.success is True
    assert result.status == "verified"
    assert service.get_timer(pasta.timer_id, "james").status == "canceled"
    assert [timer.status for timer in service.list_timers("cole")] == ["active"]


def test_ambiguous_alarm_dismissal_asks_which_without_changes(service) -> None:
    zone = "America/Chicago"
    first = service.create_alarm("james", local_time=time(7, 0), timezone_name=zone, name="gym")
    second = service.create_alarm("james", local_time=time(8, 0), timezone_name=zone, name="work")
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_manage", {"transcript": "cancel the alarm"}, {"user_id": "james"}
    )

    assert result.success is False
    assert result.output["clarification"]["question"] == "Which alarm do you mean: gym or work?"
    assert service.get_alarm(first.alarm_id, "james") == first
    assert service.get_alarm(second.alarm_id, "james") == second


def test_many_matches_ask_without_listing_every_name() -> None:
    from rex.timekeeping.tools import clarification_question

    names = tuple(f"timer {index}" for index in range(6))
    assert clarification_question("timer", names, 1) == (
        "Which timer do you mean? You have 7 matching timers."
    )


def test_manage_tool_requires_identity(service) -> None:
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_manage",
        {"transcript": "set a 5-minute timer"},
        {},
    )

    assert result.success is False
    assert result.status == "denied"


def test_structured_alarm_create_is_verified(service) -> None:
    chicago = ZoneInfo("America/Chicago")
    alarm_date = (datetime.now(chicago) + timedelta(days=2)).date()
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_manage",
        {
            "action": "create_alarm",
            "alarm_time": "07:00",
            "alarm_date": alarm_date.isoformat(),
            "timezone_name": "America/Chicago",
            "reference": "morning",
        },
        {"user_id": "james", "request_id": "alarm-create"},
    )

    assert result.success is True
    assert result.status == "verified"
    alarm = service.get_alarm(result.output["record_id"], "james")
    assert alarm is not None
    assert alarm.next_fire_at == datetime.combine(alarm_date, time(7), tzinfo=chicago).astimezone(
        UTC
    )


def test_mobile_timekeeping_uses_explicit_task_scopes(service) -> None:
    from rex.mobile_api.action_context import MobileActionDeniedError, mobile_action_context

    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    with mobile_action_context(frozenset({"tasks.write"})):
        created = dispatcher.dispatch(
            "timekeeping_manage",
            {"action": "create_timer", "duration_seconds": 60, "reference": "mobile"},
            {"user_id": "james", "request_id": "mobile-timer"},
        )
    assert created.success is True

    with mobile_action_context(frozenset({"chat.send"})):
        with pytest.raises(MobileActionDeniedError):
            dispatcher.dispatch(
                "timekeeping_manage",
                {"action": "create_timer", "duration_seconds": 60},
                {"user_id": "james", "request_id": "mobile-timer-denied"},
            )

    with mobile_action_context(frozenset({"tasks.read"})):
        listed = dispatcher.dispatch(
            "timekeeping_read",
            {"action": "list_timers"},
            {"user_id": "james"},
        )
    assert listed.success is True


def test_structured_alarm_edit_can_change_recurrence_and_timezone(service) -> None:
    alarm_date = (datetime.now(ZoneInfo("America/Chicago")) + timedelta(days=2)).date()
    alarm = service.create_alarm(
        "james",
        local_time=datetime.strptime("07:00", "%H:%M").time(),
        timezone_name="America/Chicago",
        local_date=alarm_date,
        name="work",
    )
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_manage",
        {
            "action": "edit_alarm",
            "reference": alarm.alarm_id,
            "alarm_time": "08:30",
            "weekdays": [0, 2, 4],
            "timezone_name": "America/New_York",
        },
        {"user_id": "james", "request_id": "edit-work-alarm"},
    )

    assert result.success is True
    assert result.status == "verified"
    edited = service.get_alarm(alarm.alarm_id, "james")
    assert edited is not None
    assert edited.local_time == "08:30:00"
    assert edited.weekdays == (0, 2, 4)
    assert edited.local_date is None
    assert edited.timezone_name == "America/New_York"


def test_timekeeping_mutation_and_query_publish_exact_active_reference(
    service, monkeypatch
) -> None:
    import rex.timekeeping.tools as timekeeping_tools

    active = ActiveContextStore()
    monkeypatch.setattr(
        timekeeping_tools,
        "get_active_context_store",
        lambda: active,
        raising=False,
    )
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    created = dispatcher.dispatch(
        "timekeeping_manage",
        {"transcript": "set a 10-minute pasta timer"},
        {"user_id": "james", "request_id": "active-pasta"},
    )
    assert created.success is True
    timer_id = created.output["record_id"]
    created_ref = active.get("james", "timekeeping", timer_id)
    assert created_ref is not None
    assert created_ref.payload["record_type"] == "timer"
    assert created_ref.payload["name"] == "pasta"

    queried = dispatcher.dispatch(
        "timekeeping_read",
        {"transcript": "how much time is left on the pasta timer"},
        {"user_id": "james"},
    )
    assert queried.success is True
    queried_ref = active.get("james", "timekeeping", timer_id)
    assert queried_ref is not None
    assert queried_ref.key == timer_id


def test_ambiguous_timekeeping_query_does_not_publish_reference(service, monkeypatch) -> None:
    import rex.timekeeping.tools as timekeeping_tools

    active = ActiveContextStore()
    monkeypatch.setattr(
        timekeeping_tools,
        "get_active_context_store",
        lambda: active,
        raising=False,
    )
    service.create_timer("james", 300, name="pasta")
    service.create_timer("james", 600, name="pasta")
    registry = _build_default_registry(capability_registry=CapabilityRegistry())
    dispatcher = ToolDispatcher(registry)

    result = dispatcher.dispatch(
        "timekeeping_read",
        {"transcript": "how much time is left on the pasta timer"},
        {"user_id": "james"},
    )

    assert result.success is True
    assert result.output["ambiguous"] is True
    assert active.list_for_user("james", domains=("timekeeping",)) == ()


def test_timekeeping_mutation_reference_is_published_only_after_verification(
    service, monkeypatch
) -> None:
    import rex.timekeeping.tools as timekeeping_tools

    active = ActiveContextStore()
    monkeypatch.setattr(timekeeping_tools, "get_active_context_store", lambda: active)

    output = timekeeping_tools.timekeeping_manage(
        transcript="set a 5-minute tea timer",
        _user_id="james",
    )
    timer_id = output["record_id"]

    assert active.get("james", "timekeeping", timer_id) is None
    assert timekeeping_tools.verify_timekeeping_mutation({}, output) is True
    ref = active.get("james", "timekeeping", timer_id)
    assert ref is not None
    assert ref.payload["name"] == "tea"


def test_manage_tool_refuses_a_name_the_owner_is_already_using(service) -> None:
    dispatcher = ToolDispatcher(_build_default_registry(capability_registry=CapabilityRegistry()))
    first = service.create_timer("james", 300, name="Pasta")
    paused = service.create_timer("james", 300, name="sauce")
    service.pause_timer(paused.timer_id, "james")
    finished = service.create_timer("james", 300, name="tea")
    service.cancel_timer(finished.timer_id, "james")
    service.create_timer("cole", 300, name="rice")

    for transcript in (
        "set a pasta timer for 5 minutes",
        "set a 2-minute sauce timer",
        "rename the pasta timer to sauce",
    ):
        result = dispatcher.dispatch(
            "timekeeping_manage", {"transcript": transcript}, {"user_id": "james"}
        )
        assert result.success is False
        assert result.error == (
            "A timer with that name is already running or paused. Choose a different name."
        )
    assert service.get_timer(first.timer_id, "james") == first
    assert [timer.name for timer in service.list_timers("james")] == ["Pasta", "sauce"]

    for transcript in (
        "set a tea timer for 5 minutes",
        "set a rice timer for 5 minutes",
        "set a timer for 5 minutes",
        "set a timer for 6 minutes",
        "rename the pasta timer to PASTA",
    ):
        result = dispatcher.dispatch(
            "timekeeping_manage", {"transcript": transcript}, {"user_id": "james"}
        )
        assert result.success is True, transcript
    assert sorted(str(timer.name) for timer in service.list_timers("james")) == [
        "None",
        "None",
        "pasta",
        "rice",
        "sauce",
        "tea",
    ]
    assert [timer.name for timer in service.list_timers("cole")] == ["rice"]


def test_service_keeps_legacy_duplicate_names_readable_without_the_unique_option(service) -> None:
    service.create_timer("james", 300, name="pasta")
    service.create_timer("james", 600, name="pasta")
    with pytest.raises(ValueError, match="already running or paused"):
        service.create_timer("james", 900, name="PASTA", unique_name=True)
    assert len(service.list_timers("james")) == 2


def test_manage_tool_refuses_an_alarm_name_the_owner_is_already_using(service) -> None:
    dispatcher = ToolDispatcher(_build_default_registry(capability_registry=CapabilityRegistry()))
    zone = "America/Chicago"
    wake = service.create_alarm("james", local_time=time(7, 0), timezone_name=zone, name="Wake")
    gym = service.create_alarm("james", local_time=time(6, 0), timezone_name=zone, name="gym")
    pills = service.create_alarm("james", local_time=time(9, 0), timezone_name=zone, name="pills")
    disabled = service.disable_alarm(pills.alarm_id, "james")
    assert disabled is not None
    old = service.create_alarm("james", local_time=time(5, 0), timezone_name=zone, name="early")
    service.cancel_alarm(old.alarm_id, "james")
    service.create_alarm("cole", local_time=time(8, 0), timezone_name=zone, name="school")
    before = {alarm.alarm_id: alarm for alarm in service.list_alarms("james")}

    for transcript in (
        "set a wake alarm for 8 am",
        "set a pills alarm for 10 am",
        "rename the gym alarm to wake",
    ):
        result = dispatcher.dispatch(
            "timekeeping_manage", {"transcript": transcript}, {"user_id": "james"}
        )
        assert result.success is False, transcript
        assert result.error == (
            "An alarm with that name is already scheduled. Choose a different name."
        )
    assert {alarm.alarm_id: alarm for alarm in service.list_alarms("james")} == before

    for transcript in (
        "set an early alarm for 5 am",
        "set a school alarm for 8 am",
        "rename the gym alarm to WAKE UP",
    ):
        result = dispatcher.dispatch(
            "timekeeping_manage", {"transcript": transcript}, {"user_id": "james"}
        )
        assert result.success is True, transcript
    assert service.get_alarm(wake.alarm_id, "james") == wake
    assert service.get_alarm(gym.alarm_id, "james").name == "wake up"
    assert sorted(str(alarm.name) for alarm in service.list_alarms("james")) == [
        "Wake",
        "early",
        "school",
        "wake up",
    ]
    assert service.get_alarm(disabled.alarm_id, "james") == disabled
    assert [alarm.name for alarm in service.list_alarms("cole")] == ["school"]


def test_refused_alarm_edit_leaves_the_record_unchanged(service) -> None:
    zone = "America/Chicago"
    alarm = service.create_alarm("james", local_time=time(7, 0), timezone_name=zone, name="gym")
    service.create_alarm("james", local_time=time(8, 0), timezone_name=zone, name="wake")

    with pytest.raises(ValueError, match="cannot be blank"):
        service.edit_alarm(alarm.alarm_id, "james", local_time=time(9, 30), name="  ")
    assert service.get_alarm(alarm.alarm_id, "james") == alarm
    with pytest.raises(ValueError, match="already scheduled"):
        service.edit_alarm(
            alarm.alarm_id, "james", local_time=time(9, 30), name="WAKE", unique_name=True
        )
    assert service.get_alarm(alarm.alarm_id, "james") == alarm
    reloaded = TimekeepingService(service.storage_path)
    assert reloaded.get_alarm(alarm.alarm_id, "james") == alarm
