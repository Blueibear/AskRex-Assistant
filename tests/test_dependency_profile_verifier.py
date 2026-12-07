"""Regression coverage for the executable profile verifier."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from rex import tts_utils


def _load_verifier():
    path = Path(__file__).resolve().parents[1] / "scripts" / "verify_dependency_profile.py"
    spec = importlib.util.spec_from_file_location("verify_dependency_profile", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_profile_verifier_has_exact_supported_release_sets() -> None:
    verifier = _load_verifier()

    assert verifier.PROFILE_VERSIONS == {
        "cpu": {
            "torch": "2.15.0",
            "torchvision": "0.29.2",
            "torchaudio": "2.11.1",
            "torchcodec": "0.17.0",
            "transformers": ">=5.22.2,<6.0",
            "coqui-tts": "0.28.0",
            "openai-whisper": ">=20230124",
        },
        "cuda132": {
            "torch": "2.15.0+cu132",
            "torchvision": "0.29.2+cu132",
            "torchaudio": "2.11.1+cu132",
            "torchcodec": "0.17.0+cu132",
            "transformers": ">=5.22.2,<6.0",
            "coqui-tts": "0.28.0",
            "openai-whisper": "20250625",
        },
        "electron_voice": {
            "torch": "2.15.0",
            "torchvision": "0.29.2",
            "torchaudio": "2.11.1",
            "openai-whisper": "20250625",
            "openwakeword": "0.6.0",
            "scipy": "1.15.3",
            "onnxruntime": "1.22.0",
            "scikit-learn": "1.6.1",
        },
    }


def test_profile_verifier_accepts_local_version_suffixes() -> None:
    verifier = _load_verifier()

    assert verifier._matches_version("2.15.0+cpu", "2.15.0")
    assert verifier._matches_version("2.15.0+cu132", "2.15.0+cu132")
    assert not verifier._matches_version("2.15.0+cpu", "2.15.0+cu132")


def test_profile_verifier_enforces_transformers_security_range() -> None:
    verifier = _load_verifier()

    assert verifier._matches_version("5.22.2", ">=5.22.2,<6.0")
    assert not verifier._matches_version("5.22.1", ">=5.22.2,<6.0")
    assert not verifier._matches_version("6.0.0", ">=5.22.2,<6.0")
    assert verifier._matches_version("20250625", ">=20230124")
    assert not verifier._matches_version("20230123", ">=20230124")


@pytest.mark.parametrize(
    ("profile", "cuda_version", "broken_stage"),
    [
        ("electron_voice", None, None),
        ("electron_voice", "13.2", "build"),
        ("cpu", None, None),
        ("cpu", None, "whisper"),
        ("cpu", None, "restricted_load"),
        ("cuda132", "13.2", None),
    ],
)
def test_profile_runs_its_runtime_smoke(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    cuda_version: str | None,
    broken_stage: str | None,
) -> None:
    verifier = _load_verifier()
    expected = verifier.PROFILE_VERSIONS[profile]
    calls: list[str] = []

    class XttsConfig:
        pass

    class FakeTensor:
        def __init__(self, shape: tuple[int, ...] = ()) -> None:
            self.shape = shape

        def sum(self) -> FakeTensor:
            return self

        def all(self) -> bool:
            return True

        def item(self) -> float:
            return 3.0

    torch = ModuleType("torch")
    torch.__version__ = expected["torch"]
    torch.version = SimpleNamespace(cuda=cuda_version)

    def tensor(_: object) -> FakeTensor:
        return FakeTensor()

    def zeros(shape: tuple[int, ...]) -> FakeTensor:
        return FakeTensor((shape,) if isinstance(shape, int) else tuple(shape))

    torch.tensor = tensor
    torch.zeros = zeros
    torch.isfinite = lambda tensor: tensor
    torch.equal = lambda left, right: left is right
    checkpoint = {}
    verify_load_options = {"weights_only": True, "map_location": "cpu"}
    torch.save = lambda value, stream: checkpoint.update(value)

    def load(stream, **options):
        assert stream.tell() == 0
        assert options == verify_load_options
        calls.append("restricted_load")
        if profile != "electron_voice":
            assert checkpoint["config_class"] is XttsConfig
        if broken_stage == "restricted_load":
            raise RuntimeError("restricted load failed")
        return checkpoint

    torch.load = load

    torchvision = ModuleType("torchvision")
    torchvision.__version__ = expected["torchvision"]
    torchvision.transforms = ModuleType("torchvision.transforms")
    torchvision.transforms.functional = ModuleType("torchvision.transforms.functional")

    def resize(_: FakeTensor, shape: list[int]) -> FakeTensor:
        return FakeTensor((3, *shape))

    torchvision.transforms.functional.resize = resize

    torchaudio = ModuleType("torchaudio")
    torchaudio.__version__ = expected["torchaudio"]
    torchaudio.functional = ModuleType("torchaudio.functional")

    def resample(_: FakeTensor, __: int, ___: int) -> FakeTensor:
        return FakeTensor((1, 8))

    torchaudio.functional.resample = resample

    modules = {
        "torch": torch,
        "torchvision": torchvision,
        "torchaudio": torchaudio,
    }
    for name in (
        "imageio_ffmpeg",
        "openwakeword",
        "sounddevice",
        "soundfile",
        "whisper",
        "onnxruntime",
        "scipy",
        "sklearn",
        "TTS.tts.configs.xtts_config",
        "TTS.tts.layers.xtts.stream_generator",
    ):
        modules[name] = ModuleType(name)
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    class TTS:
        pass

    modules["TTS.tts.configs.xtts_config"].XttsConfig = XttsConfig
    modules["TTS.tts.configs.xtts_config"].XttsAudioConfig = type("XttsAudioConfig", (), {})
    modules["TTS.tts.layers.xtts.stream_generator"].NewGenerationMixin = type("Mixin", (), {})

    def log_mel_spectrogram(audio: FakeTensor) -> FakeTensor:
        assert audio.shape == (16_000,)
        calls.append("whisper")
        return FakeTensor((0 if broken_stage == "whisper" else 80, 100))

    modules["whisper"].log_mel_spectrogram = log_mel_spectrogram

    def get_tts_engine(engine: str) -> type:
        assert engine == "xtts"
        calls.append("restricted_setup")
        return TTS

    monkeypatch.setattr(tts_utils, "get_tts_engine", get_tts_engine)
    monkeypatch.setattr(tts_utils, "verify_xtts_audio_decoder", lambda: calls.append("decode"))

    def version(package: str) -> str:
        actual_versions = {"transformers": "5.22.2", "openai-whisper": "20250625"}
        return actual_versions[package] if package in actual_versions else expected[package]

    monkeypatch.setattr(verifier.metadata, "version", version)

    errors = {
        "build": "CUDA build differs",
        "whisper": "Whisper synthetic audio smoke failed",
        "restricted_load": "restricted load failed",
    }
    if broken_stage:
        with pytest.raises(RuntimeError, match=errors[broken_stage]):
            verifier.verify(profile)
        return

    assert verifier.verify(profile) == {package: version(package) for package in expected}
    assert "whisper" in calls
    assert "restricted_load" in calls
    if profile != "electron_voice":
        assert calls.index("restricted_setup") < calls.index("restricted_load")
        assert "decode" in calls
