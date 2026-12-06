"""Notification data model and SQLite-backed store.

``Notification`` holds all metadata needed by the notification engine to
make routing, quiet-hours, and escalation decisions.

``NotificationStore`` persists notifications to the household runtime database
using the standard library ``sqlite3`` module — no extra dependencies.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from rex.identity import validate_user_id
from rex.runtime_paths import household_data_path

# ---------------------------------------------------------------------------
# Type aliases
# ---------------------------------------------------------------------------

NotificationPriority = Literal["low", "medium", "high", "critical"]
NotificationChannel = Literal["desktop", "digest", "sms", "email", "inbox"]
_SCHEMA_LOCK_TIMEOUT_SECONDS = 15

# ---------------------------------------------------------------------------
# Notification model
# ---------------------------------------------------------------------------


class Notification(BaseModel):
    """A single notification with routing metadata.

    Attributes:
        id: Unique notification identifier (UUID4 by default).
        title: Short heading shown in the notification popup.
        body: Full notification body text.
        source: Origin of the notification (e.g. ``"email"``, ``"task"``,
            ``"system"``).
        priority: Urgency level controlling dispatch behaviour.
        channel: Preferred delivery channel.
        digest_eligible: Whether the notification may be batched into a
            digest instead of dispatched immediately.
        quiet_hours_exempt: When ``True`` the notification bypasses quiet
            hours suppression.
        created_at: UTC datetime when the notification was created.
        delivered_at: UTC datetime when the notification was delivered, or
            ``None`` if not yet delivered.
        read_at: UTC datetime when the user read/dismissed the notification,
            or ``None`` if unread.
        escalation_due_at: UTC datetime after which the notification should
            be escalated to a higher channel, or ``None`` if no escalation
            is scheduled.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    title: str
    body: str
    source: str
    priority: NotificationPriority = "low"
    channel: NotificationChannel = "desktop"
    digest_eligible: bool = False
    quiet_hours_exempt: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    delivered_at: datetime | None = None
    read_at: datetime | None = None
    escalation_due_at: datetime | None = None


# ---------------------------------------------------------------------------
# NotificationStore
# ---------------------------------------------------------------------------

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS notifications (
    id                TEXT PRIMARY KEY,
    title             TEXT NOT NULL,
    body              TEXT NOT NULL,
    source            TEXT NOT NULL,
    priority          TEXT NOT NULL,
    channel           TEXT NOT NULL,
    digest_eligible   INTEGER NOT NULL DEFAULT 0,
    quiet_hours_exempt INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    delivered_at      TEXT,
    read_at           TEXT,
    escalation_due_at TEXT,
    owner_user_id     TEXT NOT NULL
)
"""


def _to_row(n: Notification) -> tuple[object, ...]:
    return (
        n.id,
        n.title,
        n.body,
        n.source,
        n.priority,
        n.channel,
        int(n.digest_eligible),
        int(n.quiet_hours_exempt),
        n.created_at.isoformat(),
        n.delivered_at.isoformat() if n.delivered_at else None,
        n.read_at.isoformat() if n.read_at else None,
        n.escalation_due_at.isoformat() if n.escalation_due_at else None,
    )


def _from_row(row: tuple[object, ...]) -> Notification:
    def _dt(val: object) -> datetime | None:
        if val is None:
            return None
        return datetime.fromisoformat(str(val))

    return Notification(
        id=str(row[0]),
        title=str(row[1]),
        body=str(row[2]),
        source=str(row[3]),
        priority=str(row[4]),  # type: ignore[arg-type]
        channel=str(row[5]),  # type: ignore[arg-type]
        digest_eligible=bool(row[6]),
        quiet_hours_exempt=bool(row[7]),
        created_at=datetime.fromisoformat(str(row[8])),
        delivered_at=_dt(row[9]),
        read_at=_dt(row[10]),
        escalation_due_at=_dt(row[11]),
    )


class NotificationStore:
    """SQLite-backed persistence for :class:`Notification` objects.

    Args:
        db_path: Explicit SQLite path. Defaults to the household runtime store.
        owner_user_id: Validated recipient from the trusted caller's context.
    """

    def __init__(self, db_path: Path | None = None, *, owner_user_id: str) -> None:
        self._owner_user_id = validate_user_id(owner_user_id)
        self._db_path = (
            Path(db_path) if db_path is not None else household_data_path("notifications.db")
        )
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect(timeout=_SCHEMA_LOCK_TIMEOUT_SECONDS) as con:
            schema = con.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE "
                "(type = 'table' AND name IN ('notifications', 'notifications_quarantine')) "
                "OR (type = 'index' AND name = 'idx_notifications_owner_unread' "
                "AND tbl_name = 'notifications')"
            ).fetchone()
            if schema[0] == 3:
                unowned = con.execute(
                    "SELECT 1 FROM notifications WHERE owner_user_id IS NULL LIMIT 1"
                ).fetchone()
                if unowned is None:
                    # An initialized inbox can open while a delivery writer holds its transaction.
                    return
            con.execute("BEGIN IMMEDIATE")
            con.execute(_CREATE_TABLE)
            columns = {column[1] for column in con.execute("PRAGMA table_info(notifications)")}
            if "owner_user_id" not in columns:
                con.execute("ALTER TABLE notifications ADD COLUMN owner_user_id TEXT")
            # Preserve unowned history outside the delivery and read paths.
            con.execute(
                "CREATE TABLE IF NOT EXISTS notifications_quarantine AS "
                "SELECT * FROM notifications WHERE 0"
            )
            con.execute(
                "INSERT INTO notifications_quarantine "
                "SELECT * FROM notifications WHERE owner_user_id IS NULL"
            )
            con.execute("DELETE FROM notifications WHERE owner_user_id IS NULL")
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_notifications_owner_unread "
                "ON notifications (owner_user_id, read_at, created_at, id)"
            )

    @contextmanager
    def _connect(self, *, timeout: float = 5) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._db_path, timeout=timeout)) as con, con:
            yield con

    def add(
        self,
        notification: Notification,
        *,
        skip_duplicate: bool = False,
        may_publish: Callable[[], bool] | None = None,
    ) -> None:
        """Persist *notification* to the store.

        With *skip_duplicate*, retain the first row for this ID, including
        its timestamps and read state.

        Recheck a supplied publication gate after acquiring the SQLite write
        lock. A denied publication leaves the inbox unchanged.

        Raises:
            sqlite3.IntegrityError: If a notification with the same ``id``
                already exists and *skip_duplicate* is false.
        """
        conflict = "ON CONFLICT (id) DO NOTHING" if skip_duplicate else ""
        with self._connect() as con:
            if may_publish is not None:
                # In rollback-journal mode, acquire the commit lock up front so
                # neither readers nor writers can delay publication past the check.
                con.execute("BEGIN EXCLUSIVE")
                if not may_publish():
                    return
            con.execute(
                f"""
                INSERT INTO notifications
                    (id, title, body, source, priority, channel,
                     digest_eligible, quiet_hours_exempt, created_at,
                     delivered_at, read_at, escalation_due_at, owner_user_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                {conflict}
                """,
                (*_to_row(notification), self._owner_user_id),
            )

    def upsert(self, notification: Notification) -> None:
        """Insert or replace an owner's notification, preserving its first read."""
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT owner_user_id, read_at FROM notifications WHERE id = ?",
                (notification.id,),
            ).fetchone()
            if existing is not None:
                if existing[0] != self._owner_user_id:
                    raise sqlite3.IntegrityError("notification ID is unavailable")
                if existing[1] is not None:
                    notification = notification.model_copy(
                        update={"read_at": datetime.fromisoformat(existing[1])}
                    )
            con.execute(
                """
                INSERT OR REPLACE INTO notifications
                    (id, title, body, source, priority, channel,
                     digest_eligible, quiet_hours_exempt, created_at,
                     delivered_at, read_at, escalation_due_at, owner_user_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*_to_row(notification), self._owner_user_id),
            )

    def get_unread(self) -> list[Notification]:
        """Return unread notifications for this owner.

        Results are ordered by ``created_at`` ascending (oldest first).
        """
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM notifications WHERE owner_user_id = ? AND read_at IS NULL "
                "ORDER BY created_at ASC, id ASC",
                (self._owner_user_id,),
            ).fetchall()
        return [_from_row(row) for row in rows]

    def get(self, notification_id: str) -> Notification | None:
        """Return this owner's notification, or ``None`` (absent or foreign)."""
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM notifications WHERE id = ? AND owner_user_id = ?",
                (notification_id, self._owner_user_id),
            ).fetchone()
        return None if row is None else _from_row(row)

    def list_page(self, *, limit: int, before: tuple[str, str] | None = None) -> list[Notification]:
        """Return up to *limit* of this owner's notifications, newest first.

        ``before`` is the ``(created_at isoformat, id)`` of the last row of the
        previous page; ordering by both keeps pages stable for equal times.
        """
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        query = "SELECT * FROM notifications WHERE owner_user_id = ?"
        params: list[object] = [self._owner_user_id]
        if before is not None:
            query += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            params.extend([before[0], before[0], before[1]])
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as con:
            rows = con.execute(query, params).fetchall()
        return [_from_row(row) for row in rows]

    def mark_read(self, notification_id: str) -> bool:
        """Set ``read_at`` for this owner's *notification_id* if unread.

        Returns whether the notification exists for this owner and is read
        afterwards. An already-read notification keeps its original time.
        """
        now = datetime.now(UTC).isoformat()
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE notifications SET read_at = ? "
                "WHERE id = ? AND owner_user_id = ? AND read_at IS NULL",
                (now, notification_id, self._owner_user_id),
            )
            row = con.execute(
                "SELECT read_at FROM notifications WHERE id = ? AND owner_user_id = ?",
                (notification_id, self._owner_user_id),
            ).fetchone()
        return row is not None and row[0] is not None

    def update(self, notification: Notification) -> None:
        """Update mutable fields for the matching ``id``, preserving its first read.

        Does nothing if the ID does not exist.
        """
        with self._connect() as con:
            con.execute(
                """
                UPDATE notifications SET
                    title = ?,
                    body = ?,
                    source = ?,
                    priority = ?,
                    channel = ?,
                    digest_eligible = ?,
                    quiet_hours_exempt = ?,
                    created_at = ?,
                    delivered_at = ?,
                    read_at = COALESCE(read_at, ?),
                    escalation_due_at = ?
                WHERE id = ? AND owner_user_id = ?
                """,
                (
                    notification.title,
                    notification.body,
                    notification.source,
                    notification.priority,
                    notification.channel,
                    int(notification.digest_eligible),
                    int(notification.quiet_hours_exempt),
                    notification.created_at.isoformat(),
                    notification.delivered_at.isoformat() if notification.delivered_at else None,
                    notification.read_at.isoformat() if notification.read_at else None,
                    (
                        notification.escalation_due_at.isoformat()
                        if notification.escalation_due_at
                        else None
                    ),
                    notification.id,
                    self._owner_user_id,
                ),
            )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

__all__ = [
    "Notification",
    "NotificationChannel",
    "NotificationPriority",
    "NotificationStore",
]
