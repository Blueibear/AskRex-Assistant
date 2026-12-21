"""Trusted-client vault primitives. Never expose keys or this API to remote callers.

The host supplies authenticated bindings, current grants and a one-shot approval
consumer. An absent binding locks personal operations. Each instance belongs to
one interactive client. Devices and maintenance clients get no vault handles.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from threading import RLock, Timer

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class Access(Enum):
    HOUSEHOLD = "household"
    PERSONAL = "personal"
    SENSITIVE = "sensitive"


class Operation(Enum):
    LIGHT_STATUS = "light_status"
    READ = "read"
    WRITE = "write"
    RECOVERY = "recovery"


@dataclass(frozen=True)
class Binding:
    user: str
    session: str
    device: str


@dataclass(frozen=True)
class Scope:
    owner: str
    shared: bool = False


def _valid(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def _context(scope: Scope, kind: str, record: str) -> bytes:
    if not _valid(scope.owner) or type(scope.shared) is not bool or not _valid(record):
        raise ValueError("Invalid storage scope")
    return json.dumps(["AskRex-v1", scope.shared, scope.owner, kind, record]).encode()


def new_key() -> bytes:
    return AESGCM.generate_key(bit_length=256)


def _cipher(key: bytes) -> AESGCM:
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("Expected a 256-bit key")
    return AESGCM(key)


def _seal(key: bytes, context: bytes, data: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + _cipher(key).encrypt(nonce, data, context)


def _open(key: bytes, context: bytes, data: bytes) -> bytes:
    if len(data) < 28:
        raise ValueError("Invalid envelope")
    return _cipher(key).decrypt(data[:12], data[12:], context)


def recover(scope: Scope, secret: bytes, kit: bytes) -> bytes:
    """Owner-side only. The independent random secret must be stored separately."""
    return _open(secret, _context(scope, "recovery", "v1"), kit)


class Vault:
    """One scoped, in-memory lease. Revalidate identity and grants at every use."""

    def __init__(
        self,
        current: Callable[[], Binding | None],
        granted: Callable[[Binding, Scope, Operation], bool],
        consume_recovery: Callable[[Binding, Scope, str], bool],
        *,
        clock: Callable[[], float] = time.monotonic,
        ttl: float = 300,
    ) -> None:
        if not math.isfinite(ttl) or not 0 < ttl <= 900:
            raise ValueError("Invalid lease duration")
        self._current = current
        self._granted = granted
        self._consume = consume_recovery
        self._clock = clock
        self._ttl = ttl
        self._mutex = RLock()
        self._timer: Timer | None = None
        self._lease: tuple[Binding, Scope, bytes, float] | None = None

    @staticmethod
    def access(op: Operation) -> Access:
        return {
            Operation.LIGHT_STATUS: Access.HOUSEHOLD,
            Operation.READ: Access.PERSONAL,
            Operation.WRITE: Access.PERSONAL,
            Operation.RECOVERY: Access.SENSITIVE,
        }[op]

    def lock(self) -> None:
        with self._mutex:
            self._lease = None
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def unlock(self, scope: Scope, key: bytes) -> None:
        """Called only after the owner's keystore has authenticated the user."""
        with self._mutex:
            self.lock()
            _context(scope, "record", "validate")
            _cipher(key)
            who = self._current()
            if (
                who is None
                or not all(_valid(x) for x in (who.user, who.session, who.device))
                or (not scope.shared and who.user != scope.owner)
                or not self._granted(who, scope, Operation.READ)
            ):
                raise PermissionError("Unlock denied")
            self._lease = (who, scope, key, self._clock() + self._ttl)
            timer = Timer(self._ttl, lambda: self._expire(timer))
            timer.daemon = True
            self._timer = timer
            timer.start()

    def _expire(self, timer: Timer) -> None:
        with self._mutex:
            if self._timer is timer:
                self.lock()

    def _authorize(self, op: Operation, approval: str = "") -> tuple[Scope, bytes]:
        if self._lease is None or self.access(op) is Access.HOUSEHOLD:
            raise PermissionError("Locked")
        who, scope, key, deadline = self._lease
        try:
            if self._current() != who or not self._granted(who, scope, op):
                raise PermissionError("Access denied")
            if self.access(op) is Access.SENSITIVE and (
                not approval
                or not self._clock() < deadline
                or not self._consume(who, scope, approval)
            ):
                raise PermissionError("Fresh approval required")
            if self._current() != who or not self._clock() < deadline or self._lease is None:
                raise PermissionError("Locked")
        except Exception:
            self.lock()
            raise
        return scope, key

    def seal(self, record: str, data: bytes) -> bytes:
        with self._mutex:
            scope, key = self._authorize(Operation.WRITE)
            return _seal(key, _context(scope, "record", record), data)

    def open_record(self, record: str, envelope: bytes) -> bytes:
        with self._mutex:
            scope, key = self._authorize(Operation.READ)
            try:
                return _open(key, _context(scope, "record", record), envelope)
            except Exception:
                self.lock()
                raise

    def recovery_kit(self, approval: str) -> tuple[bytes, bytes]:
        """Return (offline secret, encrypted kit) to a trusted owner UI only."""
        with self._mutex:
            scope, key = self._authorize(Operation.RECOVERY, approval)
            secret = new_key()
            return secret, _seal(secret, _context(scope, "recovery", "v1"), key)


def household_status(
    device: str,
    entity: str,
    granted: Callable[[str, str, Operation], bool],
    read_light: Callable[[str], bool],
) -> bool:
    """Trusted gateway supplies authenticated device and exact per-device grants."""
    if (
        not _valid(device)
        or not _valid(entity)
        or not entity.startswith("light.")
        or Vault.access(Operation.LIGHT_STATUS) is not Access.HOUSEHOLD
        or not granted(device, entity, Operation.LIGHT_STATUS)
    ):
        raise PermissionError("Device scope denied")
    status = read_light(entity)
    if type(status) is not bool:
        raise ValueError("Invalid light status")
    return status


class DictionaryStore:
    """Opaque snapshot per scope. Only a trusted local client supplies the directory."""

    def __init__(self, root: Path, vault: Vault) -> None:
        self._root = root
        self._vault = vault

    def _path(self, scope: Scope) -> Path:
        name = hashlib.sha256(_context(scope, "path", "dictionary")).hexdigest()
        return self._root / (name + ".vault")

    def save(self, data: bytes) -> None:
        with self._vault._mutex:
            scope, key = self._vault._authorize(Operation.WRITE)
            envelope = _seal(key, _context(scope, "dictionary", "v1"), data)
            path = self._path(scope)
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self._root, delete=False) as staged:
                temp = Path(staged.name)
                try:
                    staged.write(envelope)
                    staged.flush()
                    os.fsync(staged.fileno())
                    staged.close()
                    os.replace(temp, path)
                finally:
                    staged.close()
                    temp.unlink(missing_ok=True)

    def load(self) -> bytes:
        with self._vault._mutex:
            scope, key = self._vault._authorize(Operation.READ)
            data = self._path(scope).read_bytes()
            try:
                return _open(key, _context(scope, "dictionary", "v1"), data)
            except Exception:
                self._vault.lock()
                raise
