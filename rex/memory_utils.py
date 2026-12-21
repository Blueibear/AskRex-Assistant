"""Helper utilities for loading Rex memory profiles and metadata."""

from __future__ import annotations

import json
import os
from collections import deque
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from .assistant_errors import ConfigurationError
from .config import load_config, settings
from .identity import validate_user_id
from .placeholder_voice import (
    DEFAULT_PLACEHOLDER_RELATIVE_PATH,
    ensure_placeholder_voice,
)
from .runtime_paths import memory_dir

REPO_ROOT = Path(__file__).resolve().parent.parent
USERS_PATH = REPO_ROOT / "users.json"
HISTORY_FILENAME = "history.jsonl"
HISTORY_META = "history_meta.json"
MAX_PATH_DEPTH = 10  # Maximum directory traversal depth


def _resolve_memory_root(override: str | Path | None) -> Path:
    return memory_dir() if override is None else Path(override)


def _validate_user_key(user_key: str) -> str:
    """Return a canonical user ID; never transform an unsafe identity."""
    return validate_user_id(user_key)


def _validate_path_within(path: Path, base: Path, *, max_depth: int = MAX_PATH_DEPTH) -> Path:
    """Validate that resolved path is within base directory and not too deep."""
    try:
        resolved = path.resolve()
        base_resolved = base.resolve()

        # Check if path is within base directory
        resolved.relative_to(base_resolved)

        # Check depth to prevent deep recursion attacks
        depth = len(resolved.relative_to(base_resolved).parts)
        if depth > max_depth:
            raise ConfigurationError(f"Path depth {depth} exceeds maximum {max_depth}.")

        return resolved
    except (ValueError, OSError) as exc:
        raise ConfigurationError(f"Invalid path: {path} (must be within {base})") from exc


def _ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _history_path(user_key: str, memory_root: Path) -> Path:
    sanitized_key = _validate_user_key(user_key)
    user_dir = memory_root / sanitized_key
    _validate_path_within(user_dir, memory_root)
    return user_dir / HISTORY_FILENAME


def _metadata_path(user_key: str, memory_root: Path) -> Path:
    sanitized_key = _validate_user_key(user_key)
    user_dir = memory_root / sanitized_key
    _validate_path_within(user_dir, memory_root)
    return user_dir / HISTORY_META


def load_users_map(users_path: str | Path = USERS_PATH) -> dict[str, str]:
    try:
        with open(users_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}

    mapping: dict[str, str] = {}
    for email, user in data.items():
        if isinstance(email, str) and isinstance(user, str):
            try:
                mapping[email.lower()] = validate_user_id(user)
            except ValueError:
                continue
    return mapping


def resolve_user_key(
    identifier: str | None,
    users_map: dict[str, str],
    *,
    memory_root: str | Path | None = None,
    profiles: dict[str, dict] | None = None,
) -> str | None:
    if not isinstance(identifier, str) or not identifier:
        return None

    try:
        direct_id = validate_user_id(identifier)
    except ValueError:
        direct_id = None
    if direct_id is not None:
        if profiles and direct_id in profiles:
            return direct_id
        if direct_id in users_map.values():
            return direct_id
        if (_resolve_memory_root(memory_root) / direct_id).is_dir():
            return direct_id

    mapped = users_map.get(identifier.casefold())
    if mapped:
        try:
            return validate_user_id(mapped)
        except ValueError:
            return None

    return None


def load_memory_profile(user_key: str, memory_root: str | Path | None = None) -> dict:
    sanitized_key = _validate_user_key(user_key)
    memory_root_path = _resolve_memory_root(memory_root)
    core_path = memory_root_path / sanitized_key / "core.json"

    # Validate path is within memory root
    core_path = _validate_path_within(core_path, memory_root_path)

    # Get max memory file size from config (defaults to 131072 bytes = 128KB)
    max_memory_bytes = getattr(settings, "memory_max_bytes", 131072) if settings else 131072

    if max_memory_bytes > 0:
        try:
            size = core_path.stat().st_size
        except OSError:
            size = 0
        if size > max_memory_bytes:
            raise ConfigurationError(
                f"Memory profile '{core_path}' exceeds {max_memory_bytes} bytes; refusing to load."
            )
    with open(core_path, encoding="utf-8") as handle:
        return json.load(handle)  # type: ignore[no-any-return]


def load_all_profiles(memory_root: str | Path | None = None) -> dict[str, dict]:
    profiles: dict[str, dict] = {}
    memory_root = _resolve_memory_root(memory_root)
    if not memory_root.is_dir():
        return profiles

    for entry in os.listdir(memory_root):
        path = memory_root / entry
        if not path.is_dir():
            continue

        # Validate entry name is safe
        try:
            sanitized = _validate_user_key(entry)
        except ValueError:
            # Skip directories with invalid names
            continue

        try:
            profile = load_memory_profile(sanitized, memory_root)
        except (FileNotFoundError, json.JSONDecodeError, ConfigurationError):
            continue

        profiles[sanitized] = profile

    return profiles


def _looks_like_placeholder(path: str) -> bool:
    """Return True if the path points to the placeholder voice sample."""
    norm = path.replace("\\", "/").strip()
    if not norm:
        return False
    placeholder = DEFAULT_PLACEHOLDER_RELATIVE_PATH.replace("\\", "/")
    return norm.endswith(placeholder) or norm.split("/")[-1] == placeholder.split("/")[-1]


def _normalise_voice_path(
    raw_path: str,
    *,
    user_key: str | None = None,
    memory_root: str | Path | None = None,
    repo_root: str | Path = REPO_ROOT,
) -> str | None:
    expanded = os.path.expanduser(raw_path)
    original = Path(expanded)

    if _looks_like_placeholder(raw_path):
        return ensure_placeholder_voice(DEFAULT_PLACEHOLDER_RELATIVE_PATH, repo_root=repo_root)  # type: ignore[arg-type]

    candidates = []
    if original.is_absolute():
        candidates.append(original)
    else:
        memory_root_path = _resolve_memory_root(memory_root)
        if user_key:
            candidates.append(memory_root_path / user_key / raw_path)
        candidates.append(memory_root_path / raw_path)
        candidates.append(Path(repo_root) / raw_path)
        candidates.append(original)

    for candidate in candidates:
        try:
            resolved = candidate.expanduser()
            if resolved.exists():
                return str(resolved.resolve())
        except OSError:
            return str(candidate)

    return None


def extract_voice_reference(
    profile: dict,
    *,
    user_key: str | None = None,
    memory_root: str | Path | None = None,
    repo_root: str | Path = REPO_ROOT,
) -> str | None:
    voice_sample = profile.get("voice_sample")
    if isinstance(voice_sample, str) and voice_sample.strip():
        resolved = _normalise_voice_path(
            voice_sample.strip(),
            user_key=user_key,
            memory_root=memory_root,
            repo_root=repo_root,
        )
        if resolved:
            return resolved

    voice = profile.get("voice") if isinstance(profile, dict) else None
    if isinstance(voice, dict):
        candidate = voice.get("sample_path") or voice.get("sample")
        if isinstance(candidate, str) and candidate.strip():
            resolved = _normalise_voice_path(
                candidate.strip(),
                user_key=user_key,
                memory_root=memory_root,
                repo_root=repo_root,
            )
            if resolved:
                return resolved

    return None


def trim_history(history: Iterable[dict], *, limit: int | None = None) -> list[dict]:
    max_items = limit or settings.max_memory_items
    recent: deque[dict] = deque(maxlen=max_items)
    for item in history:
        recent.append(item)
    return list(recent)


def append_history_entry(
    user_key: str,
    entry: dict[str, str],
    *,
    memory_root: str | Path | None = None,
    max_turns: int | None = None,
) -> None:
    cfg = load_config()
    limit = max_turns or cfg.memory_max_turns
    if limit <= 0:
        raise ConfigurationError("History retention limit must be positive.")

    timestamp = entry.setdefault("timestamp", datetime.now(UTC).isoformat())
    if "role" not in entry or "text" not in entry:
        raise ConfigurationError("History entries require 'role' and 'text' fields.")

    sanitized_key = _validate_user_key(user_key)
    memory_root_path = _resolve_memory_root(memory_root)
    user_dir = memory_root_path / sanitized_key
    _validate_path_within(user_dir, memory_root_path)
    _ensure_directory(user_dir)
    history_path = _history_path(sanitized_key, memory_root_path)
    metadata_path = _metadata_path(sanitized_key, memory_root_path)

    existing: list[str] = []
    if history_path.is_file():
        with history_path.open("r", encoding="utf-8") as handle:
            existing = handle.readlines()

    existing.append(json.dumps(entry, ensure_ascii=False) + "\n")
    trimmed = existing[-limit:]
    with history_path.open("w", encoding="utf-8") as handle:
        handle.writelines(trimmed)

    meta = {"total_turns": len(trimmed), "last_updated": timestamp}
    with metadata_path.open("w", encoding="utf-8") as handle:
        json.dump(meta, handle, indent=2)


def load_recent_history(
    user_key: str,
    *,
    limit: int | None = None,
    memory_root: str | Path | None = None,
) -> list[dict[str, str]]:
    history_path = _history_path(user_key, _resolve_memory_root(memory_root))
    if not history_path.is_file():
        return []

    with history_path.open("r", encoding="utf-8") as handle:
        lines = handle.readlines()

    if limit is not None:
        lines = lines[-limit:]

    entries: list[dict[str, str]] = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def export_transcript(
    user_key: str,
    conversation: Iterable[dict[str, str]],
    *,
    transcripts_dir: Path | None = None,
) -> Path:
    sanitized_key = _validate_user_key(user_key)
    cfg = load_config()
    if cfg.transcripts_enabled is not True:
        raise ConfigurationError("Transcript export is disabled in configuration.")

    transcripts_base = Path(transcripts_dir or cfg.transcripts_dir)
    transcripts_root = transcripts_base / sanitized_key
    _validate_path_within(transcripts_root, transcripts_base)
    _ensure_directory(transcripts_root)
    file_path = transcripts_root / f"{datetime.now(UTC).date()}.txt"

    with file_path.open("a", encoding="utf-8") as handle:
        for turn in conversation:
            role = turn.get("role", "unknown")
            text = turn.get("text", "")
            timestamp = turn.get("timestamp") or datetime.now(UTC).isoformat()
            handle.write(f"[{timestamp}] {role}: {text}\n")

    return file_path


__all__ = [
    "load_users_map",
    "resolve_user_key",
    "load_memory_profile",
    "load_all_profiles",
    "extract_voice_reference",
    "trim_history",
    "append_history_entry",
    "load_recent_history",
    "export_transcript",
]
