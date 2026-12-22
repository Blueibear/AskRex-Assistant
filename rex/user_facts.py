"""Per-user key-value fact store persisted to Memory/<user>_facts.json.

Provides a minimal store/recall API used by the Assistant to inject remembered
facts into the system prompt:

    store("james", "dog_name", "Max")
    recall("james", "dog_name")  # -> "Max"

Each user's facts live in a single JSON file under the Memory/ directory so
they survive across sessions without touching the profile/voice data layout.

Durability and truthfulness (REV-07):

* :func:`store` runs its load/modify/save under the file's cross-process lock
  (:func:`rex.file_transactions.file_transaction`), writes atomically, and
  returns only after the committed value reads back.  Any failure raises
  :class:`UserFactsWriteError`; callers must not acknowledge the fact.
* Concurrent writers of distinct keys all survive.  Concurrent writers of the
  same key are serialized and the last committed write wins.
* Reopening the store removes abandoned stages for this fact file under its
  writer lock. The committed snapshot remains authoritative.
* An absent file is an empty store.  A corrupt or unreadable file raises
  :class:`UserFactsUnreadableError` and is never overwritten implicitly; the
  explicit :func:`quarantine_unreadable_facts` recovery step moves its exact
  bytes aside so a fresh store can start.
* Diagnostics are content-free: no fact keys, values, or user identifiers.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from rex.file_transactions import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    atomic_write_text,
    file_transaction,
    quarantine_file,
)
from rex.identity import validate_user_id
from rex.runtime_paths import memory_dir

logger = logging.getLogger(__name__)


class UserFactsError(Exception):
    """Base class for fact-store failures."""


class UserFactsUnreadableError(UserFactsError, ValueError):
    """The facts file exists but is corrupt or unreadable; it was left untouched."""


class UserFactsWriteError(UserFactsError, OSError):
    """A fact could not be durably committed; it must not be acknowledged."""


FactSource = Literal["cli"]
_RECORD_VERSION_KEY = "_askrex_fact"


@dataclass(frozen=True, slots=True)
class FactRecord:
    """Saved data with the provenance available at the time of the write."""

    value: str
    source: FactSource | None = None
    saved_at: datetime | None = None


# Optional explicit override (tests and embedders); ``None`` means the
# canonical runtime memory folder.
_MEMORY_ROOT: Path | None = None


def _default_memory_root() -> Path:
    """The canonical runtime memory folder (``rex.runtime_paths.memory_dir``).

    A source checkout resolves to ``<checkout>/Memory`` as before; an installed
    package resolves to the per-user runtime data root, never beside the
    package files.  Resolved at call time so runtime overrides apply.
    """
    if _MEMORY_ROOT is not None:
        return _MEMORY_ROOT
    return memory_dir()


def facts_path(user: str, memory_root: Path | None = None) -> Path:
    """Return the facts file for a validated user ID.

    User IDs are also used by the profile/session identity layer. Reusing its
    validator prevents ambiguous filename sanitization where distinct IDs such
    as ``alice/bob`` and ``alice_bob`` could map to the same facts file.
    """
    safe = validate_user_id(user)
    root = memory_root or _default_memory_root()
    return root / f"{safe}_facts.json"


def _decode_record(data: object) -> FactRecord:
    if not isinstance(data, dict) or _RECORD_VERSION_KEY not in data:
        return FactRecord(str(data))
    value = data.get("value")
    source = data.get("source")
    saved_at = data.get("saved_at")
    if (
        type(data[_RECORD_VERSION_KEY]) is not int
        or data[_RECORD_VERSION_KEY] != 1
        or set(data) != {_RECORD_VERSION_KEY, "value", "source", "saved_at"}
        or not isinstance(value, str)
        or source not in (None, "cli")
        or not isinstance(saved_at, str)
    ):
        raise ValueError("invalid remembered fact record")
    timestamp = datetime.fromisoformat(saved_at)
    if timestamp.utcoffset() != timedelta(0) or timestamp.isoformat() != saved_at:
        raise ValueError("invalid remembered fact date")
    return FactRecord(value, cast(FactSource | None, source), timestamp)


def _read(path: Path) -> dict[str, FactRecord]:
    """Read without locking; absent means empty, anything unusable raises."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("remembered facts must be an object")
        return {key: _decode_record(value) for key, value in data.items()}
    except (ValueError, OSError) as exc:
        logger.warning("User facts unreadable (%s)", type(exc).__name__)
        raise UserFactsUnreadableError("remembered facts are unreadable") from exc


def store(
    user: str,
    key: str,
    value: str,
    *,
    source: FactSource | None = None,
    memory_root: Path | None = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
) -> str:
    """Durably persist a key-value fact for *user* and return the committed value.

    Raises:
        ValueError: invalid user, key, or value.
        UserFactsUnreadableError: the existing store is corrupt (left untouched).
        UserFactsWriteError: the fact could not be committed and verified.
    """
    if not isinstance(key, str) or not key.strip():
        raise ValueError("fact key must be a non-empty string")
    if not isinstance(value, str):
        raise ValueError("fact value must be a string")
    if source not in (None, "cli"):
        raise ValueError("unknown fact source")
    path = facts_path(user, memory_root)
    try:
        with file_transaction(path, timeout=lock_timeout, discard_abandoned_stages=True):
            facts = _read(path)
            facts[key] = FactRecord(value, source, datetime.now(UTC))
            snapshot = {
                name: (
                    record.value
                    if record.saved_at is None
                    else {
                        _RECORD_VERSION_KEY: 1,
                        "value": record.value,
                        "source": record.source,
                        "saved_at": record.saved_at.isoformat(),
                    }
                )
                for name, record in facts.items()
            }
            atomic_write_text(path, json.dumps(snapshot, indent=2, ensure_ascii=False))
            committed = _read(path)
    except UserFactsUnreadableError:
        raise
    except OSError as exc:
        logger.error("User fact not saved (%s)", type(exc).__name__)
        raise UserFactsWriteError("the fact could not be saved") from exc
    if committed != facts:
        logger.error("User fact not saved (readback_mismatch)")
        raise UserFactsWriteError("the fact did not read back as saved")
    logger.debug("Stored user fact (%d total)", len(committed))
    return committed[key].value


def quarantine_unreadable_facts(user: str, *, memory_root: Path | None = None) -> Path | None:
    """Explicit recovery: move a corrupt facts file aside, keeping its bytes.

    Returns the quarantine path, or ``None`` when the store was absent or
    readable (a readable store is never moved).
    """
    path = facts_path(user, memory_root)
    with file_transaction(path, discard_abandoned_stages=True):
        if not path.exists():
            return None
        try:
            _read(path)
            return None
        except UserFactsUnreadableError:
            destination = quarantine_file(path, label="unreadable")
    logger.warning("User facts quarantined for recovery")
    return destination


def recall(user: str, key: str, *, memory_root: Path | None = None) -> str | None:
    """Recall a previously stored fact for *user*.

    Args:
        user: The user identifier.
        key: Fact key to look up.
        memory_root: Override the Memory/ directory (used in tests).

    Returns:
        The stored value, or ``None`` if not found.
    """
    record = recall_records(user, memory_root=memory_root).get(key)
    return record.value if record is not None else None


def recall_all(user: str, *, memory_root: Path | None = None) -> dict[str, str]:
    """Return all stored facts for *user* as a dict."""
    return {
        key: record.value for key, record in recall_records(user, memory_root=memory_root).items()
    }


def recall_records(user: str, *, memory_root: Path | None = None) -> dict[str, FactRecord]:
    """Return value and provenance from the same locked owner snapshot."""
    path = facts_path(user, memory_root)
    with file_transaction(path, discard_abandoned_stages=True):
        return _read(path)


def format_facts_for_prompt(user: str, *, memory_root: Path | None = None) -> str | None:
    """Return a compact context string with all stored facts, or ``None`` if empty.

    The string is injected into the system prompt so the LLM can reference
    remembered facts during conversation.

    Example output::

        [Remembered facts about james: dog_name=Max; city=Austin]
    """
    facts = recall_all(user, memory_root=memory_root)
    if not facts:
        return None
    pairs = "; ".join(f"{k}={v}" for k, v in facts.items())
    return f"[Remembered facts about {user}: {pairs}]"
