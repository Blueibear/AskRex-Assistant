"""Typed, fail-closed evidence checks for factual assistant responses.

This is deliberately a deterministic boundary, not an LLM self-review.  The
canonical tool dispatcher registers the retrieved record it actually used,
then producers attach claims to that record.  The public adapter may render
only citations returned by this module, never producer-supplied titles or
URLs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from math import isfinite
from numbers import Real
from typing import Any
from urllib.parse import urlparse

from rex.identity import validate_user_id
from rex.runtime.cancellation import current_turn_cancellation


def _normalise_claim_text(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


_SUPPORT_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "the",
        "to",
        "will",
    }
)


_MATERIAL_CONDITION_WORDS = frozenset(
    {
        "after",
        "before",
        "during",
        "except",
        "for",
        "if",
        "in",
        "only",
        "on",
        "unless",
        "until",
        "under",
        "upon",
        "when",
        "while",
        "with",
    }
)
_MATERIAL_CONDITION_PHRASES = frozenset(
    {
        ("as", "long", "as"),
        ("in", "the", "event"),
        ("conditional", "on"),
        ("depending", "on"),
        ("in", "case"),
        ("provided", "that"),
        ("subject", "to"),
    }
)
_SENTENCE_BOUNDARIES = frozenset({".", "!", "?", ";"})
_CLOCK_TIME_ZONE_TOKENS = frozenset({"am", "gmt", "pm", "utc"})


def _sentence_tokens_before(tokens: list[str], position: int) -> list[str]:
    """Return tokens in the assertion sentence preceding ``position``."""
    start = position
    while start > 0 and tokens[start - 1] not in _SENTENCE_BOUNDARIES:
        start -= 1
    return tokens[start:position]


def _sentence_tokens_after(tokens: list[str], position: int) -> list[str]:
    """Return tokens in the assertion sentence following ``position``."""
    trailing = []
    for token in tokens[position:]:
        if token in _SENTENCE_BOUNDARIES:
            break
        trailing.append(token)
    return trailing


def _contains_material_condition(tokens: list[str]) -> bool:
    """Return whether sentence tokens include a bounded condition marker."""
    if _is_clock_timestamp_framing(tokens):
        return False
    return any(token in _MATERIAL_CONDITION_WORDS for token in tokens) or any(
        tuple(tokens[index : index + len(phrase)]) == phrase
        for phrase in _MATERIAL_CONDITION_PHRASES
        for index in range(len(tokens) - len(phrase) + 1)
    )


def _is_clock_timestamp_framing(tokens: list[str]) -> bool:
    """Recognize a leading clock timestamp without accepting a condition.

    A record such as ``At 12:00 UTC, the temperature is 12 C`` identifies
    when the observation was made.  It does not narrow the asserted value in
    the way ``At reduced speed, the bridge is safe`` does.  Keep this narrow:
    dates, prose, and non-clock ``at`` phrases remain subject to the normal
    fail-closed condition rule.
    """
    if len(tokens) < 3 or tokens[0] != "at" or not tokens[1].isdigit() or not tokens[2].isdigit():
        return False
    return all(
        token in _SUPPORT_STOP_WORDS or token in _CLOCK_TIME_ZONE_TOKENS for token in tokens[3:]
    )


def _has_material_trailing_qualification(tokens: list[str]) -> bool:
    """Reject any material same-sentence text that narrows a bare claim."""
    return any(token not in _SUPPORT_STOP_WORDS for token in tokens)


def _assertion_is_supported(claim_text: str, excerpt: str) -> bool:
    """Return whether a bounded excerpt deterministically supports a claim.

    This is intentionally a narrow lexical boundary, not a semantic model.
    It accepts a direct assertion embedded in a dated/attributed observation,
    but rejects topic-only matches, qualifiers (including negation), and
    relation/order reversals. Ambiguous paraphrases fail closed until they have
    a separately tested entailment mechanism.
    """
    claim_tokens = re.findall(r"[a-z0-9]+", claim_text.casefold())
    # Preserve sentence boundaries so a condition in a later sentence does
    # not invalidate an otherwise direct assertion.
    excerpt_tokens = re.findall(r"[a-z0-9]+|[.!?;]", excerpt.casefold())
    claim_terms = [token for token in claim_tokens if token not in _SUPPORT_STOP_WORDS]
    if not claim_terms:
        return False

    # A bag-of-words comparison cannot distinguish "dog bites man" from
    # "man bites dog", and misses qualifiers in "not entirely safe". Require
    # the meaningful assertion terms to occur in claim order. Any intervening
    # non-stop word changes the assertion and is deliberately unsupported at
    # this deterministic boundary. This permits source framing such as
    # "At 12:00 UTC, the temperature is 12 C", while keeping semantic
    # paraphrase handling out of this fail-closed check.
    for start, token in enumerate(excerpt_tokens):
        if token != claim_terms[0]:
            continue
        position = start + 1
        matched = True
        for expected in claim_terms[1:]:
            while (
                position < len(excerpt_tokens) and excerpt_tokens[position] in _SUPPORT_STOP_WORDS
            ):
                position += 1
            if position >= len(excerpt_tokens) or excerpt_tokens[position] != expected:
                matched = False
                break
            position += 1
        preceding = _sentence_tokens_before(excerpt_tokens, start)
        trailing = _sentence_tokens_after(excerpt_tokens, position)
        if (
            matched
            and not _contains_material_condition(preceding)
            and not _has_material_trailing_qualification(trailing)
        ):
            return True
    return False


class ClaimKind(StrEnum):
    OBSERVED = "observed"
    USER_PROVIDED = "user_provided"
    CALCULATED = "calculated"
    INFERENCE = "inference"
    HYPOTHESIS = "hypothesis"
    ESTIMATE = "estimate"
    OPINION = "opinion"
    FICTION = "fiction"


class VerificationStatus(StrEnum):
    VERIFIED = "verified"
    RETRIEVED = "retrieved"
    USER_ASSERTED = "user_asserted"
    UNVERIFIED = "unverified"


class TrustLevel(StrEnum):
    FIRST_PARTY = "first_party"
    PRIMARY = "primary"
    USER_PROVIDED = "user_provided"
    THIRD_PARTY = "third_party"


@dataclass(frozen=True, slots=True)
class SourceEvidence:
    """A bounded record returned by a real retrieval or local document read."""

    source_id: str
    locator: str
    title: str
    publisher: str
    retrieved_at: datetime
    excerpt: str | None = None
    record_key: str | None = None
    published_at: datetime | None = None
    updated_at: datetime | None = None
    permissions: frozenset[str] = frozenset()
    trust_level: TrustLevel = TrustLevel.THIRD_PARTY
    verification_status: VerificationStatus = VerificationStatus.RETRIEVED
    owner_user_id: str | None = None
    expose_locator: bool = True

    def __post_init__(self) -> None:
        if not self.source_id.strip() or not self.title.strip() or not self.publisher.strip():
            raise ValueError("Evidence source requires source_id, title, and publisher")
        if not self.excerpt and not self.record_key:
            raise ValueError("Evidence source requires a bounded excerpt or record_key")
        if self.excerpt is not None and len(self.excerpt) > 2000:
            raise ValueError("Evidence excerpt exceeds the 2000-character bound")
        if self.retrieved_at.tzinfo is None:
            raise ValueError("Evidence retrieval time must be timezone-aware")
        parsed = urlparse(self.locator)
        if not self.locator.startswith("local:") and parsed.scheme not in {"http", "https"}:
            raise ValueError("Evidence locator must be a retrieved URL or local document ID")
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Non-local evidence URLs must use HTTPS")


EVIDENCE_LEDGER_MAX_SOURCES = 32
CLAIM_CONFIDENCE_LABELS = frozenset({"low", "medium", "high"})


class EvidenceLedger:
    """Per-turn, requester-bound record of provider-observed retrievals.

    Threat model (``docs/security/FCT01_EVIDENCE_PROVENANCE.md``): the trusted
    computing base is first-party Rex Core code running in this process.  The
    ledger defends against *data* that claims provenance it does not have:
    language-model output, tool/plugin return values, remote OpenClaw/MCP
    results, client-supplied fields, deserialized records, and
    producer-constructed :class:`SourceEvidence` objects.  It is not, and
    cannot be, an isolation boundary against arbitrary code running in the
    same Python process; untrusted executable code must run behind a process
    boundary (OpenClaw, MCP, a Forge sandbox) where it can only return data.

    Properties enforced here:

    * There is no module-level or class-level store.  A ledger exists only for
      the turn that created it and is reachable only through references the
      canonical action path passes explicitly.
    * A ledger is bound to one requester.  Validation for another requester
      fails closed, so cross-user or cross-turn reuse is impossible by data.
    * Entries are admitted only by ``ToolDispatcher.source_from_retrieval_receipt``
      after that dispatcher verifies a single-use receipt it issued itself
      for a completed canonical provider retrieval.
    * Validation renders citation metadata from the admitted entry.  A
      producer-supplied source with the same ID but different metadata is
      rejected rather than trusted.
    * Size is bounded so a misbehaving loop cannot grow it without limit.
    """

    __slots__ = ("_entries", "_max_sources", "_requester_user_id", "_turn")

    def __init__(
        self,
        *,
        requester_user_id: str | None,
        max_sources: int = EVIDENCE_LEDGER_MAX_SOURCES,
    ) -> None:
        if max_sources < 1 or max_sources > 256:
            raise ValueError("evidence ledger bound must be between 1 and 256")
        self._requester_user_id = (
            validate_user_id(requester_user_id) if requester_user_id is not None else None
        )
        self._max_sources = max_sources
        self._entries: dict[str, SourceEvidence] = {}
        self._turn = current_turn_cancellation()

    def belongs_to_current_turn(self) -> bool:
        """Bind admission to the same runtime turn, including across worker threads."""
        return self._turn is current_turn_cancellation()

    @property
    def requester_user_id(self) -> str | None:
        return self._requester_user_id

    def __len__(self) -> int:
        return len(self._entries)

    def resolve(self, source_id: str) -> SourceEvidence | None:
        """Return the admitted retrieval for ``source_id``, if any."""
        return self._entries.get(source_id)

    def _admit(self, source: SourceEvidence) -> SourceEvidence:
        """Record a dispatcher-verified retrieval.

        Called only by ``ToolDispatcher.source_from_retrieval_receipt``; a
        repository guard test fails if any other ``rex`` module references
        this method.  Python naming is not a security boundary: this guard
        prevents accidental first-party misuse, while the threat model above
        explains why untrusted code is kept out of process instead.
        """
        if not isinstance(source, SourceEvidence):
            raise ValueError("evidence ledger accepts only SourceEvidence")
        if source.owner_user_id is not None and source.owner_user_id != self._requester_user_id:
            raise ValueError("private evidence is not owned by this ledger's requester")
        if source.source_id in self._entries:
            raise ValueError("evidence source already admitted to this turn")
        if len(self._entries) >= self._max_sources:
            raise ValueError("evidence ledger is full for this turn")
        self._entries[source.source_id] = source
        return source


@dataclass(frozen=True, slots=True)
class PrivateRetrievalRecord:
    """Private retrieval data emitted by a canonical authorized reader.

    This value is data, not a citation capability.  A dispatcher accepts it
    only from its configured canonical private reader, and only for the record
    owner.  Arbitrary same-name tool handlers cannot issue a receipt.
    """

    locator: str
    title: str
    publisher: str
    excerpt: str
    owner_user_id: str
    permissions: frozenset[str] = frozenset({"evidence.read"})
    record_key: str | None = None
    trust_level: TrustLevel = TrustLevel.FIRST_PARTY
    verification_status: VerificationStatus = VerificationStatus.RETRIEVED
    expose_locator: bool = False

    def __post_init__(self) -> None:
        if not self.owner_user_id.strip() or not self.excerpt.strip():
            raise ValueError("private retrieval requires an owner and bounded excerpt")
        object.__setattr__(self, "owner_user_id", validate_user_id(self.owner_user_id))
        if "evidence.read" not in self.permissions:
            raise ValueError("private retrieval requires evidence.read permission")


@dataclass(frozen=True, slots=True)
class WebSearchRetrievalRecord:
    """Provider-returned web result with its provenance kept as data.

    A formatted assistant/tool string is not retrieval provenance.  The
    built-in provider adapter must instead preserve the source fields from
    the provider response in this record.  The dispatcher refuses to issue a
    citation receipt for a plain string or an arbitrary mapping.
    """

    locator: str
    title: str
    excerpt: str
    publisher: str | None = None
    published_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        parsed = urlparse(self.locator)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("web retrieval requires a provider-returned HTTPS URL")
        if not self.title.strip() or not self.excerpt.strip():
            raise ValueError("web retrieval requires a title and bounded excerpt")
        if len(self.excerpt) > 2000:
            raise ValueError("web retrieval excerpt exceeds the 2000-character bound")


@dataclass(frozen=True, slots=True)
class WeatherRetrievalRecord:
    """Immutable snapshot of a canonical weather provider observation.

    ``ToolResult.output`` remains the tool's compatibility payload and is
    mutable. Evidence receipts must instead retain this validated value object
    so callers cannot alter a completed retrieval before citation projection.
    """

    city: str
    description: str
    temp_f: int | float
    temp_c: int | float
    humidity: int | float
    wind_mph: int | float

    @classmethod
    def from_provider(cls, output: dict[str, Any]) -> WeatherRetrievalRecord:
        fields = ("city", "description", "temp_f", "temp_c", "humidity", "wind_mph")
        if any(field not in output for field in fields):
            raise ValueError("weather receipt lacks required provider fields")
        city = output["city"]
        description = output["description"]
        numeric_values = tuple(output[field] for field in fields[2:])
        if (
            not isinstance(city, str)
            or not city.strip()
            or not isinstance(description, str)
            or not description.strip()
            or any(
                isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value)
                for value in numeric_values
            )
        ):
            raise ValueError("weather receipt has invalid provider fields")
        return cls(
            city=city,
            description=description,
            **dict(zip(fields[2:], numeric_values, strict=True)),
        )


def web_search_retrieval_from_provider(result: Any) -> WebSearchRetrievalRecord:
    """Validate the first structured result returned by the configured provider.

    Providers must return a mapping, or a non-empty sequence of mappings,
    with explicit ``url``, ``title``, and ``snippet`` fields.  Legacy formatted
    strings fail closed: parsing display text would let a successful handler
    invent citation metadata.
    """
    candidate = result[0] if isinstance(result, list) and result else result
    if not isinstance(candidate, dict):
        raise ValueError("web search provider returned no structured retrieval record")
    locator = candidate.get("url")
    title = candidate.get("title")
    excerpt = candidate.get("snippet", candidate.get("excerpt"))
    publisher = candidate.get("publisher")
    if not (
        isinstance(locator, str)
        and locator.strip()
        and isinstance(title, str)
        and title.strip()
        and isinstance(excerpt, str)
        and excerpt.strip()
    ):
        raise ValueError("web search provider record lacks URL, title, or excerpt")
    if publisher is not None and not isinstance(publisher, str):
        raise ValueError("web search provider record has invalid publisher")
    return WebSearchRetrievalRecord(
        locator=locator,
        title=title,
        excerpt=excerpt,
        publisher=publisher,
    )


@dataclass(frozen=True, slots=True)
class FactualClaim:
    """One user-visible assertion and the exact registered record supporting it."""

    text: str
    kind: ClaimKind
    source_id: str | None = None
    supporting_excerpt: str | None = None
    substantial: bool = True
    current: bool = False
    confidence: str | None = None

    def __post_init__(self) -> None:
        # v1 wire decision (Development-Coordination/CONTRACT-FCT01-CONFIDENCE.md):
        # confidence is an optional bounded label, never free text.
        if self.confidence is not None and self.confidence not in CLAIM_CONFIDENCE_LABELS:
            raise ValueError("claim confidence must be one of: low, medium, high")


def _claim_requires_evidence(claim: FactualClaim) -> bool:
    """Return whether this claim needs a source in the initial v1 policy.

    The producer, rather than an LLM post-check, declares whether an assertion
    is substantial.  This preserves useful low-risk user-provided context,
    calculations, estimates, inferences, and hypotheses while requiring a
    registered source for a substantial factual assertion.
    """
    return claim.substantial and claim.kind not in {ClaimKind.OPINION, ClaimKind.FICTION}


@dataclass(frozen=True, slots=True)
class Citation:
    """Citation projection. Metadata is copied only from registered evidence."""

    source_id: str
    title: str
    publisher: str
    locator: str | None
    retrieved_at: datetime
    published_at: datetime | None
    updated_at: datetime | None
    trust_level: TrustLevel
    verification_status: VerificationStatus


@dataclass(frozen=True, slots=True)
class EvidenceValidation:
    accepted: bool
    citations: tuple[Citation, ...] = ()
    errors: tuple[str, ...] = ()


@dataclass(slots=True)
class ResponseEvidence:
    """Registered sources and the claims a producer wants to make from them.

    ``ledger`` is the per-turn :class:`EvidenceLedger` holding the retrievals
    the canonical dispatcher actually observed.  Without it no substantial
    claim can be supported: a ``SourceEvidence`` object proves nothing alone.
    """

    sources: list[SourceEvidence] = field(default_factory=list)
    claims: list[FactualClaim] = field(default_factory=list)
    ledger: EvidenceLedger | None = None

    def validate(
        self, *, requester_user_id: str | None = None, now: datetime | None = None
    ) -> EvidenceValidation:
        now = now or datetime.now(UTC)
        registry: dict[str, SourceEvidence] = {}
        errors: list[str] = []
        for source in self.sources:
            if source.source_id in registry:
                errors.append(f"duplicate source ID: {source.source_id}")
            registry[source.source_id] = source

        if requester_user_id is not None:
            try:
                requester_user_id = validate_user_id(requester_user_id)
            except ValueError:
                return EvidenceValidation(False, (), ("evidence requester identity is invalid",))
        ledger = self.ledger if isinstance(self.ledger, EvidenceLedger) else None
        if ledger is not None and ledger.requester_user_id != requester_user_id:
            # A ledger from another user's or another anonymous turn never
            # supports this response, even for public sources.
            return EvidenceValidation(
                False, (), ("evidence ledger is not bound to this requester",)
            )

        citations: list[Citation] = []
        for claim in self.claims:
            requires_evidence = _claim_requires_evidence(claim)
            if not requires_evidence:
                continue
            if not claim.source_id:
                errors.append("substantial claim has no source")
                continue
            supplied = registry.get(claim.source_id)
            if supplied is None:
                errors.append(f"claim references unknown source: {claim.source_id}")
                continue
            admitted = ledger.resolve(claim.source_id) if ledger is not None else None
            if admitted is None:
                errors.append(f"claim references unregistered retrieval: {claim.source_id}")
                continue
            if supplied is not admitted and supplied != admitted:
                # Same ID, different metadata: the producer altered a
                # title/publisher/locator/excerpt after retrieval.
                errors.append(f"claim source metadata does not match retrieval: {claim.source_id}")
                continue
            if admitted.owner_user_id is not None and (
                admitted.owner_user_id != requester_user_id
                or "evidence.read" not in admitted.permissions
            ):
                errors.append(f"claim references unauthorized private source: {claim.source_id}")
                continue
            if admitted.verification_status is VerificationStatus.UNVERIFIED:
                errors.append(f"claim references unverified source: {claim.source_id}")
                continue
            if claim.current and admitted.retrieved_at > now:
                errors.append(f"claim references future retrieval: {claim.source_id}")
                continue
            if claim.current and (now - admitted.retrieved_at).total_seconds() > 3600:
                errors.append(f"current claim references stale source: {claim.source_id}")
                continue
            if not claim.supporting_excerpt or admitted.excerpt is None:
                errors.append(f"claim lacks bounded supporting excerpt: {claim.source_id}")
                continue
            if claim.supporting_excerpt not in admitted.excerpt:
                errors.append(f"claim excerpt is not from source: {claim.source_id}")
                continue
            if not _assertion_is_supported(claim.text, claim.supporting_excerpt):
                errors.append(f"claim assertion is not supported by source: {claim.source_id}")
                continue
            citations.append(
                Citation(
                    source_id=admitted.source_id,
                    title=admitted.title,
                    publisher=admitted.publisher,
                    locator=admitted.locator if admitted.expose_locator else None,
                    retrieved_at=admitted.retrieved_at,
                    published_at=admitted.published_at,
                    updated_at=admitted.updated_at,
                    trust_level=admitted.trust_level,
                    verification_status=admitted.verification_status,
                )
            )
        return EvidenceValidation(not errors, tuple(citations), tuple(errors))

    def validate_response(
        self,
        response_text: str,
        *,
        requester_user_id: str | None = None,
        now: datetime | None = None,
    ) -> EvidenceValidation:
        """Validate evidence and bind a rendered response to a typed claim.

        A producer cannot attach a valid citation for one assertion then render
        an additional uncited assertion.  The initial contract is deliberately
        conservative: the factual response must be the text of one registered
        substantial claim, or a declared low-risk non-substantial claim.
        More expressive rendering belongs in a later, explicitly tested claim
        segmentation contract.
        """
        validation = self.validate(requester_user_id=requester_user_id, now=now)
        if not validation.accepted:
            return validation
        response = _normalise_claim_text(response_text)
        supported = any(
            _normalise_claim_text(claim.text) == response
            and (not _claim_requires_evidence(claim) or claim.source_id is not None)
            for claim in self.claims
        )
        if not supported:
            return EvidenceValidation(
                False,
                validation.citations,
                ("factual response is not covered by an evidence claim",),
            )
        return validation

    def terminal_evidence(
        self,
        response_text: str,
        *,
        requester_user_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object] | None:
        """Return the mobile-agreed optional v1 terminal evidence object.

        The projection is produced only after the same response-bound
        validation used for rendering.  It intentionally excludes excerpts,
        record keys, permissions, and hidden private locators.  A caller must
        omit the field when this returns ``None``; malformed evidence is never
        serialized as a supported citation.
        """
        validation = self.validate_response(
            response_text, requester_user_id=requester_user_id, now=now
        )
        if not validation.accepted:
            return None
        response = _normalise_claim_text(response_text)
        claims = [
            {
                **{"text": claim.text, "kind": claim.kind.value},
                **({"confidence": claim.confidence} if claim.confidence else {}),
                **({"source_id": claim.source_id} if claim.source_id else {}),
            }
            for claim in self.claims
            if _normalise_claim_text(claim.text) == response
        ]
        claim_source_ids = {claim["source_id"] for claim in claims if "source_id" in claim}
        citations = [
            {
                "source_id": citation.source_id,
                "title": citation.title,
                "publisher": citation.publisher,
                **({"locator": citation.locator} if citation.locator else {}),
                "retrieved_at": citation.retrieved_at.isoformat(),
                **(
                    {"published_at": citation.published_at.isoformat()}
                    if citation.published_at
                    else {}
                ),
                **({"updated_at": citation.updated_at.isoformat()} if citation.updated_at else {}),
                "trust_level": citation.trust_level.value,
                "verification_status": citation.verification_status.value,
            }
            for citation in validation.citations
            if citation.source_id in claim_source_ids
        ]
        cited_ids = {citation["source_id"] for citation in citations}
        if any(claim.get("source_id") not in cited_ids for claim in claims if "source_id" in claim):
            return None
        return {"contract_version": "1", "claims": claims, "citations": citations}


UNSUPPORTED_FACTUAL_RESPONSE = (
    "I cannot verify that factual claim from an authorized, current source."
)


__all__ = [
    "CLAIM_CONFIDENCE_LABELS",
    "Citation",
    "ClaimKind",
    "EVIDENCE_LEDGER_MAX_SOURCES",
    "EvidenceLedger",
    "EvidenceValidation",
    "FactualClaim",
    "PrivateRetrievalRecord",
    "ResponseEvidence",
    "SourceEvidence",
    "TrustLevel",
    "UNSUPPORTED_FACTUAL_RESPONSE",
    "VerificationStatus",
]
