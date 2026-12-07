"""Bounded text inference for the local-app ChatGPT subscription preview."""

from __future__ import annotations

import http.client
import json
import time
from collections.abc import Callable, Iterator
from urllib.parse import urlsplit

from rex.chatgpt_subscription import (
    RESOURCE,
    SubscriptionSignInError,
    decode_subscription_json,
    has_plan_permission,
)
from rex.chatgpt_subscription_vault import MODEL_SLUG_PATTERN, SubscriptionTokens

_HOST = urlsplit(RESOURCE).netloc
_PATH = "/v1/responses"
_MAX_REQUEST = 128 * 1024
_MAX_STREAM = 2 * 1024 * 1024
_MAX_EVENT = 512 * 1024
_MAX_TEXT = 64 * 1024
_IO_TIMEOUT = 10
_STREAM_TIMEOUT = 90
_ERROR_CODES = {
    "subscription_sharing_user_not_eligible": "ineligible",
    "subscription_sharing_usage_limit_exceeded": "usage_limit",
    "subscription_sharing_usage_unavailable": "usage_unavailable",
    "subscription_sharing_user_unavailable": "usage_unavailable",
    "subscription_sharing_unsupported_capability": "unsupported",
    "subscription_sharing_route_not_supported": "unsupported",
    "subscription_sharing_invalid_user": "session_rejected",
    "chatpass_v2_scope_not_authorized": "plan_permission",
    "chatpass_v2_invalid_authorization_context": "plan_permission",
    "model_not_found": "model_unavailable",
}
_ADMISSION_ERRORS = {
    401: "session_rejected",
    403: "policy_restricted",
    503: "route_unavailable",
}
_MESSAGES = {
    "cloud_route_denied": "AskRex's current routing settings block ChatGPT plan requests.",
    "ineligible": "ChatGPT plan use is unavailable for this account or workspace.",
    "usage_limit": "A ChatGPT usage limit was reached. Review ChatGPT Settings > Usage.",
    "usage_unavailable": "ChatGPT could not check plan availability. Try again later.",
    "unsupported": "The ChatGPT plan preview could not handle this request.",
    "session_rejected": "ChatGPT did not accept this session. Check the selected connection.",
    "policy_restricted": "ChatGPT blocked this request. Review plan access for the selected account.",
    "route_unavailable": "The ChatGPT plan connection is currently unavailable. Try again later.",
    "plan_permission": "This connection does not have current ChatGPT plan permission.",
    "model_unavailable": "The selected ChatGPT model is unavailable. Choose another in settings.",
    "blank_request": "Enter text for this ChatGPT request.",
    "request_limit": "The text is too large for this ChatGPT request.",
    "response_limit": "The ChatGPT response exceeded the app's size limit.",
    "timeout": "The ChatGPT response timed out.",
    "network": "The app could not reach ChatGPT. Try again later.",
    "incomplete": "ChatGPT did not finish the response.",
    "invalid_response": "ChatGPT returned an invalid text response.",
    "provider_error": "ChatGPT could not complete the request.",
}


class SubscriptionInferenceError(SubscriptionSignInError):
    """A stable local error code and message without provider-supplied details."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(_MESSAGES[code])


def _provider_failure(error: object, *, status: int | None = None) -> SubscriptionInferenceError:
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, str) and code in _ERROR_CODES:
        return SubscriptionInferenceError(_ERROR_CODES[code])
    if status is not None:
        return SubscriptionInferenceError(_ADMISSION_ERRORS.get(status, "provider_error"))
    return SubscriptionInferenceError("provider_error")


def _chunks(
    response: http.client.HTTPResponse,
    check_current: Callable[[], None],
    deadline: float,
    limit: int,
) -> Iterator[bytes]:
    remaining = limit
    while True:
        check_current()
        if time.monotonic() >= deadline:
            raise SubscriptionInferenceError("timeout")
        chunk = response.read1(min(8192, remaining + 1))
        check_current()
        if time.monotonic() >= deadline:
            raise SubscriptionInferenceError("timeout")
        if not chunk:
            return
        remaining -= len(chunk)
        if remaining < 0:
            raise SubscriptionInferenceError("response_limit")
        yield chunk


def _events(chunks: Iterator[bytes]) -> Iterator[dict[str, object]]:
    pending = b""
    data = bytearray()
    for chunk in chunks:
        *lines, pending = (pending + chunk).split(b"\n")
        if len(pending) > _MAX_EVENT:
            raise SubscriptionInferenceError("response_limit")
        for line in lines:
            line = line.removesuffix(b"\r")
            if len(line) > _MAX_EVENT:
                raise SubscriptionInferenceError("response_limit")
            if not line and data:
                event = decode_subscription_json(data)
                data.clear()
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise SubscriptionInferenceError("invalid_response")
                yield event
            elif line == b"data" or line.startswith(b"data:"):
                data.extend(line[5:].removeprefix(b" "))
                data.extend(b"\n")
                if len(data) > _MAX_EVENT:
                    raise SubscriptionInferenceError("response_limit")


def _completed_text(events: Iterator[dict[str, object]]) -> str:
    for event in events:
        kind, response = event["type"], event.get("response")
        if kind == "response.failed":
            raise _provider_failure(response.get("error") if isinstance(response, dict) else None)
        if kind == "error":
            raise _provider_failure(event)
        if kind == "response.incomplete":
            raise SubscriptionInferenceError("incomplete")
        if kind != "response.completed":
            continue
        if not isinstance(response, dict) or response.get("status") != "completed":
            raise SubscriptionInferenceError("invalid_response")
        output = response.get("output")
        if not isinstance(output, list):
            raise SubscriptionInferenceError("invalid_response")
        parts = []
        for item in output:
            if isinstance(item, dict) and item.get("type") == "reasoning":
                continue
            if (
                not isinstance(item, dict)
                or item.get("type") != "message"
                or item.get("role") != "assistant"
                or item.get("status") != "completed"
                or not isinstance(item.get("content"), list)
            ):
                raise SubscriptionInferenceError("unsupported")
            for content in item["content"]:
                if not isinstance(content, dict):
                    raise SubscriptionInferenceError("invalid_response")
                if content.get("type") == "output_text":
                    text = content.get("text")
                elif content.get("type") == "refusal":
                    text = content.get("refusal")
                else:
                    raise SubscriptionInferenceError("unsupported")
                if not isinstance(text, str):
                    raise SubscriptionInferenceError("invalid_response")
                parts.append(text)
        answer = "\n".join(parts)
        if len(answer.encode("utf-8")) > _MAX_TEXT:
            raise SubscriptionInferenceError("response_limit")
        if not answer.strip():
            raise SubscriptionInferenceError("invalid_response")
        return answer
    raise SubscriptionInferenceError("incomplete")


def encode_subscription_text_request(*, model: str, text: str) -> bytes:
    """Validate and encode the exact outgoing text without using a session."""
    if not MODEL_SLUG_PATTERN.fullmatch(model):
        raise SubscriptionInferenceError("model_unavailable")
    if len(text) > _MAX_REQUEST:
        raise SubscriptionInferenceError("request_limit")
    if not text.strip():
        raise SubscriptionInferenceError("blank_request")
    try:
        body = json.dumps(
            {
                "model": model,
                "input": [{"role": "user", "content": text}],
                "store": False,
                "stream": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
    except UnicodeEncodeError:
        raise SubscriptionInferenceError("unsupported") from None
    if len(body) > _MAX_REQUEST:
        raise SubscriptionInferenceError("request_limit")
    return body


def request_subscription_text(
    tokens: SubscriptionTokens,
    *,
    model: str,
    text: str,
    check_current: Callable[[], None],
) -> str:
    """Send one authorized text input and return only the finished answer.

    The caller owns consent, model discovery, and identity binding. Its guard
    must raise on cancellation or invalidated authority. This low-level adapter
    forwards plain text only and never retries, redirects, or chooses a provider.
    """
    check_current()
    if not has_plan_permission(tokens.scopes):
        raise SubscriptionInferenceError("plan_permission")
    if tokens.expires_at <= time.time():
        raise SubscriptionInferenceError("session_rejected")
    body = encode_subscription_text_request(model=model, text=text)
    connection = http.client.HTTPSConnection(_HOST, timeout=_IO_TIMEOUT)
    deadline = time.monotonic() + _STREAM_TIMEOUT
    try:
        connection.connect()
        check_current()
        if time.monotonic() >= deadline:
            raise SubscriptionInferenceError("timeout")
        if tokens.expires_at <= time.time():
            raise SubscriptionInferenceError("session_rejected")
        connection.request(
            "POST",
            _PATH,
            body=body,
            headers={
                "Authorization": f"Bearer {tokens.access_token}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
            },
        )
        check_current()
        if time.monotonic() >= deadline:
            raise SubscriptionInferenceError("timeout")
        with connection.getresponse() as response:
            check_current()
            if time.monotonic() >= deadline:
                raise SubscriptionInferenceError("timeout")
            headers = response.headers
            content_length = headers.get("Content-Length")
            transfer_encoding = headers.get("Transfer-Encoding")
            if headers.defects or any(
                len(headers.get_all(name, ())) > 1
                for name in (
                    "Content-Type",
                    "Content-Encoding",
                    "Content-Length",
                    "Transfer-Encoding",
                )
            ):
                raise SubscriptionInferenceError("invalid_response")
            # Match the single coding http.client actually decodes.
            if transfer_encoding is not None and (
                content_length is not None or transfer_encoding.lower() != "chunked"
            ):
                raise SubscriptionInferenceError("invalid_response")
            if content_length is not None and not (
                content_length.strip().isascii() and content_length.strip().isdecimal()
            ):
                raise SubscriptionInferenceError("invalid_response")
            content_type = headers.get_content_type()
            if headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                raise SubscriptionInferenceError("invalid_response")
            if response.status != 200:
                error = None
                if 400 <= response.status <= 599 and content_type == "application/json":
                    payload = b"".join(_chunks(response, check_current, deadline, 64 * 1024))
                    detail = decode_subscription_json(payload)
                    error = detail.get("error") if isinstance(detail, dict) else None
                raise _provider_failure(error, status=response.status)
            if content_type != "text/event-stream":
                raise SubscriptionInferenceError("invalid_response")
            answer = _completed_text(
                _events(_chunks(response, check_current, deadline, _MAX_STREAM))
            )
            check_current()
            if time.monotonic() >= deadline:
                raise SubscriptionInferenceError("timeout")
            return answer
    except SubscriptionSignInError:
        raise
    except TimeoutError:
        raise SubscriptionInferenceError("timeout") from None
    except http.client.IncompleteRead:
        raise SubscriptionInferenceError("incomplete") from None
    except (OSError, http.client.HTTPException):
        raise SubscriptionInferenceError("network") from None
    except (ValueError, RecursionError):
        raise SubscriptionInferenceError("invalid_response") from None
    finally:
        connection.close()
