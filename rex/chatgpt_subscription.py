"""Protocol validation for the official local-app ChatGPT subscription sign-in."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from threading import Lock
from urllib.parse import parse_qs, urlencode
from uuid import UUID

import jwt

from rex.identity import validate_user_id

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = ISSUER + "/api/accounts/authorize"
TOKEN_URL = ISSUER + "/api/accounts/oauth/token"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_DYNAMIC_CLIENT = "dynamic_agent_client"
_ASYMMETRIC_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384")
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_PLAN_SCOPES = frozenset({"resource.invoke", "chatgpt.tokens.use.direct"})


class SubscriptionSignInError(ValueError):
    """Sign-in failed with a diagnostic safe to show outside the auth layer."""


class SubscriptionRefreshRejected(SubscriptionSignInError):
    """The official issuer confirmed the saved refresh token cannot be reused."""


class SubscriptionAuthorizationDeclined(SubscriptionSignInError):
    """The matching browser callback returned an authorization denial."""


class SubscriptionAuthorizationTimedOut(SubscriptionSignInError):
    """The local browser callback did not finish in time."""


def decode_subscription_json(data: bytes | bytearray) -> object:
    """Decode provider JSON without silently selecting an ambiguous field."""

    def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate ChatGPT response field")
        return fields

    def reject_non_json_constant(_: str) -> None:
        raise ValueError("Invalid ChatGPT response constant")

    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=unique_fields,
        parse_constant=reject_non_json_constant,
    )


@dataclass(frozen=True, slots=True, repr=False)
class SubscriptionCode:
    """One callback's accepted exchange data, retained only in backend memory."""

    owner_user_id: str
    client_id: str
    code: str
    verifier: str
    nonce: str
    redirect_uri: str
    expected_subject: str | None

    def exchange_form(self) -> dict[str, str]:
        return {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "code": self.code,
            "code_verifier": self.verifier,
            "redirect_uri": self.redirect_uri,
            "resource": RESOURCE,
        }

    def verified_subject(self, id_token: str, signing_key: jwt.PyJWK) -> str:
        return self.verified_identity(id_token, signing_key)[0]

    def verified_identity(self, id_token: str, signing_key: jwt.PyJWK) -> tuple[str, object]:
        """Verify against a signing key from the official issuer's trusted JWKS."""
        try:
            claims = jwt.decode(
                id_token,
                signing_key,
                algorithms=_ASYMMETRIC_ALGORITHMS,
                audience=self.client_id,
                issuer=ISSUER,
                options={"require": ["exp", "iat", "sub", "nonce"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            raise SubscriptionSignInError("ChatGPT identity could not be verified") from None
        nonce, subject = claims["nonce"], claims["sub"]
        if (
            nonce != self.nonce
            or claims["aud"] not in (self.client_id, [self.client_id])
            or claims.get("azp", self.client_id) != self.client_id
            or not isinstance(subject, str)
            or not subject.strip()
            or (self.expected_subject is not None and subject != self.expected_subject)
        ):
            raise SubscriptionSignInError("ChatGPT identity did not match the sign-in attempt")
        return subject, claims.get("email")


def has_plan_permission(granted_scope: object) -> bool:
    """Use the token response's grant. A callback's scope is informational."""
    return isinstance(granted_scope, str) and _PLAN_SCOPES.issubset(granted_scope.split())


@dataclass(frozen=True, slots=True, repr=False)
class SubscriptionSignIn:
    """One short-lived attempt created after the callback port is reserved."""

    owner_user_id: str
    host_id: UUID
    callback_port: int
    client_id: str | None = None
    expected_subject: str | None = None
    _state: str = field(init=False, default_factory=lambda: secrets.token_urlsafe(32))
    _nonce: str = field(init=False, default_factory=lambda: secrets.token_urlsafe(32))
    _verifier: str = field(init=False, default_factory=lambda: secrets.token_urlsafe(32))
    _expires_at: float = field(init=False, default_factory=lambda: time.monotonic() + 300)
    _lock: Lock = field(init=False, default_factory=Lock, compare=False)
    _consumed: bool = field(init=False, default=False, compare=False)

    def __post_init__(self) -> None:
        validate_user_id(self.owner_user_id)
        if not isinstance(self.host_id, UUID) or self.host_id.int == 0:
            raise SubscriptionSignInError("Invalid ChatGPT host identifier")
        if type(self.callback_port) is not int or not 1 <= self.callback_port <= 65535:
            raise SubscriptionSignInError("Invalid ChatGPT callback port")
        if self.client_id is not None and not _issued_client_id(self.client_id):
            raise SubscriptionSignInError("Invalid ChatGPT registration")
        if (self.client_id is None) != (self.expected_subject is None) or (
            self.expected_subject is not None
            and (not isinstance(self.expected_subject, str) or not self.expected_subject.strip())
        ):
            raise SubscriptionSignInError("ChatGPT registration requires a verified subject")

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.callback_port}/auth/callback"

    def authorization_url(self, *, id_token_hint: str | None = None) -> str:
        """Return the URL for the system browser. Keep it out of diagnostics."""
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self._verifier.encode()).digest())
        query = {
            "client_id": self.client_id or _DYNAMIC_CLIENT,
            "ext_agent_host_id": self.host_id.urn,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": SCOPES,
            "resource": RESOURCE,
            "state": self._state,
            "nonce": self._nonce,
            "code_challenge_method": "S256",
            "code_challenge": challenge.decode().rstrip("="),
        }
        if self.client_id is None:
            query["agent_name_hint"] = "AskRex"
        elif id_token_hint is not None:
            if len(id_token_hint) > 16_384 or not re.fullmatch(
                r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", id_token_hint
            ):
                raise SubscriptionSignInError("Invalid saved ChatGPT identity hint")
            query["id_token_hint"] = id_token_hint
        return f"{AUTHORIZE_URL}?{urlencode(query)}"

    def cancel(self) -> None:
        with self._lock:
            object.__setattr__(self, "_consumed", True)

    def is_active(self) -> bool:
        with self._lock:
            return not self._consumed and time.monotonic() < self._expires_at

    def accept_callback(self, url: str, *, actor_user_id: str) -> SubscriptionCode:
        if validate_user_id(actor_user_id) != self.owner_user_id:
            raise SubscriptionSignInError("ChatGPT sign-in belongs to a different user")
        target, separator, query = url.partition("?")
        if target != self.redirect_uri or not separator or len(query) > 8192 or "#" in query:
            raise SubscriptionSignInError("Invalid ChatGPT callback URL")
        try:
            fields = parse_qs(
                query,
                keep_blank_values=True,
                strict_parsing=True,
                errors="strict",
                max_num_fields=8,
            )
        except ValueError:
            raise SubscriptionSignInError("Invalid ChatGPT callback parameters") from None
        if any(len(values) != 1 for values in fields.values()):
            raise SubscriptionSignInError("Invalid ChatGPT callback parameters")
        state = fields.get("state", [""])[0]
        if not secrets.compare_digest(state.encode(), self._state.encode()):
            raise SubscriptionSignInError("ChatGPT callback state did not match")

        with self._lock:
            if self._consumed or time.monotonic() >= self._expires_at:
                raise SubscriptionSignInError("ChatGPT sign-in attempt is no longer active")
            object.__setattr__(self, "_consumed", True)

        if fields.get("error") == ["access_denied"]:
            raise SubscriptionAuthorizationDeclined("ChatGPT sign-in was declined")
        if "error" in fields:
            raise SubscriptionSignInError("ChatGPT sign-in was declined or interrupted")
        client_id = fields.get("client_id", [self.client_id or ""])[0]
        code = fields.get("code", [""])[0]
        if (
            not _issued_client_id(client_id)
            or (self.client_id is not None and self.client_id != client_id)
            or not code
            or not code.isascii()
            or any(ord(character) < 33 or ord(character) > 126 for character in code)
        ):
            raise SubscriptionSignInError("ChatGPT callback did not confirm the registration")
        return SubscriptionCode(
            self.owner_user_id,
            client_id,
            code,
            self._verifier,
            self._nonce,
            self.redirect_uri,
            self.expected_subject,
        )


def _issued_client_id(client_id: str) -> bool:
    return (
        isinstance(client_id, str)
        and client_id != _DYNAMIC_CLIENT
        and _CLIENT_ID.fullmatch(client_id) is not None
    )
