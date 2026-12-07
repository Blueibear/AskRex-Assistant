"""Bounded local rehearsal of owner-scoped memory consolidation."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from datetime import datetime
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from rex import memory
from rex.context.source_policy import ContextSourcePolicyStore
from rex.file_transactions import FileLockTimeoutError, atomic_write_text, file_transaction
from rex.identity import validate_user_id
from rex.memory import (
    _LONG_TERM_MEMORY_FILENAME,
    LongTermMemory,
    MemoryEntry,
    _check_snapshot_path,
    _expected_snapshot_path,
    _private_memory_path,
)
from rex.runtime.foreground import ForegroundActivity, ForegroundIdleWindow
from rex.runtime.turn_engine import capture_turn_idle
from rex.scheduler import DREAMING_JOB_ID, ScheduledJob, ScheduledJobDeferred, Scheduler

_BATCH_SIZE = 32
_MAX_RECORDS = 10_000
_MAX_CHECKPOINT_BYTES = 1024 * 1024
_CHECKPOINT_FILENAME = "dreaming_checkpoint.json"
_TIME_BUDGET_SECONDS = 1.0
_EMPTY_PREFIX_DIGEST = sha256(b"").hexdigest()
_batch_lock = Lock()
_logger = logging.getLogger(__name__)

DreamBatchResult = Literal["deferred", "unavailable", "unchanged", "advanced", "complete"]
_Digest = Annotated[str, Field(pattern=r"\A[0-9a-f]{64}\z")]
_Position = Annotated[int, Field(ge=0, lt=_MAX_RECORDS)]


class _Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    owner_user_id: str
    policy_revision: Annotated[int, Field(ge=0)] | None = None
    snapshot_digest: _Digest
    cursor: Annotated[int, Field(ge=0, le=_MAX_RECORDS)] = 0
    prefix_digest: _Digest | None = None
    scanned_at: Annotated[datetime, AwareDatetime] | None = None
    refresh_at: Annotated[datetime, AwareDatetime] | None = None
    first_occurrences: dict[_Digest, _Position] = Field(
        default_factory=dict, max_length=_MAX_RECORDS
    )
    # Ordered pairs of zero-based source rows, valid only for this exact snapshot.
    duplicate_links: list[tuple[_Position, _Position]] = Field(
        default_factory=list, max_length=_MAX_RECORDS
    )


class _Deferred(Exception):
    pass


def install_resident_dreaming(
    scheduler: Scheduler,
    *,
    owner_user_id: str,
    foreground: ForegroundActivity,
    is_stopping: Callable[[], bool],
    source_policy_store: ContextSourcePolicyStore | None = None,
) -> None:
    """Bind an explicitly selected rehearsal owner to the resident scheduler."""
    owner = validate_user_id(owner_user_id)
    store = source_policy_store if source_policy_store is not None else ContextSourcePolicyStore()
    if not scheduler.bind_resident_dreaming(owner):
        _logger.warning("The resident memory rehearsal schedule could not be bound")
        return

    def poll(occurrence: ScheduledJob) -> None:
        def is_current() -> bool:
            if is_stopping() or not scheduler.resident_occurrence_is_current(occurrence):
                return False
            # The scheduler reads its persisted occurrence, which can overlap shutdown.
            return not is_stopping()

        @contextmanager
        def hold_occurrence() -> Iterator[bool]:
            if is_stopping():
                yield False
                return
            with scheduler.hold_resident_occurrence(occurrence) as current:
                yield current and not is_stopping()

        if not occurrence.is_resident_dreaming_for(owner) or not is_current():
            raise ScheduledJobDeferred()
        if store.get_dreaming_consent(owner) is None:
            return
        idle = foreground.capture_idle()
        if idle is None:
            raise ScheduledJobDeferred()
        result = run_dreaming_batch(
            user_id=owner,
            is_current_owner=is_current,
            is_runtime_idle=idle,
            source_policy_store=store,
            hold_current_occurrence=hold_occurrence,
        )
        if result == "deferred":
            raise ScheduledJobDeferred()
        if result == "unavailable":
            raise RuntimeError("Private memory rehearsal unavailable")

    scheduler.register_callback(DREAMING_JOB_ID, poll)


def _read_checkpoint(
    path: Path, expected: Path, *, require_current_access: Callable[[], None]
) -> bytes | None:
    _check_snapshot_path(path, expected)
    require_current_access()
    _check_snapshot_path(path, expected)
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_CHECKPOINT_BYTES + 1)
    except FileNotFoundError:
        _check_snapshot_path(path, expected)
        return None
    _check_snapshot_path(path, expected)
    if len(raw) > _MAX_CHECKPOINT_BYTES:
        raise ValueError("dreaming checkpoint is too large")
    return raw


def _extend_prefix(digest: str, row: object) -> str:
    encoded = json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(bytes.fromhex(digest) + encoded.encode("ascii")).hexdigest()


def reset_dreaming_checkpoint(
    *,
    user_id: str,
    source_policy_store: ContextSourcePolicyStore,
    check_owner: Callable[[], None] | None = None,
) -> None:
    """Clear an owner's derived progress while rehearsal consent is off."""
    owner = validate_user_id(user_id)
    if check_owner is not None:
        check_owner()
    path = _private_memory_path(owner) / _CHECKPOINT_FILENAME
    expected = _expected_snapshot_path(path, canonical=True)
    _check_snapshot_path(path, expected)
    with ExitStack() as holds:
        holds.enter_context(file_transaction(path, timeout=0))
        if check_owner is not None:
            check_owner()
        consent = holds.enter_context(source_policy_store.hold_dreaming_consent(owner))
        if consent is not None:
            raise ValueError("Turn off private memory rehearsal before clearing saved progress.")
        _check_snapshot_path(path, expected)
        if check_owner is not None:
            check_owner()
        path.unlink(missing_ok=True)
        _check_snapshot_path(path, expected)
        try:
            path.lstat()
        except FileNotFoundError:
            return
        raise OSError("Could not verify private memory rehearsal reset")


def run_dreaming_batch(
    *,
    user_id: str,
    is_current_owner: Callable[[], bool],
    is_runtime_idle: Callable[[], bool],
    source_policy_store: ContextSourcePolicyStore | None = None,
    hold_current_occurrence: Callable[[], AbstractContextManager[bool]] | None = None,
) -> DreamBatchResult:
    """Scan one small batch for exact duplicates with zero model or tool use.

    The trusted caller must confirm current owner and runtime idle independently.
    Any foreground turn in this process also retires the captured idle window.
    Pass the captured ForegroundIdleWindow directly to order publication against
    cooperating processes. Plain callbacks remain available for local rehearsals.
    The checkpoint is derived data for this snapshot only. No prompt uses it.
    """
    if not _batch_lock.acquire(blocking=False):
        return "deferred"
    try:
        owner = validate_user_id(user_id)
        deadline = monotonic() + _TIME_BUDGET_SECONDS
        turn_idle = capture_turn_idle()
        if turn_idle is None:
            return "deferred"
        store = (
            source_policy_store if source_policy_store is not None else ContextSourcePolicyStore()
        )

        def locally_idle_within_budget() -> bool:
            return turn_idle() and monotonic() < deadline

        def require_idle_owner() -> None:
            if (
                not locally_idle_within_budget()
                or is_current_owner() is not True
                or not locally_idle_within_budget()
                or is_runtime_idle() is not True
                or not locally_idle_within_budget()
            ):
                raise _Deferred

        require_idle_owner()
        consent = store.get_dreaming_consent(owner)
        if consent is None:
            return "deferred"

        def require_authority() -> None:
            require_idle_owner()
            if store.get_dreaming_consent(owner) != consent:
                raise _Deferred
            require_idle_owner()

        require_authority()
        raw = LongTermMemory._read_context_snapshot(
            user_id=owner, require_current_access=require_authority
        )
        require_authority()
        if raw is None:
            return "unchanged"
        digest = sha256(raw).hexdigest()
        memory_path = _private_memory_path(owner)
        source = memory_path / _LONG_TERM_MEMORY_FILENAME
        source_expected = _expected_snapshot_path(source, canonical=True)
        path = memory_path / _CHECKPOINT_FILENAME
        expected = _expected_snapshot_path(path, canonical=True)
        _check_snapshot_path(path, expected)
        with file_transaction(path, timeout=0):
            raw_checkpoint = _read_checkpoint(
                path, expected, require_current_access=require_authority
            )
            require_authority()
            checkpoint = (
                _Checkpoint.model_validate_json(raw_checkpoint, strict=True)
                if raw_checkpoint is not None
                else None
            )
            if checkpoint is not None and checkpoint.owner_user_id != owner:
                raise ValueError("invalid dreaming checkpoint owner")
            rows = LongTermMemory._context_snapshot_rows(raw)
            if len(rows) > _MAX_RECORDS:
                raise ValueError("invalid dreaming snapshot size")
            now = memory._utc_now()

            def require_freshness(refresh_at: datetime | None) -> None:
                current = memory._utc_now()
                if current < now or (refresh_at is not None and current >= refresh_at):
                    raise _Deferred

            if checkpoint is not None and (
                checkpoint.policy_revision != consent.policy_revision
                or checkpoint.prefix_digest is None
                or checkpoint.scanned_at is None
                or now < checkpoint.scanned_at
                or (checkpoint.refresh_at is not None and now >= checkpoint.refresh_at)
            ):
                # A processed prefix only applies while its eligibility window holds.
                checkpoint = None
            if checkpoint is not None and checkpoint.snapshot_digest != digest:
                # A new snapshot can reuse only an identical processed prefix.
                if checkpoint.cursor > len(rows):
                    checkpoint = None
                else:
                    observed_prefix = _EMPTY_PREFIX_DIGEST
                    for position in range(checkpoint.cursor):
                        # Checking the cross-process lease can require filesystem
                        # I/O. Poll once per batch while rehashing the old prefix.
                        if position % _BATCH_SIZE == 0:
                            require_idle_owner()
                        observed_prefix = _extend_prefix(observed_prefix, rows[position])
                    require_idle_owner()
                    if checkpoint.prefix_digest != observed_prefix:
                        checkpoint = None
            if checkpoint is None:
                checkpoint = _Checkpoint(
                    owner_user_id=owner,
                    policy_revision=consent.policy_revision,
                    snapshot_digest=digest,
                    prefix_digest=_EMPTY_PREFIX_DIGEST,
                )
            if checkpoint.cursor > len(rows):
                raise ValueError("invalid dreaming cursor")
            first_positions = set(checkpoint.first_occurrences.values())
            if (
                len(first_positions) != len(checkpoint.first_occurrences)
                or any(position >= checkpoint.cursor for position in first_positions)
                or any(
                    first not in first_positions or not first < second < checkpoint.cursor
                    for first, second in checkpoint.duplicate_links
                )
                or any(left[1] >= right[1] for left, right in pairwise(checkpoint.duplicate_links))
            ):
                raise ValueError("invalid dreaming checkpoint positions")
            if checkpoint.cursor == len(rows) and checkpoint.snapshot_digest == digest:
                require_authority()
                require_freshness(checkpoint.refresh_at)
                return "unchanged"

            end = min(checkpoint.cursor + _BATCH_SIZE, len(rows))
            prefix = checkpoint.prefix_digest
            assert prefix is not None
            refresh_at = checkpoint.refresh_at
            for position in range(checkpoint.cursor, end):
                require_idle_owner()
                row = rows[position]
                prefix = _extend_prefix(prefix, row)
                entry = MemoryEntry.model_validate(row)
                if entry.expires_at is not None or "created_at" not in entry.model_fields_set:
                    # Keep time-limited data out of durable derived state. A default
                    # creation timestamp also cannot anchor saved progress.
                    continue
                if not entry.is_context_eligible(now=now):
                    created = entry.created_at
                    if (
                        entry.is_context_eligible(now=created)
                        and created > now
                        and (refresh_at is None or created < refresh_at)
                    ):
                        refresh_at = created
                    continue
                normalized = json.dumps(
                    [entry.category, entry.content], sort_keys=True, allow_nan=False
                )
                fingerprint = sha256(normalized.encode("utf-8")).hexdigest()
                first = checkpoint.first_occurrences.setdefault(fingerprint, position)
                if first != position:
                    checkpoint.duplicate_links.append((first, position))
            checkpoint.cursor = end
            checkpoint.snapshot_digest = digest
            checkpoint.prefix_digest = prefix
            checkpoint.scanned_at = now
            checkpoint.refresh_at = refresh_at
            serialized = checkpoint.model_dump_json()
            if len(serialized) > _MAX_CHECKPOINT_BYTES:
                raise ValueError("dreaming checkpoint is too large")

            require_authority()
            with ExitStack() as commit:

                def before_replace() -> None:
                    # Stage the derived write first, then hold the canonical source
                    # transaction through replacement so writers cannot overtake it.
                    require_authority()
                    _check_snapshot_path(source, source_expected)
                    commit.enter_context(file_transaction(source, timeout=0))
                    _check_snapshot_path(source, source_expected)
                    current_source = LongTermMemory._read_context_snapshot(
                        user_id=owner, require_current_access=require_authority
                    )
                    require_authority()
                    if current_source != raw:
                        raise _Deferred
                    _check_snapshot_path(path, expected)
                    require_authority()
                    if commit.enter_context(store.hold_dreaming_consent(owner)) != consent:
                        raise _Deferred
                    # Reading consent under its lock can outlast the owner or
                    # an external idle observation. Recheck before admission locks.
                    require_idle_owner()
                    _check_snapshot_path(source, source_expected)
                    _check_snapshot_path(path, expected)
                    if hold_current_occurrence is not None:
                        if not commit.enter_context(hold_current_occurrence()):
                            raise _Deferred
                        _check_snapshot_path(source, source_expected)
                        _check_snapshot_path(path, expected)
                    if isinstance(is_runtime_idle, ForegroundIdleWindow):
                        # Acquire this last. Foreground admission must never wait
                        # for the source read, consent checks or checkpoint staging.
                        if not commit.enter_context(is_runtime_idle.hold_for_publication()):
                            raise _Deferred
                    # The process-local gate covers turns without a foreground
                    # lease. Hold it only after all blocking authority reads.
                    if not commit.enter_context(turn_idle.hold_for_publication()):
                        raise _Deferred
                    if monotonic() >= deadline:
                        raise _Deferred
                    require_freshness(refresh_at)

                atomic_write_text(path, serialized, before_replace=before_replace)
            return "complete" if end == len(rows) else "advanced"
    except (_Deferred, FileLockTimeoutError):
        return "deferred"
    except (OSError, ValueError, RuntimeError, TypeError):
        _logger.warning("Private memory dreaming batch unavailable")
        return "unavailable"
    finally:
        _batch_lock.release()
