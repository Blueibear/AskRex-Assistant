"""Exchange local-app credentials and read the official ChatGPT plan catalog."""

from __future__ import annotations

import http.client
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import jwt

from rex.chatgpt_subscription import (
    ISSUER,
    RESOURCE,
    TOKEN_URL,
    SubscriptionCode,
    SubscriptionRefreshRejected,
    SubscriptionSignInError,
    decode_subscription_json,
    has_plan_permission,
)
from rex.chatgpt_subscription_vault import (
    MODEL_SLUG_PATTERN,
    SubscriptionRegistration,
    SubscriptionTokens,
)

_ISSUER_HOST = urlsplit(ISSUER).netloc
_TOKEN_PATH = urlsplit(TOKEN_URL).path
_JWKS_PATH = "/.well-known/jwks.json"
_OIDC_PATH = "/.well-known/openid-configuration"
_REVOKE_PATH = "/api/accounts/oauth/revoke"
_MODELS_HOST = urlsplit(RESOURCE).netloc
_MODELS_PATH = "/v1/models"
_MAX_MODEL_CATALOG_BYTES = 256 * 1024
_MAX_MODEL_COUNT = 512
_MAX_RESPONSE_BYTES = 64 * 1024
_IO_TIMEOUT_SECONDS = 5
_BODY_TIMEOUT_SECONDS = 10
_UNUSABLE_REFRESH = frozenset(
    {
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedSubscription:
    """The account and returned grant before any provider selection or vault write."""

    owner_user_id: str
    client_id: str
    subject: str
    tokens: SubscriptionTokens
    email: str = ""


class _IssuerUnavailable(SubscriptionSignInError):
    """A transient issuer transport or server failure."""


@dataclass(frozen=True, slots=True)
class SubscriptionModel:
    slug: str
    display_name: str


def _bounded_body(response: http.client.HTTPResponse, limit: int, *, label: str) -> bytes:
    if response.length is not None and response.length > limit:
        raise SubscriptionSignInError(f"{label} exceeded its limit")
    deadline = time.monotonic() + _BODY_TIMEOUT_SECONDS
    payload = bytearray()
    while True:
        chunk = response.read1(min(8192, limit + 1 - len(payload)))
        if time.monotonic() >= deadline:
            raise SubscriptionSignInError(f"{label} timed out")
        if not chunk:
            break
        payload.extend(chunk)
        if len(payload) > limit:
            raise SubscriptionSignInError(f"{label} exceeded its limit")
    if response.length not in (None, 0):
        raise SubscriptionSignInError(f"{label} was interrupted")
    return bytes(payload)


def _read_issuer_json(
    path: str,
    *,
    form: dict[str, str] | None = None,
    expect_empty: bool = False,
    check_before_send: Callable[[], None] | None = None,
) -> dict[str, object]:
    # A direct TLS connection follows neither redirects nor environment proxy
    # settings. Only this module supplies the issuer's exact endpoint paths.
    connection = http.client.HTTPSConnection(_ISSUER_HOST, timeout=_IO_TIMEOUT_SECONDS)
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    body = None
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form).encode("ascii")
    try:
        if check_before_send is not None:
            check_before_send()
            connection.connect()
            check_before_send()
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
        with connection.getresponse() as response:
            status = response.status
            if 500 <= status <= 599:
                raise _IssuerUnavailable("ChatGPT sign-in endpoint is temporarily unavailable")
            refresh_error = (
                status in (400, 401)
                and path == _TOKEN_PATH
                and form is not None
                and form.get("grant_type") == "refresh_token"
            )
            content_type = response.headers.get_content_type()
            json_response = content_type == "application/json" or (
                path == _JWKS_PATH and content_type == "application/jwk-set+json"
            )
            if (
                (status != 200 and not refresh_error)
                or (not expect_empty and not json_response)
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            ):
                raise SubscriptionSignInError("ChatGPT sign-in endpoint did not accept the request")
            payload = _bounded_body(response, _MAX_RESPONSE_BYTES, label="ChatGPT sign-in response")
        if expect_empty:
            if payload:
                raise SubscriptionSignInError("ChatGPT revocation was not confirmed")
            return {}
        decoded = decode_subscription_json(payload)
    except SubscriptionSignInError:
        raise
    except (OSError, http.client.HTTPException):
        raise _IssuerUnavailable("ChatGPT sign-in endpoint could not be read") from None
    except (ValueError, RecursionError):
        raise SubscriptionSignInError("ChatGPT sign-in endpoint could not be read") from None
    finally:
        connection.close()
    if not isinstance(decoded, dict):
        raise SubscriptionSignInError("Invalid ChatGPT sign-in response")
    if refresh_error:
        error = decoded.get("error")
        if isinstance(error, str) and error in _UNUSABLE_REFRESH:
            raise SubscriptionRefreshRejected(
                "ChatGPT session expired or was revoked. Sign in again."
            )
        raise SubscriptionSignInError("ChatGPT did not renew this session")
    return decoded


def _issuer_signing_key(
    id_token: str, *, check_before_send: Callable[[], None] | None = None
) -> jwt.PyJWK:
    try:
        header = jwt.get_unverified_header(id_token)
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid or header.get("alg") != "RS256":
            raise ValueError
        keys = _read_issuer_json(_JWKS_PATH, check_before_send=check_before_send).get("keys")
        if not isinstance(keys, list):
            raise ValueError
        matching = [key for key in keys if isinstance(key, dict) and key.get("kid") == kid]
        if len(matching) != 1:
            raise ValueError
        (key,) = matching
        if (
            key.get("use", "sig") != "sig"
            or key.get("kty") != "RSA"
            or key.get("alg", "RS256") != "RS256"
        ):
            raise ValueError
        return jwt.PyJWK.from_dict(key, algorithm="RS256")
    except SubscriptionSignInError:
        raise
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError):
        raise SubscriptionSignInError(
            "ChatGPT identity signing key could not be verified"
        ) from None


def _parse_tokens(
    reply: dict[str, object], *, current: SubscriptionTokens | None = None
) -> SubscriptionTokens:
    access_token = reply.get("access_token")
    refresh_token = reply.get("refresh_token")
    id_token = reply.get("id_token", current.id_token if current else None)
    scope = reply.get("scope", current.scopes if current else None)
    lifetime = reply.get("expires_in")
    token_type = reply.get("token_type")
    if (
        not isinstance(access_token, str)
        or not isinstance(refresh_token, str)
        or not isinstance(id_token, str)
        or not isinstance(scope, str)
        or not isinstance(lifetime, int)
        or isinstance(lifetime, bool)
        or not 1 <= lifetime <= 7 * 24 * 60 * 60
        or not isinstance(token_type, str)
        or token_type.lower() != "bearer"
    ):
        raise SubscriptionSignInError("Invalid ChatGPT token exchange response")
    return SubscriptionTokens(
        access_token, refresh_token, id_token, scope, int(time.time()) + lifetime
    )


def exchange_subscription_code(
    code: SubscriptionCode, *, check_before_send: Callable[[], None]
) -> VerifiedSubscription:
    """Verify the issued identity and return credentials without activating a route.

    A successful identity response may omit plan permission. The caller must
    inspect the returned scope and the vault independently enforces the grant.
    """
    tokens = _parse_tokens(
        _read_issuer_json(
            _TOKEN_PATH, form=code.exchange_form(), check_before_send=check_before_send
        )
    )
    key = _issuer_signing_key(tokens.id_token, check_before_send=check_before_send)
    subject, email = code.verified_identity(tokens.id_token, key)
    # Email is a display hint from verified claims, never a selection key.
    label = ""
    if (
        isinstance(email, str)
        and "@" in email
        and len(email) <= 254
        and all(not ch.isspace() and not unicodedata.category(ch).startswith("C") for ch in email)
    ):
        label = email
    return VerifiedSubscription(code.owner_user_id, code.client_id, subject, tokens, label)


def refresh_subscription_tokens(
    registration: SubscriptionRegistration,
    current: SubscriptionTokens,
    *,
    check_before_send: Callable[[], None],
) -> SubscriptionTokens:
    """Renew the selected session through its issued client and official audience."""
    reply = _read_issuer_json(
        _TOKEN_PATH,
        form={
            "grant_type": "refresh_token",
            "client_id": registration.client_id,
            "refresh_token": current.refresh_token,
            "resource": RESOURCE,
        },
        check_before_send=check_before_send,
    )
    replacement = _parse_tokens(reply, current=current)
    if "id_token" in reply:
        try:
            claims = jwt.decode(
                replacement.id_token,
                _issuer_signing_key(replacement.id_token),
                algorithms=["RS256"],
                audience=registration.client_id,
                issuer=ISSUER,
                options={"require": ["exp", "iat", "sub"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            raise SubscriptionSignInError(
                "Refreshed ChatGPT identity could not be verified"
            ) from None
        if (
            claims["sub"] != registration.subject
            or claims["aud"] not in (registration.client_id, [registration.client_id])
            or claims.get("azp", registration.client_id) != registration.client_id
        ):
            raise SubscriptionSignInError(
                "Refreshed ChatGPT identity did not match the selected account"
            )
    return replacement


def revoke_subscription_session(
    registration: SubscriptionRegistration, current: SubscriptionTokens
) -> bool:
    """Return whether the official issuer confirmed revocation of this session."""
    try:
        metadata = _read_issuer_json(_OIDC_PATH)
    except SubscriptionSignInError:
        return False
    if (
        metadata.get("issuer") != ISSUER
        or metadata.get("revocation_endpoint") != ISSUER + _REVOKE_PATH
    ):
        return False

    form = {
        "token": current.refresh_token,
        "token_type_hint": "refresh_token",
        "client_id": registration.client_id,
    }
    for attempt in range(2):
        try:
            _read_issuer_json(_REVOKE_PATH, form=form, expect_empty=True)
        except _IssuerUnavailable:
            if attempt == 0:
                time.sleep(0.25)
        except SubscriptionSignInError:
            return False
        else:
            return True
    return False


def fetch_subscription_models(
    tokens: SubscriptionTokens, *, check_current: Callable[[], None]
) -> tuple[SubscriptionModel, ...]:
    """Read the selected plan's visible models without following redirects or falling back."""
    check_current()
    if not has_plan_permission(tokens.scopes) or tokens.expires_at <= time.time():
        raise SubscriptionSignInError("ChatGPT model discovery requires current plan permission")

    connection = http.client.HTTPSConnection(_MODELS_HOST, timeout=_IO_TIMEOUT_SECONDS)
    try:
        connection.connect()
        check_current()
        if tokens.expires_at <= time.time():
            raise SubscriptionSignInError(
                "ChatGPT model discovery requires current plan permission"
            )
        connection.request(
            "GET",
            _MODELS_PATH,
            headers={
                "Authorization": f"Bearer {tokens.access_token}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
        )
        with connection.getresponse() as response:
            check_current()
            if response.status == 401:
                raise SubscriptionSignInError(
                    "ChatGPT did not accept this session for model discovery"
                )
            if response.status == 403:
                raise SubscriptionSignInError(
                    "ChatGPT model discovery is restricted for this connection"
                )
            if response.status == 429 or response.status >= 500:
                raise SubscriptionSignInError("ChatGPT model discovery is temporarily unavailable")
            if (
                response.status != 200
                or response.headers.get_content_type() != "application/json"
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            ):
                raise SubscriptionSignInError("ChatGPT did not return a model catalog")
            payload = _bounded_body(
                response, _MAX_MODEL_CATALOG_BYTES, label="ChatGPT model catalog"
            )
        catalog = decode_subscription_json(payload)
    except SubscriptionSignInError:
        raise
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise SubscriptionSignInError("ChatGPT model catalog could not be read") from None
    finally:
        connection.close()

    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or len(models) > _MAX_MODEL_COUNT:
        raise SubscriptionSignInError("ChatGPT returned an invalid model catalog")
    visible: dict[str, SubscriptionModel] = {}
    for model in models:
        if not isinstance(model, dict):
            raise SubscriptionSignInError("ChatGPT returned an invalid model catalog")
        if model.get("visibility") != "list":
            continue
        slug, name = model.get("slug"), model.get("display_name")
        if (
            not isinstance(slug, str)
            or not MODEL_SLUG_PATTERN.fullmatch(slug)
            or slug in visible
            or not isinstance(name, str)
            or not 1 <= len(name) <= 128
            or not name.strip()
            or any(unicodedata.category(ch).startswith("C") for ch in name)
        ):
            raise SubscriptionSignInError("ChatGPT returned an invalid model catalog")
        visible[slug] = SubscriptionModel(slug, name)
    check_current()
    return tuple(visible.values())
