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
from functools import partial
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
_MAX_CATALOG_RESUMES = 3


@dataclass(frozen=True, slots=True)
class HttpReply:
    status: int
    content_type: str
    body: bytes
    session_id: str | None = None
    complete: bool = True


# Endpoint, headers, body, timeout in seconds, maximum response bytes.
HttpExchange = Callable[[str, dict[str, str], bytes, float, int], HttpReply]
HttpResume = Callable[[str, dict[str, str], float, int], HttpReply]
HttpSessionClose = Callable[[str, dict[str, str], float], None]


@dataclass(slots=True)
class _StreamPosition:
    event_id: str | None = None
    retry_ms: int = 0


def _sse_events(body: bytes, position: _StreamPosition | None) -> Iterator[bytes]:
    data: list[bytes] = []
    event_id: bytes | None = None
    normalized = body.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    for raw_line in BytesIO(normalized):
        if not raw_line.endswith(b"\n"):
            return
        line = raw_line[:-1]
        if not line:
            if data:
                if position is not None:
                    # Resume from the last complete event only. An untracked
                    # event or an unsafe header value cannot be a cursor.
                    position.event_id = (
                        event_id.decode("ascii")
                        if event_id is not None and re.fullmatch(rb"[\x21-\x7e]{1,256}", event_id)
                        else None
                    )
                yield b"\n".join(data)
                data.clear()
            event_id = None
            continue
        field, _, value = line.partition(b":")
        value = value.removeprefix(b" ")
        if field == b"data":
            data.append(value)
        elif position is not None and field == b"id":
            event_id = value
        elif position is not None and field == b"retry" and value.isdigit():
            # Even the maximum draft deadline is far below this cap. Treat
            # larger values as beyond the deadline without parsing a huge int.
            delay = value.lstrip(b"0") or b"0"
            position.retry_ms = int(delay) if len(delay) <= 9 else 1_000_000_000


def _catalog_frame_result(
    frame: bytes, request_id: int, *, is_stream: bool
) -> dict[str, Any] | None:
    """Return a matching result, ignoring only SSE notifications."""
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
            return None
        raise McpProtocolError("Unexpected MCP HTTP server request")
    result = message.get("result")
    if (
        type(message.get("id")) is not int
        or message["id"] != request_id
        or "error" in message
        or not isinstance(result, dict)
    ):
        raise McpProtocolError("MCP HTTP response does not match the catalog request")
    return result


def _catalog_is_stream(reply: HttpReply, position: _StreamPosition | None) -> bool:
    if reply.status != 200:
        raise McpProtocolError("MCP HTTP catalog request was refused")
    media_type = reply.content_type.partition(";")[0].strip().lower()
    if media_type not in {"application/json", "text/event-stream"}:
        raise McpProtocolError("Unsupported MCP HTTP response type")
    is_stream = media_type == "text/event-stream"
    if not reply.complete and (position is None or not is_stream):
        raise McpProtocolError("MCP HTTP catalog body ended prematurely")
    return is_stream


def _catalog_result(
    reply: HttpReply, request_id: int, *, position: _StreamPosition | None = None
) -> dict[str, Any] | None:
    is_stream = _catalog_is_stream(reply, position)
    if position is not None:
        position.event_id = None
    frames = _sse_events(reply.body, position) if is_stream else iter((reply.body,))
    matched_result: dict[str, Any] | None = None
    for frame in frames:
        if is_stream and not frame:
            continue  # Older Streamable HTTP can start an SSE stream with empty data.
        result = _catalog_frame_result(frame, request_id, is_stream=is_stream)
        if result is None:
            continue
        if matched_result is not None:
            raise McpProtocolError("MCP HTTP stream repeated the catalog response")
        matched_result = result
    if not reply.complete and matched_result is not None:
        # An incomplete reply can supply a resume cursor only. The missing
        # bytes might otherwise hide a contradictory terminal frame.
        raise McpProtocolError("MCP HTTP catalog body ended prematurely")
    if matched_result is None and (position is None or position.event_id is None):
        raise McpProtocolError("MCP HTTP stream ended before the catalog response")
    return matched_result


def _legacy_session(result: dict[str, Any], session_id: str | None) -> tuple[str, str | None]:
    version = result.get("protocolVersion")
    if (
        not isinstance(version, str)
        or version not in SUPPORTED_PROTOCOL_VERSIONS
        or version == MODERN_VERSION
    ):
        raise McpProtocolError("MCP HTTP server selected an unsupported protocol")
    if session_id is not None and (
        not isinstance(session_id, str) or not re.fullmatch(r"[\x21-\x7e]{1,256}", session_id)
    ):
        raise McpProtocolError("MCP HTTP server returned an invalid session identifier")
    return version, session_id


def _catalog_collections(result: dict[str, Any]) -> tuple[str, ...]:
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict):
        raise McpProtocolError("MCP HTTP server returned invalid catalog capabilities")
    collections = tuple(name for name in ("tools", "resources", "prompts") if name in capabilities)
    if any(not isinstance(capabilities[name], dict) for name in collections):
        raise McpProtocolError("MCP HTTP server did not negotiate a valid catalog")
    return collections


def discover_http_catalog(
    definition: McpServerDefinition,
    exchange: HttpExchange,
    *,
    cancelled: Callable[[], bool] | None = None,
    legacy: bool = False,
    close_session: HttpSessionClose | None = None,
    resume_exchange: HttpResume | None = None,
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
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    budget = MAX_TOOL_CATALOG_BYTES
    session_id: str | None = None

    def request(
        send: Callable[[float, int], HttpReply],
        *,
        limit: int = definition.max_message_bytes,
        initialize: bool = False,
    ) -> HttpReply:
        nonlocal budget
        limit = min(limit, budget)
        if limit <= 0:
            raise McpProtocolError("MCP HTTP catalog exceeds its byte limit")
        timeout = remaining()
        try:
            reply = send(timeout, limit)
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

    def post(message: dict[str, Any], *, initialize: bool = False) -> HttpReply:
        body = json.dumps(message, separators=(",", ":")).encode("utf-8")
        if len(body) > definition.max_message_bytes:
            raise McpProtocolError("MCP HTTP catalog exceeds its byte limit")
        request_headers = headers.copy()
        if not legacy:
            request_headers["Mcp-Method"] = message["method"]
        return request(
            lambda timeout, limit: exchange(endpoint, request_headers, body, timeout, limit),
            initialize=initialize,
        )

    resumes_left = _MAX_CATALOG_RESUMES

    def read_result(reply: HttpReply, request_id: int, *, allow_resume: bool) -> dict[str, Any]:
        nonlocal resumes_left
        resume = resume_exchange if allow_resume else None
        position = _StreamPosition() if resume is not None else None
        response_budget = definition.max_message_bytes - len(reply.body)
        result = _catalog_result(reply, request_id, position=position)
        resumed_ids: set[str] = set()
        while result is None:
            assert resume is not None and position is not None and position.event_id is not None
            event_id = position.event_id
            if resumes_left == 0 or event_id in resumed_ids:
                raise McpProtocolError("MCP HTTP catalog resumption did not make progress")
            resumed_ids.add(event_id)
            resumes_left -= 1
            delay = position.retry_ms / 1000
            if delay >= remaining():
                raise McpTimeoutError("MCP HTTP catalog retry exceeds its deadline")
            retry_at = time.monotonic() + delay
            while (wait := retry_at - time.monotonic()) > 0:
                time.sleep(min(wait, remaining(), 0.1))
            resume_headers = {**headers, "Accept": "text/event-stream", "Last-Event-ID": event_id}
            resume_headers.pop("Content-Type")
            reply = request(partial(resume, endpoint, resume_headers), limit=response_budget)
            if reply.content_type.partition(";")[0].strip().lower() != "text/event-stream":
                raise McpProtocolError("MCP HTTP resumption did not return an SSE stream")
            response_budget -= len(reply.body)
            result = _catalog_result(reply, request_id, position=position)
        if (
            resumed_ids
            and request_id == 0
            and result.get("protocolVersion") != _LEGACY_HTTP_VERSION
        ):
            raise McpProtocolError("MCP HTTP resumed initialization selected a different protocol")
        if not legacy and result.get("resultType") != "complete":
            raise McpProtocolError("MCP HTTP server did not return a complete catalog result")
        return result

    version = MODERN_VERSION
    request_id = 0
    entry_count = 0

    def list_catalog(collection: str) -> list[dict[str, Any]]:
        nonlocal request_id, entry_count
        entries: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        params: dict[str, Any] = {}
        for _ in range(MAX_TOOL_PAGES):
            request_id += 1
            reply = post(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": f"{collection}/list",
                    "params": params if legacy else modern_params(params),
                }
            )
            result = read_result(reply, request_id, allow_resume=version == _LEGACY_HTTP_VERSION)
            page, cursor = _catalog_page(result, collection, entry_count, seen_cursors)
            entries.extend(page)
            entry_count += len(page)
            if cursor is None:
                return entries
            seen_cursors.add(cursor)
            params = {"cursor": cursor}
        raise McpProtocolError("MCP HTTP catalog did not finish within the page limit")

    try:
        if legacy:
            if close_session is None:
                raise ValueError("A session close operation is required for legacy MCP HTTP")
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
                # A session header cannot be used until the matching InitializeResult.
                # Only a stateless stream can be resumed before that result arrives.
                initialized = read_result(reply, 0, allow_resume=reply.session_id is None)
                version, session_id = _legacy_session(initialized, reply.session_id)
            except McpProtocolError:
                remaining()
                raise
            headers["MCP-Protocol-Version"] = version
            if session_id is not None:
                headers["Mcp-Session-Id"] = session_id
            remaining()
            info = initialized.get("serverInfo")
            if not isinstance(info, dict) or any(
                not isinstance(info.get(key), str) or not info[key].strip()
                for key in ("name", "version")
            ):
                raise McpProtocolError("MCP HTTP server returned invalid catalog capabilities")
            collections = _catalog_collections(initialized)
            if not collections:
                raise McpProtocolError("MCP HTTP server did not negotiate a valid catalog")
            reply = post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            if reply.status != 202 or reply.body:
                raise McpProtocolError("MCP HTTP initialized notification was refused")
        else:
            reply = post(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "server/discover",
                    "params": modern_params({}),
                }
            )
            discovered = read_result(reply, 0, allow_resume=False)
            versions = discovered.get("supportedVersions")
            if (
                not isinstance(versions, list)
                or not all(
                    isinstance(item, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", item)
                    for item in versions
                )
                or len(set(versions)) != len(versions)
                or MODERN_VERSION not in versions
            ):
                raise McpProtocolError("MCP HTTP server did not advertise the selected protocol")
            collections = _catalog_collections(discovered)

        pages = {collection: list_catalog(collection) for collection in collections}
        snapshot = build_snapshot(
            definition,
            version,
            pages.get("tools", ()),
            raw_resources=pages.get("resources"),
            raw_prompts=pages.get("prompts"),
        )
        remaining()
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
    result: dict[str, Any], collection: str, entry_count: int, seen_cursors: set[str]
) -> tuple[list[dict[str, Any]], str | None]:
    page = result.get(collection)
    if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
        raise McpProtocolError(f"MCP HTTP {collection}/list result is invalid")
    if entry_count + len(page) > MAX_TOOLS:
        raise McpProtocolError("MCP HTTP server declared too many catalog entries")
    if "nextCursor" not in result:
        return page, None
    cursor = result["nextCursor"]
    if not isinstance(cursor, str) or not 0 < len(cursor) <= 512 or cursor in seen_cursors:
        raise McpProtocolError(f"MCP HTTP {collection}/list cursor is invalid")
    return page, cursor
