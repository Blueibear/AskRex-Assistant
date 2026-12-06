"""Conflict-safe migration of the legacy flat suggestion stores (R3).

Earlier builds kept two household files directly under ``<runtime>/data/``:

* ``dismissed_suggestions.json`` - ``{"users": {"<user>": {"<key>": ts}}}``,
  or the pre-per-user flat ``{"<key>": ts}`` form, which belongs to the
  ``"default"`` user (never shared with other users).
* ``automations.json`` - a list of accepted suggestion entries, each with a
  ``user_id`` (legacy entries may lack one).

The canonical location is the household data directory.  This module merges
legacy records into the canonical stores *record by record*:

* nothing is overwritten: an existing destination is merged into, and a
  malformed destination or source is reported and left untouched;
* dismissals merge per user and per key, keeping the later timestamp, so a
  recent dismissal stays suppressed;
* accepted automation entries are carried over as inactive history
  (``status: "legacy_accepted"``, ``activation: "inactive"``); they never
  become permission to schedule or run anything;
* an entry without an owner stays unowned: no owner is guessed;
* the legacy file is preserved, with an adjacent verified backup, and the
  merge is idempotent, so re-running it is safe.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rex.file_transactions import file_transaction

DISMISSED_FILENAME = "dismissed_suggestions.json"
AUTOMATIONS_FILENAME = "automations.json"
LEGACY_DEFAULT_USER = "default"
BACKUP_SUFFIX = ".pre-household-migration.bak"


@dataclass(frozen=True)
class StoreMigrationResult:
    """Outcome for one legacy store."""

    store: str
    source: str
    target: str
    status: str  # missing | already_canonical | already_migrated | migrated | conflict | failed
    added: int = 0
    detail: str | None = None


class _Unreadable(ValueError):
    pass


def _read_json(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _Unreadable(f"cannot read {path.name}") from exc
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise _Unreadable(f"{path.name} is not valid JSON") from exc


def _write_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.migrating")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()


def _ensure_backup(source: Path) -> None:
    backup = source.with_name(source.name + BACKUP_SUFFIX)
    if backup.exists():
        if backup.read_bytes() != source.read_bytes():
            raise _Unreadable(f"backup conflict at {backup.name}")
        return
    shutil.copy2(source, backup)


def parse_dismissals(raw: Any) -> dict[str, dict[str, float]]:
    """Normalize either supported dismissal shape; raise on anything else."""

    def parse_entries(entries: Any) -> dict[str, float]:
        if not isinstance(entries, dict):
            raise _Unreadable("dismissal store has a malformed user section")
        parsed = {str(key): float(value) for key, value in entries.items()}
        if not all(math.isfinite(timestamp) for timestamp in parsed.values()):
            raise _Unreadable("dismissal store has a nonfinite timestamp")
        return parsed

    if not isinstance(raw, dict):
        raise _Unreadable("dismissal store is not an object")
    users = raw.get("users")
    if isinstance(users, dict):
        return {str(user): parse_entries(entries) for user, entries in users.items()}
    if "users" in raw:
        raise _Unreadable("dismissal store has a malformed users section")
    # Legacy flat format belongs to the "default" user only.
    return {LEGACY_DEFAULT_USER: parse_entries(raw)} if raw else {}


def _merge_dismissals(source: Any, target: Any) -> tuple[dict[str, Any], int]:
    merged = {} if target is None else parse_dismissals(target)
    added = 0
    legacy = {} if source is None else parse_dismissals(source)
    for user, entries in legacy.items():
        bucket = merged.setdefault(user, {})
        for key, timestamp in entries.items():
            if key not in bucket or timestamp > bucket[key]:
                bucket[key] = timestamp
                added += 1
    return {"users": merged}, added


def _entry_identity(entry: dict[str, Any]) -> tuple[Any, ...]:
    if entry.get("draft_id"):
        return ("draft", entry["draft_id"])
    return ("legacy", entry.get("key"), entry.get("user_id"), entry.get("created_at"))


def _merge_automations(source: Any, target: Any) -> tuple[list[Any], int]:
    if source is None:
        source = []
    if target is None:
        target = []
    if not isinstance(source, list) or not isinstance(target, list):
        raise _Unreadable("automation store is not a list")
    merged = list(target)
    seen = {_entry_identity(item) for item in merged if isinstance(item, dict)}
    added = 0
    for item in source:
        if not isinstance(item, dict):
            continue  # keep the malformed legacy item in the preserved source only
        identity = _entry_identity(item)
        if identity in seen:
            continue
        carried = dict(item)
        if not carried.get("draft_id"):
            # Historical acceptance is history, never an activation grant.
            carried["status"] = "legacy_accepted"
        carried["activation"] = "inactive"
        merged.append(carried)
        seen.add(identity)
        added += 1
    return merged, added


def _migrate_store(
    store: str,
    source: Path,
    target: Path,
    merge: Callable[[Any, Any], tuple[Any, int]],
) -> StoreMigrationResult:
    def result(status: str, *, added: int = 0, detail: str | None = None) -> StoreMigrationResult:
        return StoreMigrationResult(store, str(source), str(target), status, added, detail)

    if source.resolve(strict=False) == target.resolve(strict=False):
        return result("already_canonical")
    if not source.exists():
        return result("missing")
    if source.is_symlink() or not source.is_file():
        return result("conflict", detail="source is not a file")
    try:
        legacy = _read_json(source)
    except _Unreadable as exc:
        return result("conflict", detail=f"source: {exc}")
    try:
        current = _read_json(target) if target.exists() else None
    except _Unreadable as exc:
        return result("conflict", detail=f"destination: {exc}")
    try:
        merged, added = merge(legacy, current)
    except (OverflowError, TypeError, ValueError) as exc:
        return result("conflict", detail=str(exc))
    if added == 0 and target.exists():
        return result("already_migrated")
    try:
        _ensure_backup(source)
        _write_atomic(target, merged)
        if _read_json(target) != json.loads(json.dumps(merged)):
            return result("failed", detail="destination readback did not match")
    except (OSError, _Unreadable) as exc:
        return result("failed", detail=str(exc))
    return result("migrated", added=added)


def migrate_suggestion_stores(
    legacy_data_dir: Path,
    *,
    dismissed_target: Path,
    automations_target: Path,
) -> list[StoreMigrationResult]:
    """Merge both legacy flat stores into their canonical destinations."""
    source = legacy_data_dir / DISMISSED_FILENAME
    try:
        with file_transaction(dismissed_target):
            dismissals = _migrate_store(
                "dismissed_suggestions", source, dismissed_target, _merge_dismissals
            )
    except OSError as exc:
        dismissals = StoreMigrationResult(
            "dismissed_suggestions",
            str(source),
            str(dismissed_target),
            "failed",
            detail=type(exc).__name__,
        )
    return [
        dismissals,
        _migrate_store(
            "automation_drafts",
            legacy_data_dir / AUTOMATIONS_FILENAME,
            automations_target,
            _merge_automations,
        ),
    ]


__all__ = [
    "AUTOMATIONS_FILENAME",
    "DISMISSED_FILENAME",
    "StoreMigrationResult",
    "migrate_suggestion_stores",
    "parse_dismissals",
]
