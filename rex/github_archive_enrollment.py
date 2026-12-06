"""Bind a reviewed archive source to a narrowly issued GitHub App token."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from time import monotonic
from types import MappingProxyType

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from rex.credential_persistence import read_user_secret_reference, rotate_user_secret
from rex.credential_vault import get_credential_vault, validate_credential_ref
from rex.github_observation import (
    _DEADLINE_SECONDS,
    _canonical_repository,
    _exchange_metadata,
    _unique_fields,
    _valid_bearer_token,
    _valid_provider_id,
)
from rex.github_policy import GitHubGrant, GrantKind
from rex.identity import validate_user_id

_MAX_RESPONSE_BYTES = 64 * 1024
_METADATA_ONLY = MappingProxyType({"metadata": "read"})


@dataclass(frozen=True, slots=True)
class RepositoryArchiveEnrollment:
    owner_user_id: str
    repository: str
    repository_id: int
    installation_id: int
    previous_reference: str | None = field(repr=False)

    def __post_init__(self) -> None:
        validate_user_id(self.owner_user_id)
        object.__setattr__(self, "repository", _canonical_repository(self.repository))
        if not _valid_provider_id(self.repository_id) or not _valid_provider_id(
            self.installation_id
        ):
            raise ValueError("Exact GitHub repository and installation IDs are required")
        if self.previous_reference is not None:
            validate_credential_ref(self.previous_reference)


@dataclass(frozen=True, slots=True)
class RepositoryArchiveAppSelection:
    """Exact owner-reviewed installation and App signing-key reference."""

    enrollment: RepositoryArchiveEnrollment
    app_id: int
    signing_key_reference: str = field(repr=False)

    def __post_init__(self) -> None:
        if not _valid_provider_id(self.app_id):
            raise ValueError("An exact GitHub App ID is required")
        validate_credential_ref(self.signing_key_reference)


def _sign_app_assertion(app_id: int, private_key: str, now: datetime) -> str:
    try:
        if not private_key or len(private_key) > 16 * 1024:
            raise ValueError
        key = serialization.load_pem_private_key(private_key.encode("ascii"), password=None)
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise ValueError
        issued = int(now.timestamp())
        return jwt.encode(
            {"iss": str(app_id), "iat": issued - 60, "exp": issued + 120}, key, algorithm="RS256"
        )
    except (TypeError, ValueError, UnsupportedAlgorithm, jwt.PyJWTError):
        raise ValueError("GitHub App signing key is invalid") from None


def enroll_repository_archive_app(
    selection: RepositoryArchiveAppSelection,
    *,
    selection_is_current: Callable[[RepositoryArchiveAppSelection], bool],
    cancelled: Callable[[], bool],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> GitHubGrant:
    """Exchange a reviewed owner's vault-backed App key for one archive-only grant.

    The internal caller must verify a trusted owner review of the complete selection.
    This entry point does not publish the grant or register a monitor.
    """
    enrollment = selection.enrollment
    owner = enrollment.owner_user_id
    account = f"app-{selection.app_id}"
    logical_name = f"github.{account}"
    context = {"integration": "github", "account": account, "slot": "private_key"}

    def visit_current() -> bool:
        return not cancelled() and selection_is_current(selection) is True and not cancelled()

    def reviewed(_: RepositoryArchiveEnrollment) -> bool:
        return (
            visit_current()
            and read_user_secret_reference(owner, logical_name, **context)
            == selection.signing_key_reference
            and visit_current()
        )

    def exchange(
        endpoint: str, request: bytes, can_request: Callable[[], bool]
    ) -> tuple[int, bytes]:
        deadline = monotonic() + _DEADLINE_SECONDS
        if not can_request():
            raise PermissionError("GitHub App selection is no longer current")
        vault = get_credential_vault(scope="user", user_id=owner)
        if not can_request():
            raise PermissionError("GitHub App selection is no longer current")
        private_key = vault.get_secret(selection.signing_key_reference, **context)
        if private_key is None:
            raise ValueError("GitHub App signing key is unavailable")
        assertion = _sign_app_assertion(selection.app_id, private_key, clock())
        if not can_request():
            raise PermissionError("GitHub App selection is no longer current")
        try:
            body = _exchange_metadata(
                endpoint,
                assertion,
                deadline=deadline,
                allow_dispatch=can_request,
                cancelled=cancelled,
                installation_request=request,
            )
        except (HTTPException, OSError):
            raise ValueError("GitHub App token exchange failed") from None
        if body is None:
            raise ValueError("GitHub App token exchange was not confirmed")
        return 201, bytes(body)

    return issue_repository_archive_grant(
        enrollment,
        request_installation_token=exchange,
        enrollment_is_current=reviewed,
        clock=clock,
    )


def _verify_scope(
    enrollment: RepositoryArchiveEnrollment, status: int, body: bytes, now: datetime
) -> tuple[str, datetime]:
    try:
        if status != 201 or not 0 < len(body) <= _MAX_RESPONSE_BYTES:
            raise ValueError
        response = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(response, dict) or response.get("permissions") != _METADATA_ONLY:
            raise ValueError
        repositories = response.get("repositories")
        if not isinstance(repositories, list) or len(repositories) != 1:
            raise ValueError
        repository = repositories[0]
        if (
            not isinstance(repository, dict)
            or not _valid_provider_id(repository.get("id"))
            or repository["id"] != enrollment.repository_id
            or _canonical_repository(repository.get("full_name")) != enrollment.repository
        ):
            raise ValueError
        token, expiration = response.get("token"), response.get("expires_at")
        if (
            not _valid_bearer_token(token)
            or not isinstance(expiration, str)
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", expiration, re.ASCII)
        ):
            raise ValueError
        expires_at = datetime.fromisoformat(expiration)
        if not now < expires_at <= now + timedelta(hours=1):
            raise ValueError
    except (ValueError, RecursionError, OverflowError):
        raise ValueError("GitHub did not prove exact archive credential scope") from None
    return token, expires_at


def issue_repository_archive_grant(
    enrollment: RepositoryArchiveEnrollment,
    *,
    request_installation_token: Callable[[str, bytes, Callable[[], bool]], tuple[int, bytes]],
    enrollment_is_current: Callable[[RepositoryArchiveEnrollment], bool],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> GitHubGrant:
    """Verify the authenticated exchange and rotate one owner vault reference.

    The trusted transport must send this exact POST to api.github.com with the
    reviewed App's authentication, a bounded deadline and no redirects. It must
    check the supplied guard at dispatch and bound the response before buffering
    it. This function owns no App authentication or transport, and issues no
    unattended consent. The caller must publish the grant through live policy.
    """

    def reviewed() -> bool:
        return enrollment_is_current(enrollment) is True

    if not reviewed():
        raise PermissionError("GitHub archive enrollment is no longer authorized")
    account = f"repo-{enrollment.repository_id}"
    logical_name = f"github.{account}"
    context = {"integration": "github", "account": account, "slot": "token"}

    def can_request() -> bool:
        return (
            reviewed()
            and read_user_secret_reference(enrollment.owner_user_id, logical_name, **context)
            == enrollment.previous_reference
            and reviewed()
        )

    if not can_request():
        raise PermissionError("GitHub archive enrollment is no longer current")
    request = json.dumps(
        {"repository_ids": [enrollment.repository_id], "permissions": dict(_METADATA_ONLY)},
        separators=(",", ":"),
    ).encode("ascii")
    status, body = request_installation_token(
        f"/app/installations/{enrollment.installation_id}/access_tokens", request, can_request
    )
    token, expires_at = _verify_scope(enrollment, status, body, clock())

    def current() -> bool:
        return reviewed() and clock() < expires_at

    reference = rotate_user_secret(
        enrollment.owner_user_id,
        logical_name,
        token,
        expected_ref=enrollment.previous_reference,
        is_current=current,
        **context,
    )
    if not current():
        raise PermissionError("GitHub archive enrollment is no longer authorized")
    return GitHubGrant(
        GrantKind.APP_INSTALLATION,
        enrollment.repository.split("/", 1)[0],
        frozenset({enrollment.repository}),
        _METADATA_ONLY,
        expires_at,
        reference,
        installation_id=enrollment.installation_id,
        rex_owner_user_id=enrollment.owner_user_id,
        observation_repository_id=enrollment.repository_id,
    )
