from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import rex_loop


def test_voice_loop_cli_defaults_to_hold_to_talk() -> None:
    args = rex_loop._create_parser().parse_args([])
    assert args.mode == "hold-to-talk"


def test_voice_loop_cli_allows_explicit_wake_word_mode() -> None:
    args = rex_loop._create_parser().parse_args(["--mode", "wake-word"])
    assert args.mode == "wake-word"


@pytest.mark.parametrize("enabled", [False, True])
def test_voice_cli_passes_runtime_foreground_to_canonical_loop(monkeypatch, tmp_path, enabled):
    from rex import config_manager, identity
    from rex.runtime.foreground import ForegroundActivity

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1" if enabled else "0")
    monkeypatch.setattr(config_manager, "migrate_legacy_env_to_config", lambda: [])
    monkeypatch.setattr(config_manager, "get_legacy_env_warnings", lambda: [])
    monkeypatch.setattr(identity, "resolve_entrypoint_user_id", lambda *args, **kwargs: "owner")
    monkeypatch.setattr(rex_loop, "configure_logging", lambda: None)
    monkeypatch.setattr(rex_loop, "_select_plugins", lambda enabled: [])
    monkeypatch.setattr(rex_loop, "shutdown_plugins", lambda plugins: None)
    monkeypatch.setattr(rex_loop, "Assistant", lambda **kwargs: object())
    monkeypatch.setattr(rex_loop, "MQTT_AVAILABLE", False)
    monkeypatch.setattr(rex_loop.rex, "settings", rex_loop.rex.settings)
    settings = SimpleNamespace(
        max_memory_items=1,
        sample_rate=16000,
        detection_frame_seconds=1,
        capture_seconds=1,
        whisper_model="fixture",
        whisper_device="cpu",
        whisper_language="en",
    )
    monkeypatch.setattr(rex_loop, "load_runtime_config", lambda **kwargs: settings)
    observer = ForegroundActivity(tmp_path / "background")
    idle = observer.capture_idle()
    assert idle is not None

    def build_loop(assistant, *, foreground=None, **kwargs):
        assert (foreground is not None) is enabled

        async def run():
            assert observer.capture_idle() is not None
            if foreground is not None:
                with foreground.track_workers():
                    assert observer.capture_idle() is None

        return SimpleNamespace(run=run)

    monkeypatch.setattr(rex_loop, "build_voice_loop", build_loop)
    asyncio.run(rex_loop._run(rex_loop._create_parser().parse_args([])))

    assert idle() is not enabled
    assert observer.capture_idle() is not None


def test_manual_activation_listener_does_not_consume_detection_audio() -> None:
    from rex.voice.activation import ManualActivationListener

    trigger_calls = 0
    detection_calls = 0

    def trigger(_prompt: str) -> str:
        nonlocal trigger_calls
        trigger_calls += 1
        return ""

    async def detection_source():
        nonlocal detection_calls
        detection_calls += 1
        raise AssertionError("hold-to-talk mode must not consume wake-detection audio")

    async def first_activation() -> bytes:
        listener = ManualActivationListener(trigger=trigger)
        stream = listener.listen(detection_source)
        return await anext(stream)

    assert asyncio.run(first_activation()) == b""
    assert trigger_calls == 1
    assert detection_calls == 0


def test_manual_activation_listener_ends_cleanly_on_eof() -> None:
    from rex.voice.activation import ManualActivationListener

    def eof(_prompt: str) -> str:
        raise EOFError

    async def no_activation() -> None:
        listener = ManualActivationListener(trigger=eof)
        stream = listener.listen(lambda: pytest.fail("detection source should not run"))
        with pytest.raises(StopAsyncIteration):
            await anext(stream)

    asyncio.run(no_activation())
