"""Innovation C9: owner-only friction report over content-free flight-recorder traces."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from rex.runtime import AuthorizationSnapshotRef, EventKind, TurnContext, TurnEngine
from rex.runtime.flight_recorder import (
    FlightRecorder,
    current_flight_recorder,
    install_flight_recorder,
    record_tool_verification,
    record_warm_lease,
)
from rex.runtime.friction import build_report, friction_report_for_owner

OWNER = "friction-owner"
OTHER = "friction-other"
SECRET = "private request text about the side door code 4711"
SECOND = 1_000_000_000


class _Clock:
    def __init__(self) -> None:
        self.now = 0

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += int(seconds * SECOND)


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def recorder(clock):
    previous = current_flight_recorder()
    installed = FlightRecorder(clock=clock, max_traces=64, retention_seconds=86_400)
    install_flight_recorder(installed)
    try:
        yield installed
    finally:
        install_flight_recorder(previous)


def _context(user_id: str = OWNER) -> TurnContext:
    return TurnContext.create(
        user_id=user_id,
        scope="user",
        source="electron",
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permissions"),
        identity_resolution="explicit",
    )


def _turn(clock: _Clock, behavior: str, *, user_id: str = OWNER, gap: float = 300.0) -> None:
    context = _context(user_id)

    def run(events):
        events.emit(EventKind.MODEL_PROGRESS, {"status": "started", "prompt": SECRET})
        if behavior == "model_error":
            raise RuntimeError(SECRET)
        if behavior == "service_down":
            raise ConnectionError(SECRET)
        if behavior == "denied":
            raise PermissionError(SECRET)
        if behavior == "cancelled":
            context.cancellation.cancel()
            context.cancellation.raise_if_cancelled()
        if behavior in ("task_cancelled", "desktop_visit_ended"):
            context.cancellation.cancel(behavior)
            context.cancellation.raise_if_cancelled()
        if behavior == "unverified":
            record_tool_verification("unverified")
        if behavior == "slow":
            clock.advance(9)
        if behavior == "warm_wait":
            clock.advance(5)
            record_warm_lease("resident", waited=True, duration_ms=5_000)
        return SECRET

    try:
        TurnEngine().execute(context, run)
    except BaseException:  # noqa: BLE001 - outcomes are read from the recorder
        pass
    clock.advance(gap)


KNOWN_CAUSES = (
    ["model_error"] * 6
    + ["service_down"] * 4
    + ["cancelled"] * 3
    + ["denied"] * 2
    + ["unverified"] * 2
    + ["ok"] * 3
)


def _counts(rows):
    return [(row["cause"], row["count"]) for row in rows]


def test_twenty_known_turns_rank_real_friction_and_separate_user_intent(recorder, clock) -> None:
    assert len(KNOWN_CAUSES) == 20
    for behavior in KNOWN_CAUSES:
        _turn(clock, behavior)
    report = build_report(recorder.owner_traces(OWNER))

    assert report["turns_reviewed"] == 20
    assert _counts(report["improvement_candidates"]) == [
        ("failure_at_model", 6),
        ("action_unverified", 2),
    ]
    assert _counts(report["unavailable_services"]) == [("service_unavailable", 4)]
    assert _counts(report["not_attributed_to_rex"]) == [
        ("caller_cancelled", 3),
        ("permission_denied", 2),
    ]
    assert report["hypotheses"] == []  # failures were far apart
    assert all(row["confidence"] == "repeated" for row in report["improvement_candidates"])


def test_quick_follow_up_after_failure_is_only_a_hypothesis(recorder, clock) -> None:
    _turn(clock, "model_error", gap=10)
    _turn(clock, "ok", gap=10)
    _turn(clock, "cancelled", gap=10)  # a cancellation is not a failed attempt
    _turn(clock, "ok")
    report = build_report(recorder.owner_traces(OWNER))
    assert _counts(report["hypotheses"]) == [("possible_retry_after_failure", 1)]
    assert report["hypotheses"][0]["evidence"] == "inferred"
    assert report["hypotheses"][0]["confidence"] == "hypothesis"
    assert report["improvement_candidates"][0]["confidence"] == "low"


def test_slow_completion_is_measured_from_the_timeline(recorder, clock) -> None:
    _turn(clock, "slow")
    _turn(clock, "ok")
    (row,) = build_report(recorder.owner_traces(OWNER))["improvement_candidates"]
    assert row["cause"] == "slow_completion" and row["time_ms"] >= 9_000


def test_cancellation_reports_only_the_observed_reason_code(recorder, clock) -> None:
    for behavior in ("cancelled", "task_cancelled", "desktop_visit_ended"):
        _turn(clock, behavior)
    report = build_report(recorder.owner_traces(OWNER))
    assert _counts(report["not_attributed_to_rex"]) == [
        ("caller_cancelled", 1),
        ("task_cancelled", 1),
        ("cancellation_reason_unknown", 1),
    ]
    assert report["improvement_candidates"] == []


def test_retry_clock_starts_at_failure_and_skips_overlapping_turns(recorder, clock) -> None:
    def long_failure(events):
        events.emit(EventKind.MODEL_PROGRESS, {"status": "started"})
        clock.advance(10)
        _turn(clock, "ok", gap=0)
        clock.advance(150)
        raise RuntimeError(SECRET)

    with pytest.raises(RuntimeError):
        TurnEngine().execute(_context(), long_failure)
    assert build_report(recorder.owner_traces(OWNER))["hypotheses"] == []

    clock.advance(10)
    _turn(clock, "ok")
    assert _counts(build_report(recorder.owner_traces(OWNER))["hypotheses"]) == [
        ("possible_retry_after_failure", 1)
    ]


def test_wait_already_in_elapsed_turn_time_is_not_counted_twice(recorder, clock) -> None:
    _turn(clock, "warm_wait")
    report = build_report(recorder.owner_traces(OWNER))
    assert report["turns_reviewed"] == 1
    assert report["improvement_candidates"] == []


def test_owners_are_never_merged_and_report_is_content_free(recorder, clock) -> None:
    for behavior in ("model_error", "model_error", "service_down"):
        _turn(clock, behavior, user_id=OTHER)
    _turn(clock, "unverified")
    mine = build_report(recorder.owner_traces(OWNER))
    theirs = build_report(recorder.owner_traces(OTHER))
    assert mine["turns_reviewed"] == 1 and theirs["turns_reviewed"] == 3
    assert _counts(mine["improvement_candidates"]) == [("action_unverified", 1)]
    assert recorder.owner_traces("../friction-owner") == ()
    assert recorder.owner_traces("nobody") == ()
    text = json.dumps([mine, theirs])
    for private in (SECRET, OWNER, OTHER, "4711", "RuntimeError"):
        assert private not in text


def test_report_requires_its_own_flag_and_the_recorder(recorder, clock) -> None:
    _turn(clock, "model_error")
    assert friction_report_for_owner(SimpleNamespace(), recorder, OWNER) is None
    off = SimpleNamespace(friction_report_enabled="true")
    assert friction_report_for_owner(off, recorder, OWNER) is None
    on = SimpleNamespace(friction_report_enabled=True)
    assert friction_report_for_owner(on, None, OWNER) is None
    assert friction_report_for_owner(on, recorder, OWNER)["turns_reviewed"] == 1


def test_unrecognised_resource_and_verification_records_do_not_break_explanations() -> None:
    from types import MappingProxyType

    from rex.runtime.flight_recorder import RecordedEvent, RecordedTrace, explain_trace
    from rex.runtime.friction import classify

    trace = RecordedTrace(
        trace_id="t1",
        source="electron",
        outcome="failed",
        events=(
            RecordedEvent("turn", "turn_started", 0.0, MappingProxyType({})),
            RecordedEvent("resource", "warm_lease", 1.0, MappingProxyType({"wait": "none"})),
            RecordedEvent("turn", "model_progress", 2.0, MappingProxyType({})),
            RecordedEvent("verification", "independent_verification", 3.0, MappingProxyType({})),
            RecordedEvent("turn", "failed", 4.0, MappingProxyType({})),
        ),
        truncated=False,
        dropped_details=0,
        turns=1,
    )
    explanation = explain_trace(trace)  # the old lookups raised KeyError here
    assert explanation["failing_stage"] == "model"
    assert classify(trace).cause == "failure_at_model"


def test_config_flag_is_strictly_opt_in() -> None:
    from rex.config import AppConfig, load_config

    assert AppConfig().friction_report_enabled is False
    base = {"models": {"llm_provider": "transformers", "llm_model": "sshleifer/tiny-gpt2"}}
    for value, expected in ((True, True), ("true", False), (1, False), (None, False)):
        cfg = load_config(
            json_config={**base, "innovations": {"friction_report": value}}, reload=True
        )
        assert cfg.friction_report_enabled is expected


@pytest.mark.parametrize("selection_changes", [False, True])
def test_doctor_shows_only_the_current_desktop_report(
    recorder, clock, monkeypatch, capsys, selection_changes
) -> None:
    from rex import cli
    from rex.background import desktop_agent

    _turn(clock, "model_error")
    _turn(clock, "service_down", user_id=OTHER)
    selected = (OWNER, "synthetic-selection")
    final = (OTHER, "new-selection") if selection_changes else selected
    snapshots = iter([selected, final])
    monkeypatch.setattr("rex.identity.get_desktop_owner_snapshot", lambda: next(snapshots))

    async def read(state_dir, *, owner, selection_epoch):
        assert state_dir.name == "background"
        assert (owner, selection_epoch) == selected
        return build_report(recorder.owner_traces(owner))

    monkeypatch.setattr(desktop_agent, "read_resident_friction_report", read)
    args = cli.create_parser().parse_args(["doctor", "--friction-report"])
    assert args.func(args) == int(selection_changes)
    captured = capsys.readouterr()
    if selection_changes:
        assert captured.out == ""
        assert "desktop sign-in changed" in captured.err
    else:
        assert "Recent turns reviewed: 1" in captured.out
        assert "failure at model (low)" in captured.out
        assert "service unavailable" not in captured.out
        assert captured.err == ""
