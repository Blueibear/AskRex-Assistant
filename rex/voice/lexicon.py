"""Innovation C6: owner-scoped spoken-name lexicon.

An owner lists unusual words (product names, places, devices, people) with the
ways speech recognition tends to mishear them. For a spoken turn, a misheard
alias is replaced by its canonical spelling only when that is unambiguous and
safe. Everything else becomes a suggestion that changes nothing:

- spans touching digits, negation, an email address or a credential-like word;
- requests that name a security-sensitive Home target (locks, doors, alarms);
- person names, and aliases claimed by more than one canonical term.

The lexicon never enters the model prompt and never grants authority. Entries
are private to their validated owner and stored apart from memory. Applying it
is off unless ``innovations.phonetic_lexicon`` is exactly true; disabling it
keeps the owner's entries.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from rex.file_transactions import atomic_write_text, file_transaction, is_redirected_path
from rex.identity import validate_user_id
from rex.runtime_paths import user_data_dir

STORE_SCHEMA = "askrex.spoken_lexicon.v1"
MAX_ENTRIES = 200
MAX_ALIASES = 8
MAX_TERM_CHARS = 64
DOMAINS = frozenset({"product", "business", "place", "device", "person", "other"})

_TERM = re.compile(r"^[A-Za-z][A-Za-z' .&-]{0,63}$")
_NEGATION = re.compile(
    r"\b(?:not|no|never|don't|dont|do\s+not|doesn't|isn't|won't|cannot|can't|stop)\b", re.I
)
_CREDENTIAL = re.compile(r"\b(?:password|passcode|pin|code|token|secret|key|login)\b", re.I)
_SENSITIVE_TARGET = re.compile(
    r"\b(?:lock|unlock|door|garage|gate|alarm|disarm|arm|safe|cover)\b", re.I
)
_WINDOW = 24  # characters of context checked on each side of a match


class LexiconError(ValueError):
    """An entry or request was refused; nothing was stored."""


class LexiconUnreadableError(LexiconError):
    """The owner's lexicon exists but cannot be trusted; it is left untouched."""


def _term(value: object, field: str) -> str:
    if not isinstance(value, str) or not _TERM.fullmatch(value.strip()):
        raise LexiconError(f"{field} must be 1 to {MAX_TERM_CHARS} letters, spaces or ' . & -")
    return " ".join(value.split())


@dataclass(frozen=True)
class LexiconEntry:
    entry_id: str
    canonical: str
    aliases: tuple[str, ...]
    domain: str
    provenance: str
    created_at: str
    expires_at: str | None = None

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and datetime.fromisoformat(self.expires_at) <= now


@dataclass(frozen=True)
class LexiconMatch:
    start: int
    end: int
    heard: str
    canonical: str
    entry_id: str
    applied: bool
    reason: str  # "applied" or why it stayed a suggestion


@dataclass(frozen=True)
class LexiconResult:
    text: str
    matches: tuple[LexiconMatch, ...]

    @property
    def applied(self) -> int:
        return sum(1 for m in self.matches if m.applied)

    @property
    def suggested(self) -> int:
        return sum(1 for m in self.matches if not m.applied)


def _validated_entry(
    canonical: object, aliases: object, domain: object, expires_at: object
) -> tuple[str, tuple[str, ...], str, str | None]:
    clean_canonical = _term(canonical, "canonical")
    if not isinstance(aliases, (list, tuple)) or not 1 <= len(aliases) <= MAX_ALIASES:
        raise LexiconError(f"aliases must list 1 to {MAX_ALIASES} heard forms")
    clean_aliases = tuple(dict.fromkeys(_term(a, "alias").lower() for a in aliases))
    if clean_canonical.lower() in clean_aliases:
        raise LexiconError("an alias must differ from the canonical spelling")
    if domain not in DOMAINS:
        raise LexiconError(f"domain must be one of {sorted(DOMAINS)}")
    if expires_at is not None:
        if not isinstance(expires_at, str):
            raise LexiconError("expires_at must be an ISO timestamp")
        try:
            parsed = datetime.fromisoformat(expires_at)
        except ValueError as exc:
            raise LexiconError("expires_at must be an ISO timestamp") from exc
        if parsed.tzinfo is None:
            raise LexiconError("expires_at needs a time zone")
    return clean_canonical, clean_aliases, str(domain), expires_at


class SpokenLexiconStore:
    """Private per-owner entries beneath ``data/users/<owner>/lexicon``."""

    def __init__(self, *, root_for: Callable[[str], Path] | None = None) -> None:
        self._root_for = root_for or (lambda owner: user_data_dir(owner) / "lexicon")

    def _path(self, owner: str) -> Path:
        root = self._root_for(validate_user_id(owner))
        for item in (root.parent, root, root / "terms.json"):
            if is_redirected_path(item):
                raise LexiconUnreadableError("lexicon storage path is redirected")
        return root / "terms.json"

    def _read(self, path: Path) -> list[LexiconEntry]:
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("schema") != STORE_SCHEMA:
                raise LexiconError("unexpected schema")
            entries = []
            for item in raw["entries"]:
                canonical, aliases, domain, expires = _validated_entry(
                    item["canonical"], item["aliases"], item["domain"], item["expires_at"]
                )
                uuid.UUID(hex=str(item["entry_id"]))
                entries.append(
                    LexiconEntry(
                        entry_id=str(item["entry_id"]),
                        canonical=canonical,
                        aliases=aliases,
                        domain=domain,
                        provenance=str(item["provenance"])[:32],
                        created_at=str(item["created_at"])[:40],
                        expires_at=expires,
                    )
                )
            return entries
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise LexiconUnreadableError("lexicon is unreadable") from exc

    @staticmethod
    def _write(path: Path, entries: Sequence[LexiconEntry]) -> None:
        payload = {"schema": STORE_SCHEMA, "entries": [asdict(e) for e in entries]}
        atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")

    def list_entries(self, owner: str) -> list[LexiconEntry]:
        return self._read(self._path(owner))

    def add(
        self,
        owner: str,
        *,
        canonical: str,
        aliases: Sequence[str],
        domain: str,
        expires_at: str | None = None,
    ) -> LexiconEntry:
        clean = _validated_entry(canonical, list(aliases), domain, expires_at)
        entry = LexiconEntry(
            entry_id=uuid.uuid4().hex,
            canonical=clean[0],
            aliases=clean[1],
            domain=clean[2],
            provenance="owner_added",
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            expires_at=clean[3],
        )
        path = self._path(owner)
        with file_transaction(path):
            entries = self._read(path)
            if len(entries) >= MAX_ENTRIES:
                raise LexiconError("the owner's lexicon limit is reached")
            self._write(path, [*entries, entry])
        return entry

    def update(
        self,
        owner: str,
        entry_id: str,
        *,
        aliases: Sequence[str] | None = None,
        domain: str | None = None,
    ) -> LexiconEntry:
        path = self._path(owner)
        with file_transaction(path):
            entries = self._read(path)
            for index, entry in enumerate(entries):
                if entry.entry_id != entry_id:
                    continue
                clean = _validated_entry(
                    entry.canonical,
                    list(aliases) if aliases is not None else list(entry.aliases),
                    domain if domain is not None else entry.domain,
                    entry.expires_at,
                )
                entries[index] = replace(entry, aliases=clean[1], domain=clean[2])
                self._write(path, entries)
                return entries[index]
        raise LexiconError("no such entry for this owner")

    def remove(self, owner: str, entry_id: str) -> None:
        path = self._path(owner)
        with file_transaction(path):
            entries = self._read(path)
            kept = [e for e in entries if e.entry_id != entry_id]
            if len(kept) == len(entries):
                raise LexiconError("no such entry for this owner")
            self._write(path, kept)


def apply_lexicon(
    transcript: str, entries: Sequence[LexiconEntry], *, now: datetime | None = None
) -> LexiconResult:
    """Replace safe unambiguous aliases; report every other match as a suggestion."""
    moment = now or datetime.now(UTC)
    live = [e for e in entries if not e.expired(moment)]
    owners: dict[str, set[str]] = {}
    for entry in live:
        for alias in entry.aliases:
            owners.setdefault(alias, set()).add(entry.canonical)
    sensitive_request = bool(_SENSITIVE_TARGET.search(transcript))

    found: list[LexiconMatch] = []
    taken: list[tuple[int, int]] = []
    for alias in sorted(owners, key=len, reverse=True):  # longest alias wins overlaps
        entry = next(e for e in live if alias in e.aliases)
        pattern = re.compile(
            r"(?<![\w@])" + re.escape(alias).replace(r"\ ", r"\s+") + r"(?![\w@])", re.I
        )
        for match in pattern.finditer(transcript):
            start, end = match.span()
            if any(start < b and a < end for a, b in taken):
                continue
            near = transcript[max(0, start - _WINDOW) : end + _WINDOW]
            if len(owners[alias]) > 1:
                reason = "ambiguous_alias"
            elif entry.domain == "person":
                reason = "person_name"
            elif re.search(r"\d", near):
                reason = "near_number"
            elif _NEGATION.search(near):
                reason = "near_negation"
            elif "@" in near or _CREDENTIAL.search(near):
                reason = "near_credential"
            elif sensitive_request:
                reason = "sensitive_target"
            else:
                reason = "applied"
            canonical = (
                entry.canonical if len(owners[alias]) == 1 else "|".join(sorted(owners[alias]))
            )
            found.append(
                LexiconMatch(
                    start,
                    end,
                    match.group(0),
                    canonical,
                    entry.entry_id,
                    reason == "applied",
                    reason,
                )
            )
            taken.append((start, end))

    found.sort(key=lambda m: m.start)
    pieces: list[str] = []
    cursor = 0
    for item in found:
        if item.applied:
            pieces.append(transcript[cursor : item.start])
            pieces.append(item.canonical)
            cursor = item.end
    pieces.append(transcript[cursor:])
    return LexiconResult(text="".join(pieces), matches=tuple(found))


__all__ = [
    "DOMAINS",
    "LexiconEntry",
    "LexiconError",
    "LexiconMatch",
    "LexiconResult",
    "LexiconUnreadableError",
    "SpokenLexiconStore",
    "apply_lexicon",
]
