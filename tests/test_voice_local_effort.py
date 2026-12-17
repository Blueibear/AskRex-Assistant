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
            config, provider=llm.provider, model=llm.active_model_name(), voice_mode=voice
        ),
    )
    monkeypatch.setattr(
        builder, "_build_private_artifacts", lambda _: PrivateContextArtifacts(None, None, None)
    )
    handler = SimpleNamespace(process=AsyncMock(return_value=ANSWER))
    dispatcher = ActionDispatcher(context_builder=builder, llm=llm, result_handler=handler)

    async def call(text=MATH, voice=True):
        ctx = builder.build(text, voice_mode=voice)
        result = await dispatcher.dispatch(
            SimpleNamespace(intent_type="unknown"), ctx, text, voice_mode=voice, user_id="test"
        )
        assert result.model_generated
        assert handler.process.await_args.args[:2] == (text, ANSWER)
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
    assert "extra_body" not in params
