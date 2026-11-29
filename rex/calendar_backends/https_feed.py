"""Read a public calendar feed over one direct, deadline-bound TLS connection."""

from __future__ import annotations

import http.client
import io
import socket
import ssl
from collections.abc import Callable, Sequence
from ipaddress import IPv6Address, ip_address
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import cast
from urllib.parse import urlsplit

import requests
from typing_extensions import Buffer

_WIRE_OVERHEAD = 64 * 1024
_DNS_WORKERS = BoundedSemaphore(4)
_Peer = tuple[socket.AddressFamily, tuple[str, int] | tuple[str, int, int, int]]


class CalendarSourceError(ValueError):
    """A source failure whose message contains no private configuration."""


class CalendarReadRetired(CalendarSourceError):
    """A scheduled read lost authority before it could continue."""


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise CalendarSourceError("ICS HTTPS fetch deadline expired")
    return remaining


def _resolve(host: str, port: int, deadline: float) -> list[_Peer]:
    # getaddrinfo has no timeout. Keep a hard cap on resolver calls even if the
    # system resolver is still working after the calendar caller's deadline.
    _remaining(deadline)
    if not _DNS_WORKERS.acquire(blocking=False):
        raise CalendarSourceError("ICS URL resolver is busy")
    results: Queue[
        Sequence[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple]] | None
    ] = Queue(maxsize=1)

    def lookup() -> None:
        answer = None
        try:
            answer = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            pass  # Keep resolver errors and hostnames out of diagnostics.
        finally:
            results.put_nowait(answer)
            _DNS_WORKERS.release()

    try:
        Thread(target=lookup, daemon=True, name="calendar-dns").start()
    except RuntimeError:
        _DNS_WORKERS.release()
        raise CalendarSourceError("Could not resolve ICS URL host") from None
    try:
        records = results.get(timeout=_remaining(deadline))
    except Empty:
        raise CalendarSourceError("ICS HTTPS fetch deadline expired") from None
    if not records:
        raise CalendarSourceError("Could not resolve ICS URL host")

    peers: list[_Peer] = []
    for family, _, _, _, address in records:
        ip = ip_address(address[0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or (
                isinstance(ip, IPv6Address)
                and (ip.scope_id or ip.ipv4_mapped or ip.sixtofour or ip.teredo)
            )
        ):
            raise CalendarSourceError("ICS URL host resolves to a local or reserved address")
        if family == socket.AF_INET and ip.version == 4:
            peer: _Peer = (family, (str(ip), port))
        elif family == socket.AF_INET6 and ip.version == 6 and address[3] == 0:
            peer = (family, (str(ip), port, 0, 0))
        else:
            raise CalendarSourceError("ICS URL host returned an unsupported address")
        if peer not in peers:
            peers.append(peer)
    return peers


class _DeadlineReader(io.RawIOBase):
    """Apply the same deadline and byte budget to headers, framing and body."""

    def __init__(self, transport: ssl.SSLSocket, deadline: float, limit: int) -> None:
        self._transport = transport
        self._deadline = deadline
        self._limit = limit

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        if self._limit <= 0:
            raise CalendarSourceError("ICS HTTPS response exceeds its wire byte limit")
        self._transport.settimeout(_remaining(self._deadline))
        count = self._transport.recv_into(memoryview(buffer)[: self._limit])
        self._limit -= count
        return count


def _header(response: http.client.HTTPResponse, name: str) -> str | None:
    values = response.headers.get_all(name, [])
    if len(values) > 1:
        raise CalendarSourceError("ICS HTTPS response repeated a framing header")
    return values[0].strip().lower() if values else None


def _read_response(transport: ssl.SSLSocket, deadline: float, limit: int) -> bytes:
    reader = _DeadlineReader(transport, deadline, limit + _WIRE_OVERHEAD)
    # HTTPResponse uses only makefile("rb") on the supplied transport.
    with http.client.HTTPResponse(cast(socket.socket, reader), method="GET") as response:
        response.begin()
        if 300 <= response.status < 400:
            raise CalendarSourceError("ICS feeds must use a direct HTTPS URL")
        if not 200 <= response.status < 300:
            raise CalendarSourceError("ICS feed returned an unsuccessful HTTPS status")
        if _header(response, "Content-Encoding") not in {None, "identity"}:
            raise CalendarSourceError("ICS feed must support uncompressed HTTPS responses")
        length = _header(response, "Content-Length")
        transfer = _header(response, "Transfer-Encoding")
        if (transfer is not None and (transfer != "chunked" or length is not None)) or (
            length is not None
            and (len(length) > 16 or not length.isascii() or not length.isdecimal())
        ):
            raise CalendarSourceError("ICS HTTPS response has unsupported body framing")
        if response.length is not None and response.length > limit:
            raise CalendarSourceError("ICS source exceeds 4 MiB")
        content = response.read(limit + 1)
        if len(content) > limit:
            raise CalendarSourceError("ICS source exceeds 4 MiB")
        if response.length not in {None, 0}:
            raise CalendarSourceError("ICS HTTPS response ended before its declared length")
    _remaining(deadline)
    return content


def _prepare_destination(url: str) -> tuple[str, int, str]:
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise CalendarSourceError("Only HTTPS URLs are supported for ICS feeds")
    if parsed.username is not None or parsed.password is not None:
        raise CalendarSourceError("ICS URLs cannot include embedded credentials")
    if not parsed.hostname:
        raise CalendarSourceError("ICS URL is missing a hostname")
    # Prepare only the URL and request target. This does not load netrc or proxies.
    request = requests.Request("GET", url).prepare()
    endpoint = urlsplit(request.url or "")
    host = endpoint.hostname
    port = 443 if endpoint.port is None else endpoint.port
    if not host or not port:
        raise CalendarSourceError("ICS URL is missing a valid destination")
    if host.rstrip(".") in {"localhost", "localhost.localdomain"}:
        raise CalendarSourceError("ICS URL host must not be localhost or local network")
    return host, port, request.path_url


def scheduled_https_origin(url: str) -> str:
    """Return only the destination origin for native owner review."""
    if len(url) > 4096 or "#" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise CalendarSourceError("Invalid scheduled ICS URL")
    host, port, _ = _prepare_destination(url)
    display_host = f"[{host}]" if ":" in host else host
    return f"https://{display_host}" + (f":{port}" if port != 443 else "")


def read_https_feed(
    url: str,
    timeout: float,
    limit: int,
    *,
    may_read: Callable[[], bool] | None = None,
) -> bytes:
    deadline = monotonic() + timeout
    host, port, target = _prepare_destination(url)

    def check_authority() -> None:
        if may_read is not None and not may_read():
            raise CalendarReadRetired("Scheduled ICS read is no longer authorized")

    check_authority()
    peers = _resolve(host, port, deadline)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(requests.utils.DEFAULT_CA_BUNDLE_PATH)
    for family, peer in peers:
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            check_authority()
            raw.settimeout(_remaining(deadline))
            try:
                raw.connect(peer)
            except OSError:
                continue  # Try another validated address within the same deadline.
            check_authority()
            raw.settimeout(_remaining(deadline))
            with context.wrap_socket(raw, server_hostname=host) as tls:
                connection = http.client.HTTPConnection(host, port)
                connection.sock = tls
                check_authority()
                tls.settimeout(_remaining(deadline))
                connection.request(
                    "GET",
                    target,
                    headers={
                        "Accept": "text/calendar, text/plain",
                        "Accept-Encoding": "identity",
                        "Connection": "close",
                        "User-Agent": requests.utils.default_user_agent(),
                    },
                )
                content = _read_response(tls, deadline, limit)
                check_authority()
                _remaining(deadline)
                return content
    _remaining(deadline)
    raise CalendarSourceError("Could not connect to ICS URL host")
