"""Innovation C4: content-free flight recorder for turns and voice stages."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from rex.assistant_errors import SpeechToTextError, TextToSpeechError
from rex.runtime import AuthorizationSnapshotRef, EventKind, TurnContext, TurnEngine
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.flight_recorder import (
    EXPORT_SCHEMA,
    FlightRecorder,
    current_flight_recorder,
    explain_trace,
    install_flight_recorder,
    install_from_settings,
)

np = pytest.importorskip("numpy")

SECRET_USER = "user-secret-zeta"
SECRET_TRANSCRIPT = "please unlock the side door with code 4711 omega"
SECRET_REPLY = "the private reply text kappa"
SECRET_MESSAGE = "private exception detail sigma"


@pytest.fixture
def recorder():
    previous = current_flight_recorder()
    installed = FlightRecorder()
    install_flight_recorder(installed)
    try:
        yield installed
    finally:
        install_flight_recorder(previous)


def _context(
    user_id: str = SECRET_USER,
    source: str = "voice",
    *,
    scope: str = "user",
    resolution: str = "explicit",
    device_id: str | None = "device-private-lambda",
) -> TurnContext:
    return TurnContext.create(
        user_id=user_id,
        scope=scope,
        source=source,
        device_id=device_id,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permissions"),
        identity_resolution=resolution,
    )


class _Listener:
    def __init__(self) -> None:
        self._triggered = False

    async def listen(self, source):
        if self._triggered:
            return
        self._triggered = True
        yield await source()

    def stop(self) -> None:
        pass


async def _frame():
    return np.ones(4, dtype=np.float32)


class _TurnAssistant:
    """Runs each reply through the real TurnEngine, optionally failing at the model stage."""

    def __init__(self, *, fail_model: bool = False, hang: bool = False) -> None:
        self.fail_model = fail_model
        self.hang = hang
        self.engine = TurnEngine()

    async def generate_reply(self, transcript, *, voice_mode: bool = False):
        async def run(events):
            events.emit(
                EventKind.ROUTE_PROGRESS, {"stage": "model_router", "model": "private-model-name"}
            )
            events.emit(EventKind.MODEL_PROGRESS, {"stage": "provider_call", "prompt": transcript})
            if self.hang:
                await asyncio.sleep(10)
            if self.fail_model:
                raise ConnectionError(SECRET_MESSAGE)
            return SECRET_REPLY

        return await self.engine.execute_async(_context(), run)


def _voice_loop(assistant, *, transcribe=None, speak=None, **kwargs):
    from rex.voice_loop import VoiceLoop

    async def default_transcribe(_):
        return SECRET_TRANSCRIPT

    async def default_speak(_):
        return None

    async def record_phrase():
        return np.ones(4, dtype=np.float32)

    return VoiceLoop(
        assistant,
        wake_listener=_Listener(),
        detection_source=_frame,
        record_phrase=record_phrase,
        transcribe=transcribe or default_transcribe,
        speak=speak or default_speak,
        acknowledge=None,
        post_interaction_cooldown=0,
        **kwargs,
    )


def _only_trace(recorder: FlightRecorder):
    traces = recorder.traces()
    assert len(traces) == 1
    return traces[0]


def _assert_private_values_absent(recorder: FlightRecorder) -> None:
    exported = json.dumps(recorder.export())
    for marker in (
        SECRET_USER,
        SECRET_TRANSCRIPT,
        "4711",
        SECRET_REPLY,
        SECRET_MESSAGE,
        "device-private-lambda",
        "private-model-name",
    ):
        assert marker not in exported
    for trace in recorder.traces():
        explained = json.dumps(explain_trace(trace))
        assert SECRET_TRANSCRIPT not in explained and SECRET_MESSAGE not in explained


@pytest.mark.unit
@pytest.mark.asyncio
async def test_owner_preview_filters_attributed_completed_traces(recorder):
    other_owner = "user-secret-second-owner"
    engine = TurnEngine()

    def turn(events):
        events.emit(EventKind.MODEL_PROGRESS, {"prompt": SECRET_TRANSCRIPT})
        assert recorder.preview_for_owner(SECRET_USER)["traces"] == []

    engine.execute(_context(source="electron"), turn)

    async def reply(_):
        return SECRET_REPLY

    await engine.execute_async(_context(other_owner, source="mobile"), reply)
    for context in (
        _context(source="electron", resolution="fallback"),
        _context(source="electron", scope="household"),
        _context(source="mobile", device_id=None),
        _context(source="voice", resolution="voice_recognized"),
    ):
        engine.execute(context, lambda _: None)

    first, second, *_ = recorder.export()["traces"]
    assert recorder.preview_for_owner(SECRET_USER) == {"schema": EXPORT_SCHEMA, "traces": [first]}
    assert recorder.preview_for_owner(other_owner)["traces"] == [second]
    assert recorder.preview_for_owner("..")["traces"] == []
    assert recorder.preview_for_owner("another-owner")["traces"] == []
    _assert_private_values_absent(recorder)
    recorder.retire()
    assert recorder.preview_for_owner(SECRET_USER)["traces"] == []


@pytest.mark.unit
def test_explained_owner_preview_carries_only_observed_facts(recorder):
    engine = TurnEngine()
    engine.execute(_context(source="electron"), lambda _: SECRET_REPLY)

    def fail(events):
        events.emit(EventKind.MODEL_PROGRESS, {"status": "started", "prompt": SECRET_TRANSCRIPT})
        raise ConnectionError(SECRET_MESSAGE)

    with pytest.raises(ConnectionError):
        engine.execute(_context(source="electron"), fail)

    plain = recorder.preview_for_owner(SECRET_USER)["traces"]
    explained = recorder.preview_for_owner(SECRET_USER, explain=True)["traces"]
    latest = recorder.preview_for_owner(SECRET_USER, latest_only=True, explain=True)["traces"]
    assert latest == explained[-1:]
    sealed = recorder.traces()
    for item, raw, trace in zip(explained, plain, sealed, strict=True):
        explanation = item.pop("explanation")
        assert item == raw
        expected = explain_trace(trace)
        assert explanation == {
            key: expected[key]
            for key in ("failing_stage", "facts", "next_evidence", "complete_timeline")
        }
    failed = latest[0]["explanation"]
    assert latest[0]["outcome"] == "failed"
    assert failed["failing_stage"] == "model"
    assert "Exception type: ConnectionError." in failed["facts"]
    serialized = json.dumps(latest)
    for marker in (SECRET_USER, SECRET_TRANSCRIPT, SECRET_REPLY, SECRET_MESSAGE, "device-private"):
        assert marker not in serialized
    assert recorder.preview_for_owner("another-owner", explain=True)["traces"] == []


@pytest.mark.unit
@pytest.mark.parametrize("transport_uncertain", [False, True])
@pytest.mark.parametrize(
    ("verifier_result", "states", "status"),
    [
        ("yes", ["started", "verified"], "verified"),
        ("no", ["started", "unverified"], "attempted_unverified"),
        ("error", ["started", "failed"], "attempted_unverified"),
        ("absent", [], "attempted_unverified"),
    ],
)
def test_records_actual_tool_verification_inside_the_turn(
    recorder, verifier_result, states, status, transport_uncertain
):
    from rex.tools.execution import ToolExecutionLifecycle

    class UncertainTransportError(ConnectionError):
        outcome_unknown = True

    def dispatch(value):
        assert value == SECRET_TRANSCRIPT
        if transport_uncertain:
            raise UncertainTransportError(SECRET_MESSAGE)
        return SECRET_REPLY

    def verify(args, output):
        assert args == {"value": SECRET_TRANSCRIPT}
        assert output == (None if transport_uncertain else SECRET_REPLY)
        if verifier_result == "error":
            raise RuntimeError(SECRET_MESSAGE)
        return verifier_result == "yes"

    tool = SimpleNamespace(
        name="synthetic-tool",
        operation="mutation",
        risk="safe",
        requires_identity=True,
        required_args=("value",),
        handler=dispatch,
        verifier=None if verifier_result == "absent" else verify,
    )

    async def run(_):
        return await asyncio.to_thread(
            ToolExecutionLifecycle().execute,
            tool,
            {"value": SECRET_TRANSCRIPT},
            {"user_id": SECRET_USER},
        )

    result = asyncio.run(TurnEngine().execute_async(_context(source="assistant"), run))
    assert result.status == status
    trace = _only_trace(recorder)
    observations = [event for event in trace.events if event.origin == "verification"]
    assert [event.name for event in observations] == ["independent_verification"] * len(states)
    assert [event.details["outcome"] for event in observations] == states
    assert trace.outcome == "completed"
    if verifier_result == "error":
        assert "An independent tool verifier raised an error." in explain_trace(trace)["facts"]
    _assert_private_values_absent(recorder)


@pytest.mark.unit
def test_recorder_is_off_unless_the_setting_is_exactly_true():
    previous = current_flight_recorder()
    try:
        assert install_from_settings(SimpleNamespace()) is None
        assert install_from_settings(SimpleNamespace(flight_recorder_enabled="true")) is None
        assert current_flight_recorder() is None
        enabled = install_from_settings(SimpleNamespace(flight_recorder_enabled=True))
        assert isinstance(enabled, FlightRecorder)
        assert install_from_settings(SimpleNamespace(flight_recorder_enabled=True)) is enabled
        assert install_from_settings(SimpleNamespace(flight_recorder_enabled=False)) is None
    finally:
        install_flight_recorder(previous)


@pytest.mark.unit
def test_config_reads_the_innovation_flag_strictly():
    from rex.config import AppConfig, load_config

    assert AppConfig().flight_recorder_enabled is False
    base = {"models": {"llm_provider": "transformers", "llm_model": "sshleifer/tiny-gpt2"}}
    assert load_config(json_config=base, reload=True).flight_recorder_enabled is False
    for value, expected in ((True, True), ("true", False), (1, False), (None, False)):
        cfg = load_config(
            json_config={**base, "innovations": {"flight_recorder": value}}, reload=True
        )
        assert cfg.flight_recorder_enabled is expected


@pytest.mark.unit
def test_model_failure_in_a_voice_turn_is_attributed_to_the_model_stage(recorder):
    asyncio.run(_voice_loop(_TurnAssistant(fail_model=True)).run(max_interactions=1))

    trace = _only_trace(recorder)
    assert trace.source == "voice"
    assert trace.outcome == "failed"
    assert trace.turns == 1
    explained = explain_trace(trace)
    assert explained["failing_stage"] == "model"
    assert "Exception type: ConnectionError." in explained["facts"]
    assert not any(e.name == "completed" and e.origin == "turn" for e in trace.events)
    _assert_private_values_absent(recorder)


@pytest.mark.unit
def test_stt_failure_is_attributed_without_a_turn(recorder):
    async def transcribe(_):
        raise SpeechToTextError(SECRET_MESSAGE)

    assistant = _TurnAssistant()
    asyncio.run(_voice_loop(assistant, transcribe=transcribe).run(max_interactions=1))

    trace = _only_trace(recorder)
    assert (trace.outcome, trace.turns) == ("failed", 0)
    assert explain_trace(trace)["failing_stage"] == "stt"
    _assert_private_values_absent(recorder)


@pytest.mark.unit
def test_tts_failure_after_a_completed_turn_is_not_reported_as_success(recorder):
    async def speak(_):
        raise TextToSpeechError(SECRET_MESSAGE)

    asyncio.run(_voice_loop(_TurnAssistant(), speak=speak).run(max_interactions=1))

    trace = _only_trace(recorder)
    assert trace.outcome == "failed"
    explained = explain_trace(trace)
    assert explained["failing_stage"] == "tts"
    assert "A turn in this trace completed before the failure." in explained["facts"]
    _assert_private_values_absent(recorder)


@pytest.mark.unit
def test_model_timeout_is_classified_as_a_timeout_at_the_llm_stage(recorder):
    loop = _voice_loop(_TurnAssistant(hang=True), llm_timeout=0.05)
    asyncio.run(loop.run(max_interactions=1))

    trace = _only_trace(recorder)
    assert trace.outcome == "timeout"
    explained = explain_trace(trace)
    assert explained["failing_stage"] == "llm"
    assert explained["next_evidence"]
    _assert_private_values_absent(recorder)


@pytest.mark.unit
def test_cancellation_records_the_reason_code_and_no_success(recorder):
    context = _context(source="mobile")

    def run(events):
        events.emit(EventKind.ACTION_PROGRESS, {"stage": "dispatch", "target": SECRET_TRANSCRIPT})
        context.cancellation.cancel("caller_cancelled")
        context.cancellation.raise_if_cancelled()

    with pytest.raises(TurnCancelledError):
        TurnEngine().execute(context, run)

    trace = _only_trace(recorder)
    assert (trace.source, trace.outcome) == ("mobile", "cancelled")
    explained = explain_trace(trace)
    assert explained["failing_stage"] == "tool_dispatch"
    assert "Cancellation reason code: caller_cancelled." in explained["facts"]
    assert recorder.last_failure() == trace
    _assert_private_values_absent(recorder)


@pytest.mark.unit
def test_details_outside_the_exact_allowlist_are_dropped_and_counted(recorder):
    def run(events):
        events.emit(
            EventKind.RESPONSE_PROGRESS,
            {
                "stage": "response_builder",
                "status": "private-status",
                "reason": "private-reason",
                "index": 4711,
                "cache_hit": True,
                "prompt": SECRET_TRANSCRIPT,
                "user_id": SECRET_USER,
                "kind": "x" * 60,
            },
        )
        return SECRET_REPLY

    assert TurnEngine().execute(_context(source="cli"), run) == SECRET_REPLY
    trace = _only_trace(recorder)
    progress = [event for event in trace.events if event.name == "response_progress"][0]
    assert dict(progress.details) == {"stage": "response_builder"}
    assert trace.dropped_details == 7
    assert trace.outcome == "completed"
    assert recorder.last_failure() is None
    exported = recorder.export()
    assert exported["schema"] == EXPORT_SCHEMA
    _assert_private_values_absent(recorder)
    assert "private-status" not in json.dumps(exported)
    assert "private-reason" not in json.dumps(exported)


@pytest.mark.unit
def test_a_non_voice_turn_started_inside_a_voice_task_is_not_merged(recorder):
    with recorder.voice_interaction():
        recorder.record_stage("wake", "completed")
        TurnEngine().execute(_context(source="mobile"), lambda events: "answer")
    mobile, voice = recorder.traces()
    assert (mobile.source, mobile.outcome, mobile.turns) == ("mobile", "completed", 1)
    assert (voice.source, voice.outcome, voice.turns) == ("voice", "empty", 0)


@pytest.mark.unit
def test_disabling_disposes_existing_traces_and_disables_old_observers(recorder):
    def disable_during_turn(events):
        assert install_from_settings(SimpleNamespace(flight_recorder_enabled=False)) is None
        events.emit(EventKind.MODEL_PROGRESS)

    TurnEngine().execute(_context(source="cli"), lambda events: "previous")
    assert len(recorder.traces()) == 1
    TurnEngine().execute(_context(source="cli"), disable_during_turn)
    assert recorder.traces() == ()


@pytest.mark.unit
def test_a_broken_recorder_never_changes_the_turn(recorder, monkeypatch):
    def explode(*_args, **_kwargs):
        raise RuntimeError("recorder bug")

    monkeypatch.setattr(recorder, "_observe", explode)
    seen = []
    result = TurnEngine().execute(
        _context(source="cli"), lambda events: "answer", on_event=seen.append
    )
    assert result == "answer"
    assert [event.kind for event in seen] == [EventKind.TURN_STARTED, EventKind.COMPLETED]

    broken_clock = FlightRecorder(clock=lambda: (_ for _ in ()).throw(RuntimeError("clock")))
    install_flight_recorder(broken_clock)
    with broken_clock.voice_interaction():
        broken_clock.record_stage("stt", "failed")
    assert (
        TurnEngine().execute(_context(source="cli"), lambda events: "still answers")
        == "still answers"
    )


def _warm_manager(*, budget=100.0):
    from rex.runtime.warm import WarmComponentSpec, WarmRuntimeManager

    manager = WarmRuntimeManager(max_cost_mb=budget)

    def broken():
        raise MemoryError(SECRET_MESSAGE)

    manager.register(
        WarmComponentSpec("stt:private-model-name", lambda: object(), estimated_cost_mb=10)
    )
    manager.register(WarmComponentSpec("tts:oversized", lambda: object(), estimated_cost_mb=500))
    manager.register(
        WarmComponentSpec("llm:fallback", broken, fallback=lambda: object(), estimated_cost_mb=10)
    )
    manager.register(WarmComponentSpec("llm:broken", broken, estimated_cost_mb=10))
    manager.register(
        WarmComponentSpec(
            "tts:oversized-fallback", broken, fallback=lambda: object(), estimated_cost_mb=500
        )
    )
    return manager


def _leases(trace):
    return [
        (event.details["admission"], event.details["wait"])
        for event in trace.events
        if event.origin == "resource"
    ]


@pytest.mark.unit
def test_warm_engine_admissions_are_recorded_without_engine_names(recorder):
    manager = _warm_manager()

    def turn(_events):
        # The third and fourth uses repeat an uneventful resident lease and are collapsed.
        for name in ("stt:private-model-name",) * 4 + ("tts:oversized",):
            with manager.acquire(name):
                pass
        for name in ("llm:fallback", "llm:fallback", "tts:oversized-fallback"):
            with manager.acquire(name):
                pass
        degraded = manager.try_acquire_resident("llm:fallback")
        assert degraded is not None
        degraded.release()
        resident = manager.try_acquire_resident("stt:private-model-name")
        assert resident is not None
        resident.release()
        return SECRET_REPLY

    TurnEngine().execute(_context(source="electron"), turn)
    trace = _only_trace(recorder)
    assert _leases(trace) == [
        ("loaded", "none"),
        ("resident", "none"),
        ("transient", "none"),
        # A fallback stays reported as the fallback when cached, reused or uncached.
        ("degraded", "none"),
        ("degraded", "none"),
        ("degraded", "none"),
        ("degraded", "none"),
        ("resident", "none"),
    ]
    # A blocking acquire is timed; a no-wait resident lease has no meaningful duration.
    assert [event.duration_ms is None for event in trace.events if event.origin == "resource"] == [
        False,
        False,
        False,
        False,
        False,
        False,
        True,
        True,
    ]
    explained = explain_trace(trace)
    assert explained["failing_stage"] is None
    assert explained["facts"].count("A local engine was already loaded in memory.") == 1
    assert "A local engine failed to load and its fallback was used." in explained["facts"]
    exported = json.dumps(recorder.export())
    for marker in ("private-model-name", "oversized", "fallback", "stt:", "llm:", SECRET_MESSAGE):
        assert marker not in exported
    _assert_private_values_absent(recorder)


@pytest.mark.unit
def test_a_failed_engine_load_is_where_the_failure_was_observed(recorder):
    manager = _warm_manager()

    def turn(events):
        events.emit(EventKind.MODEL_PROGRESS, {"status": "started"})
        with manager.acquire("llm:broken"):
            pass

    with pytest.raises(MemoryError):
        TurnEngine().execute(_context(source="electron"), turn)
    trace = _only_trace(recorder)
    assert _leases(trace) == [("failed", "none")]
    explained = explain_trace(trace)
    assert explained["failing_stage"] == "warm_lease"
    assert "A local engine could not be made ready for use." in explained["facts"]
    assert explained["next_evidence"][0].startswith("Check free memory and GPU memory")
    assert SECRET_MESSAGE not in json.dumps(explained)


@pytest.mark.unit
def test_contention_for_one_engine_is_recorded_as_a_wait(recorder):
    import threading

    manager = _warm_manager()
    holder = manager.acquire("stt:private-model-name")
    assert recorder.traces() == ()  # Admission outside any trace records nothing.
    release = threading.Timer(0.05, holder.release)

    def turn(_events):
        release.start()
        with manager.acquire("stt:private-model-name"):
            pass

    TurnEngine().execute(_context(source="electron"), turn)
    release.join()
    trace = _only_trace(recorder)
    assert _leases(trace) == [("resident", "waited")]
    [lease] = [event for event in trace.events if event.origin == "resource"]
    assert lease.duration_ms is not None and lease.duration_ms >= 40
    assert (
        "A local engine was busy with another task, so this use waited for it."
        in explain_trace(trace)["facts"]
    )


@pytest.mark.unit
def test_voice_stage_leases_join_the_voice_trace_and_bad_values_are_ignored(recorder):
    from rex.runtime.flight_recorder import record_warm_lease, voice_interaction_trace

    with voice_interaction_trace():
        record_warm_lease("resident", waited=False, duration_ms=1.5)
        record_warm_lease("private-model-name", waited=False)
        record_warm_lease("loaded", waited="yes")  # type: ignore[arg-type]
        record_warm_lease("loaded", waited=True, duration_ms=float("nan"))
    trace = _only_trace(recorder)
    assert _leases(trace) == [("resident", "none"), ("loaded", "waited")]
    assert [event.duration_ms for event in trace.events] == [1.5, None]


@pytest.mark.unit
def test_a_broken_recorder_never_changes_engine_admission(recorder, monkeypatch):
    manager = _warm_manager()

    def explode(*_args, **_kwargs):
        raise RuntimeError("recorder bug")

    monkeypatch.setattr("rex.runtime.flight_recorder.record_warm_lease", explode)
    with manager.acquire("stt:private-model-name") as value:
        assert value is not None
    assert manager.resident_state("stt:private-model-name") == "ready"
    install_flight_recorder(None)
    with manager.acquire("stt:private-model-name"):
        pass


@pytest.mark.unit
def test_an_interrupt_while_recording_never_strands_a_lease(recorder, monkeypatch):
    manager = _warm_manager()
    name = "stt:private-model-name"

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("rex.runtime.flight_recorder.record_warm_lease", interrupt)
    for _ in range(2):  # A cold load, then a resident reuse.
        with pytest.raises(KeyboardInterrupt):
            manager.acquire(name)
        assert manager.resident_state(name) == "ready"
        assert manager.status(name).active_leases == 0
    with pytest.raises(KeyboardInterrupt):
        manager.try_acquire_resident(name)
    assert manager.resident_state(name) == "ready"
    assert manager.status(name).active_leases == 0


@pytest.mark.unit
def test_bounds_keep_the_failing_event_and_expire_old_traces():
    now = [0]
    small = FlightRecorder(
        max_traces=2,
        max_events_per_trace=4,
        retention_seconds=60,
        clock=lambda: now[0],
    )
    install_flight_recorder(small)
    try:

        def many(events):
            for _ in range(10):
                events.emit(EventKind.CONTEXT_PROGRESS, {"stage": "built"})
            events.emit(EventKind.MODEL_PROGRESS, {"status": "started"})
            raise ValueError(SECRET_MESSAGE)

        with pytest.raises(ValueError):
            TurnEngine(clock=lambda: now[0]).execute(_context(source="cli"), many)
        trace = small.traces()[-1]
        assert trace.truncated is True
        assert len(trace.events) == 4
        assert trace.events[-1].name == "failed"
        assert explain_trace(trace)["failing_stage"] == "model"
        assert explain_trace(trace)["complete_timeline"] is False

        for _ in range(3):
            TurnEngine(clock=lambda: now[0]).execute(_context(source="cli"), lambda events: None)
        assert len(small.traces()) == 2

        now[0] += 61 * 1_000_000_000
        assert small.traces() == ()
    finally:
        install_flight_recorder(None)


@pytest.mark.unit
def test_concurrent_turns_get_separate_traces(recorder):
    async def both():
        engine = TurnEngine()
        gate = asyncio.Event()

        async def slow(events):
            events.emit(EventKind.MODEL_PROGRESS, {"stage": "provider_call"})
            await gate.wait()
            raise ConnectionError(SECRET_MESSAGE)

        async def fast(events):
            events.emit(EventKind.CONTEXT_PROGRESS, {"stage": "built"})
            gate.set()
            return "ok"

        first = asyncio.create_task(
            engine.execute_async(_context(user_id="user-a", source="mobile"), slow)
        )
        await asyncio.sleep(0)
        second = await engine.execute_async(_context(user_id="user-b", source="cli"), fast)
        with pytest.raises(ConnectionError):
            await first
        return second

    assert asyncio.run(both()) == "ok"
    traces = recorder.traces()
    assert sorted(trace.outcome for trace in traces) == ["completed", "failed"]
    assert len({trace.trace_id for trace in traces}) == 2
    failed = [trace for trace in traces if trace.outcome == "failed"][0]
    assert failed.source == "mobile"
    assert all(event.name != "context_progress" for event in failed.events)
    exported = json.dumps(recorder.export())
    assert "user-a" not in exported and "user-b" not in exported


@pytest.mark.unit
def test_without_a_recorder_turns_and_voice_run_unchanged():
    previous = current_flight_recorder()
    install_flight_recorder(None)
    try:
        assert TurnEngine().execute(_context(source="cli"), lambda events: 7) == 7
        assistant = _TurnAssistant()
        asyncio.run(_voice_loop(assistant).run(max_interactions=1))
    finally:
        install_flight_recorder(previous)
