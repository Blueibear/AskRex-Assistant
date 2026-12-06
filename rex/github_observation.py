"""Read one explicitly approved repository's archive state without a legacy token."""

from __future__ import annotations

import json
import re
import socket
import sqlite3
import ssl
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.client import HTTPException, HTTPSConnection
from threading import Timer
from time import monotonic
from typing import Any, TypeGuard

import certifi

from rex.assistant_errors import ConfigurationError
from rex.credential_persistence import read_user_secret_reference
from rex.credential_vault import (
    VaultCorruptedError,
    VaultUnavailableError,
    get_credential_vault,
    validate_credential_ref,
)
from rex.github_policy import GitHubAuthority
from rex.identity import validate_user_id

_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", re.ASCII)
_MAX_BYTES = 64 * 1024
_DEADLINE_SECONDS = 5.0
_CONNECT_SECONDS = 2.0
_READ_IDLE_SECONDS = 1.0


def _canonical_repository(repository: object) -> str:
    if (
        not isinstance(repository, str)
        or not _REPOSITORY.fullmatch(repository)
        or repository.split("/", 1)[1] in {".", ".."}
    ):
        raise ValueError("an exact GitHub repository is required")
    return repository.lower()


def _valid_provider_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _valid_bearer_token(value: object) -> TypeGuard[str]:
    # Installation tokens are opaque and may contain JWT segments.
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,8192}", value) is not None


@dataclass(frozen=True, slots=True)
class RepositoryArchiveTarget:
    repository: str
    repository_id: int
    credential_ref: str = field(repr=False)
    policy_revision: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "repository", _canonical_repository(self.repository))
        if not _valid_provider_id(self.repository_id):
            raise ValueError("an exact GitHub repository ID is required")
        validate_credential_ref(self.credential_ref)
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", self.policy_revision):
            raise ValueError("an exact GitHub policy revision is required")

    @property
    def credential_account(self) -> str:
        return f"repo-{self.repository_id}"

    def current_vault_reference(self, owner: str) -> str | None:
        return read_user_secret_reference(
            owner,
            f"github.{self.credential_account}",
            integration="github",
            account=self.credential_account,
            slot="token",
        )

    def policy_allows(self, owner: str, authority: GitHubAuthority) -> bool:
        return authority.evaluate_repository_observation(
            self.repository,
            repository_id=self.repository_id,
            rex_owner_user_id=owner,
            credential_ref=self.credential_ref,
            policy_revision=self.policy_revision,
        ).allowed


@dataclass(frozen=True, slots=True)
class RepositoryArchiveObservation:
    archived: bool
    sampled_at: datetime


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous GitHub metadata")
    return fields


def _exchange_metadata(
    endpoint: str,
    token: str,
    *,
    deadline: float,
    allow_dispatch: Callable[[], bool],
    cancelled: Callable[[], bool],
    installation_request: bytes | None = None,
) -> bytearray | None:
    context = ssl.create_default_context(cafile=certifi.where())
    remaining = deadline - monotonic()
    if remaining <= 0 or cancelled():
        return None
    with closing(
        HTTPSConnection("api.github.com", timeout=min(remaining, _CONNECT_SECONDS), context=context)
    ) as connection:
        connection.connect()
        if not allow_dispatch():
            return None
        remaining = deadline - monotonic()
        connected_socket = connection.sock
        if remaining <= 0 or connected_socket is None:
            return None
        connected_socket.settimeout(min(remaining, _READ_IDLE_SECONDS))

        def interrupt_exchange() -> None:
            with suppress(OSError):
                connected_socket.shutdown(socket.SHUT_RDWR)

        # Socket inactivity limits do not stop a peer that keeps trickling headers or body bytes.
        deadline_timer = Timer(remaining, interrupt_exchange)
        deadline_timer.daemon = True
        deadline_timer.start()
        try:
            if cancelled() or monotonic() >= deadline:
                return None
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
                "Connection": "close",
                "User-Agent": "AskRex",
            }
            method, expected_status = "GET", 200
            if installation_request is not None:
                method, expected_status = "POST", 201
                headers["Content-Type"] = "application/json"
                headers["X-GitHub-Api-Version"] = "2026-03-10"
            connection.request(
                method,
                endpoint,
                body=installation_request,
                headers=headers,
            )
            # A direct HTTPS connection never follows redirects or uses proxy credentials.
            with connection.getresponse() as response:
                if (
                    response.status != expected_status
                    or response.getheader("Content-Encoding", "identity").lower() != "identity"
                    or response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                    not in {"application/json", "application/vnd.github+json"}
                ):
                    return None
                content_length = response.getheader("Content-Length")
                encoding = response.getheader("Transfer-Encoding")
                if encoding is not None and (
                    encoding.lower() != "chunked" or content_length is not None
                ):
                    return None
                if content_length is not None and (
                    not re.fullmatch(r"[0-9]{1,5}", content_length)
                    or int(content_length) > _MAX_BYTES
                ):
                    return None
                body = bytearray()
                while monotonic() < deadline and not cancelled():
                    chunk = response.read1(min(4096, _MAX_BYTES + 1 - len(body)))
                    if not chunk:
                        if (
                            monotonic() < deadline
                            and not cancelled()
                            and (content_length is None or len(body) == int(content_length))
                        ):
                            return body
                        return None
                    body.extend(chunk)
                    if len(body) > _MAX_BYTES:
                        return None
        finally:
            deadline_timer.cancel()
    return None


def read_repository_archive(
    owner_user_id: str,
    target: RepositoryArchiveTarget,
    *,
    read_authority: Callable[[], GitHubAuthority],
    consent_is_current: Callable[[str, RepositoryArchiveTarget], bool],
    cancelled: Callable[[], bool],
) -> RepositoryArchiveObservation | None:
    """Project an archive flag after current source, owner and caller consent checks.

    The trusted caller must check its exact saved consent and live workspace and
    agent authority. This result carries no permission to register or run an agent.
    """
    deadline = monotonic() + _DEADLINE_SECONDS

    def consent_current() -> bool:
        return (
            not cancelled() and monotonic() < deadline and consent_is_current(owner, target) is True
        )

    def authorized() -> bool:
        return (
            consent_current()
            and target.policy_allows(owner, read_authority())
            and consent_current()
        )

    try:
        owner = validate_user_id(owner_user_id)

        def source_current() -> bool:
            return (
                authorized()
                and target.current_vault_reference(owner) == target.credential_ref
                and consent_current()
            )

        if not source_current():
            return None
        vault = get_credential_vault(scope="user", user_id=owner)
        if not source_current():
            return None
        token = vault.get_secret(
            target.credential_ref,
            integration="github",
            account=target.credential_account,
            slot="token",
        )
        if token is None or not _valid_bearer_token(token) or not source_current():
            return None
        body = _exchange_metadata(
            f"/repos/{target.repository}",
            token,
            deadline=deadline,
            allow_dispatch=source_current,
            cancelled=cancelled,
        )
        sampled_at = datetime.now(UTC)
        if body is None:
            return None
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict):
            return None
        repository = data.get("full_name")
        repository_id = data.get("id")
        archived = data.get("archived")
        if (
            not isinstance(repository, str)
            or not _REPOSITORY.fullmatch(repository)
            or repository.lower() != target.repository
            or type(repository_id) is not int
            or repository_id != target.repository_id
            or type(archived) is not bool
            or not source_current()
        ):
            return None
    except (
        ConfigurationError,
        HTTPException,
        OSError,
        RecursionError,
        RuntimeError,
        ValueError,
        VaultCorruptedError,
        VaultUnavailableError,
        sqlite3.Error,
    ):
        return None
    return RepositoryArchiveObservation(archived, sampled_at)
