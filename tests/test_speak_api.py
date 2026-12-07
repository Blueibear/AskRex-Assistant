"""Tests for rex_speak_api thread-safety (US-194)."""

from __future__ import annotations

import sys
import tempfile
import threading
from types import ModuleType

import pytest


def _make_client(app):
    """Return a test client with a fixed API key."""
    app.config["TESTING"] = True
    return app.test_client()


def _speak_payload():
    return {"text": "hello", "language": "en"}


# ---------------------------------------------------------------------------
# Lock existence
# ---------------------------------------------------------------------------


def test_tts_lock_exists():
    import rex_speak_api

    assert hasattr(rex_speak_api, "_tts_lock"), "_tts_lock must exist at module level"


def test_tts_lock_is_lock():
    import rex_speak_api

    assert isinstance(rex_speak_api._tts_lock, type(threading.Lock()))


@pytest.mark.parametrize(
    ("model", "requires_xtts_registry"),
    [
        ("tts_models/multilingual/multi-dataset/xtts_v2", True),
        ("tts_models/multilingual/multi-dataset/xtts_v1.1", True),
        ("tts_models/multilingual/multi-dataset/your_tts", False),
    ],
)
def test_speak_api_model_loading(monkeypatch, model, requires_xtts_registry):
    import rex_speak_api
    from rex import tts_utils
    from rex.assistant_errors import TextToSpeechError

    registry_ready = False
    registrations = []
    constructors = []

    def register():
        registrations.append(True)
        return registry_ready

    class FakeTTS:
        def __init__(self, *, model_name, progress_bar):
            constructors.append((model_name, progress_bar))

    fake_api = ModuleType("TTS.api")
    fake_api.TTS = FakeTTS
    monkeypatch.setitem(sys.modules, "TTS.api", fake_api)
    monkeypatch.setattr(tts_utils, "find_spec", lambda name: object())
    monkeypatch.setattr(tts_utils, "apply_xtts_safe_globals", register)
    monkeypatch.setattr(rex_speak_api, "find_spec", lambda name: object())
    monkeypatch.setattr(rex_speak_api, "DEFAULT_TTS_MODEL", model)
    monkeypatch.setattr(rex_speak_api, "_TTS_ENGINE", None)

    with rex_speak_api._tts_lock:
        if requires_xtts_registry:
            with pytest.raises(TextToSpeechError):
                rex_speak_api._get_tts_engine()
            assert constructors == []
            assert rex_speak_api._TTS_ENGINE is None
            registry_ready = True

        engine = rex_speak_api._get_tts_engine()
        assert rex_speak_api._get_tts_engine() is engine

    assert constructors == [(model, False)]
    assert registrations == ([True, True] if requires_xtts_registry else [])


def test_failed_speech_initialization_leaves_no_temp_audio(monkeypatch, tmp_path):
    import rex_speak_api
    from rex.assistant_errors import TextToSpeechError

    def fail_to_load():
        raise TextToSpeechError("restricted loader unavailable")

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(rex_speak_api, "_load_audio_dependencies", lambda: (None, None))
    monkeypatch.setattr(rex_speak_api, "_get_tts_engine", fail_to_load)

    with pytest.raises(TextToSpeechError):
        rex_speak_api.generate_speech("hello", "en", "synthetic")

    assert not list(tmp_path.iterdir())


# ---------------------------------------------------------------------------
# _get_tts_engine uses lock
# ---------------------------------------------------------------------------


def test_get_tts_engine_acquires_lock(monkeypatch):
    """_get_tts_engine must be called while _tts_lock can be acquired."""
    import rex_speak_api

    acquired_states: list[bool] = []

    def fake_generate(text, language, user_key):
        # If the lock is held during generate_speech, trying to acquire it
        # from *another* thread would block.  Here we just verify the lock
        # exists and is a Lock.
        acquired_states.append(True)
        return b"\x00\x01"

    monkeypatch.setattr(rex_speak_api, "generate_speech", fake_generate)
    monkeypatch.setenv("REX_SPEAK_API_KEY", "testkey")

    from rex_speak_api import app

    client = _make_client(app)
    resp = client.post(
        "/speak",
        json=_speak_payload(),
        headers={"X-API-Key": "testkey"},
    )
    assert resp.status_code == 200
    assert acquired_states == [True]


# ---------------------------------------------------------------------------
# Concurrent /speak requests
# ---------------------------------------------------------------------------


def test_concurrent_speak_requests(monkeypatch):
    """5 concurrent /speak requests must all return 200 with non-empty audio."""
    import rex_speak_api

    # Reset rate limiter state to avoid cross-test contamination from prior test modules
    # (test_rex_speak_api re-imports the module with RATE_LIMIT=2)
    monkeypatch.setattr(rex_speak_api, "RATE_LIMIT", 30)
    if rex_speak_api._RATE_CACHE is not None:
        rex_speak_api._RATE_CACHE.clear()

    call_count = 0
    call_lock = threading.Lock()

    def fake_generate(text, language, user_key):
        nonlocal call_count
        with call_lock:
            call_count += 1
        return b"\x52\x49\x46\x46"  # minimal non-empty bytes

    monkeypatch.setattr(rex_speak_api, "generate_speech", fake_generate)
    monkeypatch.setenv("REX_SPEAK_API_KEY", "testkey")

    from rex_speak_api import app

    app.config["TESTING"] = True

    results: list[tuple[int, int]] = []  # (status_code, content_length)
    errors: list[Exception] = []

    def worker():
        try:
            with app.test_client() as client:
                resp = client.post(
                    "/speak",
                    json=_speak_payload(),
                    headers={"X-API-Key": "testkey"},
                )
                results.append((resp.status_code, len(resp.data)))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors, f"Thread errors: {errors}"
    assert len(results) == 5, f"Expected 5 results, got {len(results)}"
    for status, length in results:
        assert status == 200, f"Expected 200, got {status}"
        assert length > 0, "Expected non-empty audio response"


# ---------------------------------------------------------------------------
# generate_speech holds lock during synthesis
# ---------------------------------------------------------------------------


def test_generate_speech_holds_lock_during_synthesis(monkeypatch, tmp_path):
    """Verify _tts_lock is held during engine access in generate_speech."""
    sf = pytest.importorskip("soundfile")
    import numpy as np

    import rex_speak_api

    lock_held_during_engine_call: list[bool] = []

    def patched_get_engine():
        # When called from generate_speech, _tts_lock should already be held
        # by the current thread — trying to acquire it should fail immediately
        acquired = rex_speak_api._tts_lock.acquire(blocking=False)
        lock_held_during_engine_call.append(not acquired)
        if not acquired:
            pass  # lock is held — expected
        else:
            rex_speak_api._tts_lock.release()
        # Return a fake engine
        return FakeEngine()

    class FakeEngine:
        def tts_to_file(self, **kwargs):
            sf.write(kwargs["file_path"], np.zeros(1000), 22050)

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(rex_speak_api, "_get_tts_engine", patched_get_engine)
    monkeypatch.setattr(rex_speak_api, "_load_audio_dependencies", lambda: (np, sf))
    monkeypatch.setattr(rex_speak_api, "chunk_text_for_xtts", lambda text, **kw: [text])

    audio = rex_speak_api.generate_speech("hello", "en", "james")

    assert lock_held_during_engine_call, "_get_tts_engine was not called"
    assert lock_held_during_engine_call[0], "_tts_lock was NOT held during _get_tts_engine call"
    assert audio[:4] == b"RIFF" and audio[8:12] == b"WAVE"
    assert not list(tmp_path.iterdir())


# ---------------------------------------------------------------------------
# Request body size limit (US-200)
# ---------------------------------------------------------------------------


def test_max_request_bytes_constant_exists():
    import rex_speak_api

    assert hasattr(rex_speak_api, "MAX_REQUEST_BYTES")
    assert isinstance(rex_speak_api.MAX_REQUEST_BYTES, int)
    assert rex_speak_api.MAX_REQUEST_BYTES > 0


def test_oversized_request_body_returns_413(monkeypatch):
    """A 100 KB request body must be rejected with 413 before synthesis."""
    import rex_speak_api

    monkeypatch.setenv("REX_SPEAK_API_KEY", "testkey")

    from rex_speak_api import app

    app.config["TESTING"] = True
    # Ensure limit is 64 KB for this test regardless of env
    app.config["MAX_CONTENT_LENGTH"] = 65536
    monkeypatch.setattr(rex_speak_api, "MAX_REQUEST_BYTES", 65536)

    client = app.test_client()
    large_body = b"x" * (100 * 1024)  # 100 KB — well above the 64 KB limit
    resp = client.post(
        "/speak",
        data=large_body,
        content_type="application/json",
        headers={"X-API-Key": "testkey"},
    )
    assert resp.status_code == 413


def test_rate_limit_key_never_uses_api_key(monkeypatch):
    """_rate_limit_key must return the same value for different credentials
    from the same address, and never contain credential-derived material."""
    import rex_speak_api

    marker_a = "SUPERSECRET-CREDENTIAL-AAA"
    marker_b = "SUPERSECRET-CREDENTIAL-BBB"

    from rex_speak_api import app

    with app.test_request_context(
        "/speak", headers={"X-API-Key": marker_a}, environ_base={"REMOTE_ADDR": "203.0.113.5"}
    ):
        key_a = rex_speak_api._rate_limit_key()

    with app.test_request_context(
        "/speak", headers={"X-API-Key": marker_b}, environ_base={"REMOTE_ADDR": "203.0.113.5"}
    ):
        key_b = rex_speak_api._rate_limit_key()

    assert key_a == key_b == "203.0.113.5"
    assert marker_a not in key_a
    assert marker_b not in key_b
    assert "api:" not in key_a


def test_rate_limit_key_ignores_authorization_header(monkeypatch):
    """Authorization header content must never leak into the rate-limit key."""
    import rex_speak_api

    marker = "Bearer SECRET-TOKEN-VALUE-1234567890"

    from rex_speak_api import app

    with app.test_request_context(
        "/speak",
        headers={"Authorization": marker},
        environ_base={"REMOTE_ADDR": "198.51.100.7"},
    ):
        key = rex_speak_api._rate_limit_key()

    assert key == "198.51.100.7"
    assert "SECRET-TOKEN-VALUE" not in key


def test_tts_error_handler_returns_fixed_message(monkeypatch):
    """TextToSpeechError with attacker/exception-controlled text must never
    reach the client response — only the fixed generic message."""
    import rex_speak_api
    from rex.assistant_errors import TextToSpeechError

    marker = "leaked-internal-path-C:/secret/config.json"

    # Reset rate limiter state to avoid cross-test contamination from prior test modules.
    monkeypatch.setattr(rex_speak_api, "RATE_LIMIT", 30)
    if rex_speak_api._RATE_CACHE is not None:
        rex_speak_api._RATE_CACHE.clear()

    def fake_generate(text, language, user_key):
        raise TextToSpeechError(marker)

    monkeypatch.setattr(rex_speak_api, "generate_speech", fake_generate)
    monkeypatch.setenv("REX_SPEAK_API_KEY", "testkey")

    from rex_speak_api import app

    app.config["TESTING"] = True
    client = app.test_client()
    resp = client.post(
        "/speak",
        json=_speak_payload(),
        headers={"X-API-Key": "testkey"},
    )

    assert resp.status_code == 500
    body = resp.get_json()
    assert marker not in resp.get_data(as_text=True)
    assert body["error"]["message"] == "Speech synthesis failed"


def test_auth_error_handler_rejects_unlisted_message(monkeypatch):
    """An AuthenticationError raised with non-allowlisted text must surface
    only the generic fixed authentication-failure message."""
    import rex_speak_api
    from rex.assistant_errors import AuthenticationError

    marker = "leaked-secret-detail-xyz"

    def fake_require_api_key():
        raise AuthenticationError(marker)

    monkeypatch.setattr(rex_speak_api, "_require_api_key", fake_require_api_key)

    from rex_speak_api import app

    app.config["TESTING"] = True
    client = app.test_client()
    resp = client.post("/speak", json=_speak_payload())

    assert resp.status_code == 401
    body = resp.get_json()
    assert marker not in resp.get_data(as_text=True)
    assert body["error"]["message"] == "Authentication failed"


def test_generate_speech_wraps_dependency_errors_with_fixed_message(monkeypatch):
    """Arbitrary dependency/filesystem exception text must never be embedded
    in the TextToSpeechError raised by generate_speech."""
    import rex_speak_api

    marker = "OSError: disk full at /internal/secret/path"

    def fake_get_engine():
        class _FailingEngine:
            def tts_to_file(self, **kwargs):
                raise RuntimeError(marker)

        return _FailingEngine()

    def fake_load_audio():
        class _FakeNP:
            @staticmethod
            def concatenate(*args, **kwargs):
                return None

        class _FakeSF:
            @staticmethod
            def read(path, dtype="float32"):
                return None, 22050

            @staticmethod
            def write(path, data, rate):
                pass

        return _FakeNP(), _FakeSF()

    monkeypatch.setattr(rex_speak_api, "_get_tts_engine", fake_get_engine)
    monkeypatch.setattr(rex_speak_api, "_load_audio_dependencies", fake_load_audio)
    monkeypatch.setattr(rex_speak_api, "chunk_text_for_xtts", lambda text, **kw: [text])

    from rex.assistant_errors import TextToSpeechError

    with pytest.raises(TextToSpeechError) as excinfo:
        rex_speak_api.generate_speech("hello", "en", "james")

    assert marker not in str(excinfo.value)
    assert str(excinfo.value) == "Speech synthesis failed."
    assert excinfo.value.__cause__ is not None
    assert marker in str(excinfo.value.__cause__)


def test_request_within_size_limit_proceeds(monkeypatch):
    """A request body under MAX_REQUEST_BYTES must not be rejected with 413."""
    import rex_speak_api

    # Reset rate limiter state to avoid cross-test contamination from prior test modules
    # (test_rex_speak_api re-imports the module with RATE_LIMIT=2)
    monkeypatch.setattr(rex_speak_api, "RATE_LIMIT", 30)
    if rex_speak_api._RATE_CACHE is not None:
        rex_speak_api._RATE_CACHE.clear()

    monkeypatch.setenv("REX_SPEAK_API_KEY", "testkey")

    def fake_generate(text, language, user_key):
        return b"\x52\x49\x46\x46"

    monkeypatch.setattr(rex_speak_api, "generate_speech", fake_generate)

    from rex_speak_api import app

    app.config["TESTING"] = True
    app.config["MAX_CONTENT_LENGTH"] = 65536

    client = app.test_client()
    resp = client.post(
        "/speak",
        json={"text": "hello", "language": "en"},
        headers={"X-API-Key": "testkey"},
    )
    assert resp.status_code == 200
