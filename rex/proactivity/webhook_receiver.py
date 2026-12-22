"""In-process admission for one private webhook sender."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic_ns
from typing import Generic, TypeVar

from rex.agents.run import AgentOccurrenceClaimed, MonitorOccurrence
from rex.agents.runtime import AgentMonitorJournalUnavailable, AgentRuntime
from rex.credentials import CredentialManager
from rex.proactivity.unattended import AgentConsentTarget
from rex.proactivity.webhook_source import WebhookEnvelope, WebhookEnvelopeError, WebhookSender
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)

_ADMISSION_SECONDS = 5
logger = logging.getLogger(__name__)
T = TypeVar("T")


def _owner_credentials(owner: str) -> CredentialManager:
    return CredentialManager(scope="user", user_id=owner)


class PrivateWebhookReceiver(Generic[T]):
    """A cold, bounded adapter with no route, enrollment or background worker."""

    def __init__(
        self,
        runtime: AgentRuntime[T],
        sender: WebhookSender,
        target: AgentConsentTarget,
        *,
        current_sender: Callable[[], WebhookSender | None],
        credentials_for_owner: Callable[[str], CredentialManager] = _owner_credentials,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._runtime = runtime
        self._sender = sender
        self._target = target
        self._current_sender = current_sender
        self._credentials_for_owner = credentials_for_owner
        self._clock = clock
        self._active: asyncio.Task[None] | None = None

    async def receive(
        self,
        *,
        method: str,
        path: str,
        content_type: str,
        headers: tuple[tuple[str, str], ...],
        body: bytes,
    ) -> int:
        """Return the bodyless status for an already byte-bounded request."""
        try:
            envelope = WebhookEnvelope.parse(
                method=method, path=path, content_type=content_type, headers=headers, body=body
            )
        except WebhookEnvelopeError as exc:
            return exc.status
        if self._active is not None:
            return 503

        sender = self._sender
        deadline = monotonic_ns() + _ADMISSION_SECONDS * 1_000_000_000
        context = TurnContext.create(
            user_id=sender.owner_user_id,
            scope=TurnScope.USER,
            source=TurnSource.ASSISTANT,
            device_id=None,
            response_mode=ResponseMode.AUTOMATION,
            authorization=AuthorizationSnapshotRef("private-webhook", "live-owner-grant"),
            timeout_seconds=30,
        )
        status: asyncio.Future[int] = asyncio.get_running_loop().create_future()

        def reply(value: int) -> None:
            if not status.done():
                status.set_result(value)

        def require_admission_time() -> None:
            if monotonic_ns() >= deadline:
                context.cancellation.cancel("webhook_admission_deadline")
            context.cancellation.raise_if_cancelled()

        def acknowledge() -> None:
            # A synchronous commit or authority read can delay the asyncio timeout.
            require_admission_time()
            reply(202)

        def authenticate(before_claim: bool) -> MonitorOccurrence:
            admitting = not status.done()
            if admitting:
                require_admission_time()
            occurrence = envelope.authenticate(
                sender,
                current_sender=self._current_sender,
                clock=self._clock,
                credentials_for_owner=self._credentials_for_owner,
                require_fresh=before_claim,
            )
            if admitting:
                require_admission_time()
            return occurrence

        async def admit() -> None:
            try:
                await self._runtime.invoke_webhook_monitor(
                    context,
                    sender=sender,
                    target=self._target,
                    authenticate=authenticate,
                    acknowledge=acknowledge,
                )
            except AgentOccurrenceClaimed:
                # Only Agent Runtime can acknowledge the verified replay.
                pass
            except WebhookEnvelopeError as exc:
                reply(exc.status)
            except TurnCancelledError as exc:
                reply(403 if exc.reason == "agent_authority_changed" else 503)
            except AgentMonitorJournalUnavailable:
                reply(503)
            except PermissionError:
                reply(403)
            except Exception as exc:
                logger.warning("Private webhook work stopped (%s)", type(exc).__name__)
            finally:
                self._active = None
                reply(503)

        self._active = asyncio.create_task(admit())
        try:
            async with asyncio.timeout(_ADMISSION_SECONDS):
                return await asyncio.shield(status)
        except TimeoutError:
            if status.done():
                return status.result()
            context.cancellation.cancel("webhook_admission_deadline")
            return 503
        except asyncio.CancelledError:
            if not status.done():
                context.cancellation.cancel("webhook_request_cancelled")
            raise
