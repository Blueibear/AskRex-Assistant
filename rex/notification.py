"""Multi-channel notification system with priority routing and escalation.

This module provides:
- Notification model for representing alerts and messages
- Notifier class for dispatching notifications to multiple channels
- EscalationManager for handling quiet hours and escalation rules
- Integration with event bus for automatic notification triggers

The system supports multiple channels (dashboard, email, SMS, Home Assistant TTS)
with priority-based routing and digest mode for batching low-priority alerts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from pathlib import Path
from threading import Lock
from typing import Literal, TypeGuard

from pydantic import BaseModel, Field

from rex import email_service
from rex.file_transactions import atomic_write_text, file_transaction
from rex.identity import validate_user_id
from rex.notifications.models import Notification, NotificationPriority, NotificationStore
from rex.retry import RetryPolicy, retry_call

logger = logging.getLogger(__name__)

# Global instances
_notifier: Notifier | None = None
_escalation_manager: EscalationManager | None = None


def get_email_service():
    """Return the email service via the module namespace.

    Keeping this thin wrapper preserves existing test patch points while still
    resolving the factory dynamically from ``rex.email_service``.
    """
    return email_service.get_email_service()


def _valid_inbox_source_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= 512 and bool(value.strip())


def _inbox_label(value: object, fallback: str) -> str:
    if isinstance(value, str):
        return " ".join(value[:200].split()) or fallback
    return fallback


def _utc_now() -> datetime:
    """Return the current UTC datetime."""
    return datetime.now(UTC)


# --- Models ---


class NotificationRequest(BaseModel):
    """A notification request to be delivered to users.

    This differs from the Notification model in rex.contracts.core in that
    it supports multiple channel preferences and is specific to the
    notification service.
    """

    id: str = Field(
        default_factory=lambda: f"notif_{uuid.uuid4().hex[:16]}",
        description="Unique notification identifier",
    )
    priority: Literal["urgent", "normal", "digest"] = Field(
        default="normal",
        description="Priority level affecting delivery timing and channels",
    )
    title: str = Field(
        ...,
        description="Notification title/subject",
    )
    body: str = Field(
        ...,
        description="Notification body content",
    )
    timestamp: datetime = Field(
        default_factory=_utc_now,
        description="When the notification was created (UTC)",
    )
    channel_preferences: list[str] = Field(
        default_factory=lambda: ["dashboard"],
        description="Ordered list of preferred delivery channels",
    )
    idempotency_key: str | None = Field(
        default=None,
        description="Optional idempotency key to prevent duplicate delivery.",
    )
    action_url: str | None = Field(
        default=None,
        description="Optional URL or app route for the user to act on this notification.",
    )
    action_label: str | None = Field(
        default=None,
        description="Human-readable label for the action button (e.g. 'Configure Voice').",
    )
    metadata: dict = Field(
        default_factory=dict,
        description="Additional metadata for the notification",
    )
    acknowledged_at: datetime | None = Field(
        default=None,
        description="When the notification was acknowledged (for escalation)",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "id": "notif_abc123",
                    "priority": "urgent",
                    "title": "High Priority Email",
                    "body": "You have a high importance email from your manager.",
                    "timestamp": "2024-01-15T10:30:00Z",
                    "channel_preferences": ["sms", "email", "dashboard"],
                }
            ]
        }
    }


@dataclass
class DigestQueue:
    """Queue for batching digest notifications."""

    channel: str
    notifications: list[NotificationRequest] = field(default_factory=list)
    last_flush_at: datetime | None = None


def _notification_owner(notification: NotificationRequest) -> str | None:
    owner = notification.metadata.get("user_id")
    email_owner = notification.metadata.get("email_user_id")
    if owner is not None and email_owner is not None and owner != email_owner:
        return None
    candidate = email_owner if owner is None else owner
    if not isinstance(candidate, str):
        return None
    try:
        return validate_user_id(candidate)
    except ValueError:
        return None


# --- Notifier ---


class Notifier:
    """Multi-channel notification dispatcher.

    The Notifier routes notifications to appropriate channels based on
    priority and channel preferences. It supports:
    - Urgent: Send immediately to all preferred channels
    - Normal: Send to first available channel
    - Digest: Queue and send summary after configured interval
    """

    def __init__(
        self,
        digest_interval_seconds: int = 3600,
        storage_path: Path | None = None,
        escalation_manager: EscalationManager | None = None,
        enforce_quiet_hours: bool = True,
        max_sent_log_entries: int = 2000,
    ):
        """Initialize the notifier.

        Args:
            digest_interval_seconds: How often to flush digest queues
            storage_path: Path to store digest queue data
        """
        self.digest_interval = digest_interval_seconds
        self.storage_path = storage_path or Path("data/notifications")
        self.escalation_manager = escalation_manager
        self.enforce_quiet_hours = enforce_quiet_hours
        self.digest_file = self.storage_path / "digests.json"
        self.sent_log_file = self.storage_path / "sent_log.json"
        self.max_sent_log_entries = max_sent_log_entries
        self.digest_queues: dict[str, DigestQueue] = {}
        self._sent_log: dict[str, str] = {}
        self.storage_path.mkdir(parents=True, exist_ok=True)
        try:
            self._load_digests()
        except OSError:
            logger.warning("Digest queues are unavailable")
        self._load_sent_log()

    def _load_digests(self) -> None:
        """Refresh the whole snapshot, preserving an unreadable file for recovery."""
        try:
            text = self.digest_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            self.digest_queues = {}
            return
        except UnicodeError as exc:
            raise OSError("Digest queue is unreadable") from exc
        try:
            data = json.loads(text)
            queues = {}
            for channel, queue_data in data.items():
                rows = queue_data["notifications"]
                if not isinstance(rows, list):
                    raise ValueError("Invalid digest queue")
                notifications = [NotificationRequest.model_validate(row) for row in rows]
                last_flush_str = queue_data.get("last_flush_at")
                queues[channel] = DigestQueue(
                    channel=channel,
                    notifications=notifications,
                    last_flush_at=(
                        datetime.fromisoformat(last_flush_str) if last_flush_str else None
                    ),
                )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise OSError("Digest queue is unreadable") from exc
        self.digest_queues = queues

    def _save_digests(self) -> None:
        """Save the current snapshot while the digest file transaction is held."""
        data = {}
        for channel, queue in self.digest_queues.items():
            data[channel] = {
                "notifications": [n.model_dump(mode="json") for n in queue.notifications],
                "last_flush_at": queue.last_flush_at.isoformat() if queue.last_flush_at else None,
            }
        atomic_write_text(self.digest_file, json.dumps(data, indent=2))

    def _load_sent_log(self) -> None:
        """Load sent notification idempotency log."""
        if not self.sent_log_file.exists():
            return
        try:
            with open(self.sent_log_file, encoding="utf-8") as f:
                data = json.load(f)
            self._sent_log = dict(data.get("sent", {}).items())
        except Exception as exc:
            logger.warning("Failed to load sent log (%s)", type(exc).__name__)
            self._sent_log = {}

    def _save_sent_log(self) -> None:
        """Persist sent notification idempotency log."""
        try:
            payload = {"sent": self._sent_log}
            with open(self.sent_log_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as exc:
            logger.warning("Failed to save sent log (%s)", type(exc).__name__)

    def _prune_sent_log(self) -> None:
        """Prune the sent log to the most recent entries."""
        if len(self._sent_log) <= self.max_sent_log_entries:
            return
        items = sorted(self._sent_log.items(), key=lambda item: item[1], reverse=True)
        trimmed = dict(items[: self.max_sent_log_entries])
        self._sent_log = trimmed

    def _idempotency_key(self, notification: NotificationRequest) -> str:
        return notification.idempotency_key or notification.id

    def _mark_sent(self, notification: NotificationRequest) -> None:
        key = self._idempotency_key(notification)
        self._sent_log[key] = _utc_now().isoformat()
        self._prune_sent_log()
        self._save_sent_log()

    def _is_duplicate(self, notification: NotificationRequest) -> bool:
        key = self._idempotency_key(notification)
        return key in self._sent_log

    def send(self, notification: NotificationRequest) -> None:
        """Send a notification based on its priority.

        - Urgent: Send immediately to all preferred channels
        - Normal: Send to first available channel
        - Digest: Add to queue for later batch sending

        Args:
            notification: The notification to send
        """
        if self._is_duplicate(notification):
            logger.info("Skipping duplicate notification")
            return

        if (
            self.escalation_manager
            and self.enforce_quiet_hours
            and self.escalation_manager.should_suppress(notification)
        ):
            if notification.priority == "digest":
                logger.info(
                    "Suppressing digest notification during quiet hours/DND; "
                    "queuing for later delivery."
                )
                self._queue_digest(notification)
            else:
                logger.info("Suppressing notification during quiet hours/DND")
            return

        if notification.priority == "urgent":
            self._send_urgent(notification)
            self._mark_sent(notification)
        elif notification.priority == "normal":
            self._send_normal(notification)
            self._mark_sent(notification)
        elif notification.priority == "digest":
            self._queue_digest(notification)
        else:
            logger.warning("Unknown notification priority")
            return

        if self.escalation_manager and notification.priority == "urgent":
            next_channel = (
                notification.channel_preferences[1]
                if len(notification.channel_preferences) > 1
                else "email"
            )
            self.escalation_manager.track_notification(notification, next_channel)

    def _send_urgent(self, notification: NotificationRequest) -> None:
        """Send urgent notification to all preferred channels immediately."""
        for channel in notification.channel_preferences:
            try:
                self._dispatch_to_channel(channel, notification)
            except Exception as exc:
                logger.error("Urgent notification dispatch failed (%s)", type(exc).__name__)

    def _send_normal(self, notification: NotificationRequest) -> None:
        """Send normal notification to first available channel."""
        for channel in notification.channel_preferences:
            try:
                self._dispatch_to_channel(channel, notification)
                break
            except Exception as exc:
                logger.warning("Notification channel failed, trying next (%s)", type(exc).__name__)
                continue

    def _queue_digest(self, notification: NotificationRequest) -> None:
        """Add notification to digest queue."""
        with file_transaction(self.digest_file):
            self._load_digests()
            if self._is_duplicate(notification):
                logger.info("Skipping duplicate digest notification")
                return
            for channel in notification.channel_preferences:
                queue = self.digest_queues.setdefault(channel, DigestQueue(channel=channel))
                queue.notifications.append(notification)
                logger.debug("Queued digest notification")
            self._save_digests()
            self._mark_sent(notification)

    def _dispatch_to_channel(self, channel: str, notification: NotificationRequest) -> None:
        """Dispatch notification to a specific channel.

        Args:
            channel: The channel to send to
            notification: The notification to send

        Raises:
            Exception: If dispatch fails
        """

        def _dispatch() -> None:
            if channel == "dashboard":
                self._send_to_dashboard(notification)
            elif channel == "email":
                self._send_to_email(notification)
            elif channel == "sms":
                self._send_to_sms(notification)
            elif channel == "ha_tts":
                self._send_to_ha_tts(notification)
            else:
                logger.warning("Unknown channel for notification")

        if channel == "dashboard":
            _dispatch()
            return

        retry_policy = RetryPolicy(
            attempts=3,
            initial_backoff_seconds=0.5,
            backoff_multiplier=2.0,
            max_backoff_seconds=4.0,
            retry_exceptions=(Exception,),
        )
        retry_call(
            _dispatch,
            policy=retry_policy,
            on_retry=lambda attempt, exc, delay: logger.warning(
                "Notification dispatch retry %d/%d in %.1fs (%s)",
                attempt,
                retry_policy.attempts,
                delay,
                type(exc).__name__,
            ),
        )

    def send_to_channel(self, channel: str, notification: NotificationRequest) -> None:
        """Send a notification directly to a specific channel."""
        self._dispatch_to_channel(channel, notification)

    def _send_to_dashboard(self, _notification: NotificationRequest) -> None:
        """Report the unavailable legacy dashboard channel."""
        logger.info("Legacy dashboard notification delivery is unavailable")

    def _send_to_email(self, notification: NotificationRequest) -> None:
        """Send notification via email.

        Always dispatches through ``EmailService.send()`` so the real SMTP
        backend is used when configured.  When no recipient or owner is
        provided in notification metadata the call is skipped with a warning
        — delivery never falls back to another user's account.

        On send failure the error is logged and re-raised so the caller can
        record the notification as failed rather than silently dropping it.

        Metadata keys:
            ``to_email``         — recipient address (required for delivery).
            ``email_user_id``    — owning user whose account sends the email
                                   (required for delivery; fail closed).
            ``email_account_id`` — route through a specific account owned by
                                   that user (optional).
        """
        route = self._email_route(notification)
        if route is None:
            logger.warning("Email notification skipped without an explicit valid route")
            return
        user_id, to_email, account_id = route

        try:
            service = get_email_service()
            result = service.send(
                to=to_email,
                subject=notification.title,
                body=notification.body,
                account_id=account_id,
                user_id=user_id,
            )
            if result.get("ok"):
                logger.info("Email notification accepted by the delivery service")
            else:
                error = result.get("error", "unknown error")
                logger.error("Email notification delivery failed")
                raise RuntimeError(f"Email send failed: {error}")
        except RuntimeError:
            raise
        except Exception as exc:
            logger.error("Email notification delivery failed (%s)", type(exc).__name__)
            raise

    def _send_to_sms(self, _notification: NotificationRequest) -> None:
        """Send notification via SMS channel.

        # OPENCLAW-REPLACE: SMS delivery stub — pending migration to OpenClaw
        # messaging backend.  Persistent delivery will be restored once the
        # OpenClaw SMS tool is wired into the notification routing path.
        """
        logger.info("SMS notification delivery is unavailable")

    def _send_to_ha_tts(self, notification: NotificationRequest) -> None:
        """Send notification to Home Assistant TTS.

        Calls the HA REST API when the channel is configured and enabled.
        Falls back to a logged stub when HA TTS is not configured or when
        the optional ``requests`` package is unavailable.

        Per-notification overrides via ``metadata``:

        - ``ha_entity_id``: target media player entity (overrides default)
        - ``ha_tts_domain``: TTS service domain (overrides default)
        - ``ha_tts_service``: TTS service name (overrides default)
        """
        try:
            from rex.ha_tts.client import build_ha_tts_client

            client = build_ha_tts_client()
        except Exception as exc:
            logger.warning("Could not build HA TTS client (%s)", type(exc).__name__)
            client = None

        if client is None:
            # Channel disabled or not configured — log stub and return silently.
            logger.info("HA TTS notification channel is unavailable")
            return

        message = (
            f"{notification.title}: {notification.body}"
            if notification.body
            else notification.title
        )
        entity_id = notification.metadata.get("ha_entity_id") or None

        # Honour per-notification TTS domain/service overrides. These values
        # control the REST API path in HaTtsClient.speak(), so apply them on the
        # client for this call only and restore immediately afterwards.
        tts_domain = notification.metadata.get("ha_tts_domain")
        tts_service = notification.metadata.get("ha_tts_service")

        original_domain = client.tts_domain
        original_service = client.tts_service
        try:
            if tts_domain:
                client.tts_domain = tts_domain
            if tts_service:
                client.tts_service = tts_service
            result = client.speak(message, entity_id=entity_id)
        finally:
            client.tts_domain = original_domain
            client.tts_service = original_service

        if not result.ok:
            raise RuntimeError(result.error or "HA TTS announcement failed")

    def flush_digests(self, channel: str | None = None, *, owner_user_id: str | None = None) -> int:
        """Flush exact email routes and retain failed, unassigned or unsupported entries."""
        selected_owner = validate_user_id(owner_user_id) if owner_user_id is not None else None
        if channel and channel != "email":
            return 0
        with file_transaction(self.digest_file):
            self._load_digests()
            queue = self.digest_queues.get("email")
            if queue is None:
                return 0
            delivered = self._dispatch_email_digest(queue, selected_owner)
            if not delivered:
                return 0
            queue.notifications = [
                item for item in queue.notifications if id(item) not in delivered
            ]
            queue.last_flush_at = _utc_now()
            self._save_digests()
        logger.info("Dispatched email digest batches")
        return 1

    def _dispatch_email_digest(self, queue: DigestQueue, selected_owner: str | None) -> set[int]:
        groups: dict[tuple[str, str, str | None], list[NotificationRequest]] = {}
        for queued in queue.notifications:
            route = self._email_route(queued)
            if route is not None and (selected_owner is None or route[0] == selected_owner):
                groups.setdefault(route, []).append(queued)

        delivered: set[int] = set()
        for (owner, recipient, account), items in groups.items():
            summary = NotificationRequest(
                title=f"Digest Summary ({len(items)} items)",
                body=self._create_digest_summary(items),
                channel_preferences=["email"],
                metadata={
                    "email_user_id": owner,
                    "to_email": recipient,
                    "email_account_id": account,
                },
            )
            try:
                self._dispatch_to_channel("email", summary)
            except Exception as exc:
                logger.error("Digest dispatch failed (%s)", type(exc).__name__)
            else:
                delivered.update(id(item) for item in items)
        return delivered

    @staticmethod
    def _email_route(
        notification: NotificationRequest,
    ) -> tuple[str, str, str | None] | None:
        metadata = notification.metadata
        recipient, account = metadata.get("to_email"), metadata.get("email_account_id")
        owner = _notification_owner(notification)
        if (
            owner is None
            or metadata.get("email_user_id") != owner
            or not isinstance(recipient, str)
            or not recipient.strip()
            or not recipient.isprintable()
            or (account is not None and (not isinstance(account, str) or not account.strip()))
        ):
            return None
        return owner, recipient, account

    def _create_digest_summary(self, notifications: list[NotificationRequest]) -> str:
        """Create a summary of digest notifications."""
        lines = ["Notification Digest:\n"]
        for i, notif in enumerate(notifications, 1):
            lines.append(f"{i}. {notif.title}")
            if notif.body:
                # Truncate long bodies
                body_preview = notif.body[:80] + "..." if len(notif.body) > 80 else notif.body
                lines.append(f"   {body_preview}")
        return "\n".join(lines)

    def list_digests(self, *, owner_user_id: str) -> dict[str, list[dict]]:
        """List queued digest notifications assigned to the current owner."""
        owner = validate_user_id(owner_user_id)
        with file_transaction(self.digest_file):
            self._load_digests()
            queues = self.digest_queues
        result = {}
        for channel, queue in queues.items():
            entries = [
                {
                    "id": n.id,
                    "title": n.title,
                    "body": n.body,
                    "timestamp": n.timestamp.isoformat(),
                }
                for n in queue.notifications
                if _notification_owner(n) == owner
            ]
            if entries:
                result[channel] = entries
        return result

    def setup_event_subscriptions(self) -> None:
        """Subscribe to event bus events to create notifications automatically."""
        try:
            from rex.openclaw.event_bridge import EventBridge

            bus = EventBridge()

            # Subscribe to user-scoped email and calendar events.  The
            # shared "email.unread" / "calendar.upcoming" topics carry only a
            # safe envelope (no private fields); full payloads are published
            # per owner on "<topic>.user.<user_id>", so a wildcard
            # subscription with a prefix filter is used here (this is a
            # trusted system component, not a user surface).
            bus.subscribe("*", self._on_any_event)

            logger.info("Notification system subscribed to event bus events")
        except Exception as exc:
            logger.warning("Failed to subscribe to notification events (%s)", type(exc).__name__)

    def _on_any_event(self, event) -> None:
        """Route user-scoped email and calendar events to their handlers."""
        event_type = getattr(event, "event_type", "")
        if not isinstance(event_type, str):
            return
        for prefix, consume in (
            ("email.unread.user.", self._on_email_unread),
            ("calendar.upcoming.user.", self._on_calendar_update),
            ("calendar.update.user.", self._on_calendar_update),
        ):
            if not event_type.startswith(prefix):
                continue
            payload = getattr(event, "payload", None)
            try:
                owner = validate_user_id(event_type.removeprefix(prefix))
            except ValueError:
                logger.warning("Notification event has an invalid owner scope")
                return
            if not isinstance(payload, dict) or payload.get("user_id") != owner:
                logger.warning("Notification event owner could not be confirmed")
                return
            try:
                consume(payload, owner)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Private Inbox notice could not be saved (%s)", type(exc).__name__)
            return

    @staticmethod
    def _record_inbox_notice(
        store: NotificationStore,
        owner: str,
        source: str,
        account_id: str | None,
        source_id: str,
        *,
        title: str,
        body: str,
        priority: NotificationPriority,
        now: datetime,
        occurrence: str | None = None,
        may_publish: Callable[[], bool] | None = None,
    ) -> None:
        # An opaque ID keeps provider identifiers out of the paired response.
        key = json.dumps([owner, source, account_id, source_id, occurrence])
        notice = Notification(
            id=hashlib.sha256(key.encode("ascii")).hexdigest(),
            title=title,
            body=body,
            source=source,
            priority=priority,
            channel="inbox",
            created_at=now,
        )
        store.add(notice, skip_duplicate=True, may_publish=may_publish)

    @staticmethod
    def record_completed_monitor_inbox(
        owner: str, job_id: str, due_at: datetime, *, may_publish: Callable[[], bool]
    ) -> None:
        """Publish a completed monitor's status using the owner Inbox only."""
        if not _valid_inbox_source_id(job_id) or due_at.utcoffset() is None or not may_publish():
            return
        Notifier._record_inbox_notice(
            NotificationStore(owner_user_id=owner),
            owner,
            "agent_monitor",
            None,
            job_id,
            title="Scheduled monitor",
            body="A scheduled monitor run completed.",
            priority="low",
            now=_utc_now(),
            occurrence=due_at.astimezone(UTC).isoformat(),
            may_publish=may_publish,
        )

    def _on_email_unread(self, payload: dict, owner: str) -> None:
        """Record high-importance messages in the owner's Inbox."""
        emails = payload.get("emails") or payload.get("messages")
        account_id = payload.get("account_id")
        if not isinstance(emails, list):
            return
        if account_id is not None and not _valid_inbox_source_id(account_id):
            return
        store = None
        now = _utc_now()
        for email in emails:
            if not isinstance(email, dict):
                continue
            message_id = email.get("notice_key", email.get("id"))
            importance = email.get("importance_score")
            if not _valid_inbox_source_id(message_id):
                continue
            if type(importance) is not int and type(importance) is not float:
                continue
            if not 0.8 <= importance <= 1:
                continue
            if store is None:
                store = NotificationStore(owner_user_id=owner)
            self._record_inbox_notice(
                store,
                owner,
                "email",
                account_id,
                message_id,
                title="High Importance Email",
                body=_inbox_label(email.get("subject"), "Review the message in your email app."),
                priority="high",
                now=now,
            )

    def _on_calendar_update(self, payload: dict, owner: str) -> None:
        """Record calendar occurrences starting within the next 15 minutes."""
        self.record_calendar_inbox(owner, payload.get("account_id"), payload.get("events"))

    @staticmethod
    def record_calendar_inbox(
        owner: str,
        account_id: object,
        events: object,
        *,
        may_publish: Callable[[], bool] | None = None,
    ) -> None:
        """Persist upcoming occurrences in the owner's Inbox with an optional live gate."""
        if not isinstance(events, list):
            return
        if account_id is not None and not _valid_inbox_source_id(account_id):
            return
        store = None
        now = _utc_now()
        for event in events:
            if not isinstance(event, dict):
                continue
            event_id = event.get("event_id")
            raw_start = event.get("start_time")
            if (
                not _valid_inbox_source_id(event_id)
                or not isinstance(raw_start, str)
                or len(raw_start) > 64
            ):
                continue
            try:
                start = datetime.fromisoformat(raw_start)
                if start.utcoffset() is None or not 0 < (start - now).total_seconds() <= 900:
                    continue
                start_utc = start.astimezone(UTC)
            except (ValueError, OverflowError):
                continue
            if may_publish is not None and not may_publish():
                return
            if store is None:
                store = NotificationStore(owner_user_id=owner)
            Notifier._record_inbox_notice(
                store,
                owner,
                "calendar",
                account_id,
                event_id,
                title="Upcoming Calendar Event",
                body=f"{_inbox_label(event.get('title'), 'Event')} starts at {start_utc:%H:%M} UTC.",
                priority="medium",
                now=now,
                occurrence=start_utc.isoformat(),
                may_publish=may_publish,
            )


# --- Escalation Manager ---


@dataclass
class EscalationRule:
    """Rule for escalating unacknowledged notifications."""

    notification_id: str
    sent_at: datetime
    escalation_delay_minutes: int
    next_channel: str
    notification: NotificationRequest
    escalated: bool = False


class EscalationManager:
    """Manages notification escalation and quiet hours.

    The EscalationManager:
    - Defines quiet hours when non-urgent notifications are suppressed
    - Tracks unacknowledged urgent notifications
    - Escalates to alternative channels if not acknowledged within threshold
    """

    def __init__(
        self,
        quiet_hours_start: time = time(22, 0),
        quiet_hours_end: time = time(7, 0),
        escalation_delay_minutes: int = 5,
    ):
        """Initialize the escalation manager.

        Args:
            quiet_hours_start: Start of quiet hours (default 22:00)
            quiet_hours_end: End of quiet hours (default 07:00)
            escalation_delay_minutes: Minutes to wait before escalating
        """
        self.quiet_hours_start = quiet_hours_start
        self.quiet_hours_end = quiet_hours_end
        self.escalation_delay = escalation_delay_minutes
        self.dnd_enabled = False
        self.pending_escalations: dict[str, EscalationRule] = {}
        self._escalation_lock = Lock()

    def is_quiet_hours(self, dt: datetime | None = None) -> bool:
        """Check if the given time is within quiet hours.

        Args:
            dt: Datetime to check (defaults to now)

        Returns:
            True if within quiet hours
        """
        if dt is None:
            dt = _utc_now()

        current_time = dt.time()

        # Handle quiet hours that span midnight
        if self.quiet_hours_start < self.quiet_hours_end:
            return self.quiet_hours_start <= current_time < self.quiet_hours_end
        else:
            return current_time >= self.quiet_hours_start or current_time < self.quiet_hours_end

    def should_suppress(self, notification: NotificationRequest) -> bool:
        """Check if a notification should be suppressed.

        Args:
            notification: The notification to check

        Returns:
            True if the notification should be suppressed
        """
        # Urgent notifications always go through
        if notification.priority == "urgent":
            return False

        # DND mode blocks all non-urgent
        if self.dnd_enabled:
            return True

        # Quiet hours blocks normal and digest notifications
        if self.is_quiet_hours():
            return True

        return False

    def track_notification(
        self,
        notification: NotificationRequest,
        next_channel: str = "email",
    ) -> None:
        """Track a notification for potential escalation.

        Args:
            notification: The notification to track
            next_channel: Channel to escalate to if not acknowledged
        """
        if notification.priority != "urgent":
            return

        rule = EscalationRule(
            notification_id=notification.id,
            sent_at=notification.timestamp,
            escalation_delay_minutes=self.escalation_delay,
            next_channel=next_channel,
            notification=notification.model_copy(deep=True),
        )
        with self._escalation_lock:
            self.pending_escalations[notification.id] = rule
        logger.debug("Tracking notification for escalation")

    def acknowledge(self, notification_id: str, *, owner_user_id: str | None = None) -> bool:
        """Mark a notification as acknowledged.

        Args:
            notification_id: The notification to acknowledge
            owner_user_id: Exact owner for a profile request

        Returns:
            True if the notification was found and acknowledged
        """
        owner = validate_user_id(owner_user_id) if owner_user_id is not None else None
        with self._escalation_lock:
            rule = self.pending_escalations.get(notification_id)
            if rule is None or (
                owner is not None and _notification_owner(rule.notification) != owner
            ):
                return False
            del self.pending_escalations[notification_id]
        logger.info("Acknowledged notification")
        return True

    def check_escalations(self) -> list[tuple[str, str]]:
        """Check for notifications that need escalation.

        Returns:
            List of (notification_id, next_channel) tuples to escalate
        """
        now = _utc_now()
        to_escalate = []

        for notif_id, rule in list(self.pending_escalations.items()):
            if rule.escalated:
                continue

            elapsed = (now - rule.sent_at).total_seconds() / 60
            if elapsed >= rule.escalation_delay_minutes:
                to_escalate.append((notif_id, rule.next_channel))
                rule.escalated = True
                logger.info("Notification escalation is due")

        return to_escalate

    def set_dnd(self, enabled: bool) -> None:
        """Enable or disable do-not-disturb mode.

        Args:
            enabled: True to enable DND, False to disable
        """
        self.dnd_enabled = enabled
        logger.info(f"Do-not-disturb mode: {'enabled' if enabled else 'disabled'}")


# --- Global Service Accessors ---


def get_notifier() -> Notifier:
    """Get the global notifier instance.

    Returns:
        The global notifier, creating it if needed
    """
    global _notifier
    if _notifier is None:
        _notifier = Notifier(escalation_manager=get_escalation_manager())
    return _notifier


def set_notifier(notifier: Notifier | None) -> None:
    """Set the global notifier instance.

    Args:
        notifier: The notifier to use
    """
    global _notifier
    _notifier = notifier


def get_escalation_manager() -> EscalationManager:
    """Get the global escalation manager instance.

    Returns:
        The global escalation manager, creating it if needed
    """
    global _escalation_manager
    if _escalation_manager is None:
        _escalation_manager = EscalationManager()
    return _escalation_manager


def set_escalation_manager(manager: EscalationManager) -> None:
    """Set the global escalation manager instance.

    Args:
        manager: The escalation manager to use
    """
    global _escalation_manager
    _escalation_manager = manager
