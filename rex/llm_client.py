"""Language model client with pluggable backends (Transformers, OpenAI, Echo)."""

from __future__ import annotations

import contextvars
import json
import re
import sys
import threading
import types as _types
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from rex.agents.invocation import current_agent_invocation
from rex.assistant_errors import ConfigurationError
from rex.config import OPENROUTER_DEFAULT_BASE_URL, AppConfig, load_config
from rex.context.budget import (
    ContextBudgetExceeded,
    ModelContextBudget,
    format_model_messages,
    tokenizer_counter,
)
from rex.logging_utils import get_logger
from rex.model_router import ModelRouter
from rex.ollama_local import is_ollama_cloud_model, local_ollama_url, require_ollama_cloud_disabled
from rex.retry import RetryConfig, with_retry

if TYPE_CHECKING:
    from rex.context.builder import ContextPackage

logger = get_logger(__name__)
_ContextRefresh = Callable[[ModelContextBudget | None], "ContextPackage"]
_context_refresh: contextvars.ContextVar[_ContextRefresh | None] = contextvars.ContextVar(
    "model_context_refresh", default=None
)


@contextmanager
def model_context_refresh(refresh: _ContextRefresh) -> Iterator[None]:
    """Bind the current turn's private prompt refresh through local generation."""
    token = _context_refresh.set(refresh)
    try:
        yield
    finally:
        _context_refresh.reset(token)


def _module_available(name: str) -> bool:
    if name in sys.modules:
        return True
    return find_spec(name) is not None


TORCH_AVAILABLE = _module_available("torch")
TRANSFORMERS_AVAILABLE = _module_available("transformers")
OPENAI_AVAILABLE = _module_available("openai")
OLLAMA_AVAILABLE = _module_available("ollama")
ANTHROPIC_AVAILABLE = _module_available("anthropic")


def local_voice_target(provider: str, model: str, base_url: str | None) -> bool:
    """Recognize only the explicit local GPT-OSS endpoint for the voice profile."""
    if provider != "openai" or model.lower() not in {
        "gpt-oss-20b",
        "openai/gpt-oss-20b",
        "gpt-oss-20b-mxfp4.gguf",
    }:
        return False
    match = re.fullmatch(
        r"https?://(?:127\.0\.0\.1|\[::1\]|localhost)(?::([1-9][0-9]{0,4}))?/v1/?",
        base_url or "",
        re.ASCII | re.IGNORECASE,
    )
    return match is not None and int(match[1] or "1") <= 65535


@dataclass
class GenerationConfig:
    max_new_tokens: int
    temperature: float
    top_p: float
    top_k: int
    seed: int


class LLMStrategy(Protocol):
    """Required generation interface. LanguageModel probes for streaming separately."""

    name: str

    def generate(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> str: ...


class EchoStrategy:
    name = "echo"

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name

    def generate(
        self,
        prompt: str,
        _config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> str:
        text = prompt.strip()
        if not text and messages:
            text = "\n".join(m.get("content", "").strip() for m in messages).strip()
        return f"[{self.model_name}] {text or '(silence)'}"

    def stream(
        self,
        prompt: str,
        _config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> Iterator[str]:
        text = prompt.strip()
        if not text and messages:
            text = "\n".join(m.get("content", "").strip() for m in messages).strip()

        words = (text or "(silence)").split()
        for index, word in enumerate(words):
            suffix = " " if index < len(words) - 1 else ""
            yield f"{word}{suffix}"


class OfflineTransformersStrategy:
    name = "offline-transformers"

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name

    def generate(
        self,
        prompt: str,
        _config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> str:
        text = prompt.strip()
        if not text and messages:
            text = "\n".join(m.get("content", "").strip() for m in messages).strip()
        return f"(offline) {text or ''}".strip() or "(offline)"

    def stream(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> Iterator[str]:
        yield self.generate(prompt, config, messages=messages)


@dataclass(frozen=True)
class _TransformersRuntime:
    torch: Any
    pipeline: Any
    tokenizer: Any


def _transformers_context_window(runtime: _TransformersRuntime) -> int | None:
    model_config = getattr(getattr(runtime.pipeline, "model", None), "config", None)
    declared = (
        getattr(runtime.tokenizer, "model_max_length", None),
        getattr(model_config, "max_position_embeddings", None),
    )
    # Hugging Face uses very large values for an unknown tokenizer limit.
    return min(
        (value for value in declared if type(value) is int and 0 < value < 10**9), default=None
    )


class TransformersStrategy:
    name = "transformers"

    def __init__(self, model_name: str, *, local_files_only: bool = False) -> None:
        if not (TORCH_AVAILABLE and TRANSFORMERS_AVAILABLE):
            raise ConfigurationError("Transformers backend requires `torch` and `transformers`.")
        try:
            torch = import_module("torch")
            transformers = import_module("transformers")
        except ImportError as exc:
            raise ConfigurationError(
                "Transformers backend requires `torch` and `transformers`."
            ) from exc

        from rex.runtime.warm import (
            WarmComponentSpec,
            default_idle_timeout,
            get_global_warm_runtime,
            warm_component_key,
        )

        device = 0 if torch.cuda.is_available() else -1
        manager = get_global_warm_runtime()
        component_name = (
            warm_component_key("llm", model_name, device, "offline")
            if local_files_only
            else warm_component_key("llm", model_name, device)
        )

        def _load() -> _TransformersRuntime:
            options = (
                {"local_files_only": True, "trust_remote_code": False} if local_files_only else {}
            )
            model_options = {**options, "use_safetensors": True} if local_files_only else options
            try:
                tokenizer = transformers.AutoTokenizer.from_pretrained(model_name, **options)
                model = transformers.AutoModelForCausalLM.from_pretrained(
                    model_name, **model_options
                )
            except (OSError, ValueError):
                if not local_files_only:
                    raise
                raise ConfigurationError(
                    "Could not load the local Transformers model. Check that its tokenizer and "
                    "safetensors weights are installed and readable."
                ) from None
            pipeline = transformers.pipeline(
                "text-generation",
                model=model,
                tokenizer=tokenizer,
                device=device,
            )
            if tokenizer.pad_token_id is None:
                tokenizer.pad_token_id = tokenizer.eos_token_id
            return _TransformersRuntime(torch=torch, pipeline=pipeline, tokenizer=tokenizer)

        manager.register_if_absent(
            WarmComponentSpec(
                name=component_name,
                loader=_load,
                estimated_cost_mb=2048.0,
                idle_timeout_s=default_idle_timeout(),
            )
        )
        manager.warm(component_name)
        self._warm_manager = manager
        self._warm_component_name = component_name
        self._model_name = model_name

    def _runtime(self) -> _TransformersRuntime:
        return cast(_TransformersRuntime, self._warm_manager.get(self._warm_component_name))

    @property
    def _torch(self) -> Any:
        return self._runtime().torch

    @property
    def pipeline(self) -> Any:
        return self._runtime().pipeline

    @property
    def tokenizer(self) -> Any:
        return self._runtime().tokenizer

    def loaded_tokenizer(self) -> Any | None:
        """The tokenizer if the model is already resident; never loads it (IR-04)."""
        return self.loaded_context_metadata()[0]

    def loaded_context_window(self) -> int | None:
        """Report finite context metadata without acquiring or loading the model."""
        return self.loaded_context_metadata()[1]

    def loaded_context_metadata(self) -> tuple[Any | None, int | None]:
        """Observe the tokenizer and its window from one resident runtime."""
        runtime = self._warm_manager.peek(self._warm_component_name)
        if not isinstance(runtime, _TransformersRuntime):
            return None, None
        return runtime.tokenizer, _transformers_context_window(runtime)

    def resident_state(self) -> Literal["cold", "busy", "ready"]:
        return self._warm_manager.resident_state(self._warm_component_name)

    def generate(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        refresh_prompt: Callable[[], str] | None = None,
        prepare_context: Callable[[Any, int | None], tuple[int | None, int]] | None = None,
        **kwargs: Any,
    ) -> str:
        agent = current_agent_invocation()
        if agent is None:
            lease = self._warm_manager.acquire(self._warm_component_name)
        else:
            # Agent context is bound to its own admitted memory and live authority.
            refresh_prompt = None
            prepare_context = None
            agent.require_model(self.name, self._model_name)
            resident = self._warm_manager.try_acquire_resident(self._warm_component_name)
            if resident is None:
                raise PermissionError("the agent's local model is cold or busy")
            lease = resident
        with lease as value:
            runtime = cast(_TransformersRuntime, value)
            if agent is not None:
                agent.check_model_input(prompt)
            window = _transformers_context_window(runtime)
            if window is None and agent is not None:
                raise PermissionError("agent model context window is unavailable")
            reserve = 1
            if prepare_context is not None:
                window, output_reserve = prepare_context(runtime.tokenizer, window)
                reserve = max(1, output_reserve)
            if refresh_prompt is not None:
                prompt = refresh_prompt()
            while True:
                max_new_tokens = config.max_new_tokens
                if window is not None:
                    input_tokens = len(runtime.tokenizer.encode(prompt, add_special_tokens=True))
                    refreshed = refresh_prompt() if refresh_prompt is not None else prompt
                    if refreshed != prompt:
                        # Recount if consent ended while tokenizing the previous input.
                        prompt = refreshed
                        continue
                    remaining = window - input_tokens
                    max_new_tokens = min(config.max_new_tokens, remaining)
                    if agent is not None:
                        max_new_tokens = agent.reserve_model_tokens(input_tokens, max_new_tokens)
                    elif remaining < reserve:
                        raise ContextBudgetExceeded(
                            required_tokens=input_tokens,
                            limit_tokens=max(0, window - reserve),
                            model=self._model_name,
                        )
                torch = runtime.torch
                torch.manual_seed(config.seed)
                if torch.cuda.is_available():
                    torch.cuda.manual_seed_all(config.seed)

                do_sample = config.temperature > 0 or config.top_p < 1.0
                generate_kwargs = {
                    "max_new_tokens": max_new_tokens,
                    "do_sample": do_sample,
                    "pad_token_id": runtime.tokenizer.pad_token_id,
                }
                if do_sample:
                    generate_kwargs.update(
                        {
                            "temperature": max(config.temperature, 1e-4),
                            "top_p": config.top_p,
                            "top_k": config.top_k,
                        }
                    )
                refreshed = refresh_prompt() if refresh_prompt is not None else prompt
                if refreshed != prompt:
                    prompt = refreshed
                    continue

                if agent is not None:
                    agent.check_current()
                outputs = runtime.pipeline(prompt, **generate_kwargs)
                if agent is not None:
                    agent.check_current()
                if refresh_prompt is not None:
                    # The model can finish after a saved record or its consent expires.
                    refreshed = refresh_prompt()
                    if refreshed != prompt:
                        prompt = refreshed
                        continue
                return outputs[0]["generated_text"][len(prompt) :].strip() or "(silence)"


class OpenAIStrategy:
    name = "openai"

    def __init__(
        self,
        model_name: str,
        client_factory,
        retry_config: RetryConfig | None = None,
    ) -> None:
        self.model_name = model_name
        self._client_factory = client_factory
        self._cached_client = None
        self.tools: list[Any] = []  # Will be set by LanguageModel
        self._retry_config = retry_config or RetryConfig()

    def _get_client(self) -> Any:
        if self._cached_client is None:
            self._cached_client = self._client_factory()
        return self._cached_client

    def generate(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages=None,
        tools=None,
        user: str | None = None,
        low_voice_effort: bool = False,
    ) -> Any:
        payload = messages or [{"role": "user", "content": prompt}]

        # Prepare API call parameters
        api_params: dict[str, Any] = {
            "model": self.model_name,
            "messages": payload,
            "temperature": config.temperature,
            "max_tokens": config.max_new_tokens,
            "top_p": config.top_p,
        }

        # Pass a stable user key so OpenClaw can maintain session state.
        if user is not None:
            api_params["user"] = user

        # Add tools if available
        if tools or self.tools:
            api_params["tools"] = tools or self.tools
            # Don't force tool use, let model decide
            # api_params["tool_choice"] = "auto"
        elif low_voice_effort:
            # Also works with SDK versions predating the named reasoning_effort option.
            api_params["extra_body"] = {"reasoning_effort": "low"}

        def _call() -> str:
            response = self._get_client().chat.completions.create(**api_params)
            message = response.choices[0].message

            # When tool_calls are present, serialize to JSON so generate() always returns str
            if hasattr(message, "tool_calls") and message.tool_calls:
                tool_calls_data = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in message.tool_calls
                ]
                return json.dumps({"__tool_calls__": tool_calls_data})

            content = getattr(message, "content", "") or ""
            return content.strip() or "(silence)"

        return with_retry(_call, config=self._retry_config)

    def stream(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages=None,
        tools=None,
        user: str | None = None,
    ) -> Iterator[str]:
        payload = messages or [{"role": "user", "content": prompt}]
        api_params: dict[str, Any] = {
            "model": self.model_name,
            "messages": payload,
            "temperature": config.temperature,
            "max_tokens": config.max_new_tokens,
            "top_p": config.top_p,
            "stream": True,
        }

        if user is not None:
            api_params["user"] = user

        if tools or self.tools:
            api_params["tools"] = tools or self.tools

        stream = self._get_client().chat.completions.create(**api_params)
        for chunk in stream:
            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            delta = getattr(choices[0], "delta", None)
            if delta is None:
                continue

            content = getattr(delta, "content", None)
            if isinstance(content, str):
                if content:
                    yield content
                continue

            if isinstance(content, list):
                for item in content:
                    text = getattr(item, "text", None)
                    if text is None and isinstance(item, dict):
                        text = item.get("text")
                    if text:
                        yield str(text)


def _remove_ollama_authorization(request: Any) -> None:
    # The SDK can add an environment-derived cloud token even to a loopback client.
    request.headers.pop("Authorization", None)


class OllamaStrategy:
    name = "ollama"
    _local_only = False

    def __init__(
        self,
        model_name: str,
        api_key: str | None = None,
        base_url: str = "http://localhost:11434",
        use_cloud: bool = False,
        retry_config: RetryConfig | None = None,
        *,
        local_only: bool = False,
    ) -> None:
        self._local_only = local_only
        if local_only:
            base_url = local_ollama_url(base_url, use_cloud=use_cloud)
            if is_ollama_cloud_model(model_name):
                raise ConfigurationError("Local Only requires an installed Ollama model.")
        if not OLLAMA_AVAILABLE:
            raise ConfigurationError("Ollama backend requires the `ollama` package.")
        try:
            ollama = import_module("ollama")
            client_cls = ollama.Client
        except Exception as exc:
            raise ConfigurationError("Ollama backend requires the `ollama` package.") from exc
        self.model_name = model_name
        self.base_url = base_url
        self.use_cloud = use_cloud
        self.api_key = api_key
        self._ollama = ollama
        self._client_cls = client_cls
        self._retry_config = retry_config or RetryConfig()

        if use_cloud and not api_key:
            raise ConfigurationError("Ollama cloud requires an API key.")

        try:
            if use_cloud:
                self._client = None  # cloud handled via ollama.chat
            elif local_only:
                self._client = self._client_cls(
                    host=self.base_url,
                    follow_redirects=False,
                    trust_env=False,
                    timeout=120.0,
                    event_hooks={"request": [_remove_ollama_authorization]},
                )
            else:
                self._client = self._client_cls(host=self.base_url)
                logger.info("Ollama local client initialized at %s", self.base_url)
        except Exception as exc:
            if local_only:
                raise ConfigurationError("Local Only could not initialize Ollama.") from None
            raise ConfigurationError(f"Failed to initialize Ollama client: {exc}") from exc

    def _raise_local_failure(self, error: Exception) -> None:
        if isinstance(error, ConfigurationError):
            raise error
        if getattr(error, "status_code", None) == 404:
            raise ConfigurationError("The requested Ollama model is missing locally.") from None
        raise ConfigurationError("Local Only Ollama inference is unavailable.") from None

    def generate(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> str:
        payload = messages or [{"role": "user", "content": prompt}]
        options = {
            "temperature": config.temperature,
            "top_p": config.top_p,
            "top_k": config.top_k,
            "seed": config.seed,
        }

        def _call() -> str:
            if self._local_only:
                require_ollama_cloud_disabled(self.base_url)
            if self.use_cloud:
                response = self._ollama.chat(
                    model=self.model_name,
                    messages=payload,
                    options=options,
                )
            else:
                response = self._client.chat(  # type: ignore[union-attr]
                    model=self.model_name,
                    messages=payload,
                    options=options,
                )

            # Log usage when token counts are available in the response
            try:
                from rex.llm_usage import record_usage

                if isinstance(response, dict):
                    eval_count = int(response.get("eval_count") or 0)
                    prompt_eval_count = int(response.get("prompt_eval_count") or 0)
                else:
                    eval_count = int(getattr(response, "eval_count", None) or 0)
                    prompt_eval_count = int(getattr(response, "prompt_eval_count", None) or 0)
                record_usage(
                    model=self.model_name,
                    prompt_tokens=prompt_eval_count,
                    completion_tokens=eval_count,
                )
            except Exception as _log_exc:  # noqa: BLE001
                logger.debug("Usage logging failed: %s", _log_exc)

            if isinstance(response, dict):
                content = response.get("message", {}).get("content", "")
            else:
                message = getattr(response, "message", None)
                content = str(getattr(message, "content", "") or "") if message else ""
            return content.strip() or "(silence)"

        try:
            if self._local_only:
                return _call()
            return with_retry(_call, config=self._retry_config)
        except Exception as exc:
            if self._local_only:
                self._raise_local_failure(exc)
            # Connection errors: server not running or unreachable
            if isinstance(exc, ConnectionRefusedError):
                logger.error("Ollama connection failed: %s", exc)
                return "[Ollama: connection failed — is Ollama running?]"
            # httpx.ConnectError — ollama uses httpx internally; avoid top-level import
            exc_cls = type(exc)
            if exc_cls.__name__ == "ConnectError" and exc_cls.__module__ == "httpx":
                logger.error("Ollama connection failed: %s", exc)
                return "[Ollama: connection failed — is Ollama running?]"
            # 404 model-not-found (ollama.ResponseError carries status_code)
            if getattr(exc, "status_code", None) == 404:
                logger.error("Ollama model '%s' not found: %s", self.model_name, exc)
                return (
                    f"[Ollama: model '{self.model_name}' not found"
                    f" — run: ollama pull {self.model_name}]"
                )
            # All other errors
            logger.error("Ollama unexpected error (model=%s): %s", self.model_name, exc)
            return f"[Ollama: unexpected error: {exc}]"

    def stream(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages=None,
        **_kwargs: Any,
    ) -> Iterator[str]:
        payload = messages or [{"role": "user", "content": prompt}]
        options = {
            "temperature": config.temperature,
            "top_p": config.top_p,
            "top_k": config.top_k,
            "seed": config.seed,
        }

        try:
            if self._local_only:
                require_ollama_cloud_disabled(self.base_url)
            if self.use_cloud:
                stream = self._ollama.chat(
                    model=self.model_name,
                    messages=payload,
                    options=options,
                    stream=True,
                )
            else:
                stream = self._client.chat(  # type: ignore[union-attr]
                    model=self.model_name,
                    messages=payload,
                    options=options,
                    stream=True,
                )

            for chunk in stream:
                content = ""
                if isinstance(chunk, dict):
                    content = str(chunk.get("message", {}).get("content", "") or "")
                else:
                    message = getattr(chunk, "message", None)
                    content = str(getattr(message, "content", "") or "")

                if content:
                    yield content
        except Exception as exc:
            if self._local_only:
                self._raise_local_failure(exc)
            logger.warning("Ollama stream interrupted (model=%s): %s", self.model_name, exc)
            return


class AnthropicStrategy:
    name = "anthropic"

    def __init__(
        self,
        model_name: str,
        client_factory,
        retry_config: RetryConfig | None = None,
    ) -> None:
        self.model_name = model_name
        self._client_factory = client_factory
        self._cached_client = None
        self._retry_config = retry_config or RetryConfig()

    def _get_client(self) -> Any:
        if self._cached_client is None:
            self._cached_client = self._client_factory()
        return self._cached_client

    def generate(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> str:
        payload = messages or [{"role": "user", "content": prompt}]
        # Anthropic requires alternating user/assistant turns; filter system messages
        system_parts = [m["content"] for m in payload if m.get("role") == "system"]
        user_messages = [m for m in payload if m.get("role") != "system"]
        system_text = "\n".join(system_parts) if system_parts else None

        api_params: dict[str, Any] = {
            "model": self.model_name,
            "max_tokens": config.max_new_tokens,
            "messages": user_messages,
        }
        if system_text:
            api_params["system"] = system_text

        def _call() -> str:
            response = self._get_client().messages.create(**api_params)
            content = response.content[0].text if response.content else ""
            return content.strip() or "(silence)"

        return with_retry(_call, config=self._retry_config)

    def stream(
        self,
        prompt: str,
        config: GenerationConfig,
        *,
        messages=None,
        **_kwargs: Any,
    ) -> Iterator[str]:
        payload = messages or [{"role": "user", "content": prompt}]
        system_parts = [m["content"] for m in payload if m.get("role") == "system"]
        user_messages = [m for m in payload if m.get("role") != "system"]
        system_text = "\n".join(system_parts) if system_parts else None

        api_params: dict[str, Any] = {
            "model": self.model_name,
            "max_tokens": config.max_new_tokens,
            "messages": user_messages,
        }
        if system_text:
            api_params["system"] = system_text

        try:
            stream_manager = self._get_client().messages.stream(**api_params)
            with stream_manager as stream:
                for text in stream.text_stream:
                    if text:
                        yield str(text)
        except Exception as exc:
            logger.warning("Anthropic stream interrupted (model=%s): %s", self.model_name, exc)
            return


_STRATEGIES: dict[str, type[Any]] = {
    EchoStrategy.name: EchoStrategy,
    TransformersStrategy.name: TransformersStrategy,
}


def register_strategy(name: str, strategy: type[Any]) -> None:
    _STRATEGIES[name] = strategy


class LanguageModel:
    def __init__(self, config: AppConfig | None = None, **overrides) -> None:
        self.config = config or load_config()
        llm_config = self.config.llm
        if llm_config is None:
            raise ConfigurationError("LLM configuration is unavailable.")
        self.provider = str(overrides.get("provider") or llm_config.llm_provider).lower()
        self._local_only = llm_config.llm_routing_mode == "local_only"
        self._local_files_only = overrides.get("local_files_only") is True
        if self._local_files_only and self.provider != "transformers":
            raise ConfigurationError("Local model files require the Transformers provider.")
        if self.provider == "transformers" and self._local_only:
            self._local_files_only = True
        if self.provider == "openai":
            self.model_name = (
                overrides.get("model") or self.config.openai_model or self.config.llm_model
            )
        elif self.provider == "openrouter":
            self.model_name = (
                overrides.get("model") or self.config.openrouter_model or self.config.llm_model
            )
        elif self.provider == "anthropic":
            self.model_name = (
                overrides.get("model") or self.config.anthropic_model or self.config.llm_model
            )
        else:
            self.model_name = overrides.get("model") or self.config.llm_model
        self.api_key: str | None
        self.api_base_url: str | None
        if self.provider == "openrouter":
            self.api_key = overrides.get("openrouter_api_key") or self.config.openrouter_api_key
            self.api_base_url = OPENROUTER_DEFAULT_BASE_URL
        else:
            self.api_key = overrides.get("openai_api_key") or self.config.openai_api_key
            self.api_base_url = overrides.get("base_url") or self.config.openai_base_url
        self.anthropic_api_key = overrides.get("anthropic_api_key") or self.config.anthropic_api_key

        self.generation = GenerationConfig(
            max_new_tokens=overrides.get("max_new_tokens", self.config.llm_max_tokens),
            temperature=overrides.get("temperature", self.config.llm_temperature),
            top_p=overrides.get("top_p", self.config.llm_top_p),
            top_k=overrides.get("top_k", self.config.llm_top_k),
            seed=overrides.get("seed", self.config.llm_seed),
        )

        self._openai_client = None
        self._anthropic_client = None
        self._tools: list[Any] = []  # OpenAI tool definitions
        self._tool_functions: dict[str, Any] = {}  # Map of tool name -> callable
        from rex.runtime.warm import get_global_warm_runtime

        # Establish process-wide warm-cache policy before constructing model strategies.
        get_global_warm_runtime(self.config)
        self._request_model: contextvars.ContextVar[str | None] = contextvars.ContextVar(
            f"askrex_llm_model_{id(self)}", default=None
        )
        self._strategy_lock = threading.Lock()
        self.strategy = self._init_strategy(self.model_name)
        self._strategy_cache: dict[str, LLMStrategy] = {self.model_name: self.strategy}

    def _ensure_anthropic_client(self) -> Any:
        if self._anthropic_client is not None:
            return self._anthropic_client
        if not self.anthropic_api_key:
            raise ConfigurationError("Missing Anthropic API key.")
        if not ANTHROPIC_AVAILABLE:
            raise ConfigurationError("Anthropic backend requires the `anthropic` package.")
        try:
            Anthropic = import_module("anthropic").Anthropic
        except Exception as exc:
            raise ConfigurationError("Anthropic backend requires the `anthropic` package.") from exc
        self._anthropic_client = Anthropic(api_key=self.anthropic_api_key)
        return self._anthropic_client

    def _init_strategy(self, model_name: str | None = None) -> LLMStrategy:
        model_name = model_name or self.model_name
        if self.provider in {"openai", "openrouter"}:
            return cast(LLMStrategy, OpenAIStrategy(model_name, self._ensure_openai_client))

        if self.provider == "anthropic":
            return cast(LLMStrategy, AnthropicStrategy(model_name, self._ensure_anthropic_client))

        if self.provider == "ollama":
            return cast(
                LLMStrategy,
                OllamaStrategy(
                    model_name,
                    api_key=self.config.ollama_api_key,
                    base_url=self.config.ollama_base_url,
                    use_cloud=self.config.ollama_use_cloud,
                    local_only=self._local_only,
                ),
            )

        strategy_cls = _STRATEGIES.get(self.provider)
        if strategy_cls is None:
            supported = ", ".join(
                sorted({*list(_STRATEGIES), "anthropic", "ollama", "openai", "openrouter"})
            )
            raise ConfigurationError(
                f"Unknown LLM provider '{self.provider}'. Supported providers: {supported}."
            )

        if strategy_cls is TransformersStrategy and not (
            TORCH_AVAILABLE and TRANSFORMERS_AVAILABLE
        ):
            if self._local_files_only:
                raise ConfigurationError("The local Transformers runtime is unavailable.")
            logger.warning(
                "Transformers missing; using offline fallback for model '%s'.", model_name
            )
            return cast(LLMStrategy, OfflineTransformersStrategy(model_name))

        try:
            if strategy_cls is TransformersStrategy and self._local_files_only:
                return TransformersStrategy(model_name, local_files_only=True)
            return cast(LLMStrategy, strategy_cls(model_name))
        except Exception as exc:
            if self._local_files_only and isinstance(exc, ConfigurationError):
                raise
            raise ConfigurationError(
                f"Failed to initialize LLM provider '{self.provider}'."
            ) from exc

    def set_request_model(self, model_name: str) -> contextvars.Token[str | None]:
        """Set a model override for the current request context only."""
        return self._request_model.set(model_name)

    def reset_request_model(self, token: contextvars.Token[str | None]) -> None:
        """Restore the previous request-local model override."""
        self._request_model.reset(token)

    def active_model_name(self) -> str:
        """Return the request-local model when set, otherwise the configured base model."""
        request_model = getattr(self, "_request_model", None)
        if request_model is None:
            return self.model_name
        return request_model.get() or self.model_name

    def _cached_strategy_for_request(self) -> Any | None:
        """The request's strategy only if it already exists; never initializes one."""
        model_name = self.active_model_name()
        strategy_cache = getattr(self, "_strategy_cache", None)
        if strategy_cache is not None and model_name in strategy_cache:
            return strategy_cache[model_name]
        if model_name == getattr(self, "model_name", None):
            return getattr(self, "strategy", None)
        return None

    def loaded_tokenizer_for_request(self) -> Any | None:
        """Return the selected model's already-loaded tokenizer, if available."""
        return self.loaded_context_metadata_for_request()[0]

    def loaded_context_window_for_request(self) -> int | None:
        """Read the selected local strategy's observed context ceiling, if resident."""
        return self.loaded_context_metadata_for_request()[1]

    def loaded_context_metadata_for_request(self) -> tuple[Any | None, int | None]:
        """Read one non-loading observation for prompt assembly (IR-04)."""
        strategy = self._cached_strategy_for_request()
        try:
            if isinstance(strategy, TransformersStrategy):
                return strategy.loaded_context_metadata()
            loaded = getattr(strategy, "loaded_tokenizer", None)
            return (loaded() if callable(loaded) else None), None
        except Exception:  # noqa: BLE001 - budget with configured limits and the estimator
            return None, None

    def agent_model_resident_state(self) -> Literal["cold", "busy", "ready"]:
        """Inspect the same cached Transformers strategy used by agent generation."""
        strategy = self._cached_strategy_for_request()
        if type(strategy) is not TransformersStrategy:
            return "cold"
        return strategy.resident_state()

    def request_tool_schemas(self) -> list[Any]:
        """Native tool definitions that accompany this request's provider call.

        OpenAI-compatible strategies attach ``self._tools`` to every call. When
        the request's strategy is not created yet, the schemas are counted
        anyway (a conservative overcount rather than a blind spot).
        """
        if current_agent_invocation() is not None:
            return []
        tools = list(getattr(self, "_tools", None) or [])
        if not tools:
            return []
        strategy = self._cached_strategy_for_request()
        if strategy is not None and not hasattr(strategy, "tools"):
            return []
        return tools

    def _strategy_for_request(self) -> LLMStrategy:
        if self._local_only and ModelRouter.routing_policy_conflict("local_only", self.provider):
            raise ConfigurationError("Local Only requires a local LLM provider.")
        model_name = self.active_model_name()
        strategy_cache = getattr(self, "_strategy_cache", None)
        strategy_lock = getattr(self, "_strategy_lock", None)
        if strategy_cache is None or strategy_lock is None:
            return self.strategy
        cached = strategy_cache.get(model_name)
        if cached is not None:
            return cast(LLMStrategy, cached)
        with strategy_lock:
            cached = strategy_cache.get(model_name)
            if cached is None:
                cached = self._init_strategy(model_name)
                if hasattr(cached, "tools"):
                    cached.tools = self._tools
                strategy_cache[model_name] = cached
            return cast(LLMStrategy, cached)

    def _ensure_openai_client(self):
        if self._openai_client is not None:
            return self._openai_client
        base_url = self.api_base_url
        api_key = self.api_key
        if self.provider == "openrouter":
            if not api_key:
                raise ConfigurationError("Missing OpenRouter API key.")
        elif not api_key and base_url:
            api_key = "local"  # pragma: allowlist secret
        if not api_key:
            raise ConfigurationError("Missing OpenAI API key.")
        if not OPENAI_AVAILABLE:
            raise ConfigurationError("OpenAI backend requires the `openai` package.")
        try:
            OpenAI = import_module("openai").OpenAI
        except Exception as exc:
            raise ConfigurationError("OpenAI backend requires the `openai` package.") from exc
        client_kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            client_kwargs["base_url"] = base_url
        if self.provider == "openrouter":
            client_kwargs["default_headers"] = {"X-OpenRouter-Title": "AskRex Assistant"}
        self._openai_client = OpenAI(**client_kwargs)
        return self._openai_client

    def register_tool(
        self, name: str, description: str, parameters: dict[str, Any], function: Any
    ) -> None:
        """Register a tool/function that the LLM can call.

        Args:
            name: Function name (e.g., "web_search")
            description: What the function does
            parameters: JSON schema for parameters
            function: Callable to execute when tool is invoked
        """
        tool_def = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": parameters,
            },
        }
        self._tools.append(tool_def)
        self._tool_functions[name] = function

        # Update strategy if it supports tools
        if hasattr(self.strategy, "tools"):
            self.strategy.tools = self._tools

        logger.info(f"Registered tool: {name}")

    def _execute_tool_call(self, tool_call: Any) -> str:
        """Execute a tool call and return the result."""
        import json

        function_name = tool_call.function.name
        function_args = json.loads(tool_call.function.arguments)

        logger.info(f"Executing tool: {function_name} with args: {function_args}")

        if function_name not in self._tool_functions:
            return f"Error: Unknown function {function_name}"

        from rex.mobile_api.action_context import (  # noqa: PLC0415
            MobileActionDeniedError,
            authorized_mobile_tool,
        )

        try:
            with authorized_mobile_tool(function_name, arguments=function_args):
                result = self._tool_functions[function_name](**function_args)
            return str(result) if result is not None else "No results found"
        except MobileActionDeniedError:
            raise
        except Exception as e:
            logger.error("Tool execution failed: %s", type(e).__name__)
            return f"Error executing {function_name}"

    def _format_messages(self, messages: Sequence[dict[str, str]]) -> str:
        return format_model_messages(messages)

    def generate(
        self,
        prompt: str | None = None,
        *,
        messages: Sequence[dict[str, Any]] | None = None,
        config: GenerationConfig | None = None,
        max_tool_rounds: int = 3,
        routine_voice: bool = False,
    ) -> str:
        prompt_text, normalized_messages = self._normalize_generation_prompt(prompt, messages)
        agent = current_agent_invocation()
        if agent is not None:
            agent.require_model(self.provider, self.active_model_name())
            local = self._cached_strategy_for_request()
            if type(local) is not TransformersStrategy:
                raise PermissionError("the agent's local model is unavailable")
            return local.generate(prompt_text, config or self.generation)

        strategy = self._strategy_for_request()
        refresh = _context_refresh.get()
        if refresh is not None and isinstance(strategy, TransformersStrategy):

            def prepare_context(tokenizer: Any, window: int | None) -> tuple[int | None, int]:
                return self._prepare_local_context(refresh, tokenizer, window)

            def refresh_prompt() -> str:
                context = refresh(None)
                if messages is not None:
                    return self._format_messages(context.messages)
                return context.prompt

            return strategy.generate(
                prompt_text,
                config or self.generation,
                refresh_prompt=refresh_prompt,
                prepare_context=prepare_context,
            )

        # Derive a stable user key for OpenAI/OpenClaw session persistence.
        user_key: str | None = None
        if self.provider == "openai":
            uid = getattr(self.config, "user_id", "default")
            profile = getattr(self.config, "active_profile", "default")
            user_key = uid if uid and uid != "default" else profile

        if self.provider == "openai" and self._tools:
            return self._generate_with_tools(
                strategy, prompt_text, normalized_messages, config, user_key, max_tool_rounds
            )
        return self._generate_direct(
            strategy,
            prompt_text,
            normalized_messages,
            config,
            user_key,
            routine_voice=routine_voice,
        )

    def _normalize_generation_prompt(
        self, prompt: str | None, messages: Sequence[dict[str, Any]] | None
    ) -> tuple[str, list[dict[str, Any]]]:
        if messages is not None:
            prompt_text = self._format_messages(messages)
            normalized_messages: list[dict[str, Any]] = [
                {"role": str(m.get("role", "")), "content": str(m.get("content", ""))}
                for m in messages
                if isinstance(m, dict)
            ]
        elif isinstance(prompt, str):
            prompt_text = prompt
            normalized_messages = [{"role": "user", "content": prompt}]
        else:
            raise ValueError("Prompt or messages must be provided.")

        if not prompt_text.strip():
            raise ValueError("Prompt must not be empty.")
        return prompt_text, normalized_messages

    @staticmethod
    def _prepare_local_context(
        refresh: _ContextRefresh, tokenizer: Any, window: int | None
    ) -> tuple[int | None, int]:
        budget = refresh(None).budget
        if budget is None or budget.provider != "transformers":
            return window, 1
        leased_window = min(budget.context_window, window or budget.context_window)
        narrower = leased_window < budget.context_window
        # A replacement runtime can have the same model name and window.
        count_tokens = (
            tokenizer_counter(tokenizer) if tokenizer is not budget.tokenizer_instance else None
        )
        if narrower or count_tokens is not None:
            refresh(
                replace(
                    budget,
                    context_window=leased_window,
                    window_source="resident" if narrower else budget.window_source,
                    count_tokens=count_tokens or budget.count_tokens,
                    tokenizer=f"model:{budget.model}" if count_tokens else budget.tokenizer,
                    tokenizer_instance=(
                        tokenizer if count_tokens is not None else budget.tokenizer_instance
                    ),
                )
            )
        # Use the same window for final generation, even when the model
        # advertises a larger window or provides no metadata.
        return leased_window, budget.output_reserve

    @staticmethod
    def _tool_response(result: str) -> dict[str, Any] | None:
        if not isinstance(result, str):
            return None
        try:
            parsed = json.loads(result)
        except (json.JSONDecodeError, ValueError):
            return None
        if isinstance(parsed, dict) and "__tool_calls__" in parsed:
            return parsed
        return None

    def _generate_with_tools(
        self,
        strategy: LLMStrategy,
        prompt_text: str,
        normalized_messages: list[dict[str, Any]],
        config: GenerationConfig | None,
        user_key: str | None,
        max_tool_rounds: int,
    ) -> str:
        current_messages = list(normalized_messages)

        for round_num in range(max_tool_rounds):
            try:
                _tool_extra: dict[str, Any] = {}
                if user_key is not None:
                    _tool_extra["user"] = user_key
                result = strategy.generate(
                    prompt_text,
                    config or self.generation,
                    messages=current_messages,
                    tools=self._tools,
                    **_tool_extra,
                )
            except TypeError:
                # Fallback for strategies that don't support tools parameter
                result = strategy.generate(
                    prompt_text, config or self.generation, messages=current_messages
                )

            response = self._tool_response(result)
            if response is not None:
                tc_list: list[dict[str, Any]] = response["__tool_calls__"]
                logger.info(
                    f"Tool call round {round_num + 1}: Model requested {len(tc_list)} tool(s)"
                )

                # Add assistant message to conversation
                current_messages.append(
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": tc_list,
                    }
                )

                # Execute each tool call and add results
                for tc_data in tc_list:
                    tool_call = _types.SimpleNamespace(
                        id=tc_data["id"],
                        function=_types.SimpleNamespace(
                            name=tc_data["function"]["name"],
                            arguments=tc_data["function"]["arguments"],
                        ),
                    )
                    tool_result = self._execute_tool_call(tool_call)
                    current_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_data["id"],
                            "content": tool_result,
                        }
                    )

                # Continue loop to get final response with tool results
                continue

            # No tool calls - return final response
            return result.strip() if isinstance(result, str) else str(result).strip()

        # Max rounds reached
        logger.warning(f"Max tool rounds ({max_tool_rounds}) reached")
        return "I apologize, but I encountered too many tool calls. Please try rephrasing your question."

    def _use_low_voice_effort(self, strategy: LLMStrategy) -> bool:
        return (
            getattr(self.config, "voice_local_streaming", False) is True
            and isinstance(strategy, OpenAIStrategy)
            and local_voice_target(self.provider, strategy.model_name, self.api_base_url)
        )

    def _generate_direct(
        self,
        strategy: LLMStrategy,
        prompt_text: str,
        normalized_messages: list[dict[str, Any]],
        config: GenerationConfig | None,
        user_key: str | None,
        *,
        routine_voice: bool,
    ) -> str:
        try:
            try:
                extra: dict[str, Any] = {}
                if user_key is not None:
                    extra["user"] = user_key
                if routine_voice and self._use_low_voice_effort(strategy):
                    extra["low_voice_effort"] = True
                result = strategy.generate(
                    prompt_text,
                    config or self.generation,
                    messages=normalized_messages,
                    **extra,
                )
            except TypeError:
                result = strategy.generate(prompt_text, config or self.generation)
            reply = result.strip() if isinstance(result, str) else str(result).strip()
            if (
                extra.get("low_voice_effort")
                and normalized_messages
                and normalized_messages[-1]["role"] == "user"
            ):
                from rex.response.arithmetic import format_voice_equation

                return format_voice_equation(reply, normalized_messages[-1]["content"])
            return reply
        except Exception as exc:
            from rex.dep_errors import LMStudioConnectionError, is_connection_error

            if (
                is_connection_error(exc)
                and self.provider == "openai"
                and self.config.openai_base_url
            ):
                url = self.config.openai_base_url
                raise LMStudioConnectionError(
                    f"Rex can't reach LM Studio at {url}. Is LM Studio running?"
                ) from exc
            raise

    def stream(
        self,
        prompt: str | None = None,
        *,
        messages: Sequence[dict[str, Any]] | None = None,
        config: GenerationConfig | None = None,
    ) -> Iterator[str]:
        agent = current_agent_invocation()
        if agent is not None:

            def agent_reply() -> Iterator[str]:
                agent.check_current()
                yield self.generate(prompt, messages=messages, config=config)

            return agent_reply()
        generation_config = config or self.generation
        if messages is not None:
            prompt_text = self._format_messages(messages)
            normalized_messages = [
                {"role": str(m.get("role", "")), "content": str(m.get("content", ""))}
                for m in messages
                if isinstance(m, dict)
            ]
        elif isinstance(prompt, str):
            prompt_text = prompt
            normalized_messages = [{"role": "user", "content": prompt}]
        else:
            raise ValueError("Prompt or messages must be provided.")

        if not prompt_text.strip():
            raise ValueError("Prompt must not be empty.")

        strategy = self._strategy_for_request()

        def _generate_once() -> Iterator[str]:
            if messages is not None:
                completion = self.generate(messages=normalized_messages, config=generation_config)
            else:
                completion = self.generate(prompt_text, config=generation_config)
            if completion:
                yield completion

        extra: dict[str, Any] = {}
        if self.provider == "openai":
            uid = getattr(self.config, "user_id", "default")
            profile = getattr(self.config, "active_profile", "default")
            user_key = uid if uid and uid != "default" else profile
            if user_key:
                extra["user"] = user_key
            if self._tools:
                extra["tools"] = self._tools

        stream_fn = getattr(strategy, "stream", None)
        if not callable(stream_fn):
            return _generate_once()

        try:
            token_iterator = stream_fn(
                prompt_text,
                generation_config,
                messages=normalized_messages,
                **extra,
            )
        except TypeError:
            try:
                token_iterator = stream_fn(prompt_text, generation_config)
            except NotImplementedError:
                return _generate_once()
        except NotImplementedError:
            return _generate_once()

        def _guarded_stream() -> Iterator[str]:
            try:
                yield from token_iterator
            except NotImplementedError:
                yield from _generate_once()

        return _guarded_stream()


__all__ = [
    "LanguageModel",
    "GenerationConfig",
    "register_strategy",
    "TORCH_AVAILABLE",
    "TRANSFORMERS_AVAILABLE",
    "RetryConfig",
]
