"""Bounded MCP catalog discovery over an explicitly supplied HTTP exchange.

There is no default network exchange or tool dispatch. Disabled loopback drafts
can be exercised with synthetic exchanges while live transport remains gated.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from .catalog import McpSnapshot, build_snapshot
from .definition import McpServerDefinition
from .stdio import (
    MAX_TOOL_CATALOG_BYTES,
    MAX_TOOL_PAGES,
    MAX_TOOLS,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpCancelledError,
    McpError,
    McpProtocolError,
    McpTimeoutError,
    McpUnavailableError,
)
from .wire import CLIENT_INFO, MODERN_VERSION, decode_message, modern_params

_LEGACY_HTTP_VERSION = "2025-11-25"


@dataclass(frozen=True, slots=True)
class HttpReply:
    status: int
    content_type: str
    body: bytes
    session_id: str | None = None


# Endpoint, headers, body, timeout in seconds, maximum response bytes.
HttpExchange = Callable[[str, dict[str, str], bytes, float, int], HttpReply]
HttpSessionClose = Callable[[str, dict[str, str], float], None]


def _sse_events(body: bytes) -> Iterator[bytes]:
    data: list[bytes] = []
    normalized = body.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    for raw_line in BytesIO(normalized):
        if not raw_line.endswith(b"\n"):
            return
        line = raw_line[:-1]
        if not line:
            if data:
                yield b"\n".join(data)
                data.clear()
            continue
        field, _, value = line.partition(b":")
        if field == b"data":
            data.append(value.removeprefix(b" "))


def _catalog_result(reply: HttpReply, request_id: int) -> dict[str, Any]:
    if reply.status != 200:
        raise McpProtocolError("MCP HTTP catalog request was refused")
    media_type = reply.content_type.partition(";")[0].strip().lower()
    if media_type not in {"application/json", "text/event-stream"}:
        raise McpProtocolError("Unsupported MCP HTTP response type")
    is_stream = media_type == "text/event-stream"
    frames = _sse_events(reply.body) if is_stream else iter((reply.body,))
    matched_result: dict[str, Any] | None = None
    for frame in frames:
        if is_stream and not frame:
            continue  # Older Streamable HTTP can start an SSE stream with empty data.
        try:
            message = decode_message(frame)
        except ValueError as exc:
            raise McpProtocolError(str(exc)) from None
        if "method" in message:
            if (
                is_stream
                and isinstance(message["method"], str)
                and not {"id", "result", "error"}.intersection(message)
            ):
                continue
            raise McpProtocolError("Unexpected MCP HTTP server request")
        result = message.get("result")
        if (
            type(message.get("id")) is not int
            or message["id"] != request_id
            or "error" in message
            or not isinstance(result, dict)
        ):
            raise McpProtocolError("MCP HTTP response does not match the catalog request")
        if matched_result is not None:
            raise McpProtocolError("MCP HTTP stream repeated the catalog response")
        matched_result = result
    if matched_result is None:
        raise McpProtocolError("MCP HTTP stream ended before the catalog response")
    return matched_result


def _legacy_session(reply: HttpReply) -> tuple[dict[str, Any], str, str | None]:
    result = _catalog_result(reply, 0)
    version = result.get("protocolVersion")
    if (
        not isinstance(version, str)
        or version not in SUPPORTED_PROTOCOL_VERSIONS
        or version == MODERN_VERSION
    ):
        raise McpProtocolError("MCP HTTP server selected an unsupported protocol")
    session_id = reply.session_id
    if session_id is not None and (
        not isinstance(session_id, str) or not re.fullmatch(r"[\x21-\x7e]{1,256}", session_id)
    ):
        raise McpProtocolError("MCP HTTP server returned an invalid session identifier")
    return result, version, session_id


def discover_http_catalog(
    definition: McpServerDefinition,
    exchange: HttpExchange,
    *,
    cancelled: Callable[[], bool] | None = None,
    legacy: bool = False,
    close_session: HttpSessionClose | None = None,
    deadline_monotonic: float | None = None,
) -> McpSnapshot:
    """Discover a catalog through the selected profile with one deadline and byte budget."""
    if definition.endpoint is None or definition.enabled:
        raise ValueError("A disabled MCP HTTP draft is required")
    endpoint = definition.endpoint
    deadline = time.monotonic() + definition.request_timeout_seconds
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)

    def remaining(*, allow_cancelled: bool = False) -> float:
        if (
            cancelled is not None
            and (not allow_cancelled or time.monotonic() >= deadline)
            and cancelled()
        ):
            raise McpCancelledError("MCP HTTP catalog discovery cancelled")
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise McpTimeoutError("MCP HTTP catalog discovery timed out")
        return timeout

    headers = {
        "MCP-Protocol-Version": MODERN_VERSION,
        "Mcp-Method": "tools/list",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    budget = MAX_TOOL_CATALOG_BYTES
    session_id: str | None = None

    def post(message: dict[str, Any], *, initialize: bool = False) -> HttpReply:
        nonlocal budget
        body = json.dumps(message, separators=(",", ":")).encode("utf-8")
        limit = min(definition.max_message_bytes, budget)
        if len(body) > definition.max_message_bytes or limit <= 0:
            raise McpProtocolError("MCP HTTP catalog exceeds its byte limit")
        timeout = remaining()
        try:
            reply = exchange(endpoint, headers.copy(), body, timeout, limit)
        except TimeoutError:
            remaining()
            raise McpTimeoutError("MCP HTTP catalog exchange timed out") from None
        except OSError:
            remaining()
            raise McpUnavailableError("MCP HTTP catalog exchange failed") from None
        # An initialize reply may establish a session just as cancellation arrives.
        # Within the original deadline, inspect that one reply so it can be closed.
        remaining(allow_cancelled=initialize)
        if len(reply.body) > limit:
            remaining()
            raise McpProtocolError("MCP HTTP catalog exceeds its byte limit")
        budget -= len(reply.body)
        if not initialize and reply.session_id is not None and reply.session_id != session_id:
            raise McpProtocolError("MCP HTTP session identity changed unexpectedly")
        return reply

    version = MODERN_VERSION
    tools: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    params: dict[str, Any] = {}
    try:
        if legacy:
            if close_session is None:
                raise ValueError("A session close operation is required for legacy MCP HTTP")
            headers.pop("Mcp-Method")
            headers["MCP-Protocol-Version"] = _LEGACY_HTTP_VERSION
            reply = post(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": _LEGACY_HTTP_VERSION,
                        "clientInfo": CLIENT_INFO,
                        "capabilities": {},
                    },
                },
                initialize=True,
            )
            try:
                result, version, session_id = _legacy_session(reply)
            except McpProtocolError:
                remaining()
                raise
            headers["MCP-Protocol-Version"] = version
            if session_id is not None:
                headers["Mcp-Session-Id"] = session_id
            remaining()
            capabilities = result.get("capabilities")
            info = result.get("serverInfo")
            if (
                not isinstance(info, dict)
                or any(
                    not isinstance(info.get(key), str) or not info[key].strip()
                    for key in ("name", "version")
                )
                or not isinstance(capabilities, dict)
                or not isinstance(capabilities.get("tools"), dict)
            ):
                raise McpProtocolError("MCP HTTP server did not negotiate a tools catalog")
            reply = post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            if reply.status != 202 or reply.body:
                raise McpProtocolError("MCP HTTP initialized notification was refused")

        for request_id in range(1, MAX_TOOL_PAGES + 1):
            reply = post(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/list",
                    "params": params if legacy else modern_params(params),
                }
            )
            result = _catalog_result(reply, request_id)
            page, cursor = _catalog_page(result, len(tools), seen_cursors)
            tools.extend(page)
            if cursor is None:
                snapshot = build_snapshot(definition, version, tools)
                remaining()
                break
            seen_cursors.add(cursor)
            params = {"cursor": cursor}
        else:
            raise McpProtocolError("MCP HTTP catalog did not finish within the page limit")
    finally:
        # A cancelled catalog cannot publish a result, but its established
        # session can still be closed inside the original deadline.
        close_timeout = deadline - time.monotonic()
        if session_id is not None and close_session is not None and close_timeout > 0:
            try:
                close_session(endpoint, headers.copy(), close_timeout)
            except (McpError, OSError):
                pass  # Cleanup is best-effort and cannot replace the catalog outcome.
    remaining()
    return snapshot


def _catalog_page(
    result: dict[str, Any], tool_count: int, seen_cursors: set[str]
) -> tuple[list[dict[str, Any]], str | None]:
    page = result.get("tools")
    if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
        raise McpProtocolError("MCP HTTP tools/list result is invalid")
    if tool_count + len(page) > MAX_TOOLS:
        raise McpProtocolError("MCP HTTP server declared too many tools")
    if "nextCursor" not in result:
        return page, None
    cursor = result["nextCursor"]
    if not isinstance(cursor, str) or not 0 < len(cursor) <= 512 or cursor in seen_cursors:
        raise McpProtocolError("MCP HTTP tools/list cursor is invalid")
    return page, cursor
