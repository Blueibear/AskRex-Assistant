"""Helpers for loading wake-word models and evaluating predictions."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, replace
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from stat import S_ISREG

from rex.assistant_errors import WakeWordAssetAccessError


def _import_optional(module_name: str):
    module = sys.modules.get(module_name)
    if module is not None:
        return module
    if find_spec(module_name) is None:
        return None
    return import_module(module_name)


np = _import_optional("numpy")


def _resolve_openwakeword_model_type(module):
    model_ns = getattr(module, "model", None)
    model_type = getattr(model_ns, "Model", None) if model_ns else None
    if model_type is not None:
        return model_type
    return getattr(module, "Model", object)


def _lazy_import_openwakeword():
    module = _import_optional("openwakeword")
    if module is None:
        return None, object
    return module, _resolve_openwakeword_model_type(module)


WakeWordModel = object
openwakeword = None
_OPENWAKEWORD_MODULE = None
_WAKEWORD_MODEL = object


def _get_openwakeword():
    global _OPENWAKEWORD_MODULE, _WAKEWORD_MODEL, openwakeword
    if openwakeword is not None:
        _OPENWAKEWORD_MODULE = openwakeword
        _WAKEWORD_MODEL = (
            WakeWordModel
            if WakeWordModel is not object
            else _resolve_openwakeword_model_type(openwakeword)
        )
        return _OPENWAKEWORD_MODULE, _WAKEWORD_MODEL

    module = sys.modules.get("openwakeword")
    if module is not None:
        _OPENWAKEWORD_MODULE = module
        _WAKEWORD_MODEL = _resolve_openwakeword_model_type(module)
        openwakeword = module
        return _OPENWAKEWORD_MODULE, _WAKEWORD_MODEL

    _OPENWAKEWORD_MODULE, _WAKEWORD_MODEL = _lazy_import_openwakeword()
    openwakeword = _OPENWAKEWORD_MODULE
    return _OPENWAKEWORD_MODULE, _WAKEWORD_MODEL


from .embedding import compute_embedding, load_embedding  # noqa: E402
from .selection import (  # noqa: E402
    list_openwakeword_keywords,
    normalize_keyword,
    select_fallback_keyword,
    split_keywords,
)

logger = logging.getLogger(__name__)

# openWakeWord processes 16 kHz PCM in 80 ms (1,280 sample) streaming frames.
_OPENWAKEWORD_STREAM_CHUNK_SAMPLES = 1280

# Get defaults from config (with fallbacks)
try:
    from rex.config import settings

    DEFAULT_BACKEND = getattr(settings, "wakeword_backend", "openwakeword")
    DEFAULT_FALLBACK_KEYWORD = getattr(settings, "wakeword_fallback_keyword", "hey jarvis")
    DEFAULT_FALLBACK_TO_BUILTIN = bool(getattr(settings, "wakeword_fallback_to_builtin", True))
    DEFAULT_AUTO_GAIN = bool(getattr(settings, "wakeword_auto_gain", True))
    DEFAULT_TARGET_PEAK = float(getattr(settings, "wakeword_target_peak", 0.35))
    DEFAULT_MAX_GAIN = float(getattr(settings, "wakeword_max_gain", 30.0))
    DEFAULT_MIN_RMS_FOR_GAIN = float(getattr(settings, "wakeword_min_rms_for_gain", 0.0005))
except Exception:
    DEFAULT_BACKEND = "openwakeword"
    DEFAULT_FALLBACK_KEYWORD = "hey jarvis"
    DEFAULT_FALLBACK_TO_BUILTIN = True
    DEFAULT_AUTO_GAIN = True
    DEFAULT_TARGET_PEAK = 0.35
    DEFAULT_MAX_GAIN = 30.0
    DEFAULT_MIN_RMS_FOR_GAIN = 0.0005


def _resolve_model_path(model_path: str | None = None) -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    if model_path:
        return Path(model_path)
    return repo_root / "rex.onnx"


def slugify_wakeword_phrase(phrase: str | None, *, default: str = "hey_rex") -> str:
    raw = (phrase or "").strip().lower()
    if not raw:
        return default
    slug = re.sub(r"[^\w\s-]", "", raw)
    slug = re.sub(r"[\s-]+", "_", slug).strip("_")
    return slug or default


def _custom_wakeword_assets_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "wake_words"


def resolve_custom_wakeword_model_path(
    phrase: str | None,
    model_path: str | None = None,
) -> Path:
    if model_path and str(model_path).strip():
        return Path(str(model_path).strip())
    return _custom_wakeword_assets_dir() / slugify_wakeword_phrase(phrase) / "model.onnx"


def resolve_custom_wakeword_embedding_path(
    phrase: str | None,
    embedding_path: str | None = None,
) -> Path:
    if embedding_path and str(embedding_path).strip():
        return Path(str(embedding_path).strip())
    return _custom_wakeword_assets_dir() / slugify_wakeword_phrase(phrase) / "embedding.pt"


def _normalize_backend(backend: str | None) -> tuple[str, str]:
    resolved = (backend or DEFAULT_BACKEND or "openwakeword").strip().lower()
    if resolved in {"onnx", "tflite"}:
        return "openwakeword", resolved
    if resolved in {"custom_onnx", "custom_embedding"}:
        return resolved, "onnx"
    return "openwakeword", "onnx"


def _ensure_builtin_keyword_resources(keywords: Iterable[str], backend: str) -> None:
    openwakeword, _ = _get_openwakeword()
    if openwakeword is None:
        return

    try:
        from openwakeword.utils import download_models
    except Exception:
        logger.warning("Unable to prepare built-in wake-word models automatically")
        return

    missing: list[str] = []
    backend = (backend or "").lower()

    for keyword in keywords:
        key = keyword.replace(" ", "_")
        info = openwakeword.MODELS.get(key)
        if not info:
            continue

        model_path = Path(info["model_path"])
        if backend == "onnx":
            model_path = model_path.with_suffix(".onnx")

        if model_path.exists():
            continue

        download_name = info["download_url"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
        missing.append(download_name)

    if not missing:
        return

    try:
        download_models(model_names=list(dict.fromkeys(missing)))
        logger.info("Downloaded built-in wake-word resources")
    except Exception:
        logger.warning("Failed to download built-in wake-word resources")


class EmbeddingWakeWordModel:
    """Wake word model that compares embeddings with cosine similarity."""

    def __init__(self, embedding: np.ndarray, *, label: str) -> None:  # type: ignore[name-defined]
        self._embedding = embedding
        self._label = label

    def predict(self, audio_frame: np.ndarray) -> dict[str, float]:  # type: ignore[name-defined]
        if np is None:
            raise RuntimeError("numpy is required for embedding wake word detection")
        candidate = compute_embedding(audio_frame, bins=self._embedding.size)
        score = float(np.dot(candidate, self._embedding))
        return {self._label: score}


@dataclass(frozen=True)
class WakeWordDetectionResult:
    """Detailed result for one wake-word detection frame."""

    triggered: bool
    threshold: float
    predictions: dict[str, float]
    confidence: float
    keyword: str | None
    reason: str
    audio_rms: float = 0.0
    audio_peak: float = 0.0
    effective_peak: float = 0.0
    applied_gain: float = 1.0
    gain_limit: float = 1.0
    target_peak: float = 0.0


@dataclass(frozen=True)
class WakeWordModelSelection:
    """Resolved wake-word selection including fallback and asset details."""

    requested_backend: str
    active_backend: str
    requested_phrase: str | None
    active_label: str
    requested_model_path: str | None = None
    requested_embedding_path: str | None = None
    resolved_model_path: str | None = None
    resolved_embedding_path: str | None = None
    used_fallback: bool = False
    fallback_keyword: str | None = None
    validation_error: str | None = None


def _runtime_setting(name: str, default):
    try:
        from rex import config as config_module

        current_settings = getattr(config_module, "settings", None)
        if current_settings is not None:
            return getattr(current_settings, name, default)
    except Exception:
        pass

    try:
        return getattr(settings, name, default)
    except Exception:
        return default


def _audio_level(samples) -> tuple[float, float]:
    if np is None or samples.size == 0:
        return 0.0, 0.0
    abs_samples = np.abs(samples)
    return (
        float(np.sqrt(np.mean(samples * samples))),
        float(np.max(abs_samples)),
    )


def _prepare_float_audio_for_detection(
    audio_frame,
) -> tuple[object, float, float, float, float, float]:
    """Return int16 wake audio plus original level stats.

    The wake detector expects a useful int16 signal. Normal desktop mics can
    arrive with very low float amplitudes, which makes wake detection require
    near-mic shouting even when the phrase is audible to a person.
    """
    frame = np.asarray(audio_frame, dtype=np.float32).reshape(-1)
    frame = np.nan_to_num(frame, nan=0.0, posinf=1.0, neginf=-1.0)
    frame = np.clip(frame, -1.0, 1.0)
    audio_rms, audio_peak = _audio_level(frame)
    auto_gain = bool(_runtime_setting("wakeword_auto_gain", DEFAULT_AUTO_GAIN))
    target_peak = float(_runtime_setting("wakeword_target_peak", DEFAULT_TARGET_PEAK))
    max_gain = float(_runtime_setting("wakeword_max_gain", DEFAULT_MAX_GAIN))
    min_rms_for_gain = float(
        _runtime_setting("wakeword_min_rms_for_gain", DEFAULT_MIN_RMS_FOR_GAIN)
    )

    gain = 1.0
    if auto_gain and audio_rms >= min_rms_for_gain and 0.0 < audio_peak < target_peak:
        gain = min(max_gain, target_peak / audio_peak)
        frame = np.clip(frame * gain, -1.0, 1.0)

    pcm16 = (frame * np.iinfo(np.int16).max).astype(np.int16)
    return pcm16, audio_rms, audio_peak, gain, max_gain, target_peak


def _load_builtin_openwakeword_model(
    *,
    keyword: str | None,
    inference_framework: str,
    fallback_keyword: str | None,
) -> tuple[WakeWordModel, str, bool]:
    openwakeword, model_cls = _get_openwakeword()
    if openwakeword is None:
        raise RuntimeError("openwakeword is not installed")
    if model_cls is object and WakeWordModel is not object:
        model_cls = WakeWordModel

    requested_keywords = split_keywords(keyword)
    available = list_openwakeword_keywords(openwakeword)
    if not available:
        raise RuntimeError("No openwakeword models available.")

    available_map = {normalize_keyword(item): item for item in available}
    valid_keywords = [
        available_map[normalize_keyword(item)]
        for item in requested_keywords
        if normalize_keyword(item) in available_map
    ]

    used_fallback = bool(requested_keywords and not valid_keywords)
    if not valid_keywords:
        fallback = select_fallback_keyword(
            available,
            fallback_keyword=fallback_keyword,
        )
        if used_fallback:
            logger.warning(
                "Requested built-in wake word unavailable. Falling back to an available model.",
                extra={"event": "wakeword_asset_fallback", "reason": "builtin_keyword_unavailable"},
            )
        valid_keywords = [fallback]

    models_to_load: list[str] = valid_keywords
    active_label = ", ".join(valid_keywords)
    _ensure_builtin_keyword_resources(valid_keywords, inference_framework)

    wake_model = model_cls(
        wakeword_models=models_to_load,
        inference_framework=inference_framework,
        enable_speex_noise_suppression=False,  # disabled for Windows compatibility
    )
    wake_model._rex_stream_chunk_samples = _OPENWAKEWORD_STREAM_CHUNK_SAMPLES
    return wake_model, active_label, used_fallback


def load_wakeword_model(
    *,
    keyword: str | None = None,
    model_path: str | None = None,
    embedding_path: str | None = None,
    backend: str | None = None,
    fallback_to_builtin: bool | None = None,
    fallback_keyword: str | None = None,
) -> tuple[WakeWordModel | EmbeddingWakeWordModel, str]:
    model, selection = load_wakeword_model_with_metadata(
        keyword=keyword,
        model_path=model_path,
        embedding_path=embedding_path,
        backend=backend,
        fallback_to_builtin=fallback_to_builtin,
        fallback_keyword=fallback_keyword,
    )
    return model, selection.active_label


def _inspect_custom_asset(path: Path) -> str | None:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return "asset_missing_or_empty"
    except OSError:
        return "asset_unreadable"
    if not S_ISREG(info.st_mode) or info.st_size <= 0:
        return "asset_missing_or_empty"
    return None


def load_wakeword_model_with_metadata(
    *,
    keyword: str | None = None,
    model_path: str | None = None,
    embedding_path: str | None = None,
    backend: str | None = None,
    fallback_to_builtin: bool | None = None,
    fallback_keyword: str | None = None,
) -> tuple[WakeWordModel | EmbeddingWakeWordModel, WakeWordModelSelection]:
    resolved_backend, inference_framework = _normalize_backend(backend)
    fallback_to_builtin = (
        DEFAULT_FALLBACK_TO_BUILTIN if fallback_to_builtin is None else bool(fallback_to_builtin)
    )
    fallback_keyword = fallback_keyword or DEFAULT_FALLBACK_KEYWORD

    if resolved_backend in {"custom_onnx", "custom_embedding"}:
        is_onnx = resolved_backend == "custom_onnx"
        resolved_path = (
            resolve_custom_wakeword_model_path(keyword, model_path)
            if is_onnx
            else resolve_custom_wakeword_embedding_path(keyword, embedding_path)
        )
        selection = WakeWordModelSelection(
            requested_backend=resolved_backend,
            active_backend=resolved_backend,
            requested_phrase=keyword,
            active_label=resolved_path.stem,
            requested_model_path=model_path if is_onnx else None,
            resolved_model_path=str(resolved_path) if is_onnx else None,
            requested_embedding_path=embedding_path if not is_onnx else None,
            resolved_embedding_path=str(resolved_path) if not is_onnx else None,
            fallback_keyword=fallback_keyword,
        )
        reason = _inspect_custom_asset(resolved_path)
        if reason is None:
            try:
                if not is_onnx:
                    embedding = load_embedding(resolved_path)
                    return (
                        EmbeddingWakeWordModel(embedding, label=selection.active_label),
                        selection,
                    )
                openwakeword, model_cls = _get_openwakeword()
                if openwakeword is None:
                    raise RuntimeError("openwakeword is not installed")
                wake_model = model_cls(
                    wakeword_models=[str(resolved_path)],
                    inference_framework="onnx",
                    enable_speex_noise_suppression=False,
                )
                wake_model._rex_stream_chunk_samples = _OPENWAKEWORD_STREAM_CHUNK_SAMPLES
                return wake_model, selection
            except PermissionError:
                reason = "asset_unreadable"
            except (FileNotFoundError, NotADirectoryError):
                reason = "asset_missing_or_empty"
            except Exception:
                reason = "asset_load_failed"

        asset = "model" if is_onnx else "embedding"
        if reason == "asset_unreadable":
            message = f"Custom wake word {asset} file could not be accessed"
        elif reason == "asset_missing_or_empty":
            message = f"Custom wake word {asset} not found or empty"
        else:
            message = f"Custom wake word {asset} failed validation/load"
        if not fallback_to_builtin:
            if reason == "asset_unreadable":
                raise WakeWordAssetAccessError(message)
            raise RuntimeError(message)

        logger.warning(
            "%s. Falling back to built-in.",
            message,
            extra={"event": "wakeword_asset_fallback", "reason": reason},
        )
        fallback_model, fallback_label, _ = _load_builtin_openwakeword_model(
            keyword=fallback_keyword,
            inference_framework=inference_framework,
            fallback_keyword=fallback_keyword,
        )
        return fallback_model, replace(
            selection,
            active_backend="openwakeword",
            active_label=fallback_label,
            used_fallback=True,
            validation_error=reason,
        )

    wake_model, label, used_fallback = _load_builtin_openwakeword_model(
        keyword=keyword,
        inference_framework=inference_framework,
        fallback_keyword=fallback_keyword,
    )
    return wake_model, WakeWordModelSelection(
        requested_backend=resolved_backend,
        active_backend="openwakeword",
        requested_phrase=keyword,
        active_label=label,
        used_fallback=used_fallback,
        fallback_keyword=fallback_keyword,
        validation_error="builtin_keyword_unavailable" if used_fallback else None,
    )


def _predict_wakeword_frame(model: WakeWordModel, audio_frame) -> dict[str, float]:
    """Predict one Rex detection frame without losing native stream peaks."""
    chunk_samples = int(getattr(model, "_rex_stream_chunk_samples", 0) or 0)
    if chunk_samples <= 0 or int(audio_frame.size) <= chunk_samples:
        raw_predictions = model.predict(audio_frame)  # type: ignore[attr-defined]
        return {str(key): float(value) for key, value in raw_predictions.items()}

    predictions: dict[str, float] = {}
    for start in range(0, int(audio_frame.size), chunk_samples):
        chunk = audio_frame[start : start + chunk_samples]
        if int(chunk.size) < chunk_samples:
            chunk = np.pad(chunk, (0, chunk_samples - int(chunk.size)))
        chunk_predictions = model.predict(chunk)  # type: ignore[attr-defined]
        for key, value in chunk_predictions.items():
            label = str(key)
            score = float(value)
            predictions[label] = max(predictions.get(label, float("-inf")), score)
    return predictions


def detect_wakeword(
    model: WakeWordModel,
    audio_frame: np.ndarray,  # type: ignore[name-defined]
    *,
    threshold: float = 0.5,
) -> bool:
    """Run wakeword detection on an audio frame with debug logging."""
    return evaluate_wakeword(model, audio_frame, threshold=threshold).triggered


def evaluate_wakeword(
    model: WakeWordModel,
    audio_frame: np.ndarray,  # type: ignore[name-defined]
    *,
    threshold: float = 0.5,
) -> WakeWordDetectionResult:
    """Run wake-word detection and return score details for instrumentation."""
    if np is None:
        raise RuntimeError("numpy is required for wake word detection")
    logger.debug("Received audio frame: shape=%s, dtype=%s", audio_frame.shape, audio_frame.dtype)

    if audio_frame.ndim != 1:
        audio_frame = np.reshape(audio_frame, (-1,))
        logger.debug("Reshaped audio_frame to shape=%s", audio_frame.shape)

    applied_gain = 1.0
    audio_rms = 0.0
    audio_peak = 0.0
    gain_limit = 1.0
    target_peak = 0.0
    if audio_frame.dtype != np.int16:
        (
            audio_frame,
            audio_rms,
            audio_peak,
            applied_gain,
            gain_limit,
            target_peak,
        ) = _prepare_float_audio_for_detection(audio_frame)
        logger.debug(
            (
                "Converted audio_frame to int16 format "
                "(rms=%.6f peak=%.6f gain=%.2f max_gain=%.2f)"
            ),
            audio_rms,
            audio_peak,
            applied_gain,
            gain_limit,
        )
    else:
        int16_float = np.asarray(audio_frame, dtype=np.float32) / float(np.iinfo(np.int16).max)
        audio_rms, audio_peak = _audio_level(int16_float)

    predictions = _predict_wakeword_frame(model, audio_frame)
    predictions = {str(key): float(value) for key, value in predictions.items()}

    keyword: str | None = None
    confidence = 0.0
    if predictions:
        keyword, confidence = max(predictions.items(), key=lambda item: item[1])

    triggered = any(score >= threshold for score in predictions.values())
    if triggered:
        logger.debug("Wake word detected (threshold=%.2f)", threshold)
        reason = "confidence_met_threshold"
    else:
        logger.debug("No wake word detected (threshold=%.2f)", threshold)
        reason = "below_threshold"

    return WakeWordDetectionResult(
        triggered=triggered,
        threshold=threshold,
        predictions=predictions,
        confidence=confidence,
        keyword=keyword,
        reason=reason,
        audio_rms=audio_rms,
        audio_peak=audio_peak,
        effective_peak=min(audio_peak * applied_gain, 1.0) if audio_peak > 0.0 else 0.0,
        applied_gain=applied_gain,
        gain_limit=gain_limit,
        target_peak=target_peak,
    )


__all__ = [
    "WakeWordDetectionResult",
    "WakeWordModelSelection",
    "detect_wakeword",
    "evaluate_wakeword",
    "load_wakeword_model",
    "load_wakeword_model_with_metadata",
    "resolve_custom_wakeword_embedding_path",
    "resolve_custom_wakeword_model_path",
    "slugify_wakeword_phrase",
]
