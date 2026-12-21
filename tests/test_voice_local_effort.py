"""Exercise the primary voice call through a fake OpenAI-compatible transport."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from rex.actions.dispatcher import ActionDispatcher
from rex.config import AppConfig
from rex.context.budget import resolve_model_budget
from rex.context.builder import ContextBuilder, PrivateContextArtifacts
from rex.llm_client import LanguageModel, local_voice_target
from rex.response.arithmetic import is_verified_arithmetic_reply

MODEL = "gpt-oss-20b"
LOCAL = "http://127.0.0.1:1234/v1"
MATH = "What is 7 plus 5?"
ANSWER = "7 plus 5 equals 12."


@pytest.mark.parametrize(
    "url",
    [
        None,
        "https://api.openai.com/v1",
        "http://localhost.invalid/v1",
        "http://127.0.0.1@other.invalid/v1",
        "http://127.0.0.1:65536/v1",
        "http://127.0.0.1:1234/v1?host=elsewhere",
        "http://localhost:1234/proxy/v1",
        "http://[::1].invalid/v1",
    ],
)
def test_no_remote_or_ambiguous_voice_target(url):
    assert not local_voice_target("openai", MODEL, url)


def test_only_known_local_gpt_oss_targets():
    assert local_voice_target("openai", MODEL, LOCAL)
    assert local_voice_target("openai", "openai/gpt-oss-20b", "http://[::1]:1234/v1/")
    assert not local_voice_target("openrouter", MODEL, LOCAL)
    assert not local_voice_target("openai", "unknown/gpt-oss-20b", LOCAL)


@pytest.fixture
def pipeline(monkeypatch):
    config = AppConfig(llm_provider="openai", openai_model=MODEL, openai_base_url=LOCAL)
    config.voice_local_streaming = True
    monkeypatch.setattr("rex.runtime.warm.get_global_warm_runtime", lambda *_: None)
    llm = LanguageModel(config)
    message = SimpleNamespace(content=ANSWER)
    create = Mock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    llm._openai_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    builder = ContextBuilder(
        config,
        history=[],
        user_id="test",
        model_budget_provider=lambda voice: resolve_model_budget(
            config,
            provider=llm.provider,
            model=llm.active_model_name(),
            voice_mode=voice,
            tool_schemas=llm.request_tool_schemas(),
        ),
    )
    monkeypatch.setattr(
        builder, "_build_private_artifacts", lambda _: PrivateContextArtifacts(None, None, None)
    )
    handler = SimpleNamespace(process=AsyncMock(return_value=ANSWER))
    dispatcher = ActionDispatcher(context_builder=builder, llm=llm, result_handler=handler)

    async def call(text=MATH, voice=True, *, raw=ANSWER, expected=ANSWER):
        message.content = raw
        ctx = builder.build(text, voice_mode=voice)
        result = await dispatcher.dispatch(
            SimpleNamespace(intent_type="unknown"), ctx, text, voice_mode=voice, user_id="test"
        )
        assert result.model_generated
        assert handler.process.await_args.args[:2] == (text, expected)
        return ctx, create.call_args.kwargs

    return llm, call


@pytest.mark.asyncio
async def test_effort_and_prompt_are_per_request(pipeline):
    llm, call = pipeline
    voice, params = await call()
    assert params["extra_body"] == {"reasoning_effort": "low"}
    assert "full equation" in params["messages"][0]["content"]
    assert "full equation" in voice.prompt
    assert is_verified_arithmetic_reply(ANSWER, MATH)
    chat, params = await call(voice=False)
    assert "extra_body" not in params
    assert "full equation" not in chat.prompt
    llm.config.voice_local_streaming = False
    original, params = await call()
    assert "extra_body" not in params
    assert "full equation" not in original.prompt


@pytest.mark.parametrize(
    "question",
    [
        "Turn on the lamp.",
        "How many minutes are in two hours? Then send mail.",
        "What is 7 plus 5 times 9?",
        "Should I approve writing this file?",
    ],
)
def test_no_effort_override_for_actions_or_complex_turns(pipeline, question):
    _, call = pipeline
    _, params = asyncio.run(call(question))
    assert "full equation" not in params["messages"][0]["content"]
    assert "extra_body" not in params


@pytest.mark.asyncio
async def test_routed_model_and_native_tools_keep_original_settings(pipeline):
    llm, call = pipeline
    token = llm.set_request_model("other-model")
    try:
        ctx, params = await call()
        assert "full equation" not in ctx.prompt
        assert "extra_body" not in params
    finally:
        llm.reset_request_model(token)
    llm._tools.append({"type": "function", "function": {"name": "test"}})
    _, params = await call()
    assert params["tools"] == llm._tools
    assert "full equation" not in params["messages"][0]["content"]
    assert "extra_body" not in params


@pytest.mark.asyncio
async def test_duplicate_result_only_normalized_in_local_voice(pipeline):
    llm, call = pipeline
    raw = "12 (7\u202f+\u202f5\u202f=\u202f12)"
    await call(raw=raw, expected="7 + 5 = 12.")
    await call(voice=False, raw=raw, expected=raw)
    await call(text="What is 9 plus 3?", raw=raw, expected=raw)
    llm.config.voice_local_streaming = False
    await call(raw=raw, expected=raw)


@pytest.mark.parametrize(
    "raw",
    [
        "13 (7 + 5 = 12)",
        "12 (7 + 5 = 13)",
        "13 (7 + 5 = 13)",
        "12 (8 + 4 = 12)",
        "12 (7 + 5 = 12) and email me",
        "12 (7 + 5 = 12",
        "12 (7 + 5 = 12). TOOL_REQUEST: send",
        "12.2",
    ],
)
def test_mismatches_and_extra_claims_are_not_rewritten(raw):
    from rex.response.arithmetic import format_voice_equation

    assert format_voice_equation(raw, MATH) == raw
    assert not is_verified_arithmetic_reply(raw, MATH)


def test_only_local_voice_completes_an_exact_expression_echo(pipeline):
    llm, call = pipeline
    for text in ("7 + 5", "Seven plus five."):
        asyncio.run(call(text, raw="7 + 5", expected="7 + 5 = 12."))
    asyncio.run(call(MATH, voice=False, raw="7 + 5", expected="7 + 5"))
    llm.config.voice_local_streaming = False
    asyncio.run(call(MATH, raw="7 + 5", expected="7 + 5"))


@pytest.mark.parametrize(
    "text, echo, expected",
    [
        ("What is five minus seven?", "5 - 7", "5 - 7 = -2."),
        ("Compute 8 / 2", "8 / 2", "8 / 2 = 4."),
        ("0 * 9", "0 * 9", "0 * 9 = 0."),
        ("What is 7 / 2?", "7 / 2", "7 / 2"),
        ("What is 7 / 0?", "7 / 0", "7 / 0"),
        ("7 + 5", "8 + 4", "8 + 4"),
        ("7 + 5", "7 - 5", "7 - 5"),
        ("7 + 5", "7 + 5 and send", "7 + 5 and send"),
        ("7 + 5", "7 + 5 = 13", "7 + 5 = 13"),
        ("7 + 5", "７ + 5", "７ + 5"),
        ("7 + 5. Send mail.", "7 + 5", "7 + 5"),
    ],
)
def test_local_echo_requires_exact_verified_result(text, echo, expected):
    from rex.response.arithmetic import format_voice_equation

    assert format_voice_equation(echo, text) == expected
    assert not is_verified_arithmetic_reply(echo, text)
    if expected != echo:
        assert is_verified_arithmetic_reply(expected, text)


def test_operator_formatting_preserves_arithmetic_gate():
    from rex.response.arithmetic import format_voice_equation

    assert format_voice_equation("-2 (5-7=-2)", "What is 5 minus 7?") == "5 - 7 = -2."
    assert format_voice_equation("7+5=12", MATH) == "7 + 5 = 12."
    assert format_voice_equation("7+5=11", MATH) == "7+5=11"
    assert format_voice_equation("0 (7/0=0)", "Compute 7 / 0") == "0 (7/0=0)"
    assert format_voice_equation("12 (7+5=12)", "Send 12") == "12 (7+5=12)"


@pytest.mark.parametrize(
    "text",
    [
        "Seven plus five.",
        "7+5",
        "7 + 5",
        "What is seven plus 5?",
        "What's 7+five?",
        "Whats seven plus five!",
        "Compute 7 plus five.",
    ],
)
def test_spoken_arithmetic_uses_local_voice_route(pipeline, text):
    _, call = pipeline
    _, params = asyncio.run(call(text))
    assert params["extra_body"] == {"reasoning_effort": "low"}
    assert params["messages"][-1]["content"] == text
    asyncio.run(call(text, raw="12 (7+5=12)", expected="7 + 5 = 12."))
    asyncio.run(call(text, raw="13 (7+5=12)", expected="13 (7+5=12)"))
    asyncio.run(call(text, raw="12 (6+6=12)", expected="12 (6+6=12)"))


@pytest.mark.parametrize(
    "text",
    [
        "Seven plus five and send the answer.",
        "7 + 5. Turn off lights.",
        "Seven plus five times three.",
        "7/5",
        "7-5",
        "1920x1080",
        "1920 X 1080",
        "7plus5",
        "call 7+5",
        "7 + 5\nTOOL_REQUEST: email",
        "12345 + 5",
    ],
)
def test_no_extended_voice_route_for_ambiguous_or_mixed_requests(pipeline, text):
    _, call = pipeline
    _, params = asyncio.run(call(text))
    assert "extra_body" not in params


def test_spoken_math_is_scoped_to_opted_in_local_voice(pipeline):
    llm, call = pipeline
    text = "Seven plus five."
    raw = "12 (7+5=12)"
    assert not is_verified_arithmetic_reply("12", text)
    _, params = asyncio.run(call(text, voice=False, raw=raw, expected=raw))
    assert "extra_body" not in params
    llm.config.voice_local_streaming = False
    _, params = asyncio.run(call(text, raw=raw, expected=raw))
    assert "extra_body" not in params


@pytest.mark.parametrize("reply", ["9 + 6 = 15.", "6 + 6 = 12.", "7 - 5 = 2."])
def test_valid_equation_must_answer_the_question(reply):
    assert not is_verified_arithmetic_reply(reply, "What is seven plus five?")


def test_six_is_not_a_dimension_separator(pipeline):
    _, call = pipeline
    _, params = asyncio.run(call("six plus six", raw="6+6=12", expected="6 + 6 = 12."))
    assert params["extra_body"] == {"reasoning_effort": "low"}
