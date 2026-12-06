"""Canonical simulated voice turn (owner voice/resource admission, Step C).

A known 16 kHz synthetic WAV enters the real ``VoiceLoop``, is routed
through the real ``RoutedDesktopSTT``/``SpeechRouter`` policy (Local Only),
answered by a genuinely constructed ``Assistant`` on its TurnEngine path,
and the verified reply is synthesized through ``SpeechRouter.synthesize``.

Evidence class: the pipeline, identity, policy, timer tools, persistence and
TurnEngine events are real copied code (local_automated). The speech engines
and the reasoning model are deterministic fixtures at their provider
boundaries (deterministic_mock). Real XTTS synthesis, independent Whisper
transcription of that output, microphone capture, wake word and speaker
playback are not exercised here and remain separate gates.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import socket
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from rex.assistant import Assistant
from rex.config import AppConfig
from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE
from rex.llm_client import _STRATEGIES, register_strategy
from rex.runtime.events import TERMINAL_EVENT_KINDS, EventKind
from rex.speech.contracts import SpeechProviderResponseError
from rex.speech.desktop_adapter import RoutedDesktopSTT
from rex.speech.policy import SpeechPolicy, SpeechPolicyMode
from rex.speech.router import SpeechRouter
from rex.timekeeping.runtime import set_timekeeping_service, shutdown_timekeeping_runtime
from rex.timekeeping.service import TimekeepingService
from rex.timekeeping.tools import timekeeping_read
from rex.voice.audio_utils import _to_wav_buffer
from rex.voice_loop import VoiceLoop

SAMPLE_RATE = 16000
OWNER = "voicesim"
OTHER = "voicesimother"
MODEL_PROVIDER = "rex_voice_sim"
ARITHMETIC = "what is 17 times 19"
ARITHMETIC_ANSWER = "17 multiplied by 19 is 323."
WRONG_ANSWER = "17 multiplied by 19 is 333."
AMBIGUOUS_CANCEL = "cancel the timer"
EXPLICIT_CANCEL = "cancel the tea timer"
CLARIFICATION = "Which timer do you mean: pasta or tea?"


# ---------------------------------------------------------------------------
# Deterministic fixtures at the provider boundaries
# ---------------------------------------------------------------------------


class _FixtureModel:
    """Deterministic local reasoning fixture registered as an explicit provider."""

    name = MODEL_PROVIDER
    calls: list[str] = []
    wrong = False

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name

    def _answer(self, prompt: str, messages: list[dict[str, Any]] | None) -> str:
        user_text = ""
        for message in reversed(messages or []):
            if message.get("role") == "user":
                user_text = str(message.get("content", ""))
                break
        user_text = user_text or prompt
        type(self).calls.append(user_text)
        if "17 times 19" in user_text.lower():
            return WRONG_ANSWER if type(self).wrong else ARITHMETIC_ANSWER
        return "I can only answer the simulated arithmetic question."

    def generate(self, prompt: str, _config: Any, *, messages=None, **_kwargs: Any) -> str:
        return self._answer(prompt, messages)

    def stream(self, prompt: str, _config: Any, *, messages=None, **_kwargs: Any):
        yield self._answer(prompt, messages)


def _utterance(seed: int, seconds: float = 1.2) -> Any:
    """A deterministic, non-silent multi-tone signal standing in for speech."""
    t = np.arange(int(SAMPLE_RATE * seconds), dtype=np.float32) / SAMPLE_RATE
    base = 180.0 + 37.0 * seed
    signal = 0.12 * np.sin(2 * np.pi * base * t) + 0.06 * np.sin(2 * np.pi * 2.7 * base * t)
    return signal.astype(np.float32)


def _write_wav(path: Path, samples: Any) -> None:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(pcm.tobytes())


def _read_wav(path: Path) -> Any:
    with wave.open(str(path), "rb") as handle:
        assert handle.getframerate() == SAMPLE_RATE
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        frames = handle.readframes(handle.getnframes())
    return (np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32767.0).astype(np.float32)


def _digest(audio: Any) -> str:
    return hashlib.sha256(_to_wav_buffer(audio, SAMPLE_RATE)).hexdigest()


class _FixtureSTT:
    """Local fixture recognizer: knows only the exact synthetic recordings."""

    provider_id = "fixture-stt"
    is_local = True

    def __init__(self, phrasebook: dict[str, str]) -> None:
        self._phrasebook = phrasebook
        self.calls = 0

    def availability(self) -> tuple[bool, str]:
        return True, "ok"

    def decode(self, path: str) -> bytes:
        return Path(path).read_bytes()

    def transcribe(self, audio: bytes) -> str:
        self.calls += 1
        text = self._phrasebook.get(hashlib.sha256(audio).hexdigest())
        if text is None:
            raise SpeechProviderResponseError("Unrecognized synthetic recording.")
        return text


class _CloudSTT:
    provider_id = "fixture-cloud-stt"
    is_local = False

    def availability(self) -> tuple[bool, str]:
        return True, "ok"

    def decode(self, path: str) -> bytes:  # pragma: no cover - must never run
        raise AssertionError("Local Only must not reach a cloud recognizer")

    def transcribe(self, audio: bytes) -> str:  # pragma: no cover - must never run
        raise AssertionError("Local Only must not reach a cloud recognizer")


class _FixtureTTS:
    """Local fixture synthesizer returning a valid, non-silent 16 kHz WAV."""

    provider_id = "fixture-tts"
    is_local = True

    def __init__(self) -> None:
        self.texts: list[str] = []

    def availability(self) -> tuple[bool, str]:
        return True, "ok"

    def mime_type(self) -> str:
        return "audio/wav"

    def list_voice_ids(self) -> list[str]:
        return ["fixture"]

    def resolve_voice(self, requested: str | None) -> str:
        return "fixture"

    def synthesize(self, text: str, voice_id: str) -> bytes:
        self.texts.append(text)
        seconds = max(0.25, 0.04 * len(text))
        buffer = io.BytesIO()
        samples = _utterance(len(text) % 7, seconds)
        pcm = (samples * 32767).astype("<i2")
        with wave.open(buffer, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SAMPLE_RATE)
            handle.writeframes(pcm.tobytes())
        return buffer.getvalue()


class _ScriptedWake:
    def __init__(self, count: int) -> None:
        self._count = count

    async def listen(self, source):
        for _ in range(self._count):
            yield await source()

    def stop(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Refuse every outbound connection so the simulation is provably local.

    Only listeners created inside this test process are reachable; Windows
    asyncio needs one for its loopback self-pipe. Any other address,
    including a live local service such as a model server, is refused.
    """
    attempts: list[object] = []
    in_process: set[object] = set()
    real_listen = socket.socket.listen
    real_connect = socket.socket.connect

    def listen(self, *args, **kwargs):  # noqa: ANN001
        result = real_listen(self, *args, **kwargs)
        in_process.add(self.getsockname()[:2])
        return result

    def connect(self, address, *args, **kwargs):  # noqa: ANN001
        if tuple(address)[:2] in in_process:
            return real_connect(self, address, *args, **kwargs)
        attempts.append(address)
        raise OSError("network disabled for the simulated voice turn")

    def connect_ex(self, address, *args, **kwargs):  # noqa: ANN001
        attempts.append(address)
        raise OSError("network disabled for the simulated voice turn")

    def create_connection(address, *args, **kwargs):  # noqa: ANN001
        attempts.append(address)
        raise OSError("network disabled for the simulated voice turn")

    monkeypatch.setattr(socket.socket, "listen", listen)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    return attempts


@pytest.fixture
def fixture_model():
    previous = _STRATEGIES.get(MODEL_PROVIDER)
    _FixtureModel.calls = []
    _FixtureModel.wrong = False
    register_strategy(MODEL_PROVIDER, _FixtureModel)
    yield _FixtureModel
    if previous is None:
        _STRATEGIES.pop(MODEL_PROVIDER, None)
    else:
        _STRATEGIES[MODEL_PROVIDER] = previous


@pytest.fixture
def timers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    service = TimekeepingService(tmp_path / "timekeeping.json")
    set_timekeeping_service(service)
    monkeypatch.setattr("rex.timekeeping.tools.resolve_user_timezone", lambda _owner: "UTC")
    yield service
    shutdown_timekeeping_runtime()
    set_timekeeping_service(None)


@pytest.fixture
def assistant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture_model, timers, offline):
    # Short-lived follow-up references are process-wide; start each turn clean.
    monkeypatch.setattr("rex.context.active._DEFAULT_STORE", None)
    config = AppConfig(
        llm_provider=MODEL_PROVIDER,
        llm_model="rex-voice-sim",
        persist_history=False,
        transcripts_dir=tmp_path / "transcripts",
    )
    instance = Assistant(settings_obj=config, user_id=OWNER)
    events: list[Any] = []
    instance._turn_event_observer = events.append
    instance._sim_events = events  # type: ignore[attr-defined]
    return instance


def _speech(phrasebook: dict[str, str]) -> tuple[SpeechRouter, _FixtureSTT, _FixtureTTS]:
    stt = _FixtureSTT(phrasebook)
    tts = _FixtureTTS()
    router = SpeechRouter(
        stt_providers={"fixture-stt": stt, "fixture-cloud-stt": _CloudSTT()},
        tts_providers={"fixture-tts": tts},
        policy=SpeechPolicy(
            mode=SpeechPolicyMode.LOCAL_ONLY,
            allow_cloud=False,
            stt_provider="fixture-stt",
            tts_provider="fixture-tts",
        ),
    )
    return router, stt, tts


def _run_loop(
    assistant: Assistant,
    router: SpeechRouter,
    recordings: list[Any],
    wakes: int,
    *,
    recognize_speaker=None,
    before_capture=None,
):
    queue = list(recordings)
    spoken: list[tuple[str, Any]] = []

    class _UnusedNative:
        def is_loaded(self) -> bool:
            return True

        async def transcribe(self, audio, sample_rate):  # pragma: no cover
            raise AssertionError("policy resolved the fixture recognizer")

    routed = RoutedDesktopSTT(router, native_stt=_UnusedNative())

    async def detection_source():
        return np.zeros(160, dtype=np.float32)

    async def record_phrase():
        if before_capture is not None:
            before_capture(len(queue))
        return queue.pop(0)

    async def transcribe(audio):
        return await routed.transcribe(audio, SAMPLE_RATE)

    async def speak(text: str) -> None:
        spoken.append((text, await asyncio.to_thread(router.synthesize, text)))

    loop = VoiceLoop(
        assistant,
        wake_listener=_ScriptedWake(wakes),
        detection_source=detection_source,
        record_phrase=record_phrase,
        transcribe=transcribe,
        speak=speak,
        speak_timer_review=speak,
        recognize_speaker=recognize_speaker,
        post_interaction_cooldown=0.0,
        post_wake_preroll_seconds=0.0,
    )
    asyncio.run(loop.run(max_interactions=wakes))
    return spoken, queue


def _turns(events: list[Any]) -> dict[str, list[Any]]:
    turns: dict[str, list[Any]] = {}
    for event in events:
        turns.setdefault(event.turn_id, []).append(event)
    return turns


def _assert_one_owner_terminal_per_turn(events: list[Any], expected_turns: int) -> None:
    turns = _turns(events)
    assert len(turns) == expected_turns
    for turn_events in turns.values():
        assert turn_events[0].kind is EventKind.TURN_STARTED
        assert [event.kind in TERMINAL_EVENT_KINDS for event in turn_events].count(True) == 1
        assert turn_events[-1].kind in TERMINAL_EVENT_KINDS
        assert {event.user_id for event in turn_events} == {OWNER}


def _assert_valid_waveform(audio: bytes) -> None:
    with wave.open(io.BytesIO(audio), "rb") as handle:
        assert handle.getframerate() == SAMPLE_RATE
        assert handle.getnchannels() == 1
        frames = handle.readframes(handle.getnframes())
    samples = np.frombuffer(frames, dtype="<i2")
    assert samples.size > 0 and int(np.abs(samples).max()) > 0


def _assert_content_free_logs(records: list[logging.LogRecord], *private: str) -> None:
    for record in records:
        rendered = f"{record.getMessage()} {record.__dict__!r}"
        for text in private:
            assert text not in rendered, f"{record.name} logged private turn content"


def _timer_states(timers: TimekeepingService) -> dict[str, str]:
    return {
        record.timer_id: record.status
        for owner in (OWNER, OTHER)
        for record in timers.list_timers(owner, include_inactive=True)
    }


def _silence() -> Any:
    return np.zeros(SAMPLE_RATE // 2, dtype=np.float32)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def test_arithmetic_voice_turn_runs_the_canonical_pipeline(
    tmp_path: Path, assistant, offline, caplog: pytest.LogCaptureFixture
) -> None:
    recording = tmp_path / "arithmetic-input.wav"
    _write_wav(recording, _utterance(1))
    audio = _read_wav(recording)
    router, stt, tts = _speech({_digest(audio): ARITHMETIC})

    with caplog.at_level(logging.DEBUG):
        spoken, remaining = _run_loop(assistant, router, [audio], wakes=1)

    assert remaining == []
    assert stt.calls == 1
    assert len(_FixtureModel.calls) == 1 and ARITHMETIC in _FixtureModel.calls[0].lower()
    assert [text for text, _ in spoken] == [ARITHMETIC_ANSWER]
    assert tts.texts == [ARITHMETIC_ANSWER]
    synthesis = spoken[0][1]
    assert synthesis.provider_id == "fixture-tts"
    _assert_valid_waveform(synthesis.audio)
    _assert_one_owner_terminal_per_turn(assistant._sim_events, expected_turns=1)
    assert assistant._sim_events[-1].kind is EventKind.COMPLETED
    assert offline == []
    _assert_content_free_logs(caplog.records, ARITHMETIC, ARITHMETIC_ANSWER)


def test_wrong_arithmetic_from_the_model_is_not_spoken(assistant, offline) -> None:
    _FixtureModel.wrong = True
    audio = _utterance(1)
    router, _stt, tts = _speech({_digest(audio): ARITHMETIC})

    spoken, _ = _run_loop(assistant, router, [audio], wakes=1)

    assert [text for text, _ in spoken] == [UNSUPPORTED_FACTUAL_RESPONSE]
    assert WRONG_ANSWER not in tts.texts
    _assert_one_owner_terminal_per_turn(assistant._sim_events, expected_turns=1)
    assert offline == []


def test_ambiguous_timer_asks_first_then_one_explicit_cancel_is_verified(
    assistant, timers, offline, caplog: pytest.LogCaptureFixture
) -> None:
    pasta = timers.create_timer(OWNER, 600, name="pasta", unique_name=True)
    tea = timers.create_timer(OWNER, 900, name="tea", unique_name=True)
    other_tea = timers.create_timer(OTHER, 900, name="tea", unique_name=True)
    ambiguous, silence, explicit = _utterance(2), _silence(), _utterance(3)
    router, stt, _tts = _speech(
        {
            _digest(ambiguous): AMBIGUOUS_CANCEL,
            _digest(silence): "",
            _digest(explicit): EXPLICIT_CANCEL,
        }
    )

    with caplog.at_level(logging.DEBUG):
        spoken, remaining = _run_loop(assistant, router, [ambiguous, silence, explicit], wakes=2)

    assert remaining == []
    assert stt.calls == 3
    # The question names only this owner's matching timers and needs no model.
    assert spoken[0][0] == CLARIFICATION
    assert [call.lower() for call in _FixtureModel.calls] == [EXPLICIT_CANCEL]
    assert len(spoken) == 2
    _assert_valid_waveform(spoken[1][1].audio)
    assert _timer_states(timers) == {
        pasta.timer_id: "active",
        tea.timer_id: "canceled",
        other_tea.timer_id: "active",
    }
    _assert_one_owner_terminal_per_turn(assistant._sim_events, expected_turns=2)
    assert offline == []
    _assert_content_free_logs(caplog.records, AMBIGUOUS_CANCEL, EXPLICIT_CANCEL, CLARIFICATION)


def test_ambiguous_timer_leaves_every_timer_unchanged(assistant, timers, offline) -> None:
    pasta = timers.create_timer(OWNER, 600, name="pasta", unique_name=True)
    tea = timers.create_timer(OWNER, 900, name="tea", unique_name=True)
    ambiguous, silence = _utterance(2), _silence()
    router, _stt, _tts = _speech({_digest(ambiguous): AMBIGUOUS_CANCEL, _digest(silence): ""})

    spoken, _ = _run_loop(assistant, router, [ambiguous, silence], wakes=1)

    assert [text for text, _ in spoken] == [CLARIFICATION]
    assert _timer_states(timers) == {pasta.timer_id: "active", tea.timer_id: "active"}
    _assert_one_owner_terminal_per_turn(assistant._sim_events, expected_turns=1)
    assert offline == []


def test_cancel_the_timer_after_a_cancel_acts_on_the_one_remaining_timer(
    assistant, timers, offline
) -> None:
    pasta = timers.create_timer(OWNER, 600, name="pasta", unique_name=True)
    tea = timers.create_timer(OWNER, 900, name="tea", unique_name=True)
    explicit, generic = _utterance(3), _utterance(2)
    router, _stt, _tts = _speech(
        {_digest(explicit): EXPLICIT_CANCEL, _digest(generic): AMBIGUOUS_CANCEL}
    )

    spoken, remaining = _run_loop(assistant, router, [explicit, generic], wakes=2)

    # The finished tea reference must not capture the second request, and the
    # article in "the timer" names no timer, so the only running one is chosen.
    assert remaining == []
    assert len(spoken) == 2 and CLARIFICATION not in [text for text, _ in spoken]
    assert _timer_states(timers) == {pasta.timer_id: "canceled", tea.timer_id: "canceled"}
    _assert_one_owner_terminal_per_turn(assistant._sim_events, expected_turns=2)
    assert offline == []


def test_explicit_timer_beats_recent_reference(assistant, timers, offline) -> None:
    pasta = timers.create_timer(OWNER, 600, name="pasta", unique_name=True)
    tea = timers.create_timer(OWNER, 900, name="tea", unique_name=True)
    query, cancel = _utterance(2), _utterance(3)
    router, _stt, _tts = _speech(
        {
            _digest(query): "how much time is left on the pasta timer",
            _digest(cancel): EXPLICIT_CANCEL,
        }
    )

    _run_loop(assistant, router, [query, cancel], wakes=2)

    assert _timer_states(timers) == {pasta.timer_id: "active", tea.timer_id: "canceled"}
    assert offline == []


def test_a_timer_that_fires_does_not_capture_a_new_timer_command(
    assistant, timers, offline
) -> None:
    from rex.context.active import get_active_context_store

    pasta = timers.create_timer(OWNER, 600, name="pasta", unique_name=True)
    tea = timers.create_timer(OWNER, 900, name="tea", unique_name=True)
    followup = _utterance(4)
    router, _stt, _tts = _speech({_digest(followup): AMBIGUOUS_CANCEL})
    store = get_active_context_store()
    timekeeping_read(action="query_timer", reference="pasta", _user_id=OWNER)
    reference = store.get(OWNER, "timekeeping", pasta.timer_id)
    assert reference is not None and reference.payload["status"] == "active"
    assert len(timers.claim_due_events(datetime.now(UTC) + timedelta(seconds=700))) == 1

    _run_loop(assistant, router, [followup], wakes=1)
    assert _timer_states(timers) == {pasta.timer_id: "fired", tea.timer_id: "canceled"}
    assert offline == []


@pytest.mark.parametrize(
    "case", ["confirmed", "other_speaker", "owner_reselected", "no_confirmation", "replacement"]
)
def test_spoken_timer_choice_needs_owner_confirmation_and_original_target(
    assistant, timers, offline, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setattr("rex.voice_loop.settings", SimpleNamespace(voice_corrections_enabled=True))
    snapshot = (OWNER, "synthetic-owner-visit")
    monkeypatch.setattr("rex.voice.loop.get_desktop_owner_snapshot", lambda: snapshot)
    monkeypatch.setattr(
        "rex.timekeeping.voice_selection.get_desktop_owner_snapshot", lambda: snapshot
    )
    pasta = timers.create_timer(OWNER, 600, name="pasta", unique_name=True)
    tea = timers.create_timer(OWNER, 900, name="tea", unique_name=True)
    other = timers.create_timer(OTHER, 900, name="tea", unique_name=True)
    initial, choice, confirm = (_utterance(seed) for seed in (2, 3, 4))
    router, _stt, _tts = _speech(
        {
            _digest(initial): AMBIGUOUS_CANCEL,
            _digest(choice): "the tea one",
            _digest(confirm): "cancel" if case == "no_confirmation" else "confirm",
        }
    )
    replacement = None

    def before_capture(remaining: int) -> None:
        nonlocal replacement, snapshot
        if remaining == 1 and case == "replacement":
            timers.cancel_timer(tea.timer_id, OWNER)
            replacement = timers.create_timer(OWNER, 900, name="tea", unique_name=True)
        if remaining == 1 and case == "owner_reselected":
            snapshot = (OWNER, "another-owner-visit")

    spoken, _remaining = _run_loop(
        assistant,
        router,
        [initial, choice, confirm],
        wakes=1,
        recognize_speaker=lambda audio: (
            OTHER if case == "other_speaker" and audio is choice else OWNER
        ),
        before_capture=before_capture,
    )

    assert spoken[0][0] == CLARIFICATION
    if case != "other_speaker":
        assert spoken[1][0].startswith("Timer request: cancel the tea timer.")
    states = _timer_states(timers)
    assert states[pasta.timer_id] == states[other.timer_id] == "active"
    assert states[tea.timer_id] == (
        "canceled" if case in {"confirmed", "replacement"} else "active"
    )
    if case == "replacement":
        assert replacement is not None and states[replacement.timer_id] == "active"
        assert spoken[-1][0] == "That timer choice is no longer available. Please ask again."
    _assert_one_owner_terminal_per_turn(
        assistant._sim_events, expected_turns=2 if case in {"confirmed", "replacement"} else 1
    )
    assert offline == []


def test_unrecognized_recording_never_starts_a_turn(assistant, offline) -> None:
    router, stt, tts = _speech({})

    spoken, remaining = _run_loop(assistant, router, [_utterance(5)], wakes=1)

    assert remaining == []
    assert stt.calls == 1
    assert spoken == [] and tts.texts == []
    assert assistant._sim_events == []
    assert _FixtureModel.calls == []
    assert offline == []


def test_local_only_refuses_cloud_when_the_local_recognizer_is_unavailable(
    assistant, offline
) -> None:
    audio = _utterance(1)
    router, stt, tts = _speech({_digest(audio): ARITHMETIC})
    stt.availability = lambda: (False, "local model missing")  # type: ignore[method-assign]

    spoken, _ = _run_loop(assistant, router, [audio], wakes=1)

    # _CloudSTT raises if reached; nothing is transcribed, answered or spoken.
    assert stt.calls == 0
    assert spoken == [] and tts.texts == []
    assert assistant._sim_events == []
    assert offline == []
