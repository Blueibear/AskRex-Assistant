"""IR-04: the prompt budget cannot be bypassed with uncounted content.

The review reproduced that 50,000 spaces or 8,000 tabs between two letters
were preserved in the assembled prompt but estimated at three tokens, so the
input limit never triggered. These tests use the real ContextBuilder and
budget code with synthetic settings. No provider or real tokenizer is
contacted: none is installed in this environment, so the model-tokenizer path
is exercised with a stand-in object and labelled as such.
"""

from __future__ import annotations

import random
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from rex.config import ContextBudgetConfig
from rex.context.budget import (
    MESSAGE_OVERHEAD_TOKENS,
    REQUEST_OVERHEAD_TOKENS,
    ContextBudgetExceeded,
    ModelContextBudget,
    conservative_token_count,
    resolve_model_budget,
    tokenizer_counter,
    tool_schema_tokens,
)
from rex.context.builder import ContextBuilder


def _settings(window: int = 2048) -> SimpleNamespace:
    return SimpleNamespace(
        context_budget=ContextBudgetConfig(
            model_context_windows={"ollama:synthetic-local": window}
        ),
        llm_provider="ollama",
        llm_model="synthetic-local",
        llm_max_tokens=256,
        voice_max_tokens=150,
        default_timezone="UTC",
        default_location=None,
        personality=None,
    )


def _builder(window: int = 2048) -> ContextBuilder:
    return ContextBuilder(_settings(window), [], "alice")


@pytest.fixture(autouse=True)
def _no_facts(monkeypatch):
    monkeypatch.setattr("rex.user_facts.recall_records", lambda uid: {})


# -- the reproduced bypass ----------------------------------------------------


@pytest.mark.parametrize(
    ("query", "minimum"),
    [
        ("x" + " " * 50_000 + "y", 50_000),
        ("x" + "\t" * 8_000 + "y", 8_000),
        ("x" + "\r\n" * 3_000 + "y", 6_000),
        ("x" + "　" * 2_000 + "y", 6_000),  # ideographic space: 3 UTF-8 bytes each
    ],
)
def test_whitespace_runs_are_counted(query: str, minimum: int) -> None:
    assert conservative_token_count(query) >= minimum


@pytest.mark.parametrize("filler", [" " * 50_000, "\t" * 8_000, "\n" * 8_000, " \t" * 4_000])
def test_large_whitespace_query_is_refused_by_the_real_builder(filler: str) -> None:
    with pytest.raises(ContextBudgetExceeded) as raised:
        _builder().build("x" + filler + "y", active_user_id="alice")
    assert raised.value.limit_tokens == 2048 - 256
    assert raised.value.required_tokens > raised.value.limit_tokens


def test_ordinary_prose_spacing_is_not_heavily_overcounted() -> None:
    sentence = "the quick brown fox jumps over the lazy dog"
    # Nine words; lone spaces fold into words, so the estimate stays near a
    # real tokenizer's count instead of doubling.
    assert conservative_token_count(sentence) <= 20
    assert conservative_token_count(sentence) >= 9


def test_normal_message_still_fits() -> None:
    package = _builder().build("What is on my calendar tomorrow afternoon?", active_user_id="alice")
    assert package.prompt_tokens <= package.budget.input_limit
    assert "calendar" in package.messages[-1]["content"]


def test_content_is_never_silently_removed_to_fit() -> None:
    query = "keep every word " + "  " * 300 + "end"
    package = _builder(window=8192).build(query, active_user_id="alice")
    assert (
        package.messages[-1]["content"].endswith(query) or query in package.messages[-1]["content"]
    )


# -- unusual ASCII and Unicode -------------------------------------------------


def test_long_unusual_letter_runs_count_about_one_token_per_letter() -> None:
    blob = "zqxjvkwp" * 250  # 2,000 letters with no word structure
    assert conservative_token_count(blob) >= 2_000 - 24


def test_symbols_digits_and_unicode_stay_conservative() -> None:
    assert conservative_token_count("1234567890" * 10) >= 100
    assert conservative_token_count("{}[]<>|~^" * 20) >= 180
    assert conservative_token_count("\U0001f600" * 50) >= 200  # 4 UTF-8 bytes each
    assert conservative_token_count("é" * 100) >= 200


def test_estimate_never_decreases_when_input_grows() -> None:
    rng = random.Random(4)
    alphabet = "ab \t\n.,1é　"
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        extra = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 10)))
        assert conservative_token_count(text + extra) >= conservative_token_count(text) - 1


def test_whitespace_is_bounded_like_a_byte_level_tokenizer() -> None:
    # A byte-level tokenizer emits at most one token per byte; every whitespace
    # byte except a lone space between words is now counted at least once.
    rng = random.Random(9)
    for _ in range(200):
        words = [rng.choice(["a", "bb", "ccc", "7"]) for _ in range(rng.randint(1, 8))]
        gaps = [rng.choice([" ", "  ", "\t", " \t ", "\n", "   "]) for _ in range(len(words) - 1)]
        text = words[0] + "".join(gap + word for gap, word in zip(gaps, words[1:], strict=True))
        counted_whitespace = sum(len(gap) for gap in gaps if gap != " ")
        assert conservative_token_count(text) >= counted_whitespace


# -- framing, tool schemas and attachment-derived content ------------------------


def test_role_framing_is_counted() -> None:
    budget = resolve_model_budget(_settings())
    messages = [{"role": "system", "content": "a"}, {"role": "user", "content": "b"}]
    assert budget.messages_tokens(messages) >= REQUEST_OVERHEAD_TOKENS + 2 * (
        MESSAGE_OVERHEAD_TOKENS + 2
    )


def test_native_tool_schemas_are_reserved_as_fixed_overhead() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{index}",
                "description": "Synthetic tool description " * 10,
                "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
            },
        }
        for index in range(20)
    ]
    without = resolve_model_budget(_settings())
    with_tools = resolve_model_budget(_settings(), tool_schemas=tools)
    expected = tool_schema_tokens(tools, conservative_token_count)
    assert with_tools.fixed_overhead_tokens == expected > 20 * MESSAGE_OVERHEAD_TOKENS
    messages = [{"role": "user", "content": "hi"}]
    assert with_tools.messages_tokens(messages) == without.messages_tokens(messages) + expected
    assert with_tools.text_tokens("hi") == without.text_tokens("hi") + expected


def test_tool_schemas_can_make_a_small_model_refuse_honestly() -> None:
    tools = [{"type": "function", "function": {"name": "x", "description": "d " * 2_000}}]
    budget = resolve_model_budget(_settings(window=2048), tool_schemas=tools)
    with pytest.raises(ContextBudgetExceeded):
        _builder().build("hello", active_user_id="alice", model_budget=budget)


def test_attachment_derived_tool_context_whitespace_is_counted() -> None:
    padded_extract = "Extracted text:" + " " * 20_000 + "end of document"
    with pytest.raises(ContextBudgetExceeded):
        _builder().build("Summarize this file", active_user_id="alice", tool_context=padded_extract)


def test_small_window_and_model_change_rebudget() -> None:
    small = resolve_model_budget(_settings(window=1024))
    large = resolve_model_budget(_settings(window=32_768))
    query = "x" + " " * 1_500 + "y"
    with pytest.raises(ContextBudgetExceeded):
        _builder().build(query, active_user_id="alice", model_budget=small)
    package = _builder().build(query, active_user_id="alice", model_budget=large)
    assert package.prompt_tokens <= large.input_limit


# -- real tokenizer plumbing (stand-in tokenizer, not a measured model) ---------


class _StandInTokenizer:
    """One token per UTF-8 byte; stands in for a loaded byte-level tokenizer."""

    model_max_length: int

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        return list(text.encode("utf-8"))


class _BrokenTokenizer:
    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        raise RuntimeError("tokenizer failed")


def test_loaded_tokenizer_is_used_when_available() -> None:
    counter = tokenizer_counter(_StandInTokenizer())
    budget = resolve_model_budget(
        _settings(), count_tokens=counter, tokenizer_name="model:stand-in"
    )
    assert budget.tokenizer == "model:stand-in"
    assert budget.count_tokens("x" + " " * 100 + "y") == 102


def test_tokenizer_failure_falls_back_to_the_estimate_not_zero() -> None:
    counter = tokenizer_counter(_BrokenTokenizer())
    assert counter is not None
    assert counter("x" + "\t" * 500 + "y") == conservative_token_count("x" + "\t" * 500 + "y")


def test_assistant_budget_uses_loaded_tokenizer_and_tool_schemas() -> None:
    from rex.assistant import Assistant

    tools = [{"type": "function", "function": {"name": "lookup", "description": "d"}}]
    llm = SimpleNamespace(
        provider="ollama",
        active_model_name=lambda: "synthetic-local",
        loaded_tokenizer_for_request=lambda: _StandInTokenizer(),
        request_tool_schemas=lambda: tools,
    )
    assistant = Assistant.__new__(Assistant)
    assistant._llm = llm
    assistant._settings = _settings()
    budget = assistant._model_context_budget()
    assert budget.tokenizer == "model:synthetic-local"
    assert budget.count_tokens("abc") == 3
    assert budget.fixed_overhead_tokens == tool_schema_tokens(tools, budget.count_tokens)


def test_unloaded_model_never_triggers_a_load_for_budgeting() -> None:
    from rex.llm_client import LanguageModel

    model = LanguageModel.__new__(LanguageModel)
    model.model_name = "remote-model"
    model.strategy = SimpleNamespace()  # no loaded_tokenizer: e.g. a remote API
    model._strategy_cache = {}
    model._tools = []
    assert model.loaded_tokenizer_for_request() is None
    assert model.request_tool_schemas() == []


@pytest.mark.parametrize(
    ("tokenizer_window", "model_window", "declared_window", "expected"),
    [(768, 1024, 2048, 768), (10**30, 768, 2048, 768), (768, 1024, 512, 512)],
)
def test_prompt_budget_respects_the_selected_resident_model_window(
    tokenizer_window, model_window, declared_window, expected
) -> None:
    from rex.assistant import Assistant
    from rex.llm_client import LanguageModel, TransformersStrategy, _TransformersRuntime

    tokenizer = _StandInTokenizer()
    tokenizer.model_max_length = tokenizer_window
    runtime = _TransformersRuntime(
        torch=None,
        pipeline=SimpleNamespace(
            model=SimpleNamespace(config=SimpleNamespace(max_position_embeddings=model_window))
        ),
        tokenizer=tokenizer,
    )
    lookups = []

    def peek(key):
        lookups.append(key)
        if len(lookups) == 1:
            return runtime
        replacement = _StandInTokenizer()
        replacement.model_max_length = 257
        return _TransformersRuntime(torch=None, pipeline=None, tokenizer=replacement)

    strategy = TransformersStrategy.__new__(TransformersStrategy)
    strategy._warm_component_name = "resident-tiny"
    strategy._warm_manager = SimpleNamespace(peek=peek)
    model = LanguageModel.__new__(LanguageModel)
    model.provider = "transformers"
    model.model_name = "large"
    model._strategy_cache = {"tiny": strategy}
    model._request_model = ContextVar("synthetic-request-model", default=None)
    assistant = Assistant.__new__(Assistant)
    assistant._llm = model
    assistant._settings = _settings()
    assistant._settings.context_budget = ContextBudgetConfig(
        model_context_windows={"transformers:tiny": declared_window, "transformers:large": 2048}
    )

    token = model.set_request_model("tiny")
    try:
        budget = assistant._model_context_budget()
    finally:
        model.reset_request_model(token)
    assert budget.context_window == expected
    assert budget.window_source == ("resident" if expected < declared_window else "declared")
    assert budget.input_limit == expected - 256
    assert budget.count_tokens("abc") == 3
    with pytest.raises(ContextBudgetExceeded):
        _builder().build("x" * 600, active_user_id="alice", model_budget=budget)
    assert lookups == ["resident-tiny"]
    assert assistant._model_context_budget().context_window == 2048
    assert lookups == ["resident-tiny"]


def test_request_tool_schemas_follow_the_strategy() -> None:
    from rex.llm_client import LanguageModel

    tools = [{"type": "function", "function": {"name": "t"}}]
    model = LanguageModel.__new__(LanguageModel)
    model.model_name = "m"
    model._tools = tools
    model._strategy_cache = {"m": SimpleNamespace(tools=tools)}
    assert model.request_tool_schemas() == tools
    model._strategy_cache = {"m": SimpleNamespace()}  # strategy that never sends tools
    assert model.request_tool_schemas() == []


def test_budget_rejects_negative_fixed_overhead() -> None:
    with pytest.raises(ValueError):
        ModelContextBudget(
            provider="p",
            model="m",
            context_window=10,
            output_reserve=1,
            memory_max_records=1,
            memory_max_tokens=1,
            window_source="declared",
            fixed_overhead_tokens=-1,
        )
