"""Response assembly for assistant replies (US-017).

Extracted from ``rex.assistant.Assistant.generate_reply``.  Handles
response cache lookup/write, TTS text normalization, suggestion
generation, and follow-up extraction so that ``generate_reply`` reads
as a thin orchestration spec.
"""

from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE, Citation, ResponseEvidence
from rex.response.arithmetic import is_verified_arithmetic_reply
from rex.response.conversational import is_conversational_reply

logger = logging.getLogger(__name__)


_FICTION_RESPONSE_PATTERN = re.compile(
    r"\b(?:once upon a time|dragon|wizard|enchanted|kingdom|fairy tale)\b", re.IGNORECASE
)
_SUBJECTIVE_OPINION_PATTERN = re.compile(
    r"^\s*i\s+(?:prefer|like|would choose|feel)\b[^,;:]{0,120}[.!]?\s*$", re.IGNORECASE
)
_FACTUAL_ANCHOR_PATTERN = re.compile(
    r"\b(?:today|yesterday|tomorrow|current|real(?:-world)?|actual|weather|"
    r"temperature|stock(?:\s+price)?|share\s+price|ticker|\d{1,4}(?:[.,]\d+)?|"
    r"(?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_NAMED_FACT_PATTERN = re.compile(
    r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}\s+"
    r"(?:is|was|were|has|had|hosted|opened|won|lost|served|became|died|"
    r"happened|occurred)\b"
)
_PAST_EVENT_PATTERN = re.compile(
    r"\b(?:opened|hosted|won|lost|served|became|died|happened|occurred)\b",
    re.IGNORECASE,
)
_DECLARATIVE_FACT_PATTERN = re.compile(
    r"\b(?:[A-Za-z][A-Za-z'-]*|\d+)\s+(?:is|are|was|were|has|have|had|"
    r"contains|includes|costs|weighs|lives|works|means|exists|exist|flies|"
    r"live|contain|include|cost|weigh|work|mean|possesses|possess|orbits|orbit|"
    r"causes|cause|belongs|belong|produces|produce|occurs|occur)\b",
    re.IGNORECASE,
)


def _is_demonstrably_non_factual_model_response(response: str, response_kind: object) -> bool:
    """Accept only narrow, response-text-proven uncited creative or opinion output.

    Request framing is deliberately insufficient.  The response itself must have
    an explicit non-factual marker and must not contain a simple real-world
    anchor, declarative assertion, named assertion, or past-event assertion.
    Ambiguous output fails closed to the normal evidence requirement.
    """
    if not isinstance(response_kind, str) or not response.strip():
        return False
    if (
        _FACTUAL_ANCHOR_PATTERN.search(response)
        or _DECLARATIVE_FACT_PATTERN.search(response)
        or _NAMED_FACT_PATTERN.search(response)
        or _PAST_EVENT_PATTERN.search(response)
    ):
        return False
    if response_kind == "fiction":
        return bool(_FICTION_RESPONSE_PATTERN.search(response))
    if response_kind == "opinion":
        return bool(_SUBJECTIVE_OPINION_PATTERN.search(response))
    return False


_DISPLAY_LABELS = frozenset({"Additional info:"})


def _is_conversational_model_reply(response: str) -> bool:
    """Apply the R1 conversational allow-list to the complete delivered body.

    Every delivered sentence is checked, whatever produced it: a harmless
    model prefix cannot carry appended plugin or enrichment text past the
    gate, and a display label such as "Additional info" is not provenance
    (F2).  Tool results never ground model prose; Rex renders local tool
    results itself (F1).
    """
    # The display label itself asserts nothing; every line under it is still
    # validated like any other delivered sentence.
    body = "\n".join(line for line in response.splitlines() if line.strip() not in _DISPLAY_LABELS)
    return is_conversational_reply(body)


def home_assistant_status_message(
    status: str,
    *,
    entity_id: str,
    detail: str | None = None,
    expected: dict[str, Any] | None = None,
) -> str:
    """Render Home Assistant outcomes without overstating verification evidence."""
    friendly = entity_id.replace("_", " ").replace(".", " ")
    if status == "verified":
        expected_state = expected.get("state") if isinstance(expected, dict) else None
        if isinstance(expected_state, str) and expected_state:
            return f"Confirmed {friendly} is {expected_state.replace('_', ' ')}."
        return f"Confirmed the requested state for {friendly}."
    if status == "attempted_unverified":
        return f"I tried to update {friendly}, but I could not verify the result."
    if status == "completed":
        return f"I asked HA to update {friendly}."
    if status == "confirmation_required":
        return detail or f"Please confirm the requested change to {friendly}."
    if status == "denied":
        return f"I did not change {friendly}. {detail or 'The action was denied.'}"
    return f"That failed because {detail or 'Home Assistant reported an error.'}"


# ---------------------------------------------------------------------------
# TTS cleaning helpers
# ---------------------------------------------------------------------------

_MD_HEADER = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MD_BOLD_ITALIC = re.compile(r"\*{1,3}(.+?)\*{1,3}", re.DOTALL)
_MD_INLINE_CODE = re.compile(r"`{1,3}(.+?)`{1,3}", re.DOTALL)
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _clean_for_tts(text: str) -> str:
    """Strip common markdown formatting for TTS readback."""
    text = _MD_HEADER.sub("", text)
    text = _MD_BOLD_ITALIC.sub(r"\1", text)
    text = _MD_INLINE_CODE.sub(r"\1", text)
    text = _MD_LINK.sub(r"\1", text)
    return text.strip()


# ---------------------------------------------------------------------------
# FinalResponse
# ---------------------------------------------------------------------------


@dataclass
class FinalResponse:
    """Fully assembled response returned by :class:`ResponseBuilder`."""

    text: str
    tts_text: str
    suggestions: list[str] = field(default_factory=list)
    followups: list[str] = field(default_factory=list)
    cache_hit: bool = False
    citations: tuple[Citation, ...] = ()
    evidence_errors: tuple[str, ...] = ()
    terminal_evidence: dict[str, object] | None = None


# ---------------------------------------------------------------------------
# ResponseBuilder
# ---------------------------------------------------------------------------


class ResponseBuilder:
    """Assemble the final response from an action result.

    Handles (in order):

    1. Response cache write (``rex.response_cache.ResponseCache``)
    2. TTS text normalization (strip markdown formatting)
    3. Suggestion surfacing (``rex.suggestions.engine.SuggestionEngine``)
    4. Follow-up extraction (``rex.followup_engine.FollowupEngine``)

    Args:
        settings:         App config/settings object.
        response_cache:   Optional :class:`~rex.response_cache.ResponseCache` instance.
        suggestion_engine: Optional :class:`~rex.suggestions.engine.SuggestionEngine`.
        followup_engine:  Optional follow-up engine instance.
        evidence_now:     Optional UTC clock for deterministic evidence validation.
    """

    def __init__(
        self,
        *,
        settings: Any = None,
        response_cache: Any = None,
        suggestion_engine: Any = None,
        followup_engine: Any = None,
        evidence_now: datetime | None = None,
    ) -> None:
        self._settings = settings
        self._cache = response_cache
        self._suggestion_engine = suggestion_engine
        self._followup_engine = followup_engine
        # An explicit clock keeps the deterministic evidence boundary testable
        # without weakening the production freshness check.
        self._evidence_now = evidence_now

    # ------------------------------------------------------------------
    # Cache lookup (pre-dispatch fast path)
    # ------------------------------------------------------------------

    def check_cache(self, transcript: str, *, user_id: str | None = None) -> str | None:
        """Return a cached response for *transcript*, or ``None`` on miss/bypass.

        Delegates to :meth:`~rex.response_cache.ResponseCache.get`.  When
        *user_id* is given the lookup is confined to that user's cache
        partition so one user never receives another user's cached answer.
        Returns ``None`` when no cache is configured.
        """
        if self._cache is None:
            return None
        if user_id is None:
            return self._cache.get(transcript)  # type: ignore[no-any-return]
        return self._cache.get(transcript, user_id=user_id)  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Primary entry point
    # ------------------------------------------------------------------

    def build(
        self,
        action_result: Any,
        context: Any,
        *,
        transcript: str = "",
        user_id: str | None = None,
    ) -> FinalResponse:
        """Build a :class:`FinalResponse` from an :class:`~rex.actions.dispatcher.ActionResult`.

        Args:
            action_result: Result from :class:`~rex.actions.dispatcher.ActionDispatcher`.
            context:       :class:`~rex.context.builder.ContextPackage` from the context builder.
            transcript:    The original user transcript; used as the cache key for the PUT.
            user_id:       Owner of the cache entry; confines the PUT to that
                           user's partition (issue #303).

        Returns:
            A fully populated :class:`FinalResponse`.
        """
        base_text = action_result.response
        citations: tuple[Citation, ...] = ()
        evidence_errors: tuple[str, ...] = ()
        terminal_evidence: dict[str, object] | None = None
        evidence = getattr(action_result, "evidence", None)
        if isinstance(evidence, ResponseEvidence):
            validation = evidence.validate_response(
                base_text,
                requester_user_id=user_id,
                now=self._evidence_now,
            )
            citations = validation.citations
            evidence_errors = validation.errors
            if not validation.accepted:
                base_text = UNSUPPORTED_FACTUAL_RESPONSE
            else:
                terminal_evidence = evidence.terminal_evidence(
                    base_text,
                    requester_user_id=user_id,
                    now=self._evidence_now,
                )
        elif getattr(action_result, "requires_evidence", False) is True or (
            getattr(action_result, "model_generated", False) is True
            and not _is_demonstrably_non_factual_model_response(
                base_text, getattr(action_result, "model_response_kind", None)
            )
            and not _is_conversational_model_reply(base_text)
            # A calculation needs correctness, not a source: only a reply made
            # entirely of arithmetic that exact evaluation reproduces passes.
            and not is_verified_arithmetic_reply(base_text, transcript)
        ):
            evidence_errors = ("factual response has no evidence",)
            base_text = UNSUPPORTED_FACTUAL_RESPONSE
        text = base_text
        if not evidence_errors and "?" not in text:
            contextual = self._take_contextual_suggestion(user_id)
            if contextual:
                text = f"{text.rstrip()} By the way, {contextual}"
        tts_text = _clean_for_tts(text)
        suggestions = [] if evidence_errors else self._get_suggestions(user_id)
        followups = self._get_followups(user_id)

        # Cache PUT: store result so identical future queries skip the LLM.
        if self._cache is not None and transcript:
            if user_id is None:
                self._cache.put(transcript, base_text)
            else:
                self._cache.put(transcript, base_text, user_id=user_id)

        return FinalResponse(
            text=text,
            tts_text=tts_text,
            suggestions=suggestions,
            followups=followups,
            cache_hit=False,
            citations=citations,
            evidence_errors=evidence_errors,
            terminal_evidence=terminal_evidence,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _take_contextual_suggestion(self, user_id: str | None = None) -> str | None:
        engine = self._suggestion_engine
        if engine is None or not user_id:
            return None
        if inspect.getattr_static(engine, "take_contextual_text", None) is None:
            return None
        try:
            spoken = engine.take_contextual_text(user_id)
        except Exception as exc:
            logger.debug("Failed to get contextual suggestion: %s", type(exc).__name__)
            return None
        return spoken if isinstance(spoken, str) and spoken else None

    def _get_suggestions(self, user_id: str | None = None) -> list[str]:
        """Return *user_id*'s pending automation suggestion text.

        Pending suggestions are per-user (issue #303); without a *user_id* no
        suggestion is surfaced (fail closed).
        """
        engine = self._suggestion_engine
        if engine is None or not user_id:
            return []
        try:
            spoken = engine.pending_spoken_text(user_id, include_contextual=False)
            if spoken:
                return [str(spoken)]
        except Exception as exc:
            logger.debug("Failed to get suggestions from engine: %s", exc)
        return []

    def _get_followups(self, user_id: str | None = None) -> list[str]:
        """Return *user_id*'s formatted follow-up prompts from the engine.

        Follow-up cues are per-user (issue #303); without a *user_id* no
        cue state is read (fail closed).
        """
        engine = self._followup_engine
        if engine is None or not user_id:
            return []
        if not hasattr(engine, "format_followups"):
            return []
        try:
            followups_text = engine.format_followups(user_id)
            if followups_text:
                return [str(followups_text)]
        except Exception as exc:
            logger.debug("format_followups failed: %s", exc)
        return []


__all__ = [
    "FinalResponse",
    "ResponseBuilder",
    "_clean_for_tts",
    "home_assistant_status_message",
]
