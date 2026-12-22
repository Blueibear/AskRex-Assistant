from __future__ import annotations

import logging
import sys
import types
from pathlib import Path

import pytest

from rex.assistant_errors import WakeWordError
from rex.wakeword import assets as wake_assets
from rex.wakeword import listener as wake_listener
from rex.wakeword import utils as wake_utils


class FailingWakeModel:
    def __init__(self, *args, **kwargs):  # noqa: D401, ANN002, ANN003 - third-party-like signature
        raise RuntimeError("bad model")


@pytest.mark.unit
def test_invalid_custom_onnx_falls_back_when_enabled(tmp_path, monkeypatch, caplog):
    model_path = tmp_path / "wake_words" / "hey_rex" / "model.onnx"
    model_path.parent.mkdir(parents=True, exist_ok=True)
    model_path.write_bytes(b"broken")

    monkeypatch.setattr(
        wake_utils,
        "resolve_custom_wakeword_model_path",
        lambda phrase, model_path_arg=None: model_path,
    )
    monkeypatch.setattr(wake_utils, "_get_openwakeword", lambda: (object(), FailingWakeModel))
    monkeypatch.setattr(
        wake_utils,
        "_load_builtin_openwakeword_model",
        lambda **kwargs: ("builtin-model", "hey jarvis", False),
    )

    with caplog.at_level(logging.WARNING):
        model, selection = wake_utils.load_wakeword_model_with_metadata(
            keyword="private phrase",
            backend="custom_onnx",
            fallback_to_builtin=True,
            fallback_keyword="hey jarvis",
        )

    assert model == "builtin-model"
    assert selection.active_backend == "openwakeword"
    assert selection.used_fallback is True
    assert selection.validation_error == "asset_load_failed"
    records = repr([vars(record) for record in caplog.records])
    assert "wakeword_asset_fallback" in records
    assert "bad model" not in records
    assert "private phrase" not in records
    assert str(model_path) not in caplog.text


@pytest.mark.unit
def test_listener_startup_diagnostics_omit_custom_asset_details(tmp_path, monkeypatch, caplog):
    model_path = tmp_path / "private-model.onnx"
    model_path.write_bytes(b"invalid")
    monkeypatch.setattr(wake_utils, "_get_openwakeword", lambda: (object(), FailingWakeModel))
    monkeypatch.setattr(
        wake_utils,
        "_load_builtin_openwakeword_model",
        lambda **kwargs: (object(), "hey jarvis", False),
    )

    with caplog.at_level(logging.INFO):
        wake_listener.build_default_detector(
            sample_rate=16000,
            chunk_duration=1.0,
            threshold=0.2,
            keyword="private phrase",
            model_path=str(model_path),
            backend="custom_onnx",
            fallback_to_builtin=True,
        )

    ready = next(
        vars(record)
        for record in caplog.records
        if getattr(record, "event", None) == "wakeword_detector_instance_ready"
    )
    assert ready["requested_backend"] == "custom_onnx"
    assert ready["backend"] == "openwakeword"
    assert ready["used_fallback"] is True
    assert ready["validation_error"] == "asset_load_failed"
    records = repr([vars(record) for record in caplog.records])
    assert "private-model.onnx" not in records
    assert "private phrase" not in records


@pytest.mark.unit
@pytest.mark.parametrize("backend", ["custom_onnx", "custom_embedding"])
@pytest.mark.parametrize("allow_fallback", [True, False])
def test_listener_handles_unreadable_custom_asset(
    tmp_path, monkeypatch, caplog, backend, allow_fallback
):
    private_path = tmp_path / "private-asset"
    resolver = (
        "resolve_custom_wakeword_model_path"
        if backend == "custom_onnx"
        else "resolve_custom_wakeword_embedding_path"
    )
    monkeypatch.setattr(wake_utils, resolver, lambda *_: private_path)
    monkeypatch.setattr(
        wake_utils, "_load_builtin_openwakeword_model", lambda **_: (object(), "hey jarvis", False)
    )
    stat = Path.stat

    def inaccessible(path, *args, **kwargs):
        if path == private_path:
            raise PermissionError("private provider error")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", inaccessible)
    events = []
    options = {
        "sample_rate": 16000,
        "chunk_duration": 1.0,
        "backend": backend,
        "fallback_to_builtin": allow_fallback,
        "keyword": "private phrase",
        "event_callback": events.append,
    }
    if not allow_fallback:
        with pytest.raises(WakeWordError, match="could not be accessed") as error:
            wake_listener.build_default_detector(**options)
        assert error.value.__context__ is None
        assert events == []
        return

    with caplog.at_level(logging.INFO):
        wake_listener.build_default_detector(**options)
    assert events[-1]["extra"] == {
        "event": "wakeword_detector_selected",
        "backend": "openwakeword",
        "fallback_reason": "asset_unreadable",
    }
    diagnostics = repr([events, [vars(record) for record in caplog.records]])
    assert "private phrase" not in diagnostics
    assert "private provider error" not in diagnostics
    assert str(private_path) not in diagnostics


@pytest.mark.unit
def test_install_custom_embedding_asset_copies_and_writes_phrase(tmp_path, monkeypatch):
    source = tmp_path / "source.pt"
    source.write_bytes(b"embedding")
    target = tmp_path / "wake_words" / "hey_rex" / "embedding.pt"

    monkeypatch.setattr(
        wake_assets,
        "resolve_custom_wakeword_embedding_path",
        lambda phrase, target_path=None: target,
    )
    monkeypatch.setattr(
        wake_assets,
        "load_wakeword_model_with_metadata",
        lambda **kwargs: (
            object(),
            wake_utils.WakeWordModelSelection(
                requested_backend="custom_embedding",
                active_backend="custom_embedding",
                requested_phrase="hey rex",
                active_label="embedding",
                resolved_embedding_path=str(target),
            ),
        ),
    )

    result = wake_assets.install_custom_wakeword_asset(
        backend="custom_embedding",
        phrase="hey rex",
        source_path=str(source),
    )

    assert result["ok"] is True
    assert target.read_bytes() == b"embedding"
    assert (target.parent / "phrase.txt").read_text(encoding="utf-8") == "hey rex"


@pytest.mark.unit
def test_create_openwakeword_model_asset_writes_default_target(tmp_path, monkeypatch):
    target = tmp_path / "wake_words" / "hey_rex" / "model.onnx"

    class DummyRecorder:
        def __init__(self, backend):  # noqa: D401, ANN001 - third-party-like signature
            assert backend == "onnx"

        def record_wakeword(self, phrase, destination):
            assert phrase == "hey rex"
            with open(destination, "wb") as fh:
                fh.write(b"onnx")

    dummy_openwakeword = types.SimpleNamespace(Model=DummyRecorder)
    monkeypatch.setitem(sys.modules, "openwakeword", dummy_openwakeword)
    monkeypatch.setattr(
        wake_assets,
        "resolve_custom_wakeword_model_path",
        lambda phrase, target_path=None: target,
    )
    monkeypatch.setattr(
        wake_assets,
        "load_wakeword_model_with_metadata",
        lambda **kwargs: (
            object(),
            wake_utils.WakeWordModelSelection(
                requested_backend="custom_onnx",
                active_backend="custom_onnx",
                requested_phrase="hey rex",
                active_label="model",
                resolved_model_path=str(target),
            ),
        ),
    )

    result = wake_assets.create_openwakeword_model_asset(phrase="hey rex")

    assert result["ok"] is True
    assert target.read_bytes() == b"onnx"
    assert (target.parent / "phrase.txt").read_text(encoding="utf-8") == "hey rex"
