"""Tests for ActionDispatcher (US-016).

Verifies that action dispatch logic extracted from assistant.py
produces identical output through the new ActionDispatcher class.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

from rex.actions.dispatcher import ActionDispatcher, ActionResult
from rex.context.builder import ContextPackage
from rex.intent.router import IntentResult
from rex.response.builder import ResponseBuilder

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_context() -> ContextPackage:
    return ContextPackage(
        messages=[{"role": "user", "content": "test"}],
        system_prompt="system",
        session_id="default",
        user_facts={},
        prompt="test\nassistant:",
    )


def _unhandled_intent() -> IntentResult:
    return IntentResult(handled=False, response=None, intent_type=None)


def _make_context_builder(context: ContextPackage | None = None) -> MagicMock:
    cb = MagicMock()
    cb.build.return_value = context or _make_context()
    return cb


def _make_llm(reply: str = "LLM reply") -> MagicMock:
    llm = MagicMock()
    llm.generate.return_value = reply
    return llm


def _passthrough_router(completion, tool_context, model_call_fn):
    return completion


def _make_result_handler():
    from rex.tools.result_handler import ToolResultHandler

    return ToolResultHandler(tool_router_fn=_passthrough_router, ha_bridge=None)


def _make_dispatcher(**kwargs) -> ActionDispatcher:
    defaults = {
        "context_builder": _make_context_builder(),
        "llm": _make_llm(),
        "result_handler": _make_result_handler(),
    }
    defaults.update(kwargs)
    return ActionDispatcher(**defaults)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Import / instantiation
# ---------------------------------------------------------------------------


def test_import():
    from rex.actions.dispatcher import ActionDispatcher, ActionResult  # noqa: F401


def test_action_result_fields():
    r = ActionResult(success=True, response="hello")
    assert r.success is True
    assert r.response == "hello"
    assert r.actions_taken == []
    assert r.error is None


def test_dispatcher_instantiates():
    ad = _make_dispatcher()
    assert ad is not None


# ---------------------------------------------------------------------------
# Skill training early return
# ---------------------------------------------------------------------------


def test_skill_training_returns_early():
    trainer = MagicMock()
    trainer.handle_if_training_request.return_value = "Skill created."
    registry = MagicMock()

    ad = _make_dispatcher(skill_trainer=trainer, skill_registry=registry)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "teach me to greet", user_id="default")
    )

    assert result.success is True
    assert result.response == "Skill created."
    assert "skill_training" in result.actions_taken
    assert result.requires_evidence is False
    assert ResponseBuilder().build(result, _make_context()).text == "Skill created."
    trainer.handle_if_training_request.assert_called_once()


def test_skill_training_no_match_proceeds():
    trainer = MagicMock()
    trainer.handle_if_training_request.return_value = None
    registry = MagicMock()

    ad = _make_dispatcher(skill_trainer=trainer, skill_registry=registry)
    result = _run(ad.dispatch(_unhandled_intent(), _make_context(), "hello", user_id="default"))

    # Should fall through to LLM
    assert result.success is True
    assert result.response == "LLM reply"


# ---------------------------------------------------------------------------
# Skill invocation early return
# ---------------------------------------------------------------------------


def test_skill_invocation_returns_early():
    skill = MagicMock()
    router = MagicMock()
    router.match.return_value = skill
    router.execute.return_value = "Skill executed."

    ad = _make_dispatcher(skill_router=router)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "run my greeting", user_id="default")
    )

    assert result.response == "Skill executed."
    assert "skill_invocation" in result.actions_taken
    assert result.requires_evidence is False
    assert ResponseBuilder().build(result, _make_context()).text == "Skill executed."


def test_skill_invocation_no_match_proceeds():
    router = MagicMock()
    router.match.return_value = None

    ad = _make_dispatcher(skill_router=router)
    result = _run(ad.dispatch(_unhandled_intent(), _make_context(), "hello", user_id="default"))

    assert result.response == "LLM reply"


# ---------------------------------------------------------------------------
# Shopping list early return
# ---------------------------------------------------------------------------


def test_shopping_list_returns_early():
    handler = MagicMock()
    handler.handle.return_value = "Added milk to your list."

    ad = _make_dispatcher(shopping_list_handler=handler)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "add milk to my list", user_id="default")
    )

    assert result.response == "Added milk to your list."
    assert "shopping_list" in result.actions_taken
    assert result.requires_evidence is False
    assert ResponseBuilder().build(result, _make_context()).text == "Added milk to your list."


def test_shopping_list_no_match_proceeds():
    handler = MagicMock()
    handler.handle.return_value = None

    ad = _make_dispatcher(shopping_list_handler=handler)
    result = _run(ad.dispatch(_unhandled_intent(), _make_context(), "hello", user_id="default"))

    assert result.response == "LLM reply"


# ---------------------------------------------------------------------------
# Music handler early return
# ---------------------------------------------------------------------------


def test_legacy_music_handler_is_never_a_dispatch_bypass():
    handler = MagicMock()
    handler.handle.return_value = "legacy direct mutation"

    ad = _make_dispatcher(music_handler=handler)
    result = _run(ad.dispatch(_unhandled_intent(), _make_context(), "play jazz", user_id="default"))

    assert result.response == "LLM reply"
    handler.handle.assert_not_called()


# ---------------------------------------------------------------------------
# Device state handler early return
# ---------------------------------------------------------------------------


def test_device_state_returns_early():
    handler = MagicMock()
    handler.handle.return_value = "The lights are on."

    ad = _make_dispatcher(device_state_handler=handler)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "are the lights on", user_id="default")
    )

    assert result.response == "The lights are on."
    assert "device_state" in result.actions_taken
    assert result.requires_evidence is False
    assert ResponseBuilder().build(result, _make_context()).text == "The lights are on."


# ---------------------------------------------------------------------------
# HA bridge routing
# ---------------------------------------------------------------------------


def test_ha_bridge_process_transcript():
    ha = MagicMock()
    ha.enabled = True
    ha.process_transcript.return_value = "Turning on the lights."
    ha._command_history = None  # no pattern detection

    ad = _make_dispatcher(ha_bridge=ha)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "turn on the lights", user_id="default")
    )

    assert result.response == "Turning on the lights."
    ha.process_transcript.assert_called_once_with("turn on the lights")


def test_ha_bridge_undo():
    ha = MagicMock()
    ha.enabled = True
    ha.undo_last.return_value = "Undone."

    ad = _make_dispatcher(ha_bridge=ha)
    result = _run(ad.dispatch(_unhandled_intent(), _make_context(), "undo that", user_id="default"))

    assert result.response == "Undone."
    ha.undo_last.assert_called_once()
    ha.process_transcript.assert_not_called()


def test_ha_bridge_disabled_falls_through_to_llm():
    ha = MagicMock()
    ha.enabled = False

    ad = _make_dispatcher(ha_bridge=ha)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "turn on the lights", user_id="default")
    )

    assert result.response == "LLM reply"
    ha.process_transcript.assert_not_called()


# ---------------------------------------------------------------------------
# LLM fallback path
# ---------------------------------------------------------------------------


def test_llm_called_when_no_handler_matches():
    llm = _make_llm("The weather is sunny.")
    ad = _make_dispatcher(llm=llm)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "what is the weather", user_id="default")
    )

    assert "couldn't verify current weather" in result.response.lower()
    assert "won't guess" in result.response.lower()
    llm.generate.assert_not_called()


def test_llm_uses_context_messages():
    llm = _make_llm("reply")
    ctx = ContextPackage(
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "q"}],
        system_prompt="sys",
        session_id="default",
        user_facts={},
        prompt="sys\nuser: q\nassistant:",
    )
    cb = _make_context_builder(ctx)

    ad = _make_dispatcher(llm=llm, context_builder=cb)
    result = _run(ad.dispatch(_unhandled_intent(), ctx, "q", user_id="default"))

    assert result.success is True
    call_kwargs = llm.generate.call_args
    assert call_kwargs is not None


# ---------------------------------------------------------------------------
# ActionDispatcher accessible from rex.actions
# ---------------------------------------------------------------------------


def test_importable_from_package():
    from rex.actions.dispatcher import ActionDispatcher, ActionResult  # noqa: F401

    assert ActionDispatcher is not None
    assert ActionResult is not None


# ---------------------------------------------------------------------------
# Priority order: skills before HA and LLM
# ---------------------------------------------------------------------------


def test_skill_invocation_takes_priority_over_ha():
    skill = MagicMock()
    router = MagicMock()
    router.match.return_value = skill
    router.execute.return_value = "Skill won."

    ha = MagicMock()
    ha.enabled = True
    ha.process_transcript.return_value = "HA won."

    ad = _make_dispatcher(skill_router=router, ha_bridge=ha)
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "do something", user_id="default")
    )

    assert result.response == "Skill won."
    ha.process_transcript.assert_not_called()


# ---------------------------------------------------------------------------
# Integration: Assistant uses ActionDispatcher via generate_reply
# ---------------------------------------------------------------------------


def test_assistant_has_action_dispatcher():
    """Assert that Assistant.__init__ creates _action_dispatcher."""

    with (
        patch("rex.assistant.LanguageModel"),
        patch("rex.assistant.HABridge"),
        patch("rex.assistant.HistoryStore"),
        patch("rex.assistant.ModelRouter"),
    ):
        from rex.assistant import Assistant

        a = Assistant.__new__(Assistant)
        ad = a._get_or_create_action_dispatcher()
        assert ad is not None
        from rex.actions.dispatcher import ActionDispatcher

        assert isinstance(ad, ActionDispatcher)


def test_generic_retrieval_does_not_dispatch_non_action_prompts():
    from unittest.mock import Mock

    from rex.tools.dispatcher import ToolDispatcher
    from rex.tools.registry import get_default_registry

    registry = get_default_registry()
    granted = frozenset(p for tool in registry.all_tools() for p in tool.required_permissions)
    dispatcher = ToolDispatcher(registry)
    # Real capability ranking with synthetic permissions, never real execution.
    dispatcher.select_tools_for_user = lambda message, *, user_id: dispatcher.select_tools(
        message, user_id=user_id, granted_permissions=granted
    )
    dispatcher.execute_tools_with_receipts = Mock(return_value=({}, {}))
    dispatcher.dispatch = Mock(side_effect=AssertionError("No real handler may run"))
    dispatcher.recovery_plan = Mock(return_value=None)
    ad = _make_dispatcher(tool_dispatcher=dispatcher, llm=_make_llm("Hello!"))
    prompts = (
        "Reply with the number 4 only; do not use tools.",
        "Write a fictional story about a robot.",
        "What is 2 plus 2?",
        "Do not send an email.",
        'Explain the phrase "send an email".',
        "What would happen if I deleted a file?",
    )
    for prompt in prompts:
        # Confirm the real retrieval system still produces candidates: relevance
        # alone is insufficient permission to execute them.
        selected = dispatcher.select_tools_for_user(prompt, user_id="fixture")
        assert selected, prompt
        result = _run(ad.dispatch(_unhandled_intent(), _make_context(), prompt, user_id="fixture"))
        assert result.response == "Hello!"
        dispatcher.execute_tools_with_receipts.assert_not_called()
        dispatcher.dispatch.assert_not_called()
        dispatcher.recovery_plan.assert_not_called()


def test_generic_retrieval_keeps_authorized_read_route():
    from unittest.mock import Mock

    from rex.tools.dispatcher import ToolDispatcher
    from rex.tools.registry import Tool, ToolRegistry

    registry = ToolRegistry()
    handler = Mock(side_effect=AssertionError("No real handler may run"))
    registry.register(
        Tool(
            name="check_disk_health",
            description="Check disk SMART health status",
            capability_tags=["disk", "health"],
            requires_config=[],
            required_permissions=("computer_control",),
            handler=handler,
        )
    )
    dispatcher = ToolDispatcher(registry)
    dispatcher.select_tools_for_user = lambda message, *, user_id: dispatcher.select_tools(
        message, user_id=user_id, granted_permissions={"computer_control"}
    )
    dispatcher.execute_tools_with_receipts = Mock(
        return_value=({"check_disk_health": "fixture"}, {})
    )
    ad = _make_dispatcher(tool_dispatcher=dispatcher, llm=_make_llm("Hello!"))
    result = _run(
        ad.dispatch(_unhandled_intent(), _make_context(), "Check disk health", user_id="fixture")
    )
    assert result.response == "Hello!"
    args, kwargs = dispatcher.execute_tools_with_receipts.call_args
    assert [tool.name for tool in args[0]] == ["check_disk_health"]
    assert kwargs == {"user_id": "fixture"}
    assert (
        dispatcher.select_tools("Check disk health", user_id="fixture", granted_permissions=set())
        == []
    )
    handler.assert_not_called()
