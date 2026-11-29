from __future__ import annotations

import asyncio
import subprocess
import sys
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from rex.file_transactions import file_transaction
from rex.runtime.foreground import ForegroundActivity

_CHILD = """
import os
import sys
from pathlib import Path
from rex.runtime.foreground import ForegroundActivity

with ForegroundActivity(Path(sys.argv[1])).enter():
    if sys.argv[2] == 'crash':
        os._exit(0)
    if sys.argv[2] == 'wait':
        print('entered', flush=True)
        input()
"""


def test_completed_foreground_in_another_process_retires_captured_idle(tmp_path):
    activity = ForegroundActivity(tmp_path)
    idle = activity.capture_idle()
    assert idle is not None and idle()

    subprocess.run([sys.executable, "-c", _CHILD, str(tmp_path), "quick"], check=True, timeout=10)

    assert not idle()
    restored = activity.capture_idle()
    assert restored is not None and restored()
    assert not idle()


def test_active_process_remains_visible_until_it_leaves(tmp_path):
    activity = ForegroundActivity(tmp_path)
    with subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(tmp_path), "wait"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None and process.stdout.readline().strip() == "entered"
            assert activity.capture_idle() is None
            with activity.enter():
                process.communicate("done\n", timeout=10)
                assert process.returncode == 0
                assert activity.capture_idle() is None
        finally:
            if process.poll() is None:
                process.kill()
    restored = activity.capture_idle()
    assert restored is not None and restored()


@pytest.mark.parametrize("ending", ["release", "pipe_closed", "killed"])
def test_electron_microphone_requires_confirmed_capture_end(tmp_path, monkeypatch, ending):
    from rex.background.paths import BackgroundPaths

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1")
    activity = ForegroundActivity(BackgroundPaths.from_runtime_root(tmp_path).state_dir)
    idle = activity.capture_idle()
    assert idle is not None
    bridge = [sys.executable, "-m", "bridge.rex_microphone_foreground_bridge"]
    observed = "a1f1fa98-ba37-4997-9c14-8a9765ebac5d"
    separate = "821989a5-545e-4327-945c-3033b7a7ccf9"
    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        subprocess.Popen(
            [*bridge, "--observe", observed],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as process,
    ):
        try:
            assert process.stdout is not None
            assert executor.submit(process.stdout.readline).result(timeout=10).strip() == "ready"
            assert not idle() and activity.capture_idle() is None
            assert subprocess.run([*bridge, "--confirm", observed], timeout=10).returncode == 1
            if ending == "killed":
                process.kill()
            process.communicate("1" if ending == "release" else None, timeout=10)
            assert (process.returncode == 0) is (ending == "release")
        finally:
            if process.poll() is None:
                process.kill()
    assert (activity.capture_idle() is not None) is (ending == "release")
    if ending != "release":
        with activity.enter(completed=lambda: False, observation_id=separate):
            pass
        subprocess.run([*bridge, "--confirm", observed], check=True, timeout=10)
        assert activity.capture_idle() is None
        (remaining,) = tmp_path.rglob("*.observed.lease")
        assert remaining.name.startswith(separate)
        assert activity.confirm_observer_complete(separate)
        assert activity.capture_idle() is not None


def test_exited_process_does_not_strand_a_foreground_lease(tmp_path):
    activity = ForegroundActivity(tmp_path)
    idle = activity.capture_idle()
    assert idle is not None and idle()
    subprocess.run([sys.executable, "-c", _CHILD, str(tmp_path), "crash"], check=True, timeout=10)

    assert not idle()
    assert len(list(tmp_path.rglob("*.lease"))) == 1
    recovered = activity.capture_idle()
    assert recovered is not None and recovered()
    assert not list(tmp_path.rglob("*.lease"))


def test_probe_defers_on_unavailable_state_and_keeps_unrelated_scopes_independent(tmp_path: Path):
    first = ForegroundActivity(tmp_path / "first")
    second = ForegroundActivity(tmp_path / "second")
    idle = first.capture_idle()
    assert idle is not None and idle()
    with second.enter():
        assert idle()
        assert second.capture_idle() is None

    epoch = tmp_path / "first" / "foreground" / "idle"
    with file_transaction(epoch):
        epoch.write_bytes(b"damaged")
    assert not idle()
    assert first.capture_idle() is None


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_direct_desktop_chat_covers_work_and_reply(monkeypatch, tmp_path, streaming, enabled):
    import rex.assistant
    import rex.identity
    import rex.logging_utils
    import rex.plugins
    import rex.services
    from bridge import rex_chat_bridge, rex_chat_stream_bridge

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1" if enabled else "0")
    monkeypatch.delenv("ASKREX_ARTIFACT_SMOKE", raising=False)
    monkeypatch.setattr(sys, "argv", ["desktop-chat-bridge"])
    monkeypatch.setattr(
        sys, "stdin", StringIO('{"message":"fixture","user":"owner","data_scope":"private"}')
    )
    activity = ForegroundActivity(tmp_path / "background")
    idle = activity.capture_idle()
    assert idle is not None
    observations = []

    def observe(stage):
        observations.append((stage, activity.capture_idle() is None))

    async def reply(*args, **kwargs):
        observe("inference")
        return "fixture response"

    async def stream(*args, **kwargs):
        observe("inference")
        yield "fixture response"

    def assistant(**kwargs):
        observe("assistant setup")
        return SimpleNamespace(generate_reply=reply, stream_reply=stream)

    class Output(StringIO):
        def write(self, value):
            if value.startswith("{"):
                observe("delivery")
            return super().write(value)

    monkeypatch.setattr(sys, "stdout", Output())
    monkeypatch.setattr(rex.assistant, "Assistant", assistant)
    monkeypatch.setattr(rex.identity, "validate_user_id", lambda user: user)
    monkeypatch.setattr(rex.logging_utils, "configure_logging", lambda: None)
    monkeypatch.setattr(rex.plugins, "load_plugins", tuple)
    monkeypatch.setattr(rex.plugins, "shutdown_plugins", lambda plugins: None)
    monkeypatch.setattr(rex.services, "initialize_services", lambda: None)

    (rex_chat_stream_bridge if streaming else rex_chat_bridge).main()

    assert observations == [
        ("assistant setup", enabled),
        ("inference", enabled),
        ("delivery", enabled),
        *([("delivery", enabled)] if streaming else []),
    ]
    assert idle() is not enabled
    assert activity.capture_idle() is not None


def test_desktop_stt_tracks_model_load_and_each_request(monkeypatch, tmp_path, capsys):
    import rex.config
    from bridge import rex_stt_bridge

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1")
    monkeypatch.setattr(rex.config, "load_config", lambda: SimpleNamespace(whisper_device="cpu"))
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)
    activity = ForegroundActivity(tmp_path / "background")
    idle = activity.capture_idle()
    assert idle is not None

    def transcribe(path, **kwargs):
        assert activity.capture_idle() is None
        assert Path(path).read_bytes() == b"fixture"
        return {"text": "fixture response"}

    def load_model(name, *, device):
        assert activity.capture_idle() is None
        assert device == "cpu"
        return SimpleNamespace(transcribe=transcribe)

    def requests():
        assert activity.capture_idle() is not None
        yield '{"audio_base64":"Zml4dHVyZQ==","request_id":"fixture"}'
        assert activity.capture_idle() is not None

    monkeypatch.setitem(sys.modules, "whisper", SimpleNamespace(load_model=load_model))
    monkeypatch.setattr(sys, "stdin", requests())

    rex_stt_bridge.main()

    assert '"transcript": "fixture response"' in capsys.readouterr().out
    assert not idle()


@pytest.mark.parametrize("fails", [False, True])
def test_async_whisper_preload_stays_busy_until_loader_exits(monkeypatch, tmp_path, fails):
    from rex import voice_loop
    from rex.voice.stt import SpeechToText

    activity = ForegroundActivity(tmp_path)
    idle = activity.capture_idle()
    assert idle is not None
    entered, release = Event(), Event()

    def load_model(name, *, device):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("Fixture did not release the model loader")
        if fails:
            raise ValueError("Synthetic model failure")
        return object()

    whisper = SimpleNamespace(load_model=load_model)
    monkeypatch.setattr(voice_loop, "_lazy_import_whisper", lambda: whisper)
    stt = SpeechToText("fixture", "cpu", async_load=True, foreground=activity)
    try:
        assert entered.wait(5)
        assert not idle()
        assert activity.capture_idle() is None
    finally:
        release.set()
        assert stt._load_event.wait(5)

    assert stt.is_loaded() is not fails
    assert activity.capture_idle() is not None


@pytest.mark.parametrize("entrypoint", ["cli", "flask"])
def test_standalone_chat_tracks_inference(entrypoint, monkeypatch, tmp_path, capsys):
    import rex.assistant
    import rex.identity
    import rex.logging_utils
    import rex.plugins
    import rex.services

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1")
    activity = ForegroundActivity(tmp_path / "background")
    idle = activity.capture_idle()
    assert idle is not None

    async def reply(text, **kwargs):
        assert text == "fixture request"
        assert activity.capture_idle() is None
        return "fixture response"

    monkeypatch.setattr(
        rex.assistant, "Assistant", lambda **kwargs: SimpleNamespace(generate_reply=reply)
    )
    monkeypatch.setattr(rex.identity, "validate_user_id", lambda user: user)
    monkeypatch.setattr(rex.identity, "resolve_entrypoint_user_id", lambda settings: "owner")
    monkeypatch.setattr(rex.logging_utils, "configure_logging", lambda: None)
    monkeypatch.setattr(rex.plugins, "load_plugins", tuple)
    monkeypatch.setattr(rex.plugins, "shutdown_plugins", lambda plugins: None)
    monkeypatch.setattr(rex.services, "initialize_services", lambda: None)
    if entrypoint == "cli":
        from rex.commands.core import cmd_chat

        inputs = iter(["fixture request", "quit"])

        def next_input(prompt):
            assert activity.capture_idle() is not None
            return next(inputs)

        monkeypatch.setattr("builtins.input", next_input)
        assert cmd_chat(Namespace()) == 0
        assert "Rex: fixture response" in capsys.readouterr().out
    else:
        from rex.gui_app import _generate_reply

        assert _generate_reply("fixture request", user_id="owner") == "fixture response"

    assert not idle()
    assert activity.capture_idle() is not None


@pytest.mark.parametrize("entrypoint", ["telegram", "twilio"])
def test_optional_chat_adapters_track_accepted_work(entrypoint, monkeypatch, tmp_path):
    import rex.assistant
    import rex.config
    import rex.identity

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1")
    activity = ForegroundActivity(tmp_path / "background")
    idle = activity.capture_idle()
    assert idle is not None
    observed = []

    async def reply(text):
        assert text == "fixture request"
        observed.append(("inference", activity.capture_idle() is None))
        return "fixture response"

    if entrypoint == "telegram":
        from rex.integrations.telegram.receiver import TelegramReceiver

        receiver = TelegramReceiver(
            bot_token="fixture", chat_id="123", assistant=SimpleNamespace(generate_reply=reply)
        )

        def send(text):
            assert text == "fixture response"
            observed.append(("delivery", activity.capture_idle() is None))

        monkeypatch.setattr(receiver._client, "send_message", send)
        receiver._handle_update({"message": {"chat": {"id": 999}, "text": "fixture request"}})
        assert not observed and idle()
        receiver._handle_update({"message": {"chat": {"id": 123}, "text": "fixture request"}})
        assert observed == [("inference", True), ("delivery", True)]
    else:
        from flask import Flask

        from rex.telephony import twilio_handler

        monkeypatch.setattr(rex.config, "load_config", SimpleNamespace)
        monkeypatch.setattr(rex.identity, "resolve_entrypoint_user_id", lambda _settings: "owner")
        monkeypatch.setattr(
            rex.assistant, "Assistant", lambda **kwargs: SimpleNamespace(generate_reply=reply)
        )
        monkeypatch.setattr(twilio_handler, "_get_credentials", lambda: ("sid", "token", "number"))

        def build_reply(text, _action):
            assert text == "fixture response"
            observed.append(("delivery", activity.capture_idle() is None))
            return "<Response/>"

        monkeypatch.setattr(twilio_handler, "_build_gather_twiml", build_reply)
        app = Flask(__name__)
        app.register_blueprint(twilio_handler.create_blueprint())
        client = app.test_client()
        data = {"SpeechResult": "fixture request"}
        monkeypatch.setattr(twilio_handler, "_validate_twilio_signature", lambda _token: False)
        assert client.post("/telephony/inbound/gather", data=data).status_code == 403
        assert not observed and idle()
        monkeypatch.setattr(twilio_handler, "_validate_twilio_signature", lambda _token: True)
        assert client.post("/telephony/inbound/gather", data=data).status_code == 200
        assert observed == [("inference", True), ("delivery", True)]

    assert not idle()
    assert activity.capture_idle() is not None


@pytest.mark.anyio
async def test_mqtt_tracks_processing_and_publication_of_finalized_audio(monkeypatch, tmp_path):
    from array import array

    from rex.mqtt_audio_router import MqttAudioRouter

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1")
    activity = ForegroundActivity(tmp_path / "background")
    idle = activity.capture_idle()
    assert idle is not None
    observed = []

    async def transcribe(*args):
        observed.append(("stt", activity.capture_idle() is None))
        return "fixture request"

    async def reply(text):
        assert text == "fixture request"
        observed.append(("text reply", activity.capture_idle() is None))
        return "fixture response"

    async def synthesise(text, **kwargs):
        assert text == "fixture response"
        observed.append(("tts", activity.capture_idle() is None))
        return SimpleNamespace(to_int16=lambda: array("h", [0]), sample_rate=16000)

    async def publish(topic, payload, **kwargs):
        assert payload["reply_text"] == "fixture response"
        observed.append((topic, activity.capture_idle() is None))

    router = MqttAudioRouter(
        assistant=SimpleNamespace(generate_reply=reply),
        mqtt_client=SimpleNamespace(publish=publish),
        speech_to_text=SimpleNamespace(transcribe=transcribe),
        text_to_speech=SimpleNamespace(synthesise=synthesise),
    )
    payload = {"node_id": "fixture", "audio": "AA=="}
    await router._handle_audio_message("rex/audio_in", payload)
    assert not observed and not idle() and activity.capture_idle() is None
    await router._handle_audio_message("rex/audio_in", {**payload, "end": True})
    assert activity.capture_idle() is None
    (task,) = router._pending_tasks
    await task

    assert observed == [
        ("stt", True),
        ("text reply", True),
        ("tts", True),
        ("rex/tts/fixture", True),
        ("rex/audio_out", True),
    ]
    assert not idle() and activity.capture_idle() is not None


@pytest.mark.anyio
async def test_mqtt_capture_timeout_and_stop_release_foreground(monkeypatch, tmp_path):
    from rex import mqtt_audio_router

    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_TRACK_FOREGROUND", "1")
    monkeypatch.setattr(mqtt_audio_router, "_CAPTURE_IDLE_SECONDS", 0, raising=False)
    activity = ForegroundActivity(tmp_path / "background")

    async def noop(*args, **kwargs):
        pass

    async def stop_client():
        assert router._pending_tasks
        assert all(task.cancelling() > 0 for task in router._pending_tasks)
        await router._handle_audio_message("rex/audio_in", {**first_chunk, "node_id": "late"})
        assert "late" not in router._sessions

    router = mqtt_audio_router.MqttAudioRouter(
        assistant=SimpleNamespace(),
        mqtt_client=SimpleNamespace(add_subscription=noop, start=noop, stop=stop_client),
        speech_to_text=SimpleNamespace(),
        text_to_speech=SimpleNamespace(),
    )
    await router.start()
    first_chunk = {"node_id": "fixture", "audio": "AA=="}
    await router._handle_audio_message("rex/audio_in", first_chunk)
    assert activity.capture_idle() is None
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert activity.capture_idle() is not None

    await router._handle_audio_message("rex/audio_in", first_chunk)
    assert activity.capture_idle() is None
    await router._handle_audio_message("rex/audio_in", {**first_chunk, "end": True})
    assert activity.capture_idle() is None
    (task,) = router._pending_tasks
    task.cancel()
    await router._handle_audio_message("rex/audio_in", first_chunk)
    await router._handle_audio_message(
        "rex/audio_in", {**first_chunk, "node_id": "second", "end": True}
    )
    assert activity.capture_idle() is None
    await router.stop()
    assert activity.capture_idle() is not None
