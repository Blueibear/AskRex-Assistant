"""Protocol tests for the Electron-independent Rex Core process."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from rex.background import core_server
from rex.background.core_client import CoreAssistantProxy, CoreClient
from rex.background.core_server import CoreEndpoint, CoreServer
from rex.background.desktop_agent import DESKTOP_SUGGESTION_REVIEW_TYPE, desktop_proof
from rex.background.paths import BackgroundPaths
from rex.runtime.foreground import ForegroundActivity
from rex.runtime.invocation import current_turn_invocation, turn_invocation
from rex.runtime.turn import IdentityResolution, TurnSource
from rex.scheduler import Scheduler


class _FakeAssistant:
    def __init__(self) -> None:
        self.generate_calls: list[dict[str, object]] = []
        self.stream_calls: list[dict[str, object]] = []

    async def generate_reply(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        **_kwargs: object,
    ) -> str:
        invocation = current_turn_invocation()
        self.generate_calls.append(
            {
                "transcript": transcript,
                "voice_mode": voice_mode,
                "active_user_id": active_user_id,
                "source": invocation.source,
                "device_id": invocation.device_id,
                "identity_resolution": invocation.identity_resolution,
            }
        )
        return "Core reply"

    async def stream_reply(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        **_kwargs: object,
    ):
        invocation = current_turn_invocation()
        self.stream_calls.append(
            {
                "transcript": transcript,
                "voice_mode": voice_mode,
                "active_user_id": active_user_id,
                "source": invocation.source,
                "device_id": invocation.device_id,
                "identity_resolution": invocation.identity_resolution,
            }
        )
        yield "First sentence."
        yield "Second sentence."


async def _start_server(
    tmp_path: Path,
) -> tuple[CoreServer, CoreClient, _FakeAssistant, CoreEndpoint]:
    paths = BackgroundPaths.from_runtime_root(tmp_path)
    assistant = _FakeAssistant()
    server = CoreServer(assistant_factory=lambda: assistant, paths=paths)
    endpoint = await server.start()
    client = CoreClient(endpoint)
    return server, client, assistant, endpoint


@pytest.mark.parametrize("retire", [False, True])
def test_desktop_suggestion_review_passes_live_visit_to_source(
    tmp_path: Path, retire: bool
) -> None:
    async def run() -> None:
        identity = ("sample-owner", "first")
        key = bytes(range(32))
        channel = DESKTOP_SUGGESTION_REVIEW_TYPE
        visited_sources: list[str] = []

        class ReviewingAssistant(_FakeAssistant):
            def review_deferred_contextual_suggestions(
                self, owner, *, is_current_visit=lambda: True
            ):
                nonlocal identity
                assert owner == identity[0]
                assert is_current_visit()
                if retire:
                    identity = (owner, "replacement")
                if is_current_visit():
                    visited_sources.append("next source")
                    return ("Synthetic advice",)
                return ()

        server = CoreServer(
            assistant_factory=ReviewingAssistant,
            paths=BackgroundPaths.from_runtime_root(tmp_path),
            desktop_agent_key=key,
            read_desktop_owner=lambda: identity,
        )
        endpoint = await server.start()
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)

        async def exchange(payload):
            writer.write((json.dumps(payload) + "\n").encode())
            await writer.drain()
            return json.loads(await asyncio.wait_for(reader.readline(), timeout=2))

        try:
            client_nonce = "a" * 64
            challenge = await exchange({"type": channel, "nonce": client_nonce})
            assert challenge["ok"] is True
            nonce = challenge["nonce"]
            request = (*identity, "", "", "")
            response = await exchange(
                {
                    "request": request,
                    "proof": desktop_proof(key, "desktop", channel, client_nonce, nonce, request),
                }
            )
            if retire:
                assert response == {"ok": False, "error": "unauthorized"}
                assert visited_sources == []
            else:
                assert response["ok"] is True
                assert json.loads(response["reply"]) == ["Synthetic advice"]
                assert visited_sources == ["next source"]
        finally:
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


@pytest.mark.parametrize("request_type", ["turn", "stream_turn"])
def test_foreground_covers_resident_assistant_and_reply_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_type: str
) -> None:
    async def run() -> None:
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        activity = ForegroundActivity(paths.state_dir)
        waiting = asyncio.Event()
        finished = asyncio.Event()
        observations = []

        class WaitingAssistant(_FakeAssistant):
            async def generate_reply(self, transcript: str, **options: object) -> str:
                waiting.set()
                await finished.wait()
                raise OSError("synthetic provider failure")

            async def stream_reply(self, transcript: str, **options: object):
                waiting.set()
                await finished.wait()
                yield "Synthetic reply"

        server = CoreServer(assistant_factory=WaitingAssistant, paths=paths, track_foreground=True)
        endpoint = await server.start()
        send_current = server._send_current_reply

        async def observe_reply(writer, endpoint, payload):
            observations.append(activity.capture_idle())
            return await send_current(writer, endpoint, payload)

        monkeypatch.setattr(server, "_send_current_reply", observe_reply)
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        try:
            idle = activity.capture_idle()
            assert idle is not None and idle()
            request = {
                "type": request_type,
                "token": endpoint.token,
                "transcript": "Synthetic turn",
                "active_user_id": "sample-owner",
            }
            writer.write((json.dumps(request) + "\n").encode())
            await writer.drain()
            await asyncio.wait_for(waiting.wait(), timeout=2)
            assert not idle()
            assert activity.capture_idle() is None
            finished.set()
            raw = await asyncio.wait_for(reader.read(), timeout=2)
            replies = [json.loads(line) for line in raw.splitlines()]
            if request_type == "stream_turn":
                assert [reply["type"] for reply in replies] == ["chunk", "done"]
                assert observations == [None, None]
            else:
                assert replies == [{"ok": False, "error": "core_error"}]
            restored = activity.capture_idle()
            assert restored is not None and restored()
        finally:
            finished.set()
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


@pytest.mark.parametrize("rehearsal_owner", [None, "sample-owner"])
def test_core_monitor_worker_uses_resident_assistant_and_stops_with_core(
    tmp_path: Path, monkeypatch, rehearsal_owner: str | None
) -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        polled = asyncio.Event()
        scheduler = Scheduler(tmp_path / "jobs.json")

        def poll(*, owner_automation_only):
            assert owner_automation_only is True
            assert scheduler.get_job("resident_calendar_monitor") is not None
            assert ("resident_memory_dreaming" in scheduler.callbacks) == (
                rehearsal_owner is not None
            )
            loop.call_soon_threadsafe(polled.set)
            return []

        monkeypatch.setattr(scheduler, "run_due_jobs", poll)
        monkeypatch.setattr("rex.background.core_server.Scheduler", lambda: scheduler)

        class ResidentAssistant(_FakeAssistant):
            installed = False

            def create_owner_agent_monitors(self, passed_scheduler):
                assert passed_scheduler is scheduler
                return self

            def install_callback(self, core_loop, *, stopping):
                assert core_loop is loop and not stopping.is_set()
                self.installed = True

            def run_calendar_events(self, *_args):
                pytest.fail("an unconfigured calendar must not dispatch an agent")

        assistant = ResidentAssistant()
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(
            assistant_factory=lambda: assistant,
            paths=paths,
            serve_agent_monitors=True,
            track_foreground=rehearsal_owner is not None,
            resident_dreaming_owner=rehearsal_owner,
        )
        await server.start()
        try:
            await asyncio.wait_for(polled.wait(), timeout=5)
            assert assistant.installed
        finally:
            await server.close()
        assert not paths.core_endpoint_file.exists()

    asyncio.run(run())


def test_core_monitor_poll_failure_recovers_without_replacing_scheduler(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        recovered = asyncio.Event()
        polls = 0
        scheduler = Scheduler(tmp_path / "jobs.json")

        def poll(*, owner_automation_only: bool) -> list[str]:
            nonlocal polls
            assert owner_automation_only
            polls += 1
            if polls <= 2:
                raise RuntimeError("private-monitor-detail")
            loop.call_soon_threadsafe(recovered.set)
            return []

        monkeypatch.setattr(scheduler, "run_due_jobs", poll)
        monkeypatch.setattr("rex.background.core_server.Scheduler", lambda: scheduler)
        monkeypatch.setattr("rex.background.core_server._MONITOR_POLL_SECONDS", 0.01, raising=False)

        class ResidentAssistant(_FakeAssistant):
            installations = 0

            def create_owner_agent_monitors(self, passed_scheduler):
                assert passed_scheduler is scheduler
                self.installations += 1
                return self

            def install_callback(self, core_loop, *, stopping):
                assert core_loop is loop and not stopping.is_set()

            def run_calendar_events(self, *_args):
                pytest.fail("an unconfigured calendar must not dispatch an agent")

        assistant = ResidentAssistant()
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(
            assistant_factory=lambda: assistant, paths=paths, serve_agent_monitors=True
        )
        endpoint = await server.start()
        try:
            await asyncio.wait_for(recovered.wait(), timeout=2)
            assert assistant.installations == 1
            assert (await CoreClient(endpoint).health())["ok"] is True
        finally:
            await server.close()
        await asyncio.wait_for(server.wait_closed(), timeout=1)
        assert not paths.core_endpoint_file.exists()

    asyncio.run(run())
    assert caplog.text.count("Agent monitor scheduling is unavailable") == 1
    assert "private-monitor-detail" not in caplog.text


def test_invalid_token_is_rejected_without_assistant_call(tmp_path: Path) -> None:
    async def _run() -> None:
        server, _client, assistant, endpoint = await _start_server(tmp_path)
        try:
            bad = CoreClient(
                CoreEndpoint(
                    host=endpoint.host,
                    port=endpoint.port,
                    token="w" * 32,
                    pid=endpoint.pid,
                )
            )
            response = await bad.health()
            assert response == {"ok": False, "error": "unauthorized"}
            assert assistant.generate_calls == []
            assert assistant.stream_calls == []
        finally:
            await server.close()

    asyncio.run(_run())


def test_core_start_rolls_back_the_listener_when_endpoint_publication_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(assistant_factory=_FakeAssistant, paths=paths)
        publish = core_server._atomic_write_json
        failed_endpoint = None

        def fail_publication(path: Path, payload: dict[str, object]) -> None:
            nonlocal failed_endpoint
            assert path == paths.core_endpoint_file
            failed_endpoint = CoreEndpoint.from_dict(payload)
            raise OSError("synthetic publication failure")

        try:
            monkeypatch.setattr(core_server, "_atomic_write_json", fail_publication)
            with pytest.raises(OSError, match="synthetic publication failure"):
                await server.start()
            assert failed_endpoint is not None
            assert server.endpoint is None
            assert not paths.core_endpoint_file.exists()
            with pytest.raises(OSError):
                await asyncio.open_connection(failed_endpoint.host, failed_endpoint.port)

            monkeypatch.setattr(core_server, "_atomic_write_json", publish)
            restarted = await server.start()
            assert CoreClient.from_endpoint_file(paths.core_endpoint_file).endpoint == restarted
            assert (await CoreClient(restarted).health())["ok"] is True
        finally:
            await server.close()

    asyncio.run(run())


def test_core_rejects_a_request_read_on_an_old_listener_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        reading = asyncio.Event()
        read_request = core_server._read_request_payload

        async def observe_read(*args):
            reading.set()
            return await read_request(*args)

        monkeypatch.setattr(core_server, "_read_request_payload", observe_read)
        server, _, assistant, endpoint = await _start_server(tmp_path)
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        try:
            await asyncio.wait_for(reading.wait(), timeout=2)
            await server.close()
            restarted = await server.start()
            assert restarted.token != endpoint.token
            writer.write(
                (json.dumps({"type": "shutdown", "token": restarted.token}) + "\n").encode()
            )
            await writer.drain()
            assert json.loads(await asyncio.wait_for(reader.readline(), timeout=2)) == {
                "ok": False,
                "error": "unauthorized",
            }
            assert (await CoreClient(restarted).health())["ok"] is True
            assert assistant.generate_calls == []
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(server.wait_closed(), timeout=0.02)
        finally:
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("request_type", "late_chunk"), [("turn", False), ("stream_turn", True), ("stream_turn", False)]
)
def test_core_withholds_pending_replies_after_listener_retirement(
    tmp_path: Path, request_type: str, late_chunk: bool
) -> None:
    async def run() -> None:
        waiting = asyncio.Event()
        finish = asyncio.Event()
        stream_closed = asyncio.Event()

        class DelayedAssistant(_FakeAssistant):
            async def generate_reply(self, transcript: str, **options) -> str:
                waiting.set()
                await finish.wait()
                return "Late private reply"

            async def stream_reply(self, transcript: str, **options):
                try:
                    yield "Initial reply"
                    waiting.set()
                    await finish.wait()
                    if late_chunk:
                        yield "Late private reply"
                finally:
                    stream_closed.set()

        server = CoreServer(
            assistant_factory=DelayedAssistant, paths=BackgroundPaths.from_runtime_root(tmp_path)
        )
        endpoint = await server.start()
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        try:
            payload = {
                "type": request_type,
                "token": endpoint.token,
                "transcript": "Synthetic request",
                "active_user_id": "sample-owner",
            }
            writer.write((json.dumps(payload) + "\n").encode())
            await writer.drain()
            await asyncio.wait_for(waiting.wait(), timeout=2)
            if request_type == "stream_turn":
                first = json.loads(await asyncio.wait_for(reader.readline(), timeout=2))
                assert first == {"ok": True, "type": "chunk", "text": "Initial reply"}
            # Retirement takes effect before close finishes on Python versions
            # that wait for previously accepted connections to release.
            closing = asyncio.create_task(server.close())
            await asyncio.sleep(0)
            assert server.endpoint is None
            finish.set()
            result = json.loads(await asyncio.wait_for(reader.readline(), timeout=2))
            assert result == {"ok": False, "error": "unauthorized"}
            if request_type == "stream_turn":
                await asyncio.wait_for(stream_closed.wait(), timeout=2)
            assert await asyncio.wait_for(reader.readline(), timeout=2) == b""
            await asyncio.wait_for(closing, timeout=2)
            restarted = await server.start()
            assert (await CoreClient(restarted).health())["ok"] is True
        finally:
            finish.set()
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


def test_malformed_and_oversized_requests_fail_boundedly(tmp_path: Path) -> None:
    async def _send(endpoint: CoreEndpoint, payload: bytes) -> dict[str, object]:
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        writer.write(payload + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=2.0)
        writer.close()
        await writer.wait_closed()
        return json.loads(line)

    async def _run() -> None:
        server, _client, assistant, endpoint = await _start_server(tmp_path)
        try:
            malformed = await _send(endpoint, b"not-json")
            oversized = await _send(endpoint, b"{" + b"x" * (1024 * 1024 + 1) + b"}")
            assert malformed == {"ok": False, "error": "invalid_request"}
            assert oversized == {"ok": False, "error": "request_too_large"}
            token = json.dumps(endpoint.token).encode("ascii")
            invalid = (
                b'{"token":' + token + b',"type":[]}',
                b'{"token":' + token + b',"type":"health","type":"health"}',
                b'{"token":' + token + b',"type":"health","extra":NaN}',
                b'{"token":'
                + token
                + b',"type":"health","extra":'
                + b"[" * 1500
                + b"]" * 1500
                + b"}",
            )
            for payload in invalid:
                assert await _send(endpoint, payload) == {"ok": False, "error": "invalid_request"}
            non_ascii = json.dumps({"token": "\u00e9", "type": "health"}).encode("ascii")
            assert await _send(endpoint, non_ascii) == {"ok": False, "error": "unauthorized"}
            assert assistant.generate_calls == []
            assert assistant.stream_calls == []
            assert (await _client.health())["ok"] is True
        finally:
            await server.close()

    asyncio.run(_run())


def test_health_is_content_free_and_endpoint_contains_no_identity_or_transcript(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        server, client, _assistant, endpoint = await _start_server(tmp_path)
        try:
            response = await client.health()
            assert response["ok"] is True
            assert response["state"] == "ready"
            assert set(response) <= {"ok", "state", "pid"}

            stored = json.loads(
                BackgroundPaths.from_runtime_root(tmp_path).core_endpoint_file.read_text(
                    encoding="utf-8"
                )
            )
            assert stored == endpoint.to_dict()
            assert set(stored) == {"host", "port", "token", "pid"}
            assert "user_id" not in stored
            assert "transcript" not in stored
        finally:
            await server.close()

    asyncio.run(_run())


def test_turn_uses_canonical_voice_invocation_and_request_scoped_identity(tmp_path: Path) -> None:
    async def _run() -> None:
        server, client, assistant, _endpoint = await _start_server(tmp_path)
        try:
            reply = await client.turn(
                "turn the light off",
                voice_mode=True,
                active_user_id="james",
                origin_device_id="bedroom-rex",
                identity_resolution=IdentityResolution.VOICE_RECOGNIZED,
            )
            assert reply == "Core reply"
            assert assistant.generate_calls == [
                {
                    "transcript": "turn the light off",
                    "voice_mode": True,
                    "active_user_id": "james",
                    "source": TurnSource.VOICE,
                    "device_id": "bedroom-rex",
                    "identity_resolution": IdentityResolution.VOICE_RECOGNIZED,
                }
            ]
        finally:
            await server.close()

    asyncio.run(_run())


def test_invalid_request_identity_fails_before_assistant_call(tmp_path: Path) -> None:
    async def _run() -> None:
        server, client, assistant, _endpoint = await _start_server(tmp_path)
        try:
            response = await client.request(
                {
                    "type": "turn",
                    "transcript": "private request",
                    "voice_mode": True,
                    "active_user_id": "../other-user",
                    "identity_resolution": IdentityResolution.VOICE_RECOGNIZED.value,
                }
            )
            assert response == {"ok": False, "error": "invalid_request"}
            assert assistant.generate_calls == []
        finally:
            await server.close()

    asyncio.run(_run())


def test_proxy_forwards_current_voice_provenance_and_resolves_user_each_turn(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        server, client, assistant, _endpoint = await _start_server(tmp_path)
        active_user = "james"
        proxy = CoreAssistantProxy(
            client=client,
            user_id="fallback-user",
            user_resolver=lambda: active_user,
            origin_device_id="kitchen-rex",
        )
        try:
            with turn_invocation(
                TurnSource.VOICE,
                identity_resolution=IdentityResolution.VOICE_RECOGNIZED,
            ):
                assert await proxy.generate_reply("hello", voice_mode=True) == "Core reply"
            active_user = "cole"
            with turn_invocation(
                TurnSource.VOICE,
                identity_resolution=IdentityResolution.VOICE_REVIEW,
            ):
                assert await proxy.generate_reply("hello again", voice_mode=True) == "Core reply"

            assert [call["active_user_id"] for call in assistant.generate_calls] == [
                "james",
                "cole",
            ]
            assert [call["identity_resolution"] for call in assistant.generate_calls] == [
                IdentityResolution.VOICE_RECOGNIZED,
                IdentityResolution.VOICE_REVIEW,
            ]
        finally:
            await server.close()

    asyncio.run(_run())


def test_proxy_preserves_streaming_reply_path(tmp_path: Path) -> None:
    async def _run() -> None:
        server, client, assistant, _endpoint = await _start_server(tmp_path)
        proxy = CoreAssistantProxy(client=client, user_id="james", origin_device_id="office-rex")
        try:
            with turn_invocation(
                TurnSource.VOICE,
                identity_resolution=IdentityResolution.VOICE_RECOGNIZED,
            ):
                chunks = [
                    chunk
                    async for chunk in proxy.stream_reply("tell me something", voice_mode=True)
                ]
            assert chunks == ["First sentence.", "Second sentence."]
            assert len(assistant.stream_calls) == 1
            assert assistant.stream_calls[0]["source"] is TurnSource.VOICE
            assert assistant.stream_calls[0]["active_user_id"] == "james"
            assert assistant.stream_calls[0]["device_id"] == "office-rex"
        finally:
            await server.close()

    asyncio.run(_run())


def test_endpoint_file_loader_and_shutdown_are_authenticated(tmp_path: Path) -> None:
    async def _run() -> None:
        server, _client, _assistant, _endpoint = await _start_server(tmp_path)
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        client = CoreClient.from_endpoint_file(paths.core_endpoint_file)
        assert (await client.health())["ok"] is True
        assert await client.shutdown() == {"ok": True}
        await asyncio.wait_for(server.wait_closed(), timeout=2.0)
        assert not paths.core_endpoint_file.exists()

    asyncio.run(_run())


def test_core_client_has_no_silent_except_pass_cleanup() -> None:
    import ast

    source_path = Path(__file__).parents[2] / "rex" / "background" / "core_client.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    for name in ("request", "stream_turn"):
        handlers = [
            node for node in ast.walk(functions[name]) if isinstance(node, ast.ExceptHandler)
        ]
        assert not any(
            len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass) for handler in handlers
        ), name
