"""Request-local prompt budget for the selected model (REV-08).

``ContextBuilder`` must bound the complete assembled prompt, not just the
memory block.  This module resolves one immutable :class:`ModelContextBudget`
per build from the request's actual provider and model (the request-local
model chosen by routing), the declared ``context_budget`` configuration, and
the response reserve (``llm_max_tokens``, or ``voice_max_tokens`` for voice).

Window resolution order: a declared ``provider:model`` window, a declared
``provider:*`` window, the small built-in table below, then the configured
conservative ``default_context_window``.  The built-in table only lists
windows that are fixed by the model itself; local servers such as Ollama
default to a small runtime context unless configured, so they resolve to a
small window unless declared.

Token counting uses an injected model tokenizer when one is available.
Otherwise :func:`conservative_token_count` is used: it counts every non-ASCII
byte, every ASCII digit and symbol as one token, and letter runs at one token
per three letters, then adds ten percent.  Byte-level and byte-fallback
tokenizers never emit more than one token per UTF-8 byte, so emoji, CJK and
other non-ASCII text cannot be undercounted; ASCII prose is overcounted.  It
is a tested conservative heuristic, not a proof for every tokenizer, which is
why a real tokenizer is preferred when available.

IR-04: whitespace is counted too.  Every whitespace character is one token
except a single ASCII space between two non-space characters, which byte-level
BPE and SentencePiece tokenizers fold into the following word.  Long letter
runs (more than 24 letters, such as random or encoded text) count one token
per letter beyond the first 24.  The estimate therefore grows with every
character of input and cannot accept unlimited uncounted content.  Native tool
schemas sent with the request are counted as fixed request overhead.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

# Chat serialization adds role tags and separators to each message.
MESSAGE_OVERHEAD_TOKENS = 8
# Fixed provider request framing (BOS/EOS, assistant priming).
REQUEST_OVERHEAD_TOKENS = 16
_SAFETY_FACTOR = 1.10
_DEFAULT_OUTPUT_RESERVE = 256

# Windows fixed by the model architecture or vendor documentation.
_KNOWN_WINDOWS: dict[str, int] = {
    "transformers:sshleifer/tiny-gpt2": 1024,
    "transformers:gpt2": 1024,
    "transformers:distilgpt2": 1024,
    # Ollama serves a small default num_ctx unless the operator raises it.
    "ollama:*": 2048,
}


# Letter runs up to this length are ordinary words (about three letters per
# token); letters beyond it are counted one token each.
_ORDINARY_WORD_LETTERS = 24
_ESTIMATE_DISCOUNTS = re.compile(r"[A-Za-z]+|(?<=\S) (?=\S)")


def format_model_messages(messages: Sequence[dict[str, Any]]) -> str:
    """Render the plain-text message format sent to local generation."""
    return "\n".join(
        f"{message.get('role', 'user').capitalize()}: {message.get('content', '').strip()}"
        for message in messages
        if isinstance(message, dict)
    ).strip()


def _letter_run_tokens(letters: int) -> int:
    if letters <= _ORDINARY_WORD_LETTERS:
        return math.ceil(letters / 3)
    return math.ceil(_ORDINARY_WORD_LETTERS / 3) + (letters - _ORDINARY_WORD_LETTERS)


def conservative_token_units(text: str) -> int:
    """Count the conservative estimate before applying the safety margin."""
    # Start at one token per byte and deduct only ASCII letter-run savings
    # and single interior ASCII spaces between non-whitespace characters.
    total = len(text.encode("utf-8"))
    for match in _ESTIMATE_DISCOUNTS.finditer(text):
        start, end = match.span()
        bytes_count = end - start
        total -= 1 if text[start] == " " else bytes_count - _letter_run_tokens(bytes_count)
    return max(total, len(text.split()))


def conservative_tokens_from_units(units: int) -> int:
    """Apply the safety margin once to the complete estimate."""
    return math.ceil(units * _SAFETY_FACTOR)


def conservative_token_count(text: str) -> int:
    """Conservative token estimate for when no model tokenizer is available."""
    return conservative_tokens_from_units(conservative_token_units(text))


class ContextBudgetExceeded(ValueError):
    """The mandatory prompt cannot fit the selected model; nothing was truncated."""

    def __init__(self, *, required_tokens: int, limit_tokens: int, model: str) -> None:
        self.required_tokens = required_tokens
        self.limit_tokens = limit_tokens
        self.model = model
        super().__init__(
            "This request is too large for the selected model "
            f"(about {required_tokens} tokens needed, {limit_tokens} available). "
            "Shorten the message or attached content, or choose a model with a "
            "larger context window."
        )


@dataclass(frozen=True, slots=True)
class ModelContextBudget:
    """Immutable per-request token limits for one selected provider/model."""

    provider: str
    model: str
    context_window: int
    output_reserve: int
    memory_max_records: int
    memory_max_tokens: int
    window_source: str
    count_tokens: Callable[[str], int] = conservative_token_count
    tokenizer: str = "conservative"
    # Tokens sent with every request outside the messages (native tool schemas).
    fixed_overhead_tokens: int = 0
    tokenizer_instance: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name in (
            "context_window",
            "output_reserve",
            "memory_max_records",
            "memory_max_tokens",
            "fixed_overhead_tokens",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.context_window <= 0:
            raise ValueError("context_window must be positive")

    @property
    def input_limit(self) -> int:
        """Tokens available to the prompt after reserving the response."""
        return max(0, self.context_window - self.output_reserve)

    def messages_tokens(self, messages: list[dict[str, Any]]) -> int:
        estimated = REQUEST_OVERHEAD_TOKENS + sum(
            self.count_tokens(str(message.get("role", "")))
            + self.count_tokens(str(message.get("content", "")))
            + MESSAGE_OVERHEAD_TOKENS
            for message in messages
        )
        if self.provider == "transformers" and self.tokenizer_instance is not None:
            estimated = max(
                estimated, self._transformers_input_tokens(format_model_messages(messages))
            )
        return self.fixed_overhead_tokens + estimated

    def text_tokens(self, prompt: str) -> int:
        estimated = REQUEST_OVERHEAD_TOKENS + self.count_tokens(prompt)
        if self.provider == "transformers" and self.tokenizer_instance is not None:
            estimated = max(estimated, self._transformers_input_tokens(prompt))
        return self.fixed_overhead_tokens + estimated

    def _transformers_input_tokens(self, prompt: str) -> int:
        try:
            return len(self.tokenizer_instance.encode(prompt, add_special_tokens=True))
        except Exception:  # noqa: BLE001 - callers keep the existing estimate
            return 0


def _positive(value: object, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return default


def _settings_attr(settings: Any, name: str) -> Any:
    try:
        return getattr(settings, name, None)
    except Exception:  # noqa: BLE001 - deprecated accessors may warn or fail
        return None


def _budget_config(settings: Any) -> Any:
    config = _settings_attr(settings, "context_budget")
    if config is None:
        from rex.config import ContextBudgetConfig  # noqa: PLC0415

        return ContextBudgetConfig()
    return config


def resolve_context_window(settings: Any, provider: str, model: str) -> tuple[int, str]:
    """Return ``(window, source)`` for the selected provider/model."""
    config = _budget_config(settings)
    declared: dict[str, int] = dict(getattr(config, "model_context_windows", {}) or {})
    provider_key = provider.strip().lower()
    model_key = model.strip().lower()
    exact = f"{provider_key}:{model_key}"
    if exact in declared:
        return declared[exact], "declared"
    if f"{provider_key}:*" in declared:
        return declared[f"{provider_key}:*"], "declared"
    if exact in _KNOWN_WINDOWS:
        return _KNOWN_WINDOWS[exact], "known"
    if f"{provider_key}:*" in _KNOWN_WINDOWS:
        return _KNOWN_WINDOWS[f"{provider_key}:*"], "known"
    return _positive(getattr(config, "default_context_window", None), 4096), "default"


def resolve_model_budget(
    settings: Any,
    *,
    provider: str | None = None,
    model: str | None = None,
    voice_mode: bool = False,
    count_tokens: Callable[[str], int] | None = None,
    tokenizer_name: str | None = None,
    tokenizer_instance: Any = None,
    tool_schemas: Sequence[Any] | None = None,
    resident_context_window: int | None = None,
) -> ModelContextBudget:
    """Resolve the immutable budget for this request's selected model.

    ``tool_schemas`` are the native tool definitions the provider call will
    carry; their serialized size is reserved as fixed request overhead.
    A known resident limit can further narrow the configured window.
    """
    llm_group = _settings_attr(settings, "llm")
    configured_provider = getattr(llm_group, "llm_provider", None) if llm_group else None
    if configured_provider is None:
        configured_provider = _settings_attr(settings, "llm_provider")
    provider_name = str(provider or configured_provider or "unknown")
    model_name = str(model or _settings_attr(settings, "llm_model") or "unknown")
    window, source = resolve_context_window(settings, provider_name, model_name)
    if type(resident_context_window) is int and 0 < resident_context_window < window:
        window, source = resident_context_window, "resident"
    reserve_field = "voice_max_tokens" if voice_mode else "llm_max_tokens"
    reserve = _positive(_settings_attr(settings, reserve_field), _DEFAULT_OUTPUT_RESERVE)
    config = _budget_config(settings)
    counter = count_tokens or conservative_token_count
    return ModelContextBudget(
        provider=provider_name.strip().lower(),
        model=model_name.strip(),
        context_window=window,
        output_reserve=min(reserve, window),
        memory_max_records=_positive(getattr(config, "memory_max_records", None), 8),
        memory_max_tokens=_positive(getattr(config, "memory_max_tokens", None), 1500),
        window_source=source,
        count_tokens=counter,
        tokenizer=tokenizer_name or ("model" if count_tokens else "conservative"),
        fixed_overhead_tokens=tool_schema_tokens(tool_schemas, counter),
        tokenizer_instance=tokenizer_instance if count_tokens is not None else None,
    )


def tool_schema_tokens(tool_schemas: Sequence[Any] | None, count: Callable[[str], int]) -> int:
    """Tokens for native tool definitions sent alongside the messages."""
    if not tool_schemas:
        return 0
    try:
        serialized = json.dumps(list(tool_schemas), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        serialized = repr(list(tool_schemas))
    return count(serialized) + MESSAGE_OVERHEAD_TOKENS * len(tool_schemas)


def tokenizer_counter(tokenizer: Any) -> Callable[[str], int] | None:
    """Wrap an already-loaded Hugging Face style tokenizer, if usable.

    If the tokenizer fails on some input, that input is counted with the
    conservative estimate rather than raising or being treated as empty.
    """
    encode = getattr(tokenizer, "encode", None)
    if not callable(encode):
        return None

    def count(text: str) -> int:
        if not text:
            return 0
        try:
            tokens: Any = encode(text, add_special_tokens=False)
            return len(tokens)
        except Exception:  # noqa: BLE001 - a tokenizer failure must not lose content
            return conservative_token_count(text)

    return count


__all__ = [
    "MESSAGE_OVERHEAD_TOKENS",
    "REQUEST_OVERHEAD_TOKENS",
    "ContextBudgetExceeded",
    "ModelContextBudget",
    "conservative_token_count",
    "conservative_token_units",
    "conservative_tokens_from_units",
    "resolve_context_window",
    "resolve_model_budget",
    "tokenizer_counter",
    "tool_schema_tokens",
]
