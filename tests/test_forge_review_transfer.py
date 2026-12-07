from __future__ import annotations

import hmac
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event

import pytest

from rex.forge import review_transfer
from rex.forge.candidate import ForgeCandidateError
from rex.forge.review_transfer import ReviewedInputReceiver, _ReviewedInputs, encode_reviewed_inputs

_KEY = b"a" * 32  # Synthetic test key. Real transfers require a fresh private key.
_INPUTS = _ReviewedInputs(
    "a" * 64,
    "b" * 64,
    (("candidate.py", b"raise AssertionError('candidate code must never run')\n"),),
    (("fixture-1-py3-none-any.whl", b"inert wheel bytes"),),
)


def test_review_transfer_delivers_inert_bytes_to_a_separate_process(tmp_path, monkeypatch):
    monkeypatch.setenv("REX_TEST_PRIVATE_BOOTSTRAP_MARKER", "synthetic")
    bootstrap, frame = review_transfer.prepare_review_transfer(
        _INPUTS, expected_digest=_INPUTS.digest
    )
    # This fixed worker only decodes bytes. Its process boundary does not prove confinement.
    worker = """
import os
import sys
sys.path.insert(0, sys.argv[1])
from rex.forge.review_transfer import ReviewedInputReceiver
assert 'rex.config' not in sys.modules
assert 'rex.forge.store' not in sys.modules
assert 'REX_TEST_PRIVATE_BOOTSTRAP_MARKER' not in os.environ
fd = int(sys.argv[2])
if os.name == 'nt':
    import msvcrt
    fd = msvcrt.open_osfhandle(fd, os.O_RDONLY | os.O_BINARY)
with os.fdopen(fd, 'rb') as bootstrap:
    receiver = ReviewedInputReceiver.from_bootstrap(bootstrap)
inputs = receiver.receive(sys.stdin.buffer)
assert inputs.candidate_files[0][1].startswith(b'raise AssertionError')
assert inputs.wheel_files[0][1] == b'inert wheel bytes'
print(inputs.digest)
"""
    env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ}
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        if os.name == "nt":
            import msvcrt

            child_handle = msvcrt.get_osfhandle(reader.fileno())
            os.set_handle_inheritable(child_handle, True)
            spawn_options = {
                "startupinfo": subprocess.STARTUPINFO(
                    lpAttributeList={"handle_list": [child_handle]}
                )
            }
        else:
            child_handle = reader.fileno()
            spawn_options = {"pass_fds": (child_handle,)}
        with subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                worker,
                str(Path(__file__).parents[1]),
                str(child_handle),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=tmp_path,
            env=env,
            close_fds=True,
            **spawn_options,
        ) as process:
            try:
                reader.close()
                writer.write(bootstrap)
                writer.close()
                stdout, stderr = process.communicate(frame, timeout=20)
            except BaseException:
                process.kill()
                raise
    assert process.returncode == 0, stderr.decode("utf-8", errors="replace")
    assert stdout.strip() == _INPUTS.digest.encode("ascii")
    assert stderr == b""
    assert not list(tmp_path.iterdir())


def test_private_bootstrap_binds_one_fresh_key_and_expected_pin():
    bootstrap, frame = review_transfer.prepare_review_transfer(
        _INPUTS, expected_digest=_INPUTS.digest
    )
    replacement, _ = review_transfer.prepare_review_transfer(
        _INPUTS, expected_digest=_INPUTS.digest
    )
    assert bootstrap != replacement
    with pytest.raises(ForgeCandidateError, match="authentication failed"):
        ReviewedInputReceiver.from_bootstrap(BytesIO(replacement)).receive(BytesIO(frame))
    receiver = ReviewedInputReceiver.from_bootstrap(BytesIO(bootstrap))
    assert receiver.receive(BytesIO(frame)) == _INPUTS
    with pytest.raises(ForgeCandidateError, match="already been consumed"):
        receiver.receive(BytesIO(frame))


@pytest.mark.parametrize(
    "bootstrap",
    [b"a" * 64, b"a" * 64 + _KEY + b"x", b"z" * 64 + _KEY, b"\xff" * 64 + _KEY],
)
def test_private_bootstrap_refuses_invalid_pin_and_framing(bootstrap):
    with pytest.raises(ForgeCandidateError):
        ReviewedInputReceiver.from_bootstrap(BytesIO(bootstrap))


@pytest.mark.parametrize("failure", ["pin", "tamper", "old_key", "short", "trailing", "oversize"])
def test_bad_frame_is_refused_and_retires_receiver(failure):
    frame = encode_reviewed_inputs(_INPUTS, expected_digest=_INPUTS.digest, transfer_key=_KEY)
    pin = _INPUTS.digest
    key = _KEY
    if failure == "pin":
        pin = "0" * 64
    elif failure == "tamper":
        frame = frame[:-1] + bytes([frame[-1] ^ 1])
    elif failure == "old_key":
        key = b"b" * 32
    elif failure == "short":
        frame = frame[:-1]
    elif failure == "trailing":
        frame += frame
    else:
        frame = review_transfer._HEADER.pack(
            review_transfer._VERSION, review_transfer._MAX_BODY + 1
        )
    receiver = ReviewedInputReceiver(expected_digest=pin, transfer_key=key)
    with pytest.raises(ForgeCandidateError):
        receiver.receive(BytesIO(frame))
    with pytest.raises(ForgeCandidateError, match="already been consumed"):
        receiver.receive(BytesIO(frame))


def test_producer_rejects_inputs_that_differ_from_reviewed_snapshot():
    changed = replace(_INPUTS, wheel_files=(("fixture-1-py3-none-any.whl", b"other"),))
    with pytest.raises(ForgeCandidateError, match="pinned static review"):
        encode_reviewed_inputs(changed, expected_digest=_INPUTS.digest, transfer_key=_KEY)


def test_authenticated_frame_still_needs_valid_member_bounds():
    body = (
        _INPUTS.candidate_digest.encode("ascii")
        + _INPUTS.publisher_digest.encode("ascii")
        + review_transfer._LENGTH.pack(1)
        + review_transfer._MEMBER.pack(1, review_transfer.MAX_FILE_BYTES + 1)
    )
    signed = review_transfer._HEADER.pack(review_transfer._VERSION, len(body)) + body
    frame = signed + hmac.digest(_KEY, signed, "sha256")
    receiver = ReviewedInputReceiver(expected_digest=_INPUTS.digest, transfer_key=_KEY)
    with pytest.raises(ForgeCandidateError, match="file size limits"):
        receiver.receive(BytesIO(frame))


def test_concurrent_receive_cannot_reuse_the_key():
    frame = encode_reviewed_inputs(_INPUTS, expected_digest=_INPUTS.digest, transfer_key=_KEY)
    receiver = ReviewedInputReceiver(expected_digest=_INPUTS.digest, transfer_key=_KEY)
    started, release = Event(), Event()

    class BlockingStream(BytesIO):
        def read(self, size: int = -1) -> bytes:
            started.set()
            assert release.wait(5)
            return super().read(size)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(receiver.receive, BlockingStream(frame))
        try:
            assert started.wait(5)
            with pytest.raises(ForgeCandidateError, match="already been consumed"):
                receiver.receive(BytesIO(frame))
        finally:
            release.set()
        assert first.result(timeout=5) == _INPUTS
