from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from rex.assistant_errors import AudioDeviceError, WakeWordError, WakeWordInferenceError
from rex.voice_loop import VoiceLoop


class _OnceListener:
    async def listen(self, _source):
        yield b"wake"

    def mark_listening_started(self, *, reason: str = "test") -> None:
        return None

    def reset(self, *, reason: str = "test") -> None:
        return None


def _assistant(reply: str = "Hello.") -> MagicMock:
    assistant = MagicMock()
    assistant.generate_reply = AsyncMock(return_value=reply)
    del assistant.stream_reply
    return assistant


def _base_callbacks():
    async def detection_source():
        return b"wake"

    async def transcribe(_audio):
        return "hello rex"

    return detection_source, transcribe


def test_microphone_failure_emits_structured_actionable_diagnostic(caplog) -> None:
    detection_source, transcribe = _base_callbacks()
    diagnostics: list[dict[str, object]] = []

    async def record_phrase():
        raise AudioDeviceError("device busy")

    async def speak(_text: str) -> None:
        return None

    loop = VoiceLoop(
        _assistant(),
        wake_listener=_OnceListener(),
        detection_source=detection_source,
        record_phrase=record_phrase,
        transcribe=transcribe,
        speak=speak,
        diagnostic_callback=diagnostics.append,
        post_interaction_cooldown=0,
    )

    with caplog.at_level(logging.ERROR, logger="rex.voice_loop"):
        asyncio.run(loop.run(max_interactions=1))

    assert diagnostics
    diagnostic = diagnostics[-1]
    assert diagnostic["event"] == "audio_device_error"
    assert diagnostic["code"] == "microphone_unavailable"
    assert diagnostic["device_kind"] == "microphone"
    assert "Voice settings" in str(diagnostic["user_message"])
    assert "permission" in str(diagnostic["user_message"]).lower()
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "audio_device_error"
    )
    assert record.device_kind == "microphone"
    assert record.user_message == diagnostic["user_message"]


def test_speaker_failure_emits_structured_actionable_diagnostic(caplog) -> None:
    detection_source, transcribe = _base_callbacks()
    diagnostics: list[dict[str, object]] = []

    async def record_phrase():
        return b"audio"

    async def speak(_text: str) -> None:
        raise AudioDeviceError("output device busy")

    loop = VoiceLoop(
        _assistant(),
        wake_listener=_OnceListener(),
        detection_source=detection_source,
        record_phrase=record_phrase,
        transcribe=transcribe,
        speak=speak,
        diagnostic_callback=diagnostics.append,
        post_interaction_cooldown=0,
    )

    with caplog.at_level(logging.ERROR, logger="rex.voice_loop"):
        asyncio.run(loop.run(max_interactions=1))

    assert diagnostics
    diagnostic = diagnostics[-1]
    assert diagnostic["event"] == "audio_device_error"
    assert diagnostic["code"] == "speaker_unavailable"
    assert diagnostic["device_kind"] == "speaker"
    assert "Voice settings" in str(diagnostic["user_message"])
    assert "output" in str(diagnostic["user_message"]).lower()
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "audio_device_error"
    )
    assert record.device_kind == "speaker"
    assert record.user_message == diagnostic["user_message"]


def test_voice_bridge_uses_canonical_nested_microphone_selection() -> None:
    import rex_voice_bridge

    settings = SimpleNamespace(
        audio=SimpleNamespace(input_device=14),
        input_device_index=99,
    )

    assert rex_voice_bridge._configured_input_device_index(settings) == 14


def test_voice_bridge_preserves_actionable_audio_diagnostic(monkeypatch) -> None:
    import rex_voice_bridge
    from rex.audio_config import build_audio_device_diagnostic

    events: list[dict[str, object]] = []
    monkeypatch.setattr(rex_voice_bridge, "emit", events.append)

    diagnostic = build_audio_device_diagnostic("microphone", "synthetic-private-driver-detail")
    rex_voice_bridge.emit_audio_diagnostic(diagnostic)

    error_event = next(event for event in events if event.get("type") == "error")
    assert error_event["code"] == "microphone_unavailable"
    assert error_event["device_kind"] == "microphone"
    assert error_event["error"] == diagnostic["user_message"]
    assert "Voice settings" in str(error_event["error"])
    assert "synthetic-private-driver-detail" not in repr(events)


@pytest.mark.parametrize("first_read_succeeds", [False, True])
def test_foreground_wake_readiness_requires_audio_from_the_listener(
    monkeypatch, first_read_succeeds
) -> None:
    import numpy as np

    import rex
    import rex.voice_loop as voice_loop_module
    import rex_voice_bridge as bridge
    from rex.wakeword.listener import WakeWordListener

    events = []
    stop = threading.Event()
    reads = 0
    private_error = "synthetic-private-driver-error"

    def emit(event):
        events.append(event)
        if event.get("code") == "microphone_unavailable":
            stop.set()

    class Microphone:
        async def prime_detection_buffer(self, *, reason):
            raise AudioDeviceError(private_error)

        async def detection_frame(self):
            nonlocal reads
            reads += 1
            await asyncio.sleep(0)
            if first_read_succeeds and reads == 1:
                events.append({"type": "synthetic_frame"})
                return np.zeros(1600, dtype=np.float32)
            raise AudioDeviceError(private_error)

        record_phrase = AsyncMock(side_effect=AssertionError("No wake word was detected"))

    def noop(*_args, **_kwargs):
        pass

    def build_listener(*, event_callback, **_kwargs):
        return WakeWordListener(
            lambda _frame: False, poll_interval=0, event_callback=event_callback
        )

    run_wake_loop = bridge._run_wake_loop

    async def run_with_test_deadline(run, wake_ready):
        # Bound the listener test after Voice imports and bridge initialization.
        await asyncio.wait_for(run_wake_loop(run, wake_ready), 2)

    microphone = Microphone()
    settings = SimpleNamespace()
    monkeypatch.setattr(bridge, "emit", emit)
    monkeypatch.setattr(bridge, "_run_wake_loop", run_with_test_deadline)
    monkeypatch.setattr(bridge, "stop_event", stop)
    monkeypatch.setattr(bridge, "_stdin_watcher", noop)
    monkeypatch.setattr(bridge, "_MICROPHONE_LABEL", None)
    monkeypatch.setattr(bridge, "_move_stream_logging_to_stderr", noop)
    monkeypatch.setattr(bridge, "_install_voice_bridge_log_filter", noop)
    monkeypatch.setattr(bridge._DeferredAssistant, "start_warmup", noop)
    monkeypatch.setattr(bridge._DeferredTextToSpeech, "start_warmup", noop)
    monkeypatch.setattr(rex, "settings", settings)
    monkeypatch.setattr("rex.config.settings", settings)
    monkeypatch.setattr(voice_loop_module, "settings", settings)
    monkeypatch.setattr("rex.config.load_config", lambda **_kwargs: settings)
    monkeypatch.setattr("rex.logging_utils.configure_logging", noop)
    monkeypatch.setattr("rex.services.initialize_services", noop)
    monkeypatch.setattr("rex.plugins.load_plugins", lambda: [])
    monkeypatch.setattr("rex.runtime.foreground.configured_foreground_activity", lambda: None)
    monkeypatch.setattr(voice_loop_module, "AsyncMicrophone", lambda **_kwargs: microphone)
    monkeypatch.setattr(voice_loop_module, "SpeechToText", MagicMock())
    monkeypatch.setattr(voice_loop_module, "WakeAcknowledgement", MagicMock())
    monkeypatch.setattr("rex.wakeword.listener.build_default_detector", build_listener)

    asyncio.run(bridge._run_real_loop())

    error_index = next(
        i for i, event in enumerate(events) if event.get("code") == "microphone_unavailable"
    )
    readiness = [
        i
        for i, event in enumerate(events)
        if event["type"] == "ready" or event.get("state") == "wake_listening"
    ]
    if first_read_succeeds:
        assert len(readiness) == 2
        frame_index = events.index({"type": "synthetic_frame"})
        assert all(frame_index < i < error_index for i in readiness)
    else:
        assert readiness == []
    assert private_error not in repr(events)
    assert not any(event.get("code") == "wake_listener_timeout" for event in events)
    microphone.record_phrase.assert_not_awaited()


@pytest.mark.parametrize("cancel", [False, True])
def test_foreground_wake_loop_closes_when_startup_times_out_or_stops(monkeypatch, cancel) -> None:
    import rex_voice_bridge as bridge

    stop = threading.Event()
    waiting_for_audio = threading.Event()
    events = []
    closed = False

    def watch_stdin(on_stop):
        if cancel and waiting_for_audio.wait(1):
            stop.set()
            on_stop()

    async def read_audio():
        nonlocal closed
        waiting_for_audio.set()
        try:
            await asyncio.Future()
        finally:
            closed = True

    async def run():
        await bridge._run_wake_loop(
            read_audio(), asyncio.Event(), startup_timeout=2 if cancel else 0.01
        )

    monkeypatch.setattr(bridge, "stop_event", stop)
    monkeypatch.setattr(bridge, "emit", events.append)
    monkeypatch.setattr(bridge, "_stdin_watcher", watch_stdin)

    asyncio.run(run())

    assert closed
    if not cancel:
        assert events.pop(0) == {"type": "error", "code": "wake_listener_timeout"}
    assert events == [{"type": "state", "state": "idle"}]


@pytest.mark.parametrize(
    ("error_type", "code"),
    [
        (ImportError, "dependencies_unavailable"),
        (WakeWordError, "wake_model_unavailable"),
        (WakeWordInferenceError, "wake_detector_inference_failed"),
        (RuntimeError, "voice_pipeline_error"),
    ],
)
def test_voice_bridge_startup_error_has_only_fixed_code(monkeypatch, capsys, error_type, code):
    import rex_voice_bridge

    async def fail_to_start():
        raise error_type("synthetic-private-startup-detail")

    monkeypatch.setattr(sys, "argv", ["rex_voice_bridge.py", "--user", "alice"])
    monkeypatch.setattr(rex_voice_bridge, "_run_real_loop", fail_to_start)

    with pytest.raises(SystemExit) as exited:
        rex_voice_bridge.main()

    assert exited.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"type": "error", "code": code}


def test_tts_does_not_hide_speaker_device_failure(monkeypatch) -> None:
    import rex.voice_loop as voice_loop_module
    from rex.voice.tts import TextToSpeech

    monkeypatch.setattr(voice_loop_module.settings, "tts_provider", "windows")
    tts = TextToSpeech(language="en")

    async def fail_output(_text: str, *, request_started_at: float):
        raise AudioDeviceError("speaker init failed")

    monkeypatch.setattr(tts, "_speak_windows", fail_output)

    with pytest.raises(AudioDeviceError, match="speaker init failed"):
        asyncio.run(tts.speak("Hello"))
