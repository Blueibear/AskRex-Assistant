"""Durable, exact, single-use approvals for typed plan steps (PERF-02).

A ``True`` from a review callback is not a durable approval: it cannot be
audited after a restart, it is not bound to the arguments that finally run,
and nothing stops it being reused. This ledger records an approval only for
one exact plan step:

* the owner who approved it (only the owner may approve their own step),
* the plan and step identifiers,
* the canonical tool name and the SHA-256 digest of the exact resolved
  arguments, computed by Rex from the action it is about to run,
* the digest of the reviewed tool registration's static capability metadata.
* the digest of the expected success evidence, when supplied by trusted policy.

An approval expires quickly and is consumed exactly once, with an atomic
database update, at the canonical effect boundary immediately before the tool
handler runs. A changed argument, tool registration, plan, step or owner, a
replay, an expired or revoked approval, or a second consumption all fail.

Issuance belongs to a trusted owner-review surface. Python object privacy is
not a security boundary (see the FCT-01 threat model): this module does not
pretend to stop same-process code from calling :meth:`PlanApprovalLedger.issue`.
Untrusted plugins, generated skills and model output never run inside Core and
never see the ledger; the model only ever produces plan data.

Records are content-free: identifiers and digests only, never argument values.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from rex.identity import validate_user_id

DEFAULT_PLAN_APPROVAL_TTL = timedelta(minutes=5)
MAX_PLAN_APPROVAL_TTL = timedelta(minutes=10)
# Matches the resident desktop channel's preview frame limit.
MAX_PLAN_REVIEW_PREVIEW_CHARS = 2048
_APPROVAL_ID_BYTES = 32


class PlanApprovalPathError(RuntimeError):
    """The approval ledger path is not where the owner's private storage expects it."""


def default_plan_approval_path(user_id: str) -> Path:
    """The owner's private approval ledger location, checked against redirection."""
    from rex.runtime_paths import user_data_dir, user_data_path  # noqa: PLC0415

    root = user_data_dir(user_id).resolve(strict=False)
    path = user_data_path(user_id, "plans", "approvals.sqlite3")
    if not path.is_relative_to(root):
        raise PlanApprovalPathError("plan approval path leaves the owner's storage")
    return path


def _sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def action_digest(tool_name: str, args: Mapping[str, Any]) -> str:
    """Digest of the exact resolved action; non-JSON arguments cannot be approved."""
    if not isinstance(tool_name, str) or not tool_name or not isinstance(args, Mapping):
        raise ValueError("an exact action needs a tool name and argument mapping")
    try:
        return _sha256({"tool": tool_name, "args": dict(args)})
    except (TypeError, ValueError) as exc:
        raise ValueError("the action arguments cannot be approved exactly") from exc


def registration_digest(static_signature: tuple[Any, ...]) -> str:
    """Digest of a tool registration's static capability metadata."""
    return _sha256({"registration": repr(static_signature)})


def success_contract_digest(contract: Mapping[str, str | int]) -> str:
    """Digest of the observable result shown before a reviewed action."""
    return _sha256(dict(contract))


@dataclass(frozen=True)
class PlanApprovalBinding:
    """Everything a plan step approval is bound to. All fields must match exactly."""

    owner_user_id: str
    plan_id: str
    action_id: str
    tool_name: str
    action_digest: str
    registration_digest: str
    success_digest: str | None = None

    def key(self) -> str:
        data = asdict(self)
        if self.success_digest is None:
            del data["success_digest"]
        return _sha256(data)


@dataclass(frozen=True)
class PlanActionReview:
    """The exact resolved action shown to the owner's trusted review surface."""

    binding: PlanApprovalBinding
    step_id: str
    operation: str
    args: Mapping[str, Any]
    success: Mapping[str, str | int] | None = None


class PlanApprovalCheck(StrEnum):
    VALID = "valid"
    UNKNOWN = "approval_unknown"
    EXPIRED = "approval_expired"
    CONSUMED = "approval_consumed"
    REVOKED = "approval_revoked"
    MISMATCH = "approval_binding_mismatch"


class PlanApprovalLedger:
    """SQLite ledger of one owner's exact plan step approvals."""

    def __init__(
        self,
        path: Path | str,
        *,
        owner_user_id: str,
        clock: Any = lambda: datetime.now(UTC),
    ) -> None:
        self._owner = validate_user_id(owner_user_id)
        self._clock = clock
        self._path = Path(os.path.abspath(path))
        self._path.parent.mkdir(parents=True, exist_ok=True)
        actual = self._path.parent.resolve(strict=True)
        if os.path.normcase(str(actual)) != os.path.normcase(str(self._path.parent)):
            raise PlanApprovalPathError("plan approval folder was redirected")
        self._lock = threading.Lock()
        with closing(self._connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS plan_approvals ("
                " approval_hash TEXT PRIMARY KEY,"
                " binding_key TEXT NOT NULL,"
                " owner TEXT NOT NULL,"
                " issued_at TEXT NOT NULL,"
                " expires_at TEXT NOT NULL,"
                " consumed_at TEXT,"
                " revoked_at TEXT)"
            )

    @property
    def owner(self) -> str:
        return self._owner

    def _connect(self) -> sqlite3.Connection:
        if self._path.is_symlink():
            raise PlanApprovalPathError("plan approval ledger is a link")
        db = sqlite3.connect(str(self._path), timeout=10.0, isolation_level=None)
        db.execute("PRAGMA busy_timeout=10000")
        return db

    def _now(self) -> datetime:
        now: datetime = self._clock()
        if now.tzinfo is None:
            raise ValueError("approval clock must be timezone-aware")
        return now.astimezone(UTC)

    @staticmethod
    def _hash(approval_id: str) -> str:
        return hashlib.sha256(approval_id.encode("utf-8")).hexdigest()

    def _owns(self, binding: PlanApprovalBinding) -> bool:
        return isinstance(binding, PlanApprovalBinding) and binding.owner_user_id == self._owner

    def issue(
        self,
        binding: PlanApprovalBinding,
        *,
        approved_by: str,
        ttl: timedelta = DEFAULT_PLAN_APPROVAL_TTL,
    ) -> str:
        """Record the owner's approval of exactly *binding*; return its opaque ID.

        Only a hash of the returned ID is stored. Household or admin status
        does not let one person approve another person's plan step.
        """
        if not self._owns(binding):
            raise PermissionError("the approval belongs to another owner")
        if validate_user_id(approved_by) != self._owner:
            raise PermissionError("an approval must come from the plan owner")
        if not all(
            isinstance(value, str) and value
            for value in (binding.plan_id, binding.action_id, binding.tool_name)
        ) or not (
            binding.action_digest.startswith("sha256:")
            and binding.registration_digest.startswith("sha256:")
        ):
            raise ValueError("approval binding is incomplete")
        if ttl <= timedelta(0) or ttl > MAX_PLAN_APPROVAL_TTL:
            raise ValueError("approval lifetime is out of bounds")
        approval_id = secrets.token_urlsafe(_APPROVAL_ID_BYTES)
        now = self._now()
        with self._lock, closing(self._connect()) as db:
            db.execute(
                "INSERT INTO plan_approvals (approval_hash, binding_key, owner, issued_at,"
                " expires_at) VALUES (?, ?, ?, ?, ?)",
                (
                    self._hash(approval_id),
                    binding.key(),
                    self._owner,
                    now.isoformat(),
                    (now + ttl).isoformat(),
                ),
            )
        return approval_id

    def check(self, approval_id: Any, binding: PlanApprovalBinding) -> PlanApprovalCheck:
        """Return whether *approval_id* is a current, unused approval for *binding*."""
        if not isinstance(approval_id, str) or not approval_id.strip():
            return PlanApprovalCheck.UNKNOWN
        if not self._owns(binding):
            return PlanApprovalCheck.MISMATCH
        with self._lock, closing(self._connect()) as db:
            row = db.execute(
                "SELECT binding_key, expires_at, consumed_at, revoked_at, owner"
                " FROM plan_approvals WHERE approval_hash = ?",
                (self._hash(approval_id),),
            ).fetchone()
        if row is None or row[4] != self._owner:
            return PlanApprovalCheck.UNKNOWN
        binding_key, expires_at, consumed_at, revoked_at, _ = row
        if revoked_at is not None:
            return PlanApprovalCheck.REVOKED
        if consumed_at is not None:
            return PlanApprovalCheck.CONSUMED
        if datetime.fromisoformat(expires_at) <= self._now():
            return PlanApprovalCheck.EXPIRED
        if not secrets.compare_digest(binding_key, binding.key()):
            return PlanApprovalCheck.MISMATCH
        return PlanApprovalCheck.VALID

    def consume(self, approval_id: Any, binding: PlanApprovalBinding) -> PlanApprovalCheck:
        """Atomically consume a valid approval once; a replay or race fails."""
        status = self.check(approval_id, binding)
        if status is not PlanApprovalCheck.VALID:
            return status
        now = self._now().isoformat()
        with self._lock, closing(self._connect()) as db:
            cursor = db.execute(
                "UPDATE plan_approvals SET consumed_at = ? WHERE approval_hash = ?"
                " AND owner = ? AND binding_key = ? AND consumed_at IS NULL"
                " AND revoked_at IS NULL AND expires_at > ?",
                (now, self._hash(approval_id), self._owner, binding.key(), now),
            )
        return PlanApprovalCheck.VALID if cursor.rowcount == 1 else PlanApprovalCheck.CONSUMED

    def revoke_all(self) -> int:
        """Revoke every unused approval of this owner (pause, sign-out, revocation)."""
        with self._lock, closing(self._connect()) as db:
            cursor = db.execute(
                "UPDATE plan_approvals SET revoked_at = ? WHERE owner = ?"
                " AND consumed_at IS NULL AND revoked_at IS NULL",
                (self._now().isoformat(), self._owner),
            )
        return int(cursor.rowcount)


def plan_review_preview(review: PlanActionReview) -> str:
    """The exact action as bounded JSON for the owner's own review screen.

    Raises ``ValueError`` when the action cannot be shown completely within the
    preview limit: an action the owner cannot see in full cannot be approved.
    """
    if not isinstance(review, PlanActionReview):
        raise ValueError("an exact plan review is required")
    binding = review.binding
    if action_digest(binding.tool_name, review.args) != binding.action_digest:
        raise ValueError("the review does not match its approval binding")
    data = {
        "step": review.step_id,
        "tool": binding.tool_name,
        "operation": review.operation,
        "arguments": dict(review.args),
    }
    success = dict(review.success) if review.success is not None else None
    if (
        success_contract_digest(success) if success is not None else None
    ) != binding.success_digest:
        raise ValueError("the success contract does not match its approval binding")
    if success is not None:
        data["success"] = success
    preview = json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(preview) > MAX_PLAN_REVIEW_PREVIEW_CHARS:
        raise ValueError("the action is too large to review completely")
    return preview


def owner_review_resolver(
    ledger: PlanApprovalLedger,
    *,
    owner_user_id: str,
    confirm: Callable[[str], object],
    is_current: Callable[[], bool],
    ttl: timedelta = DEFAULT_PLAN_APPROVAL_TTL,
) -> Callable[[PlanActionReview], str | None]:
    """Build the ``approval_resolver`` for a trusted owner review surface.

    *confirm* shows the exact preview on the owner's current review surface and
    returns ``True`` only for an explicit approval. *is_current* reports whether
    that surface still belongs to the same owner visit. An approval is issued
    only for the owner's own step, only after an explicit ``True`` and only while
    the visit is still current before and after the prompt. Any other answer,
    error or change issues nothing.
    """
    owner = validate_user_id(owner_user_id)
    if ledger.owner != owner:
        raise PermissionError("the approval ledger belongs to another owner")
    if ttl <= timedelta(0) or ttl > MAX_PLAN_APPROVAL_TTL:
        raise ValueError("approval lifetime is out of bounds")

    def resolve(review: PlanActionReview) -> str | None:
        try:
            if review.binding.owner_user_id != owner or is_current() is not True:
                return None
            preview = plan_review_preview(review)
            if confirm(preview) is not True or is_current() is not True:
                return None
            return ledger.issue(review.binding, approved_by=owner, ttl=ttl)
        except Exception:
            return None

    return resolve


__all__ = [
    "DEFAULT_PLAN_APPROVAL_TTL",
    "MAX_PLAN_APPROVAL_TTL",
    "MAX_PLAN_REVIEW_PREVIEW_CHARS",
    "PlanActionReview",
    "PlanApprovalBinding",
    "PlanApprovalCheck",
    "PlanApprovalLedger",
    "PlanApprovalPathError",
    "action_digest",
    "default_plan_approval_path",
    "owner_review_resolver",
    "plan_review_preview",
    "registration_digest",
]
