"""Exercise the browser callback transport with synthetic loopback requests."""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

import pytest

from rex import chatgpt_subscription_callback as callback
from rex.chatgpt_subscription import (
    SubscriptionAuthorizationDeclined,
    SubscriptionAuthorizationTimedOut,
    SubscriptionSignInError,
)


def _redirect(url):
    query = parse_qs(urlsplit(url).query)
    return urlsplit(query["redirect_uri"][0]), query["state"][0]


async def _get(redirect, fields, *, host=None):
    reader, writer = await asyncio.open_connection(redirect.hostname, redirect.port)
    try:
        target = f"{redirect.path}?{urlencode(fields)}"
        writer.write(f"GET {target} HTTP/1.1\r\nHost: {host or redirect.netloc}\r\n\r\n".encode())
        return await asyncio.wait_for(reader.read(), timeout=2)
    finally:
        writer.close()
        await writer.wait_closed()


async def test_ignores_wrong_host_and_state_and_consumes_one_code():
    redirect = None

    async def open_browser(url):
        nonlocal redirect
        assert urlsplit(url).hostname == "auth.openai.com"
        redirect, state = _redirect(url)
        assert redirect.hostname == "127.0.0.1"
        fields = {"code": "fixture-code", "state": state, "client_id": "oaiapp_fixture"}
        bad_host = await _get(redirect, fields, host="untrusted.example")
        assert bad_host == b"" or bad_host.startswith(b"HTTP/1.1 400")
        bad_state = await _get(redirect, {**fields, "state": "other-state"})
        response = await _get(redirect, fields)
        assert bad_state.startswith(b"HTTP/1.1 400")
        assert response.startswith(b"HTTP/1.1 200")
        assert b"Cache-Control: no-store" in response
        for private in (fields["code"], state, fields["client_id"]):
            assert private.encode() not in bad_host + bad_state + response
        return True

    code = await callback.capture_subscription_code(
        owner_user_id="alice", open_browser=open_browser
    )
    assert code.owner_user_id == "alice"
    assert code.client_id == "oaiapp_fixture"
    assert code.exchange_form()["redirect_uri"] == redirect.geturl()
    with pytest.raises(OSError):
        await _get(redirect, {"code": "replay"})


async def test_owner_denial_finishes_without_code_or_private_diagnostics():
    async def open_browser(url):
        redirect, state = _redirect(url)
        reply = await _get(
            redirect, {"state": state, "error": "access_denied", "error_description": "private"}
        )
        assert reply.startswith(b"HTTP/1.1 400")
        assert b"private" not in reply
        return True

    with pytest.raises(SubscriptionAuthorizationDeclined, match="was declined") as decline:
        await callback.capture_subscription_code(
            owner_user_id="alice",
            open_browser=open_browser,
            client_id="oaiapp_returning",
            expected_subject="verified_subject",
        )
    assert "private" not in str(decline.value)


async def test_attempt_timeout_interrupts_a_slow_connection(monkeypatch):
    monkeypatch.setattr(callback, "_ATTEMPT_SECONDS", 0.5)
    redirect = None
    reader = writer = None

    async def open_browser(url):
        nonlocal redirect, reader, writer
        redirect, _ = _redirect(url)
        reader, writer = await asyncio.open_connection(redirect.hostname, redirect.port)
        writer.write(b"GET /auth/callback?incomplete")
        await writer.drain()
        return True

    try:
        with pytest.raises(SubscriptionAuthorizationTimedOut, match="timed out"):
            await callback.capture_subscription_code(
                owner_user_id="alice", open_browser=open_browser
            )
        assert reader is not None and await asyncio.wait_for(reader.read(), timeout=2) == b""
        with pytest.raises(OSError):
            await _get(redirect, {"code": "late"})
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()


async def test_leaving_owner_cancels_listener():
    loop = asyncio.get_running_loop()
    opened = loop.create_future()

    async def open_browser(url):
        opened.set_result(_redirect(url))
        return True

    task = asyncio.create_task(
        callback.capture_subscription_code(owner_user_id="alice", open_browser=open_browser)
    )
    redirect, state = await asyncio.wait_for(opened, timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(OSError):
        await _get(redirect, {"code": "late", "state": state})


async def test_installation_host_id_survives_attempts_and_corruption_fails_closed(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(tmp_path))
    host_ids = []

    async def open_browser(url):
        host_ids.append(parse_qs(urlsplit(url).query)["ext_agent_host_id"][0])
        return False

    for owner in ("alice", "bob"):
        with pytest.raises(SubscriptionSignInError, match="browser could not be opened"):
            await callback.capture_subscription_code(owner_user_id=owner, open_browser=open_browser)
    assert host_ids[0] == host_ids[1]
    assert UUID(host_ids[0]).version == 4

    path = tmp_path / "chatgpt-subscription" / "host-id"
    path.write_bytes(b"corrupt")
    with pytest.raises(SubscriptionSignInError, match="installation identifier is unavailable"):
        await callback.capture_subscription_code(owner_user_id="alice", open_browser=open_browser)
    assert len(host_ids) == 2
    assert path.read_bytes() == b"corrupt"
