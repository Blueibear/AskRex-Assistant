"""Receive a single browser authorization result on a short-lived loopback socket."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

from rex.chatgpt_subscription import (
    SubscriptionAuthorizationTimedOut,
    SubscriptionCode,
    SubscriptionSignIn,
    SubscriptionSignInError,
)
from rex.file_transactions import atomic_write_text, file_transaction
from rex.identity import validate_user_id
from rex.runtime_paths import household_data_path

_HOST = "127.0.0.1"
_ATTEMPT_SECONDS = 300.0
_REQUEST_SECONDS = 2.0
_HEADER_MAX_BYTES = 16 * 1024
_MAX_CONNECTIONS = 4
_ACCEPTED = b"Return to AskRex to finish connecting."
_REFUSED = b"AskRex could not accept this callback."


def _installation_host_id() -> UUID:
    """Keep the provider host ID stable for this local AskRex installation."""
    path = household_data_path("chatgpt-subscription", "host-id")
    try:
        with file_transaction(path):
            try:
                with path.open(encoding="ascii") as handle:
                    raw = handle.read(38)
            except FileNotFoundError:
                host_id = uuid4()
                atomic_write_text(path, f"{host_id}\n")
                return host_id
            host_id = UUID(raw.rstrip("\n"))
            if host_id.int == 0 or raw != f"{host_id}\n":
                raise ValueError
            return host_id
    except (OSError, ValueError):
        raise SubscriptionSignInError(
            "The ChatGPT installation identifier is unavailable"
        ) from None


async def _callback_target(reader: asyncio.StreamReader, authority: str) -> str:
    async with asyncio.timeout(_REQUEST_SECONDS):
        message = await reader.readuntil(b"\r\n\r\n")
    lines = message[:-4].decode("ascii").split("\r\n")
    method, target, version = lines[0].split(" ")
    if method != "GET" or version != "HTTP/1.1" or not target.startswith("/auth/callback?"):
        raise ValueError
    hosts = []
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if not separator or not name or name != name.strip():
            raise ValueError
        if name.lower() == "host":
            hosts.append(value.strip())
        if name.lower() == "transfer-encoding" or (
            name.lower() == "content-length" and value.strip() != "0"
        ):
            raise ValueError
    if hosts != [authority]:
        raise ValueError
    return target


def _reply(writer: asyncio.StreamWriter, accepted: bool) -> None:
    status = b"200 OK" if accepted else b"400 Bad Request"
    body = _ACCEPTED if accepted else _REFUSED
    writer.write(
        b"HTTP/1.1 " + status + b"\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"Cache-Control: no-store\r\n"
        b"Referrer-Policy: no-referrer\r\n"
        b"Content-Security-Policy: default-src 'none'\r\n"
        b"X-Content-Type-Options: nosniff\r\n"
        b"Connection: close\r\n"
        b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
    )


async def capture_subscription_code(
    *,
    owner_user_id: str,
    open_browser: Callable[[str], Awaitable[bool]],
    client_id: str | None = None,
    expected_subject: str | None = None,
    id_token_hint: str | None = None,
) -> SubscriptionCode:
    """Reserve an ephemeral port before opening the trusted system browser.

    The caller owns user intent and the task lifetime. Cancel the task when
    that user leaves. A returned code still needs verified issuer exchange
    and an owner check at the protected storage boundary.
    """
    owner_user_id = validate_user_id(owner_user_id)
    host_id = _installation_host_id()
    loop = asyncio.get_running_loop()
    result: asyncio.Future[SubscriptionCode | SubscriptionSignInError] = loop.create_future()
    connections: dict[asyncio.Task[None], asyncio.StreamWriter] = {}

    async def read_callback(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted = False
        try:
            target = await _callback_target(reader, authority)
            if not result.done():
                try:
                    code = attempt.accept_callback(
                        f"http://{authority}{target}", actor_user_id=owner_user_id
                    )
                except SubscriptionSignInError as exc:
                    if not attempt.is_active():
                        result.set_result(type(exc)(str(exc)))
                else:
                    accepted = True
                    result.set_result(code)
            _reply(writer, accepted)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError, ValueError):
            pass
        finally:
            writer.close()

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if result.done() or len(connections) >= _MAX_CONNECTIONS:
            writer.close()
            return
        task = loop.create_task(read_callback(reader, writer))
        connections[task] = writer
        task.add_done_callback(connections.pop)

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((_HOST, 0))
        server = await asyncio.start_server(
            connected, sock=listener, start_serving=False, limit=_HEADER_MAX_BYTES, backlog=8
        )
    except BaseException as exc:
        listener.close()
        if isinstance(exc, OSError):
            raise SubscriptionSignInError("ChatGPT callback listener could not start") from None
        raise

    attempt: SubscriptionSignIn
    try:
        port = server.sockets[0].getsockname()[1]
        authority = f"{_HOST}:{port}"
        attempt = SubscriptionSignIn(owner_user_id, host_id, port, client_id, expected_subject)
        async with asyncio.timeout(_ATTEMPT_SECONDS):
            await server.start_serving()
            try:
                opened = await open_browser(attempt.authorization_url(id_token_hint=id_token_hint))
            except Exception:
                raise SubscriptionSignInError("The sign-in browser could not be opened") from None
            if not opened:
                raise SubscriptionSignInError("The sign-in browser could not be opened")
            received = await result
            if isinstance(received, SubscriptionSignInError):
                raise received
            return received
    except TimeoutError:
        raise SubscriptionAuthorizationTimedOut("ChatGPT sign-in timed out") from None
    finally:
        result.cancel()
        server.close()
        for task, writer in tuple(connections.items()):
            writer.close()
            task.cancel()
        await server.wait_closed()
