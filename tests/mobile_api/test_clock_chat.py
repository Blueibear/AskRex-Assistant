"""Physical iPhone QA regressions for the existing read-only clock capability."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from rex.intent.router import IntentRouter
from rex.mobile_api.action_context import MobileActionDeniedError, mobile_action_context
from rex.mobile_api.chat import MobileChatService
from rex.openclaw.tools.time_tool import time_now
from tests.test_r1_conversational_replies import _assistant


def _utc_router():
    return IntentRouter(tool_context_fn=lambda: {"location": "UTC", "timezone": "UTC"})


def _utc_answer(when):
    return f"It's {when.strftime('%I:%M %p').lstrip('0')} in UTC."


def test_mobile_canonical_clock_obeys_chat_grant():
    revalidate = Mock()
    with mobile_action_context({"chat.send"}, revalidate=revalidate):
        result = time_now("UTC")
    assert result["timezone"] == "UTC"
    assert result["local_time"]
    revalidate.assert_called()


def test_mobile_direct_clock_preserves_authorization_denial():
    with mobile_action_context(set()):
        with pytest.raises(MobileActionDeniedError):
            _utc_router().route("What time is it?")


def test_mobile_generic_openclaw_executor_remains_denied():
    from rex.openclaw.tool_executor import execute_tool

    with mobile_action_context({"chat.send"}):
        with pytest.raises(MobileActionDeniedError):
            execute_tool({"tool": "time_now", "args": {"location": "UTC"}}, {})


@pytest.mark.parametrize("stream", [False, True])
def test_mobile_chat_time_question_answers_without_model(monkeypatch, tmp_path, stream):
    assistant = _assistant(monkeypatch, tmp_path, "Unverified model answer.")
    assistant._intent_router = _utc_router()
    dispatcher = assistant._action_dispatcher
    dispatcher._tool_dispatcher = None
    dispatcher._ha_bridge = None
    dispatcher._shopping_list_handler = None
    dispatcher._device_state_handler = None
    dispatcher._result_handler._tool_router_fn = lambda completion, *_: completion
    assistant._llm.generate = Mock(side_effect=AssertionError("Model must not run"))
    assistant._llm.stream = Mock(side_effect=AssertionError("Model must not run"))
    service = MobileChatService(assistant_factory=lambda: assistant)
    kwargs = {
        "user_id": "alice",
        "device_id": "fixture-phone",
        "capability_scopes": frozenset({"chat.send"}),
        "authorization_check": Mock(),
    }
    before = datetime.now(UTC)
    if stream:
        result = " ".join(service.stream("What time is it?", **kwargs))
    else:
        result = service.generate("What time is it?", **kwargs)
    after = datetime.now(UTC)
    assert result in {_utc_answer(before), _utc_answer(after)}
    assistant._llm.generate.assert_not_called()
    assistant._llm.stream.assert_not_called()
    kwargs["authorization_check"].assert_called()


def test_mobile_clock_unknown_location_does_not_relabel_server_clock():
    with mobile_action_context({"chat.send"}):
        result = IntentRouter().route("What time is it in Notarealcity?")
    assert result.handled
    assert result.response == "I couldn't determine the time for that location."


def test_mobile_clock_without_location_identifies_server_time():
    with mobile_action_context({"chat.send"}):
        result = IntentRouter().route("What time is it?")
    assert result.handled
    assert "Rex server time" in result.response


def test_mobile_clock_revalidation_denial_precedes_read(monkeypatch):
    from rex.mobile_api.errors import MobileApiError

    clock = Mock(side_effect=AssertionError("Denied clock must not run"))
    monkeypatch.setattr("rex.openclaw.tools.time_tool._execute_time_now", clock)
    denied = Mock(side_effect=MobileApiError("FORBIDDEN", "Grant no longer active.", 403))
    with mobile_action_context({"chat.send"}, revalidate=denied):
        with pytest.raises(MobileApiError):
            _utc_router().route("What time is it?")
    denied.assert_called_once()
    clock.assert_not_called()
