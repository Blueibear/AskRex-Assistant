"""Exercise the issuer exchange with synthetic TLS responses and signing keys."""

from __future__ import annotations

import http.client
import io
import json
import time
from unittest.mock import Mock
from urllib.parse import parse_qs

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from rex.chatgpt_subscription import (
    ISSUER,
    RESOURCE,
    SCOPES,
    SubscriptionCode,
    SubscriptionRefreshRejected,
    SubscriptionSignInError,
    has_plan_permission,
)
from rex.chatgpt_subscription_exchange import (
    SubscriptionModel,
    exchange_subscription_code,
    fetch_subscription_models,
    refresh_subscription_tokens,
    revoke_subscription_session,
)
from rex.chatgpt_subscription_vault import (
    SubscriptionRegistration,
    SubscriptionSessionVault,
    SubscriptionTokens,
)
from rex.credential_vault import InMemoryCredentialVault, generate_credential_ref


def _response(raw: bytes) -> http.client.HTTPResponse:
    socket = Mock()
    socket.makefile.return_value = io.BytesIO(raw)
    response = http.client.HTTPResponse(socket)
    response.begin()
    return response


def _json_reply(payload: object, status: bytes = b"200 OK") -> http.client.HTTPResponse:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return _response(
        b"HTTP/1.1 "
        + status
        + b"\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body
    )


@pytest.fixture
def code() -> SubscriptionCode:
    return SubscriptionCode(
        "owner",
        "oaiapp_fixture",
        "synthetic-code",
        "synthetic-verifier",
        "synthetic-nonce",
        "http://127.0.0.1:49153/auth/callback",
        "fixture-subject",
    )


@pytest.fixture
def issuer_replies(code: SubscriptionCode) -> tuple[dict[str, object], dict[str, object]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_key.update(kid="fixture-key", use="sig", alg="RS256")
    now = int(time.time())
    id_token = jwt.encode(
        {
            "iss": ISSUER,
            "aud": code.client_id,
            "sub": code.expected_subject,
            "nonce": code.nonce,
            "iat": now,
            "exp": now + 300,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "fixture-key"},
    )
    return {
        "access_token": "synthetic-access",
        "refresh_token": "synthetic-refresh",
        "id_token": id_token,
        "scope": "openid resource.invoke chatgpt.tokens.use.direct",
        "expires_in": 3600,
        "token_type": "Bearer",
    }, public_key


def _connections(monkeypatch: pytest.MonkeyPatch, *responses: http.client.HTTPResponse) -> Mock:
    connection = Mock()
    connection.getresponse.side_effect = responses
    factory = Mock(return_value=connection)
    monkeypatch.setattr("rex.chatgpt_subscription_exchange.http.client.HTTPSConnection", factory)
    return factory


@pytest.mark.parametrize("plan_permission", [True, False])
def test_exchange_uses_only_issuer_paths_and_verifies_protected_identity(
    code: SubscriptionCode,
    issuer_replies: tuple[dict[str, object], dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    plan_permission: bool,
) -> None:
    tokens, key = issuer_replies
    if not plan_permission:
        tokens["scope"] = "openid profile email"
    factory = _connections(monkeypatch, _json_reply(tokens), _json_reply({"keys": [key]}))
    verified = exchange_subscription_code(code, check_before_send=lambda: None)
    assert verified.owner_user_id == code.owner_user_id
    assert verified.client_id == code.client_id
    assert verified.subject == code.expected_subject
    assert has_plan_permission(verified.tokens.scopes) is plan_permission
    assert "synthetic" not in repr(verified)
    assert [call.args for call in factory.call_args_list] == [("auth.openai.com",)] * 2
    post, keys = factory.return_value.request.call_args_list
    assert post.args == ("POST", "/api/accounts/oauth/token")
    assert parse_qs(post.kwargs["body"].decode()) == {
        "grant_type": ["authorization_code"],
        "code": [code.code],
        "client_id": [code.client_id],
        "code_verifier": [code.verifier],
        "redirect_uri": [code.redirect_uri],
        "resource": [RESOURCE],
    }
    assert keys.args == ("GET", "/.well-known/jwks.json")
    assert keys.kwargs["body"] is None
    assert factory.return_value.close.call_count == 2


def test_exchange_does_not_fetch_identity_keys_after_visit_retires(
    code: SubscriptionCode,
    issuer_replies: tuple[dict[str, object], dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens, key = issuer_replies
    factory = _connections(monkeypatch, _json_reply(tokens), _json_reply({"keys": [key]}))

    def require_visit() -> None:
        if factory.return_value.connect.call_count == 2:
            raise SubscriptionSignInError("desktop visit ended")

    with pytest.raises(SubscriptionSignInError, match="desktop visit ended"):
        exchange_subscription_code(code, check_before_send=require_visit)

    (post,) = factory.return_value.request.call_args_list
    assert post.args == ("POST", "/api/accounts/oauth/token")
    assert factory.return_value.close.call_count == 2


@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.1 307 Redirect\r\nLocation: https://example.invalid/\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 65537\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" + b"x" * 65537,
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 20\r\n\r\n{}",
    ],
)
def test_issuer_failure_stops_before_key_lookup_and_keeps_error_safe(
    code: SubscriptionCode, monkeypatch: pytest.MonkeyPatch, reply: bytes
) -> None:
    factory = _connections(monkeypatch, _response(reply))
    with pytest.raises(SubscriptionSignInError) as error:
        exchange_subscription_code(code, check_before_send=lambda: None)
    factory.return_value.request.assert_called_once()
    factory.return_value.close.assert_called_once()
    assert "synthetic-code" not in str(error.value)
    assert "example.invalid" not in str(error.value)


@pytest.mark.parametrize("key_change", ["duplicate", "wrong-kid", "wrong-use"])
def test_issuer_keys_must_identify_one_signing_key(
    code: SubscriptionCode,
    issuer_replies: tuple[dict[str, object], dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    key_change: str,
) -> None:
    tokens, key = issuer_replies
    if key_change == "wrong-kid":
        key["kid"] = "unexpected-key"
    if key_change == "wrong-use":
        key["use"] = "enc"
    keys = [key, key] if key_change == "duplicate" else [key]
    _connections(monkeypatch, _json_reply(tokens), _json_reply({"keys": keys}))
    with pytest.raises(SubscriptionSignInError, match="signing key"):
        exchange_subscription_code(code, check_before_send=lambda: None)


@pytest.fixture
def renewable_session(tmp_path, code):
    registration = SubscriptionRegistration(
        code.owner_user_id, code.client_id, code.expected_subject, generate_credential_ref()
    )
    current = SubscriptionTokens(
        "old-access",
        "old-refresh",
        "old-identity",
        "openid resource.invoke chatgpt.tokens.use.direct",
        int(time.time()) + 30,
    )
    backend = InMemoryCredentialVault(scope="user", user_id=code.owner_user_id)
    vault = SubscriptionSessionVault(
        registration,
        actor_user_id=code.owner_user_id,
        vault_factory=lambda **_: backend,
        owner_data_dir=lambda _: tmp_path,
    )
    vault.save(current)
    return registration, vault, current


def test_refresh_uses_the_registered_client_and_persists_rotation(renewable_session, monkeypatch):
    registration, vault, original = renewable_session
    reply = {
        "access_token": "new-access",
        "refresh_token": "new-refresh",
        "expires_in": 3600,
        "token_type": "Bearer",
    }
    factory = _connections(monkeypatch, _json_reply(reply))
    updated = vault.current_or_refresh(
        lambda current: refresh_subscription_tokens(
            registration, current, check_before_send=lambda: None
        )
    )
    assert updated.refresh_token == "new-refresh"
    assert updated.scopes == original.scopes
    assert updated.id_token == original.id_token
    (request,) = factory.return_value.request.call_args_list
    assert request.args == ("POST", "/api/accounts/oauth/token")
    assert parse_qs(request.kwargs["body"].decode()) == {
        "grant_type": ["refresh_token"],
        "client_id": [registration.client_id],
        "refresh_token": [original.refresh_token],
        "resource": [RESOURCE],
    }
    assert vault.current_or_refresh(lambda _: pytest.fail("duplicate refresh")) == updated


def test_confirmed_invalid_refresh_revokes_local_tokens(renewable_session, monkeypatch):
    registration, vault, _ = renewable_session
    factory = _connections(
        monkeypatch,
        _json_reply({"error": "invalid_grant", "error_description": "private"}, b"400 Bad Request"),
    )
    with pytest.raises(SubscriptionRefreshRejected, match="Sign in again") as caught:
        vault.current_or_refresh(
            lambda current: refresh_subscription_tokens(
                registration, current, check_before_send=lambda: None
            )
        )
    assert "private" not in str(caught.value)
    with pytest.raises(SubscriptionSignInError, match="requires sign-in"):
        vault.current_or_refresh(lambda _: pytest.fail("reused rejected refresh"))
    factory.return_value.request.assert_called_once()


def test_transient_refresh_does_not_clear_the_session(renewable_session, monkeypatch):
    registration, vault, _ = renewable_session
    _connections(monkeypatch, _json_reply({"error": "invalid_grant"}, b"503 Unavailable"))
    with pytest.raises(SubscriptionSignInError, match="temporarily unavailable"):
        vault.current_or_refresh(
            lambda current: refresh_subscription_tokens(
                registration, current, check_before_send=lambda: None
            )
        )
    assert vault.clear_local()


def test_ambiguous_refresh_error_does_not_clear_the_session(renewable_session, monkeypatch):
    registration, vault, _ = renewable_session
    factory = _connections(
        monkeypatch,
        _json_reply(b'{"error":"temporary_failure","error":"invalid_grant"}', b"400 Bad Request"),
    )
    with pytest.raises(SubscriptionSignInError, match="sign-in endpoint could not be read"):
        vault.current_or_refresh(
            lambda current: refresh_subscription_tokens(
                registration, current, check_before_send=lambda: None
            )
        )
    factory.return_value.request.assert_called_once()
    assert vault.clear_local()


def test_ambiguous_initial_token_reply_stops_before_key_lookup(code, issuer_replies, monkeypatch):
    tokens, key = issuer_replies
    payload = b'{"scope":"openid",' + json.dumps(tokens).encode()[1:]
    factory = _connections(monkeypatch, _json_reply(payload), _json_reply({"keys": [key]}))
    with pytest.raises(SubscriptionSignInError, match="sign-in endpoint could not be read"):
        exchange_subscription_code(code, check_before_send=lambda: None)
    factory.return_value.request.assert_called_once()


def test_refresh_refuses_a_different_signed_identity(
    renewable_session, issuer_replies, monkeypatch
):
    registration, vault, _ = renewable_session
    reply, key = issuer_replies
    other = SubscriptionRegistration(
        registration.owner_user_id,
        registration.client_id,
        "different-subject",
        registration.credential_ref,
    )
    _connections(monkeypatch, _json_reply(reply), _json_reply({"keys": [key]}))
    with pytest.raises(SubscriptionSignInError, match="did not match"):
        vault.current_or_refresh(
            lambda current: refresh_subscription_tokens(
                other, current, check_before_send=lambda: None
            )
        )


def test_sign_out_retries_revocation_then_clears_protected_tokens(renewable_session, monkeypatch):
    registration, vault, original = renewable_session
    endpoint = ISSUER + "/api/accounts/oauth/revoke"
    factory = _connections(
        monkeypatch,
        _json_reply({"issuer": ISSUER, "revocation_endpoint": endpoint}),
        _json_reply({}, b"503 Unavailable"),
        _response(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"),
    )
    assert (
        vault.sign_out(lambda current: revoke_subscription_session(registration, current)) is True
    )
    discovery, first, second = factory.return_value.request.call_args_list
    assert discovery.args == ("GET", "/.well-known/openid-configuration")
    assert discovery.kwargs["body"] is None
    assert first == second
    assert first.args == ("POST", "/api/accounts/oauth/revoke")
    assert parse_qs(first.kwargs["body"].decode()) == {
        "token": [original.refresh_token],
        "token_type_hint": ["refresh_token"],
        "client_id": [registration.client_id],
    }
    assert vault.sign_out(lambda _: pytest.fail("already signed out")) is None


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://example.invalid/api/accounts/oauth/revoke",
        ISSUER + "/other",
        ISSUER + "/api/accounts/oauth/revoke?redirect=true",
    ],
)
def test_untrusted_revocation_discovery_clears_locally_without_sending_token(
    renewable_session,
    monkeypatch,
    endpoint,
):
    registration, vault, _ = renewable_session
    factory = _connections(
        monkeypatch, _json_reply({"issuer": ISSUER, "revocation_endpoint": endpoint})
    )
    assert (
        vault.sign_out(lambda current: revoke_subscription_session(registration, current)) is False
    )
    factory.return_value.request.assert_called_once()
    with pytest.raises(SubscriptionSignInError, match="requires sign-in"):
        vault.current_or_refresh(lambda _: pytest.fail("already signed out"))


def _catalog_tokens(*, scopes=SCOPES, expired=False):
    return SubscriptionTokens(
        "fixture-access",
        "fixture-refresh",
        "fixture-identity",
        scopes,
        int(time.time()) + (-5 if expired else 300),
    )


def test_catalog_uses_official_route_and_preserves_visible_model_order(monkeypatch):
    factory = _connections(
        monkeypatch,
        _json_reply(
            {
                "models": [
                    {
                        "slug": "new-model",
                        "display_name": "New Model",
                        "visibility": "list",
                        "extra": "ignored",
                    },
                    {"slug": "hidden-model", "visibility": "hidden"},
                    {"slug": "a-model", "display_name": "Other Model", "visibility": "list"},
                ]
            }
        ),
    )
    assert fetch_subscription_models(_catalog_tokens(), check_current=lambda: None) == (
        SubscriptionModel("new-model", "New Model"),
        SubscriptionModel("a-model", "Other Model"),
    )
    factory.assert_called_once_with("api.openai.com", timeout=5)
    factory.return_value.request.assert_called_once_with(
        "GET",
        "/v1/models",
        headers={
            "Authorization": "Bearer fixture-access",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        },
    )
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    "tokens", [_catalog_tokens(scopes="openid"), _catalog_tokens(expired=True)]
)
def test_catalog_never_uses_an_expired_or_ungranted_token(monkeypatch, tokens):
    factory = _connections(monkeypatch)
    with pytest.raises(SubscriptionSignInError, match="current plan permission"):
        fetch_subscription_models(tokens, check_current=lambda: None)
    factory.assert_not_called()


def test_catalog_rechecks_token_expiry_after_tls(monkeypatch):
    tokens = _catalog_tokens()
    factory = _connections(monkeypatch)
    clock = Mock(return_value=tokens.expires_at - 1)
    monkeypatch.setattr("rex.chatgpt_subscription_exchange.time.time", clock)

    def expire():
        clock.return_value = tokens.expires_at

    factory.return_value.connect.side_effect = expire
    with pytest.raises(SubscriptionSignInError, match="current plan permission"):
        fetch_subscription_models(tokens, check_current=lambda: None)
    factory.return_value.request.assert_not_called()
    factory.return_value.close.assert_called_once_with()


@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.1 307 Redirect\r\nLocation: https://example.invalid/\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 262145\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{}",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Encoding: gzip\r\n\r\n{}",
    ],
)
def test_catalog_never_follows_redirects_or_uses_unbounded_replies(monkeypatch, reply):
    factory = _connections(monkeypatch, _response(reply))
    with pytest.raises(SubscriptionSignInError) as error:
        fetch_subscription_models(_catalog_tokens(), check_current=lambda: None)
    assert "fixture-access" not in str(error.value)
    assert "example.invalid" not in str(error.value)
    factory.return_value.request.assert_called_once()


@pytest.mark.parametrize(
    "body",
    [
        {"data": []},
        {"models": [{"visibility": "list", "slug": "fixture", "display_name": "unsafe\nname"}]},
        {"models": [{"visibility": "list", "slug": "fixture", "display_name": "Name"}] * 2},
    ],
)
def test_catalog_refuses_invalid_model_lists(monkeypatch, body):
    _connections(monkeypatch, _json_reply(body))
    with pytest.raises(SubscriptionSignInError, match="invalid model catalog"):
        fetch_subscription_models(_catalog_tokens(), check_current=lambda: None)


@pytest.mark.parametrize(
    "payload",
    [
        b'{"models":[{"slug":"hidden-model","display_name":"Hidden","visibility":"hidden",'
        b'"visibility":"list"}]}',
        b'{"models":[],"models":[]}',
        b'{"models":[],"metadata":NaN}',
    ],
)
def test_ambiguous_catalog_cannot_supply_model_choices(monkeypatch, payload):
    factory = _connections(monkeypatch, _json_reply(payload))
    with pytest.raises(SubscriptionSignInError, match="catalog could not be read"):
        fetch_subscription_models(_catalog_tokens(), check_current=lambda: None)
    factory.return_value.request.assert_called_once()


def test_catalog_distinguishes_empty_success_from_unavailable(monkeypatch):
    _connections(
        monkeypatch,
        _json_reply({"models": []}),
        _json_reply(
            {
                "error": "private fixture detail",
            },
            b"503 Service Unavailable",
        ),
    )
    assert fetch_subscription_models(_catalog_tokens(), check_current=lambda: None) == ()
    with pytest.raises(SubscriptionSignInError, match="temporarily unavailable") as error:
        fetch_subscription_models(_catalog_tokens(), check_current=lambda: None)
    assert "private fixture detail" not in str(error.value)
