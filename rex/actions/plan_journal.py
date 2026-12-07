"""Durable per-owner journal for typed plan steps (PERF-02).

The journal makes resuming a typed plan after a Core restart truthful:

* A step is claimed (``dispatching``) in a committed transaction before its tool
  is called, and settled with its canonical outcome afterwards.
* A settled mutation replays its status without dispatching again. A settled read
  is fetched again under current policy and must match its recorded fingerprint.
* A mutation that was claimed but never settled (Core stopped mid-call) is
  reported as attempted and unverified and is never retried automatically.
  The same applies to a mutation whose recorded outcome was unverified, failed
  after its handler ran, or ran and then asked for confirmation.
* Reads that did not succeed may run again; they have no effects.
* A resumed plan must match the recorded owner and plan fingerprint, and a
  replayed step must match the recorded argument digest.

The journal stores private plan documents and read fingerprints under the
owner's data folder. It cannot make external providers idempotent.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from rex.actions.lifecycle import (
    ActionState,
    has_matching_action_evidence,
    lifecycle_from_legacy_status,
)
from rex.actions.typed_plan import (
    READ_REVALIDATED_STAGE,
    Condition,
    Reference,
    StepStatus,
    TypedPlan,
)
from rex.file_transactions import is_redirected_path
from rex.runtime.cancellation import TurnCancelledError
from rex.tools.execution import ToolOperation
from rex.tools.protocol import ToolResult

JOURNAL_SCHEMA_VERSION = 3
MAX_READ_FINGERPRINT_BYTES = 262_144
INTERRUPTED_DETAIL = "Core stopped while this step was running; its outcome is unknown"
CHANGED_ARGS_DETAIL = "The step's arguments changed since its recorded attempt"
CHANGED_READ_DETAIL = "The earlier read could not be confirmed with current data"
OWNER_MISMATCH_DETAIL = "The plan journal belongs to another owner"

_LEGACY_STATUS = {
    ActionState.VERIFIED.value: "verified",
    ActionState.COMPLETED.value: "completed",
    ActionState.UNVERIFIED.value: "attempted_unverified",
    ActionState.FAILED.value: "failed",
    ActionState.CANCELLED.value: "cancelled",
}


class PlanJournalConflict(RuntimeError):
    """The plan ID is already recorded for another owner or another plan."""


class PlanJournalPathError(RuntimeError):
    """The journal path is not where the owner's private storage expects it."""


def _canonical(value: Any) -> Any:
    if isinstance(value, Reference):
        return {"$ref": [value.step_id, list(value.path)]}
    if isinstance(value, Condition):
        return {"ref": _canonical(value.ref), "op": value.op, "value": _canonical(value.value)}
    if isinstance(value, Mapping):
        return {str(key): _canonical(item) for key, item in sorted(value.items())}
    if isinstance(value, list | tuple):
        return [_canonical(item) for item in value]
    return value


def _digest(value: Any) -> str:
    encoded = json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _read_fingerprint(output: Any) -> str | None:
    try:
        encoded = json.dumps(output, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None
    data = encoded.encode("utf-8")
    if len(data) > MAX_READ_FINGERPRINT_BYTES:
        return None
    return hashlib.sha256(data).hexdigest()


def plan_fingerprint(plan: TypedPlan) -> str:
    """Digest of everything that decides what a compiled plan does."""
    if plan.graph is None:
        raise ValueError("The plan must be compiled before it is journaled")
    return _digest(
        {
            "objective": plan.objective,
            "deadline": plan.deadline_seconds,
            "execution": [
                {
                    "action": node.action_id,
                    "operation": node.operation.value,
                    "confirmation": node.confirmation_required,
                    "verification": node.verification_required,
                    "resources": node.conflict_keys,
                }
                for node in plan.graph.nodes
            ],
            "steps": [
                {
                    "id": step.step_id,
                    "tool": step.tool,
                    "args": step.args,
                    "deps": list(step.dependencies),
                    "when": list(step.when),
                    "requires": list(step.requires),
                }
                for step in plan.steps
            ],
        }
    )


def default_journal_path(user_id: str) -> Path:
    """The owner's private journal location, checked against redirection."""
    from rex.runtime_paths import user_data_dir, user_data_path

    root = user_data_dir(user_id).resolve(strict=False)
    path = user_data_path(user_id, "plans", "journal.sqlite3")
    if not path.is_relative_to(root):
        raise PlanJournalPathError("plan journal path leaves the owner's storage")
    return path


@dataclass(frozen=True)
class StepRecord:
    phase: str
    state: str | None
    handler_ran: bool
    args_digest: str
    read_fingerprint: str | None
    detail: str | None


@dataclass(frozen=True)
class RecordedPlanOutcome:
    plan_reference: str
    recorded_at: float
    status: StepStatus


def recent_plan_outcomes(
    owner_user_id: str, require_access: Callable[[], None]
) -> tuple[RecordedPlanOutcome, ...]:
    """Read at most ten recorded step outcomes without opening the journal for writes."""
    outcomes = []
    for plan_id, updated_at, phase, state, handler_ran in _recent_plan_rows(
        owner_user_id, require_access
    ):
        if phase == "dispatching" or (handler_ran and state == ActionState.PLANNED.value):
            status = StepStatus.UNVERIFIED
        elif state == ActionState.PLANNED.value:
            status = StepStatus.BLOCKED
        else:
            status = StepStatus(_LEGACY_STATUS.get(state or "", "attempted_unverified"))
        outcomes.append(RecordedPlanOutcome(_plan_reference(plan_id), updated_at, status))
    return tuple(outcomes)


def _plan_reference(plan_id: str) -> str:
    return _digest(plan_id)[:12]


def resolve_recent_plan_reference(
    owner_user_id: str, reference: str, require_access: Callable[[], None]
) -> str | None:
    """Resolve only a unique reference from the owner's bounded recovery history."""
    if not re.fullmatch(r"[a-f0-9]{12}", reference):
        return None
    matches = {
        row[0]
        for row in _recent_plan_rows(owner_user_id, require_access)
        if _plan_reference(row[0]) == reference
    }
    return matches.pop() if len(matches) == 1 else None


def _recent_plan_rows(
    owner_user_id: str, require_access: Callable[[], None]
) -> list[tuple[str, float, str, str | None, int]]:
    from rex.runtime_paths import user_data_dir

    require_access()
    owner_dir = user_data_dir(owner_user_id)
    path = owner_dir / "plans" / "journal.sqlite3"

    def check_storage() -> None:
        for entry in (
            owner_dir,
            path.parent,
            path,
            *(path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm")),
        ):
            if is_redirected_path(entry):
                raise PlanJournalPathError("plan history storage is redirected")

    check_storage()
    try:
        file_info = path.lstat()
    except FileNotFoundError:
        require_access()
        return []
    if not stat.S_ISREG(file_info.st_mode):
        raise PlanJournalPathError("plan history storage is not a regular file")

    require_access()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
        check_storage()
        require_access()
        rows = db.execute(
            "SELECT s.plan_id, s.updated_at, s.phase, s.state, s.handler_ran"
            " FROM steps AS s JOIN plans AS p USING (plan_id)"
            " WHERE p.owner = ? AND p.schema_version = ?"
            " ORDER BY s.updated_at DESC, s.rowid DESC LIMIT 10",
            (owner_user_id, JOURNAL_SCHEMA_VERSION),
        ).fetchall()
    check_storage()
    require_access()
    return rows


class PlanJournal:
    """SQLite journal for one owner's typed plans."""

    def __init__(self, path: Path | str, *, owner_user_id: str) -> None:
        from rex.identity import validate_user_id

        self._owner = validate_user_id(owner_user_id)
        self._path = Path(os.path.abspath(path))
        self._path.parent.mkdir(parents=True, exist_ok=True)
        actual = self._path.parent.resolve(strict=True)
        if os.path.normcase(str(actual)) != os.path.normcase(str(self._path.parent)):
            raise PlanJournalPathError("plan journal folder was redirected")
        self._lock = threading.Lock()
        with closing(self._connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS plans (plan_id TEXT PRIMARY KEY, owner TEXT NOT NULL,"
                " fingerprint TEXT NOT NULL, schema_version INTEGER NOT NULL,"
                " created_at REAL NOT NULL, document_json TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS steps (plan_id TEXT NOT NULL, step_id TEXT NOT NULL,"
                " phase TEXT NOT NULL CHECK (phase IN ('dispatching', 'settled')),"
                " state TEXT, handler_ran INTEGER NOT NULL DEFAULT 0, args_digest TEXT NOT NULL,"
                " output_json TEXT, detail TEXT, updated_at REAL NOT NULL,"
                " PRIMARY KEY (plan_id, step_id),"
                " FOREIGN KEY (plan_id) REFERENCES plans(plan_id))"
            )

    @property
    def owner(self) -> str:
        return self._owner

    def _connect(self) -> sqlite3.Connection:
        if self._path.is_symlink():
            raise PlanJournalPathError("plan journal file is a link")
        db = sqlite3.connect(self._path, timeout=10.0, isolation_level=None)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def begin(self, plan: TypedPlan, document: Mapping[str, Any] | None = None) -> None:
        """Record a new plan or confirm a resumed one matches exactly.

        ``document`` is the validated plan document, kept so a resume can
        recompile the same plan without asking a model again.
        """
        fingerprint = plan_fingerprint(plan)
        document_json = (
            None
            if document is None
            else json.dumps(document, allow_nan=False, sort_keys=True, separators=(",", ":"))
        )
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT owner, fingerprint, schema_version FROM plans WHERE plan_id = ?",
                    (plan.plan_id,),
                ).fetchone()
                if row is None:
                    db.execute(
                        "INSERT INTO plans VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            plan.plan_id,
                            self._owner,
                            fingerprint,
                            JOURNAL_SCHEMA_VERSION,
                            time.time(),
                            document_json,
                        ),
                    )
                elif row[0] != self._owner:
                    raise PlanJournalConflict(OWNER_MISMATCH_DETAIL)
                elif row[2] != JOURNAL_SCHEMA_VERSION:
                    raise PlanJournalConflict("The plan was saved with an older recovery format")
                elif row[1] != fingerprint:
                    raise PlanJournalConflict("The plan ID is recorded for a different plan")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def claim(
        self, plan_id: str, step_id: str, args_digest: str, operation: ToolOperation
    ) -> StepRecord | None:
        """Claim a step for dispatch, or return the record that must be replayed.

        ``None`` means the caller now holds the claim and must call ``settle``.
        """
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                owner = db.execute(
                    "SELECT owner, schema_version FROM plans WHERE plan_id = ?", (plan_id,)
                ).fetchone()
                if owner is None or owner[0] != self._owner:
                    raise PlanJournalConflict(OWNER_MISMATCH_DETAIL)
                if owner[1] != JOURNAL_SCHEMA_VERSION:
                    raise PlanJournalConflict("The plan was saved with an older recovery format")
                row = db.execute(
                    "SELECT phase, state, handler_ran, args_digest, output_json, detail"
                    " FROM steps WHERE plan_id = ? AND step_id = ?",
                    (plan_id, step_id),
                ).fetchone()
                record = None if row is None else StepRecord(row[0], row[1], bool(row[2]), *row[3:])
                if record is not None and (
                    record.args_digest != args_digest or not _may_dispatch_again(record, operation)
                ):
                    db.execute("COMMIT")
                    return record
                db.execute(
                    "INSERT INTO steps (plan_id, step_id, phase, args_digest, updated_at)"
                    " VALUES (?, ?, 'dispatching', ?, ?)"
                    " ON CONFLICT (plan_id, step_id) DO UPDATE SET phase = 'dispatching',"
                    " state = NULL, handler_ran = 0, args_digest = excluded.args_digest,"
                    " output_json = NULL, detail = NULL, updated_at = excluded.updated_at",
                    (plan_id, step_id, args_digest, time.time()),
                )
                db.execute("COMMIT")
                return None
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def settle(
        self, plan_id: str, step_id: str, result: ToolResult, operation: ToolOperation
    ) -> None:
        lifecycle = result.lifecycle
        action_id = f"{plan_id}:{step_id}"
        handler_ran = "execution" in tuple(result.stages or ())
        detail = None
        if not has_matching_action_evidence(
            lifecycle, result.status, action_id=action_id, plan_id=plan_id
        ):
            state = ActionState.UNVERIFIED
            handler_ran = operation is ToolOperation.MUTATION
            detail = "Tool result lacks matching action evidence"
        else:
            if lifecycle is None:
                lifecycle = lifecycle_from_legacy_status(
                    result.status, action_id=action_id, plan_id=plan_id
                )
            state = lifecycle.state
            if operation is ToolOperation.MUTATION:
                handler_ran |= any(
                    transition.state is ActionState.ATTEMPTED
                    for transition in lifecycle.transitions
                )
                if state is ActionState.COMPLETED:
                    state = ActionState.UNVERIFIED
                if state is ActionState.PLANNED and handler_ran:
                    state = ActionState.UNVERIFIED
                if result.lifecycle is None:
                    # A bare result cannot prove that the provider was never called.
                    state = ActionState.UNVERIFIED
                    handler_ran = True
        # Reuse the existing column on disk. Version three rows store a digest
        # here instead of a provider response. Older rows are never resumed.
        read_fingerprint = (
            _read_fingerprint(result.output)
            if operation is ToolOperation.READ and state is ActionState.COMPLETED
            else None
        )
        with self._lock, closing(self._connect()) as db:
            db.execute(
                "UPDATE steps SET phase = 'settled', state = ?, handler_ran = ?, output_json = ?,"
                " detail = ?, updated_at = ? WHERE plan_id = ? AND step_id = ?",
                (
                    state.value,
                    int(handler_ran),
                    read_fingerprint,
                    detail,
                    time.time(),
                    plan_id,
                    step_id,
                ),
            )

    def recorded_document(self, plan_id: str) -> tuple[dict[str, Any], str] | None:
        """This owner's stored plan document and fingerprint, if any."""
        with self._lock, closing(self._connect()) as db:
            row = db.execute(
                "SELECT document_json, fingerprint, schema_version"
                " FROM plans WHERE plan_id = ? AND owner = ?",
                (plan_id, self._owner),
            ).fetchone()
        if row is None:
            return None
        if row[2] != JOURNAL_SCHEMA_VERSION:
            raise PlanJournalConflict("The plan was saved with an older recovery format")
        if row[0] is None:
            return None
        return json.loads(row[0]), row[1]

    def recorded_mutation(self, plan_id: str, step_id: str, args_digest: str) -> StepRecord | None:
        """Read a decision that cannot issue another mutation claim."""
        with self._lock, closing(self._connect()) as db:
            row = db.execute(
                "SELECT phase, state, handler_ran, args_digest, output_json, detail"
                " FROM steps JOIN plans USING (plan_id)"
                " WHERE plan_id = ? AND step_id = ? AND owner = ? AND schema_version = ?",
                (plan_id, step_id, self._owner, JOURNAL_SCHEMA_VERSION),
            ).fetchone()
        if row is None:
            return None
        record = StepRecord(row[0], row[1], bool(row[2]), *row[3:])
        if record.args_digest != args_digest or not _may_dispatch_again(
            record, ToolOperation.MUTATION
        ):
            return record
        return None

    def uncertain_steps(self, plan: TypedPlan) -> frozenset[str]:
        """Return unresolved mutation step IDs even if a dependency now blocks them."""
        return self.write_progress(plan)[1]

    def write_progress(self, plan: TypedPlan) -> tuple[frozenset[str], frozenset[str]]:
        """Return independently verified and uncertain writes for this saved plan."""
        if plan.graph is None:
            return frozenset(), frozenset()
        write_steps = {
            node.action_id.removeprefix(f"{plan.plan_id}:")
            for node in plan.graph.nodes
            if node.operation is ToolOperation.MUTATION
        }
        if not write_steps:
            return frozenset(), frozenset()
        with self._lock, closing(self._connect()) as db:
            rows = db.execute(
                "SELECT steps.step_id, phase, state FROM steps JOIN plans USING (plan_id)"
                " WHERE plan_id = ? AND owner = ? AND schema_version = ?"
                " AND (phase = 'dispatching' OR state IN (?, ?))",
                (
                    plan.plan_id,
                    self.owner,
                    JOURNAL_SCHEMA_VERSION,
                    ActionState.UNVERIFIED.value,
                    ActionState.VERIFIED.value,
                ),
            ).fetchall()
        return (
            frozenset(
                step_id
                for step_id, phase, state in rows
                if step_id in write_steps and phase == "settled" and state == ActionState.VERIFIED
            ),
            frozenset(
                step_id
                for step_id, phase, state in rows
                if step_id in write_steps
                and (phase == "dispatching" or state == ActionState.UNVERIFIED)
            ),
        )

    def forget(self, plan_id: str) -> None:
        """Delete one of this owner's plans and its recorded outputs."""
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "DELETE FROM steps WHERE plan_id IN"
                    " (SELECT plan_id FROM plans WHERE plan_id = ? AND owner = ?)",
                    (plan_id, self._owner),
                )
                db.execute(
                    "DELETE FROM plans WHERE plan_id = ? AND owner = ?", (plan_id, self._owner)
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise


def _may_dispatch_again(record: StepRecord, operation: ToolOperation) -> bool:
    if operation is ToolOperation.READ:
        # Reads have no effects: only a successful recorded read is replayed.
        return not (
            record.phase == "settled"
            and record.state in {ActionState.COMPLETED.value, ActionState.VERIFIED.value}
        )
    if record.phase == "dispatching" or record.handler_ran:
        return False
    # A mutation that never reached its handler (denied, needed confirmation,
    # cancelled before dispatch) may be attempted again under current policy.
    return record.state in {ActionState.FAILED.value, ActionState.PLANNED.value, None}


class JournaledDispatcher:
    """Dispatcher wrapper that claims, settles and replays typed plan steps."""

    def __init__(
        self,
        inner: Any,
        journal: PlanJournal,
        *,
        operation_resolver: Any,
        revalidate_changed_reads: bool = False,
    ) -> None:
        self._inner = inner
        self._journal = journal
        self._operation_resolver = operation_resolver
        self._revalidate_changed_reads = revalidate_changed_reads

    def replay_mutation(
        self, name: str, args: dict[str, Any], context: dict[str, Any]
    ) -> ToolResult | None:
        """Recover an existing receipt without authorizing or calling the tool."""
        plan_id = context["plan_id"]
        request_id = context["request_id"]
        if context.get("user_id") != self._journal.owner or not request_id.startswith(
            f"{plan_id}:"
        ):
            raise PlanJournalConflict(OWNER_MISMATCH_DETAIL)
        step_id = request_id[len(plan_id) + 1 :]
        args_digest = _digest({"tool": name, "args": args})
        record = self._journal.recorded_mutation(plan_id, step_id, args_digest)
        return None if record is None else _replay(record, args_digest, request_id, plan_id)

    def dispatch(
        self, name: str, args: dict[str, Any], context: dict[str, Any] | None = None
    ) -> ToolResult:
        ambient = dict(context or {})
        request_id = str(ambient.get("request_id") or "")
        plan_id = str(ambient.get("plan_id") or "")
        if ambient.get("user_id") != self._journal.owner:
            return ToolResult(
                success=False, status="denied", error=OWNER_MISMATCH_DETAIL, request_id=request_id
            )
        if not plan_id or not request_id.startswith(f"{plan_id}:"):
            return ToolResult(
                success=False,
                status="denied",
                error="Journaled dispatch requires a plan step",
                request_id=request_id,
            )
        step_id = request_id[len(plan_id) + 1 :]
        operation = ToolOperation(self._operation_resolver(name))
        args_digest = _digest({"tool": name, "args": args})
        try:
            record = self._journal.claim(plan_id, step_id, args_digest, operation)
        except PlanJournalConflict as exc:
            return ToolResult(success=False, status="denied", error=str(exc), request_id=request_id)
        if record is not None and (
            operation is ToolOperation.MUTATION or record.args_digest != args_digest
        ):
            return _replay(record, args_digest, request_id, plan_id)
        try:
            result: ToolResult = self._inner.dispatch(name, args, context)
            if record is not None:
                return _recheck_read(
                    result, record, revalidate_changed_reads=self._revalidate_changed_reads
                )
            self._journal.settle(plan_id, step_id, result, operation)
        except Exception as exc:
            # The claim is already durable. An exception cannot tell us whether
            # a mutation reached its provider, so keep the claim for recovery.
            if operation is ToolOperation.MUTATION:
                return _replay(
                    StepRecord("dispatching", None, False, args_digest, None, None),
                    args_digest,
                    request_id,
                    plan_id,
                )
            if isinstance(exc, TurnCancelledError):
                raise
            return ToolResult(
                success=False, status="failed", error="The read could not be recorded"
            )
        return result


def _recheck_read(
    result: ToolResult, record: StepRecord, *, revalidate_changed_reads: bool
) -> ToolResult:
    if not result.success:
        return result
    current_fingerprint = _read_fingerprint(result.output)
    if record.read_fingerprint is not None and current_fingerprint is not None:
        if record.read_fingerprint == current_fingerprint:
            return result
        if revalidate_changed_reads:
            # Feed only this fresh observation to the original typed graph.
            # The recorded fingerprint and all existing write receipts stay intact.
            return replace(result, stages=(*tuple(result.stages or ()), READ_REVALIDATED_STAGE))
    return ToolResult(
        success=False, status="failed", detail=CHANGED_READ_DETAIL, stages=("journal_recheck",)
    )


def _replay(record: StepRecord, args_digest: str, request_id: str, plan_id: str) -> ToolResult:
    detail: str | None
    if record.args_digest != args_digest:
        status, detail = "failed", CHANGED_ARGS_DETAIL
    elif record.phase == "dispatching":
        status, detail = "attempted_unverified", INTERRUPTED_DETAIL
    else:
        state = record.state or ActionState.UNVERIFIED.value
        if state == ActionState.PLANNED.value:
            # The handler ran and asked for confirmation: its effect is unknown.
            state = ActionState.UNVERIFIED.value
        status = _LEGACY_STATUS.get(state, "attempted_unverified")
        detail = record.detail
    lifecycle = lifecycle_from_legacy_status(status, action_id=request_id, plan_id=plan_id)
    return ToolResult(
        success=lifecycle.success,
        status=status,
        detail=detail,
        request_id=request_id,
        stages=("journal_replay",),
        lifecycle=lifecycle,
    )


__all__ = [
    "CHANGED_ARGS_DETAIL",
    "INTERRUPTED_DETAIL",
    "JOURNAL_SCHEMA_VERSION",
    "JournaledDispatcher",
    "PlanJournal",
    "PlanJournalConflict",
    "PlanJournalPathError",
    "StepRecord",
    "default_journal_path",
    "plan_fingerprint",
    "recent_plan_outcomes",
    "resolve_recent_plan_reference",
]
