"""Catalog-only Streamable HTTP for disabled numeric-loopback drafts."""

from __future__ import annotations

import http.client
import io
import json
import math
import socket
import ssl
import time
from collections.abc import Callable
from typing import cast
from urllib.parse import SplitResult, urlsplit

from typing_extensions import Buffer

from .catalog import McpSnapshot
from .definition import McpServerDefinition
from .http import HttpReply, discover_http_catalog
from .stdio import McpCancelledError, McpProtocolError, McpTimeoutError
from .store import McpServerDefinitionStore

_HTTP_OVERHEAD_BYTES = 64 * 1024
_CANCEL_POLL_SECONDS = 0.1


def _remaining(deadline: float, cancelled: Callable[[], bool] | None) -> float:
    if cancelled is not None and cancelled():
        raise McpCancelledError("MCP HTTP catalog discovery cancelled")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("MCP HTTP exchange deadline expired")
    return remaining


class _DeadlineReader(io.RawIOBase):
    """Apply a shared deadline to every socket read, including HTTP framing."""

    def __init__(
        self,
        transport: socket.socket,
        deadline: float,
        limit: int,
        cancelled: Callable[[], bool] | None,
    ) -> None:
        self._transport = transport
        self._deadline = deadline
        self._remaining_bytes = limit
        self._cancelled = cancelled

    def makefile(self, mode: str) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError("MCP HTTP socket supports binary reading")
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        if self._remaining_bytes <= 0:
            raise McpProtocolError("MCP HTTP exchange exceeds its wire byte limit")
        view = memoryview(buffer)[: self._remaining_bytes]
        while True:
            remaining = _remaining(self._deadline, self._cancelled)
            self._transport.settimeout(
                remaining if self._cancelled is None else min(remaining, _CANCEL_POLL_SECONDS)
            )
            try:
                count = self._transport.recv_into(view)
            except TimeoutError:
                continue  # Recheck the common deadline and cancellation before another read.
            self._remaining_bytes -= count
            return count


def _unique_header(response: http.client.HTTPResponse, name: str) -> str | None:
    values = response.headers.get_all(name, [])
    if len(values) > 1:
        raise McpProtocolError("MCP HTTP response repeated a framing or session header")
    return values[0] if values else None


def _send(
    transport: socket.socket,
    host: str,
    endpoint: SplitResult,
    method: str,
    headers: dict[str, str],
    body: bytes,
    deadline: float,
    limit: int,
    cancelled: Callable[[], bool] | None,
    *,
    settle_response: bool,
    require_current_draft: Callable[[], None] | None,
) -> HttpReply:
    if require_current_draft is not None:
        require_current_draft()
    timeout = _remaining(deadline, cancelled)
    transport.settimeout(timeout)
    connection = http.client.HTTPConnection(host, endpoint.port, timeout=timeout)
    connection.sock = (
        transport  # The numeric peer has already been connected and authenticated for TLS.
    )
    try:
        connection.request(
            method, endpoint.path, body=body, headers={**headers, "Connection": "close"}
        )
        read_socket = _DeadlineReader(
            transport,
            deadline,
            limit + _HTTP_OVERHEAD_BYTES,
            None if settle_response else cancelled,
        )
        # Python 3.11 HTTPResponse uses only makefile("rb") on this argument.
        with http.client.HTTPResponse(cast(socket.socket, read_socket)) as response:
            response.begin()
            if response.headers.defects:
                raise McpProtocolError("MCP HTTP response headers were malformed")
            content_type = _unique_header(response, "Content-Type") or ""
            session_id = _unique_header(response, "Mcp-Session-Id")
            if method == "DELETE" or response.status not in {200, 202}:
                return HttpReply(response.status, content_type, b"", session_id)
            content_length = _unique_header(response, "Content-Length")
            transfer = _unique_header(response, "Transfer-Encoding")
            encoding = _unique_header(response, "Content-Encoding")
            if (
                encoding not in {None, "identity"}
                or (
                    transfer is not None
                    and (transfer.lower() != "chunked" or content_length is not None)
                )
                or (
                    content_length is not None
                    and (
                        len(content_length) > 16
                        or not content_length.isascii()
                        or not content_length.isdecimal()
                    )
                )
            ):
                raise McpProtocolError("Unsupported MCP HTTP body framing")
            if response.length is not None and response.length > limit:
                raise McpProtocolError("MCP HTTP catalog exceeds its byte limit")
            data = response.read(limit + 1)
            if len(data) > limit:
                raise McpProtocolError("MCP HTTP catalog exceeds its byte limit")
            if response.length not in {None, 0}:
                raise McpProtocolError("MCP HTTP catalog body ended prematurely")
            return HttpReply(response.status, content_type, data, session_id)
    except http.client.HTTPException:
        raise McpProtocolError("MCP HTTP response framing was invalid") from None
    finally:
        connection.close()


def _exchange(
    url: str,
    method: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
    limit: int,
    cancelled: Callable[[], bool] | None,
    *,
    settle_response: bool = False,
    require_current_draft: Callable[[], None] | None = None,
) -> HttpReply:
    endpoint = urlsplit(url)
    host = endpoint.hostname
    if host is None or host not in {"127.0.0.1", "::1"}:
        raise ValueError("MCP catalog requires a numeric loopback address")
    deadline = time.monotonic() + timeout
    if require_current_draft is not None:
        _remaining(deadline, cancelled)
        require_current_draft()
    connect_timeout = _remaining(deadline, cancelled)
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as raw:
        raw.settimeout(connect_timeout)
        raw.connect((host, endpoint.port or (443 if endpoint.scheme == "https" else 80)))
        if endpoint.scheme == "https":
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            raw.settimeout(_remaining(deadline, cancelled))
            with context.wrap_socket(raw, server_hostname=host) as tls:
                return _send(
                    tls,
                    host,
                    endpoint,
                    method,
                    headers,
                    body,
                    deadline,
                    limit,
                    cancelled,
                    settle_response=settle_response,
                    require_current_draft=require_current_draft,
                )
        return _send(
            raw,
            host,
            endpoint,
            method,
            headers,
            body,
            deadline,
            limit,
            cancelled,
            settle_response=settle_response,
            require_current_draft=require_current_draft,
        )


def discover_loopback_catalog(
    definition: McpServerDefinition,
    *,
    cancelled: Callable[[], bool] | None = None,
    legacy: bool = False,
    require_current_draft: Callable[[], None] | None = None,
    deadline_monotonic: float | None = None,
) -> McpSnapshot:
    """Read a disabled draft's catalog without launching a server or enabling a tool."""

    def post(
        endpoint: str, headers: dict[str, str], body: bytes, timeout: float, limit: int
    ) -> HttpReply:
        # Settle an initialization already sent within its original deadline so a
        # negotiated session can still be closed by the catalog lifecycle.
        return _exchange(
            endpoint,
            "POST",
            headers,
            body,
            timeout,
            limit,
            cancelled,
            settle_response=json.loads(body)["method"] == "initialize",
            require_current_draft=require_current_draft,
        )

    def close(endpoint: str, headers: dict[str, str], timeout: float) -> None:
        _exchange(endpoint, "DELETE", headers, b"", timeout, 0, None)

    return discover_http_catalog(
        definition,
        post,
        cancelled=cancelled,
        legacy=legacy,
        close_session=close,
        deadline_monotonic=deadline_monotonic,
    )


def review_saved_loopback_catalog(
    store: McpServerDefinitionStore,
    *,
    actor_user_id: str,
    workspace_scope: str,
    server_id: str,
    is_current_visit: Callable[[], bool],
    matches_reviewed_draft: Callable[[McpServerDefinition], bool] | None = None,
    max_seconds: float | None = None,
    legacy: bool = False,
) -> McpSnapshot | None:
    """Review a saved draft for a trusted caller's current owner and workspace."""
    if max_seconds is not None and (not math.isfinite(max_seconds) or max_seconds <= 0):
        raise ValueError("MCP catalog review time limit must be positive and finite")
    deadline = None if max_seconds is None else time.monotonic() + max_seconds

    def cancelled() -> bool:
        return is_current_visit() is not True

    def require_time() -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise McpTimeoutError("MCP catalog review timed out")

    def require_current() -> None:
        if cancelled():
            raise McpCancelledError("MCP catalog review visit ended")
        require_time()

    require_current()
    definition = store.get(
        actor_user_id,
        server_id,
        actor_user_id=actor_user_id,
        workspace_scope=workspace_scope,
        require_current_access=require_current,
    )
    require_current()
    if definition is None:
        return None
    if matches_reviewed_draft is not None and matches_reviewed_draft(definition) is not True:
        return None

    def can_read_reviewed_draft() -> bool:
        current = not cancelled()
        require_time()
        return current

    def require_current_draft() -> None:
        require_current()
        if not store.confirms_reviewed_draft(
            definition, actor_user_id=actor_user_id, is_current_visit=can_read_reviewed_draft
        ):
            raise McpCancelledError("MCP catalog review draft changed or access ended")
        require_time()

    snapshot = discover_loopback_catalog(
        definition,
        cancelled=cancelled,
        legacy=legacy,
        require_current_draft=require_current_draft,
        deadline_monotonic=deadline,
    )
    require_current()
    require_current_draft()
    return snapshot
