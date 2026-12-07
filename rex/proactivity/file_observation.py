"""Bound one resident NTFS metadata observation without blocking the scheduler."""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from multiprocessing.process import BaseProcess
from struct import Struct
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

from rex.proactivity.file_source import FileMetadata, FileSourceReview

if TYPE_CHECKING:
    from multiprocessing.connection import _ConnectionBase

_CHECK_ACCESS = b"?"
_ALLOW_ACCESS = b"+"
_UNAVAILABLE = b"-"
_METADATA = Struct("!QQQ")
_REAP_SECONDS = 0.25
FILE_CHANGE_MAX_AGE = timedelta(seconds=90)


@dataclass(frozen=True, slots=True)
class FileObservation:
    """One authorized local sample. Callers retain it only in memory."""

    grant_id: str = field(repr=False)
    revision: int
    generation: str = field(repr=False)
    captured_at: datetime
    captured_monotonic: float
    metadata: FileMetadata = field(repr=False)

    def follows(self, previous: FileObservation) -> bool:
        max_gap = FILE_CHANGE_MAX_AGE
        return (
            (self.grant_id, self.revision, self.generation)
            == (previous.grant_id, previous.revision, previous.generation)
            and 0 < self.captured_monotonic - previous.captured_monotonic <= max_gap.total_seconds()
            and timedelta(0) < self.captured_at - previous.captured_at <= max_gap
        )

    def records_change_from(self, previous: FileObservation) -> bool:
        return self.follows(previous) and self.metadata.changed_at > previous.metadata.changed_at


def _observe_file_worker(channel: _ConnectionBase, source: FileSourceReview) -> None:
    """The disposable child uses the parent's live authority at each probe check."""
    with channel:

        def is_current() -> bool:
            channel.send_bytes(_CHECK_ACCESS)
            return channel.recv_bytes(1) == _ALLOW_ACCESS

        try:
            metadata = source.observe(source.owner_id, source.target, is_current=is_current)
            if metadata is None:
                channel.send_bytes(_UNAVAILABLE)
            else:
                channel.send_bytes(
                    _METADATA.pack(metadata.changed_at, metadata.written_at, metadata.size)
                )
        except Exception:
            # A broken pipe or private host error is observed only as a missing sample.
            return


class BoundedFileObserver:
    """Keep at most one observation child, even if Windows delays its termination."""

    def __init__(self, *, timeout_seconds: float = 5.0) -> None:
        if not 0 < timeout_seconds <= 10.0:
            raise ValueError("Invalid file observation timeout")
        self._timeout = timeout_seconds
        self._lock = Lock()
        self._worker: BaseProcess | None = None

    def _reap_worker(self) -> None:
        worker = self._worker
        if worker is None:
            return
        if worker.is_alive():
            worker.terminate()
            worker.join(_REAP_SECONDS)
        if not worker.is_alive():
            worker.join(0)
            worker.close()
            self._worker = None

    def observe(
        self, source: FileSourceReview, *, is_current: Callable[[], bool]
    ) -> FileMetadata | None:
        """Return a checked sample, or withhold it on denial, failure or timeout."""
        if os.name != "nt" or not self._lock.acquire(blocking=False):
            return None
        try:
            self._reap_worker()
            if self._worker is not None or is_current() is not True:
                return None
            deadline = monotonic() + self._timeout
            spawn = multiprocessing.get_context("spawn")
            parent, child = spawn.Pipe()
            with parent, child:
                # The private source travels over spawn's inherited pipe, never in argv.
                worker = spawn.Process(
                    target=_observe_file_worker, args=(child, source), daemon=True
                )
                worker.start()
                self._worker = worker
                child.close()
                return self._receive(parent, deadline, is_current)
        except (EOFError, OSError, ValueError):
            return None
        finally:
            try:
                self._reap_worker()
            finally:
                self._lock.release()

    @staticmethod
    def _receive(
        channel: _ConnectionBase, deadline: float, is_current: Callable[[], bool]
    ) -> FileMetadata | None:
        while (remaining := deadline - monotonic()) > 0 and channel.poll(remaining):
            message = channel.recv_bytes(_METADATA.size)
            if message == _CHECK_ACCESS:
                if is_current() is not True or monotonic() >= deadline:
                    return None
                channel.send_bytes(_ALLOW_ACCESS)
                continue
            if len(message) == _METADATA.size and is_current() is True and monotonic() < deadline:
                return FileMetadata(*_METADATA.unpack(message))
            return None
        return None
