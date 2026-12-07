"""SEC-REPO: custom wake-word embeddings are never loaded with arbitrary unpickling.

The standard suite has no torch, so a recording stand-in checks the call
contract here.  Real torch 2.7.1 behavior (a malicious pickle is refused, a
legacy numpy-array file and a tensor file load) is exercised by
``Runtime-Sandbox/continuation-20261121b/wakeword_embedding_real_torch.py``
in an isolated torch environment and recorded in the validation report.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

import rex.wakeword.embedding as embedding


class _Tensor:
    def __init__(self, array: np.ndarray) -> None:
        self._array = array

    def detach(self):
        return self

    def cpu(self):
        return self

    def numpy(self) -> np.ndarray:
        return self._array


class _FakeTorch:
    """Records load/save calls; refuses anything but weights_only=True."""

    def __init__(self, *, first_load_fails: bool = False) -> None:
        self.loads: list[dict] = []
        self.saved: list[object] = []
        self.allowlists: list[list] = []
        self.first_load_fails = first_load_fails
        self.serialization = self

    def load(self, path, map_location=None, weights_only=None):
        self.loads.append({"weights_only": weights_only, "in_allowlist": bool(self.allowlists)})
        if weights_only is not True:
            raise AssertionError("arbitrary unpickling must never be requested")
        if self.first_load_fails and len(self.loads) == 1:
            raise RuntimeError("Weights only load failed: unsupported global")
        return {"embedding": _Tensor(np.array([3.0, 4.0], dtype=np.float32))}

    @contextmanager
    def safe_globals(self, allowed):
        self.allowlists.append(list(allowed))
        try:
            yield
        finally:
            pass

    def from_numpy(self, array):
        return _Tensor(array)

    def save(self, obj, path):
        self.saved.append(obj)
        Path(path).write_bytes(b"tensor")


def test_load_uses_only_the_restricted_unpickler(monkeypatch, tmp_path) -> None:
    fake = _FakeTorch()
    monkeypatch.setattr(embedding, "_torch", fake)
    path = tmp_path / "wake.pt"
    path.write_bytes(b"ignored")
    vector = embedding.load_embedding(path)
    assert [call["weights_only"] for call in fake.loads] == [True]
    assert np.allclose(vector, [0.6, 0.8])


def test_legacy_numpy_files_retry_with_a_numpy_only_allowlist(monkeypatch, tmp_path) -> None:
    fake = _FakeTorch(first_load_fails=True)
    monkeypatch.setattr(embedding, "_torch", fake)
    path = tmp_path / "legacy.pt"
    path.write_bytes(b"ignored")
    embedding.load_embedding(path)
    assert [call["weights_only"] for call in fake.loads] == [True, True]
    assert fake.loads[1]["in_allowlist"] is True
    allowed = fake.allowlists[0]
    assert np.ndarray in allowed and np.dtype in allowed
    assert all(getattr(item, "__module__", "").startswith("numpy") for item in allowed)


def test_save_writes_a_plain_float32_tensor(monkeypatch, tmp_path) -> None:
    fake = _FakeTorch()
    monkeypatch.setattr(embedding, "_torch", fake)
    embedding.save_embedding(tmp_path / "out.pt", np.array([1, 2, 3], dtype=np.float64))
    saved = fake.saved[0]
    assert isinstance(saved, _Tensor) and saved.numpy().dtype == np.float32


def test_no_weights_only_false_remains_in_rex() -> None:
    root = Path(embedding.__file__).resolve().parents[1]
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "weights_only=False" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []


def test_without_torch_numpy_files_load_without_pickle(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(embedding, "_torch", None)
    path = tmp_path / "wake.npy"
    with path.open("wb") as handle:
        np.save(handle, np.array([0.0, 2.0], dtype=np.float32))
    assert np.allclose(embedding.load_embedding(path), [0.0, 1.0])
    pickled = tmp_path / "pickled.npy"
    with pickled.open("wb") as handle:
        np.save(handle, np.array([object()], dtype=object), allow_pickle=True)
    with pytest.raises(ValueError):
        embedding.load_embedding(pickled)
