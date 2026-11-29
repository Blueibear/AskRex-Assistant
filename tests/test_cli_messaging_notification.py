"""Tests for CLI messaging and notification commands."""

from __future__ import annotations

import argparse
from unittest.mock import MagicMock, patch

import pytest

from rex.cli import cmd_msg, cmd_notify


@pytest.fixture
def temp_sms_file(tmp_path):
    """Create a temporary SMS mock file."""
    import json

    mock_file = tmp_path / "mock_sms.json"
    mock_file.write_text(json.dumps({"messages": []}, indent=2))
    return mock_file


@pytest.fixture
def temp_notification_path(tmp_path):
    """Create a temporary notification storage path."""
    notif_path = tmp_path / "notifications"
    notif_path.mkdir()
    return notif_path


# --- Messaging CLI Tests ---


def test_cmd_msg_send(capsys):
    """cmd_msg SMS send is a stub — returns 1 with migration message."""
    # OPENCLAW-REPLACE: SMS delivery migrated to OpenClaw; cmd_msg is a stub
    args = argparse.Namespace(
        msg_command="send",
        channel="sms",
        to="+15551234567",
        body="Hello from CLI",
    )
    result = cmd_msg(args)
    assert result == 1
    captured = capsys.readouterr()
    assert "not available" in captured.out


def test_cmd_msg_send_unsupported_channel(capsys):
    """Test sending via unsupported channel."""
    args = argparse.Namespace(
        msg_command="send",
        channel="telegram",
        to="@user",
        body="Test",
    )

    result = cmd_msg(args)

    assert result == 1
    captured = capsys.readouterr()
    assert "Unsupported channel 'telegram'" in captured.out


def test_cmd_msg_receive_empty(capsys):
    """cmd_msg SMS receive is a stub — returns 1 with migration message."""
    # OPENCLAW-REPLACE: SMS receive migrated to OpenClaw; cmd_msg is a stub
    args = argparse.Namespace(
        msg_command="receive",
        channel="sms",
        limit=10,
    )
    result = cmd_msg(args)
    assert result == 1
    captured = capsys.readouterr()
    assert "not available" in captured.out


def test_cmd_msg_receive_with_messages(capsys):
    """cmd_msg SMS receive with messages is a stub — returns 1 with migration message."""
    # OPENCLAW-REPLACE: SMS receive migrated to OpenClaw; cmd_msg is a stub
    args = argparse.Namespace(
        msg_command="receive",
        channel="sms",
        limit=10,
    )
    result = cmd_msg(args)
    assert result == 1
    captured = capsys.readouterr()
    assert "not available" in captured.out


def test_cmd_msg_receive_unsupported_channel(capsys):
    """Test receiving from unsupported channel."""
    args = argparse.Namespace(
        msg_command="receive",
        channel="discord",
        limit=10,
    )

    result = cmd_msg(args)

    assert result == 1
    captured = capsys.readouterr()
    assert "Unsupported channel 'discord'" in captured.out


def test_cmd_msg_unknown_subcommand(capsys):
    """Test unknown messaging subcommand."""
    args = argparse.Namespace(
        msg_command="invalid",
    )

    result = cmd_msg(args)

    assert result == 1
    captured = capsys.readouterr()
    assert "Unknown messaging subcommand" in captured.out


# --- Notification CLI Tests ---


def test_cmd_notify_send(temp_notification_path, capsys):
    """Test sending notification via CLI."""
    args = argparse.Namespace(
        notify_command="send",
        priority="urgent",
        title="Test Alert",
        body="This is a test",
        channels="sms,email",
    )

    with (
        patch("rex.notification.get_notifier") as mock_get_notifier,
        patch("rex.notification.get_escalation_manager") as mock_get_escalation,
    ):
        from rex.notification import EscalationManager, Notifier

        mock_notifier = Notifier(storage_path=temp_notification_path)
        mock_escalation = EscalationManager()

        mock_get_notifier.return_value = mock_notifier
        mock_get_escalation.return_value = mock_escalation

        with patch.object(mock_notifier, "send"):
            result = cmd_notify(args)

            assert result == 0
            captured = capsys.readouterr()
            assert "Notification submitted" in captured.out
            assert "Priority: urgent" in captured.out
            assert "Channels: sms, email" in captured.out


def test_cmd_notify_send_default_channel(temp_notification_path, capsys):
    """Test sending notification with default channel."""
    args = argparse.Namespace(
        notify_command="send",
        priority="normal",
        title="Test",
        body="Test body",
        channels=None,
    )

    with (
        patch("rex.notification.get_notifier") as mock_get_notifier,
        patch("rex.notification.get_escalation_manager") as mock_get_escalation,
    ):
        from rex.notification import EscalationManager, Notifier

        mock_notifier = Notifier(storage_path=temp_notification_path)
        mock_escalation = EscalationManager()

        mock_get_notifier.return_value = mock_notifier
        mock_get_escalation.return_value = mock_escalation

        with patch.object(mock_notifier, "send"):
            result = cmd_notify(args)

            assert result == 0
            captured = capsys.readouterr()
            assert "Channels: dashboard" in captured.out


def test_cmd_notify_list_digests_empty(temp_notification_path, capsys):
    """Test listing digests when none exist."""
    args = argparse.Namespace(
        notify_command="list-digests",
        user="fixture-owner",
    )

    with patch("rex.notification.get_notifier") as mock_get_notifier:
        from rex.notification import Notifier

        mock_notifier = Notifier(storage_path=temp_notification_path)
        mock_get_notifier.return_value = mock_notifier

        result = cmd_notify(args)

        assert result == 0
        captured = capsys.readouterr()
        assert "No queued digest notifications" in captured.out


def test_cmd_notify_list_digests_requires_a_current_profile(temp_notification_path, capsys):
    from rex.notification import Notifier

    with (
        patch("rex.cli._resolve_cli_user", return_value=None),
        patch(
            "rex.notification.get_notifier",
            return_value=Notifier(storage_path=temp_notification_path),
        ),
    ):
        assert cmd_notify(argparse.Namespace(notify_command="list-digests")) == 1
    assert "Select a Rex profile" in capsys.readouterr().out


def test_cmd_notify_list_digests_with_notifications(temp_notification_path, capsys):
    """Test listing queued digest notifications."""
    from rex.notification import NotificationRequest, Notifier

    notifier = Notifier(storage_path=temp_notification_path)

    # Queue some digests
    for i in range(2):
        notif = NotificationRequest(
            priority="digest",
            title=f"Update {i}",
            body=f"Body {i}",
            channel_preferences=["email"],
            metadata={"email_user_id": "fixture-owner"},
        )
        notifier.send(notif)

    for label, metadata in [
        ("Another owner's queued update", {"email_user_id": "other-owner"}),
        ("Unassigned legacy update", {}),
        (
            "Conflicting owner fields",
            {"user_id": "other-owner", "email_user_id": "fixture-owner"},
        ),
    ]:
        notifier.send(
            NotificationRequest(
                priority="digest",
                title=label,
                body=label,
                channel_preferences=["email"],
                metadata=metadata,
            )
        )

    args = argparse.Namespace(
        notify_command="list-digests",
        user="fixture-owner",
    )

    with patch("rex.notification.get_notifier", return_value=notifier):
        result = cmd_notify(args)

        assert result == 0
        captured = capsys.readouterr()
        assert "Queued Digest Notifications" in captured.out
        assert "Channel: email" in captured.out
        assert "Count: 2" in captured.out
        assert "Update 0" in captured.out
        assert "Update 1" in captured.out
        assert "Another owner's queued update" not in captured.out
        assert "Unassigned legacy update" not in captured.out
        assert "Conflicting owner fields" not in captured.out


def test_cmd_notify_flush_digests_empty(temp_notification_path, capsys):
    """Test flushing digests when none exist."""
    args = argparse.Namespace(
        notify_command="flush-digests",
        channel=None,
        user="fixture-owner",
    )

    with patch("rex.notification.get_notifier") as mock_get_notifier:
        from rex.notification import Notifier

        mock_notifier = Notifier(storage_path=temp_notification_path)
        mock_get_notifier.return_value = mock_notifier

        result = cmd_notify(args)

        assert result == 0
        captured = capsys.readouterr()
        assert "No digest batches were dispatched" in captured.out


def test_cmd_notify_reports_unreadable_queue_without_exposing_its_contents(
    temp_notification_path, capsys
):
    from rex.notification import Notifier

    notifier = Notifier(storage_path=temp_notification_path)
    damaged = b'{"fixture-private-title"'
    notifier.digest_file.write_bytes(damaged)
    with patch("rex.notification.get_notifier", return_value=notifier):
        for subcommand in ("list-digests", "flush-digests"):
            assert (
                cmd_notify(
                    argparse.Namespace(
                        notify_command=subcommand, channel=None, user="fixture-owner"
                    )
                )
                == 1
            )
    output = capsys.readouterr().out
    assert "could not read the notification queue" in output
    assert "could not confirm the notification queue update" in output
    assert "fixture-private-title" not in output
    assert notifier.digest_file.read_bytes() == damaged


def test_cmd_notify_flush_digests_with_notifications(temp_notification_path, capsys):
    """Test flushing digest queues."""
    from rex.notification import NotificationRequest, Notifier

    notifier = Notifier(storage_path=temp_notification_path)

    # Queue some digests
    notif = NotificationRequest(
        priority="digest",
        title="Update",
        body="Body",
        channel_preferences=["email"],
        metadata={"to_email": "owner@example.invalid", "email_user_id": "fixture-owner"},
    )
    notifier.send(notif)

    args = argparse.Namespace(
        notify_command="flush-digests",
        channel=None,
        user="fixture-owner",
    )

    with patch("rex.notification.get_notifier", return_value=notifier):
        with patch.object(notifier, "_dispatch_to_channel"):
            result = cmd_notify(args)

            assert result == 0
            captured = capsys.readouterr()
            assert "Flushed 1 digest queue(s)" in captured.out


def test_cmd_notify_flush_digests_specific_channel(temp_notification_path, capsys):
    """Test flushing specific channel."""
    from rex.notification import NotificationRequest, Notifier

    notifier = Notifier(storage_path=temp_notification_path)

    # Queue digests for multiple channels
    for channel in ["email", "dashboard"]:
        notif = NotificationRequest(
            priority="digest",
            title="Update",
            body="Body",
            channel_preferences=[channel],
            metadata={"to_email": "owner@example.invalid", "email_user_id": "fixture-owner"},
        )
        notifier.send(notif)

    args = argparse.Namespace(
        notify_command="flush-digests",
        channel="email",
        user="fixture-owner",
    )

    with patch("rex.notification.get_notifier", return_value=notifier):
        with patch.object(notifier, "_dispatch_to_channel"):
            result = cmd_notify(args)

            assert result == 0
            captured = capsys.readouterr()
            assert "Flushed digest queue for channel: email" in captured.out


def test_cmd_notify_flush_digests_dispatches_only_the_selected_owners_queue(temp_notification_path):
    from rex.notification import NotificationRequest, Notifier

    notifier = Notifier(storage_path=temp_notification_path)
    for title, owner in [
        ("My update", "fixture-owner"),
        ("Other update", "other-owner"),
        ("Unassigned", None),
    ]:
        metadata = {"to_email": "test@example.invalid"}
        if owner:
            metadata["email_user_id"] = owner
        notifier.send(
            NotificationRequest(
                priority="digest",
                title=title,
                body="Synthetic body",
                channel_preferences=["email"],
                metadata=metadata,
            )
        )
    args = argparse.Namespace(notify_command="flush-digests", channel="email")
    with (
        patch("rex.notification.get_notifier", return_value=notifier),
        patch.object(notifier, "_dispatch_to_channel") as dispatch,
        patch("rex.cli._resolve_cli_user", side_effect=[None, "fixture-owner"]),
    ):
        denied = cmd_notify(args)
        dispatch_after_denial = dispatch.call_count
        assert cmd_notify(args) == 0

    assert denied == 1
    assert dispatch_after_denial == 0
    dispatch.assert_called_once()
    channel, summary = dispatch.call_args.args
    assert channel == "email"
    assert summary.metadata["email_user_id"] == "fixture-owner"
    assert "My update" in summary.body and "Other update" not in summary.body
    reloaded = Notifier(storage_path=temp_notification_path)
    assert [item.title for item in reloaded.digest_queues["email"].notifications] == [
        "Other update",
        "Unassigned",
    ]


def test_cmd_notify_ack(temp_notification_path, capsys):
    """Test acknowledging a notification."""
    args = argparse.Namespace(
        notify_command="ack",
        notification_id="notif_test123",
        user="fixture-owner",
    )

    with patch("rex.notification.get_escalation_manager") as mock_get_escalation:
        mock_manager = MagicMock()
        mock_manager.acknowledge.return_value = True
        mock_get_escalation.return_value = mock_manager

        result = cmd_notify(args)

        assert result == 0
        mock_manager.acknowledge.assert_called_once_with(
            "notif_test123", owner_user_id="fixture-owner"
        )
        captured = capsys.readouterr()
        assert "Acknowledged notification: notif_test123" in captured.out


def test_cmd_notify_ack_not_found(temp_notification_path, capsys):
    """Test acknowledging non-existent notification."""
    args = argparse.Namespace(
        notify_command="ack",
        notification_id="notif_invalid",
        user="fixture-owner",
    )

    with patch("rex.notification.get_escalation_manager") as mock_get_escalation:
        mock_manager = MagicMock()
        mock_manager.acknowledge.return_value = False
        mock_get_escalation.return_value = mock_manager

        result = cmd_notify(args)

        assert result == 1
        captured = capsys.readouterr()
        assert "Notification not found or already acknowledged" in captured.out


def test_cmd_notify_ack_refuses_another_profile_even_with_the_exact_notification_id(
    temp_notification_path, capsys
):
    from rex.notification import EscalationManager, NotificationRequest, Notifier

    manager = EscalationManager()
    notification = NotificationRequest(
        priority="urgent",
        title="Synthetic alert",
        body="Synthetic details",
        metadata={"user_id": "fixture-owner"},
    )
    manager.track_notification(notification)
    args = argparse.Namespace(notify_command="ack", notification_id=notification.id)
    with (
        patch(
            "rex.notification.get_notifier",
            return_value=Notifier(storage_path=temp_notification_path),
        ),
        patch("rex.notification.get_escalation_manager", return_value=manager),
        patch("rex.cli._resolve_cli_user", side_effect=["other-owner", "fixture-owner"]),
    ):
        denied = cmd_notify(args)
        still_pending = notification.id in manager.pending_escalations
        assert cmd_notify(args) == 0

    assert denied == 1
    assert still_pending
    assert notification.id not in manager.pending_escalations
    assert "Synthetic" not in capsys.readouterr().out


def test_cmd_notify_unknown_subcommand(capsys):
    """Test unknown notification subcommand."""
    args = argparse.Namespace(
        notify_command="invalid",
    )

    with patch("rex.notification.get_notifier"), patch("rex.notification.get_escalation_manager"):
        result = cmd_notify(args)

        assert result == 1
        captured = capsys.readouterr()
        assert "Unknown notification subcommand" in captured.out
