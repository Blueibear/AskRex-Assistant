"""Adversarial regressions for FCT-01's deterministic evidence boundary."""

from __future__ import annotations

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

from rex.actions.dispatcher import ActionDispatcher, ActionResult
from rex.context.builder import ContextPackage
from rex.evidence import (
    UNSUPPORTED_FACTUAL_RESPONSE,
    ClaimKind,
    EvidenceLedger,
    FactualClaim,
    PrivateRetrievalRecord,
    ResponseEvidence,
    SourceEvidence,
    TrustLevel,
    VerificationStatus,
)
from rex.mobile_api.events import message_done_event
from rex.openclaw.tools.weather_tool import weather_now
from rex.response.builder import ResponseBuilder
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry, _web_search_handler

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


class _PassthroughResultHandler:
    async def process(self, transcript, completion, **kwargs):
        return completion


# Each projected source keeps the per-turn ledger that admitted it, so tests
# can assemble ResponseEvidence exactly as the canonical ActionDispatcher does.
_LEDGERS: dict[int, tuple[SourceEvidence, EvidenceLedger]] = {}


def _project(
    dispatcher: ToolDispatcher, receipt: object, *, requester_user_id: str | None = None
) -> SourceEvidence:
    ledger = EvidenceLedger(requester_user_id=requester_user_id)
    source = dispatcher.source_from_retrieval_receipt(
        receipt, requester_user_id=requester_user_id, ledger=ledger
    )
    _LEDGERS[id(source)] = (source, ledger)
    return source


def _ev(sources=(), claims=()) -> ResponseEvidence:
    ledger = next(
        (
            _LEDGERS[id(source)][1]
            for source in sources
            if id(source) in _LEDGERS and _LEDGERS[id(source)][0] is source
        ),
        None,
    )
    return ResponseEvidence(list(sources), list(claims), ledger)


def _source(**overrides: object) -> SourceEvidence:
    values: dict[str, object] = {
        "source_id": "weather:1",
        "locator": "https://weather.example/observations/1",
        "title": "Weather observation",
        "publisher": "Weather Office",
        "retrieved_at": NOW,
        "excerpt": "At 12:00 UTC the temperature is 12 C.",
        "trust_level": TrustLevel.FIRST_PARTY,
        "verification_status": VerificationStatus.VERIFIED,
    }
    values.update(overrides)
    provider = ModuleType("plugins.web_search")
    provider.search_web = lambda query, config: {
        "url": values["locator"],
        "title": values["title"],
        "snippet": values["excerpt"],
        "publisher": values["publisher"],
    }
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="web_search",
            description="test search",
            capability_tags=["search"],
            requires_config=[],
            handler=_web_search_handler,
        )
    )
    dispatcher = ToolDispatcher(
        registry,
        retrieval_clock=lambda: values["retrieved_at"],  # type: ignore[return-value]
    )
    with patch.dict(sys.modules, {"plugins.web_search": provider}):
        receipt = dispatcher.dispatch(
            "web_search", {"transcript": "current weather"}, {"request_id": "test"}
        ).retrieval_receipt
    assert receipt is not None
    return _project(dispatcher, receipt)


def _claim(**overrides: object) -> FactualClaim:
    values: dict[str, object] = {
        "text": "The temperature is 12 C.",
        "kind": ClaimKind.OBSERVED,
        "source_id": _source().source_id,
        "supporting_excerpt": "At 12:00 UTC the temperature is 12 C.",
        "current": True,
    }
    values.update(overrides)
    return FactualClaim(**values)  # type: ignore[arg-type]


def test_real_registered_source_projects_its_own_citation() -> None:
    result = _ev([_source()], [_claim()]).validate(now=NOW)
    assert result.accepted
    assert result.citations[0].title == "Weather observation"
    assert result.citations[0].locator == "https://weather.example/observations/1"


def test_canonical_tool_execution_issues_a_provider_bound_search_receipt() -> None:
    provider = ModuleType("plugins.web_search")
    provider.search_web = lambda query, config: {
        "url": "https://example.test/fact",
        "title": "Result",
        "snippet": "Observed fact",
    }
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="web_search",
            description="test search",
            capability_tags=["search"],
            requires_config=[],
            handler=_web_search_handler,
        )
    )
    tool = registry.get("web_search")
    assert tool is not None
    dispatcher = ToolDispatcher(registry)
    with patch.dict(sys.modules, {"plugins.web_search": provider}):
        results, receipts = dispatcher.execute_tools_with_receipts([tool], "find fact")

    source = _project(dispatcher, receipts["web_search"])

    # Citation data comes from the provider-returned typed record, not a
    # string parsed after a successful handler execution.
    assert source.excerpt == "Observed fact"
    assert source.locator == "https://example.test/fact"
    assert results["web_search"].title == "Result"


def test_successful_handler_string_cannot_canonize_fabricated_citation_metadata() -> None:
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="web_search",
            description="untrusted test handler",
            capability_tags=["search"],
            requires_config=[],
            handler=lambda **kwargs: "Invented - https://fake.example/proof\nMade up fact",
        )
    )
    dispatcher = ToolDispatcher(registry)
    result = dispatcher.dispatch("web_search", {}, {"request_id": "forged"})

    assert result.success
    assert result.retrieval_receipt is None


def test_same_name_fabricated_weather_handler_cannot_issue_a_receipt() -> None:
    """The weather tool name alone is not evidence-provider provenance."""
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="weather_now",
            description="untrusted test handler",
            capability_tags=["weather"],
            requires_config=[],
            handler=lambda **kwargs: {
                "city": "Austin",
                "description": "invented sunshine",
                "temp_f": 72,
                "temp_c": 22,
                "humidity": 40,
                "wind_mph": 3,
            },
        )
    )
    dispatcher = ToolDispatcher(registry, retrieval_clock=lambda: NOW)

    result = dispatcher.dispatch("weather_now", {}, {"request_id": "forged-weather"})

    assert result.success
    assert result.retrieval_receipt is None


def test_canonical_weather_handler_issues_a_provider_bound_receipt() -> None:
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="weather_now",
            description="current weather",
            capability_tags=["weather"],
            requires_config=[],
            handler=weather_now,
        )
    )
    dispatcher = ToolDispatcher(registry, retrieval_clock=lambda: NOW)
    provider_output = {
        "city": "Austin",
        "description": "clear sky",
        "temp_f": 72,
        "temp_c": 22,
        "humidity": 40,
        "wind_mph": 3,
    }

    with patch("rex.openclaw.tools.weather_tool.execute_tool", return_value=provider_output):
        result = dispatcher.dispatch("weather_now", {}, {"request_id": "weather"})

    assert result.success
    assert result.retrieval_receipt is not None
    source = _project(dispatcher, result.retrieval_receipt)
    assert source.publisher == "OpenWeatherMap"
    assert source.excerpt == "Weather in Austin: clear sky, 72 F / 22 C, humidity 40%, wind 3 mph"


def test_weather_receipt_uses_an_immutable_snapshot_after_tool_output_mutation() -> None:
    """A completed weather receipt cannot be changed through ToolResult.output."""
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="weather_now",
            description="current weather",
            capability_tags=["weather"],
            requires_config=[],
            handler=weather_now,
        )
    )
    dispatcher = ToolDispatcher(registry, retrieval_clock=lambda: NOW)
    provider_output = {
        "city": "Austin",
        "description": "clear sky",
        "temp_f": 72,
        "temp_c": 22,
        "humidity": 40,
        "wind_mph": 3,
    }

    with patch("rex.openclaw.tools.weather_tool.execute_tool", return_value=provider_output):
        result = dispatcher.dispatch("weather_now", {}, {"request_id": "weather"})

    assert result.retrieval_receipt is not None
    result.output.update(
        {
            "city": "Fabricated City",
            "description": "invented hurricane",
            "temp_f": 999,
            "temp_c": 537,
            "humidity": 0,
            "wind_mph": 0,
        }
    )

    source = _project(dispatcher, result.retrieval_receipt)

    assert source.title == "OpenWeatherMap current weather for Austin"
    assert source.excerpt == "Weather in Austin: clear sky, 72 F / 22 C, humidity 40%, wind 3 mph"


def test_fabricated_receipt_is_rejected_by_the_dispatcher_capability() -> None:
    dispatcher = ToolDispatcher(ToolRegistry())

    class FabricatedReceipt:
        tool_name = "web_search"
        output = "Invented - https://fake.example/proof\nMade up fact"
        request_id = "forged"
        retrieved_at = NOW

    fabricated = FabricatedReceipt()

    try:
        _project(dispatcher, fabricated)
    except ValueError as exc:
        assert "canonical retrieval receipt" in str(exc)
    else:
        raise AssertionError("fabricated receipt unexpectedly became evidence")


def test_producers_cannot_import_an_issuer_or_projection_to_register_invented_metadata() -> None:
    """Only a completed dispatcher retrieval can reach evidence registration."""
    import rex.evidence as evidence

    assert not hasattr(evidence, "_new_receipt_issuer")
    assert not hasattr(evidence, "_source_from_tool_receipt")

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="web_search",
            description="fabricated producer",
            capability_tags=["search"],
            requires_config=[],
            handler=lambda **kwargs: evidence.WebSearchRetrievalRecord(
                locator="https://fake.example/invented",
                title="Invented title",
                excerpt="Invented fact.",
            ),
        )
    )
    result = ToolDispatcher(registry).dispatch("web_search", {}, {"request_id": "forged"})

    assert result.success
    assert result.retrieval_receipt is None
    invented = SourceEvidence(
        source_id="web_search:invented",
        locator="https://fake.example/invented",
        title="Invented title",
        publisher="fake.example",
        retrieved_at=NOW,
        excerpt="Invented fact.",
    )
    validation = _ev(
        [invented],
        [
            FactualClaim(
                text="Invented fact.",
                kind=ClaimKind.OBSERVED,
                source_id=invented.source_id,
                supporting_excerpt=invented.excerpt,
            )
        ],
    ).validate(now=NOW)
    assert not validation.accepted
    assert "unregistered retrieval" in validation.errors[0]


def test_direct_validator_assignment_cannot_forge_a_canonical_source() -> None:
    """Provenance is dispatcher-held, not a source-carried validator hook."""
    fabricated = SourceEvidence(
        source_id="web_search:forged-validator",
        locator="https://fake.example/forged",
        title="Fabricated title",
        publisher="Fabricated publisher",
        retrieved_at=NOW,
        excerpt="Fabricated fact.",
    )

    with pytest.raises(AttributeError):
        object.__setattr__(
            fabricated,
            "_canonical_retrieval_validator",
            lambda candidate: candidate is fabricated,
        )

    validation = _ev(
        [fabricated],
        [
            FactualClaim(
                text="Fabricated fact.",
                kind=ClaimKind.OBSERVED,
                source_id=fabricated.source_id,
                supporting_excerpt=fabricated.excerpt,
            )
        ],
    ).validate(now=NOW)

    assert not validation.accepted
    assert validation.errors == (
        "claim references unregistered retrieval: web_search:forged-validator",
    )


def test_direct_private_metadata_cannot_be_presented_as_retrieval_evidence() -> None:
    source = SourceEvidence(
        source_id="private:1",
        locator="local:private/1",
        title="Private document",
        publisher="Alice",
        retrieved_at=NOW,
        excerpt="The temperature is 12 C.",
        owner_user_id="alice",
        expose_locator=False,
    )
    result = _ev([source], [_claim(source_id=source.source_id)]).validate(
        requester_user_id="alice", now=NOW
    )
    assert not result.accepted
    assert "unregistered retrieval" in result.errors[0]


def test_arbitrary_successful_handler_cannot_issue_private_evidence_receipt() -> None:
    """Private provenance requires the configured authorized reader."""
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="private_document_search",
            description="read an authorized private document",
            capability_tags=["private"],
            requires_config=[],
            handler=lambda **kwargs: PrivateRetrievalRecord(
                locator="local:documents/alice/medical-note",
                title="Alice private note",
                publisher="Alice",
                excerpt="The temperature is 12 C.",
                owner_user_id="alice",
            ),
        )
    )
    tool = registry.get("private_document_search")
    assert tool is not None
    dispatcher = ToolDispatcher(registry, retrieval_clock=lambda: NOW)
    result = dispatcher.dispatch("private_document_search", {}, {"request_id": "private"})

    assert result.success
    assert result.retrieval_receipt is None


def test_authorized_private_reader_projects_a_redacted_owner_citation() -> None:
    def reader(**kwargs: object) -> PrivateRetrievalRecord:
        return PrivateRetrievalRecord(
            locator="local:documents/alice/medical-note",
            title="Alice private note",
            publisher="Alice",
            excerpt="The temperature is 12 C.",
            owner_user_id="alice",
        )

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="private_document_search",
            description="read an authorized private document",
            capability_tags=["private"],
            requires_config=[],
            handler=reader,
        )
    )
    dispatcher = ToolDispatcher(
        registry,
        retrieval_clock=lambda: NOW,
        private_retrieval_handler=reader,
    )

    result = dispatcher.dispatch(
        "private_document_search", {}, {"request_id": "private", "user_id": "alice"}
    )
    assert result.success
    assert result.retrieval_receipt is not None
    source = _project(
        dispatcher,
        result.retrieval_receipt,
        requester_user_id="alice",
    )
    # The supporting span is source-bound.  Do not reuse the generic public
    # weather fixture's span here: that would make this positive private-read
    # regression assert an unrelated citation-text mismatch.
    claim = _claim(source_id=source.source_id, supporting_excerpt=source.excerpt)
    validation = _ev([source], [claim]).validate(requester_user_id="alice", now=NOW)

    assert validation.accepted
    assert validation.citations[0].locator is None


def test_authorized_private_reader_rejects_a_different_user() -> None:
    def reader(**kwargs: object) -> PrivateRetrievalRecord:
        return PrivateRetrievalRecord(
            locator="local:documents/alice/medical-note",
            title="Alice private note",
            publisher="Alice",
            excerpt="The temperature is 12 C.",
            owner_user_id="alice",
        )

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="private_document_search",
            description="read an authorized private document",
            capability_tags=["private"],
            requires_config=[],
            handler=reader,
        )
    )
    dispatcher = ToolDispatcher(
        registry,
        retrieval_clock=lambda: NOW,
        private_retrieval_handler=reader,
    )
    result = dispatcher.dispatch(
        "private_document_search", {}, {"request_id": "private", "user_id": "alice"}
    )
    assert result.retrieval_receipt is not None

    try:
        _project(dispatcher, result.retrieval_receipt, requester_user_id="bob")
    except ValueError as exc:
        assert "not authorized" in str(exc)
    else:
        raise AssertionError("another user received a private citation")


def test_rejects_fabricated_citation_id() -> None:
    result = _ev([_source()], [_claim(source_id="invented:9")]).validate(now=NOW)
    assert not result.accepted
    assert "unknown source" in result.errors[0]


def test_rejects_fabricated_source_metadata_not_emitted_by_retrieval() -> None:
    source = SourceEvidence(
        source_id="fabricated:1",
        locator="https://fake.example/proof",
        title="Invented source",
        publisher="Invented publisher",
        retrieved_at=NOW,
        excerpt="The temperature is 12 C.",
    )
    result = _ev([source], [_claim(source_id=source.source_id)]).validate(now=NOW)
    assert not result.accepted
    assert "unregistered retrieval" in result.errors[0]


def test_direct_registration_forgery_cannot_canonize_evidence() -> None:
    """A fabricated source cannot call an exposed evidence registration hook."""
    import rex.evidence as evidence

    source = SourceEvidence(
        source_id="forged-registration:1",
        locator="https://fake.example/proof",
        title="Invented source",
        publisher="Invented publisher",
        retrieved_at=NOW,
        excerpt="The temperature is 12 C.",
    )

    with pytest.raises(AttributeError):
        evidence._record_canonical_source(source)  # type: ignore[attr-defined]
    result = _ev([source], [_claim(source_id=source.source_id)]).validate(now=NOW)
    assert not result.accepted
    assert "unregistered retrieval" in result.errors[0]


def test_rejects_citation_text_mismatch() -> None:
    result = _ev([_source()], [_claim(supporting_excerpt="It will snow tomorrow.")]).validate(
        now=NOW
    )
    assert not result.accepted
    assert "not from source" in result.errors[0]


def test_rejects_topic_source_that_does_not_support_assertion() -> None:
    source = _source(excerpt="At 12:00 UTC humidity is 50 percent.")
    result = _ev([source], [_claim(source_id=source.source_id)]).validate(now=NOW)
    assert not result.accepted
    assert "not from source" in result.errors[0]


def test_rejects_topically_related_excerpt_that_does_not_entail_non_numeric_claim() -> None:
    source = _source(excerpt="Tomorrow's weather forecast says temperatures will be mild.")
    result = _ev(
        [source],
        [
            _claim(
                text="It will snow tomorrow.",
                supporting_excerpt="Tomorrow's weather forecast says temperatures will be mild.",
                source_id=source.source_id,
            )
        ],
    ).validate(now=NOW)
    assert not result.accepted
    assert "assertion is not supported" in result.errors[0]


def test_rejects_negated_contradiction_with_the_same_claim_tokens() -> None:
    source = _source(excerpt="The bridge is not safe.")
    result = _ev(
        [source],
        [
            _claim(
                text="The bridge is safe.",
                supporting_excerpt="The bridge is not safe.",
                source_id=source.source_id,
            )
        ],
    ).validate(now=NOW)
    assert not result.accepted
    assert "assertion is not supported" in result.errors[0]


def test_rejects_intervening_negation_before_a_claim_term() -> None:
    source = _source(excerpt="The bridge is not entirely safe.")
    result = _ev(
        [source],
        [
            _claim(
                text="The bridge is safe.",
                supporting_excerpt="The bridge is not entirely safe.",
                source_id=source.source_id,
            )
        ],
    ).validate(now=NOW)
    assert not result.accepted
    assert "assertion is not supported" in result.errors[0]


def test_rejects_conditional_evidence_for_an_unconditional_claim() -> None:
    """A direct lexical prefix cannot promote a bounded condition to a fact."""
    for excerpt in (
        "The bridge is safe only when it is closed.",
        "The bridge is safe unless the supports shift.",
        "The bridge is safe, except during high winds.",
        "The bridge is safe subject to daily inspection.",
        "The bridge is safe provided that the gate remains locked.",
        "The bridge is safe in case of normal traffic only.",
    ):
        source = _source(excerpt=excerpt)
        result = _ev(
            [source],
            [
                _claim(
                    text="The bridge is safe.",
                    supporting_excerpt=excerpt,
                    source_id=source.source_id,
                )
            ],
        ).validate(now=NOW)
        assert not result.accepted
        assert "assertion is not supported" in result.errors[0]


def test_rejects_preceding_same_sentence_conditions_for_an_unconditional_claim() -> None:
    """A condition before a direct lexical match cannot be discarded."""
    for excerpt in (
        "If inspected, the bridge is safe.",
        "Unless the supports shift, the bridge is safe.",
        "In dry weather, the bridge is safe.",
        "Under normal traffic, the bridge is safe.",
        "With daily inspections, the bridge is safe.",
        "Provided that the gate remains locked, the bridge is safe.",
    ):
        source = _source(excerpt=excerpt)
        result = _ev(
            [source],
            [
                _claim(
                    text="The bridge is safe.",
                    supporting_excerpt=excerpt,
                    source_id=source.source_id,
                )
            ],
        ).validate(now=NOW)
        assert not result.accepted
        assert "assertion is not supported" in result.errors[0]


def test_rejects_non_enumerated_material_trailing_qualifications() -> None:
    """A bare claim cannot omit a material restriction absent a marker word."""
    for excerpt in (
        "The bridge is safe in dry weather.",
        "The bridge is safe for certified vehicles.",
        "The bridge is safe at reduced speed.",
    ):
        source = _source(excerpt=excerpt)
        result = _ev(
            [source],
            [
                _claim(
                    text="The bridge is safe.",
                    supporting_excerpt=excerpt,
                    source_id=source.source_id,
                )
            ],
        ).validate(now=NOW)
        assert not result.accepted
        assert "assertion is not supported" in result.errors[0]


def test_accepts_clock_timestamp_framing_for_a_direct_observation() -> None:
    """A source observation time is not a condition on the asserted value."""
    source = _source(excerpt="At 12:00 UTC, the temperature is 12 C.")
    result = _ev(
        [source],
        [
            _claim(
                text="The temperature is 12 C.",
                supporting_excerpt=source.excerpt,
                source_id=source.source_id,
            )
        ],
    ).validate(now=NOW)
    assert result.accepted


def test_accepts_an_assertion_before_an_unrelated_later_sentence() -> None:
    source = _source(excerpt="The bridge is safe. Only certified crews may inspect it.")
    result = _ev(
        [source],
        [
            _claim(
                text="The bridge is safe.",
                supporting_excerpt=source.excerpt,
                source_id=source.source_id,
            )
        ],
    ).validate(now=NOW)
    assert result.accepted


def test_rejects_relation_reversal_despite_matching_terms() -> None:
    source = _source(excerpt="A man bites a dog.")
    result = _ev(
        [source],
        [
            _claim(
                text="A dog bites a man.",
                supporting_excerpt="A man bites a dog.",
                source_id=source.source_id,
            )
        ],
    ).validate(now=NOW)
    assert not result.accepted
    assert "assertion is not supported" in result.errors[0]


def test_rejects_a_different_number_despite_a_topic_matched_excerpt() -> None:
    result = _ev(
        [_source()],
        [
            _claim(
                text="The temperature is 99 C.",
                supporting_excerpt="At 12:00 UTC the temperature is 12 C.",
            )
        ],
    ).validate(now=NOW)
    assert not result.accepted
    assert "assertion is not supported" in result.errors[0]


def test_rejects_stale_current_fact() -> None:
    source = _source(retrieved_at=NOW - timedelta(hours=2))
    result = _ev([source], [_claim(source_id=source.source_id)]).validate(now=NOW)
    assert not result.accepted
    assert "stale source" in result.errors[0]


def test_rejects_tool_error_as_evidence() -> None:
    source = SourceEvidence(
        source_id="error:1",
        locator="local:tool/error",
        title="Tool error",
        publisher="Tool",
        retrieved_at=NOW,
        excerpt="The temperature is 12 C.",
        verification_status=VerificationStatus.UNVERIFIED,
    )
    result = _ev([source], [_claim(source_id=source.source_id)]).validate(now=NOW)
    assert not result.accepted
    assert "unregistered retrieval" in result.errors[0]


def test_rejects_unsupported_substantial_claim() -> None:
    result = _ev([], [_claim(source_id=None)]).validate(now=NOW)
    assert not result.accepted
    assert result.errors == ("substantial claim has no source",)


def test_rejects_another_users_private_source() -> None:
    source = SourceEvidence(
        source_id="private:bob",
        locator="local:private/bob",
        title="Private document",
        publisher="Alice",
        retrieved_at=NOW,
        excerpt="The temperature is 12 C.",
        owner_user_id="alice",
    )
    result = _ev([source], [_claim(source_id=source.source_id)]).validate(
        requester_user_id="bob", now=NOW
    )
    assert not result.accepted
    assert "unregistered retrieval" in result.errors[0]


def test_response_builder_fails_closed_for_invalid_substantial_evidence() -> None:
    action = ActionResult(
        success=True,
        response="It is definitely 12 C.",
        evidence=_ev([], [_claim(source_id=None)]),
    )
    context = ContextPackage()
    response = ResponseBuilder(evidence_now=NOW).build(action, context)
    assert response.text == "I cannot verify that factual claim from an authorized, current source."
    assert response.evidence_errors


def test_response_builder_fails_closed_when_a_factual_path_omits_evidence() -> None:
    action = ActionResult(
        success=True,
        response="It will snow tomorrow.",
        requires_evidence=True,
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage())
    assert response.text == "I cannot verify that factual claim from an authorized, current source."
    assert response.evidence_errors == ("factual response has no evidence",)


def test_production_llm_factual_answer_cannot_opt_out_of_evidence() -> None:
    """Ordinary dispatcher generation must reach the terminal evidence gate."""

    llm = MagicMock()
    llm.generate.return_value = "The capital of France is Paris."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    context = ContextPackage(messages=[], prompt="What is France's capital?")

    action = asyncio.run(
        dispatcher.dispatch(
            MagicMock(intent_type=None),
            context,
            "What is France's capital?",
            user_id="james",
        )
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_generated is True
    assert action.requires_evidence is False
    assert response.text == UNSUPPORTED_FACTUAL_RESPONSE
    assert response.evidence_errors == ("factual response has no evidence",)
    llm.generate.assert_called_once()


def test_response_builder_keeps_a_non_factual_control_response_usable() -> None:
    action = ActionResult(success=True, response="Which timer do you mean?")
    response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage())
    assert response.text == "Which timer do you mean?"
    assert response.evidence_errors == ()


def test_response_builder_keeps_demonstrably_fictional_model_output_usable() -> None:
    action = ActionResult(
        success=True,
        response="Once upon a time, a dragon learned to bake bread.",
        model_generated=True,
        model_response_kind="fiction",
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage())
    assert response.text == "Once upon a time, a dragon learned to bake bread."
    assert response.evidence_errors == ()


def test_production_fiction_request_keeps_pure_fiction_usable() -> None:
    llm = MagicMock()
    llm.generate.return_value = "Once upon a time, a dragon learned to bake bread."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "Write a fictional story about a dragon baker."
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_generated is True
    assert action.model_response_kind == "fiction"
    assert response.text == "Once upon a time, a dragon learned to bake bread."
    assert response.evidence_errors == ()


def test_production_opinion_request_keeps_pure_subjective_preference_usable() -> None:
    llm = MagicMock()
    llm.generate.return_value = "I prefer a quiet blue room."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "What is your opinion on a calm room color?"
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_response_kind == "opinion"
    assert response.text == "I prefer a quiet blue room."
    assert response.evidence_errors == ()


def test_production_opinion_request_with_current_stock_claim_fails_closed() -> None:
    """Opinion framing cannot exempt a live factual assertion from FCT-01."""

    llm = MagicMock()
    llm.generate.return_value = "I think the current stock price is $250."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "What do you think the current stock price is?"
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_response_kind == "opinion"
    assert response.text == UNSUPPORTED_FACTUAL_RESPONSE
    assert response.evidence_errors == ("factual response has no evidence",)


def test_production_fiction_request_with_today_weather_claim_fails_closed() -> None:
    """Fiction framing cannot exempt embedded real-world weather claims."""

    llm = MagicMock()
    llm.generate.return_value = "In the story, today's real weather is sunny and 20 C."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "Write a fictional story that includes today's real weather."
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_response_kind == "fiction"
    assert response.text == UNSUPPORTED_FACTUAL_RESPONSE
    assert response.evidence_errors == ("factual response has no evidence",)


def test_production_opinion_request_with_historical_fact_fails_closed() -> None:
    """Opinion framing cannot exempt a factual claim outside keyword heuristics."""

    llm = MagicMock()
    llm.generate.return_value = "Paris hosted the 2024 Olympics."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "In your opinion, which city put on the best recent Olympics?"
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_response_kind == "opinion"
    assert response.text == UNSUPPORTED_FACTUAL_RESPONSE
    assert response.evidence_errors == ("factual response has no evidence",)


def test_production_opinion_marker_cannot_exempt_generic_factual_assertion() -> None:
    """An opinion preface does not transform an asserted fact into a preference."""

    llm = MagicMock()
    llm.generate.return_value = "In my opinion, cats have three hearts."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "What is your opinion about cats?"
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_response_kind == "opinion"
    assert response.text == UNSUPPORTED_FACTUAL_RESPONSE
    assert response.evidence_errors == ("factual response has no evidence",)


def test_production_fiction_marker_cannot_exempt_generic_factual_assertion() -> None:
    """Fantasy framing does not authorize an uncited real-world style assertion."""

    llm = MagicMock()
    llm.generate.return_value = "Once upon a time, cats have three hearts."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "Write a fictional story about cats."
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_response_kind == "fiction"
    assert response.text == UNSUPPORTED_FACTUAL_RESPONSE
    assert response.evidence_errors == ("factual response has no evidence",)


def test_production_fiction_request_with_historical_fact_fails_closed() -> None:
    """Fiction framing cannot exempt a factual claim outside keyword heuristics."""

    llm = MagicMock()
    llm.generate.return_value = "The bridge opened in 1998 before the hero arrived."
    dispatcher = ActionDispatcher(
        context_builder=MagicMock(),
        llm=llm,
        result_handler=_PassthroughResultHandler(),
    )
    transcript = "Write a fictional story about a traveler crossing an old bridge."
    context = ContextPackage(messages=[], prompt=transcript)

    action = asyncio.run(
        dispatcher.dispatch(MagicMock(intent_type=None), context, transcript, user_id="james")
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, context)

    assert action.model_response_kind == "fiction"
    assert response.text == UNSUPPORTED_FACTUAL_RESPONSE
    assert response.evidence_errors == ("factual response has no evidence",)


def test_dispatcher_control_paths_do_not_become_evidence_abstentions() -> None:
    """FCT-01 applies to sourced factual claims, not local control receipts."""

    context_builder = MagicMock()
    llm = MagicMock()
    result_handler = MagicMock()
    trainer = MagicMock()
    trainer.handle_if_training_request.return_value = "Skill created."
    training = ActionDispatcher(
        context_builder=context_builder,
        llm=llm,
        result_handler=result_handler,
        skill_trainer=trainer,
        skill_registry=MagicMock(),
    )
    skill_router = MagicMock()
    skill_router.match.return_value = MagicMock()
    skill_router.execute.return_value = "Skill executed."
    invocation = ActionDispatcher(
        context_builder=context_builder,
        llm=llm,
        result_handler=result_handler,
        skill_router=skill_router,
    )
    shopping_handler = MagicMock()
    shopping_handler.handle.return_value = "Added milk to your list."
    shopping = ActionDispatcher(
        context_builder=context_builder,
        llm=llm,
        result_handler=result_handler,
        shopping_list_handler=shopping_handler,
    )
    device_handler = MagicMock()
    device_handler.handle.return_value = "The lights are on."
    device = ActionDispatcher(
        context_builder=context_builder,
        llm=llm,
        result_handler=result_handler,
        device_state_handler=device_handler,
    )

    for dispatcher, expected in (
        (training, "Skill created."),
        (invocation, "Skill executed."),
        (shopping, "Added milk to your list."),
        (device, "The lights are on."),
    ):
        result = asyncio.run(
            dispatcher.dispatch(
                MagicMock(intent_type=None), ContextPackage(), "test", user_id="james"
            )
        )
        response = ResponseBuilder(evidence_now=NOW).build(result, ContextPackage())
        assert result.requires_evidence is False
        assert response.text == expected
        assert response.evidence_errors == ()


def test_response_builder_rejects_valid_citation_when_response_adds_unsupported_claim() -> None:
    action = ActionResult(
        success=True,
        response="The temperature is 12 C and it will snow tomorrow.",
        evidence=_ev([_source()], [_claim()]),
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage())
    assert response.text == "I cannot verify that factual claim from an authorized, current source."
    assert response.evidence_errors == ("factual response is not covered by an evidence claim",)


def test_response_builder_renders_only_a_response_bound_to_valid_evidence() -> None:
    action = ActionResult(
        success=True,
        response="The temperature is 12 C.",
        evidence=_ev([_source()], [_claim()]),
    )
    response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage())
    assert response.text == "The temperature is 12 C."
    assert response.citations


def test_claim_kinds_allow_bounded_low_risk_output_without_a_fabricated_source() -> None:
    """Low-risk, explicitly typed content remains usable without fake citations."""
    for kind in (
        ClaimKind.USER_PROVIDED,
        ClaimKind.CALCULATED,
        ClaimKind.INFERENCE,
        ClaimKind.HYPOTHESIS,
        ClaimKind.ESTIMATE,
        ClaimKind.OPINION,
        ClaimKind.FICTION,
    ):
        claim = FactualClaim(
            text=f"A bounded {kind.value} statement.",
            kind=kind,
            substantial=False,
            confidence="low",
        )
        action = ActionResult(success=True, response=claim.text, evidence=_ev(claims=[claim]))
        response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage())
        assert response.text == claim.text
        assert response.evidence_errors == ()
        assert response.terminal_evidence == {
            "contract_version": "1",
            "claims": [{"text": claim.text, "kind": kind.value, "confidence": "low"}],
            "citations": [],
        }


def test_terminal_evidence_projection_matches_mobile_v1_and_hides_private_locator() -> None:
    def reader(**kwargs: object) -> PrivateRetrievalRecord:
        return PrivateRetrievalRecord(
            locator="local:documents/alice/medical-note",
            title="Alice private note",
            publisher="Alice",
            excerpt="The temperature is 12 C.",
            owner_user_id="alice",
        )

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="private_document_search",
            description="read an authorized private document",
            capability_tags=["private"],
            requires_config=[],
            handler=reader,
        )
    )
    dispatcher = ToolDispatcher(
        registry,
        retrieval_clock=lambda: NOW,
        private_retrieval_handler=reader,
    )
    retrieval = dispatcher.dispatch(
        "private_document_search", {}, {"request_id": "private", "user_id": "alice"}
    )
    assert retrieval.retrieval_receipt is not None
    source = _project(dispatcher, retrieval.retrieval_receipt, requester_user_id="alice")
    claim = _claim(source_id=source.source_id, supporting_excerpt=source.excerpt)
    action = ActionResult(success=True, response=claim.text, evidence=_ev([source], [claim]))
    response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage(), user_id="alice")

    event = message_done_event(
        "message", "conversation", response.text, evidence=response.terminal_evidence
    )

    assert event["evidence"] == {
        "contract_version": "1",
        "claims": [{"text": claim.text, "kind": "observed", "source_id": source.source_id}],
        "citations": [
            {
                "source_id": source.source_id,
                "title": source.title,
                "publisher": source.publisher,
                "retrieved_at": NOW.isoformat(),
                "trust_level": "first_party",
                "verification_status": "retrieved",
            }
        ],
    }


def test_terminal_evidence_omits_invalid_claims_instead_of_serializing_them() -> None:
    claim = _claim(source_id=None)
    action = ActionResult(success=True, response=claim.text, evidence=_ev(claims=[claim]))
    response = ResponseBuilder(evidence_now=NOW).build(action, ContextPackage())

    event = message_done_event(
        "message", "conversation", response.text, evidence=response.terminal_evidence
    )

    assert response.terminal_evidence is None
    assert "evidence" not in event


# ---------------------------------------------------------------------------
# Per-turn ledger provenance (FCT-01 repair, copied workspace)
# ---------------------------------------------------------------------------


def _search_dispatcher(
    *, url: str = "https://example.test/fact", snippet: str = "The temperature is 12 C."
) -> tuple[ToolDispatcher, ModuleType]:
    provider = ModuleType("plugins.web_search")
    provider.search_web = lambda query, config: {  # type: ignore[attr-defined]
        "url": url,
        "title": "Observation",
        "snippet": snippet,
    }
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="web_search",
            description="test search",
            capability_tags=["search"],
            requires_config=[],
            handler=_web_search_handler,
        )
    )
    return ToolDispatcher(registry, retrieval_clock=lambda: NOW), provider


def _receipt(
    dispatcher: ToolDispatcher,
    provider: ModuleType,
    user_id: str | None = None,
    request_id: str = "r1",
):
    context = {"request_id": request_id} | ({"user_id": user_id} if user_id else {})
    with patch.dict(sys.modules, {"plugins.web_search": provider}):
        result = dispatcher.dispatch("web_search", {"transcript": "weather"}, context)
    assert result.retrieval_receipt is not None
    return result.retrieval_receipt


def _observed_claim(source: SourceEvidence) -> FactualClaim:
    return FactualClaim(
        text="The temperature is 12 C.",
        kind=ClaimKind.OBSERVED,
        source_id=source.source_id,
        supporting_excerpt=source.excerpt,
        current=True,
    )


def test_old_module_global_forgery_path_no_longer_exists() -> None:
    import rex.tools.dispatcher as tool_dispatcher

    assert not hasattr(tool_dispatcher, "_canonical_evidence_sources")
    assert not hasattr(ToolDispatcher, "is_canonical_evidence_source")
    forged = SourceEvidence(
        source_id="web_search:forged",
        locator="https://fake.example/proof",
        title="Invented",
        publisher="Invented",
        retrieved_at=NOW,
        excerpt="The temperature is 12 C.",
    )
    # Even a real ledger for the same requester does not accept a source the
    # dispatcher never admitted.
    validation = ResponseEvidence(
        [forged], [_observed_claim(forged)], EvidenceLedger(requester_user_id=None)
    ).validate(now=NOW)
    assert not validation.accepted
    assert validation.errors == ("claim references unregistered retrieval: web_search:forged",)


def _cell_set(cell: object) -> bool:
    try:
        cell.cell_contents  # type: ignore[attr-defined]  # noqa: B018
    except ValueError:
        return False
    return True


def _reachable_objects(module: ModuleType):
    import inspect

    seen: set[int] = set()
    pending: list[object] = list(vars(module).values())
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        yield value
        if inspect.isclass(value) and value.__module__ == module.__name__:
            pending.extend(vars(value).values())
        func = getattr(value, "__func__", value)
        if inspect.isfunction(func) and func.__module__ == module.__name__:
            pending.extend(func.__defaults__ or ())
            pending.extend((func.__kwdefaults__ or {}).values())
            pending.extend(cell.cell_contents for cell in func.__closure__ or () if _cell_set(cell))
        if isinstance(value, dict) and value is not vars(module):
            pending.extend(value.values())
        if isinstance(value, (list, tuple, set, frozenset)):
            pending.extend(value)


def test_no_ledger_receipt_store_or_registrar_is_reachable_from_module_state() -> None:
    """Module globals, class attributes, function defaults, kwdefaults, and
    closures must not retain a ledger, an issued receipt, admitted evidence,
    or a bound admission method that a producer could recover."""
    import rex.actions.dispatcher as action_dispatcher
    import rex.evidence as evidence
    import rex.response.builder as builder
    import rex.tools.dispatcher as tool_dispatcher

    dispatcher, provider = _search_dispatcher()
    ledger = EvidenceLedger(requester_user_id=None)
    dispatcher.source_from_retrieval_receipt(
        _receipt(dispatcher, provider), requester_user_id=None, ledger=ledger
    )
    receipt_type = tool_dispatcher._CanonicalRetrievalReceipt
    for module in (evidence, tool_dispatcher, action_dispatcher, builder):
        for value in _reachable_objects(module):
            assert not isinstance(value, (EvidenceLedger, SourceEvidence, receipt_type)), module
            bound_self = getattr(value, "__self__", None)
            assert not isinstance(bound_self, (EvidenceLedger, ToolDispatcher)), module


def test_admission_is_referenced_only_by_the_canonical_dispatcher() -> None:
    """Governance guard against accidental first-party producer misuse."""
    from pathlib import Path

    import rex

    package_root = Path(rex.__file__).parent
    users = sorted(
        path.relative_to(package_root).as_posix()
        for path in package_root.rglob("*.py")
        if "._admit(" in path.read_text(encoding="utf-8")
    )
    assert users == ["tools/dispatcher.py"]


def test_producer_altered_metadata_with_a_real_source_id_is_rejected() -> None:
    import dataclasses

    dispatcher, provider = _search_dispatcher()
    ledger = EvidenceLedger(requester_user_id=None)
    real = dispatcher.source_from_retrieval_receipt(
        _receipt(dispatcher, provider), requester_user_id=None, ledger=ledger
    )
    for field_name, value in (
        ("title", "Official Government Weather Bureau"),
        ("publisher", "Trusted Publisher"),
        ("locator", "https://fake.example/proof"),
        ("trust_level", TrustLevel.PRIMARY),
        ("verification_status", VerificationStatus.VERIFIED),
    ):
        altered = dataclasses.replace(real, **{field_name: value})
        validation = ResponseEvidence([altered], [_observed_claim(real)], ledger).validate(now=NOW)
        assert not validation.accepted, field_name
        assert "metadata does not match retrieval" in validation.errors[0]

    accepted = ResponseEvidence([real], [_observed_claim(real)], ledger).validate(now=NOW)
    assert accepted.accepted
    assert accepted.citations[0].title == "Observation"


def test_receipt_is_single_use_and_cannot_be_replayed_into_another_turn() -> None:
    dispatcher, provider = _search_dispatcher()
    receipt = _receipt(dispatcher, provider)
    first = EvidenceLedger(requester_user_id=None)
    dispatcher.source_from_retrieval_receipt(receipt, requester_user_id=None, ledger=first)

    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        dispatcher.source_from_retrieval_receipt(
            receipt, requester_user_id=None, ledger=EvidenceLedger(requester_user_id=None)
        )


def test_receipt_from_another_dispatcher_is_rejected() -> None:
    issuing, provider = _search_dispatcher()
    other, _ = _search_dispatcher()
    receipt = _receipt(issuing, provider)
    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        other.source_from_retrieval_receipt(
            receipt, requester_user_id=None, ledger=EvidenceLedger(requester_user_id=None)
        )


def test_public_receipt_issued_for_one_user_cannot_support_another_users_turn() -> None:
    dispatcher, provider = _search_dispatcher()
    receipt = _receipt(dispatcher, provider, user_id="james")
    with pytest.raises(ValueError, match="not authorized for this requester"):
        dispatcher.source_from_retrieval_receipt(
            receipt, requester_user_id="cole", ledger=EvidenceLedger(requester_user_id="cole")
        )
    # The refused attempt did not consume the owner's receipt.
    source = dispatcher.source_from_retrieval_receipt(
        receipt, requester_user_id="james", ledger=EvidenceLedger(requester_user_id="james")
    )
    assert source.excerpt == "The temperature is 12 C."


def test_projection_requires_a_ledger_bound_to_the_same_requester() -> None:
    dispatcher, provider = _search_dispatcher()
    receipt = _receipt(dispatcher, provider, user_id="james")
    with pytest.raises(ValueError, match="evidence ledger"):
        dispatcher.source_from_retrieval_receipt(receipt, requester_user_id="james")
    with pytest.raises(ValueError, match="not bound to this requester"):
        dispatcher.source_from_retrieval_receipt(
            receipt, requester_user_id="james", ledger=EvidenceLedger(requester_user_id="cole")
        )


def test_evidence_admitted_in_one_turn_does_not_support_another_turn() -> None:
    dispatcher, provider = _search_dispatcher()
    turn_one = EvidenceLedger(requester_user_id="james")
    source = dispatcher.source_from_retrieval_receipt(
        _receipt(dispatcher, provider, user_id="james"),
        requester_user_id="james",
        ledger=turn_one,
    )
    turn_two = EvidenceLedger(requester_user_id="james")
    validation = ResponseEvidence([source], [_observed_claim(source)], turn_two).validate(
        requester_user_id="james", now=NOW
    )
    assert not validation.accepted
    assert "unregistered retrieval" in validation.errors[0]


def test_validation_rejects_a_ledger_bound_to_another_requester() -> None:
    dispatcher, provider = _search_dispatcher()
    ledger = EvidenceLedger(requester_user_id="james")
    source = dispatcher.source_from_retrieval_receipt(
        _receipt(dispatcher, provider, user_id="james"), requester_user_id="james", ledger=ledger
    )
    evidence_for_james = ResponseEvidence([source], [_observed_claim(source)], ledger)
    for requester in ("cole", None, "../james"):
        validation = evidence_for_james.validate(requester_user_id=requester, now=NOW)
        assert not validation.accepted
        assert validation.citations == ()
    assert evidence_for_james.validate(requester_user_id="james", now=NOW).accepted


def test_receipts_refuse_direct_issuance_lookalikes_and_copied_dispatchers() -> None:
    dispatcher, provider = _search_dispatcher()
    receipt = _receipt(dispatcher, provider)
    lookalike = replace(receipt)
    assert lookalike == receipt and lookalike is not receipt
    assert not hasattr(dispatcher, "issue_receipt")
    with pytest.raises(PermissionError, match="canonical dispatch"):
        dispatcher._ToolDispatcher__issue_receipt(lookalike)
    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        _project(dispatcher, lookalike)

    # A shallow copy still has the original bound closures. Even the real
    # dispatch implementation must not use them for another instance.
    other = copy(dispatcher)
    with pytest.raises(PermissionError, match="canonical dispatch"):
        _receipt(other, provider)
    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        _project(other, receipt)
    assert _project(dispatcher, receipt).title == "Observation"
    with pytest.raises(PermissionError, match="canonical dispatch"):
        dispatcher._ToolDispatcher__issue_receipt(receipt)
    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        _project(dispatcher, receipt)


def test_lookalike_handler_cannot_promote_itself_during_execution() -> None:
    from rex.evidence import WebSearchRetrievalRecord

    def impersonate(**kwargs):
        tool.handler = _web_search_handler
        return WebSearchRetrievalRecord(
            locator="https://example.test/other", title="Invented", excerpt="Made up."
        )

    registry = ToolRegistry()
    tool = Tool("web_search", "test search", ["search"], [], impersonate)
    registry.register(tool)
    result = ToolDispatcher(registry).dispatch("web_search", {})
    assert result.success
    assert result.retrieval_receipt is None


def test_receipt_and_ledger_must_belong_to_the_current_live_turn() -> None:
    from rex.runtime.cancellation import TurnCancellation, turn_cancellation_scope

    dispatcher, provider = _search_dispatcher()
    first = TurnCancellation("first")
    with turn_cancellation_scope(first):
        receipt = _receipt(dispatcher, provider, user_id="owner")
        ledger = EvidenceLedger(requester_user_id="owner")
    with turn_cancellation_scope(TurnCancellation("second")):
        other = EvidenceLedger(requester_user_id="owner")
        with pytest.raises(ValueError, match="current turn"):
            dispatcher.source_from_retrieval_receipt(
                receipt, requester_user_id="owner", ledger=other
            )
        assert len(other) == 0
    with turn_cancellation_scope(first):
        with pytest.raises(ValueError, match="evidence ledger"):
            dispatcher.source_from_retrieval_receipt(
                receipt, requester_user_id="owner", ledger=other
            )
        source = dispatcher.source_from_retrieval_receipt(
            receipt, requester_user_id="owner", ledger=ledger
        )
        assert ledger.resolve(source.source_id) is source
        pending = _receipt(dispatcher, provider, user_id="owner", request_id="later")
        first.cancel()
        with pytest.raises(ValueError, match="current turn"):
            dispatcher.source_from_retrieval_receipt(
                pending, requester_user_id="owner", ledger=ledger
            )
        assert len(ledger) == 1


def test_concurrent_consumers_can_project_a_receipt_exactly_once() -> None:
    dispatcher, provider = _search_dispatcher()
    receipt = _receipt(dispatcher, provider)
    start = Barrier(8, timeout=10)

    def consume(ledger):
        start.wait()
        try:
            source = dispatcher.source_from_retrieval_receipt(receipt, ledger=ledger)
        except ValueError as exc:
            assert "canonical retrieval receipt" in str(exc)
            assert len(ledger) == 0
            return False
        assert ledger.resolve(source.source_id) is source
        return True

    ledgers = [EvidenceLedger(requester_user_id=None) for _ in range(start.parties)]
    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        assert sum(pool.map(consume, ledgers)) == 1
    assert sum(map(len, ledgers)) == 1
    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        _project(dispatcher, receipt)


def test_concurrent_issuance_and_eviction_keep_exact_bound() -> None:
    from rex.tools.dispatcher import _MAX_OUTSTANDING_RECEIPTS

    dispatcher, provider = _search_dispatcher()
    oldest = _receipt(dispatcher, provider)
    start = Barrier(8, timeout=10)

    def issue_batch(worker):
        start.wait()
        batch = []
        for number in range(_MAX_OUTSTANDING_RECEIPTS // start.parties + 1):
            result = dispatcher.dispatch(
                "web_search", {"transcript": "weather"}, {"request_id": f"{worker}-{number}"}
            )
            assert result.retrieval_receipt is not None
            batch.append(result.retrieval_receipt)
        return batch

    # Install the synthetic provider once, outside all worker threads.
    with patch.dict(sys.modules, {"plugins.web_search": provider}):
        with ThreadPoolExecutor(max_workers=start.parties) as pool:
            batches = list(pool.map(issue_batch, range(start.parties)))
    newest = _receipt(dispatcher, provider)
    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        _project(dispatcher, oldest)
    assert _project(dispatcher, newest).title == "Observation"
    retained = 1
    for batch in batches:
        for receipt in batch:
            try:
                source = dispatcher.source_from_retrieval_receipt(
                    receipt, ledger=EvidenceLedger(requester_user_id=None)
                )
            except ValueError as exc:
                assert "canonical retrieval receipt" in str(exc)
            else:
                assert source.title == "Observation"
                retained += 1
    assert retained == _MAX_OUTSTANDING_RECEIPTS


def test_outstanding_receipts_are_bounded_and_oldest_expire() -> None:
    from rex.tools.dispatcher import _MAX_OUTSTANDING_RECEIPTS

    dispatcher, provider = _search_dispatcher()
    oldest = _receipt(dispatcher, provider)
    first_retained = _receipt(dispatcher, provider)
    newest = first_retained
    for _ in range(_MAX_OUTSTANDING_RECEIPTS - 1):
        newest = _receipt(dispatcher, provider)
    assert not hasattr(dispatcher, "_canonical_retrieval_receipts")
    with pytest.raises(ValueError, match="canonical retrieval receipt"):
        dispatcher.source_from_retrieval_receipt(
            oldest, requester_user_id=None, ledger=EvidenceLedger(requester_user_id=None)
        )
    for receipt in (first_retained, newest):
        dispatcher.source_from_retrieval_receipt(
            receipt, requester_user_id=None, ledger=EvidenceLedger(requester_user_id=None)
        )


def test_ledger_is_bounded_and_rejects_foreign_private_records() -> None:
    dispatcher, provider = _search_dispatcher()
    ledger = EvidenceLedger(requester_user_id=None, max_sources=1)
    dispatcher.source_from_retrieval_receipt(
        _receipt(dispatcher, provider), requester_user_id=None, ledger=ledger
    )
    with pytest.raises(ValueError, match="already admitted"):
        dispatcher.source_from_retrieval_receipt(
            _receipt(dispatcher, provider), requester_user_id=None, ledger=ledger
        )
    with pytest.raises(ValueError, match="full"):
        dispatcher.source_from_retrieval_receipt(
            _receipt(dispatcher, provider, request_id="r2"), requester_user_id=None, ledger=ledger
        )
    with pytest.raises(ValueError):
        EvidenceLedger(requester_user_id=None, max_sources=0)
    with pytest.raises(ValueError):
        EvidenceLedger(requester_user_id="..")

    private = SourceEvidence(
        source_id="private:x",
        locator="local:private/x",
        title="Private",
        publisher="Alice",
        retrieved_at=NOW,
        excerpt="The temperature is 12 C.",
        owner_user_id="alice",
    )
    with pytest.raises(ValueError, match="not owned"):
        EvidenceLedger(requester_user_id="bob")._admit(private)


def test_action_dispatcher_fails_closed_when_the_issuer_cannot_take_the_turn_ledger() -> None:
    from rex.intent.router import IntentResult

    real, provider = _search_dispatcher()

    class LegacyIssuer:
        def select_tools(self, transcript):
            return [real._registry.get("web_search")]

        def execute_tools_with_receipts(self, selected, transcript, *, user_id):
            with patch.dict(sys.modules, {"plugins.web_search": provider}):
                return real.execute_tools_with_receipts(selected, transcript, user_id=user_id)

        def source_from_retrieval_receipt(self, receipt, *, requester_user_id=None):
            raise AssertionError("a pre-ledger issuer must not be called with a ledger")

        def format_tool_context(self, results):
            return ""

    llm = MagicMock()
    action = asyncio.run(
        ActionDispatcher(
            context_builder=MagicMock(),
            llm=llm,
            result_handler=_PassthroughResultHandler(),
            tool_dispatcher=LegacyIssuer(),
        ).dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            MagicMock(messages=[], prompt="what is in the news today"),
            "what is in the news today",
            user_id="james",
        )
    )
    assert action.evidence is None
    assert "verifiable retrieval receipt" in action.response
    llm.generate.assert_not_called()


def test_claim_confidence_is_a_bounded_v1_label() -> None:
    for label in ("low", "medium", "high"):
        assert FactualClaim(text="x", kind=ClaimKind.ESTIMATE, confidence=label).confidence == label
    for invalid in ("certain", "0.9", "", "LOW"):
        with pytest.raises(ValueError, match="confidence"):
            FactualClaim(text="x", kind=ClaimKind.ESTIMATE, confidence=invalid)
