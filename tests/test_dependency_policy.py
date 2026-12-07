"""Regression checks for the supported ML dependency release policy."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def _requirements(name: str) -> set[str]:
    return {
        line.strip()
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


def _locked_version(
    lock: dict[str, dict[str, dict[str, str]]], section: str, package: str
) -> tuple[int, ...]:
    """Return the numeric version selected by a Pipenv lock section.

    Pipenv records exact versions prefixed with ``==``.  These security-policy
    checks deliberately inspect the generated selection as well as the source
    declaration, so a stale lock cannot satisfy the policy merely because a
    manifest floor was raised.
    """
    version = lock[section][package]["version"]
    assert version.startswith("==")
    return tuple(int(part) for part in version.removeprefix("==").split("."))


def test_windows_managed_runtime_constraints_pin_applicable_direct_requirements() -> None:
    runtime = _requirements("requirements-electron-runtime.txt")
    voice = _requirements("requirements-electron-voice.txt")
    pins = _requirements("requirements-electron-runtime-windows.constraints.txt")
    resolved = {}
    for line in pins:
        name, version = line.split("==")
        assert name == canonicalize_name(name)
        assert name not in resolved
        resolved[name] = version

    windows = {"sys_platform": "win32", "platform_machine": "AMD64", "python_version": "3.11"}
    for line in runtime | voice:
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate(windows):
            continue
        assert resolved[canonicalize_name(requirement.name)] in requirement.specifier, line


def test_cpu_and_electron_voice_use_the_same_published_torch_set() -> None:
    cpu = _requirements("requirements-cpu.txt")
    electron = _requirements("requirements-electron-voice.txt")

    family = {"torch": "2.15.0", "torchvision": "0.29.2", "torchaudio": "2.11.1"}
    for name, version in family.items():
        assert f'{name}=={version}+cpu; platform_system == "Linux"' in cpu
        assert f'{name}=={version}; platform_system != "Linux"' in cpu
        assert f"{name}=={version}" in electron


def test_cuda_132_profile_uses_one_matching_torch_release_set() -> None:
    gpu = _requirements("requirements-gpu.txt")

    assert {
        "--extra-index-url https://download.pytorch.org/whl/cu132",
        "torch==2.15.0+cu132",
        "torchvision==0.29.2+cu132",
        "torchaudio==2.11.1+cu132",
        "torchcodec==0.17.0+cu132",
    } <= gpu
    assert '-e ".[audio]"' in gpu
    assert '-e ".[ml,audio]"' not in gpu
    assert "coqui-tts==0.28.0" in gpu
    assert "six>=1.17,<2" in gpu


def test_project_and_profile_transformers_policy_matches_lock_selection() -> None:
    """Keep supported source profiles and the resolver-generated lock aligned."""
    cpu = _requirements("requirements-cpu.txt")
    gpu = _requirements("requirements-gpu.txt")
    developer = _requirements("requirements.in")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pipfile = tomllib.loads((ROOT / "Pipfile").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "Pipfile.lock").read_text(encoding="utf-8"))

    assert '-e ".[ml,audio]"' in cpu
    assert 'torchcodec==0.17.0+cpu; platform_system == "Linux"' in cpu
    assert "transformers>=5.22.2,<6.0" in gpu
    assert "transformers>=5.22.2,<6.0" in developer
    assert pipfile["packages"]["transformers"] == "==5.22.2"
    assert _locked_version(lock, "default", "transformers") == (5, 22, 2)
    for extra in ("ml", "full"):
        assert "transformers>=5.22.2,<6.0" in project["project"]["optional-dependencies"][extra]
        assert "torchcodec==0.17.0" in project["project"]["optional-dependencies"][extra]
        assert "coqui-tts==0.28.0" in project["project"]["optional-dependencies"][extra]
        assert "six>=1.17,<2" in project["project"]["optional-dependencies"][extra]
        assert "TTS==0.22.0" not in project["project"]["optional-dependencies"][extra]


def test_dependency_guide_reports_the_current_transformers_lock_selection() -> None:
    """Keep release guidance from contradicting the generated Pipenv lock."""
    guide = (ROOT / "docs" / "DEPENDENCIES.md").read_text(encoding="utf-8")
    lock = json.loads((ROOT / "Pipfile.lock").read_text(encoding="utf-8"))

    assert lock["default"]["transformers"]["version"] == "==5.22.2"
    assert "Pipfile.lock` selects\n`transformers==5.22.2`" in guide
    assert "it still resolves `5.5.0`" not in guide


def test_pipenv_lock_keeps_high_advisory_floors() -> None:
    """Reject stale Pipenv selections in runtime and development dependency graphs."""
    lock = json.loads((ROOT / "Pipfile.lock").read_text(encoding="utf-8"))

    # These direct Pipfile declarations use exact pins.  Checking them against
    # the generated runtime graph prevents a raised source pin from masking a
    # stale lock selection in CI or developer installs.
    pipfile = tomllib.loads((ROOT / "Pipfile").read_text(encoding="utf-8"))
    for package in ("transformers", "urllib3", "cryptography", "pillow", "certifi"):
        assert lock["default"][package]["version"] == pipfile["packages"][package]

    assert _locked_version(lock, "default", "urllib3") >= (2, 8, 0)
    assert _locked_version(lock, "develop", "urllib3") >= (2, 8, 0)
    assert _locked_version(lock, "develop", "msgpack") >= (1, 2, 3)
    assert _locked_version(lock, "default", "filelock") >= (4, 2, 1)
    assert _locked_version(lock, "develop", "filelock") >= (4, 2, 1)
    assert pipfile["dev-packages"]["msgpack"] == ">=1.2.3"
    assert pipfile["dev-packages"]["filelock"] == ">=4.2.1"


def test_developer_resolver_input_preserves_security_floors() -> None:
    """Do not let pip-compile resolve below the supported security baseline."""
    developer = _requirements("requirements.in")

    assert {
        "cryptography>=46.0.5",
        "pillow>=13.0.0",
        "urllib3>=2.8.0",
        "certifi>=2026.10.23",
    } <= developer


def test_direct_install_and_packaged_runtime_preserve_critical_dependency_floors() -> None:
    """Keep non-Pipenv installation paths above reviewed critical fixes."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime = _requirements("requirements-electron-runtime.txt")

    assert "pillow>=13.0.0" in project["project"]["dependencies"]
    assert "certifi>=2026.10.23" in project["project"]["dependencies"]
    assert "PyJWT>=2.15.0" in project["project"]["dependencies"]
    assert {"pillow==13.0.0", "certifi==2026.10.23", "PyJWT==2.15.0"} <= runtime


def test_developer_resolver_input_uses_the_supported_cpu_torch_family() -> None:
    """Keep the optional developer resolver input internally compatible."""
    developer = _requirements("requirements.in")

    assert {
        "torch==2.15.0",
        "torchvision==0.29.2",
        "torchaudio==2.11.1",
        "torchcodec==0.17.0",
    } <= developer


def test_supported_release_profiles_match_the_documented_compatibility_matrix() -> None:
    """Keep the release profiles and their compatibility evidence in lockstep.

    These are intentionally exact release sets, not broad ranges: a profile
    upgrade must update this regression and receive its own installation and
    runtime evidence.
    """
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    builder = (ROOT / "scripts" / "build_managed_python_runtime.ps1").read_text(encoding="utf-8")
    guide = (ROOT / "docs" / "DEPENDENCIES.md").read_text(encoding="utf-8")

    assert (
        "pip install --no-cache-dir torch==2.15.0 torchvision==0.29.2 torchaudio==2.11.1"
        in dockerfile
    )
    assert "--index-url https://download.pytorch.org/whl/cpu" in dockerfile
    assert "'verify_dependency_profile.py') --profile electron_voice" in builder
    assert "CPU / Docker | `2.15.0` | `0.29.2` | `2.11.1`" in guide
    assert "CUDA 13.2 | `2.15.0+cu132` | `0.29.2+cu132` | `2.11.1+cu132`" in guide
    assert "Transformers policy | `>=5.22.2,<6.0`" in guide


def test_ci_does_not_ignore_the_retired_transformers_vulnerabilities() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    assert "CVE-2026-1839" not in ci
    assert "PYSEC-2025-217" not in ci
