"""Tests for US-302: XTTS PyTorch 2.6 safe-globals allowlist."""

from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# apply_xtts_safe_globals
# ---------------------------------------------------------------------------


def test_apply_xtts_safe_globals_returns_false_when_tts_not_installed():
    """Returns False when Coqui TTS is not installed."""
    from rex.tts_utils import apply_xtts_safe_globals

    with patch("rex.tts_utils.find_spec", return_value=None):
        result = apply_xtts_safe_globals()

    assert result is False


def test_apply_xtts_safe_globals_returns_false_when_torch_not_installed():
    """Returns False when torch is not installed."""
    from rex.tts_utils import apply_xtts_safe_globals

    def _fake_find_spec(name: str) -> object:
        if name == "torch":
            return None
        return MagicMock()

    with patch("rex.tts_utils.find_spec", side_effect=_fake_find_spec):
        result = apply_xtts_safe_globals()

    assert result is False


def _fake_xtts_modules(*, drop: tuple[str, str] | None = None, shared_audio: bool = False):
    """Synthetic TTS modules holding plain classes with the reviewed qualified names."""
    import types

    def cls(module: str, name: str) -> type:
        return type(name, (), {"__module__": module})

    configs = types.ModuleType("TTS.tts.configs.xtts_config")
    models = types.ModuleType("TTS.tts.models.xtts")
    shared = types.ModuleType("TTS.config.shared_configs")
    configs.XttsConfig = cls(configs.__name__, "XttsConfig")
    configs.XttsArgs = cls(configs.__name__, "XttsArgs")
    configs.XttsAudioConfig = cls(configs.__name__, "XttsAudioConfig")
    models.XttsArgs = configs.XttsArgs if shared_audio else cls(models.__name__, "XttsArgs")
    models.XttsAudioConfig = (
        configs.XttsAudioConfig if shared_audio else cls(models.__name__, "XttsAudioConfig")
    )
    shared.BaseDatasetConfig = cls(shared.__name__, "BaseDatasetConfig")
    modules = {module.__name__: module for module in (configs, models, shared)}
    if drop is not None:
        delattr(modules[drop[0]], drop[1])
    return modules


def _register_with(modules: dict) -> tuple[bool, list]:
    from rex.tts_utils import apply_xtts_safe_globals

    mock_torch = MagicMock()
    registered: list[list] = []
    mock_torch.serialization.add_safe_globals.side_effect = registered.append
    with patch("rex.tts_utils.find_spec", return_value=MagicMock()):
        with patch.dict(sys.modules, {"torch": mock_torch, **modules}):
            result = apply_xtts_safe_globals()
    return result, registered


def test_apply_xtts_safe_globals_registers_the_exact_reviewed_checkpoint_classes():
    """The maintained xtts_v2 checkpoint needs XttsArgs, XttsAudioConfig and BaseDatasetConfig."""
    result, registered = _register_with(_fake_xtts_modules())

    assert result is True
    [classes] = registered
    names = sorted(
        item[1] if isinstance(item, tuple) else f"{item.__module__}.{item.__name__}"
        for item in classes
    )
    assert names == [
        "TTS.config.shared_configs.BaseDatasetConfig",
        "TTS.tts.configs.xtts_config.XttsArgs",
        "TTS.tts.configs.xtts_config.XttsAudioConfig",
        "TTS.tts.configs.xtts_config.XttsConfig",
        "TTS.tts.models.xtts.XttsArgs",
        "TTS.tts.models.xtts.XttsAudioConfig",
    ]


def test_apply_xtts_safe_globals_binds_reexported_classes_to_both_serialized_names():
    modules = _fake_xtts_modules(shared_audio=True)
    result, registered = _register_with(modules)
    assert result is True
    [classes] = registered
    by_name = {
        item[1] if isinstance(item, tuple) else f"{item.__module__}.{item.__name__}": (
            item[0] if isinstance(item, tuple) else item
        )
        for item in classes
    }
    configs = modules["TTS.tts.configs.xtts_config"]
    for name in ("XttsArgs", "XttsAudioConfig"):
        assert by_name[f"TTS.tts.configs.xtts_config.{name}"] is getattr(configs, name)
        assert by_name[f"TTS.tts.models.xtts.{name}"] is getattr(configs, name)


def test_apply_xtts_safe_globals_registers_nothing_if_any_reviewed_class_is_missing():
    """All or nothing: a partial allowlist would only defer the failure to the load."""
    result, registered = _register_with(
        _fake_xtts_modules(drop=("TTS.tts.models.xtts", "XttsArgs"))
    )
    assert result is False
    assert registered == []


def test_initialize_xtts_refuses_to_load_without_the_reviewed_allowlist(monkeypatch):
    """XTTS init fails closed with a specific error and never constructs the engine."""
    import rex.voice_loop as voice_facade
    from rex.voice_loop import TextToSpeech

    constructed: list[object] = []

    def _engine(*args, **kwargs):
        constructed.append((args, kwargs))
        raise AssertionError("XTTS must not load without the reviewed allowlist")

    tts = TextToSpeech.__new__(TextToSpeech)
    tts._tts = None
    monkeypatch.setattr(voice_facade, "_lazy_import_tts", lambda: _engine)
    monkeypatch.setattr("rex.tts_utils.apply_xtts_safe_globals", lambda: False)

    assert tts._initialize_xtts() is False
    assert tts._xtts_init_error == "XTTSSafeLoadUnavailable"
    assert constructed == []


def test_apply_xtts_safe_globals_called_before_torch_load_in_initialize_xtts():
    """apply_xtts_safe_globals is imported and called inside _initialize_xtts."""
    import inspect

    from rex.voice_loop import TextToSpeech

    source = inspect.getsource(TextToSpeech._initialize_xtts)
    assert (
        "apply_xtts_safe_globals" in source
    ), "_initialize_xtts must call apply_xtts_safe_globals() before loading the model"


# ---------------------------------------------------------------------------
# get_tts_engine
# ---------------------------------------------------------------------------


def test_get_tts_engine_raises_import_error_when_tts_not_installed():
    """Raises ImportError with a clear message when TTS is not installed."""
    from rex.tts_utils import get_tts_engine

    with patch("rex.tts_utils.find_spec", return_value=None):
        try:
            get_tts_engine("xtts")
            raise AssertionError("Expected ImportError was not raised")
        except ImportError as exc:
            assert "Coqui TTS" in str(exc) or "TTS" in str(
                exc
            ), f"ImportError message should mention TTS, got: {exc}"


def test_get_tts_engine_raises_value_error_for_unknown_engine():
    """Raises ValueError for unrecognised engine names."""
    from rex.tts_utils import get_tts_engine

    try:
        get_tts_engine("unknown_engine_xyz")
        raise AssertionError("Expected ValueError was not raised")
    except ValueError as exc:
        assert "unknown_engine_xyz" in str(exc)


def test_get_tts_engine_xtts_returns_tts_class_when_installed():
    """Returns TTS class when Coqui TTS is available."""
    from rex.tts_utils import get_tts_engine

    mock_tts_class = MagicMock(name="TTS")
    mock_api_module = MagicMock()
    mock_api_module.TTS = mock_tts_class

    with patch("rex.tts_utils.find_spec", return_value=MagicMock()):
        with patch("rex.tts_utils.apply_xtts_safe_globals", return_value=True):
            with patch.dict(
                sys.modules,
                {
                    "TTS": MagicMock(),
                    "TTS.api": mock_api_module,
                },
            ):
                result = get_tts_engine("xtts")

    assert result is mock_tts_class


def test_get_tts_engine_calls_apply_xtts_safe_globals():
    """get_tts_engine calls apply_xtts_safe_globals before returning."""
    from rex.tts_utils import get_tts_engine

    mock_api_module = MagicMock()
    mock_api_module.TTS = MagicMock()

    safe_globals_called: list[bool] = []

    def _track_call() -> bool:
        safe_globals_called.append(True)
        return True

    with patch("rex.tts_utils.find_spec", return_value=MagicMock()):
        with patch("rex.tts_utils.apply_xtts_safe_globals", side_effect=_track_call):
            with patch.dict(
                sys.modules,
                {
                    "TTS": MagicMock(),
                    "TTS.api": mock_api_module,
                },
            ):
                get_tts_engine("xtts")

    assert safe_globals_called, "apply_xtts_safe_globals was not called by get_tts_engine"


def test_apply_xtts_safe_globals_in_tts_utils_public_api():
    """apply_xtts_safe_globals and get_tts_engine are exported in __all__."""
    from rex import tts_utils

    assert "apply_xtts_safe_globals" in tts_utils.__all__
    assert "get_tts_engine" in tts_utils.__all__
