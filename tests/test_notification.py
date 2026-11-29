"""Tests for notification system with priority routing and digest mode."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from rex.notification import (
    NotificationRequest,
    Notifier,
    get_notifier,
    set_notifier,
)
from rex.notifications.models import NotificationStore
from rex.openclaw.event_bus import Event


@pytest.fixture
def temp_notification_path(tmp_path):
    """Create a temporary notification storage path."""
    notif_path = tmp_path / "notifications"
    notif_path.mkdir()
    return notif_path


@pytest.fixture
def notifier(temp_notification_path):
    """Create a Notifier instance with temporary storage."""
    return Notifier(storage_path=temp_notification_path)


@pytest.fixture
def event_inbox(tmp_path, monkeypatch):
    household = tmp_path / "household"
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(household))
    return NotificationStore(owner_user_id="fixture-owner")


def test_notification_request_model():
    """Test NotificationRequest model creation."""
    notif = NotificationRequest(
        priority="urgent",
        title="Test Alert",
        body="This is a test notification",
        channel_preferences=["sms", "email"],
    )

    assert notif.priority == "urgent"
    assert notif.title == "Test Alert"
    assert notif.body == "This is a test notification"
    assert notif.channel_preferences == ["sms", "email"]
    assert notif.id.startswith("notif_")
    assert isinstance(notif.timestamp, datetime)


def test_notification_request_defaults():
    """Test NotificationRequest default values."""
    notif = NotificationRequest(
        title="Test",
        body="Test body",
    )

    assert notif.priority == "normal"
    assert notif.channel_preferences == ["dashboard"]
    assert notif.metadata == {}
    assert notif.acknowledged_at is None


def test_notifier_initialization(temp_notification_path):
    """Test Notifier initialization."""
    notifier = Notifier(
        digest_interval_seconds=7200,
        storage_path=temp_notification_path,
    )

    assert notifier.digest_interval == 7200
    assert notifier.storage_path == temp_notification_path
    assert notifier.digest_queues == {}


def test_notifier_send_urgent(notifier):
    """Test sending urgent notifications to all channels."""
    notif = NotificationRequest(
        priority="urgent",
        title="Critical Alert",
        body="System failure detected",
        channel_preferences=["dashboard", "sms", "email"],
    )

    with patch.object(notifier, "_dispatch_to_channel") as mock_dispatch:
        notifier.send(notif)

        # Urgent should send to ALL channels
        assert mock_dispatch.call_count == 3
        channels_called = [call[0][0] for call in mock_dispatch.call_args_list]
        assert set(channels_called) == {"dashboard", "sms", "email"}


def test_notifier_send_normal(notifier):
    """Test sending normal notifications to first available channel."""
    notif = NotificationRequest(
        priority="normal",
        title="Info Alert",
        body="Regular update",
        channel_preferences=["email", "dashboard"],
    )

    with patch.object(notifier, "_dispatch_to_channel") as mock_dispatch:
        notifier.send(notif)

        # Normal should only send to FIRST channel
        assert mock_dispatch.call_count == 1
        assert mock_dispatch.call_args[0][0] == "email"


def test_notifier_send_normal_fallback(notifier):
    """Test normal notification fallback when first channel fails."""
    notif = NotificationRequest(
        priority="normal",
        title="Info Alert",
        body="Regular update",
        channel_preferences=["email", "dashboard", "sms"],
    )

    call_count = 0

    def mock_dispatch_fail_once(channel, notification):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise Exception("Channel unavailable")
        # Second call succeeds

    with patch.object(notifier, "_dispatch_to_channel", side_effect=mock_dispatch_fail_once):
        notifier.send(notif)

        # Should have tried email (failed), then dashboard (succeeded)
        assert call_count == 2


def test_notifier_send_digest(notifier):
    """Test sending digest notifications queues them."""
    notif1 = NotificationRequest(
        priority="digest",
        title="Update 1",
        body="First update",
        channel_preferences=["email"],
    )
    notif2 = NotificationRequest(
        priority="digest",
        title="Update 2",
        body="Second update",
        channel_preferences=["email"],
    )

    notifier.send(notif1)
    notifier.send(notif2)

    # Check queue
    assert "email" in notifier.digest_queues
    assert len(notifier.digest_queues["email"].notifications) == 2


def test_notifier_digest_persistence(temp_notification_path):
    """Test digest queues are persisted to disk."""
    notifier = Notifier(storage_path=temp_notification_path)

    notif = NotificationRequest(
        priority="digest",
        title="Test Digest",
        body="Test body",
        channel_preferences=["email"],
    )
    notifier.send(notif)

    # Check file was created
    digest_file = temp_notification_path / "digests.json"
    assert digest_file.exists()

    # Load and verify
    with open(digest_file) as f:
        data = json.load(f)

    assert "email" in data
    assert len(data["email"]["notifications"]) == 1


def test_digest_writers_and_readers_refresh_the_shared_queue(temp_notification_path):
    resident = Notifier(storage_path=temp_notification_path)
    manual = Notifier(storage_path=temp_notification_path)

    def queued(owner: str) -> NotificationRequest:
        return NotificationRequest(
            priority="digest",
            title=owner,
            body="Synthetic update",
            channel_preferences=["email"],
            metadata={"email_user_id": owner, "to_email": "test@example.invalid"},
        )

    resident.send(queued("first-owner"))
    manual.send(queued("other-owner"))
    assert resident.list_digests(owner_user_id="other-owner")["email"][0]["title"] == "other-owner"
    with patch.object(manual, "_dispatch_to_channel") as dispatch:
        assert manual.flush_digests(owner_user_id="first-owner") == 1
        assert "first-owner" in dispatch.call_args.args[1].body
        assert "other-owner" not in dispatch.call_args.args[1].body
    assert resident.list_digests(owner_user_id="first-owner") == {}
    assert "email" in resident.list_digests(owner_user_id="other-owner")


def test_corrupt_digest_storage_is_preserved(notifier):
    damaged = b'{"email":'
    notifier.digest_file.write_bytes(damaged)
    queued = NotificationRequest(priority="digest", title="Update", body="Synthetic")
    with patch.object(notifier, "_dispatch_to_channel") as dispatch:
        with pytest.raises(OSError):
            notifier.flush_digests()
        dispatch.assert_not_called()
    with pytest.raises(OSError):
        notifier.list_digests(owner_user_id="fixture-owner")
    with pytest.raises(OSError):
        notifier.send(queued)
    assert notifier.digest_file.read_bytes() == damaged
    assert not notifier._is_duplicate(queued)


def test_digest_retains_failed_email_and_unsupported_private_routes(notifier):
    for channel in ["email", "ha_tts", "dashboard", "sms"]:
        notifier.send(
            NotificationRequest(
                priority="digest",
                title=channel,
                body="Synthetic private update",
                channel_preferences=[channel],
                metadata={"email_user_id": "fixture-owner", "to_email": "test@example.invalid"},
            )
        )
    with patch.object(notifier, "_dispatch_to_channel", side_effect=OSError) as dispatch:
        assert notifier.flush_digests(owner_user_id="fixture-owner") == 0
    dispatch.assert_called_once()
    assert dispatch.call_args.args[0] == "email"
    assert set(
        Notifier(storage_path=notifier.storage_path).list_digests(owner_user_id="fixture-owner")
    ) == {"email", "ha_tts", "dashboard", "sms"}
    with patch.object(notifier, "_dispatch_to_channel") as dispatch:
        assert notifier.flush_digests() == 1
    dispatch.assert_called_once()
    assert dispatch.call_args.args[0] == "email"
    assert set(notifier.list_digests(owner_user_id="fixture-owner")) == {
        "ha_tts",
        "dashboard",
        "sms",
    }


def test_notifier_flush_digests(notifier):
    """Test flushing digest queues."""
    # Queue some digest notifications
    for i in range(3):
        notif = NotificationRequest(
            priority="digest",
            title=f"Update {i}",
            body=f"Body {i}",
            channel_preferences=["email"],
            metadata={"to_email": "owner@example.invalid", "email_user_id": "fixture-owner"},
        )
        notifier.send(notif)

    assert len(notifier.digest_queues["email"].notifications) == 3

    with patch.object(notifier, "_dispatch_to_channel") as mock_dispatch:
        count = notifier.flush_digests()

        # Should flush 1 queue
        assert count == 1
        # Should send 1 digest summary
        assert mock_dispatch.call_count == 1

        # Queue should be empty
        assert len(notifier.digest_queues["email"].notifications) == 0


def test_notifier_flush_specific_channel(notifier):
    """Test flushing a specific channel."""
    # Queue notifications for multiple channels
    for channel in ["email", "dashboard"]:
        notif = NotificationRequest(
            priority="digest",
            title="Test",
            body="Test",
            channel_preferences=[channel],
            metadata={"to_email": "owner@example.invalid", "email_user_id": "fixture-owner"},
        )
        notifier.send(notif)

    with patch.object(notifier, "_dispatch_to_channel"):
        count = notifier.flush_digests(channel="email")

        # Should only flush email channel
        assert count == 1
        assert len(notifier.digest_queues["email"].notifications) == 0
        assert len(notifier.digest_queues["dashboard"].notifications) == 1


def test_notifier_list_digests(notifier):
    """Test listing queued digest notifications."""
    notif = NotificationRequest(
        priority="digest",
        title="Test Digest",
        body="Test body",
        channel_preferences=["email"],
        metadata={"user_id": "fixture-owner"},
    )
    notifier.send(notif)

    digests = notifier.list_digests(owner_user_id="fixture-owner")

    assert "email" in digests
    assert len(digests["email"]) == 1
    assert digests["email"][0]["title"] == "Test Digest"
    assert digests["email"][0]["body"] == "Test body"


def test_notifier_dispatch_to_dashboard(notifier):
    """Test dashboard notification dispatch."""
    notif = NotificationRequest(
        priority="normal",
        title="Dashboard Test",
        body="Test body",
    )

    # Should not raise an error
    notifier._send_to_dashboard(notif)


def test_notifier_sms_stub_does_not_raise(notifier):
    """_send_to_sms is a logging stub — it must not raise for any input."""
    notif = NotificationRequest(
        priority="urgent",
        title="SMS Test",
        body="Test message",
        metadata={"to_number": "+15551234567"},
    )
    # OPENCLAW-REPLACE: stub; no real SMS delivery until OpenClaw messaging is wired
    notifier._send_to_sms(notif)  # should not raise


def test_notifier_event_subscription():
    """Test event bus subscription setup (via EventBridge)."""
    mock_bridge = MagicMock()
    with patch("rex.openclaw.event_bridge.EventBridge", return_value=mock_bridge):
        notifier = Notifier()
        notifier.setup_event_subscriptions()

        # Should subscribe once via a wildcard: user-scoped email and
        # calendar topics are routed through the prefix filter in
        # _on_any_event (shared topics carry only safe envelopes).
        assert mock_bridge.subscribe.call_count == 1
        calls = mock_bridge.subscribe.call_args_list
        event_types = [call[0][0] for call in calls]
        assert event_types == ["*"]


def test_notifier_email_unread_handler(notifier, event_inbox):
    """Test handling email.unread events."""
    event = MagicMock()
    event.event_type = "email.unread.user.fixture-owner"
    event.payload = {
        "user_id": "fixture-owner",
        "emails": [
            {
                "id": "email_1",
                "from_addr": "manager@example.com",
                "subject": "Urgent Request",
                "importance_score": 0.9,
            }
        ],
    }

    notifier._on_any_event(event)
    (notice,) = event_inbox.get_unread()
    assert notice.priority == "high"
    assert notice.title == "High Importance Email"
    assert notice.body == "Urgent Request"
    assert notice.channel == "inbox"
    assert notice.delivered_at is None


def test_notifier_email_unread_handler_low_importance(notifier, event_inbox):
    """Test email handler ignores low importance emails."""
    event = MagicMock()
    event.event_type = "email.unread.user.fixture-owner"
    event.payload = {
        "user_id": "fixture-owner",
        "emails": [
            {
                "id": "email_2",
                "from_addr": "newsletter@example.com",
                "subject": "Weekly Update",
                "importance_score": 0.3,
            }
        ],
    }

    notifier._on_any_event(event)
    assert event_inbox.get_unread() == []


def test_notifier_calendar_update_handler(notifier, event_inbox):
    """Test handling calendar.update events."""
    soon = datetime.now(UTC) + timedelta(minutes=10)

    event = MagicMock()
    event.event_type = "calendar.update.user.fixture-owner"
    event.payload = {
        "user_id": "fixture-owner",
        "events": [
            {
                "event_id": "evt_1",
                "title": "Team Meeting",
                "start_time": soon.isoformat(),
            }
        ],
    }

    notifier._on_any_event(event)
    (notice,) = event_inbox.get_unread()
    assert notice.priority == "medium"
    assert notice.title == "Upcoming Calendar Event"
    assert notice.body == f"Team Meeting starts at {soon:%H:%M} UTC."
    assert notice.delivered_at is None


def test_event_inbox_replays_scope_to_account_and_calendar_occurrence(
    notifier, event_inbox, monkeypatch
):
    now = datetime(2026, 11, 26, 18, tzinfo=UTC)
    monkeypatch.setattr("rex.notification._utc_now", lambda: now)
    for account in ("first", "second", "first"):
        notifier._on_any_event(
            Event(
                "email.unread.user.fixture-owner",
                {
                    "user_id": "fixture-owner",
                    "account_id": account,
                    "messages": [
                        None,
                        {"id": "bad-score", "importance_score": "1"},
                        {"importance_score": 0.9, "subject": "Missing ID"},
                        {"id": "shared-id", "importance_score": 0.9, "subject": account},
                    ],
                },
            )
        )

    first_start = now + timedelta(minutes=5)
    second_start = now + timedelta(minutes=10)
    events = [
        {"event_id": "recurring", "start_time": start, "title": "Meeting"}
        for start in (
            first_start.isoformat(),
            "2026-11-26T13:05:00-05:00",
            second_start.isoformat(),
            (now + timedelta(minutes=25)).isoformat(),
            first_start.replace(tzinfo=None).isoformat(),
        )
    ]
    notifier._on_any_event(
        Event(
            "calendar.upcoming.user.fixture-owner", {"user_id": "fixture-owner", "events": events}
        )
    )
    rows = event_inbox.get_unread()
    assert {row.body for row in rows if row.source == "email"} == {"first", "second"}
    assert {row.body for row in rows if row.source == "calendar"} == {
        "Meeting starts at 18:05 UTC.",
        "Meeting starts at 18:10 UTC.",
    }
    assert len(rows) == 4


@pytest.mark.parametrize("topic", ["email.unread", "calendar.update", "calendar.upcoming"])
def test_events_with_missing_or_conflicting_owner_are_not_notified(
    notifier, event_inbox, topic, caplog
):
    payload = {
        "emails": [{"id": "mail-id", "importance_score": 1, "subject": "private-fixture-content"}],
        "events": [
            {
                "event_id": "calendar-id",
                "title": "private-fixture-content",
                "start_time": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            }
        ],
    }
    for label, owner in [
        (topic, "fixture-owner"),
        (f"{topic}.user.fixture-owner", None),
        (f"{topic}.user.fixture-owner", "another-owner"),
        (f"{topic}.user.con", "con"),
    ]:
        notifier._on_any_event(Event(event_type=label, payload={**payload, "user_id": owner}))
    assert event_inbox.get_unread() == []
    assert "private-fixture-content" not in caplog.text
    assert "another-owner" not in caplog.text


def test_global_notifier():
    """Test global notifier getter/setter."""
    notifier1 = get_notifier()
    notifier2 = get_notifier()
    assert notifier1 is notifier2

    # Set custom notifier
    custom_notifier = Notifier(storage_path=Path("/tmp/custom_notifications"))
    set_notifier(custom_notifier)

    notifier3 = get_notifier()
    assert notifier3 is custom_notifier

    # Reset
    set_notifier(None)
