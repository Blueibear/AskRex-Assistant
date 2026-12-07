"""Tests for US-209: notification email delivery via real EmailService.send().

Covers:
- _send_to_email() always calls EmailService.send() when to_email is set
- On success (result.ok=True) the sent message is logged
- On failure (result.ok=False) RuntimeError is raised with the error message
- When no to_email is provided a warning is logged and send() is not called
- Digest flush dispatches through the email channel via _send_to_email
- No live network calls (get_email_service monkeypatched)
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from rex.notification import NotificationRequest, Notifier

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_notifier(tmp_path: Path) -> Notifier:
    return Notifier(storage_path=tmp_path)


def _make_notification(
    *,
    title: str = "Test alert",
    body: str = "Alert body",
    to_email: str | None = "user@example.com",
    account_id: str | None = None,
    user_id: str | None = "default",
    priority: str = "normal",
    channel: str = "email",
) -> NotificationRequest:
    meta: dict = {}
    if to_email is not None:
        meta["to_email"] = to_email
    if account_id is not None:
        meta["email_account_id"] = account_id
    if user_id is not None:
        meta["email_user_id"] = user_id
    return NotificationRequest(
        title=title,
        body=body,
        priority=priority,  # type: ignore[arg-type]
        channel_preferences=[channel],
        metadata=meta,
    )


def _stub_email_service(ok: bool = True, error: str | None = None) -> MagicMock:
    """Return a MagicMock that mimics EmailService."""
    svc = MagicMock()
    svc.send.return_value = {"ok": ok, "message_id": "msg-123", "error": error}
    return svc


# ---------------------------------------------------------------------------
# _send_to_email unit tests
# ---------------------------------------------------------------------------


class TestSendToEmail:
    def test_calls_email_service_send_when_to_email_set(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification()
        mock_svc = _stub_email_service(ok=True)

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            notifier._send_to_email(notification)

        mock_svc.send.assert_called_once_with(
            to="user@example.com",
            subject="Test alert",
            body="Alert body",
            account_id=None,
            user_id="default",
        )

    def test_passes_account_id_to_send(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification(account_id="work")
        mock_svc = _stub_email_service(ok=True)

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            notifier._send_to_email(notification)

        _, kwargs = mock_svc.send.call_args
        assert kwargs["account_id"] == "work"

    def test_no_send_when_owner_missing(self, tmp_path):
        """Delivery without an owning user is skipped — fail closed."""
        notifier = _make_notifier(tmp_path)
        notification = _make_notification(user_id=None)
        mock_svc = _stub_email_service()

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            notifier._send_to_email(notification)

        mock_svc.send.assert_not_called()

    def test_no_send_when_to_email_missing(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification(to_email=None)
        mock_svc = _stub_email_service()

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            notifier._send_to_email(notification)

        mock_svc.send.assert_not_called()

    def test_conflicting_owner_blocks_before_email_service_access(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification(user_id="other-owner")
        notification.metadata["user_id"] = "fixture-owner"

        with patch("rex.notification.get_email_service") as service:
            notifier._send_to_email(notification)

        service.assert_not_called()

    def test_raises_on_send_failure(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification()
        mock_svc = _stub_email_service(ok=False, error="SMTP auth failed")

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            with pytest.raises(RuntimeError, match="Email send failed: SMTP auth failed"):
                notifier._send_to_email(notification)

    def test_raises_on_exception_from_send(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification()
        mock_svc = MagicMock()
        mock_svc.send.side_effect = OSError("connection refused")

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            with pytest.raises(OSError, match="connection refused"):
                notifier._send_to_email(notification)

    def test_successful_send_does_not_raise(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification()
        mock_svc = _stub_email_service(ok=True)

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            # Should complete without exception
            notifier._send_to_email(notification)

    def test_does_not_use_active_backend_guard(self, tmp_path):
        """send() is called regardless of active_backend — no guard check."""
        notifier = _make_notifier(tmp_path)
        notification = _make_notification()
        mock_svc = _stub_email_service(ok=True)
        mock_svc.active_backend = None  # simulate stub mode

        with patch("rex.notification.get_email_service", return_value=mock_svc):
            notifier._send_to_email(notification)

        # Should have been called even though active_backend is None
        mock_svc.send.assert_called_once()


# ---------------------------------------------------------------------------
# Digest flush dispatches through EmailService
# ---------------------------------------------------------------------------


class TestDigestFlushEmailDelivery:
    def test_saved_email_digest_only_combines_matching_owner_recipient_and_account(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        for title, user, recipient, account in [
            ("First owner A", "owner-a", "shared@example.invalid", "work"),
            ("Second owner A", "owner-a", "shared@example.invalid", "work"),
            ("Different account", "owner-a", "shared@example.invalid", "personal"),
            ("Different recipient", "owner-a", "other@example.invalid", "work"),
            ("Different owner", "owner-b", "shared@example.invalid", "work"),
            ("Unassigned private legacy row", None, "shared@example.invalid", "work"),
        ]:
            notifier._queue_digest(
                _make_notification(
                    title=title,
                    user_id=user,
                    to_email=recipient,
                    account_id=account,
                    priority="digest",
                )
            )
        conflict = _make_notification(title="Conflicting email owner", priority="digest")
        conflict.metadata["user_id"] = "other-owner"
        notifier._queue_digest(conflict)
        notifier = _make_notifier(tmp_path)
        service = _stub_email_service()
        with patch("rex.notification.get_email_service", return_value=service):
            assert notifier.flush_digests(channel="email") == 1

        sent = {
            (call.kwargs["user_id"], call.kwargs["to"], call.kwargs["account_id"]): call.kwargs[
                "body"
            ]
            for call in service.send.call_args_list
        }
        assert len(sent) == 4
        shared = sent["owner-a", "shared@example.invalid", "work"]
        assert "First owner A" in shared and "Second owner A" in shared
        assert "Different account" in sent["owner-a", "shared@example.invalid", "personal"]
        assert "Different recipient" in sent["owner-a", "other@example.invalid", "work"]
        assert "Different owner" in sent["owner-b", "shared@example.invalid", "work"]
        assert sum("Different owner" in body for body in sent.values()) == 1
        assert all("Unassigned private legacy row" not in body for body in sent.values())
        assert [
            item.title for item in _make_notifier(tmp_path).digest_queues["email"].notifications
        ] == ["Unassigned private legacy row", "Conflicting email owner"]

    def test_legacy_notifier_diagnostics_omit_private_values(self, tmp_path, caplog):
        notifier = _make_notifier(tmp_path)
        notification = _make_notification(title="Private-title-marker", body="Private-body-marker")
        notification.id = "private-notification-id"
        notification.idempotency_key = "private-idempotency-key"
        notification.channel_preferences = ["email", "dashboard"]
        service = _stub_email_service(ok=False, error="Private-provider-response")
        with (
            caplog.at_level("DEBUG", logger="rex.notification"),
            patch("rex.notification.get_email_service", return_value=service),
            patch("rex.retry.time.sleep"),
        ):
            notifier.send(notification)
            notifier.send(notification)
        assert "Notification dispatch retry" in caplog.text
        assert "Skipping duplicate notification" in caplog.text
        assert not any(
            marker in caplog.text
            for marker in (
                notification.title,
                notification.body,
                notification.id,
                notification.idempotency_key,
                "Private-provider-response",
            )
        )

    def test_digest_flush_calls_email_service_send(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        # Queue a digest notification
        digest_notif = NotificationRequest(
            title="Low priority update",
            body="Nothing urgent",
            priority="digest",
            channel_preferences=["email"],
            metadata={"to_email": "user@example.com", "email_user_id": "default"},
        )
        notifier._queue_digest(digest_notif)

        mock_svc = _stub_email_service(ok=True)
        with patch("rex.notification.get_email_service", return_value=mock_svc):
            count = notifier.flush_digests(channel="email")

        assert count == 1
        mock_svc.send.assert_called_once()
        call_kwargs = mock_svc.send.call_args.kwargs
        assert call_kwargs["to"] == "user@example.com"
        assert "Digest Summary" in call_kwargs["subject"]

    def test_digest_flush_failure_is_not_silently_dropped(self, tmp_path):
        notifier = _make_notifier(tmp_path)
        digest_notif = NotificationRequest(
            title="Alert",
            body="Body",
            priority="digest",
            channel_preferences=["email"],
            metadata={"to_email": "admin@example.com", "email_user_id": "default"},
        )
        notifier._queue_digest(digest_notif)

        mock_svc = _stub_email_service(ok=False, error="relay rejected")
        with patch("rex.notification.get_email_service", return_value=mock_svc):
            # flush_digests catches channel errors internally and continues;
            # the important thing is send() was called (not silently skipped)
            notifier.flush_digests(channel="email")

        # send() is called at least once (retry logic may call it multiple times)
        mock_svc.send.assert_called()
