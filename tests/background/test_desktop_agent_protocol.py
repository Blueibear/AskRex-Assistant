"""Synthetic loopback checks for the resident desktop agent boundary."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import threading
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from rex.agents.definition import AgentDefinition
from rex.agents.run import AgentRunStatus
from rex.agents.store import (
    ACTIVE_PROCEDURE_REVIEW,
    AgentDefinitionStore,
    activation_review_digest,
    definition_revision,
    procedure_context_revision,
)
from rex.assistant import Assistant
from rex.background.core_client import CoreClient
from rex.background.core_server import CoreServer
from rex.background.desktop_agent import invoke_resident_desktop_agent, review_resident_suggestions
from rex.background.paths import BackgroundPaths
from rex.context.privacy import ContextPrivacyPreferenceStore
from rex.credential_vault import InMemoryCredentialVault
from rex.proactivity.models import ProactiveCandidate
from rex.runtime import AuthorizationSnapshotRef, EventKind, TurnContext, TurnEngine
from rex.runtime.flight_recorder import (
    EXPORT_SCHEMA,
    FlightRecorder,
    current_flight_recorder,
    install_flight_recorder,
)
from rex.runtime.foreground import ForegroundActivity, foreground_to_thread
from rex.runtime.turn import IdentityResolution, TurnSource
from rex.runtime.warm import WarmComponentSpec, WarmRuntimeManager
from rex.suggestions.engine import SuggestionEngine

_KEY = bytes(range(32))
_CLIENT_NONCE = "1" * 64
_REQUEST = ["owner", "visit-1", "example-agent", "private-scope", "Synthetic request"]


def _proof(role, *fields):
    message = json.dumps(
        ["askrex-desktop-agent-v1", role, *fields], ensure_ascii=True, separators=(",", ":")
    ).encode()
    return hmac.new(_KEY, message, hashlib.sha256).hexdigest()


async def _send(writer, payload):
    writer.write(json.dumps(payload).encode() + b"\n")
    await writer.drain()


async def _receive(reader):
    data = await asyncio.wait_for(reader.readline(), 2)
    return json.loads(data) if data else None


class _Assistant:
    def __init__(self):
        self.calls = []
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def invoke_desktop_agent(self, context, **kwargs):
        self.calls.append((context, kwargs))
        assert kwargs["is_current_visit"]() is True
        self.started.set()
        try:
            await self.finish.wait()
            return SimpleNamespace(status=AgentRunStatus.COMPLETED), "private synthetic result"
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


def _server(tmp_path, assistant, read_owner):
    return CoreServer(
        assistant_factory=lambda: assistant,
        paths=BackgroundPaths.from_runtime_root(tmp_path),
        desktop_agent_key=_KEY,
        read_desktop_owner=read_owner,
    )


async def _connect(endpoint):
    reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
    await _send(writer, {"type": "desktop_agent", "nonce": _CLIENT_NONCE})
    challenge = await _receive(reader)
    assert challenge["ok"] is True
    nonce = challenge["nonce"]
    assert challenge["proof"] == _proof("core", _CLIENT_NONCE, nonce)
    return reader, writer, nonce


async def _invoke(writer, nonce, request=None, proof=None):
    request = _REQUEST if request is None else request
    await _send(
        writer,
        {"request": request, "proof": proof or _proof("desktop", _CLIENT_NONCE, nonce, request)},
    )


def test_desktop_agent_role_owner_and_exact_request_are_bound(tmp_path: Path):
    async def run():
        assistant = _Assistant()
        assistant.finish.set()
        server = _server(tmp_path, assistant, lambda: ("owner", "visit-1"))
        endpoint = await server.start()
        try:
            voice = CoreClient(endpoint)
            assert (await voice.request({"type": "desktop_agent", "nonce": _CLIENT_NONCE})) == {
                "ok": False,
                "error": "unauthorized",
            }
            reader, writer, nonce = await _connect(endpoint)
            replay = _proof("desktop", _CLIENT_NONCE, nonce, _REQUEST)
            try:
                await _invoke(writer, nonce)
                reply = "private synthetic result"
                assert await _receive(reader) == {
                    "ok": True,
                    "reply": reply,
                    "proof": _proof("result", _CLIENT_NONCE, nonce, reply),
                }
            finally:
                writer.close()
                await writer.wait_closed()
            for request, proof in [
                (_REQUEST, replay),
                (["other", *_REQUEST[1:]], None),
                (["owner", "retired-visit", *_REQUEST[2:]], None),
                ([*_REQUEST[:-1], "changed text"], replay),
                ([*_REQUEST[:-1], "x" * 4097], None),
            ]:
                reader, writer, nonce = await _connect(endpoint)
                try:
                    await _invoke(writer, nonce, request, proof)
                    assert (await _receive(reader))["ok"] is False
                finally:
                    writer.close()
                    await writer.wait_closed()
            [(context, call)] = assistant.calls
            assert context.source is TurnSource.ELECTRON
            assert context.identity_resolution is IdentityResolution.EXPLICIT
            assert context.user_id == "owner"
            assert call["workspace_scope"] == "private-scope"
        finally:
            await server.close()

    asyncio.run(run())


def test_resident_motion_queues_only_after_review_and_returns_one_reading(tmp_path, monkeypatch):
    from rex.agents.lifecycle import AgentLifecycle
    from rex.background import desktop_agent
    from rex.mobile_api.db import connect, migrate_users_db
    from rex.mobile_api.device_capabilities import DeviceBinding, pending_for_device, submit_result
    from rex.permissions import set_agent_workspace_grant
    from rex.runtime.turn_engine import TurnEngine

    owner, workspace, agent = "owner", "private-scope", "example-agent"
    binding = DeviceBinding(owner, "phone", "grant", "desktop")
    other = DeviceBinding(owner, "other-phone", "other-grant", "desktop")
    foreign = DeviceBinding("other-owner", "foreign-phone", "foreign-grant", "desktop")
    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    monkeypatch.setattr(desktop_agent, "get_desktop_owner_snapshot", lambda: (owner, "visit-1"))
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path))
    db = tmp_path / "users.db"
    migrate_users_db(db)
    now = datetime.now(UTC)
    with closing(connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO users (id, username, password, created) VALUES (?, ?, ?, ?)",
            (owner, "synthetic", "unused", now.isoformat()),
        )
        conn.execute(
            "INSERT INTO users (id, username, password, created) VALUES (?, ?, ?, ?)",
            (foreign.user_id, "synthetic-other", "unused", now.isoformat()),
        )
        conn.execute(
            "INSERT INTO mobile_pairing_authority (singleton, desktop_id, created_at) VALUES (1, ?, ?)",
            (binding.desktop_id, now.isoformat()),
        )
        for phone in (binding, other, foreign):
            conn.execute(
                """INSERT INTO mobile_paired_devices (device_id, desktop_id, user_id,
                            public_key_b64, key_thumbprint, created_at, platform, device_name)
                            VALUES (?, ?, ?, 'unused', ?, ?, 'ios', 'Test iPhone')""",
                (
                    phone.device_id,
                    phone.desktop_id,
                    phone.user_id,
                    phone.device_id,
                    now.isoformat(),
                ),
            )
            conn.execute(
                """INSERT INTO mobile_device_grants (grant_id, device_id, desktop_id,
                            user_id, version, scopes_json, created_at, expires_at)
                            VALUES (?, ?, ?, ?, 1, ?, ?, ?)""",
                (
                    phone.grant_id,
                    phone.device_id,
                    phone.desktop_id,
                    phone.user_id,
                    '["device.capabilities"]',
                    now.isoformat(),
                    (now + timedelta(hours=1)).isoformat(),
                ),
            )
    definition = AgentDefinition(
        agent_id=agent,
        owner_user_id=owner,
        workspace_scope=workspace,
        name="Motion test",
        description="Test fixture",
        purpose="Test one reading",
        instructions="No model calls",
        lifecycle_status=AgentLifecycle.ACTIVE,
        capability_bindings=({"capability_id": "device.capabilities", "effect": "allow"},),
    )
    AgentDefinitionStore().save(definition, actor_user_id=owner)
    set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)
    assistant = object.__new__(Assistant)
    assistant._get_or_create_turn_engine = lambda: TurnEngine()

    async def run():
        server = _server(tmp_path, assistant, lambda: (owner, "visit-1"))
        await server.start()
        state_dir = BackgroundPaths.from_runtime_root(tmp_path).state_dir
        desktop_agent._desktop_vault(state_dir).set_secret(
            desktop_agent._KEY_REF,
            _KEY.hex(),
            integration="desktop-agent",
            account=None,
            slot="runtime-listener",
        )

        def check_preview(preview):
            phones = json.loads(preview)["phones"]
            assert len(phones) == len(set(phones)) == 2
            assert all(phone.startswith("Test iPhone (pairing ") for phone in phones)
            assert all(pending_for_device(db, phone) == [] for phone in (binding, other, foreign))

        async def decline(preview):
            check_preview(preview)
            return None

        async def approve(preview):
            check_preview(preview)
            return 1  # Select "phone", not the first pairing ("other-phone").

        async def request(choose):
            return await desktop_agent.request_resident_desktop_motion(
                state_dir, owner=owner, agent=agent, workspace=workspace, choose=choose
            )

        # These fixture deadlines include SQLite writes and Core startup on the test host.
        observation_timeout = 15

        async def observe_request():
            async with asyncio.timeout(observation_timeout):
                while not (requests := pending_for_device(db, binding)):
                    await asyncio.sleep(0.02)
            [row] = requests
            assert row["capability_id"] == "sensor.gyroscope" and row["access_mode"] == "once"
            assert pending_for_device(db, other) == []
            assert pending_for_device(db, foreign) == []
            return row["request_id"]

        try:
            assert await request(decline) == "cancelled"
            assert pending_for_device(db, binding) == []

            async def missing_choice(preview):
                check_preview(preview)
                return 2

            with pytest.raises(PermissionError):
                await request(missing_choice)
            assert pending_for_device(db, binding) == []

            write_frame = desktop_agent._write_frame

            async def change_choice(writer, payload):
                if "selection" in payload:
                    payload = {**payload, "selection": 0}
                await write_frame(writer, payload)

            with monkeypatch.context() as patch:
                patch.setattr(desktop_agent, "_write_frame", change_choice)
                with pytest.raises(PermissionError):
                    await request(approve)
            assert pending_for_device(db, binding) == []
            assert pending_for_device(db, other) == []

            def replace_workspace_grant():
                set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=False)
                set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)

            async def replace_workspace_during_review(preview):
                await approve(preview)
                replace_workspace_grant()
                return 1

            with pytest.raises(PermissionError):
                await asyncio.wait_for(
                    request(replace_workspace_during_review), observation_timeout
                )
            assert pending_for_device(db, binding) == []

            work = asyncio.create_task(request(approve))
            request_id = await observe_request()
            assert not work.done()
            with closing(connect(db)) as conn, conn:
                conn.execute(
                    "UPDATE mobile_device_grants SET revoked_at = ? WHERE grant_id = ?",
                    (now.isoformat(), other.grant_id),
                )
            submit_result(
                db,
                binding,
                request_id,
                status="ok",
                value={
                    "samples": [{"x": 1, "y": 2, "z": 3}],
                    "interval_ms": 100,
                },
            )
            reply = await asyncio.wait_for(work, observation_timeout)
            assert reply == "Gyroscope reading (rad/s): x 1, y 2, z 3."
            assert pending_for_device(db, binding) == []
            with closing(connect(db)) as conn, conn:
                conn.execute(
                    "UPDATE mobile_device_grants SET revoked_at = NULL WHERE grant_id = ?",
                    (other.grant_id,),
                )

            original_review = assistant.review_desktop_agent_motion
            review_calls = 0
            delivery_rejected = False

            def replace_workspace_at_delivery(*args, **kwargs):
                nonlocal review_calls, delivery_rejected
                review_calls += 1
                if review_calls != 2:
                    return original_review(*args, **kwargs)
                replace_workspace_grant()
                try:
                    return original_review(*args, **kwargs)
                except PermissionError:
                    delivery_rejected = True
                    raise

            monkeypatch.setattr(
                assistant, "review_desktop_agent_motion", replace_workspace_at_delivery
            )
            work = asyncio.create_task(request(approve))
            request_id = await observe_request()
            submit_result(
                db,
                binding,
                request_id,
                status="ok",
                value={
                    "samples": [{"x": 1, "y": 2, "z": 3}],
                    "interval_ms": 100,
                },
            )
            with pytest.raises(PermissionError):
                await asyncio.wait_for(work, observation_timeout)
            assert review_calls == 2 and delivery_rejected
            monkeypatch.setattr(assistant, "review_desktop_agent_motion", original_review)

            async def retire_pairing(preview):
                await approve(preview)
                with closing(connect(db)) as conn, conn:
                    conn.execute(
                        "UPDATE mobile_device_grants SET revoked_at = ? WHERE grant_id = ?",
                        (now.isoformat(), binding.grant_id),
                    )
                return 1

            with pytest.raises(PermissionError):
                await asyncio.wait_for(request(retire_pairing), observation_timeout)
            assert pending_for_device(db, other) == []

            with closing(connect(db)) as conn, conn:
                conn.execute(
                    "UPDATE mobile_device_grants SET revoked_at = NULL WHERE grant_id = ?",
                    (binding.grant_id,),
                )

            async def replace_pairing(preview):
                await approve(preview)
                with closing(connect(db)) as conn, conn:
                    conn.execute(
                        """INSERT INTO mobile_device_grants (grant_id, device_id, desktop_id,
                               user_id, version, scopes_json, created_at, expires_at)
                           SELECT 'replacement', device_id, desktop_id, user_id, 2, scopes_json,
                               created_at, expires_at FROM mobile_device_grants WHERE grant_id = ?""",
                        (binding.grant_id,),
                    )
                return 1

            with pytest.raises(PermissionError):
                await asyncio.wait_for(request(replace_pairing), observation_timeout)
            replacement = DeviceBinding(owner, binding.device_id, "replacement", binding.desktop_id)
            assert pending_for_device(db, replacement) == []
            with closing(connect(db)) as conn:
                assert (
                    conn.execute(
                        "SELECT count(*) FROM mobile_device_capability_requests"
                    ).fetchone()[0]
                    == 2
                )
        finally:
            await server.close()

    asyncio.run(run())


def test_protected_bootstrap_round_trip_and_restart(tmp_path, monkeypatch):
    from rex.background import desktop_agent
    from rex.identity import set_session_user

    monkeypatch.setattr("rex.identity._session_state_path", lambda: tmp_path / "session.json")
    set_session_user("owner")
    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)

    async def run():
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        assistant = _Assistant()
        assistant.finish.set()
        server = CoreServer(
            assistant_factory=lambda: assistant, paths=paths, serve_desktop_agents=True
        )
        await server.start()
        try:
            for _ in range(2):
                assert (
                    await invoke_resident_desktop_agent(
                        paths.state_dir,
                        owner="owner",
                        agent="example-agent",
                        workspace="private-scope",
                        transcript="synthetic draft",
                    )
                    == "private synthetic result"
                )
                assert set(json.loads(paths.core_endpoint_file.read_text(encoding="utf-8"))) == {
                    "host",
                    "port",
                    "pid",
                    "token",
                }
                await server.close()
                await server.start()
            assert len(assistant.calls) == 2
        finally:
            await server.close()

    asyncio.run(run())


def test_resident_friction_report_checks_owner_and_flags(tmp_path, monkeypatch):
    from rex.background import desktop_agent
    from rex.identity import get_desktop_owner_snapshot, set_session_user

    monkeypatch.setattr("rex.identity._session_state_path", lambda: tmp_path / "session.json")
    set_session_user("owner")
    selected = get_desktop_owner_snapshot()
    assert selected is not None
    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    paths = BackgroundPaths.from_runtime_root(tmp_path)
    previous = current_flight_recorder()

    class FrictionAssistant(_Assistant):
        review_recent_friction = Assistant.review_recent_friction

        def __init__(self):
            super().__init__()
            self._settings = SimpleNamespace(friction_report_enabled=False)

    def record(owner):
        context = TurnContext.create(
            user_id=owner,
            source="electron",
            device_id=None,
            scope="user",
            response_mode="screen",
            identity_resolution="explicit",
            authorization=AuthorizationSnapshotRef("policy", "permissions"),
        )
        TurnEngine().execute(context, lambda _: "private synthetic reply")

    async def run():
        assistant = FrictionAssistant()
        server = CoreServer(
            assistant_factory=lambda: assistant, paths=paths, serve_desktop_agents=True
        )
        endpoint = await server.start()
        read = desktop_agent.read_resident_friction_report
        kwargs = {"owner": selected[0], "selection_epoch": selected[1]}
        try:
            install_flight_recorder(FlightRecorder())
            record("owner")
            record("other")
            record("other")
            assert await read(paths.state_dir, **kwargs) is None
            assistant._settings.friction_report_enabled = True
            report = await read(paths.state_dir, **kwargs)
            assert report is not None and report["turns_reviewed"] == 1
            assert "private synthetic reply" not in json.dumps(report)
            assert await CoreClient(endpoint).request(
                {"type": desktop_agent.DESKTOP_FRICTION_REPORT_TYPE, "nonce": _CLIENT_NONCE}
            ) == {"ok": False, "error": "unauthorized"}
            with pytest.raises(PermissionError):
                await read(paths.state_dir, owner="other", selection_epoch=selected[1])

            review = assistant.review_recent_friction

            def retire_owner(owner, recorder):
                report = review(owner, recorder)
                set_session_user("other")
                return report

            monkeypatch.setattr(assistant, "review_recent_friction", retire_owner)
            with pytest.raises(PermissionError):
                await read(paths.state_dir, **kwargs)
        finally:
            install_flight_recorder(previous)
            await server.close()

    asyncio.run(run())


def test_resident_flight_preview_is_bounded_to_the_current_owner(tmp_path, monkeypatch):
    from bridge import rex_desktop_agent_bridge as desktop_bridge
    from rex.background import desktop_agent
    from rex.identity import get_desktop_owner_snapshot, set_session_user

    monkeypatch.setattr("rex.identity._session_state_path", lambda: tmp_path / "session.json")
    monkeypatch.setattr(desktop_bridge, "runtime_root", lambda: tmp_path)
    set_session_user("owner")
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    vault = InMemoryCredentialVault()
    paths = BackgroundPaths.from_runtime_root(tmp_path)
    channel = desktop_agent.DESKTOP_FLIGHT_PREVIEW_TYPE

    def record(owner, *, events=0):
        context = TurnContext.create(
            user_id=owner,
            source="electron",
            device_id=None,
            scope="user",
            response_mode="screen",
            identity_resolution="explicit",
            authorization=AuthorizationSnapshotRef("policy", "permissions"),
        )

        def answer(observer):
            for _ in range(events):
                observer.emit(
                    EventKind.RESPONSE_PROGRESS,
                    {"stage": "response_builder", "status": "evidence_unavailable"},
                )
            return "private synthetic reply"

        TurnEngine().execute(context, answer)

    async def run():
        server = CoreServer(assistant_factory=_Assistant, paths=paths, serve_desktop_agents=True)
        endpoint = await server.start()
        preview = desktop_agent.preview_resident_flight_recorder
        empty = {"schema": EXPORT_SCHEMA, "enabled": False, "traces": []}
        recorder = FlightRecorder()
        try:
            install_flight_recorder(None)
            assert await preview(paths.state_dir, owner="owner") == empty
            install_flight_recorder(recorder)
            assert await preview(paths.state_dir, owner="owner") == dict(empty, enabled=True)
            record("owner")
            record("owner", events=70)
            record("other")
            expected = recorder.preview_for_owner("owner", explain=True)["traces"][-1]
            assert expected["truncated"] is True
            assert len(expected["events"]) == 64
            expected_preview = dict(empty, enabled=True, traces=[expected])
            assert await preview(paths.state_dir, owner="owner") == expected_preview
            read_fd, write_fd = os.pipe()
            with os.fdopen(read_fd, "rb") as control, os.fdopen(write_fd, "wb"):
                assert (
                    await desktop_bridge._invoke(
                        control, {"user": "owner"}, command="--preview-flight-recorder"
                    )
                    == expected_preview
                )
            with pytest.raises(PermissionError):
                await preview(paths.state_dir, owner="other")
            assert await CoreClient(endpoint).request(
                {"type": channel, "nonce": _CLIENT_NONCE}
            ) == {
                "ok": False,
                "error": "unauthorized",
            }

            selected = get_desktop_owner_snapshot()
            assert selected is not None
            raw_request = ["other", selected[1], "", "", ""]
            reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
            try:
                await _send(writer, {"type": channel, "nonce": _CLIENT_NONCE})
                challenge = await _receive(reader)
                nonce = challenge["nonce"]
                value = vault.get_secret(
                    desktop_agent._KEY_REF,
                    integration="desktop-agent",
                    account=None,
                    slot="runtime-listener",
                )
                assert isinstance(value, str)
                # The trusted client key alone cannot choose an owner.
                await _send(
                    writer,
                    {
                        "request": raw_request,
                        "proof": desktop_agent.desktop_proof(
                            bytes.fromhex(value),
                            "desktop",
                            channel,
                            _CLIENT_NONCE,
                            nonce,
                            raw_request,
                        ),
                    },
                )
                assert await _receive(reader) == {"ok": False, "error": "unauthorized"}
            finally:
                writer.close()
                await writer.wait_closed()

            original = recorder.preview_for_owner

            def retire_owner(owner, *, latest_only=False, explain=False):
                result = original(owner, latest_only=latest_only, explain=explain)
                set_session_user("other")
                return result

            with monkeypatch.context() as patch:
                patch.setattr(recorder, "preview_for_owner", retire_owner)
                with pytest.raises(PermissionError):
                    await preview(paths.state_dir, owner="owner")
            assert await preview(paths.state_dir, owner="other") == dict(
                empty, enabled=True, traces=original("other", explain=True)["traces"]
            )
        finally:
            install_flight_recorder(None)
            await server.close()

    asyncio.run(run())


def test_current_owner_can_read_deferred_advice_without_dispatch(tmp_path, monkeypatch):
    from rex.background import desktop_agent
    from rex.identity import set_session_user

    monkeypatch.setattr("rex.identity._session_state_path", lambda: tmp_path / "session.json")
    set_session_user("owner")
    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)

    engine = SuggestionEngine(tmp_path / "dismissed.json")
    candidate = ProactiveCandidate(
        key="first",
        user_id="owner",
        spoken_text="Selected advice",
        source_ids=("calendar:fixture",),
        freshness_seconds=0,
        confidence=1,
        benefit=1,
        urgency=0,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    deferred = replace(candidate, key="second", spoken_text="Deferred advice", benefit=0.5)
    allowed = True
    retire = False

    def authorize(_: ProactiveCandidate) -> bool:
        if retire:
            set_session_user("other")
        return allowed

    engine.get_contextual_suggestion(
        [candidate, deferred], user_id="owner", still_authorized=authorize
    )
    preferences = ContextPrivacyPreferenceStore(tmp_path / "preferences")
    monkeypatch.setattr(
        "rex.output_routing.runtime.optional_output_in_quiet_hours", lambda _owner: False
    )
    assistant = Assistant.__new__(Assistant)
    assistant._suggestion_engine = engine
    assistant._context_privacy_service = SimpleNamespace(preference_store=preferences)

    async def run():
        nonlocal allowed, retire
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(
            assistant_factory=lambda: assistant, paths=paths, serve_desktop_agents=True
        )
        await server.start()
        try:
            with pytest.raises(PermissionError):
                await review_resident_suggestions(paths.state_dir, owner="other")
            assert await review_resident_suggestions(paths.state_dir, owner="owner") == []
            preferences.set_proactive_assistance(
                owner_user_id="owner", actor_user_id="owner", enabled=True
            )
            assert await review_resident_suggestions(paths.state_dir, owner="owner") == [
                "Deferred advice"
            ]
            assert engine.pending_contextual_text("owner") == "Selected advice"
            preferences.set_proactive_assistance(
                owner_user_id="owner", actor_user_id="owner", enabled=False
            )
            assert await review_resident_suggestions(paths.state_dir, owner="owner") == []
            preferences.set_proactive_assistance(
                owner_user_id="owner", actor_user_id="owner", enabled=True
            )
            retire = True
            with pytest.raises(PermissionError):
                await review_resident_suggestions(paths.state_dir, owner="owner")
            retire = False
            assert await review_resident_suggestions(paths.state_dir, owner="other") == []
            set_session_user("owner")
            allowed = False
            assert await review_resident_suggestions(paths.state_dir, owner="owner") == []
        finally:
            await server.close()

    asyncio.run(run())


def _activation_definition(owner, workspace, case, source):
    from rex.agents.lifecycle import AgentLifecycle
    from rex.permissions import grant_permission

    stage = (
        (AgentLifecycle.REVOKED if source == "paused" else AgentLifecycle.VALIDATED)
        if case == "unapproved"
        else AgentLifecycle(source)
    )
    definition = AgentDefinition(
        agent_id="activation-fixture",
        name="Synthetic activation",
        description="Synthetic description",
        purpose="Synthetic purpose",
        instructions="Synthetic instructions",
        owner_user_id=owner,
        workspace_scope=workspace,
        lifecycle_status=stage,
        capability_bindings=(
            {
                "capability_id": (
                    "missing-capability" if case == "missing-reference" else "time_now"
                ),
                "effect": "allow",
            },
        ),
        model_policy={
            "allowed_providers": ["transformers"],
            "allowed_models": ["local-a", "local-b"],
        },
    )
    memory = procedure = fingerprint = None
    if case.startswith("procedure-"):
        from rex.actions.lifecycle import lifecycle_from_legacy_status
        from rex.capabilities.registry import procedure_dependency_fingerprint
        from rex.procedural_memory import ProceduralMemory, ProcedureDefinition, ProcedureScope
        from rex.tools.registry import get_default_registry
        from tests.procedure_fixtures import seed_verified_procedure

        card = get_default_registry().capability_registry.procedure_read_dependencies()["time_now"]
        fingerprint = procedure_dependency_fingerprint([card])
        assert fingerprint is not None
        memory = ProceduralMemory()
        procedure = seed_verified_procedure(
            memory,
            lifecycle_from_legacy_status("verified", action_id="fixture-read"),
            ProcedureDefinition(
                name="Private fixture procedure",
                capabilities=(card.id,),
                required_permissions=("ha_control",),
                version="1",
                dependency_fingerprint=fingerprint,
                steps=(card.id,),
            ),
            owner_id=owner,
            scope=ProcedureScope.USER,
        )
        grant_permission(owner, "ha_control")
        definition = replace(definition, skill_refs=(f"{procedure.procedure_id}@1",))
        if case == "procedure-allowance-missing":
            definition = replace(definition, capability_bindings=())
    return definition, memory, procedure, fingerprint


def _activation_assistant(monkeypatch, case, definition, memory, procedure, fingerprint):
    from rex.actions.lifecycle import lifecycle_from_legacy_status
    from rex.permissions import revoke_permission, set_agent_workspace_grant

    owner = definition.owner_user_id
    workspace = definition.workspace_scope
    observation = SimpleNamespace(visit_open=True, probes=0)
    model_name = "local-b" if case == "route-changed" else "local-a"

    if case == "procedure-refresh-replaces-route":
        from rex.agents import policy

        resolve_references = policy.resolve_agent_references

        def replace_route_after_refresh(*args, **kwargs):
            nonlocal model_name
            records = resolve_references(*args, **kwargs)
            if observation.probes:
                assert records == (procedure,)
                model_name = "local-b"
            return records

        monkeypatch.setattr(policy, "resolve_agent_references", replace_route_after_refresh)

    def resident_state():
        observation.probes += 1
        if case == "retired":
            observation.visit_open = False
        elif case in {"grant-revoked", "grant-replaced"}:
            set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=False)
            if case == "grant-replaced":
                set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)
        elif case == "procedure-grant-revoked":
            revoke_permission(owner, "ha_control")
        elif case == "procedure-revalidated":
            refreshed = memory.revalidate(
                procedure.procedure_id,
                requester_user_id=owner,
                outcome=lifecycle_from_legacy_status("verified", action_id="fresh-fixture-read"),
                dependency_fingerprint=fingerprint,
            )
            assert refreshed.version == procedure.version
            assert refreshed != procedure
        return case if case in {"cold", "busy"} else "ready"

    def get_config(*, reload=False):
        assert reload
        return SimpleNamespace(
            llm=SimpleNamespace(llm_provider="transformers"),
            llm_model=model_name,
            llm_routing_mode="local_only",
        )

    def active_model_name():
        if case == "retired-during-model-name":
            observation.visit_open = False
        return "local-a"

    monkeypatch.setattr("rex.config.load_config", get_config)
    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")
    assistant._llm = SimpleNamespace(
        provider="transformers",
        active_model_name=active_model_name,
        agent_model_resident_state=resident_state,
    )
    return assistant, observation


def _revoke_after_activation(monkeypatch, definitions, definition):
    from rex.agents.lifecycle import AgentLifecycle

    owner = definition.owner_user_id

    def revoke_after_activation(_logger, _entry):
        current = definitions.get(owner, definition.agent_id, actor_user_id=owner)
        assert current.lifecycle_status is AgentLifecycle.ACTIVE
        definitions.restrict_definition(
            current,
            actor_user_id=owner,
            confirmed_revision=definition_revision(current),
            target_status=AgentLifecycle.REVOKED,
            authorize=lambda: True,
        )

    monkeypatch.setattr("rex.audit.AuditLogger.log", revoke_after_activation)


def _activate_through_core(
    tmp_path,
    monkeypatch,
    assistant,
    definition,
    case,
    preview,
    revision,
    workspace_revision,
    digest,
):
    from rex.background import desktop_agent
    from rex.permissions import read_agent_workspace_grant_revision, set_agent_workspace_grant

    owner = definition.owner_user_id
    workspace = definition.workspace_scope
    vault = InMemoryCredentialVault()
    owner_visit = (owner, "visit-1")
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    monkeypatch.setattr(desktop_agent, "get_desktop_owner_snapshot", lambda: owner_visit)

    async def activate_through_core():
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(
            assistant_factory=lambda: assistant,
            paths=paths,
            desktop_agent_key=desktop_agent.provision_desktop_listener_key(paths.state_dir),
            read_desktop_owner=lambda: owner_visit,
        )
        await server.start()
        try:
            if preview:
                return await desktop_agent.inspect_resident_agent_model(
                    paths.state_dir,
                    owner=owner,
                    agent=definition.agent_id,
                    workspace=workspace,
                    revision=revision,
                )
            if case == "ready":
                set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=False)
                set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)
                assert (
                    await desktop_agent.activate_resident_agent_draft(
                        paths.state_dir,
                        owner=owner,
                        agent=definition.agent_id,
                        workspace=workspace,
                        confirmed_activation=digest,
                    )
                    == "draft_conflict"
                )
                new_revision = read_agent_workspace_grant_revision(owner, workspace)
                assert new_revision is not None and new_revision != workspace_revision
                current_digest = activation_review_digest(revision, new_revision)
            else:
                current_digest = digest
            first = await desktop_agent.activate_resident_agent_draft(
                paths.state_dir,
                owner=owner,
                agent=definition.agent_id,
                workspace=workspace,
                confirmed_activation=current_digest,
            )
            assert (
                await desktop_agent.activate_resident_agent_draft(
                    paths.state_dir,
                    owner=owner,
                    agent=definition.agent_id,
                    workspace=workspace,
                    confirmed_activation=current_digest,
                )
                == "draft_conflict"
            )
            return first
        finally:
            await server.close()

    return asyncio.run(activate_through_core())


def _assert_activation_preview(case, actual, saved, definition):
    assert saved == definition
    assert actual == (
        "ready"
        if case in {"ready", "procedure-current", "replaced-during-audit"}
        else (
            "draft_conflict"
            if case
            in {
                "retired",
                "grant-revoked",
                "grant-replaced",
                "retired-during-model-name",
                "stale",
                "unapproved",
            }
            else "route_unavailable"
        )
    )


def _assert_saved_activation(case, actual, saved, definition, procedure):
    from rex.agents.lifecycle import AgentLifecycle

    assert actual == "activated"
    assert saved is not None
    provenance = definition.provenance
    if case == "procedure-current":
        provenance = {
            **provenance,
            ACTIVE_PROCEDURE_REVIEW: procedure_context_revision((procedure,)),
        }
    assert saved == replace(
        definition,
        lifecycle_status=AgentLifecycle.ACTIVE,
        updated_at=saved.updated_at,
        provenance=provenance,
    )


def _assert_blocked_activation(case, actual, saved, definition):
    from rex.agents.lifecycle import AgentLifecycle

    if case == "replaced-during-audit":
        assert actual == "draft_conflict"
        assert saved.lifecycle_status is AgentLifecycle.REVOKED
    else:
        assert saved == definition
        assert actual == (
            "draft_conflict"
            if case
            in {
                "retired",
                "grant-revoked",
                "grant-replaced",
                "retired-during-model-name",
                "stale",
                "unapproved",
            }
            else "activation_blocked"
        )


@pytest.mark.parametrize(
    "case",
    [
        "ready",
        "cold",
        "busy",
        "route-changed",
        "missing-reference",
        "retired",
        "grant-revoked",
        "grant-replaced",
        "retired-during-model-name",
        "procedure-allowance-missing",
        "procedure-current",
        "procedure-grant-revoked",
        "procedure-revalidated",
        "procedure-refresh-replaces-route",
        "replaced-during-audit",
        "stale",
        "unapproved",
    ],
)
@pytest.mark.parametrize(
    "source,preview",
    [("approved", False), ("paused", False), ("approved", True), ("paused", True)],
)
def test_resident_activation_requires_exact_revision_and_live_readiness(
    tmp_path, monkeypatch, case, source, preview
):
    from rex.permissions import (
        read_agent_workspace_grant_revision,
        set_agent_workspace_grant,
    )

    owner = "owner"
    workspace = "private-scope"
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "users.db")
    definitions = AgentDefinitionStore()
    definition, memory, procedure, fingerprint = _activation_definition(
        owner, workspace, case, source
    )
    definitions.save(definition, actor_user_id=owner)
    set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)
    assistant, observation = _activation_assistant(
        monkeypatch, case, definition, memory, procedure, fingerprint
    )
    if case == "replaced-during-audit":
        _revoke_after_activation(monkeypatch, definitions, definition)
    revision = "0" * 64 if case == "stale" else definition_revision(definition)
    workspace_revision = read_agent_workspace_grant_revision(owner, workspace)
    assert workspace_revision is not None
    digest = activation_review_digest(
        revision, workspace_revision, (procedure,) if case.startswith("procedure-") else ()
    )
    args = {
        "owner": owner,
        "agent_id": definition.agent_id,
        "workspace_scope": workspace,
        "is_current_visit": lambda: observation.visit_open,
    }
    with pytest.raises(PermissionError):
        assistant.activate_confirmed_agent_draft(
            **(args | {"owner": "other"}), confirmed_activation=digest
        )
    if case in {"ready", "replaced-during-audit"}:
        actual = _activate_through_core(
            tmp_path,
            monkeypatch,
            assistant,
            definition,
            case,
            preview,
            revision,
            workspace_revision,
            digest,
        )
    elif preview:
        actual = assistant.inspect_agent_draft_model(**args, revision=revision)
    else:
        actual = assistant.activate_confirmed_agent_draft(**args, confirmed_activation=digest)
    saved = definitions.get(owner, definition.agent_id, actor_user_id=owner)
    if preview:
        _assert_activation_preview(case, actual, saved, definition)
    elif case in {"ready", "procedure-current"}:
        _assert_saved_activation(case, actual, saved, definition, procedure)
        assert (
            assistant.activate_confirmed_agent_draft(**args, confirmed_activation=digest)
            == "draft_conflict"
        )
    else:
        _assert_blocked_activation(case, actual, saved, definition)
    probes = observation.probes
    assert probes == (
        1
        if case
        in {
            "ready",
            "cold",
            "busy",
            "retired",
            "grant-revoked",
            "grant-replaced",
            "procedure-current",
            "procedure-grant-revoked",
            "procedure-revalidated",
            "procedure-refresh-replaces-route",
            "replaced-during-audit",
        }
        else 0
    )


@pytest.mark.parametrize("source", ["approved", "paused"])
@pytest.mark.parametrize("replace_during", ["configured route", "resident route"])
def test_resident_activation_preview_stops_observing_replaced_definition(
    tmp_path, monkeypatch, source, replace_during
):
    from rex.agents.lifecycle import AgentLifecycle
    from rex.permissions import set_agent_workspace_grant

    owner, workspace = "owner", "private-scope"
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "users.db")
    definitions = AgentDefinitionStore()
    definition = AgentDefinition(
        agent_id="activation-fixture",
        name="Synthetic activation",
        description="Synthetic description",
        purpose="Synthetic purpose",
        instructions="Synthetic instructions",
        owner_user_id=owner,
        workspace_scope=workspace,
        lifecycle_status=AgentLifecycle(source),
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["local-a"]},
    )
    definitions.save(definition, actor_user_id=owner)
    set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)
    replacement = replace(definition, name="Changed")
    reads = []

    def get_config(*, reload=False):
        assert reload
        reads.append("configured route")
        if replace_during == "configured route":
            definitions.save(replacement, actor_user_id=owner)
        return SimpleNamespace(
            llm=SimpleNamespace(llm_provider="transformers"),
            llm_model="local-a",
            llm_routing_mode="local_only",
        )

    def active_model_name():
        reads.append("resident route")
        if replace_during == "resident route":
            definitions.save(replacement, actor_user_id=owner)
        return "local-a"

    def resident_state():
        reads.append("resident state")
        return "ready"

    monkeypatch.setattr("rex.config.load_config", get_config)
    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")
    assistant._llm = SimpleNamespace(
        provider="transformers",
        active_model_name=active_model_name,
        agent_model_resident_state=resident_state,
    )
    assert (
        assistant.inspect_agent_draft_model(
            owner=owner,
            agent_id=definition.agent_id,
            workspace_scope=workspace,
            revision=definition_revision(definition),
            is_current_visit=lambda: True,
        )
        == "draft_conflict"
    )
    assert reads == (
        ["configured route"]
        if replace_during == "configured route"
        else ["configured route", "resident route"]
    )
    assert definitions.get(owner, definition.agent_id, actor_user_id=owner) == replacement


@pytest.mark.parametrize("operation", ["inspect", "activate"])
@pytest.mark.parametrize("retire_at", ["path check", "read"])
def test_resident_draft_reads_require_live_authority(tmp_path, monkeypatch, operation, retire_at):
    from rex.agents.lifecycle import AgentLifecycle
    from rex.permissions import set_agent_workspace_grant

    owner, workspace = "owner", "private-scope"
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "users.db")
    definitions = AgentDefinitionStore()
    definition = AgentDefinition(
        agent_id="resident-fixture",
        name="Synthetic agent",
        description="Synthetic description",
        purpose="Synthetic purpose",
        instructions="Synthetic instructions",
        owner_user_id=owner,
        workspace_scope=workspace,
        lifecycle_status=(
            AgentLifecycle.DRAFT if operation == "inspect" else AgentLifecycle.APPROVED
        ),
    )
    definitions.save(definition, actor_user_id=owner)
    set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)
    target = definitions.path_for(owner, definition.agent_id)
    original = target.read_bytes()
    visit_open = True
    opens = []
    check_path = AgentDefinitionStore._check_path
    read_text = Path.read_text

    def retire_on_path_check(store, path):
        nonlocal visit_open
        check_path(store, path)
        if path == target and retire_at == "path check":
            visit_open = False

    def retire_on_read(path, *args, **kwargs):
        nonlocal visit_open
        if path == target:
            opens.append(visit_open)
            if retire_at == "read":
                visit_open = False
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(AgentDefinitionStore, "_check_path", retire_on_path_check)
    monkeypatch.setattr(Path, "read_text", retire_on_read)
    assistant = Assistant.__new__(Assistant)
    selection = {
        "owner": owner,
        "workspace_scope": workspace,
        "agent_id": definition.agent_id,
        "is_current_visit": lambda: visit_open,
    }
    revision = definition_revision(definition)

    with pytest.raises(PermissionError, match="workspace access is unavailable"):
        if operation == "inspect":
            assistant.inspect_agent_draft_model(**selection, revision=revision)
        else:
            assistant.activate_confirmed_agent_draft(**selection, confirmed_activation="a" * 64)

    assert opens == ([True] if retire_at == "read" else [])
    assert target.read_bytes() == original


@pytest.mark.parametrize("case", ["wrong-channel-proof", "owner-retired", "disconnect", "timeout"])
def test_activation_channel_rejects_unbound_or_retired_visits(tmp_path, monkeypatch, case):
    from rex.background import core_server, desktop_agent

    if case == "timeout":
        monkeypatch.setattr(core_server, "DESKTOP_PROOF_TIMEOUT", 0.5)

    async def run():
        from time import monotonic

        started = asyncio.Event()
        stopped = threading.Event()
        loop = asyncio.get_running_loop()
        survived = []

        def activation(**request):
            loop.call_soon_threadsafe(started.set)
            deadline = monotonic() + 2
            while request["is_current_visit"]() and monotonic() < deadline:
                stopped.wait(0.005)
            survived.append(request["is_current_visit"]())
            stopped.set()
            return "activated"

        server = _server(
            tmp_path,
            SimpleNamespace(activate_confirmed_agent_draft=activation),
            lambda: ("owner", "current-visit"),
        )
        endpoint = await server.start()
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        channel = desktop_agent.DESKTOP_AGENT_ACTIVATE_TYPE
        try:
            await _send(writer, {"type": channel, "nonce": _CLIENT_NONCE})
            challenge = await _receive(reader)
            nonce = challenge["nonce"]
            assert challenge["proof"] == _proof("core", channel, _CLIENT_NONCE, nonce)
            request = [
                "owner",
                "visit-1" if case == "owner-retired" else "current-visit",
                "example-agent",
                "private-scope",
                "a" * 64,
            ]
            proof_channel = (
                desktop_agent.DESKTOP_AGENT_MODEL_TYPE if case == "wrong-channel-proof" else channel
            )
            await _send(
                writer,
                {
                    "request": request,
                    "proof": _proof("desktop", proof_channel, _CLIENT_NONCE, nonce, request),
                },
            )
            if case in {"wrong-channel-proof", "owner-retired"}:
                assert await _receive(reader) == {"ok": False, "error": "unauthorized"}
                assert not started.is_set()
            else:
                await asyncio.wait_for(started.wait(), 2)
                if case == "disconnect":
                    writer.close()
                    await writer.wait_closed()
                else:
                    assert await _receive(reader) == {"ok": False, "error": "unauthorized"}
                assert await asyncio.to_thread(stopped.wait, 2)
                assert survived == [False]
        finally:
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


def test_model_observation_retires_worker_before_timeout_reply(tmp_path, monkeypatch):
    from rex.background import core_server, desktop_agent

    monkeypatch.setattr(core_server, "DESKTOP_PROOF_TIMEOUT", 0.5)
    original_error = core_server._send_core_error

    async def run():
        loop = asyncio.get_running_loop()
        sending_error = asyncio.Event()
        release_reply = asyncio.Event()
        release_worker = threading.Event()
        observation = loop.create_future()

        def inspect(**request):
            initially_current = request["is_current_visit"]()
            if release_worker.wait(2):
                still_current = request["is_current_visit"]()
                loop.call_soon_threadsafe(
                    observation.set_result, (initially_current, still_current)
                )
            return "ready"

        async def hold_error(writer):
            sending_error.set()
            await release_reply.wait()
            await original_error(writer)

        monkeypatch.setattr(core_server, "_send_core_error", hold_error)
        server = _server(
            tmp_path,
            SimpleNamespace(inspect_agent_draft_model=inspect),
            lambda: ("owner", "visit-1"),
        )
        endpoint = await server.start()
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        try:
            channel = desktop_agent.DESKTOP_AGENT_MODEL_TYPE
            await _send(writer, {"type": channel, "nonce": _CLIENT_NONCE})
            challenge = await _receive(reader)
            nonce = challenge["nonce"]
            request = [*_REQUEST[:-1], "a" * 64]
            await _send(
                writer,
                {
                    "request": request,
                    "proof": _proof("desktop", channel, _CLIENT_NONCE, nonce, request),
                },
            )
            await asyncio.wait_for(sending_error.wait(), 2)
            release_worker.set()
            assert await asyncio.wait_for(asyncio.shield(observation), 2) == (True, False)
            release_reply.set()
            assert await _receive(reader) == {"ok": False, "error": "core_error"}
        finally:
            release_worker.set()
            release_reply.set()
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


def test_resident_model_review_observes_exact_private_draft(tmp_path, monkeypatch):
    from rex.background import desktop_agent
    from rex.llm_client import LanguageModel, TransformersStrategy
    from rex.permissions import set_agent_workspace_grant

    owner = ("owner", "visit-1")
    configured_model = "synthetic"

    def get_config(*, reload=False):
        assert reload
        return SimpleNamespace(
            llm=SimpleNamespace(llm_provider="transformers"),
            llm_model=configured_model,
            llm_routing_mode="local_only",
        )

    monkeypatch.setattr("rex.config.load_config", get_config)
    monkeypatch.setattr(desktop_agent, "get_desktop_owner_snapshot", lambda: owner)
    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "users.db")
    definitions = AgentDefinitionStore()
    draft = AgentDefinition(
        agent_id="example-agent",
        name="Synthetic model review",
        description="Synthetic description",
        purpose="Synthetic purpose",
        instructions="Synthetic instructions",
        owner_user_id="owner",
        workspace_scope="private-scope",
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["synthetic"]},
    )
    definitions.save(draft, actor_user_id="owner")
    set_agent_workspace_grant("owner", "private-scope", actor_user_id="owner", allowed=True)

    now = [0.0]
    manager = WarmRuntimeManager(max_cost_mb=10, clock=lambda: now[0])
    manager.register(WarmComponentSpec("component", object, idle_timeout_s=10))
    strategy = TransformersStrategy.__new__(TransformersStrategy)
    strategy._warm_manager = manager
    strategy._warm_component_name = "component"
    model = LanguageModel.__new__(LanguageModel)
    model.provider = "transformers"
    model.model_name = "synthetic"
    model.strategy = strategy
    assistant = Assistant.__new__(Assistant)
    assistant._llm = model
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")

    async def run():
        nonlocal configured_model
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        server = CoreServer(
            assistant_factory=lambda: assistant,
            paths=paths,
            desktop_agent_key=desktop_agent.provision_desktop_listener_key(paths.state_dir),
            read_desktop_owner=lambda: owner,
        )
        endpoint = await server.start()

        async def inspect(current=draft):
            return await desktop_agent.inspect_resident_agent_model(
                paths.state_dir,
                owner="owner",
                agent=current.agent_id,
                workspace=current.workspace_scope,
                revision=definition_revision(current),
            )

        try:
            assert (
                await CoreClient(endpoint).request(
                    {"type": desktop_agent.DESKTOP_AGENT_MODEL_TYPE, "nonce": _CLIENT_NONCE}
                )
            )["ok"] is False
            assert await inspect() == "cold"
            assert manager.status("component").load_count == 0
            assert manager.warm("component")
            now[0] = 5.0
            assert await inspect() == "ready"
            configured_model = "other-local"
            assert await inspect() == "route_unavailable"
            configured_model = "synthetic"
            observe_resident_state = model.agent_model_resident_state

            def change_route_during_observation():
                nonlocal configured_model
                configured_model = "other-local"
                return observe_resident_state()

            with monkeypatch.context() as patch:
                patch.setattr(model, "agent_model_resident_state", change_route_during_observation)
                assert await inspect() == "route_unavailable"
            configured_model = "synthetic"
            lease = manager.try_acquire_resident("component")
            assert lease is not None
            with lease:
                assert await inspect() == "busy"
            now[0] = 14.0
            assert await inspect() == "ready"
            now[0] = 16.0
            assert manager.evict_idle() == ["component"]
            assert await inspect() == "cold"
            edited = definitions.save(replace(draft, name="Changed"), actor_user_id="owner")
            assert await inspect() == "draft_conflict"
            model.model_name = "outside-allowlist"
            assert await inspect(edited) == "route_unavailable"
            set_agent_workspace_grant(
                "owner", "private-scope", actor_user_id="owner", allowed=False
            )
            with pytest.raises(PermissionError):
                await inspect(edited)
            set_agent_workspace_grant("owner", "private-scope", actor_user_id="owner", allowed=True)
            model.model_name = "synthetic"

            def retire_owner_during_probe():
                nonlocal owner
                owner = ("other", "visit-2")
                return "ready"

            monkeypatch.setattr(model, "agent_model_resident_state", retire_owner_during_probe)
            with pytest.raises(PermissionError):
                await inspect(edited)
        finally:
            await server.close()

    asyncio.run(run())


def test_desktop_owner_epoch_changes_when_a_user_returns_at_the_same_file_timestamp(
    tmp_path, monkeypatch
):
    from rex.identity import clear_session_user, get_desktop_owner_snapshot, set_session_user

    session = tmp_path / "session.json"
    monkeypatch.setattr("rex.identity._session_state_path", lambda: session)
    set_session_user("owner-a")
    original = get_desktop_owner_snapshot()
    stat = session.stat()
    set_session_user("owner-b")
    set_session_user("owner-a")
    os.utime(session, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    returned = get_desktop_owner_snapshot()
    assert original is not None and returned is not None
    assert original[0] == returned[0] == "owner-a"
    assert original[1] != returned[1]
    clear_session_user()
    assert get_desktop_owner_snapshot() is None


def test_client_rejects_spoofed_core_before_sending_user_text(tmp_path, monkeypatch):
    from rex.background import desktop_agent

    vault = InMemoryCredentialVault()
    monkeypatch.setattr(desktop_agent, "_desktop_vault", lambda _: vault)
    monkeypatch.setattr(desktop_agent, "get_desktop_owner_snapshot", lambda: ("owner", "visit-1"))
    desktop_agent.provision_desktop_listener_key(tmp_path)

    async def run():
        received = asyncio.get_running_loop().create_future()

        async def spoof(reader, writer):
            try:
                assert (await _receive(reader))["type"] == "desktop_agent"
                await _send(writer, {"ok": True, "nonce": "2" * 64, "proof": "3" * 64})
                received.set_result(await reader.read())
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(spoof, "127.0.0.1")
        port = server.sockets[0].getsockname()[1]
        (tmp_path / "core-endpoint.json").write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "pid": 1, "token": "v" * 32}),
            encoding="utf-8",
        )
        async with server:
            with pytest.raises(PermissionError):
                await invoke_resident_desktop_agent(
                    tmp_path,
                    owner="owner",
                    agent="example-agent",
                    workspace="private-scope",
                    transcript="synthetic canary",
                )
            assert await asyncio.wait_for(received, 2) == b""

    asyncio.run(run())


def test_vault_failure_disables_desktop_channel_without_disabling_voice(tmp_path, monkeypatch):
    def failed_vault(_):
        raise OSError("sensitive synthetic failure")

    monkeypatch.setattr("rex.background.desktop_agent._desktop_vault", failed_vault)

    async def run():
        server = CoreServer(
            assistant_factory=_Assistant,
            paths=BackgroundPaths.from_runtime_root(tmp_path),
            serve_desktop_agents=True,
        )
        endpoint = await server.start()
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        try:
            assert (await CoreClient(endpoint).health())["ok"]
            await _send(writer, {"type": "desktop_agent", "nonce": _CLIENT_NONCE})
            assert await _receive(reader) == {"ok": False, "error": "unauthorized"}
        finally:
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


@pytest.mark.parametrize("retire", ["disconnect", "owner-switch", "visit-replaced", "core-close"])
def test_desktop_agent_withholds_results_when_visit_retires(tmp_path: Path, retire):
    async def run():
        owner = ("owner", "visit-1")
        assistant = _Assistant()
        server = _server(tmp_path, assistant, lambda: owner)
        endpoint = await server.start()
        reader, writer, nonce = await _connect(endpoint)
        try:
            await _invoke(writer, nonce)
            await asyncio.wait_for(assistant.started.wait(), 2)
            if retire == "disconnect":
                writer.close()
            elif retire == "core-close":
                await server.close()
            else:
                owner = ("other" if retire == "owner-switch" else "owner", "visit-2")
            await asyncio.wait_for(assistant.cancelled.wait(), 2)
            response = await _receive(reader)
            assert response is None or response == {"ok": False, "error": "unauthorized"}
            [(context, _)] = assistant.calls
            assert context.cancellation.cancelled
        finally:
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())


def test_desktop_agent_foreground_covers_retired_visit_worker(tmp_path: Path):
    async def run():
        owner = ("owner", "visit-1")
        paths = BackgroundPaths.from_runtime_root(tmp_path)
        foreground = ForegroundActivity(paths.state_dir)
        idle = foreground.capture_idle()
        assert idle is not None
        worker_started = asyncio.Event()
        release_worker = threading.Event()
        loop = asyncio.get_running_loop()

        def local_inference() -> None:
            loop.call_soon_threadsafe(worker_started.set)
            release_worker.wait(timeout=5)

        class Assistant:
            async def invoke_desktop_agent(self, context, **kwargs):
                await foreground_to_thread(local_inference)
                return SimpleNamespace(status=AgentRunStatus.COMPLETED), "synthetic result"

        server = CoreServer(
            assistant_factory=Assistant,
            paths=paths,
            desktop_agent_key=_KEY,
            read_desktop_owner=lambda: owner,
            track_foreground=True,
        )
        endpoint = await server.start()
        reader, writer, nonce = await _connect(endpoint)
        try:
            assert idle()
            await _invoke(writer, nonce)
            await asyncio.wait_for(worker_started.wait(), 2)
            assert not idle() and foreground.capture_idle() is None
            owner = ("owner", "visit-2")
            assert await _receive(reader) == {"ok": False, "error": "unauthorized"}
            assert foreground.capture_idle() is None
            release_worker.set()
            async with asyncio.timeout(2):
                while foreground.capture_idle() is None:
                    await asyncio.sleep(0.01)
        finally:
            release_worker.set()
            writer.close()
            await writer.wait_closed()
            await server.close()

    asyncio.run(run())
