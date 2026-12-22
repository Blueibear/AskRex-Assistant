"""Memory management for Rex AI Assistant.

This module provides memory utilities for user profiles and conversation history,
as well as structured memory capabilities:

- Working Memory: Short-term buffer for recent interactions and task summaries
- Long-Term Memory: Structured entries with categories, expiration, and search

Re-exports from memory_utils for backward compatibility.

Ownership model (US-303 per-user isolation):
- Every working-memory and long-term-memory operation requires an explicit
  validated ``user_id`` (see :func:`rex.identity.validate_user_id`).
- Stores are partitioned on disk per user::

      data/memory/<user_id>/working_memory.json
      data/memory/<user_id>/long_term_memory.json

- Missing, blank, malformed, or traversal-style identity fails closed
  (``TypeError``/``ValueError``); there is no silent fallback to ``default``,
  the active user, or any other profile.
- Process-level instances are cached in dictionaries keyed by validated
  ``user_id``; one user never receives an object backed by another user's
  path or in-memory entries.
- User IDs that differ only by case from an existing profile are rejected
  on every platform: Windows/macOS filesystems are case-insensitive, so
  "James" and "james" would otherwise silently alias one on-disk store.

Legacy unscoped-file migration:
- The pre-isolation shared files ``data/memory/working_memory.json`` and
  ``data/memory/long_term_memory.json`` belong only to the distinct
  ``default`` profile. They are never shared and never reassigned to a named
  user, and named users never read them.
- Migration runs only when a caller explicitly requests
  ``user_id="default"``. It is idempotent and crash-safe: the legacy file is
  copied into ``data/memory/default/`` via a temp file + atomic replace, and
  only after the default-profile copy exists is the original moved aside as
  ``<name>.json.pre-user-isolation.bak`` (never deleted). A failed or
  partial migration leaves the original untouched and is retried on the next
  explicit ``default`` access. To recover manually, restore the ``.bak``
  file to its original name and remove ``data/memory/default/<name>.json``.

Usage:
    from rex.memory import (
        get_working_memory,
        get_long_term_memory,
        add_user_preference,
        remember_context,
    )

    # Working memory (owner-scoped)
    wm = get_working_memory(user_id="james")
    wm.add_entry("User asked about weather")

    # Long-term memory (owner-scoped)
    ltm = get_long_term_memory(user_id="james")
    entry = ltm.add_entry("preferences", {"theme": "dark"})
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from rex.file_transactions import (
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.identity import validate_user_id
from rex.runtime_paths import data_dir, user_data_dir, users_data_dir

# Re-export existing memory utilities for backward compatibility
from .memory_utils import (  # noqa: F401
    append_history_entry,
    export_transcript,
    extract_voice_reference,
    load_all_profiles,
    load_memory_profile,
    load_recent_history,
    load_users_map,
    resolve_user_key,
    trim_history,
)

logger = logging.getLogger(__name__)

# Compatibility seam for callers/tests that replace the structured-memory
# root. Production defaults use the canonical private-user layout.
_DATA_DIR = data_dir() / "memory"
_INITIAL_DATA_DIR = _DATA_DIR


def _legacy_memory_dir() -> Path:
    """Return the pre-canonical structured-memory root."""
    return _DATA_DIR


# The distinct profile that owns pre-isolation legacy data. Never used as an
# implicit fallback; callers must select it explicitly.
DEFAULT_PROFILE = "default"

# Suffix appended to a legacy shared store file once its content has been
# migrated into the explicit ``default`` profile.
LEGACY_BACKUP_SUFFIX = ".pre-user-isolation.bak"

_WORKING_MEMORY_FILENAME = "working_memory.json"
_LONG_TERM_MEMORY_FILENAME = "long_term_memory.json"
_MAX_CONTEXT_MEMORY_BYTES = 8 * 1024 * 1024
_MAX_AGENT_MEMORY_BYTES = 64 * 1024
_MAX_AGENT_MEMORY_RECORDS = 64


def _utc_now() -> datetime:
    """Return the current UTC datetime."""
    return datetime.now(UTC)


def _reject_case_conflicts(user_id: str) -> None:
    """Fail closed when *user_id* differs only by case from a known profile.

    Windows (NTFS) and macOS (APFS/HFS+) filesystems are case-insensitive,
    so two IDs differing only by case would silently alias one on-disk
    store — user "James" would read and rewrite user "james"'s files. The
    later spelling is rejected on every platform so behavior is consistent
    and fail-closed.

    Raises:
        ValueError: If a case-variant of *user_id* already exists in the
            process registries or as a memory directory on disk.
    """
    folded = user_id.casefold()
    known_ids: set[str] = set(_working_memories) | set(_long_term_memories)
    private_root = users_data_dir()
    if private_root.is_dir():
        known_ids.update(entry.name for entry in private_root.iterdir() if entry.is_dir())
    legacy_root = _legacy_memory_dir()
    if legacy_root.is_dir():
        known_ids.update(entry.name for entry in legacy_root.iterdir() if entry.is_dir())
    for existing in known_ids:
        if existing != user_id and existing.casefold() == folded:
            raise ValueError(
                f"Invalid user_id: {user_id!r} (conflicts with an existing memory profile)"
            )


def _private_memory_path(user_id: str) -> Path:
    """Resolve the existing per-owner location without migrating or creating it."""
    user_id = validate_user_id(user_id)
    _reject_case_conflicts(user_id)
    return (
        _DATA_DIR / user_id if _DATA_DIR != _INITIAL_DATA_DIR else user_data_dir(user_id) / "memory"
    )


def _expected_snapshot_path(path: Path, *, canonical: bool) -> Path:
    root = _DATA_DIR if _DATA_DIR != _INITIAL_DATA_DIR else users_data_dir()
    if not canonical:
        root = path.parent
    return root.resolve() / path.relative_to(root)


def _check_snapshot_path(path: Path, expected: Path) -> None:
    if (
        path.resolve() != expected
        or is_redirected_path(path)
        or is_redirected_path(lock_path_for(path))
    ):
        raise ValueError("invalid private memory path")


def _copy_legacy_snapshot(
    source: Path, source_expected: Path, target: Path, expected: Path
) -> None:
    if not source.is_file():
        raise ValueError("invalid legacy memory snapshot")
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
    ) as handle:
        temporary = Path(handle.name)
    temporary_expected = expected.with_name(temporary.name)
    try:
        _check_snapshot_path(temporary, temporary_expected)
        shutil.copyfile(source, temporary)
        _check_snapshot_path(source, source_expected)
        _check_snapshot_path(target, expected)
        _check_snapshot_path(temporary, temporary_expected)
        with temporary.open("r+b") as copied:
            os.fsync(copied.fileno())
        _check_snapshot_path(source, source_expected)
        _check_snapshot_path(target, expected)
        _check_snapshot_path(temporary, temporary_expected)
        os.replace(temporary, target)
    finally:
        if temporary.parent.resolve() == temporary_expected.parent:
            temporary.unlink(missing_ok=True)
    logger.info("Migrated a legacy memory snapshot into private storage")


def _prepare_snapshot_path(user_id: str, filename: str) -> Path:
    """Migrate only the requested snapshot under its canonical writer lock."""
    target = _private_memory_path(user_id) / filename
    legacy_root = _legacy_memory_dir()
    named = legacy_root / user_id / filename
    shared = legacy_root / filename
    migrate_named = (
        named != target and not target.exists() and (named.exists() or is_redirected_path(named))
    )
    migrate_shared = user_id == DEFAULT_PROFILE and (shared.exists() or is_redirected_path(shared))
    if not (migrate_named or migrate_shared):
        return target

    expected = _expected_snapshot_path(target, canonical=True)
    legacy_expected = legacy_root.resolve()
    _check_snapshot_path(target, expected)
    with file_transaction(target):
        _check_snapshot_path(target, expected)
        if migrate_named and not target.exists():
            named_expected = legacy_expected / user_id / filename
            _check_snapshot_path(named, named_expected)
            _copy_legacy_snapshot(named, named_expected, target, expected)
        if migrate_shared:
            shared_expected = legacy_expected / filename
            _check_snapshot_path(shared, shared_expected)
            if shared.exists():
                if not target.exists():
                    _copy_legacy_snapshot(shared, shared_expected, target, expected)
                backup = shared.with_name(filename + LEGACY_BACKUP_SUFFIX)
                if (
                    shared.is_file()
                    and target.is_file()
                    and not (backup.exists() or is_redirected_path(backup))
                ):
                    try:
                        shared.rename(backup)
                        logger.info("Archived a legacy memory file")
                    except OSError as exc:
                        logger.warning(
                            "Could not archive a legacy memory file (error=%s)",
                            type(exc).__name__,
                        )
    return target


# =============================================================================
# Working Memory
# =============================================================================


class WorkingMemory:
    """Short-term memory buffer for recent interactions and task summaries.

    Holds an ordered list of recent entries, automatically persisting to disk
    and loading on startup. Useful for maintaining immediate conversational
    context. Each instance is backed by exactly one owner's store.

    Attributes:
        max_entries: Maximum number of entries to retain (default 100).
        storage_path: Path to the persistence file.
        user_id: Validated owner of this store, or None for an explicit
            custom ``storage_path`` (unit-test instances).

    Example:
        wm = WorkingMemory(user_id="james")
        wm.add_entry("User asked about the weather in Dallas")
        wm.add_entry("Checked weather API - sunny, 72°F")

        recent = wm.get_recent(5)
        for entry in recent:
            print(entry)
    """

    def __init__(
        self,
        storage_path: Path | str | None = None,
        max_entries: int = 100,
        *,
        user_id: str | None = None,
    ) -> None:
        """Initialize working memory for one owner.

        Args:
            storage_path: Explicit persistence file (unit-test support). When
                omitted, a validated ``user_id`` is required and the store
                lives at ``data/memory/<user_id>/working_memory.json``.
            max_entries: Maximum entries to retain before oldest are removed.
            user_id: Owner of this store. Validated; fails closed when the
                default per-user path is used and no owner is given.

        Raises:
            ValueError: If neither ``storage_path`` nor a valid ``user_id``
                is provided, or if ``user_id`` is invalid.
        """
        if user_id is not None:
            user_id = validate_user_id(user_id)

        canonical = storage_path is None
        if storage_path is None:
            if user_id is None:
                raise ValueError("WorkingMemory requires a user_id (or an explicit storage_path)")
            storage_path = _prepare_snapshot_path(user_id, _WORKING_MEMORY_FILENAME)

        self.user_id = user_id
        self.storage_path = Path(storage_path)
        self.max_entries = max_entries
        self._expected_path = _expected_snapshot_path(self.storage_path, canonical=canonical)

    def _check_path(self) -> None:
        _check_snapshot_path(self.storage_path, self._expected_path)

    def _read(self) -> list[dict[str, Any]]:
        try:
            with open(self.storage_path, encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return []
        rows = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("content"), str) for row in rows
        ):
            raise ValueError("invalid working memory snapshot")
        return rows

    def _load(self) -> list[dict[str, Any]]:
        try:
            self._check_path()
            if not self.storage_path.exists():
                return []
            with file_transaction(self.storage_path):
                self._check_path()
                entries = self._read()
                self._check_path()
                return entries
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("Failed to load working memory (error=%s)", type(error).__name__)
            return []

    def _save(self, entries: list[dict[str, Any]]) -> None:
        self._check_path()
        atomic_write_text(self.storage_path, json.dumps({"entries": entries}, indent=2))

    def add_entry(self, content: str) -> None:
        """Add a new entry to working memory.

        Args:
            content: The content to add (interaction summary, note, etc.)
        """
        entry = {
            "content": content,
            "timestamp": _utc_now().isoformat(),
        }
        try:
            self._check_path()
            with file_transaction(self.storage_path):
                self._check_path()
                entries = self._read()
                entries.append(entry)
                self._save(entries[-self.max_entries :])
        except (OSError, ValueError, RuntimeError) as error:
            logger.error("Failed to save working memory (error=%s)", type(error).__name__)

    def get_recent(self, n: int = 10) -> list[str]:
        """Get the most recent entries.

        Args:
            n: Number of entries to retrieve.

        Returns:
            List of content strings, most recent last.
        """
        return [entry["content"] for entry in self.get_recent_with_timestamps(n)]

    def get_recent_with_timestamps(self, n: int = 10) -> list[dict[str, Any]]:
        """Get recent entries with their timestamps.

        Args:
            n: Number of entries to retrieve.

        Returns:
            List of entry dicts with 'content' and 'timestamp' keys.
        """
        return self._load()[-n:]

    def clear(self) -> None:
        """Clear all working memory entries for this owner."""
        try:
            self._check_path()
            with file_transaction(self.storage_path):
                self._save([])
        except (OSError, ValueError, RuntimeError) as error:
            logger.error("Failed to clear working memory (error=%s)", type(error).__name__)
        else:
            logger.debug("Cleared working memory")

    def __len__(self) -> int:
        """Return the number of entries."""
        return len(self._load())

    def stats(self) -> dict[str, Any]:
        """Return summary statistics for working memory."""
        return {
            "entries": len(self),
            "max_entries": self.max_entries,
        }


# =============================================================================
# Long-Term Memory
# =============================================================================


MemoryCreationSource = Literal["cli", "desktop"]


class MemoryEntry(BaseModel):
    """A structured long-term memory entry.

    Attributes:
        entry_id: Unique identifier for this entry.
        category: Category for organizing entries (e.g., 'preferences', 'facts').
        content: The stored data as a dictionary.
        created_at: When the entry was created.
        expires_at: When the entry should expire (None for no expiration).
        sensitive: Whether this entry contains sensitive data.
        creation_source: Direct entry surface, if recorded when the entry was created.
    """

    entry_id: str = Field(
        default_factory=lambda: f"mem_{uuid.uuid4().hex[:12]}",
        description="Unique identifier for this entry",
    )
    category: str = Field(
        ...,
        description="Category for organizing entries",
    )
    creation_source: MemoryCreationSource | None = None
    content: dict[str, Any] = Field(
        default_factory=dict,
        description="The stored data",
    )
    created_at: datetime = Field(
        default_factory=_utc_now,
        description="When the entry was created",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="When the entry should expire (None for no expiration)",
    )
    sensitive: bool = Field(
        default=False,
        description="Whether this entry contains sensitive data",
    )

    def is_expired(self) -> bool:
        """Check if this entry has expired."""
        if self.expires_at is None:
            return False
        return _utc_now() > self.expires_at

    def is_context_eligible(self, *, now: datetime) -> bool:
        """Check the category, sensitivity and validity window for context use."""
        return (
            not self.sensitive
            and self.category in {"facts", "user_preferences"}
            and self.created_at.utcoffset() is not None
            and self.created_at <= now
            and (
                self.expires_at is None
                or (self.expires_at.utcoffset() is not None and now < self.expires_at)
            )
        )

    def context_recency(self, *, now: datetime) -> datetime:
        """Use a bounded saved edit time for ranking, with creation as the fallback."""
        value = self.content.get("updated_at")
        if isinstance(value, str) and len(value) <= 48:
            try:
                updated = datetime.fromisoformat(value)
            except ValueError:
                return self.created_at
            if (
                updated.utcoffset() is not None
                and self.created_at.utcoffset() is not None
                and self.created_at <= updated <= now
            ):
                return updated
        return self.created_at

    def to_safe_dict(self) -> dict[str, Any]:
        """Return a dictionary with sensitive content redacted."""
        data = self.model_dump()
        if self.sensitive:
            data["content"] = {"[SENSITIVE]": "Content hidden"}
        return data

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "entry_id": "mem_abc123def456",
                    "category": "preferences",
                    "content": {"theme": "dark", "language": "en"},
                    "created_at": "2024-01-15T10:30:00Z",
                    "expires_at": None,
                    "sensitive": False,
                }
            ]
        }
    }


class AgentNoteReadbackDenied(PermissionError):
    """The note was replaced but its verification read was denied."""


class AgentNoteReadbackFailed(OSError):
    """The note was replaced but its stored revision could not be confirmed."""


class LongTermMemory:
    """Long-term structured memory with retention policies.

    Stores entries organized by category with support for:
    - Expiration dates and automatic cleanup
    - Sensitive data flagging
    - Keyword-based search across content

    Entries are persisted to disk as JSON. Each instance is backed by exactly
    one owner's store; entry IDs may repeat across owners without collision.

    Example:
        ltm = LongTermMemory(user_id="james")

        # Add a preference that expires in 30 days
        entry = ltm.add_entry(
            category="preferences",
            content={"theme": "dark"},
            expires_in=timedelta(days=30),
        )

        # Search for entries
        results = ltm.search(keyword="theme")

        # Clean up expired entries
        ltm.run_retention_policy()
    """

    def __init__(
        self,
        storage_path: Path | str | None = None,
        *,
        user_id: str | None = None,
    ) -> None:
        """Initialize long-term memory for one owner.

        Args:
            storage_path: Explicit persistence file (unit-test support). When
                omitted, a validated ``user_id`` is required and the store
                lives at ``data/memory/<user_id>/long_term_memory.json``.
            user_id: Owner of this store. Validated; fails closed when the
                default per-user path is used and no owner is given.

        Raises:
            ValueError: If neither ``storage_path`` nor a valid ``user_id``
                is provided, or if ``user_id`` is invalid.
        """
        if user_id is not None:
            user_id = validate_user_id(user_id)

        if storage_path is None:
            if user_id is None:
                raise ValueError("LongTermMemory requires a user_id (or an explicit storage_path)")
            path = _prepare_snapshot_path(user_id, _LONG_TERM_MEMORY_FILENAME)
            self._expected_path = _expected_snapshot_path(path, canonical=True)
        else:
            path = Path(storage_path)
            self._expected_path = _expected_snapshot_path(path, canonical=False)

        self.user_id = user_id
        self.storage_path = path
        try:
            if self.storage_path.exists():
                self.run_retention_policy()
        except OSError:
            # Keep the store available for diagnostics and explicit recovery.
            pass

    @staticmethod
    def _agent_context_path(
        owner: str, workspace: str, agent_id: str, *, writing: bool = False
    ) -> tuple[Path, list[str]]:
        from rex.agents.definition import _require_identifier, validate_workspace_scope
        from rex.file_transactions import is_redirected_path, lock_path_for

        scope = [
            validate_user_id(owner),
            validate_workspace_scope(workspace),
            _require_identifier(agent_id, "agent_id"),
        ]
        # The digest also keeps case variants separate on Windows.
        key = sha256(json.dumps(scope).encode("ascii")).hexdigest()
        path = _private_memory_path(owner) / "agents" / f"{key}.json"
        root = _DATA_DIR if _DATA_DIR != _INITIAL_DATA_DIR else users_data_dir()
        component = root
        for name in path.relative_to(root).parts:
            component /= name
            if is_redirected_path(component):
                raise ValueError("invalid agent memory path")
        if writing and is_redirected_path(lock_path_for(path)):
            raise ValueError("invalid agent memory path")
        return path, scope

    @classmethod
    @contextmanager
    def _agent_context_transaction(
        cls, owner: str, workspace: str, agent_id: str
    ) -> Iterator[tuple[Path, list[str]]]:
        from rex.file_transactions import file_transaction

        path, scope = cls._agent_context_path(owner, workspace, agent_id, writing=True)
        with file_transaction(path):
            if cls._agent_context_path(*scope, writing=True)[0] != path:
                raise ValueError("invalid agent memory path")
            yield path, scope

    @classmethod
    def replace_agent_context_entries(
        cls,
        *,
        owner: str,
        actor_user_id: str,
        workspace: str,
        agent_id: str,
        entries: Sequence[MemoryEntry],
    ) -> None:
        """Replace one scoped snapshot from trusted owner management code."""
        if validate_user_id(actor_user_id) != validate_user_id(owner):
            raise PermissionError("agent memory requires its owner")
        with cls._agent_context_transaction(owner, workspace, agent_id) as (path, scope):
            cls._write_agent_snapshot(
                path, scope, [entry.model_dump(mode="json") for entry in entries]
            )

    @classmethod
    def _write_agent_snapshot(
        cls,
        path: Path,
        scope: list[str],
        rows: list[Any],
        *,
        authorize: Callable[[], bool] | None = None,
    ) -> bytes:
        if len(rows) > _MAX_AGENT_MEMORY_RECORDS:
            raise ValueError("too many agent memory records")
        raw = json.dumps(
            {"scope": scope, "entries": rows},
            ensure_ascii=True,
            allow_nan=False,
        )
        if len(raw) > _MAX_AGENT_MEMORY_BYTES:
            raise ValueError("agent memory snapshot is too large")
        if cls._agent_context_path(*scope, writing=True)[0] != path:
            raise ValueError("invalid agent memory path")

        def before_replace() -> None:
            if authorize is not None and not authorize():
                raise PermissionError("private agent memory changed")
            if cls._agent_context_path(*scope, writing=True)[0] != path:
                raise ValueError("invalid agent memory path")

        atomic_write_text(path, raw, before_replace=before_replace)
        return sha256(raw.encode("ascii")).digest()

    @classmethod
    def _agent_snapshot(
        cls, path: Path, scope: list[str], *, authorize: Callable[[], bool] | None = None
    ) -> tuple[list[Any], bytes | None]:
        if cls._agent_context_path(*scope)[0] != path:
            raise ValueError("invalid agent memory path")
        if authorize is not None:
            if not authorize():
                raise PermissionError("private agent memory is unavailable")
            if cls._agent_context_path(*scope)[0] != path:
                raise ValueError("invalid agent memory path")
            if not authorize():
                raise PermissionError("private agent memory is unavailable")
        raw = None
        try:
            with path.open("rb") as handle:
                raw = handle.read(_MAX_AGENT_MEMORY_BYTES + 1)
        except FileNotFoundError:
            pass
        if cls._agent_context_path(*scope)[0] != path:
            raise ValueError("invalid agent memory path")
        if authorize is not None and not authorize():
            raise PermissionError("private agent memory is unavailable")
        if raw is None:
            return [], None
        if len(raw) > _MAX_AGENT_MEMORY_BYTES:
            raise ValueError("agent memory snapshot is too large")
        document = json.loads(raw)
        if (
            not isinstance(document, dict)
            or document.get("scope") != scope
            or not isinstance(document.get("entries"), list)
            or len(document["entries"]) > _MAX_AGENT_MEMORY_RECORDS
        ):
            raise ValueError("invalid agent memory snapshot")
        return document["entries"], sha256(raw).digest()

    @staticmethod
    def _agent_note(rows: list[Any]) -> str:
        notes = [
            MemoryEntry.model_validate(row)
            for row in rows
            if isinstance(row, dict) and row.get("entry_id") == "mem_desktop_agent_note"
        ]
        if not notes:
            return ""
        note = notes[0]
        value = note.content.get("agent_note")
        if (
            len(notes) != 1
            or note.category != "facts"
            or note.sensitive
            or note.expires_at is not None
            or set(note.content) != {"agent_note"}
            or not isinstance(value, str)
        ):
            raise ValueError("invalid private agent note")
        return value

    @classmethod
    def agent_note(
        cls,
        *,
        owner: str,
        actor_user_id: str,
        workspace: str,
        agent_id: str,
        authorize: Callable[[], bool] | None = None,
    ) -> tuple[str, str | None]:
        """Read the owner-edited note and the snapshot revision it belongs to."""
        if validate_user_id(actor_user_id) != validate_user_id(owner):
            raise PermissionError("agent memory requires its owner")
        path, scope = cls._agent_context_path(owner, workspace, agent_id)
        rows, revision = cls._agent_snapshot(path, scope, authorize=authorize)
        return cls._agent_note(rows), revision.hex() if revision is not None else None

    @classmethod
    def set_agent_note(
        cls,
        *,
        owner: str,
        actor_user_id: str,
        workspace: str,
        agent_id: str,
        note: str,
        expected_revision: str | None,
        authorize: Callable[[], bool],
    ) -> str | None:
        """Change one owner-written note and return the verified snapshot revision."""
        if validate_user_id(actor_user_id) != validate_user_id(owner):
            raise PermissionError("agent memory requires its owner")
        if (
            not isinstance(note, str)
            or len(note) > 180
            or (note and (not note.isprintable() or note != note.strip()))
            or len(json.dumps({"agent_note": note}, ensure_ascii=True)) > 1200
        ):
            raise ValueError("invalid private agent note")
        with cls._agent_context_transaction(owner, workspace, agent_id) as (path, scope):
            rows, revision = cls._agent_snapshot(path, scope, authorize=authorize)
            current = revision.hex() if revision is not None else None
            old_note = cls._agent_note(rows)
            if current != expected_revision or not authorize():
                raise PermissionError("private agent memory changed")
            if old_note == note:
                return current
            entries = []
            for row in rows:
                if MemoryEntry.model_validate(row).entry_id != "mem_desktop_agent_note":
                    entries.append(row)
            if note:
                entries.append(
                    MemoryEntry(
                        entry_id="mem_desktop_agent_note",
                        category="facts",
                        content={"agent_note": note},
                    ).model_dump(mode="json")
                )
            if not authorize():
                raise PermissionError("private agent memory changed")
            written_revision = cls._write_agent_snapshot(path, scope, entries, authorize=authorize)
            try:
                _, saved_revision = cls._agent_snapshot(path, scope, authorize=authorize)
            except PermissionError:
                raise AgentNoteReadbackDenied("private agent memory is unavailable") from None
            except (OSError, ValueError, RuntimeError):
                raise AgentNoteReadbackFailed("could not verify the saved agent note") from None
            if saved_revision != written_revision:
                raise AgentNoteReadbackFailed("could not verify the saved agent note")
            return written_revision.hex()

    @classmethod
    def read_agent_context_entries(
        cls,
        *,
        owner: str,
        workspace: str,
        agent_id: str,
        authorize: Callable[[], bool] | None = None,
    ) -> tuple[tuple[MemoryEntry, ...], bytes | None]:
        """Read a bounded, owner-authorized snapshot without creating any state."""
        try:
            path, scope = cls._agent_context_path(owner, workspace, agent_id)
            rows, revision = cls._agent_snapshot(path, scope, authorize=authorize)
            return cls._eligible_context_entries(rows), revision
        except (OSError, ValueError, RuntimeError):
            logger.warning("Private agent memory snapshot unavailable")
            return (), None

    @staticmethod
    def _eligible_context_entries(rows: list[Any]) -> tuple[MemoryEntry, ...]:
        now = _utc_now()
        candidates = []
        seen: set[str] = set()
        for row in rows:
            entry = MemoryEntry.model_validate(row)
            if entry.entry_id in seen:
                raise ValueError("duplicate long-term memory entry")
            seen.add(entry.entry_id)
            if entry.is_context_eligible(now=now):
                candidates.append(entry)
        return tuple(candidates)

    @classmethod
    def _read_context_snapshot(
        cls, *, user_id: str, require_current_access: Callable[[], None] | None = None
    ) -> bytes | None:
        """Read bounded canonical bytes without opening a legacy source or writing."""
        path = _private_memory_path(user_id) / _LONG_TERM_MEMORY_FILENAME
        expected = _expected_snapshot_path(path, canonical=True)
        _check_snapshot_path(path, expected)
        if require_current_access is not None:
            require_current_access()
            _check_snapshot_path(path, expected)
            require_current_access()
        try:
            with path.open("rb") as handle:
                raw = handle.read(_MAX_CONTEXT_MEMORY_BYTES + 1)
        except FileNotFoundError:
            raw = None
        _check_snapshot_path(path, expected)
        if require_current_access is not None:
            require_current_access()
        if raw is not None and len(raw) > _MAX_CONTEXT_MEMORY_BYTES:
            raise ValueError("structured memory snapshot is too large")
        return raw

    @staticmethod
    def _context_snapshot_rows(raw: bytes) -> list[Any]:
        document = json.loads(raw)
        rows = document.get("entries") if isinstance(document, dict) else None
        if not isinstance(rows, list):
            raise ValueError("invalid structured memory snapshot")
        return rows

    @classmethod
    def read_context_entries(
        cls, *, user_id: str, require_current_access: Callable[[], None] | None = None
    ) -> tuple[MemoryEntry, ...]:
        """Read current eligible facts and preferences without writing or migrating.

        The context caller must authorize the owner and source before reading.
        The snapshot excludes expired, sensitive and non-context categories.
        """
        entries, _ = cls.read_context_snapshot(
            user_id=user_id, require_current_access=require_current_access
        )
        return entries

    @classmethod
    def read_context_snapshot(
        cls,
        *,
        user_id: str,
        require_current_access: Callable[[], None] | None = None,
        previous_entries: tuple[MemoryEntry, ...] = (),
        previous_revision: bytes | None = None,
    ) -> tuple[tuple[MemoryEntry, ...], bytes | None]:
        """Recheck the owner snapshot and reuse parsed entries only for identical bytes."""
        try:
            raw = cls._read_context_snapshot(
                user_id=user_id, require_current_access=require_current_access
            )
            if raw is None:
                return (), None
            revision = sha256(raw).digest()
            if revision == previous_revision:
                now = _utc_now()
                return (
                    tuple(
                        entry for entry in previous_entries if entry.is_context_eligible(now=now)
                    ),
                    revision,
                )
            return cls._eligible_context_entries(cls._context_snapshot_rows(raw)), revision
        except (OSError, ValueError, RuntimeError):
            logger.warning("Structured memory context snapshot unavailable")
            return (), None

    def _read(self) -> dict[str, MemoryEntry]:
        try:
            with open(self.storage_path, encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            data = {"entries": []}
        _check_snapshot_path(self.storage_path, self._expected_path)
        rows = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValueError("invalid long-term memory snapshot")
        entries: dict[str, MemoryEntry] = {}
        for row in rows:
            entry = MemoryEntry.model_validate(row)
            if entry.entry_id in entries:
                raise ValueError("duplicate long-term memory entry")
            entries[entry.entry_id] = entry
        return entries

    @contextmanager
    def _snapshot_transaction(self) -> Iterator[dict[str, MemoryEntry]]:
        try:
            _check_snapshot_path(self.storage_path, self._expected_path)
            with file_transaction(self.storage_path):
                _check_snapshot_path(self.storage_path, self._expected_path)
                yield self._read()
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("Long-term memory transaction failed (error=%s)", type(error).__name__)
            raise OSError("Long-term memory transaction failed.") from None

    def _load(self) -> dict[str, MemoryEntry]:
        try:
            if not self.storage_path.exists():
                return {}
            with self._snapshot_transaction() as entries:
                return entries
        except OSError:
            logger.warning("Failed to load long-term memory")
            return {}

    def _save(self, entries: dict[str, MemoryEntry]) -> None:
        rows = [entry.model_dump(mode="json") for entry in entries.values()]
        _check_snapshot_path(self.storage_path, self._expected_path)
        atomic_write_text(self.storage_path, json.dumps({"entries": rows}, indent=2))

    def add_entry(
        self,
        category: str,
        content: dict[str, Any],
        expires_in: timedelta | None = None,
        sensitive: bool = False,
        entry_id: str | None = None,
        *,
        creation_source: MemoryCreationSource | None = None,
    ) -> MemoryEntry:
        """Add a new entry to long-term memory.

        Args:
            category: Category for the entry (e.g., 'preferences', 'facts').
            content: The data to store as a dictionary.
            expires_in: Time until expiration (None for no expiration).
            sensitive: Whether this contains sensitive data.
            entry_id: Optional custom entry ID.
            creation_source: Direct entry surface when known to the caller.

        Returns:
            The created MemoryEntry.
        """
        expires_at = None
        if expires_in is not None:
            expires_at = _utc_now() + expires_in

        entry = MemoryEntry(
            entry_id=entry_id or f"mem_{uuid.uuid4().hex[:12]}",
            category=category,
            content=content,
            creation_source=creation_source,
            expires_at=expires_at,
            sensitive=sensitive,
        )

        with self._snapshot_transaction() as entries:
            entries[entry.entry_id] = entry
            self._save(entries)

        logger.debug("Added a long-term memory entry")
        return entry

    def get_entry(self, entry_id: str) -> MemoryEntry | None:
        """Get a specific entry by ID.

        Args:
            entry_id: The entry ID to look up.

        Returns:
            The MemoryEntry if found and not expired, else None.
        """
        entry = self._load().get(entry_id)
        if entry is None or entry.is_expired():
            return None
        return entry

    def update_entry_text(
        self, entry_id: str, *, text: str, category: str | None = None
    ) -> MemoryEntry | None:
        """Update editable fields and return the record read back under the writer lock."""
        with self._snapshot_transaction() as entries:
            entry = entries.get(entry_id)
            if entry is None or entry.is_expired():
                return None
            entry.content["text"] = text
            entry.content["updated_at"] = _utc_now().isoformat()
            if category:
                entry.category = category
            self._save(entries)
            saved = self._read().get(entry_id)
            if saved != entry:
                raise OSError("Could not confirm the saved memory entry.")
            return saved

    def search(
        self,
        category: str | None = None,
        keyword: str | None = None,
        include_sensitive: bool = True,
        include_expired: bool = False,
    ) -> list[MemoryEntry]:
        """Search for entries by category and/or keyword.

        Args:
            category: Filter by category (exact match).
            keyword: Search for keyword in content keys and values (substring).
            include_sensitive: Whether to include sensitive entries.
            include_expired: Whether to include expired entries.

        Returns:
            List of matching MemoryEntry objects.
        """
        results = []
        keyword_lower = keyword.lower() if keyword else None

        for entry in self._load().values():
            # Skip expired entries unless requested
            if not include_expired and entry.is_expired():
                continue

            # Skip sensitive entries if not requested
            if not include_sensitive and entry.sensitive:
                continue

            # Category filter
            if category is not None and entry.category != category:
                continue

            # Keyword filter - search in content keys and values
            if keyword_lower is not None:
                if not self._matches_keyword(entry.content, keyword_lower):
                    # Also check category
                    if keyword_lower not in entry.category.lower():
                        continue

            results.append(entry)

        # Sort by created_at descending (newest first)
        results.sort(key=lambda e: e.created_at, reverse=True)
        return results

    def _matches_keyword(self, content: dict[str, Any], keyword: str) -> bool:
        """Check if content matches keyword (recursive substring search)."""

        def search_value(value: Any) -> bool:
            if isinstance(value, str):
                return keyword in value.lower()
            elif isinstance(value, dict):
                for k, v in value.items():
                    if keyword in str(k).lower():
                        return True
                    if search_value(v):
                        return True
            elif isinstance(value, (list, tuple)):
                for item in value:
                    if search_value(item):
                        return True
            else:
                return keyword in str(value).lower()
            return False

        return search_value(content)

    def forget(self, entry_id: str) -> bool:
        """Delete a specific entry.

        Args:
            entry_id: The entry ID to delete.

        Returns:
            True if the entry was deleted, False if not found.
        """
        with self._snapshot_transaction() as entries:
            if entry_id not in entries:
                return False
            del entries[entry_id]
            self._save(entries)
        logger.debug("Deleted a long-term memory entry")
        return True

    def run_retention_policy(self) -> int:
        """Delete all expired entries.

        This is automatically called on startup and can be called manually.

        Returns:
            Number of entries deleted.
        """
        return self._remove_expired(rewrite=False)

    def compact(self) -> int:
        """Remove expired entries and rewrite storage to reclaim space.

        Unlike run_retention_policy which only saves when entries were deleted,
        compact always rewrites the storage file to ensure it contains only
        current entries with no stale data.

        Returns:
            Number of expired entries removed.
        """
        return self._remove_expired(rewrite=True)

    def _remove_expired(self, *, rewrite: bool) -> int:
        with self._snapshot_transaction() as entries:
            active = {key: entry for key, entry in entries.items() if not entry.is_expired()}
            removed = len(entries) - len(active)
            if removed or rewrite:
                self._save(active)
                logger.info(
                    "Long-term memory retained %d entries and removed %d", len(active), removed
                )
        return removed

    def list_categories(self) -> list[str]:
        """List all unique categories.

        Returns:
            Sorted list of category names.
        """
        return sorted(self.count_by_category())

    def count_by_category(self) -> dict[str, int]:
        """Count non-expired entries per category.

        Returns:
            Dictionary of category name to count.
        """
        counts: dict[str, int] = {}
        for entry in self._load().values():
            if not entry.is_expired():
                counts[entry.category] = counts.get(entry.category, 0) + 1
        return counts

    def __len__(self) -> int:
        """Return the number of non-expired entries."""
        return sum(self.count_by_category().values())

    def stats(self) -> dict[str, Any]:
        """Return summary statistics for long-term memory."""
        categories = self.count_by_category()
        return {"entries": sum(categories.values()), "categories": categories}


# =============================================================================
# Per-User Instance Registries
# =============================================================================

_working_memories: dict[str, WorkingMemory] = {}
_long_term_memories: dict[str, LongTermMemory] = {}


def get_working_memory(*, user_id: str) -> WorkingMemory:
    """Get the working memory instance owned by *user_id*.

    Args:
        user_id: Validated owner of the store. Required; missing or invalid
            identity fails closed (``TypeError``/``ValueError``).

    Returns:
        The per-user WorkingMemory instance (created lazily).
    """
    user_id = validate_user_id(user_id)
    instance = _working_memories.get(user_id)
    if instance is None:
        instance = WorkingMemory(user_id=user_id)
        _working_memories[user_id] = instance
    return instance


def set_working_memory(wm: WorkingMemory | None, *, user_id: str) -> None:
    """Set (or clear) the working memory instance for *user_id* (for testing)."""
    user_id = validate_user_id(user_id)
    if wm is None:
        _working_memories.pop(user_id, None)
    else:
        _reject_case_conflicts(user_id)
        _working_memories[user_id] = wm


def get_long_term_memory(*, user_id: str) -> LongTermMemory:
    """Get the long-term memory instance owned by *user_id*.

    Args:
        user_id: Validated owner of the store. Required; missing or invalid
            identity fails closed (``TypeError``/``ValueError``).

    Returns:
        The per-user LongTermMemory instance (created lazily).
    """
    user_id = validate_user_id(user_id)
    instance = _long_term_memories.get(user_id)
    if instance is None:
        instance = LongTermMemory(user_id=user_id)
        _long_term_memories[user_id] = instance
    return instance


def set_long_term_memory(ltm: LongTermMemory | None, *, user_id: str) -> None:
    """Set (or clear) the long-term memory instance for *user_id* (for testing)."""
    user_id = validate_user_id(user_id)
    if ltm is None:
        _long_term_memories.pop(user_id, None)
    else:
        _reject_case_conflicts(user_id)
        _long_term_memories[user_id] = ltm


# =============================================================================
# Convenience Functions
# =============================================================================


def add_user_preference(
    key: str,
    value: Any,
    expires_in: timedelta | None = None,
    sensitive: bool = False,
    *,
    user_id: str,
) -> MemoryEntry:
    """Add a user preference to *user_id*'s long-term memory.

    Args:
        key: Preference key (e.g., 'theme', 'language').
        value: Preference value.
        expires_in: Optional expiration time.
        sensitive: Whether this is sensitive data.
        user_id: Owner of the preference. Required; fails closed on
            missing or invalid identity.

    Returns:
        The created MemoryEntry.
    """
    ltm = get_long_term_memory(user_id=user_id)
    return ltm.add_entry(
        category="user_preferences",
        content={key: value},
        expires_in=expires_in,
        sensitive=sensitive,
    )


def get_user_preferences(key: str | None = None, *, user_id: str) -> list[MemoryEntry]:
    """Get *user_id*'s preferences from long-term memory.

    Args:
        key: Optional key to search for.
        user_id: Owner whose preferences to read. Required; fails closed on
            missing or invalid identity.

    Returns:
        List of matching preference entries.
    """
    ltm = get_long_term_memory(user_id=user_id)
    return ltm.search(category="user_preferences", keyword=key)


def add_fact(
    topic: str,
    content: dict[str, Any],
    expires_in: timedelta | None = None,
    *,
    user_id: str,
) -> MemoryEntry:
    """Add a fact to *user_id*'s long-term memory.

    Args:
        topic: The topic or subject of the fact.
        content: Fact data.
        expires_in: Optional expiration time.
        user_id: Owner of the fact. Required; fails closed on missing or
            invalid identity.

    Returns:
        The created MemoryEntry.
    """
    ltm = get_long_term_memory(user_id=user_id)
    return ltm.add_entry(
        category="facts",
        content={"topic": topic, **content},
        expires_in=expires_in,
    )


def remember_context(summary: str, *, user_id: str) -> None:
    """Add a context summary to *user_id*'s working memory.

    Args:
        summary: A summary of the current context or interaction.
        user_id: Owner of the context. Required; fails closed on missing or
            invalid identity.
    """
    wm = get_working_memory(user_id=user_id)
    wm.add_entry(summary)


def get_recent_context(n: int = 5, *, user_id: str) -> list[str]:
    """Get recent context from *user_id*'s working memory.

    Args:
        n: Number of entries to retrieve.
        user_id: Owner whose context to read. Required; fails closed on
            missing or invalid identity.

    Returns:
        List of recent context summaries.
    """
    wm = get_working_memory(user_id=user_id)
    return wm.get_recent(n)


# =============================================================================
# Per-User Maintenance (cleanup scheduling and metrics)
# =============================================================================


def list_memory_user_ids() -> list[str]:
    """Discover user IDs that have a per-user memory directory on disk.

    Only directory names that pass :func:`rex.identity.validate_user_id` are
    returned; anything else (including the legacy shared files and their
    backups at the data-dir root) is ignored and never treated as a user.
    """
    root = _DATA_DIR if _DATA_DIR != _INITIAL_DATA_DIR else users_data_dir()
    if not root.is_dir():
        return []
    users: list[str] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        try:
            validate_user_id(entry.name)
        except ValueError:
            logger.warning("Ignoring a memory directory with an invalid name")
            continue
        users.append(entry.name)
    return users


def run_memory_cleanup() -> dict[str, int]:
    """Compact every known user's long-term store, each independently.

    Covers users discovered on disk plus any live registry instances (e.g.
    test-injected stores). A failure in one user's store is logged and never
    affects another user's store.

    Returns:
        Mapping of user_id to the number of expired entries removed. Users
        whose cleanup failed are omitted.
    """
    user_ids = sorted(set(list_memory_user_ids()) | set(_long_term_memories))
    results: dict[str, int] = {}
    for user_id in user_ids:
        try:
            removed = get_long_term_memory(user_id=user_id).compact()
        except Exception as error:
            logger.warning("Memory cleanup failed for one store (error=%s)", type(error).__name__)
            continue
        results[user_id] = removed
    return results


def schedule_memory_cleanup(
    scheduler: Any,
    interval_seconds: int = 3600,
    job_id: str = "memory_cleanup",
) -> None:
    """Register a scheduled memory cleanup job with the scheduler.

    Registers a callback that runs :func:`run_memory_cleanup` at the given
    interval: every user's long-term store is compacted independently, one
    user's failure never touches another user's file, and invalid directory
    names are ignored.

    Args:
        scheduler: A Scheduler instance from rex.scheduler.
        interval_seconds: How often to run cleanup (default: 3600 = 1 hour).
        job_id: Unique ID for the scheduler job.
    """

    def _cleanup_callback(job: Any) -> None:  # noqa: ARG001
        results = run_memory_cleanup()
        removed = sum(results.values())
        logger.info(
            "Scheduled memory cleanup complete: %d expired entries removed "
            "across %d user store(s)",
            removed,
            len(results),
        )

    # Register callback and add the job
    scheduler.register_callback("memory_cleanup", _cleanup_callback)
    scheduler.add_job(
        job_id=job_id,
        name="Memory Cleanup",
        schedule=f"interval:{interval_seconds}",
        callback_name="memory_cleanup",
    )
    logger.info(f"Memory cleanup scheduled every {interval_seconds}s (job_id={job_id})")


def memory_store_metrics() -> dict[str, Any]:
    """Aggregate entry counts across all per-user stores (no content).

    Used by the service supervisor for health metrics. Counts only — never
    memory content, categories, or entry IDs.
    """
    user_ids = sorted(
        set(list_memory_user_ids()) | set(_working_memories) | set(_long_term_memories)
    )
    working_total = 0
    long_term_total = 0
    for user_id in user_ids:
        try:
            working_total += len(get_working_memory(user_id=user_id))
            long_term_total += len(get_long_term_memory(user_id=user_id))
        except Exception:
            logger.exception("Failed to collect memory metrics for owner '%s'", user_id)
    return {
        "user_count": len(user_ids),
        "working_memory_entries": working_total,
        "long_term_memory_entries": long_term_total,
    }


# Update __all__ to include new exports
__all__ = [
    # Legacy memory utilities
    "load_users_map",
    "resolve_user_key",
    "load_memory_profile",
    "load_all_profiles",
    "extract_voice_reference",
    "trim_history",
    "append_history_entry",
    "load_recent_history",
    "export_transcript",
    # Ownership constants
    "DEFAULT_PROFILE",
    "LEGACY_BACKUP_SUFFIX",
    # Working memory
    "WorkingMemory",
    "get_working_memory",
    "set_working_memory",
    # Long-term memory
    "MemoryEntry",
    "LongTermMemory",
    "get_long_term_memory",
    "set_long_term_memory",
    # Convenience functions
    "add_user_preference",
    "get_user_preferences",
    "add_fact",
    "remember_context",
    "get_recent_context",
    # Per-user maintenance
    "list_memory_user_ids",
    "run_memory_cleanup",
    "schedule_memory_cleanup",
    "memory_store_metrics",
]
