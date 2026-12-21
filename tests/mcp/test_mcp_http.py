"""In-process exchanges only. No listener, credentials or executable tools."""

import json

import pytest

from rex.mcp import McpCancelledError, McpProtocolError, McpServerDefinition, McpTimeoutError
from rex.mcp.http import HttpReply, discover_http_catalog


def _draft():
    return McpServerDefinition(
        "fixture",
        "alice",
        workspace_scope="demo",
        endpoint="http://127.0.0.1:9701/mcp",
        max_message_bytes=1024,
    )


def _result(request_id, **value):
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": value}).encode()


def _tool(name):
    return {"name": name, "inputSchema": {"type": "object"}}


def _discovery(**capabilities):
    return HttpReply(
        200,
        "application/json",
        _result(
            0, resultType="complete", supportedVersions=["2026-07-28"], capabilities=capabilities
        ),
    )


def _reply_after_discovery(reply):
    return lambda _endpoint, _headers, body, *_: (
        _discovery(tools={}) if json.loads(body)["method"] == "server/discover" else reply
    )


def test_catalog_combines_json_and_sse_pages_with_matching_request_metadata():
    draft = _draft()
    requests = []

    def exchange(endpoint, headers, body, timeout, limit):
        assert endpoint == draft.endpoint
        request = json.loads(body)
        assert headers == {
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": request["method"],
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        assert 0 < timeout <= draft.request_timeout_seconds
        assert limit == 1024
        params = request["params"]
        assert request["method"] == headers["Mcp-Method"]
        assert params["_meta"]["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
        assert params["_meta"]["io.modelcontextprotocol/clientCapabilities"] == {}
        requests.append(request)
        if request["id"] == 0:
            assert request["method"] == "server/discover"
            return _discovery(tools={})
        assert request["method"] == "tools/list"
        if request["id"] == 1:
            assert "cursor" not in params
            return HttpReply(
                200,
                "application/json",
                _result(1, resultType="complete", tools=[_tool("alpha")], nextCursor="two"),
            )
        assert request["id"] == 2 and params["cursor"] == "two"
        payload = _result(2, resultType="complete", tools=[_tool("beta")]).replace(
            b', "result"', b',\r\ndata: "result"'
        )
        stream = (
            b": keep-alive\r\n\r\n"
            b'data: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
            b"data: " + payload + b"\r\n\r\n"
            b'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\r\n\r\n'
        )
        return HttpReply(200, "text/event-stream; charset=utf-8", stream)

    snapshot = discover_http_catalog(draft, exchange)
    assert len(requests) == 3
    assert snapshot.owner_user_id == "alice"
    assert snapshot.protocol_version == "2026-07-28"
    assert [tool.name for tool in snapshot.tools] == ["alpha", "beta"]


@pytest.mark.parametrize(
    "reply",
    [
        HttpReply(302, "application/json", _result(1, tools=[])),
        HttpReply(200, "text/html", _result(1, tools=[])),
        HttpReply(200, "application/json", _result(True, tools=[])),
        HttpReply(200, "application/json", _result(2, tools=[])),
        HttpReply(200, "application/json", _result(1, tools=[]) + b" " * 1024),
        HttpReply(
            200, "application/json", b'{"jsonrpc":"2.0","id":1,"id":1,"result":{"tools":[]}}'
        ),
        HttpReply(
            200, "application/json", b'{"jsonrpc":"2.0","id":1,"result":{"tools":[],"ttlMs":1e999}}'
        ),
        HttpReply(200, "text/event-stream", b"data: " + _result(1, tools=[]) + b"\n"),
        HttpReply(
            200,
            "text/event-stream",
            b'data: {"jsonrpc":"2.0","id":2,"method":"sampling/createMessage"}\n\n',
        ),
    ],
)
def test_catalog_rejects_invalid_responses(reply):
    with pytest.raises(McpProtocolError):
        discover_http_catalog(_draft(), _reply_after_discovery(reply))


@pytest.mark.parametrize(
    "extra_frame",
    [
        _result(1, tools=[_tool("alternate")]),
        b'{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"failed"}}',
        b'{"jsonrpc":"2.0","id":2,"method":"sampling/createMessage"}',
        b'{"jsonrpc":"2.0","method":"notifications/progress","method":"ping"}',
    ],
)
def test_catalog_rejects_ambiguous_frames_after_a_valid_result(extra_frame):
    stream = (
        b"data: "
        + _result(1, resultType="complete", tools=[])
        + b"\n\ndata: "
        + extra_frame
        + b"\n\n"
    )
    reply = HttpReply(200, "text/event-stream", stream)
    with pytest.raises(McpProtocolError):
        discover_http_catalog(_draft(), _reply_after_discovery(reply))


def test_catalog_rejects_a_cursor_cycle():
    def exchange(_endpoint, _headers, body, _timeout, _limit):
        request = json.loads(body)
        if request["method"] == "server/discover":
            return _discovery(tools={})
        return HttpReply(
            200,
            "application/json",
            _result(request["id"], resultType="complete", tools=[], nextCursor="repeat"),
        )

    with pytest.raises(McpProtocolError, match="cursor"):
        discover_http_catalog(_draft(), exchange)


def test_catalog_shares_the_byte_budget_across_pages(monkeypatch):
    discovery = _discovery(tools={})
    first = _result(1, resultType="complete", tools=[], nextCursor="next")
    second = _result(2, resultType="complete", tools=[])
    monkeypatch.setattr(
        "rex.mcp.http.MAX_TOOL_CATALOG_BYTES", len(discovery.body) + len(first) + len(second) - 1
    )
    pages = iter((first, second))

    def exchange(_endpoint, _headers, _body, _timeout, limit):
        if json.loads(_body)["method"] == "server/discover":
            return discovery
        body = next(pages)
        if body == second:
            assert limit == len(second) - 1
        return HttpReply(200, "application/json", body)

    with pytest.raises(McpProtocolError, match="byte limit"):
        discover_http_catalog(_draft(), exchange)


def test_legacy_catalog_shares_the_entry_limit_across_advertised_kinds(monkeypatch):
    monkeypatch.setattr("rex.mcp.http.MAX_TOOLS", 1)
    methods = []

    def exchange(_endpoint, _headers, body, _timeout, _limit):
        request = json.loads(body)
        method = request["method"]
        methods.append(method)
        if method == "initialize":
            result = _result(
                0,
                protocolVersion="2025-11-25",
                capabilities={"tools": {}, "resources": {}, "prompts": {}},
                serverInfo={"name": "fixture", "version": "1"},
            )
        elif method == "notifications/initialized":
            return HttpReply(202, "", b"")
        elif method == "tools/list":
            result = _result(request["id"], tools=[_tool("alpha")])
        else:
            assert method == "resources/list"
            result = _result(request["id"], resources=[{"uri": "test:item", "name": "Item"}])
        return HttpReply(200, "application/json", result)

    with pytest.raises(McpProtocolError, match="too many catalog entries"):
        discover_http_catalog(_draft(), exchange, legacy=True, close_session=lambda *_: None)
    assert methods == ["initialize", "notifications/initialized", "tools/list", "resources/list"]


@pytest.mark.parametrize("cancel", [True, False])
def test_catalog_discards_a_reply_after_timeout_or_cancellation(monkeypatch, cancel):
    now = 10.0
    stopped = False
    monkeypatch.setattr("rex.mcp.http.time.monotonic", lambda: now)

    def exchange(*_args):
        nonlocal now, stopped
        stopped = cancel
        now = 50.0
        return HttpReply(200, "application/json", _result(1, tools=[]))

    with pytest.raises(McpCancelledError if cancel else McpTimeoutError):
        discover_http_catalog(_draft(), exchange, cancelled=lambda: stopped)


def test_catalog_uses_the_shorter_caller_deadline(monkeypatch):
    monkeypatch.setattr("rex.mcp.http.time.monotonic", lambda: 7.95)

    def exchange(_endpoint, _headers, _body, timeout, _limit):
        assert timeout == pytest.approx(0.05)
        return _discovery()

    snapshot = discover_http_catalog(_draft(), exchange, deadline_monotonic=8.0)
    assert snapshot.tools == ()


@pytest.mark.parametrize(
    "fault",
    [
        {"supportedVersions": ["2025-11-25"]},
        {"supportedVersions": ["2026-07-28", "2026-07-28"]},
        {"supportedVersions": ["2026-07-28", None]},
        {"capabilities": {"resources": True}},
        {"resultType": "input_required"},
    ],
)
def test_modern_discovery_refuses_invalid_negotiation_without_followup(fault):
    methods = []

    def exchange(_endpoint, _headers, body, _timeout, _limit):
        methods.append(json.loads(body)["method"])
        result = {
            "resultType": "complete",
            "supportedVersions": ["2026-07-28"],
            "capabilities": {"resources": {}},
            **fault,
        }
        return HttpReply(200, "application/json", _result(0, **result))

    with pytest.raises(McpProtocolError):
        discover_http_catalog(_draft(), exchange)
    assert methods == ["server/discover"]


@pytest.mark.parametrize(
    ("result_type", "error"),
    [("complete", "too many catalog entries"), ("input_required", "complete catalog result")],
)
def test_modern_optional_lists_share_capacity_and_require_complete_results(
    monkeypatch, result_type, error
):
    monkeypatch.setattr("rex.mcp.http.MAX_TOOLS", 1)
    methods = []

    def exchange(_endpoint, headers, body, _timeout, _limit):
        req = json.loads(body)
        method = req["method"]
        assert headers["Mcp-Method"] == method
        methods.append(method)
        if method == "server/discover":
            return _discovery(resources={}, prompts={})
        if method == "resources/list":
            result = {"resources": [{"name": "Fixture", "uri": "test://local"}]}
        else:
            result = {"prompts": [{"name": "sample"}]}
        result_type_for_page = "complete" if method == "resources/list" else result_type
        return HttpReply(
            200, "application/json", _result(req["id"], resultType=result_type_for_page, **result)
        )

    with pytest.raises(McpProtocolError, match=error):
        discover_http_catalog(_draft(), exchange)
    assert methods == ["server/discover", "resources/list", "prompts/list"]


@pytest.mark.parametrize(
    "fault", [None, "bad_version", "bad_session", "no_tools", "bad_ack", "changed_session"]
)
def test_legacy_catalog_negotiates_and_closes_only_the_original_session(fault):
    draft = _draft()
    calls = []
    closed = []

    def exchange(endpoint, headers, body, timeout, limit):
        assert endpoint == draft.endpoint
        assert 0 < timeout <= draft.request_timeout_seconds
        assert 0 < limit <= draft.max_message_bytes
        assert "Mcp-Method" not in headers
        request = json.loads(body)
        calls.append(request["method"])
        if request["method"] == "initialize":
            assert headers["MCP-Protocol-Version"] == "2025-11-25"
            assert "Mcp-Session-Id" not in headers
            assert request["params"]["capabilities"] == {}
            return HttpReply(
                200,
                "application/json",
                _result(
                    0,
                    protocolVersion="future" if fault == "bad_version" else "2025-06-18",
                    capabilities={} if fault == "no_tools" else {"tools": {}},
                    serverInfo={"name": "test fixture", "version": "1"},
                ),
                "private\r\ninvalid" if fault == "bad_session" else "opaque-session",
            )
        assert headers["Mcp-Session-Id"] == "opaque-session"
        assert headers["MCP-Protocol-Version"] == "2025-06-18"
        if request["method"] == "notifications/initialized":
            assert "id" not in request
            return HttpReply(200 if fault == "bad_ack" else 202, "", b"")
        assert request["method"] == "tools/list" and request["params"] == {}
        return HttpReply(
            200,
            "text/event-stream",
            b"id: begin\ndata:\n\ndata: "
            + _result(request["id"], tools=[_tool("alpha")])
            + b"\n\n",
            "wrong-session" if fault == "changed_session" else None,
        )

    def close(endpoint, headers, timeout):
        assert endpoint == draft.endpoint and timeout > 0
        assert headers["MCP-Protocol-Version"] == "2025-06-18"
        closed.append(headers["Mcp-Session-Id"])

    def discover():
        return discover_http_catalog(draft, exchange, legacy=True, close_session=close)

    if fault is None:
        snapshot = discover()
        assert snapshot.protocol_version == "2025-06-18"
        assert [tool.name for tool in snapshot.tools] == ["alpha"]
    else:
        with pytest.raises(McpProtocolError) as error:
            discover()
        assert "opaque-session" not in str(error.value)
    expected = ["initialize", "notifications/initialized", "tools/list"]
    count = (
        1 if fault in {"bad_version", "bad_session", "no_tools"} else 2 if fault == "bad_ack" else 3
    )
    assert calls == expected[:count]
    assert closed == ([] if fault in {"bad_version", "bad_session"} else ["opaque-session"])


@pytest.mark.parametrize("cancel_at", ["initialize", "tools/list"])
@pytest.mark.parametrize("expired", [False, True])
def test_legacy_catalog_cancellation_closes_the_negotiated_session_within_deadline(
    monkeypatch, expired, cancel_at
):
    draft = _draft()
    now = 10.0
    stopped = False
    closed = []
    monkeypatch.setattr("rex.mcp.http.time.monotonic", lambda: now)

    def exchange(endpoint, headers, body, timeout, limit):
        nonlocal now, stopped
        request = json.loads(body)
        assert not stopped, "cancellation must prevent further catalog requests"
        if request["method"] == cancel_at:
            stopped = True
            if expired:
                now += draft.request_timeout_seconds
        if request["method"] == "initialize":
            return HttpReply(
                200,
                "application/json",
                _result(
                    0,
                    protocolVersion="2025-11-25",
                    capabilities={"tools": {}},
                    serverInfo={"name": "fixture", "version": "1"},
                ),
                "fixture-session",
            )
        if request["method"] == "notifications/initialized":
            return HttpReply(202, "", b"")
        assert request["method"] == "tools/list"
        return HttpReply(200, "application/json", _result(1, tools=[_tool("alpha")]))

    def close(endpoint, headers, timeout):
        assert endpoint == draft.endpoint
        assert 0 < timeout <= draft.request_timeout_seconds
        closed.append(headers["Mcp-Session-Id"])

    with pytest.raises(McpCancelledError):
        discover_http_catalog(
            draft, exchange, cancelled=lambda: stopped, legacy=True, close_session=close
        )
    assert closed == ([] if expired else ["fixture-session"])
