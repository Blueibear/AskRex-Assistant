from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

from rex.actions.dispatcher import ActionDispatcher
from rex.context.builder import ContextPackage
from rex.intent.router import IntentResult
from rex.response.builder import ResponseBuilder
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry, _web_search_handler


class _ResultHandler:
    async def process(self, transcript, completion, **kwargs):
        return completion


class _SearchDispatcher:
    def __init__(self, result: str, *, retrieved_at: datetime | None = None) -> None:
        self.result = result
        self.retrieved_at = retrieved_at
        self._provider = ModuleType("plugins.web_search")

        def search_web(query, config):
            if self.result.startswith("[tool error:"):
                raise RuntimeError("search provider unavailable")
            if self.result == "Unattributed current claim":
                return {"title": "Missing URL", "snippet": self.result}
            return {
                "url": "https://example.test/story",
                "title": "Top story",
                "snippet": self.result.rsplit("\n", maxsplit=1)[-1],
            }

        self._provider.search_web = search_web
        registry = ToolRegistry()
        registry.register(
            Tool(
                name="web_search",
                description="test web search",
                capability_tags=["search"],
                requires_config=[],
                handler=_web_search_handler,
            )
        )
        self._tool = registry.get("web_search")
        assert self._tool is not None
        self._dispatcher = ToolDispatcher(
            registry,
            retrieval_clock=lambda: self.retrieved_at or datetime.now(UTC),
        )

    def select_tools(self, transcript):
        return [SimpleNamespace(name="web_search", operation="read")]

    def execute_tools(self, selected, transcript, *, user_id):
        return {"web_search": self.result}

    def execute_tools_with_receipts(self, selected, transcript, *, user_id):
        with patch.dict(sys.modules, {"plugins.web_search": self._provider}):
            return self._dispatcher.execute_tools_with_receipts(
                [self._tool], transcript, user_id=user_id
            )

    def source_from_retrieval_receipt(self, receipt, *, requester_user_id=None, ledger=None):
        return self._dispatcher.source_from_retrieval_receipt(
            receipt, requester_user_id=requester_user_id, ledger=ledger
        )

    def format_tool_context(self, results):
        return f"web_search: {results['web_search']}"


def _context_builder():
    return SimpleNamespace(
        build=lambda *args, **kwargs: SimpleNamespace(
            messages=[
                {"role": "system", "content": kwargs.get("tool_context", "")},
                {"role": "user", "content": "what is in the news today"},
            ],
            prompt="what is in the news today",
        )
    )


def _context():
    return SimpleNamespace(
        messages=[{"role": "user", "content": "what is in the news today"}],
        prompt="what is in the news today",
    )


def test_verified_current_news_result_is_returned_from_the_registered_retrieval() -> None:
    llm = MagicMock()
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=_SearchDispatcher(
            "Top story - https://example.test/story\nVerified current snippet"
        ),
    )

    result = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            _context(),
            "what is in the news today",
            user_id="james",
        )
    )

    assert result.model_generated is False
    assert result.response == "Verified current snippet"
    assert result.evidence is not None
    assert result.requires_evidence is True
    llm.generate.assert_not_called()


def test_failed_current_news_search_returns_honest_failure_without_llm() -> None:
    llm = MagicMock()
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=_SearchDispatcher("[tool error: search provider unavailable]"),
    )

    result = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            _context(),
            "what is in the news today",
            user_id="james",
        )
    )

    assert result.model_generated is False
    assert "couldn't verify current news" in result.response.lower()
    assert "won't guess" in result.response.lower()
    llm.generate.assert_not_called()


def test_malformed_current_news_result_fails_closed_without_llm() -> None:
    llm = MagicMock()
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=_SearchDispatcher("Unattributed current claim"),
    )

    result = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            _context(),
            "what happened today?",
            user_id="james",
        )
    )

    assert "couldn't verify current news" in result.response.lower()
    assert result.evidence is None
    assert result.requires_evidence is False
    llm.generate.assert_not_called()


def test_stale_current_search_record_is_rejected_by_the_terminal_evidence_gate() -> None:
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    llm = MagicMock()
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=_SearchDispatcher(
            "Top story - https://example.test/story\nVerified current snippet",
            retrieved_at=now - timedelta(hours=2),
        ),
    )

    action = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            _context(),
            "what happened today?",
            user_id="james",
        )
    )
    # The production assistant always builds with the turn's requester; the
    # per-turn evidence ledger is bound to that identity.
    response = ResponseBuilder(evidence_now=now).build(action, ContextPackage(), user_id="james")

    assert "cannot verify" in response.text
    assert "current claim references stale source: web_search:" in response.evidence_errors[0]
    llm.generate.assert_not_called()


def test_current_search_evidence_is_not_rendered_for_another_requester() -> None:
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=MagicMock(),
        result_handler=_ResultHandler(),
        tool_dispatcher=_SearchDispatcher(
            "Top story - https://example.test/story\nVerified current snippet",
            retrieved_at=now,
        ),
    )
    action = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            _context(),
            "what happened today?",
            user_id="james",
        )
    )

    for requester in ("cole", None):
        response = ResponseBuilder(evidence_now=now).build(
            action, ContextPackage(), user_id=requester
        )
        assert "cannot verify" in response.text
        assert response.evidence_errors == ("evidence ledger is not bound to this requester",)
        assert response.terminal_evidence is None

    owner = ResponseBuilder(evidence_now=now).build(action, ContextPackage(), user_id="james")
    assert owner.text == "Verified current snippet"
    assert owner.terminal_evidence is not None


def test_missing_dispatcher_fails_closed_for_current_news() -> None:
    llm = MagicMock()
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=None,
    )

    result = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            _context(),
            "what is in the news today",
            user_id="james",
        )
    )

    assert "couldn't verify current news" in result.response.lower()
    llm.generate.assert_not_called()


def test_current_news_bypasses_pending_home_assistant_clarification() -> None:
    llm = MagicMock()
    ha_bridge = MagicMock()
    ha_bridge.enabled = True
    ha_bridge.process_transcript.return_value = "Which light did you mean?"
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=_SearchDispatcher(
            "Top story - https://example.test/story\nVerified current snippet"
        ),
        ha_bridge=ha_bridge,
    )

    result = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type="current_info"),
            _context(),
            "what happened today?",
            user_id="james",
        )
    )

    assert result.response == "Verified current snippet"
    ha_bridge.process_transcript.assert_not_called()
    ha_bridge.undo_last.assert_not_called()


class _FailingLiveDispatcher:
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name

    def select_tools(self, transcript):
        return [SimpleNamespace(name=self.tool_name, operation="read")]

    def execute_tools_with_receipts(self, selected, transcript, *, user_id):
        return {self.tool_name: "[tool error: provider unavailable]"}, {}

    def format_tool_context(self, results):
        return ""


def test_failed_live_weather_tool_fails_closed_without_llm() -> None:
    llm = MagicMock()
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=_FailingLiveDispatcher("weather_now"),
    )

    result = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type=None),
            _context(),
            "what is the weather in Chicago right now?",
            user_id="james",
        )
    )

    assert "couldn't verify current weather" in result.response.lower()
    llm.generate.assert_not_called()


def test_failed_live_stock_tool_fails_closed_without_llm() -> None:
    llm = MagicMock()
    dispatcher = ActionDispatcher(
        context_builder=_context_builder(),
        llm=llm,
        result_handler=_ResultHandler(),
        tool_dispatcher=_FailingLiveDispatcher("web_search"),
    )

    result = asyncio.run(
        dispatcher.dispatch(
            IntentResult(handled=False, response=None, intent_type=None),
            _context(),
            "what is the stock price of ACME right now?",
            user_id="james",
        )
    )

    assert "couldn't verify current stock information" in result.response.lower()
    llm.generate.assert_not_called()
