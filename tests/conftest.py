"""Pytest configuration for Rex Assistant tests."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Runtime-state isolation (TEST-HARNESS-ENV)
# ---------------------------------------------------------------------------
# A source checkout is its own runtime root when ASKREX_RUNTIME_DIR is unset,
# so tests that use default paths would write .env, Memory/<id>/ and data/
# into the repository.  Conversely, inherited specific overrides such as
# ASKREX_HOUSEHOLD_DATA_DIR outrank a fixture's REX_DATA_DIR and would funnel
# every test into one shared store.  Tests therefore start from a clean slate:
# inherited path overrides are removed for the whole session and every test
# gets its own disposable runtime root below the system temp directory.
# Production path resolution in rex.runtime_paths is unchanged.
_INHERITED_RUNTIME_PATH_ENV = (
    "ASKREX_RUNTIME_DIR",
    "ASKREX_CONFIG_PATH",
    "ASKREX_ENV_PATH",
    "ASKREX_PROFILES_DIR",
    "REX_DATA_DIR",
    "ASKREX_HOUSEHOLD_DATA_DIR",
    "ASKREX_USERS_DATA_DIR",
    "ASKREX_MEMORY_DIR",
)
for _inherited_name in _INHERITED_RUNTIME_PATH_ENV:
    os.environ.pop(_inherited_name, None)

_SESSION_RUNTIME_ROOT = Path(tempfile.mkdtemp(prefix="askrex-pytest-runtime-"))
# Import-time defaults (module constants evaluated during collection) resolve
# here rather than inside the checkout.
os.environ["ASKREX_RUNTIME_DIR"] = str(_SESSION_RUNTIME_ROOT)

# rex.cli raises SystemExit on Python versions other than 3.11 (its supported
# runtime).  Any test module that imports rex.cli at module level will cause
# pytest INTERNALERROR during collection.  We detect this here once and
# gracefully skip those files so the rest of the suite can run.
try:
    import rex.cli  # noqa: F401

    _REX_CLI_AVAILABLE = True
except SystemExit:
    _REX_CLI_AVAILABLE = False

# Scan for test files that import rex.cli at module scope so we can skip
# collection when the CLI Python-version guard fires.
_TESTS_DIR = Path(__file__).resolve().parent


def _find_cli_dependent_tests() -> list[str]:
    """Return absolute paths of test files that import rex.cli at module scope."""
    results: list[str] = []
    for path in _TESTS_DIR.glob("test_*.py"):
        if path.name == "conftest.py":
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "from rex.cli import" in text or "import rex.cli" in text:
            results.append(str(path))
    return results


try:
    import numpy  # noqa: F401

    _NUMPY_AVAILABLE = True
except ImportError:
    _NUMPY_AVAILABLE = False

try:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM):
        _SOCKETS_AVAILABLE = True
except OSError:
    _SOCKETS_AVAILABLE = False

# Numpy-dependent test files (ML/audio pipeline tests).
_NUMPY_TEST_GLOBS = [
    "test_us020_full_voice_loop.py",
    "test_us138_voice_roundtrip.py",
    "test_voice_enrollment.py",
    "test_voice_enrollment_ui_service.py",
    "test_voice_identifier.py",
    "test_wakeword_model_selection.py",
    "test_ww002_wakeword_train.py",
]

_SOCKET_TEST_GLOBS = [
    "test_computers.py",
    "test_service_supervisor.py",
]

_ignored: list[str] = []
if not _REX_CLI_AVAILABLE:
    _ignored.extend(_find_cli_dependent_tests())
if not _NUMPY_AVAILABLE:
    _ignored.extend(str(_TESTS_DIR / name) for name in _NUMPY_TEST_GLOBS)
if not _SOCKETS_AVAILABLE:
    _ignored.extend(str(_TESTS_DIR / name) for name in _SOCKET_TEST_GLOBS)

collect_ignore: list[str] = _ignored

# ---------------------------------------------------------------------------
# Async test support detection
# ---------------------------------------------------------------------------
try:
    import anyio  # noqa: F401

    _ASYNC_RUNNER = "anyio"
except ImportError:
    try:
        import pytest_asyncio  # noqa: F401

        _ASYNC_RUNNER = "asyncio"
    except ImportError:
        _ASYNC_RUNNER = None

# Resolve root of the project
ROOT = Path(__file__).resolve().parents[1]

# Ensure root path is in sys.path for module imports
root_str = str(ROOT)
if root_str not in sys.path:
    sys.path.insert(0, root_str)

# Ensure tests directory is in sys.path so test helpers are directly importable
tests_str = str(ROOT / "tests")
if tests_str not in sys.path:
    sys.path.insert(0, tests_str)

# Ensure subprocesses spawned by tests receive the same startup compatibility
# shims as the parent pytest process.
startup_str = str(ROOT / "tests" / "python_startup")
if startup_str not in sys.path:
    sys.path.insert(0, startup_str)

pythonpath_parts = [startup_str]
existing_pythonpath = os.environ.get("PYTHONPATH")
if existing_pythonpath:
    pythonpath_parts.extend(
        part for part in existing_pythonpath.split(os.pathsep) if part and part != startup_str
    )
os.environ["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)

try:
    from tests.python_startup.sitecustomize import _install_ssl_fallback
except Exception:
    pass
else:
    _install_ssl_fallback()

# Signal that tests are running (some modules might check this)
os.environ["REX_TESTING"] = "true"


@pytest.fixture(autouse=True)
def _isolated_runtime_root(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Give each test its own runtime root; explicit fixture paths still win.

    Fixtures that set REX_DATA_DIR, ASKREX_HOUSEHOLD_DATA_DIR, or other specific
    paths override this default because rex.runtime_paths prefers the more
    specific setting.  Tests that need the source-checkout fallback must
    ``monkeypatch.delenv("ASKREX_RUNTIME_DIR")`` explicitly.
    """
    # A sibling directory, not inside the test's own tmp_path, so tests that
    # list or assert on tmp_path contents see only what they created.
    runtime = tmp_path_factory.mktemp("askrex-runtime")
    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(runtime))
    return runtime


# Optional: Directory for shared test fixtures
FIXTURES_DIR = ROOT / "tests" / "fixtures"
FIXTURES_DIR.mkdir(parents=True, exist_ok=True)


@pytest.fixture(autouse=True)
def _default_legacy_credential_fallback_for_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEV/CI-only opt-in: default plaintext credential fallback on for tests.

    Production and packaged Electron are vault-only/fail-closed by default
    (see ``rex.credentials.legacy_plaintext_fallback_enabled``). Most of the
    test suite predates the credential vault and injects secrets such as
    ``REX_JWT_SECRET`` or ``HA_TOKEN`` directly through the environment via
    ``monkeypatch.setenv``/``os.environ``, so this autouse fixture enables the
    documented explicit opt-in (``REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK``)
    for every test by default. This is a test-only convenience - it does not
    touch production code, and it never applies when ``ASKREX_PACKAGED`` is
    set truthy (packaged mode rejects the flag outright).

    Tests that specifically prove fail-closed/vault-only/packaged behavior
    must explicitly opt back out with
    ``monkeypatch.delenv("REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK", raising=False)``
    (or set it to a falsy value) before exercising that behavior; because
    they use the same ``monkeypatch`` fixture instance, that call overrides
    this default within the test.
    """
    monkeypatch.setenv("REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK", "1")


# Optional: Register custom pytest plugins
# pytest_plugins = ["tests.fixtures.custom_plugin"]


def _tracked_modified_files() -> set[str]:
    from tests.git_helpers import get_dirty_files  # noqa: PLC0415

    return {line[3:] for line in get_dirty_files(exclude_coverage=False) if line[0:2].strip()}


@pytest.fixture(scope="session")
def tracked_modifications_baseline() -> set[str]:
    """Tracked files already modified before tests started."""
    return _tracked_modified_files()


@pytest.fixture
def isolated_calendar_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep calendar tests independent from repository and user configuration."""
    import rex.calendar_accounts as calendar_accounts
    import rex.calendar_service as calendar_service
    import rex.config_manager as config_manager

    config_path = tmp_path / "config" / "rex_config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps({"calendar": {}, "users": {}}),
        encoding="utf-8",
    )

    original_load_config = config_manager.load_config

    def load_isolated_config(path: str | Path = "config/rex_config.json") -> dict:
        requested = Path(path)
        if requested == Path("config/rex_config.json"):
            requested = config_path
        return original_load_config(requested)

    monkeypatch.setattr(config_manager, "load_config", load_isolated_config)
    monkeypatch.setattr(calendar_accounts, "_CONFIG_PATH", config_path)
    monkeypatch.setattr(
        calendar_service,
        "_runtime_calendar_path",
        lambda user_id: tmp_path / "calendar" / f"{user_id}.json",
    )
    calendar_service.set_calendar_service(None)
    yield config_path
    calendar_service.set_calendar_service(None)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Map async test markers to the available runner, or skip if none installed."""
    del config
    import inspect

    skip_no_async = pytest.mark.skip(
        reason="No async test runner installed (anyio or pytest-asyncio required)"
    )

    for item in items:
        is_async = inspect.iscoroutinefunction(getattr(item, "function", None))
        has_asyncio = bool(item.get_closest_marker("asyncio"))

        if is_async or has_asyncio:
            if _ASYNC_RUNNER is None:
                item.add_marker(skip_no_async)
            elif _ASYNC_RUNNER == "anyio" and not item.get_closest_marker("anyio"):
                item.add_marker(pytest.mark.anyio)
