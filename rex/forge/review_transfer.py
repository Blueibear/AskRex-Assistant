"""Private handoff of inert Forge inputs from a trusted review coordinator."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from threading import Lock
from typing import BinaryIO

from .candidate import (
    _SHA256,
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_PACKAGE_BYTES,
    ForgeCandidateError,
    is_portable_package_path,
)
from .source_review import (
    _MAX_ARTIFACT_REVIEW_BYTES,
    _MAX_REQUIREMENTS_BYTES,
    _MAX_WHEEL_REVIEW_BYTES,
    _WHEEL_BASENAME,
)

_VERSION = b"RFX1"
_HEADER = struct.Struct("!4sI")
_LENGTH = struct.Struct("!H")
_MEMBER = struct.Struct("!HI")
_DIGEST_LENGTH = 64
_KEY_LENGTH = _TAG_LENGTH = 32
# Every reviewed wheel needs at least one 64-character hash in requirements.txt.
_MAX_WHEELS = _MAX_REQUIREMENTS_BYTES // _DIGEST_LENGTH
_MAX_NAME = 255
_MAX_BODY = (
    MAX_PACKAGE_BYTES
    + _MAX_ARTIFACT_REVIEW_BYTES
    + 2 * (_DIGEST_LENGTH + _LENGTH.size)
    + (MAX_FILES + _MAX_WHEELS) * (_MEMBER.size + _MAX_NAME)
)


@dataclass(frozen=True, slots=True)
class _ReviewedInputs:
    """Inert byte snapshots and opaque bindings from one completed static review."""

    candidate_digest: str
    publisher_digest: str
    candidate_files: tuple[tuple[str, bytes], ...] = field(repr=False)
    wheel_files: tuple[tuple[str, bytes], ...] = field(repr=False)

    @property
    def digest(self) -> str:
        # Include the individual candidate files so a receiver can check them
        # without access to the owner, workspace, or original proposal.
        if not _SHA256.fullmatch(self.candidate_digest) or not _SHA256.fullmatch(
            self.publisher_digest
        ):
            raise ForgeCandidateError("Forge evaluation input has an invalid review binding")
        if not 1 <= len(self.candidate_files) <= MAX_FILES:
            raise ForgeCandidateError("Forge evaluation input has an invalid candidate file count")
        candidate = _file_hashes(
            self.candidate_files,
            is_portable_package_path,
            file_limit=MAX_FILE_BYTES,
            total_limit=MAX_PACKAGE_BYTES,
        )
        wheels = _file_hashes(
            self.wheel_files,
            lambda name: _WHEEL_BASENAME.fullmatch(name) is not None,
            file_limit=_MAX_WHEEL_REVIEW_BYTES,
            total_limit=_MAX_ARTIFACT_REVIEW_BYTES,
        )
        binding = [
            "askrex-forge-static-inputs-v2",
            self.candidate_digest,
            self.publisher_digest,
            candidate,
            wheels,
        ]
        return hashlib.sha256(
            json.dumps(binding, separators=(",", ":")).encode("ascii")
        ).hexdigest()

    def require_digest(self, expected_sha256: str) -> None:
        """Compare received bytes against the pin supplied by the trusted review coordinator."""
        if not _SHA256.fullmatch(expected_sha256) or self.digest != expected_sha256:
            raise ForgeCandidateError(
                "Forge evaluation input differs from the pinned static review"
            )


def _file_hashes(
    files: tuple[tuple[str, bytes], ...],
    valid_name: Callable[[str], bool],
    *,
    file_limit: int,
    total_limit: int,
) -> list[tuple[str, str]]:
    hashes = []
    seen: set[str] = set()
    for name, data in files:
        if not valid_name(name) or name.casefold() in seen:
            raise ForgeCandidateError("Forge evaluation input has an invalid file name")
        if type(data) is not bytes or not 0 < len(data) <= min(file_limit, total_limit):
            raise ForgeCandidateError("Forge evaluation input exceeds its file size limits")
        seen.add(name.casefold())
        total_limit -= len(data)
        hashes.append((name, hashlib.sha256(data).hexdigest()))
    return sorted(hashes)


def encode_reviewed_inputs(
    inputs: _ReviewedInputs, *, expected_digest: str, transfer_key: bytes
) -> bytes:
    """Prepare a frame for a private channel with a fresh, independently provisioned key."""
    _require_key(transfer_key)
    inputs.require_digest(expected_digest)
    if len(inputs.wheel_files) > _MAX_WHEELS:
        raise ForgeCandidateError("Forge transfer has too many wheels")
    parts = [inputs.candidate_digest.encode("ascii"), inputs.publisher_digest.encode("ascii")]
    for files in (inputs.candidate_files, inputs.wheel_files):
        parts.append(_LENGTH.pack(len(files)))
        for name, data in files:
            encoded_name = name.encode("ascii")
            parts.extend((_MEMBER.pack(len(encoded_name), len(data)), encoded_name, data))

    header = _HEADER.pack(_VERSION, sum(map(len, parts)))
    signature = hmac.new(transfer_key, header, "sha256")
    for part in parts:
        signature.update(part)
    return b"".join((header, *parts, signature.digest()))


def prepare_review_transfer(
    inputs: _ReviewedInputs, *, expected_digest: str
) -> tuple[bytes, bytes]:
    """Prepare a private bootstrap and a frame for separate inherited streams."""
    key = secrets.token_bytes(_KEY_LENGTH)
    frame = encode_reviewed_inputs(inputs, expected_digest=expected_digest, transfer_key=key)
    return expected_digest.encode("ascii") + key, frame


class ReviewedInputReceiver:
    """Accept one attempt on a buffered private stream provisioned by the coordinator."""

    def __init__(self, *, expected_digest: str, transfer_key: bytes) -> None:
        if not _SHA256.fullmatch(expected_digest):
            raise ForgeCandidateError("Forge transfer requires a valid review pin")
        _require_key(transfer_key)
        self._expected_digest = expected_digest
        self._transfer_key: bytes | None = transfer_key
        self._lock = Lock()

    @classmethod
    def from_bootstrap(cls, stream: BinaryIO) -> ReviewedInputReceiver:
        """Read the pin and one-use key from the trusted launcher before receiving the frame."""
        pin = _read_exact(stream, _DIGEST_LENGTH)
        key = _read_exact(stream, _KEY_LENGTH)
        if stream.read(1):
            raise ForgeCandidateError("Forge transfer bootstrap has trailing bytes")
        try:
            expected_digest = pin.decode("ascii")
        except UnicodeDecodeError:
            raise ForgeCandidateError("Forge transfer requires a valid review pin") from None
        return cls(expected_digest=expected_digest, transfer_key=key)

    def receive(self, stream: BinaryIO) -> _ReviewedInputs:
        # Claim the key before any read. Even an invalid or interrupted transfer retires it.
        with self._lock:
            key = self._transfer_key
            self._transfer_key = None
        if key is None:
            raise ForgeCandidateError("Forge transfer has already been consumed")

        header = _read_exact(stream, _HEADER.size)
        version, size = _HEADER.unpack(header)
        if version != _VERSION or not 0 < size <= _MAX_BODY:
            raise ForgeCandidateError("Forge transfer has an invalid header")
        body = _read_exact(stream, size)
        tag = _read_exact(stream, _TAG_LENGTH)
        signature = hmac.new(key, header, "sha256")
        signature.update(body)
        if not hmac.compare_digest(tag, signature.digest()):
            raise ForgeCandidateError("Forge transfer authentication failed")
        if stream.read(1):
            raise ForgeCandidateError("Forge transfer has trailing bytes")

        payload = BytesIO(body)
        try:
            inputs = _ReviewedInputs(
                _read_exact(payload, _DIGEST_LENGTH).decode("ascii"),
                _read_exact(payload, _DIGEST_LENGTH).decode("ascii"),
                _read_files(payload, MAX_FILES, MAX_FILE_BYTES, MAX_PACKAGE_BYTES),
                _read_files(
                    payload, _MAX_WHEELS, _MAX_WHEEL_REVIEW_BYTES, _MAX_ARTIFACT_REVIEW_BYTES
                ),
            )
        except UnicodeDecodeError:
            raise ForgeCandidateError("Forge transfer contains invalid text") from None
        if payload.read(1):
            raise ForgeCandidateError("Forge transfer has trailing payload bytes")
        inputs.require_digest(self._expected_digest)
        return inputs


def _require_key(key: bytes) -> None:
    if type(key) is not bytes or len(key) != _KEY_LENGTH:
        raise ForgeCandidateError("Forge transfer requires a 32-byte private key")


def _read_exact(stream: BinaryIO, length: int) -> bytes:
    data = stream.read(length)
    if len(data) != length:
        raise ForgeCandidateError("Forge transfer ended early")
    return data


def _read_files(
    stream: BinaryIO, count_limit: int, file_limit: int, total_limit: int
) -> tuple[tuple[str, bytes], ...]:
    (count,) = _LENGTH.unpack(_read_exact(stream, _LENGTH.size))
    if count > count_limit:
        raise ForgeCandidateError("Forge transfer has too many files")
    files = []
    for _ in range(count):
        name_size, size = _MEMBER.unpack(_read_exact(stream, _MEMBER.size))
        if not 0 < name_size <= _MAX_NAME or not 0 < size <= min(file_limit, total_limit):
            raise ForgeCandidateError("Forge transfer exceeds its file size limits")
        name = _read_exact(stream, name_size).decode("ascii")
        files.append((name, _read_exact(stream, size)))
        total_limit -= size
    return tuple(files)
