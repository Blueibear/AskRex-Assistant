"""Innovation C8: two-depth answers for spoken replies.

The spoken answer is a verbatim prefix of the same verified final text, so it
cannot state a fact the full answer does not. No second model call is made.
When the omitted text carries a qualification (a negation, exception, warning,
uncertainty or failure) or a question, the full answer is spoken instead,
because a short answer without it could mislead or hide what Rex is asking.

The omitted remainder is held in memory only, for one owner and one trusted
turn origin (source and paired device), for a short time and for one use. A
later "tell me more" from a different owner or device, after expiry, or after
any unrelated turn by that owner finds nothing. Nothing is written to disk or
to any shared cache.

Off unless ``innovations.two_depth_answers`` is exactly true.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from rex.identity import validate_user_id

DEFAULT_SPOKEN_CHARS = 220
CONTINUATION_TTL_SECONDS = 120.0
MAX_CONTINUATIONS = 256
CONTINUATION_OFFER = "Say tell me more for the rest."

_ABBREVIATIONS = frozenset(
    {"mr", "mrs", "ms", "dr", "st", "vs", "etc", "e.g", "i.e", "jr", "sr", "no", "approx"}
)
_QUALIFIERS = re.compile(
    r"\b(?:however|but|except|unless|not|no|never|only|although|though|warning|caution|"
    r"careful|note|uncertain|unverified|unconfirmed|may|might|could\s+not|cannot|can't|"
    r"won't|didn't|doesn't|isn't|wasn't|failed|fails|risk|danger|unsafe|approximately|"
    r"estimate|estimated)\b",
    re.IGNORECASE,
)
_TELL_ME_MORE = re.compile(
    r"^\s*(?:(?:rex|okay|ok|please|yes|sure)[\s,]+)*"
    r"(?:tell\s+me\s+more(?:\s+about\s+(?:that|it))?|more\s+details?|go\s+on|keep\s+going)"
    r"(?:[\s,]+please)?[\s.!?]*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TwoDepthRendering:
    """``spoken`` is what to say; ``remainder`` is held back, or ``None``."""

    spoken: str
    remainder: str | None


def _sentences(text: str) -> list[str]:
    """Split on sentence ends and line breaks, keeping common abbreviations whole."""
    parts: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        start = 0
        for match in re.finditer(r"[.!?]+(?=\s+\S)", line):
            word = line[start : match.start()].rsplit(None, 1)[-1:] or [""]
            if word[0].lower().rstrip(".") in _ABBREVIATIONS or len(word[0]) == 1:
                continue
            parts.append(line[start : match.end()].strip())
            start = match.end()
        tail = line[start:].strip()
        if tail:
            parts.append(tail)
    return parts


def render_two_depth(
    text: str, *, max_spoken_chars: int = DEFAULT_SPOKEN_CHARS
) -> TwoDepthRendering:
    """Choose a safe spoken summary of *text*; fall back to the whole answer."""
    whole = TwoDepthRendering(spoken=text, remainder=None)
    if len(text) <= max_spoken_chars:
        return whole
    sentences = _sentences(text)
    if len(sentences) < 2:
        return whole
    taken: list[str] = []
    used = 0
    for sentence in sentences:
        extra = len(sentence) + (1 if taken else 0)
        if used + extra > max_spoken_chars:
            break
        taken.append(sentence)
        used += extra
    if not taken or len(taken) == len(sentences):
        return whole
    rest = sentences[len(taken) :]
    if any(_QUALIFIERS.search(sentence) for sentence in rest):
        return whole
    # A held-back question would leave the owner unable to answer what Rex asked.
    if any("?" in sentence for sentence in rest):
        return whole
    summary = " ".join(taken)
    if summary[-1:] not in ".!?":
        return whole
    return TwoDepthRendering(spoken=f"{summary} {CONTINUATION_OFFER}", remainder=" ".join(rest))


def is_tell_me_more(transcript: str) -> bool:
    return bool(_TELL_ME_MORE.match(transcript or ""))


ContinuationKey = tuple[str, str, str]


class ContinuationStore:
    """Single-use, expiring, owner-and-origin scoped remainders held in memory."""

    def __init__(
        self,
        *,
        ttl_seconds: float = CONTINUATION_TTL_SECONDS,
        max_entries: int = MAX_CONTINUATIONS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[ContinuationKey, tuple[str, float]] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key(user_id: str, source: str, device_id: str | None) -> ContinuationKey:
        return (validate_user_id(user_id), str(source), device_id or "")

    def put(self, key: ContinuationKey, remainder: str) -> None:
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = (remainder, self._clock() + self._ttl)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def take(self, key: ContinuationKey) -> str | None:
        """Remove and return the remainder if it is still current."""
        with self._lock:
            entry = self._entries.pop(key, None)
        if entry is None or self._clock() >= entry[1]:
            return None
        return entry[0]

    def discard_owner(self, user_id: str) -> None:
        """Drop every remainder for one owner (sign-out, revocation, profile switch)."""
        owner = validate_user_id(user_id)
        with self._lock:
            for key in [k for k in self._entries if k[0] == owner]:
                del self._entries[key]


_STORE = ContinuationStore()


def continuation_store() -> ContinuationStore:
    return _STORE


__all__ = [
    "CONTINUATION_OFFER",
    "ContinuationStore",
    "TwoDepthRendering",
    "continuation_store",
    "is_tell_me_more",
    "render_two_depth",
]
