"""The streaming profile is optional, local and subject to normal cancellation."""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rex.assistant_errors import AudioDeviceError
from rex.config import build_app_config
from rex.voice import tts, xtts_stream


@pytest.mark.parametrize("value", [False, None, 1, "false", "true", True])
def test_profile_requires_boolean_opt_in(value):
    cfg = build_app_config({"models": {"voice_local_streaming": value}})
    assert cfg.voice_local_streaming is (value is True)


@pytest.fixture
def voice(monkeypatch):
    settings = SimpleNamespace(
        voice_local_streaming=True,
        tts_provider="xtts",
        audio_output_device=7,
        tts_voice="selected",
        tts_speed=1.0,
    )
    monkeypatch.setattr(tts._vl(), "settings", settings)
    monkeypatch.setattr(tts.TextToSpeech, "_initialize_xtts", lambda _: True)
    monkeypatch.setattr(tts, "_require_sounddevice", lambda: object())
    instance = tts.TextToSpeech(language="en")
    instance._tts = object()
    return instance


@pytest.mark.parametrize(
    "text,exact,spoken",
    [
        ("Twelve.", False, "The answer is Twelve."),
        ("12", False, "The answer is 12."),
        ("12.", True, "12."),
        ("7 + 5 = 12.", False, "7 plus 5 equals 12."),
        ("7 + 5 = 12.", True, "7 + 5 = 12."),
        ("5 - 7 = -2.", False, "5 minus 7 equals negative 2."),
        ("6 / 2 = 3.", False, "6 divided by 2 equals 3."),
        ("3 * 4 = 12.", False, "3 times 4 equals 12."),
        ("Version 7 + 5 = 12.", False, "Version 7 + 5 = 12."),
        ("12.2", False, "12.2."),
        ("The lamp is on.", False, "The lamp is on."),
    ],
)
def test_render_only_after_final_text(voice, monkeypatch, text, exact, spoken):
    rendered = []
    main = threading.get_ident()

    def play(engine, phrase, **kwargs):
        assert threading.get_ident() != main
        assert engine is voice._tts
        assert kwargs["device"] == 7
        assert kwargs["speaker"] == "selected"
        assert kwargs["speaker_wav"] == "explicit.wav"
        rendered.append(phrase)
        return 0.1

    monkeypatch.setattr(xtts_stream, "play_xtts_stream", play)
    metrics = asyncio.run(voice.speak(text, speaker_wav="explicit.wav", require_exact_audio=exact))
    assert rendered == [spoken]
    assert metrics["path_used"] == "xtts_stream"
    assert metrics["speech_start_delay_s"] >= 0.1
    assert not voice.is_speaking()


@pytest.mark.asyncio
async def test_no_duplicate_after_stream_failure(voice, monkeypatch):
    monkeypatch.setattr(
        voice, "_resolve_active_provider_chain", lambda: [("xtts", None), ("edge", None)]
    )
    fallback = AsyncMock()
    monkeypatch.setattr(voice, "_speak_edge", fallback)

    def fail(*args, **kwargs):
        raise RuntimeError("private failure")

    monkeypatch.setattr(xtts_stream, "play_xtts_stream", fail)
    with pytest.raises(AudioDeviceError, match="Local XTTS streaming failed"):
        await voice.speak("Test.")
    fallback.assert_not_awaited()
    assert not voice.is_speaking()


@pytest.mark.asyncio
async def test_stream_cancellation_holds_warm_lease(voice, monkeypatch):
    entered, exited = threading.Event(), threading.Event()

    @contextmanager
    def acquire(name):
        assert name == "tts"
        try:
            yield engine
        finally:
            exited.set()

    engine = voice._tts
    voice._tts = None
    voice._warm_manager = SimpleNamespace(acquire=acquire, peek=lambda _: engine)
    voice._warm_component_name = "tts"

    def hold(item, text, *, cancelled, **kwargs):
        assert item is engine
        entered.set()
        for _ in range(200):
            if cancelled():
                return 0.1
            threading.Event().wait(0.01)
        raise AssertionError("Worker never observed cancellation")

    monkeypatch.setattr(xtts_stream, "play_xtts_stream", hold)
    task = asyncio.create_task(voice.speak("A test."))
    for _ in range(100):
        if entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered.is_set() and not exited.is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert exited.is_set() and not voice.is_speaking()


@pytest.mark.asyncio
async def test_existing_smart_speaker_path(voice, monkeypatch):
    monkeypatch.setattr(tts._vl().settings, "tts_output_device", "room", raising=False)
    routed = tts.TextToSpeech(language="en")
    old = AsyncMock(return_value={"path_used": "xtts"})
    monkeypatch.setattr(routed, "_speak_xtts", old)
    await routed.speak("Test.")
    old.assert_awaited_once()


@pytest.mark.asyncio
async def test_stalled_stream_does_not_block_cancellation(voice, monkeypatch):
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    def stall(*args, **kwargs):
        entered.set()
        release.wait(4)
        exited.set()
        raise AudioDeviceError("device aborted")

    monkeypatch.setattr(xtts_stream, "play_xtts_stream", stall)
    task = asyncio.create_task(voice.speak("Test."))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1.5)
        assert task in done and task.cancelled() and not exited.is_set()
    finally:
        release.set()
        assert await asyncio.to_thread(exited.wait, 2)


def test_offline_cache_does_not_download_or_accept_terms(monkeypatch, tmp_path):
    import sys
    from unittest.mock import Mock

    monkeypatch.setitem(
        sys.modules, "trainer.io", SimpleNamespace(get_user_data_dir=lambda _: tmp_path)
    )
    root = tmp_path / "tts_models--multilingual--multi-dataset--xtts_v2"
    root.mkdir()
    factory = Mock()
    for name in ("model.pth", "config.json", "vocab.json", "speakers_xtts.pth"):
        (root / name).touch()
    with pytest.raises(AudioDeviceError):
        xtts_stream.load_cached_xtts(factory)
    factory.assert_not_called()
    (root / "tos_agreed.txt").write_text("synthetic test fixture")
    assert xtts_stream.load_cached_xtts(factory) is factory.return_value
    factory.assert_called_once_with(
        model_path=str(root / "model.pth"),
        config_path=str(root / "config.json"),
        progress_bar=False,
    )


def test_transcripts_respect_session_opt_out(tmp_path):
    from rex.assistant import Assistant

    assistant = object.__new__(Assistant)
    assistant._settings = SimpleNamespace(transcripts_enabled=False)
    assistant._transcripts_dir = tmp_path / "transcripts"
    assistant._log_turn("sample question", "sample answer", user_id="voiceqa")
    assert not assistant._transcripts_dir.exists()
    assistant._settings.transcripts_enabled = True
    assistant._log_turn("sample question", "sample answer", user_id="voiceqa")
    (entry,) = (assistant._transcripts_dir / "voiceqa").glob("*.txt")
    assert "sample answer" in entry.read_text(encoding="utf-8")


def test_english_wake_hint_respects_custom_prompts_and_opt_in(monkeypatch):
    from rex.voice import stt

    cfg = SimpleNamespace(
        voice_local_streaming=True, wakeword_backend="openwakeword", wakeword_keyword="hey jarvis"
    )
    monkeypatch.setattr(stt._vl(), "settings", cfg)
    monkeypatch.setattr(stt._vl(), "_lazy_import_whisper", lambda: object())
    monkeypatch.setattr(stt.SpeechToText, "_load_model", lambda self: None)

    def prompt(language="en"):
        return stt.SpeechToText("base", "cpu", language)._initial_prompt

    assert prompt() == "Hey Jarvis. " + stt._DEFAULT_STT_INITIAL_PROMPT
    cfg.wakeword_keyword = "Hey Jarvis"
    assert prompt() == "Hey Jarvis. " + stt._DEFAULT_STT_INITIAL_PROMPT
    assert prompt("es") == ""
    cfg.whisper_initial_prompt = "Keep this."
    assert prompt() == "Keep this."
    cfg.whisper_initial_prompt = None
    cfg.wakeword_keyword = "hey rex"
    assert prompt() == stt._DEFAULT_STT_INITIAL_PROMPT
    cfg.wakeword_keyword = "hey jarvis"
    cfg.voice_local_streaming = False
    assert prompt() == stt._DEFAULT_STT_INITIAL_PROMPT


@pytest.mark.parametrize("invalid", [True, 0, -1, "120", 1.5])
def test_invalid_spoken_limit_is_rejected(invalid):
    from rex.config import ConfigurationError

    with pytest.raises(ConfigurationError, match="tts_max_spoken_chars"):
        build_app_config({"models": {"tts_max_spoken_chars": invalid}})


@pytest.mark.asyncio
async def test_desktop_reply_visible_even_if_speech_startup_fails(monkeypatch):
    import rex_voice_bridge as bridge

    events = []
    monkeypatch.setattr(bridge, "emit", events.append)
    tts = bridge._DeferredTextToSpeech(lambda: None)
    monkeypatch.setattr(tts._resource, "get", AsyncMock(side_effect=AudioDeviceError("offline")))
    with pytest.raises(AudioDeviceError, match="offline"):
        await tts.prepare_reply("A completed answer.")
    assert [event["type"] for event in events] == ["status", "transcript"]
    assert events[0]["status"] == "preparing_voice"
    assert events[1]["role"] == "rex"
    assert events[1]["text"] == "A completed answer."


@pytest.mark.asyncio
async def test_desktop_bridge_uses_the_active_speech_limit(voice, monkeypatch):
    from rex.intent.router import IntentRouter
    from rex_voice_bridge import _DeferredTextToSpeech

    monkeypatch.setattr("rex_voice_bridge.emit", lambda event: None)
    bridge = _DeferredTextToSpeech(lambda: voice)
    reply = IntentRouter().route("Who made you?").response
    assert await bridge.prepare_reply(reply) == (reply, False, 165)
    assert (await bridge.prepare_reply("Long answer. " * 20))[1]

    for profile in (
        {"voice_local_streaming": True, "tts_max_spoken_chars": 120},
        {"voice_local_streaming": False},
        {"voice_local_streaming": True, "tts_provider": "edge"},
    ):
        settings = build_app_config({"models": profile})
        monkeypatch.setattr(tts._vl(), "settings", settings)
        other = _DeferredTextToSpeech(lambda: tts.TextToSpeech(language="en"))
        short, compacted, limit = await other.prepare_reply(reply)
        assert compacted and "transcript" in short
        assert limit == 120


def test_local_stream_keeps_creator_answer_and_respects_limits(voice, monkeypatch):
    from rex.intent.router import IntentRouter

    reply = IntentRouter().route("Who made you?").response
    assert 120 < len(reply) <= 165
    assert voice._clean_text(reply) == reply
    assert voice._clean_text(reply + " Extra.") == reply

    settings = tts._vl().settings
    monkeypatch.setattr(settings, "tts_max_spoken_chars", 120, raising=False)
    assert voice._clean_text(reply) == reply.split(". ")[0] + "."
    monkeypatch.delattr(settings, "tts_max_spoken_chars")
    voice._local_streaming = False
    assert voice.spoken_limit() == 120
    voice._local_streaming = True
    voice._speech_router = object()
    assert voice.spoken_limit() == 120
    voice._speech_router = None
    voice._provider = "edge"
    assert voice.spoken_limit() == 120


@pytest.mark.parametrize(
    "enabled,language,device,model,prompt,beam",
    [
        (True, "en", "cuda", "base", None, 2),
        (False, "en", "cuda", "base", None, None),
        (True, "en", "cuda", "base", "Custom.", None),
        (True, "es", "cuda", "base", None, None),
        (True, "en", "cpu", "base", None, None),
        (True, "en", "cuda", "small", None, None),
    ],
)
def test_wake_decoding_is_scoped_and_preserves_words(
    monkeypatch, enabled, language, device, model, prompt, beam
):
    from unittest.mock import Mock

    import numpy as np

    from rex.voice import stt

    cfg = SimpleNamespace(
        voice_local_streaming=enabled,
        wakeword_backend="openwakeword",
        wakeword_keyword="hey jarvis",
        whisper_initial_prompt=prompt,
    )
    monkeypatch.setattr(stt._vl(), "settings", cfg)
    monkeypatch.setattr(stt._vl(), "_lazy_import_whisper", lambda: object())
    monkeypatch.setattr(stt.SpeechToText, "_load_model", lambda self: self._load_event.set())
    engine = stt.SpeechToText(model, device, language)
    engine._model = Mock()
    audio = np.full(16000, 0.3, dtype=np.float32)
    original = audio.copy()
    for phrase in ("What's A times three?", "Do not open the door.", "Stop."):
        engine._model.transcribe.return_value = {"text": phrase}
        assert asyncio.run(engine.transcribe(audio, 16000)) == phrase
        options = engine._model.transcribe.call_args.kwargs
        assert options.get("beam_size") == beam
        assert options["condition_on_previous_text"] is False
        if prompt:
            assert options["initial_prompt"] == prompt
    np.testing.assert_array_equal(audio, original)
    if beam:
        engine._model.reset_mock()
        assert asyncio.run(engine.transcribe(np.zeros_like(audio), 16000)) == ""
        engine._model.transcribe.assert_not_called()
