"""XTTS generation cache keyword adapter for Transformers 5.24 and later.

Synthetic stand-ins only. The real coqui-tts 0.28 and Transformers 5.24.0 run is
recorded separately as revision-bound component evidence.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock, patch

import pytest


def _inference_module(*, accepts_cache: bool = False) -> types.ModuleType:
    """A module shaped like TTS.tts.layers.xtts.gpt_inference with a recording forward."""
    module = types.ModuleType("TTS.tts.layers.xtts.gpt_inference")

    if accepts_cache:

        def forward(self, input_ids=None, cache=None, **kwargs):
            return ("native", cache)

    else:

        def forward(self, input_ids=None, past_key_values=None, attention_mask=None, **kwargs):
            # Mirrors coqui-tts 0.28: unknown keywords are accepted and ignored.
            return {"past_key_values": past_key_values, "ignored": sorted(kwargs)}

    module.GPT2InferenceModel = type("GPT2InferenceModel", (), {"forward": forward})
    return module


def _apply(module: types.ModuleType, *, tts_installed: bool = True) -> bool:
    from rex.tts_utils import apply_xtts_generation_compat

    spec = MagicMock() if tts_installed else None
    with patch("rex.tts_utils.find_spec", return_value=spec):
        with patch.dict(sys.modules, {module.__name__: module}):
            return apply_xtts_generation_compat()


def test_cache_keyword_reaches_the_coqui_past_key_values_parameter():
    module = _inference_module()
    original = module.GPT2InferenceModel.forward

    assert _apply(module) is True
    model = module.GPT2InferenceModel()
    cache = object()
    result = model.forward(input_ids="ids", cache=cache, attention_mask="mask")

    assert result == {"past_key_values": cache, "ignored": []}
    assert module.GPT2InferenceModel.forward is not original
    assert module.GPT2InferenceModel.forward.__wrapped__ is original


def test_older_transformers_calls_are_unchanged():
    module = _inference_module()
    assert _apply(module) is True
    model = module.GPT2InferenceModel()
    cache = object()

    assert model.forward(input_ids="ids", past_key_values=cache) == {
        "past_key_values": cache,
        "ignored": [],
    }
    assert model.forward(input_ids="ids") == {"past_key_values": None, "ignored": []}


def test_two_caches_are_refused_rather_than_one_silently_winning():
    module = _inference_module()
    assert _apply(module) is True
    model = module.GPT2InferenceModel()

    with pytest.raises(ValueError, match="two key-value caches"):
        model.forward(input_ids="ids", past_key_values=object(), cache=object())
    with pytest.raises(ValueError, match="two key-value caches"):
        model.forward("ids", object(), cache=object())


def test_adapter_is_installed_once():
    module = _inference_module()
    assert _apply(module) is True
    installed = module.GPT2InferenceModel.forward

    assert _apply(module) is True
    assert module.GPT2InferenceModel.forward is installed


def test_a_forward_that_already_accepts_cache_is_left_alone():
    module = _inference_module(accepts_cache=True)
    original = module.GPT2InferenceModel.forward

    assert _apply(module) is True
    assert module.GPT2InferenceModel.forward is original


def test_missing_coqui_package_reports_unavailable_without_patching():
    module = _inference_module()
    original = module.GPT2InferenceModel.forward

    assert _apply(module, tts_installed=False) is False
    assert module.GPT2InferenceModel.forward is original


def test_missing_inference_module_reports_unavailable():
    from rex.tts_utils import apply_xtts_generation_compat

    with patch("rex.tts_utils.find_spec", return_value=MagicMock()):
        with patch.dict(sys.modules, {"TTS.tts.layers.xtts.gpt_inference": None}):
            assert apply_xtts_generation_compat() is False


def test_restricted_loader_installs_the_adapter_after_safe_globals():
    from rex import tts_utils

    calls: list[str] = []
    api = types.ModuleType("TTS.api")
    api.TTS = type("TTS", (), {})
    with (
        patch.object(tts_utils, "find_spec", return_value=MagicMock()),
        patch.object(
            tts_utils, "apply_xtts_safe_globals", side_effect=lambda: calls.append("safe") or True
        ),
        patch.object(
            tts_utils,
            "apply_xtts_generation_compat",
            side_effect=lambda: calls.append("generation") or True,
        ),
        patch.dict(sys.modules, {"TTS.api": api}),
    ):
        assert tts_utils.get_tts_engine("xtts") is api.TTS

    assert calls == ["safe", "generation"]


def test_restricted_loader_refuses_before_the_adapter_when_safe_globals_fail():
    from rex import tts_utils

    adapter = MagicMock(return_value=True)
    with (
        patch.object(tts_utils, "find_spec", return_value=MagicMock()),
        patch.object(tts_utils, "apply_xtts_safe_globals", return_value=False),
        patch.object(tts_utils, "apply_xtts_generation_compat", adapter),
    ):
        with pytest.raises(RuntimeError, match="checkpoint loading is unavailable"):
            tts_utils.get_tts_engine("xtts")

    adapter.assert_not_called()
