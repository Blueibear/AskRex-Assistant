from __future__ import annotations

import sys

import pytest

from rex.forge import windows_handoff
from rex.forge.candidate import ForgeCandidateError
from rex.forge.review_transfer import _ReviewedInputs

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows resource job")


@pytest.fixture
def inputs():
    return _ReviewedInputs(
        "a" * 64,
        "b" * 64,
        (("fixture.py", b"raise AssertionError('never import candidate source')\n"),),
        (),
    )


def test_windows_handoff_delivers_inert_bytes_with_stripped_environment(
    inputs, tmp_path, monkeypatch
):
    monkeypatch.setenv("REX_TEST_SYNTHETIC_SECRET", "synthetic")
    monkeypatch.setattr(
        windows_handoff,
        "_PROBE",
        windows_handoff._PROBE.replace(
            "receiver =",
            "assert set(os.environ) == {'SYSTEMROOT'}\nreceiver =",
        ),
    )
    windows_handoff.verify_windows_review_handoff(
        inputs, expected_digest=inputs.digest, scratch_directory=tmp_path
    )
    assert not list(tmp_path.iterdir())


def test_windows_handoff_refuses_old_pin(inputs, tmp_path):
    with pytest.raises(ForgeCandidateError, match="differs from the pinned static review"):
        windows_handoff.verify_windows_review_handoff(
            inputs, expected_digest="c" * 64, scratch_directory=tmp_path
        )


def test_windows_handoff_refuses_failed_job_assignment(inputs, tmp_path, monkeypatch):
    import win32job

    def deny_assignment(*_args):
        raise OSError("synthetic job assignment failure")

    monkeypatch.setattr(win32job, "AssignProcessToJobObject", deny_assignment)
    with pytest.raises(ForgeCandidateError, match="could not start or transfer"):
        windows_handoff.verify_windows_review_handoff(
            inputs, expected_digest=inputs.digest, scratch_directory=tmp_path
        )


def test_windows_handoff_terminates_stalled_receiver(inputs, tmp_path, monkeypatch):
    # Fill more than one pipe buffer so the parent cannot finish writing the frame.
    inputs = _ReviewedInputs(
        inputs.candidate_digest,
        inputs.publisher_digest,
        (("fixture.py", b"#" * (128 * 1024)),),
        (),
    )
    monkeypatch.setattr(
        windows_handoff,
        "_PROBE",
        windows_handoff._PROBE.replace("receiver =", "import time\ntime.sleep(60)\nreceiver ="),
    )
    monkeypatch.setattr(windows_handoff, "_WALL_SECONDS", 0.8)
    with pytest.raises(ForgeCandidateError, match="deadline expired"):
        windows_handoff.verify_windows_review_handoff(
            inputs, expected_digest=inputs.digest, scratch_directory=tmp_path
        )


def test_windows_handoff_job_denies_child_process(inputs, tmp_path, monkeypatch):
    check_child = """
import subprocess
try:
    child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "pass"])
except OSError:
    pass
else:
    child.wait()
    raise AssertionError("job permitted a second process")
"""
    monkeypatch.setattr(
        windows_handoff,
        "_PROBE",
        windows_handoff._PROBE.replace("receiver =", check_child + "\nreceiver ="),
    )
    windows_handoff.verify_windows_review_handoff(
        inputs, expected_digest=inputs.digest, scratch_directory=tmp_path
    )


def test_windows_handoff_job_caps_committed_memory(inputs, tmp_path, monkeypatch):
    check_memory = """
try:
    bytearray(128 * 1024 * 1024)
except MemoryError:
    pass
else:
    raise AssertionError("job permitted a larger allocation")
"""
    monkeypatch.setattr(windows_handoff, "_PROCESS_MEMORY_BYTES", 96 * 1024 * 1024)
    monkeypatch.setattr(
        windows_handoff,
        "_PROBE",
        windows_handoff._PROBE.replace("receiver =", check_memory + "\nreceiver ="),
    )
    windows_handoff.verify_windows_review_handoff(
        inputs, expected_digest=inputs.digest, scratch_directory=tmp_path
    )


def test_windows_handoff_refuses_worker_result_over_cpu_budget(inputs, tmp_path, monkeypatch):
    busy_worker = """
import time
until = time.process_time() + 3
while time.process_time() < until:
    pass
"""
    monkeypatch.setattr(windows_handoff, "_CPU_SECONDS", 1)
    monkeypatch.setattr(
        windows_handoff,
        "_PROBE",
        windows_handoff._PROBE.replace("receiver =", busy_worker + "\nreceiver ="),
    )
    with pytest.raises(ForgeCandidateError, match="verification failed|CPU budget exceeded"):
        windows_handoff.verify_windows_review_handoff(
            inputs, expected_digest=inputs.digest, scratch_directory=tmp_path
        )
