"""Durable, owner-scoped admission for optional contextual advice."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from rex.output_routing import runtime

logger = logging.getLogger(__name__)

DEFAULT_CONTEXTUAL_DAILY_LIMIT = 2
_DEDUP_SECONDS = 24 * 60 * 60


def contextual_slot_available(
    path: Path,
    user_id: str,
    read_limit: Callable[[], int],
    *,
    key: str | None = None,
    reserve: bool = False,
    for_review: bool = False,
) -> bool:
    """Check the owner's local-day budget, optionally reserving one presentation.

    Passive review checks opt-in and recent presentations without charging a slot.
    Persist only a hashed equivalence key and timing metadata. SQLite serializes
    the presentation decision across Core processes sharing this owner's store.
    """
    token = hashlib.sha256(key.encode("utf-8")).hexdigest() if key is not None else None
    try:
        if reserve:
            path.parent.mkdir(parents=True, exist_ok=True)
            database = str(path)
        else:
            try:
                path.stat()
            except FileNotFoundError:
                return read_limit() > 0
            database = f"{path.as_uri()}?mode=ro"
        with closing(sqlite3.connect(database, timeout=0.25, uri=not reserve)) as connection:
            with connection:
                if reserve:
                    # Preserve the empty schema even when the first reservation is denied.
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS presentations "
                        "(day TEXT NOT NULL, token TEXT NOT NULL, shown_at REAL NOT NULL)"
                    )
                    connection.execute("BEGIN IMMEDIATE")
                limit = read_limit()
                if limit <= 0:
                    return False
                now = runtime.user_local_now(user_id)
                day = now.date().isoformat()
                shown_at = now.timestamp()
                cutoff = shown_at - _DEDUP_SECONDS
                count, repeated = connection.execute(
                    "SELECT COUNT(CASE WHEN day = ? THEN 1 END), "
                    "COUNT(CASE WHEN token = ? AND shown_at > ? THEN 1 END) "
                    "FROM presentations",
                    (day, token, cutoff),
                ).fetchone()
                if repeated or ((reserve or not for_review) and count >= limit):
                    return False
                if reserve:
                    connection.execute(
                        "DELETE FROM presentations WHERE day != ? AND shown_at <= ?",
                        (day, cutoff),
                    )
                    connection.execute(
                        "INSERT INTO presentations VALUES (?, ?, ?)", (day, token, shown_at)
                    )
    except (OSError, ValueError, sqlite3.Error):
        logger.debug("suggestions: contextual budget unavailable")
        return False
    return True
