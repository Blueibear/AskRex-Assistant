"""Utilities for text-to-speech handling."""

from __future__ import annotations

import functools
import inspect
import re
import wave
from collections.abc import Callable
from importlib.util import find_spec
from io import BytesIO
from typing import Any, cast

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

# Common single-word abbreviations (see rex/voice_loop.py for the canonical list).
_ABBREV_WORDS: frozenset[str] = frozenset(
    [
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "vs",
        "etc",
        "al",
        "st",
        "fig",
        "dept",
        "est",
        "approx",
        "cf",
        "rev",
        "gen",
        "col",
        "lt",
        "sgt",
        "capt",
        "gov",
        "sen",
        "rep",
        "no",
        "vol",
        "ave",
        "blvd",
    ]
)
_ABBREV_DOT: frozenset[str] = frozenset(["e.g", "i.e", "a.m", "p.m", "u.s", "u.k", "u.n"])
_ABBREV_PLACEHOLDER = "\x00"


def _protect_abbreviations(text: str) -> str:
    """Replace trailing periods in known abbreviations with a placeholder.

    Original casing is preserved via a capturing group in each substitution.
    """
    protected = text
    for abbr in _ABBREV_WORDS:
        protected = re.sub(
            rf"(?<!\w)({re.escape(abbr)})\.\s",
            r"\1" + _ABBREV_PLACEHOLDER + " ",
            protected,
            flags=re.IGNORECASE,
        )
    for abbr in _ABBREV_DOT:
        protected = re.sub(
            rf"({re.escape(abbr)})\.\s",
            r"\1" + _ABBREV_PLACEHOLDER + " ",
            protected,
            flags=re.IGNORECASE,
        )
    return protected


_TOKEN_RE = re.compile(r"\S+")


def _count_tokens(text: str) -> int:
    """Approximate token count using whitespace-delimited tokens."""
    return len(_TOKEN_RE.findall(text))


def _split_long_sentence(sentence: str, max_tokens: int) -> list[str]:
    """Split an overlong sentence into max-token chunks."""
    tokens = _TOKEN_RE.findall(sentence)
    if not tokens:
        return []
    if len(tokens) <= max_tokens:
        return [" ".join(tokens)]
    return [" ".join(tokens[i : i + max_tokens]) for i in range(0, len(tokens), max_tokens)]


def chunk_text_for_xtts(text: str, *, max_tokens: int = 300) -> list[str]:
    """Chunk text into XTTS-safe segments while preserving sentence boundaries.

    XTTS enforces a ~400 token limit. We chunk at 300 tokens to stay within
    the safe margin. Token counting is approximated using whitespace-delimited
    tokens to avoid pulling in a tokenizer dependency.
    """
    if not text:
        return []

    normalized = " ".join(text.strip().split())
    if not normalized:
        return []

    protected = _protect_abbreviations(normalized)
    sentences = [
        sentence.replace(_ABBREV_PLACEHOLDER, ".").strip()
        for sentence in _SENTENCE_SPLIT_RE.split(protected)
        if sentence.strip()
    ]
    if not sentences:
        return [normalized]

    chunks: list[str] = []
    current: list[str] = []
    current_tokens = 0

    for sentence in sentences:
        sentence_chunks = _split_long_sentence(sentence, max_tokens)
        for sentence_chunk in sentence_chunks:
            sentence_tokens = _count_tokens(sentence_chunk)
            if current_tokens and current_tokens + sentence_tokens > max_tokens:
                chunks.append(" ".join(current))
                current = []
                current_tokens = 0
            current.append(sentence_chunk)
            current_tokens += sentence_tokens

    if current:
        chunks.append(" ".join(current))

    return chunks


def verify_xtts_audio_decoder() -> None:
    """Decode synthetic reference audio without loading a model or opening a device."""
    try:
        import torchaudio

        audio = BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(32_000))
        audio.seek(0)
        samples, rate = torchaudio.load(audio)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(
            "XTTS audio decode failed. Install TorchCodec and compatible FFmpeg shared libraries."
        ) from exc
    if rate != 16_000 or tuple(samples.shape) != (1, 16_000):
        raise RuntimeError("XTTS synthetic audio decode returned unexpected samples")


# Reviewed classes the maintained coqui-tts 0.28 ``xtts_v2`` checkpoint and its
# configuration may name, as qualified module paths. They are plain configuration
# dataclasses. The 2026-12-01 compatibility run recorded the checkpoint's extra
# globals as XttsArgs, XttsAudioConfig (models module) and BaseDatasetConfig.
# Anything else in a checkpoint still fails PyTorch's weights_only check.
REVIEWED_XTTS_GLOBALS: tuple[tuple[str, str], ...] = (
    ("TTS.tts.configs.xtts_config", "XttsConfig"),
    ("TTS.tts.configs.xtts_config", "XttsArgs"),
    ("TTS.tts.configs.xtts_config", "XttsAudioConfig"),
    ("TTS.tts.models.xtts", "XttsArgs"),
    ("TTS.tts.models.xtts", "XttsAudioConfig"),
    ("TTS.config.shared_configs", "BaseDatasetConfig"),
)


def apply_xtts_safe_globals() -> bool:
    """Register the reviewed XTTS checkpoint classes with ``torch.serialization``.

    PyTorch 2.6 made ``torch.load(weights_only=True)`` the default, which refuses
    custom classes. This registers exactly :data:`REVIEWED_XTTS_GLOBALS` so the
    maintained XTTS checkpoint loads without disabling that guard. Registration
    is all or nothing: if any reviewed class cannot be imported, nothing is
    registered and loading must not be attempted.

    Must be called BEFORE torch.load() is invoked for XTTS checkpoints.

    Returns:
        True if every reviewed class was registered.
        False if TTS or torch is missing, or any reviewed class is unavailable.
    """
    try:
        if find_spec("TTS") is None or find_spec("torch") is None:
            return False
        import importlib

        import torch

        classes: list[Callable[..., Any] | tuple[Callable[..., Any], str]] = []
        for module_name, attribute in REVIEWED_XTTS_GLOBALS:
            value = getattr(importlib.import_module(module_name), attribute)
            if not isinstance(value, type):
                return False
            # Coqui re-exports the same class from the old module. Bind both
            # names explicitly so torch accepts either serialized identity.
            classes.append((value, f"{module_name}.{attribute}"))
        torch.serialization.add_safe_globals(classes)
        return True
    except Exception:
        return False


_CACHE_KEYWORD_ADAPTER = "_rex_xtts_cache_keyword_adapter"


def apply_xtts_generation_compat() -> bool:
    """Let coqui-tts 0.28 XTTS generation receive the Transformers 5.24 cache keyword.

    Transformers 5.24 passes the generation key-value cache to ``forward`` as
    ``cache=`` instead of ``past_key_values=``. Coqui-tts 0.28's
    ``GPT2InferenceModel.forward`` still names it ``past_key_values`` and
    accepts unknown keywords, so the cache arrives as ``None`` and synthesis
    fails on the second generated token. This adapter only renames that one
    keyword. Weights, restricted checkpoint loading and outputs are unchanged.
    Older Transformers pass ``past_key_values`` and are unaffected, and a
    future Coqui ``forward`` that accepts ``cache`` is left alone.

    Returns:
        True when the adapter is installed or not needed.
        False when the XTTS inference module is unavailable.
    """
    try:
        if find_spec("TTS") is None:
            return False
        from TTS.tts.layers.xtts.gpt_inference import GPT2InferenceModel
    except Exception:
        return False
    forward = GPT2InferenceModel.forward
    if getattr(forward, _CACHE_KEYWORD_ADAPTER, False):
        return True
    if "cache" in inspect.signature(forward).parameters:
        return True

    @functools.wraps(forward)
    def adapted_forward(self: Any, *args: Any, cache: Any = None, **kwargs: Any) -> Any:
        if cache is not None:
            # ``past_key_values`` is the second positional parameter after self.
            if len(args) > 1 or kwargs.get("past_key_values") is not None:
                raise ValueError("XTTS generation received two key-value caches.")
            kwargs["past_key_values"] = cache
        return forward(self, *args, **kwargs)

    setattr(adapted_forward, _CACHE_KEYWORD_ADAPTER, True)
    GPT2InferenceModel.forward = adapted_forward
    return True


def get_tts_engine(engine: str) -> type:
    """Return the TTS engine class for *engine*, applying safe-globals first.

    Args:
        engine: Engine name, e.g. ``"xtts"``.

    Returns:
        The engine class (e.g. ``TTS.api.TTS``).

    Raises:
        ImportError: If the requested engine's Python dependencies are missing.
        RuntimeError: If restricted XTTS checkpoint loading cannot be configured.
        ValueError: If *engine* is not a recognised engine name.
    """
    if engine == "xtts":
        if find_spec("TTS") is None:
            raise ImportError(
                "Coqui XTTS is not installed. Install it with: pip install coqui-tts==0.28.0"
            )
        if not apply_xtts_safe_globals():
            raise RuntimeError("XTTS checkpoint loading is unavailable with this speech package.")
        apply_xtts_generation_compat()
        from TTS.api import TTS

        return cast(type, TTS)
    raise ValueError(f"Unknown TTS engine: {engine!r}")


__all__ = [
    "apply_xtts_generation_compat",
    "apply_xtts_safe_globals",
    "chunk_text_for_xtts",
    "get_tts_engine",
]
