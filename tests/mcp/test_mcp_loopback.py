"""Exercise catalog-only network I/O on a dedicated synthetic loopback port."""

import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from bridge.rex_agent_workspaces_bridge import manage_workspaces
from rex.mcp import (
    McpCancelledError,
    McpProtocolError,
    McpServerDefinition,
    McpTimeoutError,
    loopback,
)
from rex.mcp.loopback import discover_loopback_catalog
from rex.mcp.store import McpServerDefinitionStore
from rex.permissions import set_agent_workspace_grant


@contextmanager
def _fixture(reply, *, timeout=2):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def handle_request(self):
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size)) if size else None
            requests.append((self.command, self.path, body, self.headers))
            try:
                reply(self, body)
            except (ConnectionError, OSError):
                pass  # A bounded client may leave as soon as its deadline or limit is exceeded.

        do_POST = handle_request
        do_DELETE = handle_request
        do_GET = handle_request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.02), daemon=True
        )
        thread.start()
        try:
            draft = McpServerDefinition(
                "fixture",
                "alice",
                workspace_scope="demo",
                endpoint=f"http://127.0.0.1:{server.server_port}/mcp",
                max_message_bytes=1024,
                request_timeout_seconds=timeout,
            )
            yield draft, requests
        finally:
            server.shutdown()
            thread.join(timeout=1)


def _result(request_id, **result):
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode()


def _reply(handler, body=b"", *, status=200, media_type="application/json", headers=()):
    handler.send_response(status)
    handler.send_header("Content-Type", media_type)
    handler.send_header("Content-Length", str(len(body)))
    for name, value in headers:
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(body)


@pytest.mark.parametrize("case", ["ready", "retired", "revoked", "replaced"])
def test_desktop_catalog_review_process_uses_live_authority_and_read_only_projection(
    tmp_path, monkeypatch, case
):
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path / "household"))
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    started = threading.Event()
    release = threading.Event()

    def reply(handler, body):
        started.set()
        if case != "ready":
            assert release.wait(5)
        _reply(
            handler,
            _result(
                body["id"],
                tools=[
                    {
                        "name": "fixture",
                        "description": "private canary",
                        "inputSchema": {"type": "object"},
                    },
                    {"name": "rejected"},
                ],
            ),
        )

    with _fixture(reply, timeout=30) as (draft, requests):
        target = {"actor_user_id": "alice", "workspace_scope": "demo"}
        store = McpServerDefinitionStore()
        store.save(draft, **target)
        set_agent_workspace_grant("alice", "demo", actor_user_id="alice", allowed=True)
        payload = {
            "user": "alice",
            "data_scope": "private",
            "session_id": "8993fab2-df86-4ab3-9552-1984b125c89a",
            "action": "list_mcp_drafts",
            "workspace": "demo",
        }
        if case == "ready":
            with subprocess.Popen(
                [sys.executable, "-m", "bridge.rex_agent_workspaces_bridge", "--list-mcp-drafts"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as child:
                assert child.stdin is not None
                try:
                    child.stdin.write(json.dumps(payload).encode() + b"\n")
                    child.stdin.flush()
                    assert child.wait(5) == 0
                    stdout, stderr = child.communicate(timeout=1)
                finally:
                    if child.poll() is None:
                        child.kill()
            assert not stderr
            inventory = json.loads(stdout)
        else:
            inventory = manage_workspaces(payload, visit_open=lambda: True)
        (listed,) = inventory["drafts"]
        payload.update(
            action="review_mcp_catalog", server_id="fixture", draft_revision=listed["revision"]
        )
        if case == "replaced":
            store.save(replace(draft, max_message_bytes=2048), **target)
        with subprocess.Popen(
            [sys.executable, "-m", "bridge.rex_agent_workspaces_bridge", "--review-mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            assert child.stdin is not None
            try:
                child.stdin.write(json.dumps(payload).encode() + b"\n")
                child.stdin.flush()
                if case in {"retired", "revoked"}:
                    assert started.wait(5)
                    if case == "retired":
                        child.stdin.close()
                        child.stdin = None
                        # The peer is still waiting when the child exits.
                    else:
                        set_agent_workspace_grant(
                            "alice", "demo", actor_user_id="alice", allowed=False
                        )
                        release.set()
                assert child.wait(5) == (0 if case == "ready" else 1)
                stdout, stderr = child.communicate(timeout=1)
            finally:
                release.set()
                if child.poll() is None:
                    child.kill()
        assert not stderr
        if case == "ready":
            assert json.loads(stdout) == {
                "status": "mcp_catalog_ready",
                "tools": ["fixture"],
                "rejected": 1,
            }
        else:
            assert json.loads(stdout) == {"status": "unavailable"}
        assert [body["method"] for _, _, body, _ in requests] == (
            [] if case == "replaced" else ["tools/list"]
        )


def test_paginated_catalog_stops_sending_when_the_reviewed_draft_is_replaced(tmp_path):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "alice", "workspace_scope": "demo"}

    def reply(handler, body):
        if body["id"] == 1:
            store.save(replace(draft, endpoint=draft.endpoint + "-replacement"), **scope)
            _reply(handler, _result(1, tools=[], nextCursor="second-page"))
        else:
            _reply(handler, _result(2, tools=[]))

    with _fixture(reply) as (draft, requests):
        store.save(draft, **scope)
        with pytest.raises(McpCancelledError, match="draft changed"):
            loopback.review_saved_loopback_catalog(
                store, server_id=draft.server_id, is_current_visit=lambda: True, **scope
            )
        assert [(path, body["id"]) for _, path, body, _ in requests] == [("/mcp", 1)]


def test_replaced_catalog_draft_is_refused_before_opening_a_socket(tmp_path, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "alice", "workspace_scope": "demo"}
    draft = McpServerDefinition(
        "fixture", "alice", workspace_scope="demo", endpoint="http://127.0.0.1:8123/mcp"
    )
    store.save(draft, **scope)

    def replace_after_review(definition):
        assert definition == draft
        store.save(replace(draft, endpoint="http://127.0.0.1:8123/replacement"), **scope)
        return True

    def unexpected_socket(*_args, **_kwargs):
        pytest.fail("The superseded draft must not open a catalog socket")

    monkeypatch.setattr(loopback.socket, "socket", unexpected_socket)
    with pytest.raises(McpCancelledError, match="draft changed"):
        loopback.review_saved_loopback_catalog(
            store,
            server_id=draft.server_id,
            is_current_visit=lambda: True,
            matches_reviewed_draft=replace_after_review,
            **scope,
        )


@pytest.mark.parametrize("legacy", [False, True])
def test_loopback_catalog_uses_the_canonical_protocol_and_exact_session(legacy, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")

    def reply(handler, body):
        if handler.command == "DELETE":
            _reply(handler, status=204)
        elif body["method"] == "initialize":
            _reply(
                handler,
                _result(
                    0,
                    protocolVersion="2025-11-25",
                    capabilities={"tools": {}},
                    serverInfo={"name": "fixture", "version": "1"},
                ),
                headers=(("Mcp-Session-Id", "sample-session"),),
            )
        elif body["method"] == "notifications/initialized":
            _reply(handler, status=202)
        else:
            data = _result(
                body["id"], tools=[{"name": "sample_tool", "inputSchema": {"type": "object"}}]
            )
            if not legacy:
                _reply(handler, data)
                return
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            for chunk in (b"data: ", data, b"\r\n\r\n"):
                handler.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
            handler.wfile.write(b"0\r\n\r\n")

    with _fixture(reply) as (draft, requests):
        snapshot = discover_loopback_catalog(draft, legacy=legacy)
        assert [tool.name for tool in snapshot.tools] == ["sample_tool"]
        assert all(
            path == "/mcp" and headers.get("Authorization") is None
            for _, path, _, headers in requests
        )
        if legacy:
            assert [method for method, *_ in requests] == ["POST", "POST", "POST", "DELETE"]
            assert [headers.get("Mcp-Session-Id") for *_, headers in requests] == [
                None,
                "sample-session",
                "sample-session",
                "sample-session",
            ]
        else:
            assert [body["method"] for _, _, body, _ in requests] == ["tools/list"]


def test_loopback_legacy_session_is_closed_when_cancellation_arrives_during_initialize():
    cancelled = threading.Event()

    def reply(handler, body):
        if handler.command == "DELETE":
            _reply(handler, status=204)
            return
        assert body["method"] == "initialize"
        cancelled.set()
        _reply(
            handler,
            _result(
                0,
                protocolVersion="2025-11-25",
                capabilities={"tools": {}},
                serverInfo={"name": "fixture", "version": "1"},
            ),
            headers=(("Mcp-Session-Id", "exact-session"),),
        )

    with _fixture(reply) as (draft, requests):
        with pytest.raises(McpCancelledError):
            discover_loopback_catalog(draft, legacy=True, cancelled=cancelled.is_set)
        assert [method for method, *_ in requests] == ["POST", "DELETE"]
        assert requests[1][3]["Mcp-Session-Id"] == "exact-session"


@pytest.mark.parametrize("during_read", ["current", "draft_change", "visit_ended"])
def test_saved_loopback_review_withholds_other_scopes_and_changed_drafts(tmp_path, during_read):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    current = threading.Event()
    current.set()

    def reply(handler, body):
        if during_read == "draft_change":
            store.save(replace(draft, max_message_bytes=2048), **scope)
        if during_read == "visit_ended":
            current.clear()
        _reply(
            handler,
            _result(body["id"], tools=[{"name": "fixture", "inputSchema": {"type": "object"}}]),
        )

    with _fixture(reply) as (draft, requests):
        scope = {"actor_user_id": draft.owner_user_id, "workspace_scope": draft.workspace_scope}
        store.save(draft, **scope)

        def review(**changes):
            return loopback.review_saved_loopback_catalog(
                store,
                server_id=draft.server_id,
                is_current_visit=current.is_set,
                **{**scope, **changes},
            )

        assert review(actor_user_id="bob") is None
        assert review(workspace_scope="other") is None
        current.clear()
        with pytest.raises(McpCancelledError):
            review()
        assert requests == []
        current.set()
        if during_read == "current":
            snapshot = review()
            assert snapshot is not None
            assert [tool.name for tool in snapshot.tools] == ["fixture"]
            assert store.get(draft.owner_user_id, draft.server_id, **scope) == draft
        else:
            with pytest.raises(McpCancelledError):
                review()
        assert [body["method"] for _, _, body, _ in requests] == ["tools/list"]


def test_catalog_review_withholds_draft_replaced_at_final_grant_check(tmp_path, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    draft = McpServerDefinition(
        "fixture", "alice", workspace_scope="desk", endpoint="http://127.0.0.1:8123/mcp"
    )
    scope = {"actor_user_id": draft.owner_user_id, "workspace_scope": draft.workspace_scope}
    changed = replace(draft, max_message_bytes=2048)
    store.save(draft, **scope)
    original_get = store.get
    loaded = 0

    def get(*args, **kwargs):
        nonlocal loaded
        value = original_get(*args, **kwargs)
        loaded += 1
        return value

    def is_current():
        if loaded == 2:
            store.save(changed, **scope)
        return True

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(loopback, "discover_loopback_catalog", lambda *args, **kwargs: object())
    with pytest.raises(McpCancelledError, match="draft changed"):
        loopback.review_saved_loopback_catalog(
            store, server_id=draft.server_id, is_current_visit=is_current, **scope
        )
    assert original_get(draft.owner_user_id, draft.server_id, **scope) == changed


def test_saved_catalog_withholds_results_when_access_ends_during_final_read(tmp_path, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    draft = McpServerDefinition(
        "fixture", "alice", workspace_scope="desk", endpoint="http://127.0.0.1:8123/mcp"
    )
    scope = {"actor_user_id": draft.owner_user_id, "workspace_scope": draft.workspace_scope}
    store.save(draft, **scope)
    current = threading.Event()
    current.set()
    original_get = store.get
    reads = 0

    def get(*args, **kwargs):
        nonlocal reads
        result = original_get(*args, **kwargs)
        reads += 1
        if reads == 3:
            current.clear()
        return result

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(loopback, "discover_loopback_catalog", lambda *args, **kwargs: object())
    with pytest.raises(McpCancelledError, match="access ended"):
        loopback.review_saved_loopback_catalog(
            store, server_id=draft.server_id, is_current_visit=current.is_set, **scope
        )


@pytest.mark.parametrize("slow_read", ["initial", "final"])
def test_saved_catalog_review_includes_draft_reads_in_deadline(tmp_path, monkeypatch, slow_read):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    draft = McpServerDefinition(
        "fixture", "alice", workspace_scope="desk", endpoint="http://127.0.0.1:8123/mcp"
    )
    scope = {"actor_user_id": draft.owner_user_id, "workspace_scope": draft.workspace_scope}
    store.save(draft, **scope)
    now = 0.0
    discovered = []
    get_draft = store.get
    confirm_draft = store.confirms_reviewed_draft

    def get(*args, **kwargs):
        nonlocal now
        result = get_draft(*args, **kwargs)
        if slow_read == "initial":
            now = 8.0
        return result

    def confirm(*args, **kwargs):
        nonlocal now
        result = confirm_draft(*args, **kwargs)
        now = 8.0
        return result

    monkeypatch.setattr(loopback.time, "monotonic", lambda: now)
    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(store, "confirms_reviewed_draft", confirm)
    monkeypatch.setattr(
        loopback, "discover_loopback_catalog", lambda *_args, **_kwargs: discovered.append(True)
    )

    with pytest.raises(McpTimeoutError):
        loopback.review_saved_loopback_catalog(
            store,
            server_id=draft.server_id,
            is_current_visit=lambda: True,
            max_seconds=8.0,
            **scope,
        )
    assert discovered == ([True] if slow_read == "final" else [])


@pytest.mark.parametrize("retirement", ["initial", "final"])
def test_saved_catalog_never_opens_draft_after_authority_retires(tmp_path, monkeypatch, retirement):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    draft = McpServerDefinition(
        "fixture", "alice", workspace_scope="desk", endpoint="http://127.0.0.1:8123/mcp"
    )
    scope = {"actor_user_id": draft.owner_user_id, "workspace_scope": draft.workspace_scope}
    store.save(draft, **scope)
    current = True
    phase = "initial"
    opened = []
    require_direct_path = store._require_direct_path
    open_path = Path.open

    def check_path(path):
        nonlocal current
        require_direct_path(path)
        if phase == retirement and path.name == "server-fixture.json":
            current = False

    def open_draft(path, *args, **kwargs):
        if path.name == "server-fixture.json":
            opened.append(phase)
        return open_path(path, *args, **kwargs)

    def discover(*_args, **_kwargs):
        nonlocal phase
        phase = "final"
        return object()

    monkeypatch.setattr(store, "_require_direct_path", check_path)
    monkeypatch.setattr(Path, "open", open_draft)
    monkeypatch.setattr(loopback, "discover_loopback_catalog", discover)
    with pytest.raises(McpCancelledError):
        loopback.review_saved_loopback_catalog(
            store, server_id=draft.server_id, is_current_visit=lambda: current, **scope
        )
    assert opened == (["initial"] if retirement == "final" else [])


def test_loopback_legacy_cancellation_before_connect_sends_nothing(monkeypatch):
    current = threading.Event()
    original_exchange = loopback._exchange

    def exchange(*args, **kwargs):
        current.set()
        return original_exchange(*args, **kwargs)

    monkeypatch.setattr(loopback, "_exchange", exchange)
    with _fixture(lambda handler, _: _reply(handler, status=400)) as (draft, requests):
        with pytest.raises(McpCancelledError):
            discover_loopback_catalog(draft, legacy=True, cancelled=current.is_set)
        assert requests == []


@pytest.mark.parametrize(
    "fault", ["redirect", "repeated-length", "oversize", "truncated", "encoding"]
)
def test_loopback_catalog_rejects_untrusted_http_framing(fault):
    def reply(handler, body):
        if fault == "redirect":
            _reply(handler, status=303, headers=(("Location", "/redirect-target"),))
        elif fault == "repeated-length":
            _reply(handler, _result(body["id"], tools=[]), headers=(("Content-Length", "0"),))
        elif fault == "oversize":
            _reply(handler, b" " * 1025)
        elif fault == "encoding":
            _reply(handler, _result(body["id"], tools=[]), headers=(("Content-Encoding", "gzip"),))
        else:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "1024")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(_result(body["id"], tools=[]))

    with _fixture(reply) as (draft, requests):
        with pytest.raises(McpProtocolError):
            discover_loopback_catalog(draft)
        assert len(requests) == 1


def test_loopback_catalog_rejects_a_malformed_header_block():
    def reply(handler, body):
        _reply(handler, _result(body["id"], tools=[]), headers=(("Invalid Field", "fixture"),))

    with _fixture(reply) as (draft, requests):
        with pytest.raises(McpProtocolError, match="response headers"):
            discover_loopback_catalog(draft)
        assert len(requests) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_stalled_loopback_body_obeys_deadline_or_cancellation(cancel):
    stalled = threading.Event()
    release = threading.Event()

    def reply(handler, _body):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "1024")
        handler.end_headers()
        handler.wfile.write(b"{")
        stalled.set()
        release.wait(timeout=2)

    with _fixture(reply, timeout=2 if cancel else 0.3) as (draft, _):
        start = time.monotonic()
        try:
            with pytest.raises(McpCancelledError if cancel else McpTimeoutError):
                discover_loopback_catalog(draft, cancelled=stalled.is_set if cancel else None)
            assert time.monotonic() - start < 1.5
        finally:
            release.set()
