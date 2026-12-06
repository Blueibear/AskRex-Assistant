"""Synthetic coverage of the official, text-only ChatGPT plan transport."""

from __future__ import annotations

import io
import json
import time
from email.errors import MissingHeaderBodySeparatorDefect
from email.message import Message

import pytest

from rex import chatgpt_subscription_inference as inference
from rex.chatgpt_subscription_vault import SubscriptionTokens
from rex.runtime.cancellation import TurnCancelledError

pytestmark = pytest.mark.unit

_TOKEN = "synthetic-plan-access"


def _tokens(*, scopes="resource.invoke chatgpt.tokens.use.direct", lifetime=90):
    return SubscriptionTokens(
        _TOKEN, "synthetic-refresh", "synthetic-id", scopes, int(time.time()) + lifetime
    )


def _event(kind, **fields):
    return b"data: " + json.dumps({"type": kind, **fields}).encode() + b"\r\n\r\n"


def _completed(*items):
    return _event("response.completed", response={"status": "completed", "output": items})


def _message(content):
    return {"type": "message", "role": "assistant", "status": "completed", "content": [content]}


@pytest.fixture
def wire(monkeypatch):
    calls = []

    def install(
        data,
        *,
        status=200,
        content_type="text/event-stream",
        after_read=None,
        after_connect=None,
        after_request=None,
        before_headers=None,
    ):
        class Response(io.BytesIO):
            def read1(self, size):
                chunk = self.read(min(size, 13))
                if after_read is not None:
                    after_read()
                return chunk

        response = Response(data)
        response.status = status
        response.headers = Message()
        response.headers["Content-Type"] = content_type
        response.headers["Location"] = "https://invalid.example/moved"

        class Connection:
            def __init__(self, host, *, timeout):
                calls.append(("open", host, timeout))

            def connect(self):
                if after_connect is not None:
                    after_connect()

            def request(self, method, path, *, body, headers):
                calls.append((method, path, json.loads(body), headers))
                if after_request is not None:
                    after_request()

            def getresponse(self):
                if before_headers is not None:
                    before_headers()
                return response

            def close(self):
                calls.append(("close",))

        monkeypatch.setattr(inference.http.client, "HTTPSConnection", Connection)
        return calls, response

    return install


def _request(*, tokens=None, guard=lambda: None, text="Synthetic user text"):
    return inference.request_subscription_text(
        tokens or _tokens(), model="synthetic-model", text=text, check_current=guard
    )


def test_official_request_returns_only_completed_text(wire):
    calls, response = wire(
        b": keep-alive\r\n\r\n"
        + _event("response.output_text.delta", delta="discarded draft")
        + _completed(
            {"type": "reasoning", "summary": ["private reasoning"]},
            _message({"type": "output_text", "text": "Finished answer"}),
        )
    )
    assert _request() == "Finished answer"
    assert response.closed
    assert calls == [
        ("open", "api.openai.com", 10),
        (
            "POST",
            "/v1/responses",
            {
                "model": "synthetic-model",
                "input": [{"role": "user", "content": "Synthetic user text"}],
                "store": False,
                "stream": True,
            },
            {
                "Authorization": f"Bearer {_TOKEN}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
            },
        ),
        ("close",),
    ]


@pytest.mark.parametrize(
    ("extra_headers", "malformed"),
    [
        ([("Content-Type", "application/json")], False),
        ([("Content-Encoding", "identity"), ("Content-Encoding", "gzip")], False),
        ([], True),
        ([("Content-Length", "100"), ("Content-Length", "200")], False),
        ([("Content-Length", "+100")], False),
        ([("Content-Length", "100"), ("Transfer-Encoding", "chunked")], False),
        ([("Transfer-Encoding", "gzip, chunked")], False),
        ([("Transfer-Encoding", "chunked ")], False),
        ([("Transfer-Encoding", "chunked"), ("Transfer-Encoding", "chunked")], False),
    ],
)
def test_response_rejects_ambiguous_framing_without_reading_body(wire, extra_headers, malformed):
    reads = []
    calls, response = wire(
        _completed(_message({"type": "output_text", "text": "Finished answer"})),
        after_read=lambda: reads.append(True),
    )
    for name, value in extra_headers:
        response.headers[name] = value
    if malformed:
        response.headers.defects.append(MissingHeaderBodySeparatorDefect())

    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == "invalid_response"
    assert reads == []
    assert response.closed
    assert [call[0] for call in calls] == ["open", "POST", "close"]


@pytest.mark.parametrize("header", ["Content-Length", "Transfer-Encoding"])
def test_response_accepts_supported_explicit_framing(wire, header):
    body = _completed(_message({"type": "output_text", "text": "Finished answer"}))
    _, response = wire(body)
    response.headers[header] = str(len(body)) if header == "Content-Length" else "CHUNKED"

    assert _request() == "Finished answer"
    assert response.closed


def test_finished_text_cannot_outlast_the_stream_deadline(wire, monkeypatch):
    calls, response = wire(_completed(_message({"type": "output_text", "text": "Finished answer"})))
    now = 0.0
    completed_text = inference._completed_text

    def finish(events):
        nonlocal now
        text = completed_text(events)
        now = inference._STREAM_TIMEOUT
        return text

    monkeypatch.setattr(inference.time, "monotonic", lambda: now)
    monkeypatch.setattr(inference, "_completed_text", finish)

    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == "timeout"
    assert response.closed
    assert [call[0] for call in calls] == ["open", "POST", "close"]


@pytest.mark.parametrize(
    ("tail", "code"),
    [
        (b"", "incomplete"),
        (_event("response.incomplete"), "incomplete"),
        (
            _event(
                "response.failed",
                response={
                    "error": {
                        "code": "subscription_sharing_usage_limit_exceeded",
                        "message": _TOKEN,
                    }
                },
            ),
            "usage_limit",
        ),
        (_event("error", code="subscription_sharing_usage_unavailable"), "usage_unavailable"),
        (_completed({"type": "function_call", "name": "untrusted"}), "unsupported"),
        (_completed(_message({"type": "output_text", "text": "unframed"})).rstrip(), "incomplete"),
        (b"data: invalid-json\n\n", "invalid_response"),
        (
            _completed(_message({"type": "output_text", "text": "Ambiguous answer"})).replace(
                b'"type": "response.completed"',
                b'"type": "response.incomplete", "type": "response.completed"',
            ),
            "invalid_response",
        ),
        (
            _completed(_message({"type": "output_text", "text": "Ambiguous answer"})).replace(
                b'"text": "Ambiguous answer"', b'"text": "Other answer", "text": "Ambiguous answer"'
            ),
            "invalid_response",
        ),
    ],
)
def test_partial_text_never_makes_a_failed_stream_successful(wire, tail, code):
    calls, response = wire(_event("response.output_text.delta", delta=_TOKEN) + tail)
    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == code
    assert _TOKEN not in str(failure.value)
    assert response.closed
    assert sum(call[0] == "POST" for call in calls) == 1


def test_redirect_is_never_followed(wire):
    calls, response = wire(b"", status=307)
    with pytest.raises(inference.SubscriptionInferenceError, match="could not complete"):
        _request()
    assert [call[0] for call in calls] == ["open", "POST", "close"]
    assert response.closed


def test_structured_http_error_is_sanitized(wire):
    wire(
        json.dumps(
            {"error": {"code": "subscription_sharing_user_not_eligible", "message": _TOKEN}}
        ).encode(),
        status=403,
        content_type="application/json",
    )
    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == "ineligible"
    assert _TOKEN not in str(failure.value)


def test_ambiguous_admission_error_cannot_select_a_recovery_message(wire):
    calls, response = wire(
        b'{"error":{"code":"session_rejected","code":"subscription_sharing_usage_unavailable"}}',
        status=503,
        content_type="application/json",
    )
    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == "invalid_response"
    assert [call[0] for call in calls] == ["open", "POST", "close"]
    assert response.closed


@pytest.mark.parametrize("value", [b"NaN", b"Infinity", b"-Infinity"])
@pytest.mark.parametrize("streaming", [False, True])
def test_non_json_constants_cannot_finish_inference_or_select_recovery(wire, value, streaming):
    if streaming:
        event = _completed(_message({"type": "output_text", "text": "Finished answer"}))
        event = event.replace(
            b'"status": "completed"', b'"extra": ' + value + b', "status": "completed"', 1
        )
        calls, response = wire(event)
    else:
        calls, response = wire(
            b'{"error":{"code":"subscription_sharing_usage_unavailable","detail":' + value + b"}}",
            status=503,
            content_type="application/json",
        )
    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == "invalid_response"
    assert response.closed
    assert [call[0] for call in calls] == ["open", "POST", "close"]


@pytest.mark.parametrize(
    ("status", "payload", "code"),
    [
        (401, {"detail": _TOKEN}, "session_rejected"),
        (403, {"detail": _TOKEN}, "policy_restricted"),
        (503, {"detail": _TOKEN}, "route_unavailable"),
        (503, {"error": {"code": "subscription_sharing_usage_unavailable"}}, "usage_unavailable"),
    ],
)
def test_direct_admission_errors_preserve_recovery_without_retry(wire, status, payload, code):
    calls, response = wire(
        json.dumps(payload).encode(), status=status, content_type="application/json"
    )
    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == code
    assert _TOKEN not in str(failure.value)
    assert [call[0] for call in calls] == ["open", "POST", "close"]
    assert response.closed


def test_refusal_is_delivered_as_the_finished_answer(wire):
    wire(_completed(_message({"type": "refusal", "refusal": "I cannot help with that."})))
    assert _request() == "I cannot help with that."


@pytest.mark.parametrize(
    ("token_options", "text", "code"),
    [
        ({"scopes": "openid"}, "hello", "plan_permission"),
        ({"lifetime": -1}, "hello", "session_rejected"),
        ({}, "\u00e9" * 70_000, "request_limit"),
    ],
)
def test_invalid_input_never_opens_a_connection(wire, token_options, text, code):
    calls, _ = wire(b"")
    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request(tokens=_tokens(**token_options), text=text)
    assert failure.value.code == code
    assert calls == []


@pytest.mark.parametrize("phase", ["connect", "read"])
def test_invalidated_authority_closes_the_connection_and_discards_output(wire, phase):
    class AuthorityChanged(RuntimeError):
        pass

    valid = True

    def invalidate():
        nonlocal valid
        valid = False

    def guard():
        if not valid:
            raise AuthorityChanged

    calls, response = wire(
        _completed(_message({"type": "output_text", "text": "stale answer"})),
        after_connect=invalidate if phase == "connect" else None,
        after_read=invalidate if phase == "read" else None,
    )
    with pytest.raises(AuthorityChanged):
        _request(guard=guard)
    assert calls[-1] == ("close",)
    if phase == "connect":
        assert len(calls) == 2
    else:
        assert response.closed


@pytest.mark.parametrize(
    ("reason", "error"),
    [("cancelled", TurnCancelledError), ("timeout", inference.SubscriptionInferenceError)],
)
def test_retired_send_never_waits_for_response_headers(wire, monkeypatch, reason, error):
    sent = False

    def finish_send():
        nonlocal sent
        sent = True

    def check_current():
        if sent and reason == "cancelled":
            raise TurnCancelledError("synthetic turn retired")

    def monotonic():
        return inference._STREAM_TIMEOUT if sent and reason == "timeout" else 0.0

    def reject_header_wait():
        pytest.fail("a retired request waited for response headers")

    monkeypatch.setattr(inference.time, "monotonic", monotonic)
    calls, _ = wire(b"", after_request=finish_send, before_headers=reject_header_wait)
    with pytest.raises(error) as caught:
        _request(guard=check_current)
    if reason == "timeout":
        assert caught.value.code == "timeout"
    assert [call[0] for call in calls] == ["open", "POST", "close"]


@pytest.mark.parametrize(
    ("limit", "data"),
    [
        ("_MAX_STREAM", b": " + b"x" * 1024),
        ("_MAX_EVENT", b"data: " + b"x" * 1024),
        ("_MAX_TEXT", _completed(_message({"type": "output_text", "text": "x" * 1024}))),
    ],
)
def test_stream_limits_close_the_connection(monkeypatch, wire, limit, data):
    monkeypatch.setattr(inference, limit, 256)
    _, response = wire(data)
    with pytest.raises(inference.SubscriptionInferenceError) as failure:
        _request()
    assert failure.value.code == "response_limit"
    assert response.closed
