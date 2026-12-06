"""ICS (iCalendar) read-only calendar backend.

Reads events from a local ``.ics`` file or an HTTPS URL.  Write operations
are not supported — this is a read-only source.

Configuration (in ``config/rex_config.json``):

.. code-block:: json

    {
      "calendar": {
        "backend": "ics",
        "ics": {
          "source": "/path/to/calendar.ics",
          "url_timeout": 15
        }
      }
    }

``source`` may be:
- An absolute or project-relative file path ending in ``.ics``
- An ``https://`` URL pointing to an ICS feed

HTTPS reads use one deadline for DNS and connection I/O, connect directly to
validated addresses, verify the original hostname, and refuse redirects.
Credentials embedded in the URL and ambient HTTP settings are refused.
Local and HTTPS feeds are limited to 4 MiB of UTF-8 calendar data.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlparse

from rex.calendar_backends.base import CalendarBackend
from rex.calendar_backends.https_feed import (
    CalendarReadRetired,
    CalendarSourceError,
    read_https_feed,
)
from rex.calendar_backends.ics_parser import parse_ics
from rex.calendar_service import CalendarEvent
from rex.file_transactions import is_redirected_path

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 15  # seconds
_MAX_FEED_BYTES = 4 * 1024 * 1024


class ICSCalendarBackend(CalendarBackend):
    """Read-only backend that parses events from an ICS source."""

    def __init__(
        self,
        *,
        source: str,
        url_timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        """
        Args:
            source: File path (absolute or relative) or HTTPS URL to an ``.ics`` feed.
            url_timeout: Timeout in seconds for URL fetches.
        """
        self._source = source
        self._url_timeout = url_timeout
        self._events: list[CalendarEvent] | None = None
        self._connected = False

    def connect(self) -> bool:
        """Load and parse the ICS source."""
        try:
            text = self._read_source()
            self._events = parse_ics(text)
            self._connected = True
            logger.info("ICS backend connected: %d event(s)", len(self._events))
            return True
        except Exception as exc:
            logger.error("ICS backend connect failed (%s)", type(exc).__name__)
            self._events = None
            self._connected = False
            return False

    def fetch_events(self) -> list[CalendarEvent]:
        """Return all parsed events.

        If not yet connected, attempts to connect first.
        """
        if not self._connected or self._events is None:
            self.connect()
        return list(self._events or [])

    def disconnect(self) -> None:
        self._connected = False
        self._events = None

    @property
    def is_connected(self) -> bool:  # noqa: D401
        return self._connected

    @property
    def backend_name(self) -> str:
        return "ics"

    def test_connection(self) -> tuple[bool, str | None]:
        """Validate the ICS source without storing events."""
        try:
            text = self._read_source()
            events = parse_ics(text)
            return True, f"OK: parsed {len(events)} event(s)"
        except FileNotFoundError:
            return False, "ICS file not found"
        except CalendarSourceError as exc:
            return False, str(exc)
        except Exception:
            return False, "Could not read the ICS source"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @property
    def _is_url(self) -> bool:
        if _looks_like_windows_path(self._source):
            return False
        parsed = urlparse(self._source)
        return bool(parsed.scheme)

    def _read_source(self) -> str:
        """Read the raw ICS text from the configured source."""
        if self._is_url:
            return self._fetch_url()
        return self._read_file()

    def _read_file(self) -> str:
        path = Path(self._source)
        if not path.is_absolute():
            # Resolve relative to project root
            project_root = Path(__file__).resolve().parent.parent.parent
            path = project_root / path
        return _read_file(path)

    def _fetch_url(self) -> str:
        """Fetch ICS content from an HTTPS URL."""
        content = read_https_feed(self._source, self._url_timeout, _MAX_FEED_BYTES)
        return content.decode("utf-8-sig")


def scheduled_ics_path(source: str) -> Path:
    """Validate the path form without opening or reading the calendar file."""
    path = Path(source)
    if not path.is_absolute() or ".." in path.parts or path.suffix.lower() != ".ics":
        raise CalendarSourceError("Scheduled ICS requires an absolute local file path")
    if os.name == "nt":
        import ctypes

        if (
            not _looks_like_windows_path(path.anchor)
            or ":" in str(path)[len(path.drive) :]
            or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3  # DRIVE_FIXED
        ):
            raise CalendarSourceError("Scheduled ICS requires a fixed local disk")
    return path


def read_scheduled_ics_file(source: str, *, may_read: Callable[[], bool]) -> list[CalendarEvent]:
    """Read an explicitly configured regular file from a local disk."""
    path = scheduled_ics_path(source)
    for part in (*reversed(path.parents), path):
        if is_redirected_path(part):
            raise CalendarSourceError("Scheduled ICS cannot follow redirected paths")
    checked = path.lstat()
    if not stat.S_ISREG(checked.st_mode):
        raise CalendarSourceError("Scheduled ICS requires a regular file")
    if not may_read():
        return []
    with path.open("rb") as opened:
        if not os.path.samestat(checked, os.fstat(opened.fileno())) or any(
            is_redirected_path(part) for part in (*reversed(path.parents), path)
        ):
            raise CalendarSourceError("Scheduled ICS file changed during open")
        if not may_read():
            return []
        text = _read_ics(opened)
    return parse_ics(text, for_notifications=True)


def read_scheduled_ics_https(source: str, *, may_read: Callable[[], bool]) -> list[CalendarEvent]:
    """Read the reviewed URL through the bounded foreground transport."""
    try:
        content = read_https_feed(source, _DEFAULT_TIMEOUT, _MAX_FEED_BYTES, may_read=may_read)
    except CalendarReadRetired:
        return []
    return parse_ics(content.decode("utf-8-sig"), for_notifications=True)


def _read_file(path: Path) -> str:
    with path.open("rb") as source:
        return _read_ics(source)


def _read_ics(source: BinaryIO) -> str:
    content = source.read(_MAX_FEED_BYTES + 1)
    if len(content) > _MAX_FEED_BYTES:
        raise CalendarSourceError("ICS source exceeds 4 MiB")
    return content.decode("utf-8-sig")


def _looks_like_windows_path(source: str) -> bool:
    return len(source) >= 3 and source[1] == ":" and source[2] in {"\\", "/"}


__all__ = ["ICSCalendarBackend"]
