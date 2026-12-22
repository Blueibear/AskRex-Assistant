"""Cross-process file transactions for small JSON stores.

``os.replace`` makes one file replacement atomic, but a load/modify/save
sequence is only atomic when every writer serializes on the same lock.
:func:`file_transaction` provides that lock:

* an OS advisory lock on a sibling ``<name>.lock`` file serializes processes
  (``msvcrt.locking`` on Windows, ``fcntl.flock`` on POSIX);
* a process-wide reentrant lock keyed by the resolved lock path serializes
  threads and independently constructed store objects inside one process,
  and makes nested acquisition by the same thread safe (Windows byte-range
  locks are per handle, so a second handle in one process would deadlock).

Acquisition is bounded: a holder that does not release within the timeout
raises :class:`FileLockTimeoutError`, an ``OSError`` subclass, so callers
fail closed rather than proceeding without the lock.  The OS releases an
advisory lock when its holder process dies, so a crash cannot strand it.

:func:`atomic_write_text` writes a sibling temporary file, flushes and
fsyncs it, then replaces the target.  A crash or failure before the replace
leaves the previous file intact.
"""

from __future__ import annotations

import errno
import importlib
import logging
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, BinaryIO

# FILE_ATTRIBUTE_REPARSE_POINT (Windows SDK); inspect any returned attribute bits.
_REPARSE_POINT_FLAG = 0x400

DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0
_POLL_SECONDS = 0.02
_CONTENDED_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})
_STAGED_SUFFIX = re.compile(r"[a-z0-9_]{8}\.tmp")
logger = logging.getLogger(__name__)


class FileLockTimeoutError(OSError):
    """Another thread or process held the store lock past the bounded wait."""


class _PathLock:
    __slots__ = ("depth", "handle", "lock", "owner")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.depth = 0
        self.handle: BinaryIO | None = None
        self.owner: int | None = None


_REGISTRY: dict[str, _PathLock] = {}
_REGISTRY_GUARD = threading.Lock()


def _registry_entry(lock_path: Path) -> _PathLock:
    key = os.path.normcase(str(lock_path.resolve()))
    with _REGISTRY_GUARD:
        entry = _REGISTRY.get(key)
        if entry is None:
            entry = _PathLock()
            _REGISTRY[key] = entry
        return entry


def _os_lock_module() -> Any:
    return importlib.import_module("msvcrt" if os.name == "nt" else "fcntl")


def _try_os_lock(handle: BinaryIO) -> bool:
    module = _os_lock_module()
    handle.seek(0)
    try:
        if os.name == "nt":
            module.locking(handle.fileno(), module.LK_NBLCK, 1)
        else:
            module.flock(handle.fileno(), module.LOCK_EX | module.LOCK_NB)
    except OSError as exc:
        if exc.errno in _CONTENDED_ERRNOS:
            return False
        raise
    return True


def _os_unlock(handle: BinaryIO) -> None:
    module = _os_lock_module()
    handle.seek(0)
    if os.name == "nt":
        module.locking(handle.fileno(), module.LK_UNLCK, 1)
    else:
        module.flock(handle.fileno(), module.LOCK_UN)


def lock_path_for(path: Path | str) -> Path:
    target = Path(path)
    return target.with_name(target.name + ".lock")


def is_redirected_path(path: Path) -> bool:
    """Detect an existing symlink or Windows reparse point without following it."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_FLAG)


def discard_locked_stages(target: Path) -> None:
    """Remove this target's leftover NamedTemporaryFile stages under its lock."""
    if not holds_file_transaction(target):
        raise RuntimeError("Stage cleanup requires the target transaction")
    prefix = f".{target.name}."
    try:
        if any(is_redirected_path(path) for path in (target.parent, target, lock_path_for(target))):
            return
        for candidate in target.parent.iterdir():
            if not candidate.name.startswith(prefix) or not _STAGED_SUFFIX.fullmatch(
                candidate.name[len(prefix) :]
            ):
                continue
            try:
                info = candidate.lstat()
                redirected = (
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                )
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not redirected:
                    candidate.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("Could not discard a staged snapshot (%s)", type(exc).__name__)
    except OSError as exc:
        logger.warning("Could not check for staged snapshots (%s)", type(exc).__name__)


@contextmanager
def file_transaction(
    path: Path | str,
    *,
    timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    discard_abandoned_stages: bool = False,
    before_stage_cleanup: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Hold the exclusive cross-process lock guarding *path*.

    Reentrant for the owning thread.  Raises :class:`FileLockTimeoutError`
    when the lock cannot be obtained within *timeout* seconds.
    Opt in to stage cleanup only when every writer of this target uses this
    lock. Cleanup runs on outermost acquisition, before a writer can stage data.
    A caller's storage validation can run under the lock before cleanup.
    """
    if timeout < 0:
        raise ValueError("timeout must not be negative")
    lock_path = lock_path_for(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    entry = _registry_entry(lock_path)
    deadline = time.monotonic() + timeout
    if not entry.lock.acquire(timeout=timeout):
        raise FileLockTimeoutError(errno.EAGAIN, "store lock is busy")
    try:
        if entry.depth == 0:
            # Windows can lock beyond EOF. Writing a sentinel before locking can
            # collide with another process that has already locked byte zero.
            handle: BinaryIO = lock_path.open("a+b")
            try:
                while not _try_os_lock(handle):
                    if time.monotonic() >= deadline:
                        raise FileLockTimeoutError(errno.EAGAIN, "store lock is busy")
                    time.sleep(_POLL_SECONDS)
            except BaseException:
                handle.close()
                raise
            entry.handle = handle
            entry.owner = threading.get_ident()
        entry.depth += 1
        try:
            if discard_abandoned_stages and entry.depth == 1:
                if before_stage_cleanup is not None:
                    before_stage_cleanup()
                discard_locked_stages(Path(path))
            yield
        finally:
            entry.depth -= 1
            if entry.depth == 0 and entry.handle is not None:
                handle = entry.handle
                entry.handle = None
                entry.owner = None
                try:
                    _os_unlock(handle)
                finally:
                    handle.close()
    finally:
        entry.lock.release()


def holds_file_transaction(path: Path | str) -> bool:
    """True when the current thread holds the lock guarding *path*."""
    entry = _registry_entry(lock_path_for(path))
    return entry.depth > 0 and entry.owner == threading.get_ident()


@contextmanager
def _staged_text(target: Path, text: str | bytes) -> Iterator[Path]:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            if isinstance(text, bytes):
                handle.buffer.write(text)
            else:
                handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        yield temporary
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _sync_parent(target: Path) -> None:
    if os.name != "nt":
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def atomic_write_text(
    path: Path | str, text: str, *, before_replace: Callable[[], None] | None = None
) -> None:
    """Durably replace *path* with *text*."""
    target = Path(path)
    with _staged_text(target, text) as temporary:
        if before_replace is not None:
            before_replace()
        os.replace(temporary, target)
        _sync_parent(target)


def replace_locked_text_files(
    updates: list[tuple[Path, str]], *, before_replace: Callable[[], None]
) -> None:
    """Stage related files and restore prior contents on an in-process failure.

    Callers hold all affected locks and must order publication to fail closed if
    interrupted. A process crash can interrupt a sequence of filesystem replaces.
    """
    with ExitStack() as stack:
        replacements: list[tuple[Path, Path, Path | None]] = []
        for target, text in updates:
            staged = stack.enter_context(_staged_text(target, text))
            try:
                previous = target.read_bytes()
            except FileNotFoundError:
                backup = None
            else:
                backup = stack.enter_context(_staged_text(target, previous))
            replacements.append((target, staged, backup))

        published: list[tuple[Path, Path | None]] = []
        try:
            for target, staged, backup in replacements:
                before_replace()
                os.replace(staged, target)
                published.append((target, backup))
                _sync_parent(target)
        except Exception:
            rollback_error: OSError | None = None
            for target, backup in reversed(published):
                try:
                    if backup is None:
                        target.unlink(missing_ok=True)
                    else:
                        os.replace(backup, target)
                    _sync_parent(target)
                except OSError as exc:
                    rollback_error = exc
            if rollback_error is not None:
                raise OSError(
                    "Unable to restore all files after a failed update"
                ) from rollback_error
            raise


def quarantine_file(path: Path | str, *, label: str = "corrupt") -> Path:
    """Move an unreadable store aside, keeping its exact bytes for recovery."""
    target = Path(path)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    for attempt in range(100):
        suffix = f".{label}-{stamp}" + (f"-{attempt}" if attempt else "")
        destination = target.with_name(target.name + suffix)
        if not destination.exists():
            os.replace(target, destination)
            return destination
    raise OSError(errno.EEXIST, "no free quarantine name")


__all__ = [
    "DEFAULT_LOCK_TIMEOUT_SECONDS",
    "FileLockTimeoutError",
    "atomic_write_text",
    "file_transaction",
    "holds_file_transaction",
    "is_redirected_path",
    "lock_path_for",
    "quarantine_file",
]
