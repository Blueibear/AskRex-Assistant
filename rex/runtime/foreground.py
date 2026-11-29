"""Content-free foreground leases shared by cooperating Rex processes."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from functools import partial
from pathlib import Path
from re import fullmatch
from typing import ParamSpec, TypeVar
from uuid import uuid4

from rex.file_transactions import (
    _try_os_lock,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)

_LEASE_LIMIT = 128
_REGISTRATION_TIMEOUT = 0.1
_OBSERVED_LEASE_SUFFIX = ".observed.lease"
_P = ParamSpec("_P")
_T = TypeVar("_T")


class _ForegroundWorkers:
    """Keep an event-loop-owned lease until the last submitted worker settles."""

    def __init__(self, lease: AbstractContextManager[None]) -> None:
        self.lease = lease
        self.pending = 0
        self.finished = False

    def worker_done(self, future: asyncio.Future[_T]) -> None:
        if not future.cancelled():
            future.exception()  # A cancelled waiter may no longer consume the result.
        self.pending -= 1
        if self.finished and not self.pending:
            self.lease.__exit__(None, None, None)

    def finish(self) -> None:
        self.finished = True
        if not self.pending:
            self.lease.__exit__(None, None, None)


_workers: ContextVar[_ForegroundWorkers | None] = ContextVar("foreground_workers", default=None)


def start_foreground_thread(
    work: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> asyncio.Future[_T]:
    """Submit work whose resource use can survive cancellation of its waiter."""
    workers = _workers.get()
    if workers is None:
        return asyncio.create_task(asyncio.to_thread(work, *args, **kwargs))
    if workers.finished:
        raise RuntimeError("Foreground interaction has ended")
    context = copy_context()
    # Executor work can start its own event loop. This lease stays owned by
    # the submitting loop and already tracks the outer worker until it ends.
    context.run(_workers.set, None)
    bound_work = partial(context.run, work, *args, **kwargs)
    future = asyncio.get_running_loop().run_in_executor(None, bound_work)
    workers.pending += 1
    future.add_done_callback(workers.worker_done)
    return future


async def foreground_to_thread(
    work: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Run a tracked worker without releasing its lease on waiter cancellation."""
    if _workers.get() is None:
        return await asyncio.to_thread(work, *args, **kwargs)
    return await asyncio.shield(start_foreground_thread(work, *args, **kwargs))


class ForegroundIdleWindow:
    """A captured idle epoch that can order publication against foreground admission."""

    def __init__(self, activity: ForegroundActivity, token: bytes) -> None:
        self._activity = activity
        self._token = token

    @contextmanager
    def hold_for_publication(self) -> Iterator[bool]:
        """Hold the admission lock for the final replacement only, without waiting."""
        activity = self._activity
        activity._check_paths()
        with file_transaction(activity._epoch, timeout=0):
            activity._check_paths()
            yield activity._read_epoch() == self._token

    def __call__(self) -> bool:
        try:
            with self.hold_for_publication() as current:
                return current
        except OSError:
            return False


class ForegroundActivity:
    """Track opted-in entry points without holding a lock over background work.

    A lease's OS lock survives for the foreground operation and is released by
    the OS on process exit. Each admission removes the current idle epoch, even
    if the foreground work ends before the next probe. Only cooperating entry
    points are observed.
    """

    def __init__(self, state_dir: Path) -> None:
        self._directory = state_dir / "foreground"
        self._epoch = self._directory / "idle"

    @contextmanager
    def track_workers(self) -> Iterator[None]:
        """Keep the foreground lease for this interaction and its executor work."""
        lease = self.enter()
        lease.__enter__()
        workers = _ForegroundWorkers(lease)
        token = _workers.set(workers)
        try:
            yield
        finally:
            _workers.reset(token)
            workers.finish()

    def _check_paths(self) -> None:
        if any(
            is_redirected_path(path)
            for path in (
                self._directory.parent,
                self._directory,
                self._epoch,
                lock_path_for(self._epoch),
            )
        ):
            raise OSError("Redirected foreground state")

    @contextmanager
    def enter(
        self,
        *,
        completed: Callable[[], bool] | None = None,
        observation_id: str | None = None,
    ) -> Iterator[None]:
        """Track local work, or retain evidence of unconfirmed external work."""
        suffix = _OBSERVED_LEASE_SUFFIX if completed is not None else ".lease"
        if observation_id is not None and completed is None:
            raise ValueError("An observer ID requires completion tracking")
        path = (
            self._observer_path(observation_id)
            if observation_id is not None
            else self._directory / f"{uuid4().hex}{suffix}"
        )
        self._check_paths()
        with ExitStack() as lease_stack:
            with file_transaction(self._epoch, timeout=_REGISTRATION_TIMEOUT):
                self._check_paths()
                self._epoch.unlink(missing_ok=True)
                lease = lease_stack.enter_context(path.open("x+b"))
                # Windows byte-range locks need a byte to probe consistently.
                lease.write(b"\0")
                lease.flush()
                if not _try_os_lock(lease):
                    raise OSError("Could not lock new foreground lease")
            try:
                yield
            finally:
                lease_stack.close()
                if completed is None or completed():
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        # A probe can reap an unlocked local lease.
                        pass

    def _observer_path(self, observation_id: str) -> Path:
        if not fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", observation_id):
            raise ValueError("Invalid foreground observation ID")
        return self._directory / f"{observation_id}{_OBSERVED_LEASE_SUFFIX}"

    def confirm_observer_complete(self, observation_id: str) -> bool:
        """Retire the exact observation after its trusted parent confirms completion."""
        path = self._observer_path(observation_id)
        self._check_paths()
        with file_transaction(self._epoch, timeout=_REGISTRATION_TIMEOUT):
            self._check_paths()
            if is_redirected_path(path):
                return False
            try:
                with path.open("r+b") as lease:
                    if not _try_os_lock(lease):
                        return False
            except FileNotFoundError:
                return True
            self._check_paths()
            if is_redirected_path(path):
                return False
            path.unlink(missing_ok=True)
            return True

    def _read_epoch(self) -> bytes | None:
        try:
            with self._epoch.open("rb") as handle:
                return handle.read(33)
        except FileNotFoundError:
            return None

    def capture_idle(self) -> ForegroundIdleWindow | None:
        """Capture current idle evidence, or defer when activity is uncertain."""
        leases: list[Path] = []
        try:
            self._check_paths()
            with file_transaction(self._epoch, timeout=0):
                self._check_paths()
                token = self._read_epoch()
                if token is None:
                    token = uuid4().hex.encode("ascii")
                    self._epoch.write_bytes(token)
                if len(token) != 32:
                    return None
                with os.scandir(self._directory) as entries:
                    for entry in entries:
                        if entry.name.endswith(".lease"):
                            leases.append(self._directory / entry.name)
                            if len(leases) == _LEASE_LIMIT:
                                break
            busy = False
            for path in leases:
                # The observer can exit while the actual work is still active.
                # Only its explicit completion can remove this evidence.
                if path.name.endswith(_OBSERVED_LEASE_SUFFIX):
                    return None
                if is_redirected_path(path):
                    return None
                try:
                    with path.open("r+b") as lease:
                        if not _try_os_lock(lease):
                            busy = True
                            continue
                    path.unlink(missing_ok=True)
                except FileNotFoundError:
                    continue
            if busy or len(leases) == _LEASE_LIMIT:
                return None
        except OSError:
            return None

        window = ForegroundIdleWindow(self, token)
        return window if window() else None


def configured_foreground_activity() -> ForegroundActivity | None:
    """Opt in separate bridge processes to the same runtime's idle rehearsal."""
    if os.environ.get("ASKREX_TRACK_FOREGROUND") != "1":
        return None

    from rex.background.paths import BackgroundPaths
    from rex.runtime_paths import runtime_root

    return ForegroundActivity(BackgroundPaths.from_runtime_root(runtime_root()).state_dir)


def track_runtime_foreground() -> AbstractContextManager[None]:
    """Cover synchronous work and event loops that drain before returning."""
    activity = configured_foreground_activity()
    return activity.enter() if activity is not None else nullcontext()
