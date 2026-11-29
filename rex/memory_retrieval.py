"""Ranked, token-bounded memory selection for prompt context (MEM-01).

Rex must never inject a user's complete memory collection by default.  This
module selects at most ``max_records`` memories (initially 8) within a token
budget (initially 1,500, smaller when the model's context window requires it)
for the current request.

Callers authorize first: candidates passed in must already belong to the
validated requesting user (or an explicitly shared scope).  Ranking never
widens access.

Ranking combines, in order of weight:

* lexical relevance to the request (IDF-weighted term overlap, deterministic
  and local; no embedding or paid provider is required);
* explicit user statements over inferred records;
* recency of the last update.

Duplicates (same normalized text) keep only the newest record, and a record
marked as superseded by a newer one is excluded, so corrections win.

Token counts use a conservative estimate (about three characters per token,
never fewer tokens than words), which over-counts for typical English
tokenizers so the budget is not exceeded.  Pass ``count_tokens`` to use an
actual tokenizer when one is available.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

DEFAULT_MAX_RECORDS = 8
DEFAULT_MAX_TOKENS = 1500
# Share of a model's context window that memory may use at most.
CONTEXT_WINDOW_SHARE = 0.15
_RECENCY_HALF_LIFE_DAYS = 30.0
_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    "a an and are as at be but by do does for from have how i in is it its me my "
    "of on or our so that the their them there these they this to was we what when "
    "where which who why will with you your".split()
)


def estimate_tokens(text: str) -> int:
    """Conservative token estimate: never below the word count or chars / 3."""
    if not text:
        return 0
    return max(len(text.split()), math.ceil(len(text) / 3))


def _terms(text: str) -> list[str]:
    return [word for word in _WORD.findall(text.lower()) if word not in _STOPWORDS]


@dataclass(frozen=True, slots=True)
class MemoryCandidate:
    """One authorized memory record offered for selection."""

    record_id: str
    text: str
    updated_at: datetime
    explicit: bool = True
    superseded_by: str | None = None
    provenance: str = "user_statement"


@dataclass(frozen=True, slots=True)
class MemorySelection:
    records: tuple[MemoryCandidate, ...]
    tokens_used: int
    token_budget: int
    record_limit: int
    considered: int
    dropped_for_budget: int = 0
    reasons: dict[str, str] = field(default_factory=dict)


def memory_budget(
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    context_window: int | None = None,
) -> int:
    """Token budget for memory: the cap, reduced for small context windows."""
    budget = max(0, int(max_tokens))
    if context_window is not None and context_window > 0:
        budget = min(budget, int(context_window * CONTEXT_WINDOW_SHARE))
    return budget


def select_memories(
    query: str,
    candidates: Iterable[MemoryCandidate],
    *,
    now: datetime | None = None,
    max_records: int = DEFAULT_MAX_RECORDS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    context_window: int | None = None,
    count_tokens: Callable[[str], int] = estimate_tokens,
    prompt_user_id: str | None = None,
    render: Callable[[Sequence[MemoryCandidate]], str] | None = None,
) -> MemorySelection:
    """Select the most useful memories for *query* within the limits.

    When every live candidate fits within both limits they are all returned
    (in relevance order); otherwise only the highest-ranked records that fit
    are kept. When ``prompt_user_id`` is supplied, count the complete rendered
    memory block, including its label and separators. A custom renderer can
    supply a different block. Skip candidates that would exceed the budget.
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    limit = max(0, int(max_records))
    budget = memory_budget(max_tokens=max_tokens, context_window=context_window)
    pool = _live_candidates(candidates)
    ranked = _rank(query, pool, current)
    chosen: list[MemoryCandidate] = []
    used = 0
    dropped = 0
    for candidate, _score in ranked:
        if len(chosen) >= limit:
            break
        if render is not None:
            total = count_tokens(render([*chosen, candidate]))
        elif prompt_user_id is None:
            total = used + count_tokens(candidate.text)
        else:
            total = count_tokens(_format_records(prompt_user_id, [*chosen, candidate]))
        if total > budget:
            dropped += 1
            continue
        chosen.append(candidate)
        used = total
    return MemorySelection(
        records=tuple(chosen),
        tokens_used=used,
        token_budget=budget,
        record_limit=limit,
        considered=len(pool),
        dropped_for_budget=dropped,
    )


def _live_candidates(candidates: Iterable[MemoryCandidate]) -> list[MemoryCandidate]:
    """Drop superseded records and keep only the newest of identical texts."""
    by_text: dict[str, MemoryCandidate] = {}
    for candidate in candidates:
        if candidate.superseded_by or not candidate.text.strip():
            continue
        key = " ".join(candidate.text.lower().split())
        kept = by_text.get(key)
        if kept is None or candidate.updated_at > kept.updated_at:
            by_text[key] = candidate
    return list(by_text.values())


def _rank(
    query: str, pool: Sequence[MemoryCandidate], now: datetime
) -> list[tuple[MemoryCandidate, float]]:
    query_terms = set(_terms(query))
    documents = [set(_terms(candidate.text)) for candidate in pool]
    total = len(pool) or 1
    frequency: dict[str, int] = {}
    for terms in documents:
        for term in terms:
            frequency[term] = frequency.get(term, 0) + 1
    scored: list[tuple[MemoryCandidate, float, int]] = []
    for index, (candidate, terms) in enumerate(zip(pool, documents, strict=True)):
        overlap = query_terms & terms
        relevance = sum(math.log(1 + total / frequency[term]) for term in overlap)
        age_days = max(0.0, (now - candidate.updated_at.astimezone(UTC)).total_seconds() / 86400)
        recency = 0.5 ** (age_days / _RECENCY_HALF_LIFE_DAYS)
        score = relevance * 10 + (1.0 if candidate.explicit else 0.0) + recency
        scored.append((candidate, score, index))
    # Ties keep the caller's order so small stores render as before.
    scored.sort(key=lambda item: (-item[1], item[2]))
    return [(candidate, score) for candidate, score, _index in scored]


def _format_records(user_id: str, records: Sequence[MemoryCandidate]) -> str:
    pairs = "; ".join(record.text for record in records)
    return f"[Remembered facts about {user_id}: {pairs}]"


def format_selection(user_id: str, selection: MemorySelection) -> str | None:
    """Render selected memories for the prompt, or ``None`` when empty."""
    return _format_records(user_id, selection.records) if selection.records else None


__all__ = [
    "CONTEXT_WINDOW_SHARE",
    "DEFAULT_MAX_RECORDS",
    "DEFAULT_MAX_TOKENS",
    "MemoryCandidate",
    "MemorySelection",
    "estimate_tokens",
    "format_selection",
    "memory_budget",
    "select_memories",
]
