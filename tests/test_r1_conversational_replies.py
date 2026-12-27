"""R1: ordinary conversation is usable while factual claims still need evidence."""

from __future__ import annotations

import asyncio

import pytest

import rex.assistant as assistant_module
from rex.actions.dispatcher import ActionResult
from rex.context.builder import ContextPackage
from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE
from rex.response.builder import ResponseBuilder
from rex.response.conversational import is_conversational_reply
from rex.tools.result_handler import UNVERIFIED_ACTION_CLAIM_REPLACEMENT

TIME_TOOL = (
    'TOOL_RESULT: {"args":{"location":"New York, NY"},"result":{"date":"2026-04-22",'
    '"local_time":"2026-04-22 09:00","timezone":"America/New_York"},"tool":"time_now"}'
)

CONVERSATIONAL = [
    "Hey! What's up?",
    "Hello! How can I help?",
    "Which timer do you mean?",
    "I did not change anything.",
    "Sorry, I didn't catch that. Could you repeat it?",
    "Would you like me to check today's weather?",
    "Thanks! Let me know if you need anything else.",
    "I was created to run locally from this project.",
]
FACTUAL_OR_MIXED = [
    "Hey! What's up? The stock is $95.",
    "What's up with the stock price being $95?",
    "Hello! The stock is $95.",
    "In my opinion, cats have three hearts.",
    "I think cats have three hearts.",
    "Since Paris hosted the 2024 Olympics, which city do you mean?",
    "Which city hosted the Olympics in 2024?",
    "The capital of France is Paris.",
    "I was created by OpenAI.",
    "I believe the current temperature is mild.",
    "It's 9:00 AM in New York.",
    "normal reply",
    "Did you know that cats have three hearts?",
    "Did you know cats have three hearts?",
    "Have you heard that the moon has nine moons?",
    "Isn't it true that spiders have six legs?",
    "Which of the two moons of the earth do you mean?",
    "Would you like me to explain why cats have three hearts?",
    "Hi! Did you know bananas are berries?",
    "Which timer do you mean? Cats have three hearts.",
    "I'd say three hearts beat in every cat.",
    "Let me know if you knew that cats have three hearts.",
    "What do you mean? The moon has nine moons.",
]


@pytest.mark.parametrize("text", CONVERSATIONAL)
def test_allow_list_accepts_non_assertive_conversation(text: str) -> None:
    assert is_conversational_reply(text)


@pytest.mark.parametrize("text", FACTUAL_OR_MIXED)
def test_allow_list_rejects_factual_mixed_and_premise_replies(text: str) -> None:
    assert not is_conversational_reply(text)


def test_tool_output_never_grounds_model_prose() -> None:
    # F1: digit/name overlap with a tool result is not claim support.
    for text in (
        "It's 9:00 AM in New York.",
        "The moon has 9 moons.",
        "It is 4:22 AM in New York.",
    ):
        assert not is_conversational_reply(text, tool_outputs=[TIME_TOOL])


def _build(action: ActionResult) -> str:
    return ResponseBuilder().build(action, ContextPackage()).text


@pytest.mark.parametrize("text", CONVERSATIONAL)
def test_response_builder_keeps_model_conversation(text: str) -> None:
    assert _build(ActionResult(success=True, response=text, model_generated=True)) == text


@pytest.mark.parametrize("text", FACTUAL_OR_MIXED)
def test_response_builder_still_abstains_for_uncited_factual_model_text(text: str) -> None:
    action = ActionResult(success=True, response=text, model_generated=True)
    assert _build(action) == UNSUPPORTED_FACTUAL_RESPONSE


def test_whole_delivered_body_is_validated_including_plugin_text() -> None:
    # F2: a harmless model prefix cannot carry appended plugin text past the gate.
    for response in (
        "Hello! How can I help?\n\nAdditional info:\nThe stock is $95.",
        "Hello!\n\nAdditional info:\nYour meeting with Dana moved to Friday.",
        "Hello!\n\nAdditional info:\nI turned on the kitchen lights.",
        "Hello!\n\nAdditional info:\nCats have three hearts.",
    ):
        action = ActionResult(
            success=True, response=response, model_generated=True, model_text="Hello!"
        )
        assert _build(action) == UNSUPPORTED_FACTUAL_RESPONSE
    harmless = "Hello! How can I help?\n\nAdditional info:\nLet me know if you need anything else."
    action = ActionResult(success=True, response=harmless, model_generated=True)
    assert _build(action) == harmless


def test_tool_grounding_metadata_does_not_admit_model_time_prose() -> None:
    for response in ("It's 9:00 AM in New York.", "It's 7:15 AM in New York."):
        action = ActionResult(
            success=True, response=response, model_generated=True, tool_grounding=(TIME_TOOL,)
        )
        assert _build(action) == UNSUPPORTED_FACTUAL_RESPONSE


def test_required_evidence_is_never_satisfied_by_conversational_wording() -> None:
    action = ActionResult(
        success=True,
        response="Hello! How can I help?",
        model_generated=True,
        requires_evidence=True,
    )
    assert _build(action) == UNSUPPORTED_FACTUAL_RESPONSE


class _Model:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def __call__(self, *args, **kwargs):
        return self

    def generate(self, *args, **kwargs):
        return self.reply

    def stream(self, *args, **kwargs):
        return iter([self.reply])


def _assistant(monkeypatch, tmp_path, reply: str):
    model = _Model(reply)
    monkeypatch.setattr(assistant_module, "LanguageModel", model)
    return assistant_module.Assistant(transcripts_dir=tmp_path, user_id="default")


async def _stream(assistant, text: str) -> str:
    # Streaming delivers one verified sentence per chunk.
    return " ".join(chunk.strip() for chunk in [c async for c in assistant.stream_reply(text)])


@pytest.mark.parametrize(
    "reply", ["Hello! How can I help?", "Which timer do you mean?", "Hey! What's up?"]
)
def test_generate_and_stream_deliver_the_same_conversational_reply(
    monkeypatch, tmp_path, reply: str
) -> None:
    generated = asyncio.run(_assistant(monkeypatch, tmp_path, reply).generate_reply("hi"))
    streamed = asyncio.run(_stream(_assistant(monkeypatch, tmp_path / "s", reply), "hi"))
    assert generated == streamed == reply


def test_generate_and_stream_both_refuse_a_mixed_factual_reply(monkeypatch, tmp_path) -> None:
    reply = "Hello! The stock is $95."
    generated = asyncio.run(_assistant(monkeypatch, tmp_path, reply).generate_reply("hi"))
    streamed = asyncio.run(_stream(_assistant(monkeypatch, tmp_path / "s", reply), "hi"))
    assert generated == streamed == UNSUPPORTED_FACTUAL_RESPONSE


def test_model_success_claim_becomes_canonical_no_action_message(monkeypatch, tmp_path) -> None:
    reply = asyncio.run(
        _assistant(monkeypatch, tmp_path, "I added that to your shopping list.").generate_reply(
            "Tell me something useful"
        )
    )
    assert reply == UNVERIFIED_ACTION_CLAIM_REPLACEMENT


@pytest.mark.parametrize("prompt", ["Hello, Rex", "hello rex!", "Hi AskRex", "hey, Rex.", "hello"])
def test_mobile_greeting_uses_local_shortcut_without_model(monkeypatch, tmp_path, prompt):
    from unittest.mock import Mock

    from rex.mobile_api.chat import MobileChatService

    assistant = _assistant(monkeypatch, tmp_path, "Ready to help with your next request.")
    # No real capability or tool handlers may execute during this reproduction.
    dispatcher = assistant._action_dispatcher
    dispatcher._tool_dispatcher = None
    dispatcher._ha_bridge = None
    dispatcher._shopping_list_handler = None
    dispatcher._device_state_handler = None
    dispatcher._result_handler._tool_router_fn = lambda completion, *_: completion
    assistant._llm.generate = Mock(return_value="Ready to help with your next request.")
    service = MobileChatService(assistant_factory=lambda: assistant)
    generated = service.generate(prompt, user_id="alice", device_id="fixture-phone")
    streamed = " ".join(service.stream(prompt, user_id="alice", device_id="fixture-phone"))
    assert generated == streamed == "Hello. How can I help?"
    assistant._llm.generate.assert_not_called()


@pytest.mark.parametrize("prompt", ["Hello Rex, write a story", "Hello Rex, turn on the lights"])
def test_named_greeting_does_not_swallow_followup_request(prompt):
    from rex.intent.router import IntentRouter

    assert not IntentRouter().route(prompt).handled


@pytest.mark.parametrize(
    ("prompt", "reply"),
    [
        ("What is 2 plus 2?", "4"),
        ("Write a fictional story about a robot.", "Once upon a time, a wizard smiled."),
        ("Do not send an email.", "Okay."),
        ("Reply with a greeting only; do not use tools.", "Hello!"),
    ],
)
def test_mobile_text_and_stream_skip_unrelated_generic_dispatch(
    monkeypatch, tmp_path, prompt, reply
):
    from unittest.mock import Mock

    from rex.mobile_api.chat import MobileChatService
    from rex.tools.dispatcher import ToolDispatcher
    from rex.tools.registry import get_default_registry

    assistant = _assistant(monkeypatch, tmp_path, reply)
    registry = get_default_registry()
    granted = frozenset(p for tool in registry.all_tools() for p in tool.required_permissions)
    dispatcher = ToolDispatcher(registry)
    dispatcher.select_tools_for_user = lambda message, *, user_id: dispatcher.select_tools(
        message, user_id=user_id, granted_permissions=granted
    )
    dispatcher.execute_tools_with_receipts = Mock(return_value=({}, {}))
    dispatcher.dispatch = Mock(side_effect=AssertionError("No real handler may run"))
    dispatcher.recovery_plan = Mock(return_value=None)
    ad = assistant._action_dispatcher
    ad._tool_dispatcher = dispatcher
    ad._ha_bridge = None
    ad._shopping_list_handler = None
    ad._device_state_handler = None
    ad._result_handler._tool_router_fn = lambda completion, *_: completion
    service = MobileChatService(assistant_factory=lambda: assistant)
    assert service.generate(prompt, user_id="alice", device_id="fixture-phone") == reply
    assert " ".join(service.stream(prompt, user_id="alice", device_id="fixture-phone")) == reply
    dispatcher.execute_tools_with_receipts.assert_not_called()
    dispatcher.dispatch.assert_not_called()
    dispatcher.recovery_plan.assert_not_called()


def test_mobile_capability_question_uses_local_inventory_without_model(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from rex.capabilities.registry import CapabilityRegistry
    from rex.mobile_api.chat import MobileChatService

    assistant = _assistant(monkeypatch, tmp_path, "Unverified model answer.")
    registry = CapabilityRegistry()
    registry_mock = Mock(return_value=registry)
    monkeypatch.setattr("rex.capabilities.registry.get_capability_registry", registry_mock)
    dispatcher = assistant._action_dispatcher
    dispatcher._tool_dispatcher = None
    dispatcher._ha_bridge = None
    dispatcher._shopping_list_handler = None
    dispatcher._device_state_handler = None
    dispatcher._result_handler._tool_router_fn = lambda completion, *_: completion
    assistant._llm.generate = Mock(side_effect=AssertionError("Model must not run"))
    assistant._llm.stream = Mock(side_effect=AssertionError("Model must not run"))
    service = MobileChatService(assistant_factory=lambda: assistant)
    prompt = "Hello, Rex. What can you help me with?"
    expected = "I can chat with you, but no integrations are set up yet."
    assert service.generate(prompt, user_id="alice", device_id="fixture-phone") == expected
    assert " ".join(service.stream(prompt, user_id="alice", device_id="fixture-phone")) == expected
    assistant._llm.generate.assert_not_called()
    assistant._llm.stream.assert_not_called()
    assert registry_mock.call_count >= 2
