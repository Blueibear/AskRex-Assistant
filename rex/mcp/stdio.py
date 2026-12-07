"""Bounded MCP client over stdio (MCP-01, first transport).

Implements the JSON-RPC 2.0 lifecycle used by MCP stdio servers: newline
delimited messages, per-request 2026-07-28 metadata, handshake compatibility
for earlier revisions, bounded tool listing and calls, and cancellation.

Security boundaries enforced here, independent of anything the server says:

* The transport has no subprocess launcher. Production starts fail closed
  until Core supplies an OS-isolated connection.
* Every message is size-bounded; malformed JSON-RPC ends the session.
* Server-initiated requests (sampling, roots, elicitation and anything else)
  are refused; the client never grants model access, files or user prompts.
* Tool descriptions, schemas, annotations and results are untrusted data.
  Results are returned as unverified tool output, never as verification.

This module is a transport. It confers no authority: callers must go through
the canonical capability, permission, approval and verification lifecycle.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import BufferedReader, RawIOBase
from typing import Any, BinaryIO, cast

from .definition import McpServerDefinition
from .wire import CLIENT_INFO, decode_message, modern_params
from .wire import MODERN_VERSION as _MODERN_VERSION

_LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SUPPORTED_PROTOCOL_VERSIONS = (_MODERN_VERSION, *_LEGACY_VERSIONS)
_MODERN_ERRORS = frozenset({-32020, -32021, -32022})
_DISCOVERY_TIMEOUT_SECONDS = 1.0
MAX_TOOL_PAGES = 20
MAX_TOOLS = 512
MAX_TOOL_CATALOG_BYTES = 4_194_304
_MAX_PENDING = 8
_MAX_QUEUE = 16
_REFUSED_METHOD = -32601


class McpError(RuntimeError):
    """Base class for MCP client failures (messages are content-free)."""


class McpProtocolError(McpError):
    """The server violated the protocol or a local bound."""


class McpTimeoutError(McpError):
    """A request did not complete in time; it was cancelled at the server."""


class McpCancelledError(McpError):
    """The caller cancelled the request."""


class McpServerError(McpError):
    """The server answered a request with a JSON-RPC error."""

    def __init__(self, code: int) -> None:
        super().__init__(f"MCP server returned error code {code}")
        self.code = code


class McpUnavailableError(McpError):
    """The server process is not running or the session is closed."""


@dataclass(slots=True)
class _Pending:
    event: threading.Event
    response: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _StdioConnection:
    """Pipes and teardown supplied by a trusted connection owner."""

    stdin: BinaryIO
    stdout: RawIOBase
    stop: Callable[[], None]


class McpStdioClient:
    """One bounded session with one local stdio MCP server."""

    def __init__(
        self,
        definition: McpServerDefinition,
        *,
        _connect: Callable[[], _StdioConnection] | None = None,
    ) -> None:
        self.definition = definition
        self._connect = _connect
        self._connection: _StdioConnection | None = None
        self._transport_stopped = False
        self._reader: threading.Thread | None = None
        self._writer: threading.Thread | None = None
        self._outbox: queue.Queue[tuple[bytes, threading.Event] | None] = queue.Queue(_MAX_QUEUE)
        self._state_lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 0
        self._closed = False
        self._failure: McpError | None = None
        self.protocol_version: str | None = None
        self.server_capabilities: Mapping[str, Any] = {}
        self._tools_generation = 0
        self._listed_generation = 0
        self.refused_server_requests = 0

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if not self.definition.enabled:
            raise McpUnavailableError("MCP server is disabled")
        if self._connect is None:
            raise McpUnavailableError("MCP stdio requires verified OS isolation")
        with self._state_lock:
            if self._connection is not None or self._closed:
                raise McpProtocolError("MCP session already started or closed")
            try:
                self._connection = self._connect()
            except OSError:
                raise McpUnavailableError("MCP stdio connection could not be started") from None
            self._writer = threading.Thread(target=self._write_loop, name="mcp-stdin", daemon=True)
            self._reader = threading.Thread(target=self._read_loop, name="mcp-stdio", daemon=True)
            self._writer.start()
            self._reader.start()
        self._initialize()

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.event.set()
        self._stop_writer()
        self._stop_transport()
        for thread in (self._writer, self._reader):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=0.5)

    def _stop_writer(self) -> None:
        try:
            self._outbox.put_nowait(None)
        except queue.Full:
            pass

    @property
    def tools_changed(self) -> bool:
        with self._state_lock:
            return self._tools_generation != self._listed_generation

    def __enter__(self) -> McpStdioClient:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _stop_transport(self) -> None:
        with self._state_lock:
            connection = self._connection
            if connection is None or self._transport_stopped:
                return
            self._transport_stopped = True
        connection.stop()

    # -- transport ---------------------------------------------------------

    def _fail(self, error: McpError) -> None:
        with self._state_lock:
            if self._closed or self._failure is not None:
                return
            self._failure = error
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.event.set()
        self._stop_writer()
        self._stop_transport()

    def _send(self, message: dict[str, Any]) -> threading.Event:
        try:
            data = (json.dumps(message, separators=(",", ":"), allow_nan=False) + "\n").encode()
        except (ValueError, TypeError, RecursionError):
            raise McpProtocolError("MCP request is not valid JSON") from None
        if len(data) > self.definition.max_message_bytes:
            raise McpProtocolError("MCP request exceeds the message limit")
        written = threading.Event()
        with self._state_lock:
            if self._closed or self._failure or self._connection is None:
                raise self._failure or McpUnavailableError("MCP session is not available")
            try:
                self._outbox.put_nowait((data, written))
            except queue.Full:
                raise McpUnavailableError("MCP write queue is full") from None
        return written

    def _write_loop(self) -> None:
        connection = self._connection
        assert connection is not None
        with connection.stdin as stream:
            while True:
                frame = self._outbox.get()
                with self._state_lock:
                    if frame is None or self._closed or self._failure:
                        return
                data, written = frame
                try:
                    remaining = memoryview(data)
                    while remaining:
                        size = stream.write(remaining)
                        if not size:
                            raise OSError
                        remaining = remaining[size:]
                except (OSError, ValueError):
                    self._fail(McpUnavailableError("MCP server stopped"))
                    return
                written.set()

    def _read_loop(self) -> None:
        connection = self._connection
        assert connection is not None
        limit = self.definition.max_message_bytes
        with BufferedReader(connection.stdout) as stream:
            while True:
                try:
                    line = stream.readline(limit + 1)
                except (OSError, ValueError):
                    line = b""
                if not line:
                    self._fail(McpUnavailableError("MCP server stopped"))
                    return
                if len(line) > limit or not line.endswith(b"\n"):
                    self._fail(McpProtocolError("MCP message exceeds the limit or is unterminated"))
                    return
                text = line.strip()
                if not text:
                    continue
                try:
                    message = decode_message(text)
                except ValueError as exc:
                    self._fail(McpProtocolError(str(exc)))
                    return
                self._dispatch(message)
                with self._state_lock:
                    if self._closed or self._failure:
                        return

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "method" in message:
            method = message.get("method")
            if not isinstance(method, str) or "result" in message or "error" in message:
                self._fail(McpProtocolError("MCP server sent an invalid request"))
                return
            if "id" in message:
                if type(message["id"]) not in {int, str}:
                    self._fail(McpProtocolError("MCP server sent an invalid request ID"))
                    return
                # Never grant sampling, roots, elicitation or any other
                # server-initiated request.
                self.refused_server_requests += 1
                if self.protocol_version == _MODERN_VERSION:
                    self._fail(McpProtocolError("MCP server sent a prohibited reverse request"))
                    return
                try:
                    self._send(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "error": {"code": _REFUSED_METHOD, "message": "Not supported"},
                        }
                    )
                except McpError:
                    pass
            elif method == "notifications/tools/list_changed":
                with self._state_lock:
                    self._tools_generation += 1
            return
        request_id = message.get("id")
        if type(request_id) is not int or ("result" in message) == ("error" in message):
            self._fail(McpProtocolError("MCP server sent an invalid response"))
            return
        error = message.get("error")
        if "error" in message and (
            not isinstance(error, dict)
            or type(error.get("code")) is not int
            or not isinstance(error.get("message"), str)
        ):
            self._fail(McpProtocolError("MCP server sent an invalid error"))
            return
        if "result" in message and not isinstance(message["result"], dict):
            self._fail(McpProtocolError("MCP result must be an object"))
            return
        with self._state_lock:
            pending = self._pending.get(request_id)
            if pending is not None and pending.response is not None:
                return
            if pending is not None:
                pending.response = message
                pending.event.set()

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        budget = self.definition.request_timeout_seconds if timeout is None else timeout
        if type(budget) not in {int, float} or not 0 < budget <= 300:
            raise ValueError("invalid MCP request timeout")
        deadline = time.monotonic() + budget
        if cancelled is not None and cancelled.is_set():
            raise McpCancelledError("MCP request cancelled")
        with self._state_lock:
            if self._closed or self._failure is not None:
                raise self._failure or McpUnavailableError("MCP session is closed")
            if len(self._pending) >= _MAX_PENDING:
                raise McpUnavailableError("MCP pending request limit reached")
            self._next_id += 1
            request_id = self._next_id
            pending = _Pending(threading.Event())
            self._pending[request_id] = pending
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        try:
            modern = method == "server/discover" or self.protocol_version == _MODERN_VERSION
            if modern:
                message["params"] = modern_params(dict(params or {}))
            elif params is not None:
                message["params"] = dict(params)
            written = self._send(message)
            while True:
                remaining = deadline - time.monotonic()
                if cancelled is not None and cancelled.is_set():
                    raise McpCancelledError("MCP request cancelled")
                if remaining <= 0:
                    raise McpTimeoutError("MCP request timed out")
                if pending.event.wait(min(0.05, remaining)):
                    break
            with self._state_lock:
                if cancelled is not None and cancelled.is_set():
                    raise McpCancelledError("MCP request cancelled")
                if time.monotonic() >= deadline:
                    raise McpTimeoutError("MCP request timed out")
                if self._closed or self._failure is not None or pending.response is None:
                    raise self._failure or McpUnavailableError("MCP session ended")
                response = pending.response
            if "error" in response:
                raise McpServerError(response["error"]["code"])
            result = cast(dict[str, Any], response["result"])
            if modern and result.get("resultType") != "complete":
                raise McpProtocolError("MCP server did not return a complete result")
            return result
        except (McpCancelledError, McpTimeoutError):
            if not written.is_set():
                # A stalled pipe can hold a partial request. Do not reuse it.
                self._fail(McpUnavailableError("MCP server did not read the request"))
            else:
                try:
                    self._send(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": request_id},
                        }
                    )
                except McpError:
                    pass
            raise
        finally:
            with self._state_lock:
                self._pending.pop(request_id, None)

    # -- MCP methods -------------------------------------------------------

    def _initialize(self) -> None:
        budget = self.definition.request_timeout_seconds
        deadline = time.monotonic() + budget
        try:
            try:
                result = self.request(
                    "server/discover", timeout=min(budget / 3, _DISCOVERY_TIMEOUT_SECONDS)
                )
            except McpServerError as exc:
                if exc.code in _MODERN_ERRORS:
                    raise McpProtocolError(
                        "MCP server refused the supported modern profile"
                    ) from None
            except McpTimeoutError:
                pass
            else:
                versions = result.get("supportedVersions")
                if (
                    not isinstance(versions, list)
                    or not all(isinstance(version, str) for version in versions)
                    or _MODERN_VERSION not in versions
                ):
                    raise McpProtocolError("MCP server has no compatible modern protocol version")
                self._set_protocol(_MODERN_VERSION, result)
                return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpTimeoutError("MCP connection timed out")
            self._initialize_legacy(remaining)
        except McpError:
            self.close()
            raise

    def _initialize_legacy(self, timeout: float) -> None:
        result = self.request(
            "initialize",
            {
                "protocolVersion": _LEGACY_VERSIONS[0],
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
            timeout=timeout,
        )
        version = result.get("protocolVersion")
        if not isinstance(version, str) or version not in _LEGACY_VERSIONS:
            raise McpProtocolError("MCP server negotiated an unsupported protocol version")
        server_info = result.get("serverInfo")
        if not isinstance(server_info, dict) or any(
            not isinstance(server_info.get(key), str) or not server_info[key]
            for key in ("name", "version")
        ):
            raise McpProtocolError("MCP server identity is invalid")
        self._set_protocol(version, result)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _set_protocol(self, version: str, result: Mapping[str, Any]) -> None:
        capabilities = result.get("capabilities")
        if not isinstance(capabilities, dict):
            raise McpProtocolError("MCP server capabilities are invalid")
        with self._state_lock:
            if self._closed or self._failure is not None:
                raise self._failure or McpUnavailableError("MCP session ended")
            self.protocol_version = version
            self.server_capabilities = capabilities

    def list_tools(self) -> list[dict[str, Any]]:
        """Return raw tool declarations (untrusted; validate before use)."""
        tools: list[dict[str, Any]] = []
        catalog_bytes = 0
        cursor: str | None = None
        seen_cursors: set[str] = set()
        with self._state_lock:
            if self._closed or self._failure is not None or self.protocol_version is None:
                raise self._failure or McpUnavailableError("MCP session is not available")
            if "tools" not in self.server_capabilities:
                return []
            generation = self._tools_generation
        deadline = time.monotonic() + self.definition.request_timeout_seconds
        for _ in range(MAX_TOOL_PAGES):
            params = {"cursor": cursor} if cursor else {}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpTimeoutError("MCP tool discovery timed out")
            result = self.request("tools/list", params, timeout=remaining)
            page = result.get("tools")
            if not isinstance(page, list):
                raise McpProtocolError("MCP tools/list result is invalid")
            if not all(isinstance(item, dict) for item in page):
                raise McpProtocolError("MCP tools/list contains an invalid declaration")
            if len(tools) + len(page) > MAX_TOOLS:
                raise McpProtocolError("MCP server declared too many tools")
            try:
                catalog_bytes += len(json.dumps(page, separators=(",", ":")))
            except (ValueError, RecursionError):
                raise McpProtocolError("MCP tool catalog is invalid") from None
            if catalog_bytes > MAX_TOOL_CATALOG_BYTES:
                raise McpProtocolError("MCP tool catalog exceeds the aggregate size limit")
            tools.extend(page)
            if "nextCursor" not in result:
                with self._state_lock:
                    if self._closed or self._failure is not None:
                        raise self._failure or McpUnavailableError("MCP session ended")
                    if time.monotonic() >= deadline:
                        raise McpTimeoutError("MCP tool discovery timed out")
                    if self._tools_generation != generation:
                        raise McpProtocolError("MCP tool list changed during discovery")
                    self._listed_generation = generation
                return tools
            next_cursor = result["nextCursor"]
            if (
                not isinstance(next_cursor, str)
                or not 0 < len(next_cursor) <= 512
                or next_cursor in seen_cursors
            ):
                raise McpProtocolError("MCP tools/list cursor is invalid")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise McpProtocolError("MCP tools/list did not finish within the page limit")

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        timeout: float | None = None,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Call one tool and return its raw, unverified result object."""
        return self.request(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
            timeout=timeout,
            cancelled=cancelled,
        )


__all__ = [
    "CLIENT_INFO",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "McpCancelledError",
    "McpError",
    "McpProtocolError",
    "McpServerError",
    "McpStdioClient",
    "McpTimeoutError",
    "McpUnavailableError",
]
