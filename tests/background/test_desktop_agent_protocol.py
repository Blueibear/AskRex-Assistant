"""Synthetic loopback checks for the resident desktop agent boundary."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from rex.agents.definition import AgentDefinition
from rex.agents.run import AgentRunStatus
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.assistant import Assistant
from rex.background.core_client import CoreClient
from rex.background.core_server import CoreServer
from rex.background.desktop_agent import invoke_resident_desktop_agent, review_resident_suggestions
from rex.background.paths import BackgroundPaths
from rex.context.privacy import ContextPrivacyPreferenceStore
from rex.credential_vault import InMemoryCredentialVault
from rex.proactivity.models import ProactiveCandidate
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
        "procedure-grant-revoked",
        "stale",
        "unapproved",
    ],
)
@pytest.mark.parametrize("source", ["approved", "paused"])
def test_resident_activation_requires_exact_revision_and_live_readiness(
    tmp_path, monkeypatch, case, source
):
    from rex.agents.lifecycle import AgentLifecycle
    from rex.permissions import grant_permission, revoke_permission, set_agent_workspace_grant

    owner = "owner"
    workspace = "private-scope"
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "users.db")
    definitions = AgentDefinitionStore()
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
    if case == "procedure-grant-revoked":
        from rex.actions.lifecycle import lifecycle_from_legacy_status
        from rex.capabilities.registry import procedure_dependency_fingerprint
        from rex.procedural_memory import ProceduralMemory, ProcedureDefinition, ProcedureScope
        from rex.tools.registry import get_default_registry
        from tests.procedure_fixtures import seed_verified_procedure

        card = get_default_registry().capability_registry.procedure_read_dependencies()["time_now"]
        fingerprint = procedure_dependency_fingerprint([card])
        assert fingerprint is not None
        procedure = seed_verified_procedure(
            ProceduralMemory(),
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
    definitions.save(definition, actor_user_id=owner)
    set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=True)
    visit_open = True
    probes = 0

    def resident_state():
        nonlocal visit_open, probes
        probes += 1
        if case == "retired":
            visit_open = False
        elif case == "grant-revoked":
            set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=False)
        elif case == "procedure-grant-revoked":
            revoke_permission(owner, "ha_control")
        return case if case in {"cold", "busy"} else "ready"

    def get_config(*, reload=False):
        assert reload
        return SimpleNamespace(
            llm=SimpleNamespace(llm_provider="transformers"),
            llm_model="local-b" if case == "route-changed" else "local-a",
            llm_routing_mode="local_only",
        )

    monkeypatch.setattr("rex.config.load_config", get_config)
    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")
    assistant._llm = SimpleNamespace(
        provider="transformers",
        active_model_name=lambda: "local-a",
        agent_model_resident_state=resident_state,
    )
    args = {
        "owner": owner,
        "agent_id": definition.agent_id,
        "workspace_scope": workspace,
        "confirmed_revision": "0" * 64 if case == "stale" else definition_revision(definition),
        "is_current_visit": lambda: visit_open,
    }
    with pytest.raises(PermissionError):
        assistant.activate_confirmed_agent_draft(**(args | {"owner": "other"}))
    if case == "ready":
        from rex.background import desktop_agent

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
                first = await desktop_agent.activate_resident_agent_draft(
                    paths.state_dir,
                    owner=owner,
                    agent=definition.agent_id,
                    workspace=workspace,
                    confirmed_revision=args["confirmed_revision"],
                )
                assert (
                    await desktop_agent.activate_resident_agent_draft(
                        paths.state_dir,
                        owner=owner,
                        agent=definition.agent_id,
                        workspace=workspace,
                        confirmed_revision=args["confirmed_revision"],
                    )
                    == "draft_conflict"
                )
                return first
            finally:
                await server.close()

        actual = asyncio.run(activate_through_core())
    else:
        actual = assistant.activate_confirmed_agent_draft(**args)
    saved = definitions.get(owner, definition.agent_id, actor_user_id=owner)
    if case == "ready":
        assert actual == "activated"
        assert saved == replace(
            definition, lifecycle_status=AgentLifecycle.ACTIVE, updated_at=saved.updated_at
        )
        assert assistant.activate_confirmed_agent_draft(**args) == "draft_conflict"
    else:
        assert saved == definition
        assert actual == (
            "draft_conflict"
            if case in {"retired", "grant-revoked", "stale", "unapproved"}
            else "activation_blocked"
        )
    assert probes == (
        1
        if case in {"ready", "cold", "busy", "retired", "grant-revoked", "procedure-grant-revoked"}
        else 0
    )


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
            assistant.activate_confirmed_agent_draft(**selection, confirmed_revision=revision)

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


def test_resident_model_review_observes_exact_private_draft(tmp_path, monkeypatch):
    from rex.background import desktop_agent
    from rex.llm_client import LanguageModel, TransformersStrategy
    from rex.permissions import set_agent_workspace_grant

    owner = ("owner", "visit-1")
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
