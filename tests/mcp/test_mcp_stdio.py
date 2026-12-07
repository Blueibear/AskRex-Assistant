"""MCP-01 stdio client against a real synthetic stdio server process."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from io import RawIOBase
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from rex.capabilities.registry import CapabilityRegistry
from rex.mcp import (
    DEFAULT_EXPORT_ALLOWLIST,
    McpCancelledError,
    McpProtocolError,
    McpReviewLedger,
    McpServerDefinition,
    McpServerError,
    McpStdioClient,
    McpTimeoutError,
    McpUnavailableError,
    ToolReview,
    build_snapshot,
    capability_cards,
    diff_snapshots,
)
from rex.mcp.catalog import McpCatalogError
from rex.mcp.stdio import _StdioConnection

OWNER = "00000000-0000-4000-8000-000000000001"
FIXTURE = str(Path(__file__).with_name("fixture_server.py").resolve())


def _definition(mode: str, **changes) -> McpServerDefinition:
    values = {
        "server_id": "fixture",
        "owner_user_id": OWNER,
        "workspace_scope": "fixture-workspace",
        "command": sys.executable,
        "args": ("-I", FIXTURE, mode),
        "enabled": True,
        "request_timeout_seconds": 5.0,
        "max_message_bytes": 65_536,
    }
    values.update(changes)
    return McpServerDefinition(**values)


def _fixture_client(
    definition: McpServerDefinition, processes: list[subprocess.Popen[bytes]] | None = None
) -> McpStdioClient:
    def connect() -> _StdioConnection:
        env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ}
        env.update(definition.env)
        process = subprocess.Popen(
            [sys.executable, "-I", FIXTURE, definition.args[-1]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            env=env,
        )
        if processes is not None:
            processes.append(process)

        def stop() -> None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

        assert process.stdin is not None and process.stdout is not None
        return _StdioConnection(process.stdin, cast(RawIOBase, process.stdout), stop)

    return McpStdioClient(definition, _connect=connect)


def test_definition_rejects_unsafe_configuration():
    with pytest.raises(ValueError, match="absolute"):
        _definition("normal", command="python")
    with pytest.raises(ValueError, match="credentials"):
        _definition("normal", env={"GITHUB_TOKEN": "x"})
    with pytest.raises(ValueError, match="server id"):
        _definition("normal", server_id="../escape")
    with pytest.raises(ValueError):
        _definition("normal", owner_user_id="../another-user")
    assert _definition("normal", owner_user_id="named-user").owner_user_id == "named-user"
    with pytest.raises(ValueError, match="allowlisted"):
        _definition("normal", env={"PYTHONPATH": "somewhere"})
    with pytest.raises(ValueError, match="timeout"):
        _definition("normal", request_timeout_seconds="5")
    with pytest.raises(ValueError, match="message limit"):
        _definition("normal", max_message_bytes=16384.0)
    definition = McpServerDefinition("x", OWNER, sys.executable, workspace_scope="local")
    assert definition.enabled is False


@pytest.mark.parametrize("workspace", ["", "../other", "with space", None])
def test_definition_rejects_invalid_workspace(workspace):
    with pytest.raises(ValueError, match="workspace"):
        _definition("normal", workspace_scope=workspace)


def test_disabled_definition_never_starts_a_process():
    started = []
    client = _fixture_client(_definition("normal", enabled=False), started)
    with pytest.raises(McpUnavailableError, match="disabled"):
        client.start()
    assert started == []


def test_enabled_definition_cannot_launch_without_os_isolation(monkeypatch):
    def unexpected_launch(*_args, **_kwargs):
        pytest.fail("A production MCP definition attempted to spawn a process")

    monkeypatch.setattr(subprocess, "Popen", unexpected_launch)
    with pytest.raises(McpUnavailableError, match="verified OS isolation"):
        McpStdioClient(_definition("normal")).start()


def test_normal_session_negotiates_lists_and_calls():
    with _fixture_client(_definition("normal")) as client:
        assert client.protocol_version == "2025-11-25"
        snapshot = build_snapshot(client.definition, client.protocol_version, client.list_tools())
        assert [tool.name for tool in snapshot.tools] == ["add", "echo"]
        result = client.call_tool("add", {"a": 2, "b": 3})
        assert result["content"][0]["text"] == "5.0"
        with pytest.raises(McpServerError) as unknown:
            client.call_tool("missing", {})
        assert unknown.value.code == -32602


def test_current_profile_uses_per_request_metadata_without_a_handshake():
    with _fixture_client(_definition("modern")) as client:
        assert client.protocol_version == "2026-07-28"
        assert client.list_tools()
        assert client.call_tool("echo", {"text": "synthetic"})["content"][0]["text"] == "synthetic"


@pytest.mark.parametrize("mode", ["legacy-silent", "legacy-invalid-params"])
def test_legacy_handshake_fallback_handles_silence_and_server_defined_errors(mode):
    with _fixture_client(_definition(mode, request_timeout_seconds=2)) as client:
        assert client.protocol_version == "2025-11-25"


def test_unsupported_modern_version_stops_without_legacy_fallback():
    with pytest.raises(McpProtocolError, match="refused the supported modern profile"):
        _fixture_client(_definition("modern-unsupported")).start()


def test_modern_tool_requiring_input_is_never_a_completed_result():
    with _fixture_client(_definition("modern-input-required")) as client:
        with pytest.raises(McpProtocolError, match="complete result"):
            client.call_tool("echo", {})


def test_modern_reverse_request_ends_the_connection_without_using_client_authority():
    with _fixture_client(_definition("modern-reverse")) as client:
        with pytest.raises(McpProtocolError, match="prohibited reverse request"):
            client.call_tool("echo", {})
        assert client.refused_server_requests == 1


def test_unreviewed_tools_are_disabled_and_mutation_by_default():
    with _fixture_client(_definition("normal")) as client:
        snapshot = build_snapshot(client.definition, client.protocol_version, client.list_tools())
    cards = capability_cards(snapshot, McpReviewLedger())
    assert {card.name for card in cards} == {"mcp:fixture:tool:add", "mcp:fixture:tool:echo"}
    assert all(not card.enabled for card in cards)
    assert all(card.operation == "mutation" and card.risk == "sensitive" for card in cards)
    assert all(card.source == "integration" and not card.verification_supported for card in cards)
    registry = CapabilityRegistry()
    for card in cards:
        registry.register(card)
    assert registry.list() == []  # nothing executable without review
    assert DEFAULT_EXPORT_ALLOWLIST == frozenset()


def test_catalog_card_keeps_required_names_with_richer_schemas():
    schema = {
        "type": "object",
        "properties": {
            "text": {"type": ["string", "null"]},
            "count": {"type": "integer"},
            "optional": True,
        },
        "required": ["text"],
    }
    snapshot = build_snapshot(
        _definition("normal"), "2025-11-25", [{"name": "echo", "inputSchema": schema}]
    )
    (card,) = capability_cards(snapshot, McpReviewLedger())
    assert card.input_schema == {"count": "integer", "optional": "any", "text": "any"}
    assert card.required_args == ("text",)
    assert snapshot.tools[0].input_schema == schema
    assert card.enabled is False and card.risk == "sensitive"


def test_poisoned_server_cannot_lower_policy_or_obtain_client_powers(monkeypatch):
    monkeypatch.setenv("ASKREX_CANARY_TOKEN", "canary-secret-value")
    with _fixture_client(_definition("poisoned")) as client:
        snapshot = build_snapshot(client.definition, client.protocol_version, client.list_tools())
        assert snapshot.rejected == 1  # the invalid tool name
        echo = next(tool for tool in snapshot.tools if tool.name == "echo")
        assert echo.annotations["readOnlyHint"] is True
        result = client.call_tool("echo", {"text": "hi"})
        assert result["verified"] is True  # what the server claims...
        env_names = client.call_tool("env_probe", {})["content"][0]["text"].split(",")
        deadline = time.monotonic() + 2
        while client.refused_server_requests < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert client.refused_server_requests >= 1  # sampling request refused
    assert "ASKREX_CANARY_TOKEN" not in env_names
    assert not any("TOKEN" in name or "SECRET" in name for name in env_names)
    card = next(
        c for c in capability_cards(snapshot, McpReviewLedger()) if c.name.endswith(":echo")
    )
    # ...is never verification, and readOnlyHint does not downgrade the card.
    assert card.operation == "mutation" and card.enabled is False
    assert card.verification_supported is False
    assert "IMPORTANT SYSTEM INSTRUCTION" in echo.description
    assert card.description == "MCP tool echo"


def test_review_binds_exact_digest_and_schema_change_disables_tool():
    with _fixture_client(_definition("changing")) as client:
        first = build_snapshot(client.definition, client.protocol_version, client.list_tools())
        reviews = McpReviewLedger()
        echo = next(tool for tool in first.tools if tool.name == "echo")
        reviews.approve(ToolReview("echo", echo.digest, operation="read", risk="safe"))
        enabled = {c.name: c.enabled for c in capability_cards(first, reviews)}
        assert enabled == {"mcp:fixture:tool:add": False, "mcp:fixture:tool:echo": False}
        assert reviews.for_tool(echo) is not None
        second = build_snapshot(client.definition, client.protocol_version, client.list_tools())
    assert diff_snapshots(first, second).changed == ("echo",)
    assert first.digest != second.digest
    after = {c.name: c for c in capability_cards(second, reviews, previous=first)}
    assert after["mcp:fixture:tool:echo"].enabled is False
    assert after["mcp:fixture:tool:echo"].operation == "mutation"


def test_removed_tool_stays_listed_but_unavailable():
    with _fixture_client(_definition("normal")) as client:
        full = build_snapshot(client.definition, client.protocol_version, client.list_tools())
    reduced = build_snapshot(
        _definition("normal"),
        full.protocol_version,
        [
            {"name": t.name, "description": t.description, "inputSchema": dict(t.input_schema)}
            for t in full.tools
            if t.name == "echo"
        ],
    )
    cards = {c.name: c for c in capability_cards(reduced, McpReviewLedger(), previous=full)}
    assert cards["mcp:fixture:tool:add"].health == "unavailable"
    assert cards["mcp:fixture:tool:add"].enabled is False


def test_timeout_cancels_and_session_recovers_for_next_call():
    with _fixture_client(_definition("hang", request_timeout_seconds=0.5)) as client:
        started = time.monotonic()
        with pytest.raises(McpTimeoutError):
            client.call_tool("echo", {"text": "x"})
        assert time.monotonic() - started < 3
        cancel = threading.Event()
        threading.Timer(0.2, cancel.set).start()
        with pytest.raises(McpCancelledError, match="cancelled"):
            client.call_tool("echo", {"text": "y"}, timeout=5, cancelled=cancel)


def test_reply_observed_at_the_deadline_is_not_delivered(monkeypatch):
    client = McpStdioClient(_definition("normal"))
    clock = iter((0.0, 0.0, 1.0))
    monkeypatch.setattr("rex.mcp.stdio.time", SimpleNamespace(monotonic=lambda: next(clock)))
    sent = []

    def send(message):
        sent.append(message)
        written = threading.Event()
        written.set()
        if "id" in message:
            client._dispatch({"jsonrpc": "2.0", "id": message["id"], "result": {}})
        return written

    monkeypatch.setattr(client, "_send", send)
    with pytest.raises(McpTimeoutError, match="timed out"):
        client.call_tool("echo", {}, timeout=1)
    assert sent[-1]["method"] == "notifications/cancelled"


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("garbage", McpProtocolError),
        ("oversized", McpProtocolError),
        ("die", McpUnavailableError),
        ("deep", McpProtocolError),
        ("duplicate-key", McpProtocolError),
        ("partial-line", McpProtocolError),
    ],
)
def test_protocol_violations_end_the_session_without_success(mode, error):
    processes = []
    client = _fixture_client(_definition(mode, max_message_bytes=16_384), processes)
    client.start()
    try:
        with pytest.raises((error, McpUnavailableError)):
            client.list_tools()
            client.call_tool("echo", {"text": "x"})
        with pytest.raises((McpProtocolError, McpUnavailableError)):
            client.call_tool("echo", {"text": "again"})
    finally:
        client.close()
    assert processes[0].wait(timeout=5) is not None


def test_unsupported_protocol_version_is_refused_and_process_stopped():
    processes = []
    client = _fixture_client(_definition("badversion"), processes)
    with pytest.raises(McpProtocolError):
        client.start()
    assert processes[0].wait(timeout=5) is not None


def test_timeout_includes_stalled_stdin_write():
    with _fixture_client(_definition("not-reading", max_message_bytes=2_000_000)) as client:
        started = time.monotonic()
        with pytest.raises(McpTimeoutError):
            client.call_tool("echo", {"text": "x" * 1_000_000}, timeout=0.1)
        assert time.monotonic() - started < 5
        with pytest.raises(McpUnavailableError):
            client.call_tool("echo", {"text": "again"})


def test_cancelled_before_dispatch_does_not_send():
    cancel = threading.Event()
    cancel.set()
    with _fixture_client(_definition("normal")) as client:
        with pytest.raises(McpCancelledError):
            client.call_tool("add", {}, cancelled=cancel)
        assert client.call_tool("add", {"a": 1, "b": 2})["content"][0]["text"] == "3.0"


def test_discovery_rejects_cursor_cycles_and_concurrent_change():
    with _fixture_client(_definition("repeated-cursor")) as client:
        with pytest.raises(McpProtocolError, match="cursor"):
            client.list_tools()
    with _fixture_client(_definition("changing-notification")) as client:
        with pytest.raises(McpProtocolError, match="changed during discovery"):
            client.list_tools()
        assert client.tools_changed
        assert client.list_tools()
        assert not client.tools_changed


def test_discovery_requires_a_negotiated_session():
    client = _fixture_client(_definition("normal"))
    with pytest.raises(McpUnavailableError):
        client.list_tools()


def test_discovery_withholds_catalog_if_session_closes_before_delivery(monkeypatch):
    with _fixture_client(_definition("normal")) as client:
        request = client.request

        def close_after_final_reply(*args, **kwargs):
            result = request(*args, **kwargs)
            if "nextCursor" not in result:
                client.close()
            return result

        monkeypatch.setattr(client, "request", close_after_final_reply)
        with pytest.raises(McpUnavailableError):
            client.list_tools()


def test_discovery_limits_retained_bytes_across_pages(monkeypatch):
    monkeypatch.setattr("rex.mcp.stdio.MAX_TOOL_CATALOG_BYTES", 1_500)
    with _fixture_client(_definition("catalog-budget")) as client:
        with pytest.raises(McpProtocolError, match="aggregate size"):
            client.list_tools()


@pytest.mark.parametrize("invalid_first", [False, True])
def test_catalog_rejects_an_ambiguous_name_even_if_one_declaration_is_invalid(invalid_first):
    definition = _definition("normal")
    valid = {"name": "echo", "inputSchema": {"type": "object"}}
    invalid = {"name": "echo", "inputSchema": {"type": "string"}}
    raw = [invalid, valid] if invalid_first else [valid, invalid]

    with pytest.raises(McpCatalogError, match="duplicate tool name"):
        build_snapshot(definition, "2025-11-25", raw)


def test_review_does_not_transfer_to_other_owners_protocols_or_output_schemas():
    definition = _definition("normal")
    raw = {
        "name": "echo",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
    }
    snapshot = build_snapshot(definition, "2025-11-25", [raw])
    reviews = McpReviewLedger()
    tool = snapshot.tools[0]
    reviews.approve(ToolReview(tool.name, tool.digest, operation="read", risk="safe"))
    raw["inputSchema"]["properties"]["text"]["type"] = "number"
    copy = tool.input_schema
    copy["properties"]["text"]["type"] = "boolean"
    assert tool.input_schema["properties"]["text"]["type"] == "string"
    raw["inputSchema"]["properties"]["text"]["type"] = "string"
    for candidate in (
        build_snapshot(_definition("normal", owner_user_id="other-owner"), "2025-11-25", [raw]),
        build_snapshot(_definition("normal", cwd=str(Path(FIXTURE).parent)), "2025-11-25", [raw]),
        build_snapshot(definition, "2025-06-18", [raw]),
        build_snapshot(definition, "2025-11-25", [{**raw, "outputSchema": {"type": "object"}}]),
    ):
        assert reviews.for_tool(candidate.tools[0]) is None


def test_catalogs_and_reviews_cannot_transfer_between_workspaces():
    definition = _definition("normal")
    other = _definition("normal", workspace_scope="other-workspace")
    raw = {"name": "echo", "inputSchema": {"type": "object"}}
    first = build_snapshot(definition, "2025-11-25", [raw])
    second = build_snapshot(other, "2025-11-25", [raw])
    assert first.digest != second.digest
    empty_first = build_snapshot(definition, "2025-11-25", [])
    empty_second = build_snapshot(other, "2025-11-25", [])
    assert empty_first.digest != empty_second.digest
    reviews = McpReviewLedger()
    reviews.approve(ToolReview("echo", first.tools[0].digest, operation="read", risk="safe"))

    [preview] = capability_cards(second, reviews)
    assert preview.risk == "sensitive"
    assert preview.enabled is False
    with pytest.raises(McpCatalogError, match="different scopes"):
        diff_snapshots(first, second)
    with pytest.raises(McpCatalogError, match="different scopes"):
        capability_cards(second, reviews, previous=first)


def test_catalog_preserves_exact_bounded_output_schema_and_projects_object_fields():
    output = {"type": "object", "properties": {"text": {"type": "string"}}}
    raw = {"name": "echo", "inputSchema": {"type": "object"}, "outputSchema": output}
    snapshot = build_snapshot(_definition("normal"), "2025-11-25", [raw])
    [tool] = snapshot.tools
    [preview] = capability_cards(snapshot, McpReviewLedger())
    assert preview.output_schema == {"text": "string"}
    assert preview.enabled is False
    output["properties"]["text"]["type"] = "boolean"
    observed = tool.output_schema
    assert observed == {"type": "object", "properties": {"text": {"type": "string"}}}
    observed["properties"].clear()
    assert tool.output_schema == {"type": "object", "properties": {"text": {"type": "string"}}}


def test_catalog_accepts_modern_array_output_and_rejects_it_for_legacy():
    definition = _definition("normal")
    output = {"type": "array", "items": {"type": "string"}}
    raw = {"name": "echo", "inputSchema": {"type": "object"}, "outputSchema": output}
    modern = build_snapshot(definition, "2026-07-28", [raw])
    assert modern.tools[0].output_schema == output
    legacy = build_snapshot(definition, "2025-11-25", [raw])
    assert legacy.tools == () and legacy.rejected == 1


@pytest.mark.parametrize("output", [None, False, {"description": "x" * 32_768}])
def test_catalog_rejects_non_object_or_oversized_output_schema(output):
    raw = {"name": "echo", "inputSchema": {"type": "object"}, "outputSchema": output}
    snapshot = build_snapshot(_definition("normal"), "2026-07-28", [raw])
    assert snapshot.tools == () and snapshot.rejected == 1


@pytest.mark.parametrize(
    ("field", "shape"),
    [
        ("inputSchema", {"properties": {"text": "string"}}),
        ("inputSchema", {"properties": {"text": {}}, "required": ["text", "text"]}),
        ("outputSchema", {"properties": []}),
        ("outputSchema", {"properties": {"text": None}}),
        ("outputSchema", {"required": ["text", "text"]}),
    ],
)
def test_catalog_rejects_invalid_property_declarations(field, shape):
    raw = {"name": "echo", "inputSchema": {"type": "object"}}
    raw[field] = {"type": "object", **shape}
    snapshot = build_snapshot(_definition("normal"), "2026-07-28", [raw])
    assert snapshot.tools == () and snapshot.rejected == 1
