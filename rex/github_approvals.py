"""Server-issued, bound, single-use GitHub approvals (F3, GHX-01).

A string in a request is never a human approval.  An approval exists only as a
record this ledger issued, bound to everything that makes the operation what
it is: the acting user, repository, operation class, branch, the digest of the
canonical operation arguments, the exact credential grant, and the repository
policy revision.  It expires quickly and can be consumed exactly once, at the
mutation boundary, with an atomic database update so concurrent attempts and
replays fail.

Issuance belongs to a trusted human-confirmation surface (local desktop
approval or a verified mobile strong-auth assertion).  Python object privacy
is not a security boundary, so this module does not pretend to stop
same-process code from calling :meth:`GitHubApprovalLedger.issue`; the
boundary is that untrusted plugins, generated skills, and remote content never
run inside the Core process (see the FCT-01 threat model).  Until such a
surface is wired, production code issues no approvals and every human-gated
GitHub operation stays at ``require_approval``.

Records are content-free: digests and identifiers only, never tokens, file
contents, or request bodies.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from rex.identity import validate_user_id

DEFAULT_APPROVAL_TTL = timedelta(minutes=10)
MAX_APPROVAL_TTL = timedelta(minutes=30)
_APPROVAL_ID_BYTES = 32


def canonical_action_digest(
    operation: str, repository: str | None, branch: str | None, arguments: Mapping[str, Any]
) -> str:
    """Return the SHA-256 digest of a GitHub operation's canonical arguments.

    The digest is computed by first-party service code from the arguments it
    is about to send, never accepted from the caller.  Any change to a
    material argument yields a different digest and invalidates an approval.
    """
    payload = {
        "operation": operation,
        "repository": repository.lower() if repository else None,
        "branch": branch,
        "arguments": arguments,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApprovalBinding:
    """Everything an approval is bound to.  All fields must match exactly."""

    user_id: str
    repository: str | None
    operation: str
    branch: str | None
    action_digest: str
    credential_ref: str
    installation_id: int | None
    policy_revision: str | None

    def key(self) -> str:
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ApprovalCheck(StrEnum):
    VALID = "valid"
    UNKNOWN = "approval_unknown"
    EXPIRED = "approval_expired"
    CONSUMED = "approval_consumed"
    REVOKED = "approval_revoked"
    MISMATCH = "approval_binding_mismatch"


class GitHubApprovalLedger:
    """SQLite-backed ledger of bound GitHub approvals.

    ``path`` should live under the household runtime data root (the caller
    resolves it through ``rex.runtime_paths``); ``":memory:"`` keeps a
    private in-process ledger for tests.
    """

    def __init__(self, path: str | Path = ":memory:", *, clock=lambda: datetime.now(UTC)) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        if str(path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS github_approvals ("
            " approval_hash TEXT PRIMARY KEY,"
            " binding_key TEXT NOT NULL,"
            " user_id TEXT NOT NULL,"
            " approved_by TEXT NOT NULL,"
            " issued_at TEXT NOT NULL,"
            " expires_at TEXT NOT NULL,"
            " consumed_at TEXT,"
            " revoked_at TEXT)"
        )

    def _now(self) -> datetime:
        now: datetime = self._clock()
        if now.tzinfo is None:
            raise ValueError("approval clock must be timezone-aware")
        return now.astimezone(UTC)

    @staticmethod
    def _hash(approval_id: str) -> str:
        return hashlib.sha256(approval_id.encode("utf-8")).hexdigest()

    def issue(
        self,
        binding: ApprovalBinding,
        *,
        approved_by: str,
        ttl: timedelta = DEFAULT_APPROVAL_TTL,
    ) -> str:
        """Record a human approval for exactly *binding*; return its opaque ID.

        Only the acting user may approve their own operation; household or
        admin status does not let one user approve for another.  Only a hash
        of the returned ID is stored.
        """
        user = validate_user_id(binding.user_id)
        approver = validate_user_id(approved_by)
        if approver != user:
            raise PermissionError("an approval must come from the acting user")
        if not binding.action_digest.startswith("sha256:") or not binding.credential_ref:
            raise ValueError("approval binding is incomplete")
        if ttl <= timedelta(0) or ttl > MAX_APPROVAL_TTL:
            raise ValueError("approval lifetime is out of bounds")
        approval_id = secrets.token_urlsafe(_APPROVAL_ID_BYTES)
        now = self._now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO github_approvals (approval_hash, binding_key, user_id, approved_by,"
                " issued_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    self._hash(approval_id),
                    binding.key(),
                    user,
                    approver,
                    now.isoformat(),
                    (now + ttl).isoformat(),
                ),
            )
        return approval_id

    def _row(self, approval_id: str) -> tuple[Any, ...] | None:
        row: tuple[Any, ...] | None = self._conn.execute(
            "SELECT binding_key, expires_at, consumed_at, revoked_at FROM github_approvals"
            " WHERE approval_hash = ?",
            (self._hash(approval_id),),
        ).fetchone()
        return row

    def check(self, approval_id: str | None, binding: ApprovalBinding) -> ApprovalCheck:
        """Return whether *approval_id* is a current, unused approval for *binding*."""
        if not isinstance(approval_id, str) or not approval_id.strip():
            return ApprovalCheck.UNKNOWN
        with self._lock:
            row = self._row(approval_id)
        if row is None:
            return ApprovalCheck.UNKNOWN
        binding_key, expires_at, consumed_at, revoked_at = row
        if revoked_at is not None:
            return ApprovalCheck.REVOKED
        if consumed_at is not None:
            return ApprovalCheck.CONSUMED
        if datetime.fromisoformat(expires_at) <= self._now():
            return ApprovalCheck.EXPIRED
        if not secrets.compare_digest(binding_key, binding.key()):
            return ApprovalCheck.MISMATCH
        return ApprovalCheck.VALID

    def consume(self, approval_id: str | None, binding: ApprovalBinding) -> ApprovalCheck:
        """Atomically consume a valid approval once; a replay or race fails."""
        status = self.check(approval_id, binding)
        if status is not ApprovalCheck.VALID or approval_id is None:
            return status
        now = self._now()
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE github_approvals SET consumed_at = ? WHERE approval_hash = ?"
                " AND binding_key = ? AND consumed_at IS NULL AND revoked_at IS NULL"
                " AND expires_at > ?",
                (now.isoformat(), self._hash(approval_id), binding.key(), now.isoformat()),
            )
        return ApprovalCheck.VALID if cursor.rowcount == 1 else ApprovalCheck.CONSUMED

    def revoke(self, approval_id: str) -> bool:
        """Revoke an unused approval (for example when the grant is revoked)."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE github_approvals SET revoked_at = ? WHERE approval_hash = ?"
                " AND consumed_at IS NULL AND revoked_at IS NULL",
                (self._now().isoformat(), self._hash(approval_id)),
            )
        return cursor.rowcount == 1

    def revoke_for_user(self, user_id: str) -> int:
        """Revoke every unused approval of *user_id*."""
        user = validate_user_id(user_id)
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE github_approvals SET revoked_at = ? WHERE user_id = ?"
                " AND consumed_at IS NULL AND revoked_at IS NULL",
                (self._now().isoformat(), user),
            )
        return int(cursor.rowcount)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = [
    "DEFAULT_APPROVAL_TTL",
    "MAX_APPROVAL_TTL",
    "ApprovalBinding",
    "ApprovalCheck",
    "GitHubApprovalLedger",
    "canonical_action_digest",
]
