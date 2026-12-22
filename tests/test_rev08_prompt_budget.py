"""REV-08: the complete assembled prompt fits the request's selected model.

Synthetic users, profiles, facts and models only; no provider is contacted.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from rex.config import ConfigurationError, ContextBudgetConfig, build_app_config
from rex.context.budget import (
    ContextBudgetExceeded,
    ModelContextBudget,
    conservative_token_count,
    resolve_context_window,
    resolve_model_budget,
    tokenizer_counter,
)
from rex.context.builder import ContextBuilder
from rex.user_facts import FactRecord

FACTS = {f"note_{i}": f"household detail {i}" for i in range(40)}
FACTS["favorite_team"] = "Dallas Owls"


class _Turn:
    def __init__(self, speaker: str, text: str) -> None:
        self.speaker = speaker
        self.text = text


def _settings(**budget) -> SimpleNamespace:
    return SimpleNamespace(
        context_budget=ContextBudgetConfig(**budget),
        llm_provider="ollama",
        llm_model="synthetic-local",
        llm_max_tokens=256,
        voice_max_tokens=150,
        default_timezone="UTC",
        default_location=None,
        personality=None,
    )


def _budget(window: int, *, reserve: int = 256, memory_tokens: int = 1500) -> ModelContextBudget:
    return ModelContextBudget(
        provider="ollama",
        model="synthetic-local",
        context_window=window,
        output_reserve=reserve,
        memory_max_records=8,
        memory_max_tokens=memory_tokens,
        window_source="declared",
    )


@pytest.fixture()
def facts(monkeypatch):
    store = {"alice": dict(FACTS), "bob": {"bob_secret": "bob only value"}}
    monkeypatch.setattr(
        "rex.user_facts.recall_records",
        lambda uid: {key: FactRecord(value) for key, value in store.get(uid, {}).items()},
    )
    return store


def _builder(settings=None, history=None, profile=None, monkeypatch=None) -> ContextBuilder:
    builder = ContextBuilder(settings or _settings(), history or [], "alice")
    if profile is not None:
        builder._load_user_profile_context = lambda uid: profile  # type: ignore[method-assign]
    return builder


def _within(package) -> None:
    budget = package.budget
    assert budget is not None
    assert budget.messages_tokens(package.messages) <= budget.input_limit
    assert budget.text_tokens(package.prompt) <= budget.input_limit
    assert package.prompt_tokens <= budget.input_limit


# -- configuration ---------------------------------------------------------


def test_context_budget_config_loads_validates_and_serializes() -> None:
    config = build_app_config(
        {
            "context_budget": {
                "memory_max_records": 6,
                "memory_max_tokens": 900,
                "default_context_window": 8192,
                "model_context_windows": {"Ollama:Llama3": 8192, "openai:*": 128000},
            }
        }
    )
    assert config.context_budget.memory_max_records == 6
    assert config.context_budget.model_context_windows == {
        "ollama:llama3": 8192,
        "openai:*": 128000,
    }
    dumped = config.to_dict()["context_budget"]
    assert json.loads(json.dumps(dumped)) == config.context_budget.model_dump()
    reloaded = build_app_config({"context_budget": dumped})
    assert reloaded.context_budget == config.context_budget


@pytest.mark.parametrize(
    "bad",
    [
        {"memory_max_records": 0},
        {"memory_max_tokens": -1},
        {"default_context_window": 10},
        {"model_context_windows": {"no-colon": 4096}},
        {"model_context_windows": {"ollama:x": True}},
    ],
)
def test_invalid_context_budget_config_fails_closed(bad) -> None:
    with pytest.raises(ConfigurationError):
        build_app_config({"context_budget": bad})


def test_defaults_are_eight_records_and_1500_tokens() -> None:
    config = ContextBudgetConfig()
    assert (config.memory_max_records, config.memory_max_tokens) == (8, 1500)


# -- window and tokenizer resolution ----------------------------------------


def test_window_resolution_prefers_declared_then_known_then_default() -> None:
    settings = _settings(
        model_context_windows={"ollama:big": 32768, "openai:*": 128000},
        default_context_window=4096,
    )
    assert resolve_context_window(settings, "ollama", "big") == (32768, "declared")
    assert resolve_context_window(settings, "openai", "any-model") == (128000, "declared")
    assert resolve_context_window(settings, "ollama", "other") == (2048, "known")
    assert resolve_context_window(settings, "transformers", "sshleifer/tiny-gpt2") == (
        1024,
        "known",
    )
    assert resolve_context_window(settings, "anthropic", "unknown") == (4096, "default")


def test_budget_reserves_the_response_and_uses_voice_reserve() -> None:
    settings = _settings(model_context_windows={"ollama:*": 8192})
    text = resolve_model_budget(settings)
    voice = resolve_model_budget(settings, voice_mode=True)
    assert text.input_limit == 8192 - 256
    assert voice.input_limit == 8192 - 150


def test_assistant_budget_follows_the_request_local_model() -> None:
    from rex.assistant import Assistant

    class _LLM:
        provider = "ollama"
        model_name = "small"

        def __init__(self) -> None:
            self.request = None

        def active_model_name(self) -> str:
            return self.request or self.model_name

    settings = _settings(model_context_windows={"ollama:small": 2048, "ollama:big": 65536})
    assistant = Assistant.__new__(Assistant)
    assistant._settings = settings
    assistant._llm = _LLM()
    assert assistant._model_context_budget().context_window == 2048
    assistant._llm.request = "big"  # routing switched this request's model
    assert assistant._model_context_budget().context_window == 65536


@pytest.mark.parametrize(
    "text",
    [
        "plain english words for counting",
        "emoji 😀🎉🚀 and more 👩‍👩‍👧‍👦",
        "中文和日本語のテキストを数える",
        "def f(x):\n    return {'k': [1, 2, 3]}  # code\n",
        "x7Q!z@9#kP",
    ],
)
def test_conservative_counter_never_undercounts_byte_level_tokens(text) -> None:
    # Byte-level / byte-fallback tokenizers emit at most one token per UTF-8
    # byte of non-ASCII text and at most one per ASCII symbol or digit.
    non_ascii_bytes = sum(len(c.encode("utf-8")) for c in text if ord(c) >= 128)
    symbols = sum(1 for c in text if ord(c) < 128 and not c.isalpha() and not c.isspace())
    assert conservative_token_count(text) >= non_ascii_bytes + symbols
    assert conservative_token_count(text) >= len(text.split())


def test_real_tokenizer_is_used_when_supplied() -> None:
    class _Tok:
        def encode(self, text, add_special_tokens=False):
            return list(text)

    counter = tokenizer_counter(_Tok())
    assert counter is not None and counter("abcd") == 4
    settings = _settings()
    budget = resolve_model_budget(settings, count_tokens=counter)
    assert budget.tokenizer == "model" and budget.count_tokens("xyz") == 3
    assert tokenizer_counter(object()) is None


# -- assembly ----------------------------------------------------------------


def test_complete_prompt_fits_in_chat_and_text_forms(facts) -> None:
    history = [_Turn("user", "earlier question " * 20), _Turn("assistant", "earlier answer " * 20)]
    builder = _builder(history=history)
    package = builder.build(
        "Which favorite team do I follow?", active_user_id="alice", model_budget=_budget(1400)
    )
    _within(package)
    assert any('{"favorite_team": "Dallas Owls"}' in m["content"] for m in package.messages)


def test_oversized_profile_is_bounded_not_injected_whole(facts, monkeypatch) -> None:
    monkeypatch.setattr(
        "rex.memory_utils.load_memory_profile",
        lambda uid: {
            "name": "N" * 10_000,
            "preferences": {"tone": "T" * 5000, "topics": ["x" * 999]},
        },
    )
    package = _builder().build("hello", active_user_id="alice", model_budget=_budget(4096))
    profile = next(
        m["content"] for m in package.messages if m["content"].startswith("[Active user")
    )
    assert len(profile) < 300
    _within(package)


def test_oversized_history_drops_oldest_first(facts) -> None:
    history = [_Turn("user", f"turn {i} " + "padding " * 120) for i in range(4)]
    # Ranked memories include provenance and take priority over history. Limit
    # their share of this fixture's window so it can hold exactly one turn.
    package = _builder(history=history).build(
        "current question", active_user_id="alice", model_budget=_budget(1500, memory_tokens=150)
    )
    _within(package)
    assert "[Saved memory" in package.prompt
    kept = [m["content"] for m in package.messages if m["content"].startswith("turn ")]
    assert kept == [history[-1].text]
    assert package.omitted["history"] == 3
    assert "current question" in package.messages[-1]["content"]


def test_oversized_history_keeps_ranked_memory_and_current_request(facts) -> None:
    history = [_Turn("user", "padding " * 120) for _ in range(4)]
    package = _builder(history=history).build(
        "current question", active_user_id="alice", model_budget=_budget(1500)
    )
    _within(package)
    assert "[Saved memory" in package.prompt
    assert package.messages[-1]["content"] == "current question"
    assert package.omitted["history"] == len(history)


def test_memory_respects_record_and_token_caps_after_reservation(facts) -> None:
    package = _builder().build(
        "Which favorite team do I follow?",
        active_user_id="alice",
        model_budget=_budget(100_000, memory_tokens=1500),
    )
    rendered = next(m["content"] for m in package.messages if "[Saved memory" in m["content"])
    assert 1 <= rendered.count("Legacy entry (source and date unrecorded):") <= 8
    assert conservative_token_count(rendered) <= 1500


def test_mandatory_content_too_large_raises_actionable_error(facts) -> None:
    builder = _builder()
    with pytest.raises(ContextBudgetExceeded) as excinfo:
        builder.build("word " * 3000, active_user_id="alice", model_budget=_budget(2048))
    message = str(excinfo.value)
    assert "too large for the selected model" in message
    assert "word" not in message  # no request content echoed back
    with pytest.raises(ContextBudgetExceeded):
        builder.build(
            "summarize",
            active_user_id="alice",
            tool_context="TOOL RESULT: " + "data " * 4000,
            model_budget=_budget(2048),
        )


def test_small_window_fallback_drops_optional_context_but_keeps_request(facts) -> None:
    history = [_Turn("user", "old " * 50)]
    budget = _budget(1100, reserve=100)
    package = _builder(history=history).build(
        "Which favorite team do I follow?", active_user_id="alice", model_budget=budget
    )
    _within(package)
    assert package.messages[-1]["content"] == "Which favorite team do I follow?"
    assert package.messages[0]["role"] == "system"


def test_no_cross_user_memory_in_bounded_context(facts) -> None:
    builder = ContextBuilder(_settings(), [], None)
    alice = builder.build("bob secret?", active_user_id="alice", model_budget=_budget(8192))
    bob = builder.build("bob secret?", active_user_id="bob", model_budget=_budget(8192))
    assert "bob only value" not in alice.prompt
    assert "bob only value" in bob.prompt
    assert "favorite_team" not in bob.prompt


def test_default_build_resolves_budget_from_settings(facts) -> None:
    settings = _settings(model_context_windows={"ollama:synthetic-local": 6000})
    package = ContextBuilder(settings, [], "alice").build("hi", active_user_id="alice")
    assert package.budget is not None
    assert package.budget.context_window == 6000
    _within(package)
