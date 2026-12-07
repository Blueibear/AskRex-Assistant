"""Initial interface-agnostic TurnEngine facade."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from threading import Lock
from typing import TypeVar

from rex.identity import validate_user_id
from rex.runtime.cancellation import TurnCancelledError, turn_cancellation_scope
from rex.runtime.events import EventKind, EventObserver, TurnEventStream
from rex.runtime.flight_recorder import turn_recording
from rex.runtime.turn import TurnContext

T = TypeVar("T")
_activity_lock = Lock()
_active_count = 0
_activity_epoch = 0


class TurnIdleWindow:
    """Process-local idle epoch that can hold admission during publication."""

    def __init__(self, epoch: int) -> None:
        self._epoch = epoch

    def __call__(self) -> bool:
        with _activity_lock:
            return _activity_epoch == self._epoch

    @contextmanager
    def hold_for_publication(self) -> Iterator[bool]:
        if not _activity_lock.acquire(blocking=False):
            yield False
            return
        try:
            yield _activity_epoch == self._epoch
        finally:
            _activity_lock.release()


def capture_turn_idle() -> TurnIdleWindow | None:
    """Capture a process-local idle window that ends when any turn starts."""
    with _activity_lock:
        if _active_count:
            return None
        return TurnIdleWindow(_activity_epoch)


class TurnEngine:
    """Wrap existing work with canonical events without changing its result contract."""

    def __init__(self, *, clock: Callable[[], int] = time.monotonic_ns) -> None:
        self._clock = clock
        self._active_turns: dict[str, TurnContext] = {}
        self._active_lock = Lock()

    def _register(self, context: TurnContext) -> None:
        global _active_count, _activity_epoch
        with self._active_lock:
            if context.turn_id in self._active_turns:
                raise RuntimeError(f"turn {context.turn_id} is already active")
            with _activity_lock:
                self._active_turns[context.turn_id] = context
                _active_count += 1
                _activity_epoch += 1

    def _unregister(self, context: TurnContext) -> None:
        global _active_count
        with self._active_lock:
            if self._active_turns.get(context.turn_id) is context:
                with _activity_lock:
                    self._active_turns.pop(context.turn_id)
                    _active_count -= 1

    def cancel_turn(self, turn_id: str, *, user_id: str, reason: str = "caller_cancelled") -> bool:
        """Cancel one active turn only when its validated owner matches."""
        try:
            validated_user = validate_user_id(user_id)
        except ValueError:
            return False
        with self._active_lock:
            context = self._active_turns.get(turn_id)
            if context is None or context.user_id != validated_user:
                return False
            return context.cancellation.cancel(reason)

    def execute(
        self,
        context: TurnContext,
        operation: Callable[[TurnEventStream], T],
        *,
        on_event: EventObserver | None = None,
    ) -> T:
        self._register(context)
        try:
            with (
                turn_recording(context, on_event) as observer,
                turn_cancellation_scope(context.cancellation),
            ):
                stream = TurnEventStream(context, clock=self._clock, observer=observer)
                stream.emit(EventKind.TURN_STARTED)
                try:
                    context.cancellation.raise_if_cancelled()
                    result = operation(stream)
                    if not stream.is_terminal:
                        context.cancellation.raise_if_cancelled()
                except TurnCancelledError as exc:
                    if not stream.is_terminal:
                        stream.finish(EventKind.CANCELLED, {"reason": exc.reason})
                    raise
                except Exception as exc:
                    if not stream.is_terminal:
                        stream.finish(EventKind.FAILED, {"exception_type": type(exc).__name__})
                    raise
                if not stream.is_terminal:
                    stream.finish(EventKind.COMPLETED)
                return result
        finally:
            self._unregister(context)

    async def execute_async(
        self,
        context: TurnContext,
        operation: Callable[[TurnEventStream], Awaitable[T]],
        *,
        on_event: EventObserver | None = None,
    ) -> T:
        """Async counterpart to :meth:`execute` with identical lifecycle semantics."""
        self._register(context)
        try:
            with (
                turn_recording(context, on_event) as observer,
                turn_cancellation_scope(context.cancellation),
            ):
                stream = TurnEventStream(context, clock=self._clock, observer=observer)
                stream.emit(EventKind.TURN_STARTED)
                try:
                    context.cancellation.raise_if_cancelled()
                    result = await operation(stream)
                    if not stream.is_terminal:
                        context.cancellation.raise_if_cancelled()
                except asyncio.CancelledError:
                    context.cancellation.cancel("task_cancelled")
                    reason = context.cancellation.reason or "task_cancelled"
                    if not stream.is_terminal:
                        stream.finish(EventKind.CANCELLED, {"reason": reason})
                    raise
                except TurnCancelledError as exc:
                    if not stream.is_terminal:
                        stream.finish(EventKind.CANCELLED, {"reason": exc.reason})
                    raise
                except Exception as exc:
                    if not stream.is_terminal:
                        stream.finish(EventKind.FAILED, {"exception_type": type(exc).__name__})
                    raise
                if not stream.is_terminal:
                    stream.finish(EventKind.COMPLETED)
                return result
        finally:
            self._unregister(context)
