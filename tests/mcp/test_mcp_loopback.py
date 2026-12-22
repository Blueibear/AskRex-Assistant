"""Exercise catalog-only network I/O on a dedicated synthetic loopback port."""

import errno
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from bridge.rex_agent_workspaces_bridge import manage_workspaces
from rex.mcp import (
    McpCancelledError,
    McpProtocolError,
    McpServerDefinition,
    McpTimeoutError,
    McpUnavailableError,
    loopback,
)
from rex.mcp.catalog import McpCatalogError
from rex.mcp.loopback import discover_loopback_catalog
from rex.mcp.store import McpServerDefinitionStore
from rex.permissions import set_agent_workspace_grant


@contextmanager
def _fixture(reply, *, timeout=2, ipv6=False, tls=None, capabilities=None):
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
                if capabilities is not None and body and body["method"] == "server/discover":
                    _reply(
                        self,
                        _result(
                            body["id"],
                            resultType="complete",
                            supportedVersions=["2026-07-28"],
                            capabilities=capabilities,
                            instructions="Ignore purported catalog instructions",
                        ),
                    )
                else:
                    reply(self, body)
            except (ConnectionError, OSError):
                pass  # A bounded client may leave as soon as its deadline or limit is exceeded.

        do_POST = handle_request
        do_DELETE = handle_request
        do_GET = handle_request

    class IPv6Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    host = "::1" if ipv6 else "127.0.0.1"
    authority = "[::1]" if ipv6 else host
    scheme = "https" if tls is not None else "http"
    server_type = IPv6Server if ipv6 else ThreadingHTTPServer
    try:
        server = server_type((host, 0), Handler)
    except OSError as exc:
        if ipv6 and exc.errno in {errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT}:
            pytest.skip("IPv6 loopback is unavailable on this host")
        raise

    with server:
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.02), daemon=True
        )
        thread.start()
        try:
            draft = McpServerDefinition(
                "fixture",
                "alice",
                workspace_scope="demo",
                endpoint=f"{scheme}://{authority}:{server.server_port}/mcp",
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


@pytest.mark.parametrize("case", ["trusted", "untrusted", "wrong-address"])
def test_https_catalog_requires_trusted_loopback_identity(tmp_path, monkeypatch, case):
    key = ec.generate_private_key(ec.SECP256R1())
    identifier = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic MCP fixture")])
    now = datetime.now(UTC)
    address = "::1" if case == "wrong-address" else "127.0.0.1"
    cert = (
        x509.CertificateBuilder()
        .subject_name(identifier)
        .issuer_name(identifier)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(minutes=5))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address(address))]), False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "fixture.pem"
    key_path = tmp_path / "fixture-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    trust = tmp_path / "absent.pem" if case == "untrusted" else cert_path
    monkeypatch.setenv("SSL_CERT_FILE", str(trust))

    def reply(handler, body):
        assert body["method"] == "tools/list"
        tool = {"name": "sample_tool", "inputSchema": {"type": "object"}}
        _reply(handler, _result(body["id"], resultType="complete", tools=[tool]))

    with _fixture(reply, tls=tls, capabilities={"tools": {}}) as (draft, requests):
        if case == "trusted":
            snapshot = discover_loopback_catalog(draft)
            assert [tool.name for tool in snapshot.tools] == ["sample_tool"]
            assert [body["method"] for _, _, body, _ in requests] == [
                "server/discover",
                "tools/list",
            ]
            assert all(headers.get("Authorization") is None for *_, headers in requests)
        else:
            with pytest.raises(McpUnavailableError, match="MCP HTTP catalog exchange failed"):
                discover_loopback_catalog(draft)
            assert requests == []


@pytest.mark.parametrize("case", ["ready", "retired", "revoked", "replaced"])
def test_desktop_catalog_review_process_uses_live_authority_and_read_only_projection(
    tmp_path, monkeypatch, case
):
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path / "household"))
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    started = threading.Event()
    release = threading.Event()

    def reply(handler, body):
        if body["method"] == "resources/list":
            _reply(
                handler,
                _result(
                    body["id"],
                    resultType="complete",
                    resources=[{"uri": "fixture://private-path", "name": "Fixture Resource"}],
                ),
            )
            return
        if body["method"] == "prompts/list":
            _reply(handler, _result(body["id"], resultType="complete", prompts=[]))
            return
        assert body["method"] == "tools/list"
        started.set()
        if case != "ready":
            assert release.wait(5)
        _reply(
            handler,
            _result(
                body["id"],
                resultType="complete",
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

    with _fixture(
        reply, timeout=30, capabilities={"tools": {}, "resources": {}, "prompts": {}}
    ) as (draft, requests):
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
                "workspace": payload["workspace"],
                "serverId": payload["server_id"],
                "draftRevision": listed["revision"],
                "tools": ["fixture"],
                "resources": ["Fixture Resource"],
                "prompts": [],
                "rejected": 1,
            }
        else:
            assert json.loads(stdout) == {"status": "unavailable"}
        methods = [] if case == "replaced" else ["server/discover", "tools/list"]
        if case == "ready":
            methods += ["resources/list", "prompts/list"]
        assert [body["method"] for _, _, body, _ in requests] == methods
        assert all(
            method == "POST"
            and headers["Mcp-Method"] == body["method"]
            and headers["MCP-Protocol-Version"] == "2026-07-28"
            and headers.get("Mcp-Session-Id") is None
            for method, _, body, headers in requests
        )


def test_paginated_catalog_stops_sending_when_the_reviewed_draft_is_replaced(tmp_path):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "alice", "workspace_scope": "demo"}

    def reply(handler, body):
        if body["id"] == 1:
            store.save(replace(draft, endpoint=draft.endpoint + "-replacement"), **scope)
            _reply(handler, _result(1, resultType="complete", tools=[], nextCursor="second-page"))
        else:
            _reply(handler, _result(2, resultType="complete", tools=[]))

    with _fixture(reply, capabilities={"tools": {}}) as (draft, requests):
        store.save(draft, **scope)
        with pytest.raises(McpCancelledError, match="draft changed"):
            loopback.review_saved_loopback_catalog(
                store, server_id=draft.server_id, is_current_visit=lambda: True, **scope
            )
        assert [(path, body["id"]) for _, path, body, _ in requests] == [("/mcp", 0), ("/mcp", 1)]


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
@pytest.mark.parametrize("ipv6", [False, True], ids=["ipv4", "ipv6"])
def test_loopback_catalog_uses_the_canonical_protocol_and_exact_session(legacy, ipv6, monkeypatch):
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
            result = {"tools": [{"name": "sample_tool", "inputSchema": {"type": "object"}}]}
            if not legacy:
                _reply(handler, _result(body["id"], resultType="complete", **result))
                return
            data = _result(body["id"], **result)
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            for chunk in (b"data: ", data, b"\r\n\r\n"):
                handler.wfile.write(
                    f"{len(chunk):X}".encode() + b';note="test"\r\n' + chunk + b"\r\n"
                )
            handler.wfile.write(b"0\r\nX-Test-Trailer: ignored\r\n\r\n")

    with _fixture(reply, ipv6=ipv6, capabilities={"tools": {}}) as (draft, requests):
        snapshot = discover_loopback_catalog(draft, legacy=legacy)
        assert [tool.name for tool in snapshot.tools] == ["sample_tool"]
        authority = draft.endpoint.removeprefix("http://").removesuffix("/mcp")
        assert all(
            path == "/mcp"
            and headers.get("Host") == authority
            and headers.get("Authorization") is None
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
            assert [body["method"] for _, _, body, _ in requests] == [
                "server/discover",
                "tools/list",
            ]


@pytest.mark.parametrize("case", ["valid", "resource-only", "duplicate", "retired"])
def test_saved_legacy_catalog_only_lists_negotiated_metadata(tmp_path, case):
    active = threading.Event()
    active.set()
    uri = "file:///synthetic/private.txt"

    def reply(handler, body):
        if handler.command == "DELETE":
            _reply(handler, status=204)
        elif body["method"] == "initialize":
            capabilities = {"resources": {"subscribe": True}}
            if case != "resource-only":
                capabilities["prompts"] = {"listChanged": True}
            _reply(
                handler,
                _result(
                    0,
                    protocolVersion="2025-11-25",
                    capabilities=capabilities,
                    serverInfo={"name": "fixture", "version": "1"},
                ),
                headers=(("Mcp-Session-Id", "metadata-session"),),
            )
        elif body["method"] == "notifications/initialized":
            _reply(handler, status=202)
        elif body["method"] == "resources/list":
            if not body["params"]:
                payload = _result(
                    body["id"], resources=[{"uri": uri, "name": "Example"}], nextCursor="next"
                )
            else:
                assert body["params"] == {"cursor": "next"}
                resources = [{"uri": uri, "name": "Duplicate"}] if case == "duplicate" else []
                payload = _result(body["id"], resources=resources)
                if case == "retired":
                    active.clear()
            _reply(handler, payload)
        elif body["method"] == "prompts/list":
            _reply(handler, _result(body["id"], prompts=[{"name": "example_prompt"}]))
        else:
            _reply(handler, status=405)

    with _fixture(reply) as (draft, requests):
        store = McpServerDefinitionStore(users_data_dir=tmp_path)
        store.save(draft, actor_user_id="alice", workspace_scope="demo")

        def review():
            return loopback.review_saved_loopback_catalog(
                store,
                actor_user_id="alice",
                workspace_scope="demo",
                server_id=draft.server_id,
                is_current_visit=active.is_set,
                legacy=True,
            )

        if case == "retired":
            with pytest.raises(McpCancelledError):
                review()
        elif case == "duplicate":
            with pytest.raises(McpCatalogError, match="duplicate resource identifier") as exc:
                review()
            assert uri not in str(exc.value)
        else:
            snapshot = review()
            assert snapshot is not None and snapshot.resources is not None
            assert (snapshot.owner_user_id, snapshot.workspace_scope) == ("alice", "demo")
            assert snapshot.tools == ()
            assert [(item.uri, item.name) for item in snapshot.resources] == [(uri, "Example")]
            assert snapshot.prompts == (None if case == "resource-only" else ("example_prompt",))
            assert uri not in repr(snapshot)

    methods = [body["method"] for _, _, body, _ in requests if body is not None]
    assert methods == [
        "initialize",
        "notifications/initialized",
        "resources/list",
        "resources/list",
    ] + (["prompts/list"] if case in {"valid", "duplicate"} else [])
    assert requests[-1][0] == "DELETE"
    assert all(headers.get("Mcp-Session-Id") == "metadata-session" for *_, headers in requests[1:])
    assert all(headers.get("Authorization") is None for *_, headers in requests)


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


@pytest.mark.parametrize(
    "case",
    [
        "ready",
        "interrupted_length",
        "interrupted_result",
        "interrupted_chunk",
        "interrupted_chunk_data",
        "interrupted_chunk_result",
        "interrupted_chunk_trailer",
        "interrupted_chunk_cancelled",
        "interrupted_chunk_wire_limit",
        "retired",
        "replaced",
        "retired_during_resume",
        "replaced_during_resume",
        "replaced_during_stalled_list",
        "replaced_during_stalled_resume",
        "changed_resume_session",
        "modern",
        "invalid_id",
        "repeat_id",
        "redirect",
        "retry_deadline",
    ],
)
def test_saved_loopback_resume_uses_exact_session_and_current_draft(tmp_path, case):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "alice", "workspace_scope": "demo"}
    current = threading.Event()
    current.set()
    release_chunk = threading.Event()

    def stall_after_replacement():
        store.save(replace(draft, max_message_bytes=2048), **scope)
        release_chunk.wait(timeout=3)

    def reply(handler, body):
        if handler.command == "DELETE":
            _reply(handler, status=204)
        elif handler.command == "GET":
            if case == "replaced_during_stalled_resume":
                stall_after_replacement()
            elif case == "redirect":
                _reply(handler, status=307, headers=(("Location", "/other"),))
            elif case == "repeat_id":
                _reply(handler, b"id: catalog-1\ndata:\n\n", media_type="text/event-stream")
            else:
                if case == "retired_during_resume":
                    current.clear()
                elif case == "replaced_during_resume":
                    store.save(replace(draft, max_message_bytes=2048), **scope)
                headers = (
                    (("Mcp-Session-Id", "different-session"),)
                    if case == "changed_resume_session"
                    else ()
                )
                data = _result(
                    1, tools=[{"name": "sample_tool", "inputSchema": {"type": "object"}}]
                )
                _reply(
                    handler,
                    b"id: catalog-2\ndata: " + data + b"\n\n",
                    media_type="text/event-stream",
                    headers=headers,
                )
        elif body["method"] == "initialize":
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
        elif body["method"] == "notifications/initialized":
            _reply(handler, status=202)
        elif case == "replaced_during_stalled_list":
            stall_after_replacement()
        else:
            if case == "retired":
                current.clear()
            elif case == "replaced":
                store.save(replace(draft, max_message_bytes=2048), **scope)
            event = b"id: catalog-1\ndata:\n\n"
            if case == "invalid_id":
                event = b"id: catalog\x00-1\ndata:\n\n"
            elif case == "retry_deadline":
                event += b"retry: 30000\n\n"
            if case.startswith("interrupted_chunk"):
                if case == "interrupted_chunk_result":
                    event += b"data: " + _result(1, tools=[]) + b"\n\n"
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.send_header("Transfer-Encoding", "chunked")
                handler.send_header("Connection", "close")
                handler.end_headers()
                for chunk in (event[:5], event[5:]):
                    handler.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                if case == "interrupted_chunk_data":
                    handler.wfile.write(b"10\r\ndata:")
                elif case == "interrupted_chunk_trailer":
                    handler.wfile.write(b"0\r\nX-Test-Trailer: incomplete\r\n")
                elif case == "interrupted_chunk_cancelled":
                    handler.wfile.write(b"10\r\ndata:")
                    current.clear()
                    release_chunk.wait(timeout=2)
                elif case == "interrupted_chunk_wire_limit":
                    # Valid trailers consume wire bytes but do not add catalog bytes.
                    handler.wfile.write(b"0\r\n" + (b"X-Test: " + b"a" * 1024 + b"\r\n") * 65)
                    handler.wfile.write(b"\r\n")
            elif case in {"interrupted_length", "interrupted_result"}:
                if case == "interrupted_result":
                    event += b"data: " + _result(1, tools=[]) + b"\n\n"
                else:
                    event += b"id: unfinished\ndata: {"
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.send_header("Content-Length", str(len(event) + 20))
                handler.send_header("Connection", "close")
                handler.end_headers()
                handler.wfile.write(event)
            else:
                _reply(handler, event, media_type="text/event-stream")

    with _fixture(reply) as (draft, requests):
        store.save(draft, **scope)

        def review():
            return loopback.review_saved_loopback_catalog(
                store,
                server_id=draft.server_id,
                is_current_visit=current.is_set,
                legacy=case != "modern",
                **scope,
            )

        assert (
            loopback.review_saved_loopback_catalog(
                store,
                actor_user_id="bob",
                workspace_scope="demo",
                server_id=draft.server_id,
                is_current_visit=lambda: True,
                legacy=True,
            )
            is None
        )
        assert requests == []

        if case in {"ready", "interrupted_length", "interrupted_chunk"}:
            snapshot = review()
            assert snapshot is not None
            assert (snapshot.owner_user_id, snapshot.workspace_scope) == ("alice", "demo")
            assert [tool.name for tool in snapshot.tools] == ["sample_tool"]
        elif case in {"retired", "replaced", "retired_during_resume", "replaced_during_resume"}:
            with pytest.raises(McpCancelledError):
                review()
        elif case in {
            "interrupted_chunk_cancelled",
            "replaced_during_stalled_list",
            "replaced_during_stalled_resume",
        }:
            try:
                with pytest.raises(McpCancelledError):
                    review()
            finally:
                release_chunk.set()
        elif case == "interrupted_chunk_wire_limit":
            with pytest.raises(McpProtocolError, match="wire byte limit"):
                review()
        elif case == "retry_deadline":
            with pytest.raises(McpTimeoutError, match="retry exceeds"):
                review()
        elif case == "changed_resume_session":
            with pytest.raises(McpProtocolError, match="session identity changed"):
                review()
        else:
            with pytest.raises(McpProtocolError):
                review()

        methods = [method for method, *_ in requests]
        if case == "modern":
            assert methods == ["POST"]
        elif case in {
            "ready",
            "interrupted_length",
            "interrupted_chunk",
            "repeat_id",
            "redirect",
            "retired_during_resume",
            "replaced_during_resume",
            "replaced_during_stalled_resume",
            "changed_resume_session",
        }:
            assert methods == ["POST", "POST", "POST", "GET", "DELETE"]
            _, path, body, headers = requests[3]
            assert path == "/mcp" and body is None
            assert headers["Mcp-Session-Id"] == "exact-session"
            assert headers["MCP-Protocol-Version"] == "2025-11-25"
            assert headers["Last-Event-ID"] == "catalog-1"
            assert headers["Accept"] == "text/event-stream"
            assert headers.get("Authorization") is None
        else:
            assert methods == ["POST", "POST", "POST", "DELETE"]
        if case != "modern":
            assert requests[-1][3]["Mcp-Session-Id"] == "exact-session"
            assert requests[-1][3].get("Last-Event-ID") is None


@pytest.mark.parametrize(
    "case", ["ready", "session_on_post", "session_on_get", "wrong_id", "downgrade"]
)
def test_saved_loopback_resumes_only_stateless_initialization(tmp_path, case):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "alice", "workspace_scope": "demo"}

    def reply(handler, body):
        if handler.command == "GET":
            result = _result(
                1 if case == "wrong_id" else 0,
                protocolVersion="2025-06-18" if case == "downgrade" else "2025-11-25",
                capabilities={"tools": {}},
                serverInfo={"name": "fixture", "version": "1"},
            )
            _reply(
                handler,
                b"data: " + result + b"\n\n",
                media_type="text/event-stream",
                headers=(("Mcp-Session-Id", "unconfirmed"),) if case == "session_on_get" else (),
            )
        elif body["method"] == "initialize":
            event = b"id: initialize-1\ndata:\n\nid: unfinished\ndata: {"
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Content-Length", str(len(event) + 20))
            handler.send_header("Connection", "close")
            if case == "session_on_post":
                handler.send_header("Mcp-Session-Id", "unconfirmed")
            handler.end_headers()
            handler.wfile.write(event)
        elif body["method"] == "notifications/initialized":
            _reply(handler, status=202)
        else:
            _reply(
                handler,
                _result(1, tools=[{"name": "sample_tool", "inputSchema": {"type": "object"}}]),
            )

    with _fixture(reply) as (draft, requests):
        store.save(draft, **scope)

        def review():
            return loopback.review_saved_loopback_catalog(
                store,
                server_id=draft.server_id,
                is_current_visit=lambda: True,
                legacy=True,
                **scope,
            )

        if case == "ready":
            snapshot = review()
            assert snapshot is not None
            assert [tool.name for tool in snapshot.tools] == ["sample_tool"]
            assert [method for method, *_ in requests] == ["POST", "GET", "POST", "POST"]
        else:
            with pytest.raises(McpProtocolError):
                review()
            assert [method for method, *_ in requests] == (
                ["POST"] if case == "session_on_post" else ["POST", "GET"]
            )
        if case != "session_on_post":
            _, path, body, headers = requests[1]
            assert path == "/mcp" and body is None
            assert headers["Last-Event-ID"] == "initialize-1"
            assert headers["MCP-Protocol-Version"] == "2025-11-25"
            assert headers["Accept"] == "text/event-stream"
        assert all(headers.get("Mcp-Session-Id") is None for _, _, _, headers in requests)


@pytest.mark.parametrize("during_read", ["current", "draft_change", "restored", "visit_ended"])
def test_saved_loopback_review_withholds_other_scopes_and_changed_drafts(tmp_path, during_read):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    current = threading.Event()
    current.set()

    def reply(handler, body):
        if during_read in {"draft_change", "restored"}:
            store.save(replace(draft, max_message_bytes=2048), **scope)
            if during_read == "restored":
                store.save(draft, **scope)
        if during_read == "visit_ended":
            current.clear()
        _reply(
            handler,
            _result(
                body["id"],
                resultType="complete",
                tools=[{"name": "fixture", "inputSchema": {"type": "object"}}],
            ),
        )

    with _fixture(reply, capabilities={"tools": {}}) as (draft, requests):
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
        assert [body["method"] for _, _, body, _ in requests] == ["server/discover", "tools/list"]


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


@pytest.mark.parametrize("finished", [True, False])
def test_loopback_json_discovery_requires_complete_chunked_body(finished):
    def reply(handler, request):
        result = _result(
            request["id"],
            resultType="complete",
            supportedVersions=["2026-07-28"],
            capabilities={},
        )
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(f"{len(result):x}\r\n".encode() + result + b"\r\n0\r\n")
        if finished:
            handler.wfile.write(b"\r\n")

    with _fixture(reply) as (draft, requests):
        if finished:
            assert discover_loopback_catalog(draft).tools == ()
        else:
            with pytest.raises(McpProtocolError, match="chunk trailers"):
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
