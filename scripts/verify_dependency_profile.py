"""Verify an installed AskRex ML or managed Voice profile without downloading models.

Run this only after resolving one of the pinned dependency profiles into an
isolated Python 3.11 environment.  It deliberately checks the distributions
that are *actually installed*, then exercises imports and small in-memory
operations across the torch companion packages.  The managed Electron Voice
profile also checks its packaged voice imports. It does not claim CUDA hardware
acceptance, audio-device acceptance, or model-inference acceptance.
"""

from __future__ import annotations

import argparse
from importlib import metadata
from io import BytesIO

from packaging.specifiers import SpecifierSet
from packaging.version import Version

PROFILE_VERSIONS = {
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


def _base_version(version: str) -> str:
    return version.split("+", 1)[0]


def _matches_version(actual: str, expected: str) -> bool:
    if expected.startswith(">="):
        return Version(actual) in SpecifierSet(expected)
    if "+" in expected:
        return Version(actual) == Version(expected)
    return _base_version(actual) == expected


def verify(profile: str) -> dict[str, str]:
    """Fail closed unless the resolved profile imports and operates together."""
    expected = PROFILE_VERSIONS[profile]
    actual = {package: metadata.version(package) for package in expected}
    mismatches = {
        package: (actual[package], version)
        for package, version in expected.items()
        if not _matches_version(actual[package], version)
    }
    if mismatches:
        raise RuntimeError(f"resolved dependency versions do not match {profile}: {mismatches}")

    import torch
    import torchaudio
    import torchvision
    import whisper

    xtts_config: type | None = None
    if profile != "electron_voice":
        from TTS.tts.configs.xtts_config import XttsAudioConfig, XttsConfig
        from TTS.tts.layers.xtts.stream_generator import NewGenerationMixin

        from rex.tts_utils import get_tts_engine

        tts_class = get_tts_engine("xtts")
        if not all(
            isinstance(item, type)
            for item in (tts_class, XttsConfig, XttsAudioConfig, NewGenerationMixin)
        ):
            raise RuntimeError("Coqui XTTS import smoke failed")
        xtts_config = XttsConfig

    for package, module in (
        ("torch", torch),
        ("torchvision", torchvision),
        ("torchaudio", torchaudio),
    ):
        if not _matches_version(module.__version__, expected[package]):
            raise RuntimeError(
                f"{package} runtime version differs from profile: {module.__version__}"
            )
    expected_cuda = "13.2" if profile == "cuda132" else None
    if torch.version.cuda != expected_cuda:
        raise RuntimeError(f"torch CUDA build differs from {profile}: {torch.version.cuda}")
    tensor = torch.tensor([1.0, 2.0])
    if tensor.sum().item() != 3.0:
        raise RuntimeError("torch tensor smoke failed")
    image = torch.zeros((3, 2, 2))
    resized = torchvision.transforms.functional.resize(image, [1, 1])
    if tuple(resized.shape) != (3, 1, 1):
        raise RuntimeError("torchvision transform smoke failed")
    waveform = torch.zeros((1, 16))
    resampled = torchaudio.functional.resample(waveform, 16_000, 8_000)
    if tuple(resampled.shape) != (1, 8):
        raise RuntimeError("torchaudio resample smoke failed")
    if profile == "electron_voice":
        import imageio_ffmpeg
        import onnxruntime
        import openwakeword
        import scipy
        import sklearn
        import sounddevice
        import soundfile

        voice_modules = (
            imageio_ffmpeg,
            onnxruntime,
            openwakeword,
            scipy,
            sklearn,
            sounddevice,
            soundfile,
        )
        if any(module is None for module in voice_modules):
            raise RuntimeError("managed Electron Voice import smoke failed")

    mel = whisper.log_mel_spectrogram(torch.zeros(16_000))
    if mel.shape[0] != 80 or not torch.isfinite(mel).all():
        raise RuntimeError("Whisper synthetic audio smoke failed")

    payload: dict[str, object] = {"embedding": waveform}
    if xtts_config is not None:
        payload["config_class"] = xtts_config
    checkpoint = BytesIO()
    torch.save(payload, checkpoint)
    checkpoint.seek(0)
    restored = torch.load(checkpoint, weights_only=True, map_location="cpu")
    if not torch.equal(restored["embedding"], waveform):
        raise RuntimeError("restricted tensor load smoke failed")

    if xtts_config is not None:
        from rex.tts_utils import verify_xtts_audio_decoder

        if restored["config_class"] is not xtts_config:
            raise RuntimeError("restricted XTTS config load smoke failed")
        verify_xtts_audio_decoder()
    return actual


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=sorted(PROFILE_VERSIONS), required=True)
    args = parser.parse_args()
    versions = verify(args.profile)
    print(f"dependency-profile-ok profile={args.profile} versions={versions}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
