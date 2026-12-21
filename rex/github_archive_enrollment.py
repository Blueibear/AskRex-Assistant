"""Bind reviewed repository selections to narrowly scoped GitHub App tokens."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from time import monotonic
from types import MappingProxyType
from typing import Literal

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
from rex.github_policy import GitHubGrant, GrantKind, current_agent_run
from rex.github_service import github_write_credential_account
from rex.identity import validate_user_id

_MAX_RESPONSE_BYTES = 64 * 1024
_METADATA_ONLY = MappingProxyType({"metadata": "read"})
_ISSUE_ONLY = MappingProxyType({"metadata": "read", "issues": "write"})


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
class _RepositoryAppSelection:
    enrollment: RepositoryArchiveEnrollment
    app_id: int
    signing_key_reference: str = field(repr=False)

    def __post_init__(self) -> None:
        if not _valid_provider_id(self.app_id):
            raise ValueError("An exact GitHub App ID is required")
        validate_credential_ref(self.signing_key_reference)


@dataclass(frozen=True, slots=True)
class RepositoryArchiveAppSelection(_RepositoryAppSelection):
    """Exact owner-reviewed installation and App signing-key reference."""


@dataclass(frozen=True, slots=True)
class RepositoryIssueAppSelection(_RepositoryAppSelection):
    """Exact owner-reviewed App and repository for an issue-write credential."""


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
    return _enroll_repository_app(
        selection,
        scope="archive",
        selection_is_current=lambda: selection_is_current(selection),
        cancelled=cancelled,
        clock=clock,
    )


def enroll_repository_issue_app(
    selection: RepositoryIssueAppSelection,
    *,
    selection_is_current: Callable[[RepositoryIssueAppSelection], bool],
    cancelled: Callable[[], bool],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> GitHubGrant:
    """Stage one repository's issue-write credential after trusted owner review.

    The caller binds liveness to the exact reviewed issue selection. The
    resulting grant requires separate approval for each mutation and must
    still be published through the applicable repository policy.
    """
    if type(selection) is not RepositoryIssueAppSelection or current_agent_run() is not None:
        raise PermissionError("An owner-reviewed GitHub issue selection is required")
    return _enroll_repository_app(
        selection,
        scope="issue",
        selection_is_current=lambda: selection_is_current(selection),
        cancelled=cancelled,
        clock=clock,
    )


def _enroll_repository_app(
    selection: RepositoryArchiveAppSelection | RepositoryIssueAppSelection,
    *,
    scope: Literal["archive", "issue"],
    selection_is_current: Callable[[], bool],
    cancelled: Callable[[], bool],
    clock: Callable[[], datetime],
) -> GitHubGrant:
    enrollment = selection.enrollment
    owner = enrollment.owner_user_id
    account = f"app-{selection.app_id}"
    logical_name = f"github.{account}"
    context = {"integration": "github", "account": account, "slot": "private_key"}

    def visit_current() -> bool:
        # Selection and cancellation checks are callbacks. Recheck the trusted
        # runtime scope after both, before accessing the registry or App key.
        return (
            (scope != "issue" or current_agent_run() is None)
            and not cancelled()
            and selection_is_current() is True
            and not cancelled()
            and (scope != "issue" or current_agent_run() is None)
        )

    def reviewed() -> bool:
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
        now = clock()
        if not can_request():
            raise PermissionError("GitHub App selection is no longer current")
        assertion = _sign_app_assertion(selection.app_id, private_key, now)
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

    return _issue_repository_grant(
        enrollment,
        scope=scope,
        request_installation_token=exchange,
        enrollment_is_current=reviewed,
        clock=clock,
    )


def _verify_scope(
    enrollment: RepositoryArchiveEnrollment,
    status: int,
    body: bytes,
    now: datetime,
    scope: Literal["archive", "issue"],
) -> tuple[str, datetime]:
    try:
        if status != 201 or not 0 < len(body) <= _MAX_RESPONSE_BYTES:
            raise ValueError
        response = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        permissions = _METADATA_ONLY if scope == "archive" else _ISSUE_ONLY
        if not isinstance(response, dict) or response.get("permissions") != permissions:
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
        raise ValueError(f"GitHub did not prove exact {scope} credential scope") from None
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

    return _issue_repository_grant(
        enrollment,
        scope="archive",
        request_installation_token=request_installation_token,
        enrollment_is_current=lambda: enrollment_is_current(enrollment),
        clock=clock,
    )


def _issue_repository_grant(
    enrollment: RepositoryArchiveEnrollment,
    *,
    scope: Literal["archive", "issue"],
    request_installation_token: Callable[[str, bytes, Callable[[], bool]], tuple[int, bytes]],
    enrollment_is_current: Callable[[], bool],
    clock: Callable[[], datetime],
) -> GitHubGrant:
    def reviewed() -> bool:
        return enrollment_is_current() is True and (scope != "issue" or current_agent_run() is None)

    if not reviewed():
        raise PermissionError(f"GitHub {scope} enrollment is no longer authorized")
    archive = scope == "archive"
    permissions = _METADATA_ONLY if archive else _ISSUE_ONLY
    account = (
        f"repo-{enrollment.repository_id}"
        if archive
        else github_write_credential_account(enrollment.repository)
    )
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
        raise PermissionError(f"GitHub {scope} enrollment is no longer current")
    request = json.dumps(
        {"repository_ids": [enrollment.repository_id], "permissions": dict(permissions)},
        separators=(",", ":"),
    ).encode("ascii")
    status, body = request_installation_token(
        f"/app/installations/{enrollment.installation_id}/access_tokens", request, can_request
    )
    token, expires_at = _verify_scope(enrollment, status, body, clock(), scope)

    def current() -> bool:
        return clock() < expires_at and reviewed()

    reference = rotate_user_secret(
        enrollment.owner_user_id,
        logical_name,
        token,
        expected_ref=enrollment.previous_reference,
        is_current=current,
        **context,
    )
    if not current():
        raise PermissionError(f"GitHub {scope} enrollment is no longer authorized")
    return GitHubGrant(
        GrantKind.APP_INSTALLATION,
        enrollment.repository.split("/", 1)[0],
        frozenset({enrollment.repository}),
        permissions,
        expires_at,
        reference,
        installation_id=enrollment.installation_id,
        rex_owner_user_id=enrollment.owner_user_id,
        observation_repository_id=enrollment.repository_id if archive else None,
        require_human_approval=not archive,
    )
