"""Offline fixtures for the official ChatGPT subscription authorization protocol."""

from __future__ import annotations

import base64
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from rex.chatgpt_subscription import (
    AUTHORIZE_URL,
    ISSUER,
    RESOURCE,
    SubscriptionSignIn,
    SubscriptionSignInError,
    has_plan_permission,
)


def _query(attempt: SubscriptionSignIn) -> dict[str, str]:
    return {
        field: values[0]
        for field, values in parse_qs(urlsplit(attempt.authorization_url()).query).items()
    }


def _callback(attempt: SubscriptionSignIn, **values: str) -> str:
    payload = {"state": _query(attempt)["state"], "code": "synthetic-code", **values}
    return f"{attempt.redirect_uri}?{urlencode(payload)}"


def test_initial_registration_and_exact_exchange_parameters() -> None:
    host = uuid4()
    attempt = SubscriptionSignIn("owner", host, 49152)
    another = SubscriptionSignIn("owner", host, 49152)
    assert attempt.authorization_url().startswith(AUTHORIZE_URL + "?")
    query = _query(attempt)
    assert query["client_id"] == "dynamic_agent_client"
    assert query["agent_name_hint"] == "AskRex"
    assert query["ext_agent_host_id"] == host.urn
    assert query["code_challenge_method"] == "S256"
    assert has_plan_permission(query["scope"])
    for field in ("nonce", "state", "code_challenge"):
        assert _query(another)[field] != query[field]
    exchange = attempt.accept_callback(
        _callback(attempt, client_id="oaiapp_test"), actor_user_id="owner"
    )
    form = exchange.exchange_form()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest())
    assert form["grant_type"] == "authorization_code"
    assert form["client_id"] == "oaiapp_test"
    assert form["redirect_uri"] == query["redirect_uri"]
    assert form["resource"] == RESOURCE
    assert challenge.decode().rstrip("=") == query["code_challenge"]
    assert form["code"] not in repr(exchange)
    assert query["state"] not in repr(attempt)


def test_returning_registration_uses_selected_client_and_requires_verified_subject() -> None:
    attempt = SubscriptionSignIn("owner", uuid4(), 49153, "oaiapp_saved", "subject-a")
    assert _query(attempt)["client_id"] == "oaiapp_saved"
    assert "agent_name_hint" not in _query(attempt)
    synthetic_hint = "synthetic.header.signature"
    authorize = urlsplit(attempt.authorization_url(id_token_hint=synthetic_hint))
    assert parse_qs(authorize.query)["id_token_hint"] == [synthetic_hint]
    initial = SubscriptionSignIn("owner", uuid4(), 49154)
    assert "id_token_hint" not in parse_qs(
        urlsplit(initial.authorization_url(id_token_hint=synthetic_hint)).query
    )
    with pytest.raises(SubscriptionSignInError, match="identity hint"):
        attempt.authorization_url(id_token_hint="invalid&scope=untrusted")
    exchange = attempt.accept_callback(_callback(attempt), actor_user_id="owner")
    assert exchange.client_id == "oaiapp_saved"
    assert exchange.expected_subject == "subject-a"
    with pytest.raises(SubscriptionSignInError):
        SubscriptionSignIn("owner", uuid4(), 49153, "oaiapp_saved")


def test_mismatched_owner_state_uri_and_duplicate_fields_do_not_admit_a_code() -> None:
    attempt = SubscriptionSignIn("owner", uuid4(), 49152)
    callback = _callback(attempt, client_id="oaiapp_test")
    for url in (
        callback.replace(":49152", ":49153"),
        callback.replace("127.0.0.1", "localhost"),
        callback + "&code=duplicate",
        _callback(attempt, state="other-attempt"),
    ):
        with pytest.raises(SubscriptionSignInError):
            attempt.accept_callback(url, actor_user_id="owner")
    with pytest.raises(SubscriptionSignInError):
        attempt.accept_callback(callback, actor_user_id="guest")
    assert attempt.accept_callback(callback, actor_user_id="owner").client_id == "oaiapp_test"


@pytest.mark.parametrize(
    "response", [{"error": "access_denied"}, {}, {"client_id": "dynamic_agent_client"}]
)
def test_declined_or_incomplete_registration_is_consumed(response: dict[str, str]) -> None:
    attempt = SubscriptionSignIn("owner", uuid4(), 49153)
    with pytest.raises(SubscriptionSignInError):
        attempt.accept_callback(_callback(attempt, **response), actor_user_id="owner")
    with pytest.raises(SubscriptionSignInError, match="no longer active"):
        attempt.accept_callback(_callback(attempt, client_id="oaiapp_test"), actor_user_id="owner")


def test_returning_registration_cannot_be_replaced_by_a_callback() -> None:
    attempt = SubscriptionSignIn("owner", uuid4(), 49153, "oaiapp_saved", "subject-a")
    with pytest.raises(SubscriptionSignInError, match="registration"):
        attempt.accept_callback(_callback(attempt, client_id="oaiapp_other"), actor_user_id="owner")


def test_replay_race_allows_one_exchange() -> None:
    attempt = SubscriptionSignIn("owner", uuid4(), 49153)
    callback = _callback(attempt, client_id="oaiapp_test")

    def accept() -> bool:
        try:
            return (
                attempt.accept_callback(callback, actor_user_id="owner").client_id == "oaiapp_test"
            )
        except SubscriptionSignInError:
            return False

    with ThreadPoolExecutor(max_workers=4) as executor:
        assert sum(executor.map(lambda _: accept(), range(4))) == 1


def test_cancelled_and_expired_attempts_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled = SubscriptionSignIn("owner", uuid4(), 49153)
    cancelled.cancel()
    expired = SubscriptionSignIn("owner", uuid4(), 49154)
    future = time.monotonic() + 301
    monkeypatch.setattr("rex.chatgpt_subscription.time.monotonic", lambda: future)
    for attempt in (cancelled, expired):
        with pytest.raises(SubscriptionSignInError, match="no longer active"):
            attempt.accept_callback(
                _callback(attempt, client_id="oaiapp_test"), actor_user_id="owner"
            )


def test_signed_identity_requires_correct_issuer_audience_nonce_expiry_and_subject() -> None:
    attempt = SubscriptionSignIn("owner", uuid4(), 49153, "oaiapp_saved", "subject-a")
    exchange = attempt.accept_callback(_callback(attempt), actor_user_id="owner")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signer = jwt.PyJWK.from_json(RSAAlgorithm.to_jwk(private_key.public_key()), algorithm="RS256")
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": ["oaiapp_saved"],
        "sub": "subject-a",
        "nonce": _query(attempt)["nonce"],
        "exp": now + 30,
        "iat": now,
    }
    token = jwt.encode(claims, private_key, algorithm="RS256")
    assert exchange.verified_subject(token, signer) == "subject-a"
    for field, value in (
        ("iss", "https://example.invalid"),
        ("aud", ["oaiapp_other"]),
        ("aud", ["oaiapp_saved", "oaiapp_other"]),
        ("azp", "oaiapp_other"),
        ("nonce", "different-attempt"),
        ("exp", now - 1),
        ("sub", "different-account"),
    ):
        with pytest.raises(SubscriptionSignInError):
            exchange.verified_subject(
                jwt.encode({**claims, field: value}, private_key, algorithm="RS256"), signer
            )
    with pytest.raises(SubscriptionSignInError):
        exchange.verified_subject(
            jwt.encode(claims, "synthetic-signing-key" * 2, algorithm="HS256"), signer
        )
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(SubscriptionSignInError):
        exchange.verified_subject(jwt.encode(claims, other_key, algorithm="RS256"), signer)


def test_identity_scope_is_not_plan_permission() -> None:
    assert not has_plan_permission("openid profile email")
    assert not has_plan_permission("chatgpt.tokens.use.direct")
    assert not has_plan_permission(["chatgpt.tokens.use.direct", "resource.invoke"])
    assert has_plan_permission("resource.invoke chatgpt.tokens.use.direct")
