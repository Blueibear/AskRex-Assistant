"""Guarded procedural experience memory built only from verified outcomes.

Procedures are declarative capability sequences, not executable Python/code blobs.  This
module deliberately has no hook from normal conversation or long-term memory writes:
creation from a reviewed workflow requires independently observed verification.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rex.actions.lifecycle import ActionCorrelation, ActionLifecycleSnapshot, ActionState
from rex.file_transactions import (
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.ha.mutation_service import HAMutation, HAMutationService
from rex.identity import validate_user_id
from rex.runtime_paths import household_data_dir, user_data_dir
from rex.tools.execution import ToolOperation, ToolRisk

_SCHEMA_VERSION = 1
_MAX_CONTEXT_STORE_BYTES = 2 * 1024 * 1024
_STORE_LOCK = threading.RLock()


class ProcedureScope(StrEnum):
    """Authority/storage scope for a learned procedure."""

    USER = "user"
    HOUSEHOLD = "household"


class ProcedureStatus(StrEnum):
    """Lifecycle state for a learned procedure."""

    PENDING_APPROVAL = "pending_approval"
    ACTIVE = "active"
    DISABLED = "disabled"
    REVOKED = "revoked"


class ProcedurePromotionError(ValueError):
    """Raised when unverified evidence is offered for procedural learning."""


class ProcedureStoreError(RuntimeError):
    """Raised when persisted procedure state fails closed validation."""


class ProcedureRevalidationPolicy(BaseModel):
    """Bounded rules controlling expiry, revalidation, and failure quarantine."""

    revalidate_after_seconds: int = Field(default=7 * 24 * 3600, ge=1)
    expires_after_seconds: int | None = Field(default=30 * 24 * 3600, ge=1)
    failure_threshold: int = Field(default=3, ge=1, le=100)

    model_config = ConfigDict(extra="forbid", frozen=True)


class ProcedureDefinition(BaseModel):
    """Declarative reusable procedure supplied to the verified-outcome promoter.

    ``steps`` are capability identifiers only.  Arguments, secrets, prompts, arbitrary
    code, and serialized callables are intentionally outside this contract.
    """

    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=2000)
    capabilities: tuple[str, ...] = Field(min_length=1)
    required_permissions: tuple[str, ...] = ()
    operation: ToolOperation = ToolOperation.READ
    risk: ToolRisk = ToolRisk.SAFE
    version: str = Field(min_length=1, max_length=80)
    dependency_fingerprint: str = Field(min_length=1, max_length=256)
    steps: tuple[str, ...] = Field(min_length=1)
    revalidation: ProcedureRevalidationPolicy = Field(default_factory=ProcedureRevalidationPolicy)

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="after")
    def _validate_identifiers(self) -> ProcedureDefinition:
        capabilities = tuple(item.strip() for item in self.capabilities)
        permissions = tuple(item.strip() for item in self.required_permissions)
        steps = tuple(item.strip() for item in self.steps)
        if any(not item for item in (*capabilities, *steps)):
            raise ValueError("capability and step identifiers must not be empty")
        if any(not item for item in permissions):
            raise ValueError("permission identifiers must not be empty")
        if any(step not in capabilities for step in steps):
            raise ValueError("procedure steps must reference declared capabilities")
        if len(set(capabilities)) != len(capabilities):
            raise ValueError("procedure capabilities must be unique")
        if len(set(permissions)) != len(permissions):
            raise ValueError("procedure permissions must be unique")
        object.__setattr__(self, "capabilities", capabilities)
        object.__setattr__(self, "required_permissions", permissions)
        object.__setattr__(self, "steps", steps)
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "version", self.version.strip())
        object.__setattr__(self, "dependency_fingerprint", self.dependency_fingerprint.strip())
        return self


class ProcedureProvenance(BaseModel):
    """Immutable correlation references proving where a procedure came from."""

    action_id: str
    plan_id: str | None = None
    attempt_id: str
    verification_id: str
    audit_id: str
    user_result_id: str
    verified_at: datetime
    intent_digest: str | None = None

    model_config = ConfigDict(extra="forbid", frozen=True)


class ReviewedLightBinding(BaseModel):
    """References to the exact private workflow step and Home Assistant connection."""

    step_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    connection_digest: str = Field(pattern=r"^[a-f0-9]{64}$")

    model_config = ConfigDict(extra="forbid", frozen=True)


class ProcedureAuditEvent(BaseModel):
    """Content-minimal lifecycle evidence retained with the procedure."""

    timestamp: datetime
    event: str = Field(min_length=1, max_length=96)
    actor_user_id: str
    reason: str | None = Field(default=None, max_length=160)
    evidence_ref: str | None = Field(default=None, max_length=256)

    model_config = ConfigDict(extra="forbid", frozen=True)


class ProcedureRecord(BaseModel):
    """Persisted learned procedure and its bounded trust/revalidation metadata."""

    procedure_id: str
    name: str
    description: str
    owner_id: str
    scope: ProcedureScope
    capabilities: tuple[str, ...]
    required_permissions: tuple[str, ...]
    operation: ToolOperation
    risk: ToolRisk
    version: str
    dependency_fingerprint: str
    steps: tuple[str, ...]
    provenance: ProcedureProvenance
    reviewed_light: ReviewedLightBinding | None = None
    revalidation: ProcedureRevalidationPolicy
    status: ProcedureStatus
    approval_required: bool
    approved_by: str | None = None
    approved_at: datetime | None = None
    success_count: int = Field(default=1, ge=0)
    failure_count: int = Field(default=0, ge=0)
    consecutive_failures: int = Field(default=0, ge=0)
    created_at: datetime
    last_validated_at: datetime
    expires_at: datetime | None = None
    disabled_reason: str | None = None
    audit_history: tuple[ProcedureAuditEvent, ...] = ()

    model_config = ConfigDict(extra="forbid", frozen=True)


class ProceduralMemory:
    """Identity-scoped store/promoter for verified reusable procedures."""

    def __init__(
        self,
        *,
        base_dir: str | os.PathLike[str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._base_dir = Path(base_dir).resolve(strict=False) if base_dir is not None else None
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("procedural-memory clock must return a timezone-aware datetime")
        return now.astimezone(UTC)

    def _private_path(self, user_id: str) -> Path:
        owner = validate_user_id(user_id)
        if self._base_dir is not None:
            return self._base_dir / "users" / owner / "procedures.json"
        return user_data_dir(owner) / "procedures.json"

    def _household_path(self) -> Path:
        if self._base_dir is not None:
            return self._base_dir / "household" / "procedures.json"
        return household_data_dir() / "procedures.json"

    def _path_for_record(self, record: ProcedureRecord) -> Path:
        return (
            self._private_path(record.owner_id)
            if record.scope is ProcedureScope.USER
            else self._household_path()
        )

    @staticmethod
    def _require_store_path(path: Path) -> None:
        if any(is_redirected_path(part) for part in (path.parent, path)):
            raise ProcedureStoreError("invalid procedural-memory store path")

    @staticmethod
    @contextmanager
    def _store_transaction(path: Path) -> Iterator[None]:
        ProceduralMemory._require_store_path(path)
        lock_path = lock_path_for(path)
        if is_redirected_path(lock_path):
            raise ProcedureStoreError("invalid procedural-memory store path")
        with file_transaction(path):
            ProceduralMemory._require_store_path(path)
            if is_redirected_path(lock_path):
                raise ProcedureStoreError("invalid procedural-memory store path")
            yield

    def _load(
        self,
        path: Path,
        *,
        expected_scope: ProcedureScope,
        expected_owner: str | None = None,
        max_bytes: int | None = None,
        can_read: Callable[[], bool] | None = None,
    ) -> list[ProcedureRecord]:
        try:
            self._require_store_path(path)
            # Bound foreground snapshots and check their resolved path around the read.
            if max_bytes is not None and path.resolve() != path:
                raise ProcedureStoreError("invalid private procedural-memory path")
            if can_read is not None and not can_read():
                raise ProcedureStoreError("private procedural-memory read is unavailable")
            if not path.exists():
                return []
            with path.open("rb") as handle:
                raw = handle.read(max_bytes + 1) if max_bytes is not None else handle.read()
            self._require_store_path(path)
            if max_bytes is not None:
                if path.resolve() != path:
                    raise ProcedureStoreError("invalid private procedural-memory path")
                if len(raw) > max_bytes:
                    raise ProcedureStoreError(
                        "procedural-memory snapshot exceeds the context limit"
                    )
            payload = json.loads(raw.decode("utf-8"))
            if payload.get("schema_version") != _SCHEMA_VERSION:
                raise ProcedureStoreError("unsupported procedural-memory schema version")
            raw_records = payload.get("procedures")
            if not isinstance(raw_records, list):
                raise ProcedureStoreError("procedural-memory procedures must be a list")
            records = [ProcedureRecord.model_validate(item) for item in raw_records]
        except ProcedureStoreError:
            raise
        except Exception as exc:
            raise ProcedureStoreError(f"invalid procedural-memory store: {path.name}") from exc
        if len({record.procedure_id for record in records}) != len(records):
            raise ProcedureStoreError("duplicate procedural-memory identities")
        for record in records:
            if record.scope is not expected_scope:
                raise ProcedureStoreError("procedure scope does not match its storage boundary")
            if expected_owner is not None and record.owner_id != expected_owner:
                raise ProcedureStoreError("private procedure owner does not match storage boundary")
        return records

    def _write(
        self,
        path: Path,
        records: list[ProcedureRecord],
        *,
        require_current_authority: Callable[[], None] | None = None,
    ) -> None:
        payload = {
            "schema_version": _SCHEMA_VERSION,
            "procedures": [record.model_dump(mode="json") for record in records],
        }
        encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"

        def before_replace() -> None:
            if require_current_authority is not None:
                require_current_authority()
            self._require_store_path(path)
            if is_redirected_path(lock_path_for(path)):
                raise ProcedureStoreError("invalid procedural-memory store path")

        atomic_write_text(path, encoded, before_replace=before_replace)

    @staticmethod
    def _definition_fingerprint(definition: ProcedureDefinition) -> str:
        encoded = json.dumps(
            definition.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @classmethod
    def _procedure_id(
        cls,
        *,
        owner_id: str,
        scope: ProcedureScope,
        verification_id: str,
        definition: ProcedureDefinition,
    ) -> str:
        material = "|".join(
            (
                owner_id,
                scope.value,
                verification_id,
                cls._definition_fingerprint(definition),
            )
        ).encode("utf-8")
        return f"proc_{hashlib.sha256(material).hexdigest()[:24]}"

    @staticmethod
    def _expires_at(now: datetime, policy: ProcedureRevalidationPolicy) -> datetime | None:
        if policy.expires_after_seconds is None:
            return None
        return now + timedelta(seconds=policy.expires_after_seconds)

    @staticmethod
    def _event(
        *,
        timestamp: datetime,
        event: str,
        actor_user_id: str,
        reason: str | None = None,
        evidence_ref: str | None = None,
    ) -> ProcedureAuditEvent:
        return ProcedureAuditEvent(
            timestamp=timestamp,
            event=event,
            actor_user_id=validate_user_id(actor_user_id),
            reason=reason,
            evidence_ref=evidence_ref,
        )

    def _insert(
        self,
        record: ProcedureRecord,
        *,
        require_current_authority: Callable[[], None] | None = None,
    ) -> ProcedureRecord:
        path = self._path_for_record(record)
        expected_owner = record.owner_id if record.scope is ProcedureScope.USER else None
        if require_current_authority is not None:
            require_current_authority()
        with self._store_transaction(path):
            if require_current_authority is not None:
                require_current_authority()
            records = self._load(
                path,
                expected_scope=record.scope,
                expected_owner=expected_owner,
            )
            if require_current_authority is not None:
                require_current_authority()
            self._require_store_path(path)
            for existing in records:
                if existing.procedure_id == record.procedure_id:
                    return existing
            records.append(record)
            records.sort(key=lambda item: (item.created_at, item.procedure_id))
            self._write(path, records, require_current_authority=require_current_authority)
        return record

    def _replace(
        self,
        previous: ProcedureRecord,
        record: ProcedureRecord,
        *,
        require_current_authority: Callable[[], None] | None = None,
    ) -> ProcedureRecord:
        path = self._path_for_record(previous)
        expected_owner = previous.owner_id if previous.scope is ProcedureScope.USER else None
        with self._store_transaction(path):
            records = self._load(
                path,
                expected_scope=previous.scope,
                expected_owner=expected_owner,
            )
            if previous not in records:
                raise ProcedureStoreError("procedure changed before it could be updated")
            records[records.index(previous)] = record
            self._write(path, records, require_current_authority=require_current_authority)
        return record

    def _visible_record(self, procedure_id: str, *, requester_user_id: str) -> ProcedureRecord:
        requester = validate_user_id(requester_user_id)
        private = self._load(
            self._private_path(requester),
            expected_scope=ProcedureScope.USER,
            expected_owner=requester,
        )
        for record in private:
            if record.procedure_id == procedure_id:
                return record
        household = self._load(
            self._household_path(),
            expected_scope=ProcedureScope.HOUSEHOLD,
        )
        for record in household:
            if record.procedure_id == procedure_id:
                return record
        # Mask both non-existence and cross-user existence with the same fail-closed error.
        raise PermissionError("procedure is not accessible to this user")

    @staticmethod
    def _require_owner(record: ProcedureRecord, requester_user_id: str) -> str:
        requester = validate_user_id(requester_user_id)
        if requester != record.owner_id:
            raise PermissionError("procedure changes require the procedure owner")
        return requester

    def _learn_from_reviewed_mutation(
        self,
        service: HAMutationService,
        mutation: HAMutation,
        definition: ProcedureDefinition,
        *,
        reviewed_light: ReviewedLightBinding,
        require_current_authority: Callable[[], None],
    ) -> ProcedureRecord:
        """Admit a private mutation procedure using the canonical readback journal."""
        if definition.operation is not ToolOperation.MUTATION:
            raise ProcedurePromotionError("a mutation cannot verify a read-only procedure")
        require_current_authority()
        verification = service.read_review_verification(mutation)
        if verification is None:
            raise ProcedurePromotionError(
                "independent verification of the reviewed action is required"
            )

        expiry = self._expires_at(verification.verified_at, definition.revalidation)

        def require_publication_authority() -> None:
            require_current_authority()
            now = self._now()
            age = (now - verification.verified_at).total_seconds()
            if not 0 <= age < definition.revalidation.revalidate_after_seconds or (
                expiry is not None and now >= expiry
            ):
                raise ProcedurePromotionError("the reviewed action verification is stale")

        return self._promote(
            ActionCorrelation.create(verification.action_id, plan_id=verification.plan_id),
            definition,
            owner=verification.owner_id,
            procedure_scope=ProcedureScope.USER,
            verified_at=verification.verified_at,
            intent_digest=verification.intent_digest,
            reviewed_light=reviewed_light,
            require_current_authority=require_publication_authority,
        )

    def _promote(
        self,
        correlation: ActionCorrelation,
        definition: ProcedureDefinition,
        *,
        owner: str,
        procedure_scope: ProcedureScope,
        verified_at: datetime,
        intent_digest: str | None = None,
        reviewed_light: ReviewedLightBinding | None = None,
        require_current_authority: Callable[[], None] | None = None,
    ) -> ProcedureRecord:
        now = self._now()
        provenance = ProcedureProvenance(
            action_id=correlation.action_id,
            plan_id=correlation.plan_id,
            attempt_id=correlation.attempt_id,
            verification_id=correlation.verification_id,
            audit_id=correlation.audit_id,
            user_result_id=correlation.user_result_id,
            verified_at=verified_at,
            intent_digest=intent_digest,
        )
        approval_required = (
            definition.operation is ToolOperation.MUTATION or definition.risk is not ToolRisk.SAFE
        )
        disabled_reason: str | None = None
        if definition.risk is ToolRisk.PROHIBITED:
            status = ProcedureStatus.REVOKED
            disabled_reason = "prohibited_risk"
        elif approval_required:
            status = ProcedureStatus.PENDING_APPROVAL
        else:
            status = ProcedureStatus.ACTIVE
        event_name = (
            "revoked_prohibited_risk"
            if status is ProcedureStatus.REVOKED
            else "promoted_from_verified_outcome"
        )
        record = ProcedureRecord(
            procedure_id=self._procedure_id(
                owner_id=owner,
                scope=procedure_scope,
                verification_id=correlation.verification_id,
                definition=definition,
            ),
            name=definition.name,
            description=definition.description,
            owner_id=owner,
            scope=procedure_scope,
            capabilities=definition.capabilities,
            required_permissions=definition.required_permissions,
            operation=definition.operation,
            risk=definition.risk,
            version=definition.version,
            dependency_fingerprint=definition.dependency_fingerprint,
            steps=definition.steps,
            provenance=provenance,
            reviewed_light=reviewed_light,
            revalidation=definition.revalidation,
            status=status,
            approval_required=approval_required,
            success_count=1,
            failure_count=0,
            consecutive_failures=0,
            created_at=now,
            last_validated_at=verified_at,
            expires_at=self._expires_at(verified_at, definition.revalidation),
            disabled_reason=disabled_reason,
            audit_history=(
                self._event(
                    timestamp=now,
                    event=event_name,
                    actor_user_id=owner,
                    reason=disabled_reason,
                    evidence_ref=correlation.verification_id,
                ),
            ),
        )
        with _STORE_LOCK:
            return self._insert(record, require_current_authority=require_current_authority)

    def get(self, procedure_id: str, *, requester_user_id: str) -> ProcedureRecord:
        with _STORE_LOCK:
            return self._visible_record(procedure_id, requester_user_id=requester_user_id)

    def list(
        self,
        *,
        requester_user_id: str,
        include_household: bool = False,
    ) -> list[ProcedureRecord]:
        requester = validate_user_id(requester_user_id)
        with _STORE_LOCK:
            records = self._load(
                self._private_path(requester),
                expected_scope=ProcedureScope.USER,
                expected_owner=requester,
            )
            if include_household:
                records.extend(
                    self._load(
                        self._household_path(),
                        expected_scope=ProcedureScope.HOUSEHOLD,
                    )
                )
            return sorted(records, key=lambda item: (item.created_at, item.procedure_id))

    def _read_private_snapshot(
        self, user_id: str, can_read: Callable[[], bool] | None = None
    ) -> tuple[ProcedureRecord, ...]:
        owner = validate_user_id(user_id)
        path = self._private_path(owner)
        # Writers replace atomically. A guarded snapshot avoids holding the
        # store lock across live authority checks that may consult other stores.
        with _STORE_LOCK if can_read is None else nullcontext():
            return tuple(
                self._load(
                    path,
                    expected_scope=ProcedureScope.USER,
                    expected_owner=owner,
                    max_bytes=_MAX_CONTEXT_STORE_BYTES,
                    can_read=can_read,
                )
            )

    def read_private_reference_versions(
        self, *, user_id: str, can_read: Callable[[], bool] | None = None, name: str | None = None
    ) -> set[tuple[str, str]]:
        """Return stored identities, including procedures currently unavailable for use."""
        return {
            (record.procedure_id, record.version)
            for record in self._read_private_snapshot(user_id, can_read)
            if name is None or record.name == name
        }

    def read_context_entries(
        self, *, user_id: str, can_read: Callable[[], bool] | None = None
    ) -> tuple[ProcedureRecord, ...]:
        """Read fresh, safe private procedures without performing revalidation writes."""
        records = self._read_private_snapshot(user_id, can_read)
        now = self._now()
        return tuple(
            record
            for record in records
            if record.status is ProcedureStatus.ACTIVE
            and record.operation is ToolOperation.READ
            and record.risk is ToolRisk.SAFE
            and not record.approval_required
            and record.success_count > 0
            and 1 <= len(record.name) <= 160
            and record.provenance.verified_at.utcoffset() is not None
            and record.last_validated_at.utcoffset() is not None
            and record.provenance.verified_at <= record.last_validated_at <= now
            and (now - record.last_validated_at).total_seconds()
            < record.revalidation.revalidate_after_seconds
            and (
                record.expires_at is None
                or (record.expires_at.utcoffset() is not None and record.expires_at > now)
            )
        )

    def read_reviewed_light_candidates(self, *, user_id: str) -> tuple[ProcedureRecord, ...]:
        """Read approved private light records within the foreground snapshot limit."""
        owner = validate_user_id(user_id)
        with _STORE_LOCK:
            records = self._load(
                self._private_path(owner),
                expected_scope=ProcedureScope.USER,
                expected_owner=owner,
                max_bytes=_MAX_CONTEXT_STORE_BYTES,
            )
        return tuple(
            record
            for record in records
            if record.reviewed_light is not None
            and record.status is ProcedureStatus.ACTIVE
            and record.approval_required
            and record.approved_by == owner
            and record.approved_at is not None
        )

    @staticmethod
    def _approval_revision(record: ProcedureRecord) -> str:
        return hashlib.sha256(record.model_dump_json().encode("utf-8")).hexdigest()

    def _require_unexpired_review(self, record: ProcedureRecord) -> None:
        if record.expires_at is not None and (
            record.expires_at.utcoffset() is None or record.expires_at <= self._now()
        ):
            raise PermissionError("procedure review has expired")

    def review_approval(
        self, procedure_id: str, *, requester_user_id: str
    ) -> tuple[ProcedureRecord, str]:
        """Return the exact pending snapshot for a trusted owner confirmation."""
        record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
        self._require_owner(record, requester_user_id)
        if (
            record.status is not ProcedureStatus.PENDING_APPROVAL
            or record.risk is ToolRisk.PROHIBITED
        ):
            raise PermissionError("procedure approval is unavailable")
        self._require_unexpired_review(record)
        return record, self._approval_revision(record)

    def approve(
        self,
        procedure_id: str,
        *,
        requester_user_id: str,
        approver_user_id: str,
        confirmed: bool,
        expected_revision: str | None = None,
        require_current_authority: Callable[[ProcedureRecord], None] | None = None,
    ) -> ProcedureRecord:
        """Explicitly activate a risky procedure after owner-bound human approval."""
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            requester = self._require_owner(record, requester_user_id)
            approver = validate_user_id(approver_user_id)
            if approver != requester:
                raise PermissionError("human approval identity must match the approving requester")
            if record.risk is ToolRisk.PROHIBITED:
                raise PermissionError("prohibited procedures cannot be activated")
            if record.status is ProcedureStatus.REVOKED:
                raise PermissionError("revoked procedures cannot be activated")
            if not record.approval_required and record.status is ProcedureStatus.ACTIVE:
                return record
            if record.status is not ProcedureStatus.PENDING_APPROVAL:
                raise PermissionError(
                    "disabled procedures require verified revalidation before approval"
                )
            if not confirmed:
                raise PermissionError("explicit human approval is required")
            if expected_revision != self._approval_revision(record):
                raise PermissionError("current procedure review is required")

            def require_approval_authority() -> None:
                if record.reviewed_light is not None and require_current_authority is None:
                    raise PermissionError("current reviewed light authority is required")
                if require_current_authority is not None:
                    require_current_authority(record)
                self._require_unexpired_review(record)

            require_approval_authority()
            now = self._now()
            updated = record.model_copy(
                update={
                    "status": ProcedureStatus.ACTIVE,
                    "approved_by": approver,
                    "approved_at": now,
                    "disabled_reason": None,
                    "audit_history": record.audit_history
                    + (
                        self._event(
                            timestamp=now,
                            event="human_approval_granted",
                            actor_user_id=approver,
                        ),
                    ),
                }
            )
            return self._replace(
                record,
                updated,
                require_current_authority=require_approval_authority,
            )

    def _disable_record(
        self,
        record: ProcedureRecord,
        *,
        actor_user_id: str,
        reason: str,
        event: str,
        evidence_ref: str | None = None,
    ) -> ProcedureRecord:
        now = self._now()
        updated = record.model_copy(
            update={
                "status": ProcedureStatus.DISABLED,
                "disabled_reason": reason,
                "audit_history": record.audit_history
                + (
                    self._event(
                        timestamp=now,
                        event=event,
                        actor_user_id=actor_user_id,
                        reason=reason,
                        evidence_ref=evidence_ref,
                    ),
                ),
            }
        )
        return self._replace(record, updated)

    def validate_for_execution(
        self,
        procedure_id: str,
        *,
        requester_user_id: str,
        dependency_fingerprint: str,
        version: str,
    ) -> ProcedureRecord:
        """Fail closed when trust evidence is stale, expired, or dependency-drifted."""
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            requester = self._require_owner(record, requester_user_id)
            if record.status is not ProcedureStatus.ACTIVE:
                return record
            if version != record.version:
                return self._disable_record(
                    record,
                    actor_user_id=requester,
                    reason="version_drift",
                    event="disabled_version_drift",
                )
            if dependency_fingerprint != record.dependency_fingerprint:
                return self._disable_record(
                    record,
                    actor_user_id=requester,
                    reason="dependency_drift",
                    event="disabled_dependency_drift",
                )
            now = self._now()
            if record.expires_at is not None and now >= record.expires_at:
                return self._disable_record(
                    record,
                    actor_user_id=requester,
                    reason="expired",
                    event="disabled_expired",
                )
            due_at = record.last_validated_at + timedelta(
                seconds=record.revalidation.revalidate_after_seconds
            )
            if now >= due_at:
                return self._disable_record(
                    record,
                    actor_user_id=requester,
                    reason="revalidation_due",
                    event="disabled_revalidation_due",
                )
            return record

    def can_execute(
        self,
        procedure_id: str,
        *,
        requester_user_id: str,
        dependency_fingerprint: str,
        version: str,
        granted_permissions: Iterable[str],
        available_capabilities: Iterable[str],
    ) -> bool:
        """Return whether current authority and dependencies still permit execution.

        Stored permissions are requirements only; they never become grants.  Current
        permissions and capability availability must be supplied for every execution check.
        """
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            requester = validate_user_id(requester_user_id)
            if record.owner_id != requester:
                # Household sharing permits inspection, not inherited execution authority.
                return False
            if record.status is not ProcedureStatus.ACTIVE:
                return False
            granted = set(granted_permissions)
            required = set(record.required_permissions)
            if "admin" not in granted and not required.issubset(granted):
                return False
            available = set(available_capabilities)
            if not set(record.capabilities).issubset(available):
                return False
            checked = self.validate_for_execution(
                procedure_id,
                requester_user_id=requester,
                dependency_fingerprint=dependency_fingerprint,
                version=version,
            )
            return checked.status is ProcedureStatus.ACTIVE

    def record_execution_outcome(
        self,
        procedure_id: str,
        *,
        requester_user_id: str,
        outcome: ActionLifecycleSnapshot,
        dependency_fingerprint: str,
        version: str,
    ) -> ProcedureRecord:
        """Update trust only from canonical terminal execution evidence."""
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            requester = self._require_owner(record, requester_user_id)
            checked = self.validate_for_execution(
                procedure_id,
                requester_user_id=requester,
                dependency_fingerprint=dependency_fingerprint,
                version=version,
            )
            if checked.status is not ProcedureStatus.ACTIVE:
                return checked
            terminal_evidence = {
                ActionState.VERIFIED,
                ActionState.COMPLETED,
                ActionState.UNVERIFIED,
                ActionState.FAILED,
                ActionState.CANCELLED,
            }
            if outcome.state not in terminal_evidence:
                raise ValueError("procedure execution outcome must be terminal evidence")
            now = self._now()
            if outcome.state is ActionState.VERIFIED:
                updated = checked.model_copy(
                    update={
                        "success_count": checked.success_count + 1,
                        "consecutive_failures": 0,
                        "last_validated_at": now,
                        "expires_at": self._expires_at(now, checked.revalidation),
                        "audit_history": checked.audit_history
                        + (
                            self._event(
                                timestamp=now,
                                event="verified_execution",
                                actor_user_id=requester,
                                evidence_ref=outcome.correlation.verification_id,
                            ),
                        ),
                    }
                )
                return self._replace(checked, updated)

            failure_count = checked.failure_count + 1
            consecutive = checked.consecutive_failures + 1
            audit = checked.audit_history + (
                self._event(
                    timestamp=now,
                    event="execution_not_verified",
                    actor_user_id=requester,
                    reason=outcome.state.value,
                    evidence_ref=outcome.correlation.audit_id,
                ),
            )
            updated = checked.model_copy(
                update={
                    "failure_count": failure_count,
                    "consecutive_failures": consecutive,
                    "audit_history": audit,
                }
            )
            if consecutive >= checked.revalidation.failure_threshold:
                updated = updated.model_copy(
                    update={
                        "status": ProcedureStatus.DISABLED,
                        "disabled_reason": "repeated_failure",
                        "audit_history": updated.audit_history
                        + (
                            self._event(
                                timestamp=now,
                                event="disabled_repeated_failure",
                                actor_user_id=requester,
                                reason="repeated_failure",
                                evidence_ref=outcome.correlation.audit_id,
                            ),
                        ),
                    }
                )
            return self._replace(checked, updated)

    def revalidate(
        self,
        procedure_id: str,
        *,
        requester_user_id: str,
        outcome: ActionLifecycleSnapshot,
        dependency_fingerprint: str,
        version: str | None = None,
    ) -> ProcedureRecord:
        """Reactivate a disabled procedure only after new verified evidence."""
        if outcome.state is not ActionState.VERIFIED:
            raise ProcedurePromotionError("procedure revalidation requires a verified outcome")
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            requester = self._require_owner(record, requester_user_id)
            if record.status is ProcedureStatus.REVOKED:
                raise PermissionError("revoked procedures cannot be revalidated")
            if record.reviewed_light is not None:
                raise ProcedurePromotionError("reviewed lights require new exact workflow evidence")
            now = self._now()
            new_version = version or record.version
            trust_boundary_changed = (
                dependency_fingerprint != record.dependency_fingerprint
                or new_version != record.version
            )
            needs_approval = record.approval_required and (
                record.approved_by is None or trust_boundary_changed
            )
            new_status = (
                ProcedureStatus.PENDING_APPROVAL if needs_approval else ProcedureStatus.ACTIVE
            )
            updated = record.model_copy(
                update={
                    "dependency_fingerprint": dependency_fingerprint,
                    "version": new_version,
                    "status": new_status,
                    "approved_by": None if needs_approval else record.approved_by,
                    "approved_at": None if needs_approval else record.approved_at,
                    "consecutive_failures": 0,
                    "last_validated_at": now,
                    "expires_at": self._expires_at(now, record.revalidation),
                    "disabled_reason": None,
                    "success_count": record.success_count + 1,
                    "audit_history": record.audit_history
                    + (
                        self._event(
                            timestamp=now,
                            event=(
                                "revalidated_pending_approval" if needs_approval else "revalidated"
                            ),
                            actor_user_id=requester,
                            evidence_ref=outcome.correlation.verification_id,
                        ),
                    ),
                }
            )
            return self._replace(record, updated)

    def disable(
        self,
        procedure_id: str,
        *,
        requester_user_id: str,
        reason: str = "user_disabled",
    ) -> ProcedureRecord:
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            requester = self._require_owner(record, requester_user_id)
            if record.status is ProcedureStatus.REVOKED:
                return record
            return self._disable_record(
                record,
                actor_user_id=requester,
                reason=reason,
                event="disabled_by_owner",
            )

    def revoke(
        self,
        procedure_id: str,
        *,
        requester_user_id: str,
        reason: str = "user_revoked",
    ) -> ProcedureRecord:
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            requester = self._require_owner(record, requester_user_id)
            now = self._now()
            updated = record.model_copy(
                update={
                    "status": ProcedureStatus.REVOKED,
                    "disabled_reason": reason,
                    "audit_history": record.audit_history
                    + (
                        self._event(
                            timestamp=now,
                            event="revoked_by_owner",
                            actor_user_id=requester,
                            reason=reason,
                        ),
                    ),
                }
            )
            return self._replace(record, updated)

    def delete(self, procedure_id: str, *, requester_user_id: str) -> None:
        with _STORE_LOCK:
            record = self._visible_record(procedure_id, requester_user_id=requester_user_id)
            self._require_owner(record, requester_user_id)
            path = self._path_for_record(record)
            expected_owner = record.owner_id if record.scope is ProcedureScope.USER else None
            with self._store_transaction(path):
                records = self._load(
                    path,
                    expected_scope=record.scope,
                    expected_owner=expected_owner,
                )
                if record not in records:
                    raise ProcedureStoreError("procedure changed before it could be deleted")
                records.remove(record)
                self._write(path, records)


__all__ = [
    "ProcedureAuditEvent",
    "ProcedureDefinition",
    "ProcedurePromotionError",
    "ProcedureProvenance",
    "ProcedureRecord",
    "ProcedureRevalidationPolicy",
    "ProcedureScope",
    "ProcedureStatus",
    "ProcedureStoreError",
    "ProceduralMemory",
]
