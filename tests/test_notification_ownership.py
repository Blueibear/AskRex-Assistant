"""Verify legacy quarantine and cross-owner notification access."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from rex.notifications.models import Notification, NotificationStore
from rex.notifications.router import NotificationRouter

OWNER = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


def test_unowned_rows_are_preserved_in_quarantine_across_concurrent_startup(tmp_path: Path) -> None:
    path = tmp_path / "notifications.db"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("""CREATE TABLE notifications (
                id TEXT PRIMARY KEY, title TEXT, body TEXT, source TEXT, priority TEXT,
                channel TEXT, digest_eligible INTEGER, quiet_hours_exempt INTEGER,
                created_at TEXT, delivered_at TEXT, read_at TEXT, escalation_due_at TEXT
            )""")
        connection.execute(
            "INSERT INTO notifications (id, title, body) VALUES (?, ?, ?)",
            ("synthetic-old", "Legacy title", "Synthetic private message"),
        )
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(NotificationStore, path, owner_user_id=OWNER)
        second = threads.submit(NotificationStore, path, owner_user_id=OTHER)
        assert not first.result().get_unread()
        assert not second.result().get_unread()

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT id, body FROM notifications_quarantine").fetchall() == [
            ("synthetic-old", "Synthetic private message")
        ]
        assert connection.execute("SELECT COUNT(*) FROM notifications").fetchone() == (0,)


def test_initialized_inbox_opens_while_a_delivery_writer_is_active(tmp_path: Path) -> None:
    path = tmp_path / "notifications.db"
    store = NotificationStore(path, owner_user_id=OWNER)
    note = Notification(title="Synthetic", body="Private", source="test")
    store.add(note)

    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("BEGIN IMMEDIATE")
        reader = NotificationStore(path, owner_user_id=OWNER)
        assert reader.get_unread() == [note]


def test_foreign_owner_cannot_discover_update_dismiss_or_route_a_notification(
    tmp_path: Path,
) -> None:
    path = tmp_path / "notifications.db"
    alice = NotificationStore(path, owner_user_id=OWNER)
    bob = NotificationStore(path, owner_user_id=OTHER)
    inbox = Notification(title="Synthetic", body="Private", source="test", priority="high")
    alice.add(inbox)
    assert bob.get_unread() == []
    bob.update(inbox.model_copy(update={"title": "Changed", "body": "Changed"}))
    bob.mark_read(inbox.id)
    with patch("rex.notifications.router._send_desktop") as send:
        with pytest.raises(sqlite3.IntegrityError):
            NotificationRouter(bob).route(inbox)
        send.assert_not_called()
    assert alice.get_unread() == [inbox]
    alice.mark_read(inbox.id)
    assert alice.get_unread() == []
    with pytest.raises(ValueError):
        NotificationStore(path, owner_user_id="../unknown")
