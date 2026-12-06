"""Embedding helpers for custom wake words."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import numpy as np
else:
    try:  # pragma: no cover - optional dependency
        import numpy as np
    except Exception:  # pragma: no cover - optional dependency
        np = None

_torch: ModuleType | None = None
try:  # pragma: no cover - optional dependency
    import torch as torch_module

    _torch = torch_module
except Exception:  # pragma: no cover - optional dependency
    pass

DEFAULT_EMBEDDING_BINS = 128


def compute_embedding(audio_frame: np.ndarray, *, bins: int = DEFAULT_EMBEDDING_BINS) -> np.ndarray:
    if np is None:
        raise RuntimeError("numpy is required for embedding computation")
    audio = np.asarray(audio_frame, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        return np.zeros(bins, dtype=np.float32)

    spectrum = np.abs(np.fft.rfft(audio))
    if spectrum.size == 0:
        return np.zeros(bins, dtype=np.float32)

    spectrum = np.log1p(spectrum)
    x_old = np.linspace(0, 1, spectrum.size, endpoint=True)
    x_new = np.linspace(0, 1, bins, endpoint=True)
    resized = np.interp(x_new, x_old, spectrum).astype(np.float32)

    norm = np.linalg.norm(resized)
    if norm > 0:
        resized = resized / norm
    return cast("np.ndarray", resized)


def _numpy_array_safe_globals() -> list[Any]:
    """The numpy pickle globals of a plain array, and nothing executable."""
    if np is None:
        return []
    multiarray = getattr(getattr(np, "core", None), "multiarray", None)
    reconstruct = getattr(multiarray, "_reconstruct", None)
    allowed: list[Any] = [np.ndarray, np.dtype, type(np.dtype(np.float32))]
    if reconstruct is not None:
        allowed.append(reconstruct)
    return allowed


def _safe_torch_load(path: Path) -> Any:
    """Load with torch's restricted unpickler only.

    Tensors and plain containers load directly.  Legacy embeddings saved as a
    pickled numpy float32 array are allowed through an explicit allowlist of
    numpy's array-reconstruction globals; any other global is refused.
    """
    torch = _torch
    if torch is None:
        raise RuntimeError("torch is not available")
    try:
        return torch.load(path, map_location="cpu", weights_only=True)
    except Exception:
        safe_globals = getattr(getattr(torch, "serialization", None), "safe_globals", None)
        if safe_globals is None:
            raise
        with safe_globals(_numpy_array_safe_globals()):
            return torch.load(path, map_location="cpu", weights_only=True)


def load_embedding(path: str | Path) -> np.ndarray:
    if np is None:
        raise RuntimeError("numpy is required to load embedding files")

    if _torch is not None:
        try:
            # Never unpickle arbitrary objects: a custom wake-word asset is
            # untrusted input, and unrestricted unpickling would execute code
            # embedded in the file.
            data: Any = _safe_torch_load(Path(path))
            if isinstance(data, dict) and "embedding" in data:
                data = data["embedding"]

            if hasattr(data, "detach"):
                data = data.detach()

            if hasattr(data, "cpu"):
                data = data.cpu()

            if hasattr(data, "numpy"):
                array = data.numpy()
            else:
                array = np.asarray(data)

            array = np.asarray(array, dtype=np.float32).reshape(-1)
            norm = np.linalg.norm(array)
            if norm > 0:
                array = array / norm
            return cast("np.ndarray", array)
        except Exception:
            pass  # fall through to numpy fallback

    # numpy fallback (torch absent or torch load failed, e.g. file saved with np.save)
    with open(path, "rb") as f:
        array = np.load(f, allow_pickle=False).astype(np.float32).reshape(-1)
    norm = np.linalg.norm(array)
    if norm > 0:
        array = array / norm
    return cast("np.ndarray", array)


def save_embedding(path: str | Path, embedding: np.ndarray) -> None:
    if np is None:
        raise RuntimeError("numpy is required to save embedding files")

    if _torch is not None:
        # Save a plain float32 tensor so loading never needs numpy globals.
        array = np.ascontiguousarray(np.asarray(embedding, dtype=np.float32))
        _torch.save(_torch.from_numpy(array), Path(path))
    else:
        with open(path, "wb") as f:
            np.save(f, embedding)
