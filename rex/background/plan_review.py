"""Bridge one exact plan step review to the resident desktop channel (PERF-02).

A typed plan runs in a worker thread, while the resident desktop channel lives
on Core's event loop and allows exactly one signed preview/confirm round per
connection. ``SingleRoundReview.confirm`` is the ``confirm`` callable for
``rex.actions.plan_approvals.owner_review_resolver``: it hands the preview to
the event loop, waits a bounded time for the owner's answer, and treats any
error, timeout, cancellation or non-``True`` answer as no. A second review in
the same connection is refused without prompting, so later steps that need
confirmation stay blocked rather than being approved by an earlier answer.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Awaitable, Callable

from rex.background.desktop_agent import DESKTOP_LIGHT_CONFIRM_TIMEOUT, DESKTOP_PROOF_TIMEOUT

PLAN_REVIEW_TIMEOUT = DESKTOP_LIGHT_CONFIRM_TIMEOUT + DESKTOP_PROOF_TIMEOUT


class SingleRoundReview:
    """One owner review round, requested from a worker thread."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        exchange: Callable[[str], Awaitable[object]],
        *,
        timeout: float = PLAN_REVIEW_TIMEOUT,
    ) -> None:
        if timeout <= 0 or timeout > PLAN_REVIEW_TIMEOUT:
            raise ValueError("review timeout is out of bounds")
        self._loop = loop
        self._exchange = exchange
        self._timeout = timeout
        self._lock = threading.Lock()
        self._used = False

    @property
    def used(self) -> bool:
        with self._lock:
            return self._used

    def confirm(self, preview: str) -> bool:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        # Blocking the event loop on its own review would deadlock it.
        if running is self._loop or not isinstance(preview, str):
            return False
        with self._lock:
            if self._used:
                return False
            self._used = True
        answer = self._answer(preview)
        try:
            future = asyncio.run_coroutine_threadsafe(answer, self._loop)
        except RuntimeError:
            answer.close()
            return False
        try:
            return future.result(timeout=self._timeout) is True
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError, Exception):
            # A late answer after the deadline is discarded with its task.
            future.cancel()
            return False

    async def _answer(self, preview: str) -> object:
        return await self._exchange(preview)


__all__ = ["PLAN_REVIEW_TIMEOUT", "SingleRoundReview"]
