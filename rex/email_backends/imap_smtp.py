"""Real email backend using stdlib imaplib (read) and smtplib (send).

Supports:
- IMAP4-SSL for reading (``imaplib.IMAP4_SSL``)
- SMTP with STARTTLS (``smtplib.SMTP`` + ``starttls()``)
- SMTPS (``smtplib.SMTP_SSL``)

All network operations use explicit timeouts and never log secrets.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import imaplib
import json
import logging
import re
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage

from rex.email_backends.base import EmailBackend, EmailEnvelope, SendResult

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 30
_UID_PATTERN = re.compile(rb"(?:^|[ (])UID ([^ ()]+)(?=[ )]|$)", re.IGNORECASE)
_FLAGS_PATTERN = re.compile(rb"\bFLAGS \([^)]*\)", re.IGNORECASE)
_ARRIVAL_SCAN_WIDTH = 100


@dataclass(frozen=True)
class ImapInboxPosition:
    """The next UID to inspect in an exact mailbox generation."""

    generation_key: str = field(repr=False)
    next_uid: int


@dataclass(frozen=True)
class ImapInboxPoll:
    position: ImapInboxPosition
    notice_keys: tuple[str, ...] = field(default=(), repr=False)
    caught_up: bool = True


def _imap_identifier(value: object) -> int | None:
    if isinstance(value, bytes) and re.fullmatch(rb"[1-9][0-9]{0,9}", value):
        number = int(value)
        if number <= 0xFFFFFFFF:
            return number
    return None


def _identifier_response(imap: imaplib.IMAP4_SSL, name: str) -> int | None:
    response = imap.response(name)
    if isinstance(response, tuple) and len(response) == 2:
        code, values = response
        if code == name and isinstance(values, list) and len(values) == 1:
            return _imap_identifier(values[0])
    return None


def _create_default_ssl_context() -> ssl.SSLContext:
    try:
        return ssl.create_default_context()
    except NameError as exc:
        if "enum_certificates" not in str(exc):
            raise
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


class ImapSmtpEmailBackend(EmailBackend):
    """Production email backend using IMAP4-SSL (read) and SMTP (send).

    Args:
        imap_host:  IMAP server hostname.
        imap_port:  IMAP server port (default 993 for SSL).
        smtp_host:  SMTP server hostname.
        smtp_port:  SMTP server port (default 587 for STARTTLS).
        username:   Login username (typically the email address).
        password:   Login password / app-password.  **Never logged.**
        use_starttls: If True, use SMTP STARTTLS on *smtp_port*.
                      If False, use SMTPS (``SMTP_SSL``).
        timeout:    Socket timeout in seconds.
        ssl_context: Optional custom ``ssl.SSLContext``.
        imap_client_factory: Callable for DI / testing.
        smtp_client_factory: Callable for DI / testing.
    """

    def __init__(
        self,
        *,
        imap_host: str,
        imap_port: int = 993,
        smtp_host: str,
        smtp_port: int = 587,
        username: str,
        password: str,
        use_starttls: bool = True,
        timeout: int = _DEFAULT_TIMEOUT,
        ssl_context: ssl.SSLContext | None = None,
        imap_client_factory: object | None = None,
        smtp_client_factory: object | None = None,
    ) -> None:
        self._imap_host = imap_host
        self._imap_port = imap_port
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._username = username
        self._password = password
        self._use_starttls = use_starttls
        self._timeout = timeout
        self._ssl_ctx = ssl_context or _create_default_ssl_context()

        self._imap_factory = imap_client_factory
        self._smtp_factory = smtp_client_factory

        self._imap: imaplib.IMAP4_SSL | None = None
        self._uid_validity: int | None = None
        self._connected = False

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def connect(
        self, *, readonly: bool = False, authorized: Callable[[], bool] | None = None
    ) -> bool:
        self._uid_validity = None
        try:
            if self._imap_factory is not None:
                self._imap = self._imap_factory()  # type: ignore[operator]
            else:
                self._imap = imaplib.IMAP4_SSL(
                    host=self._imap_host,
                    port=self._imap_port,
                    ssl_context=self._ssl_ctx,
                    timeout=self._timeout,
                )
            if authorized is not None and authorized() is not True:
                self.disconnect()
                return False
            self._imap.login(self._username, self._password)
            if authorized is not None and authorized() is not True:
                self.disconnect()
                return False
            reply = (
                self._imap.select("INBOX", readonly=True)
                if readonly
                else self._imap.select("INBOX")
            )
            status, _ = reply
            if status != "OK":
                raise imaplib.IMAP4.error("mailbox selection failed")
            self._uid_validity = _identifier_response(self._imap, "UIDVALIDITY")
            self._connected = True
            logger.info("IMAP connected")
            return True
        except imaplib.IMAP4.error:
            logger.error("IMAP authentication or mailbox selection failed")
            self.disconnect()
            return False
        except Exception as exc:
            logger.error("IMAP connection failed (%s)", type(exc).__name__)
            self.disconnect()
            return False

    def poll_inbox_arrivals(
        self,
        *,
        after: ImapInboxPosition | None,
        authorized: Callable[[], bool],
    ) -> ImapInboxPoll | None:
        """Baseline or inspect additions to INBOX on a fresh read-only selection.

        UIDNEXT defines a cutoff even when a message was moved or appended with
        a client-chosen date. IMAP cannot establish how a message entered INBOX.
        A missing result gives the caller no new position to persist.
        """
        if self._imap is not None:
            return None
        try:
            if authorized() is not True or not self.connect(readonly=True, authorized=authorized):
                return None
            imap = self._imap
            validity = self._uid_validity
            assert imap is not None
            next_uid = _identifier_response(imap, "UIDNEXT")
            sticky = imap.response("UIDNOTSTICKY") == ("UIDNOTSTICKY", [None])
            if validity is None or next_uid is None or not sticky or authorized() is not True:
                return None
            generation = self._mailbox_key(validity)
            if after is None:
                return ImapInboxPoll(ImapInboxPosition(generation, next_uid))
            if (
                after.generation_key != generation
                or type(after.next_uid) is not int
                or not 1 <= after.next_uid <= next_uid
            ):
                return None
            if after.next_uid == next_uid:
                return ImapInboxPoll(after)

            last_uid = min(next_uid - 1, after.next_uid + _ARRIVAL_SCAN_WIDTH - 1)
            status, data = imap.uid(
                "SEARCH", None, "UID", f"{after.next_uid}:{last_uid}", "UNDELETED"
            )
            if authorized() is not True or status != "OK" or len(data) != 1:
                return None
            if not isinstance(data[0], bytes) or len(data[0]) > _ARRIVAL_SCAN_WIDTH * 11:
                return None
            uids: set[int] = set()
            for value in data[0].split():
                uid = _imap_identifier(value)
                if uid is None or not after.next_uid <= uid <= last_uid or uid in uids:
                    return None
                uids.add(uid)
            return ImapInboxPoll(
                ImapInboxPosition(generation, last_uid + 1),
                tuple(self._mailbox_key(validity, uid) for uid in sorted(uids)),
                caught_up=last_uid + 1 == next_uid,
            )
        except Exception as exc:
            logger.warning("IMAP arrival poll failed (%s)", type(exc).__name__)
            return None
        finally:
            self.disconnect()

    def fetch_unread(self, limit: int = 10) -> list[EmailEnvelope]:
        if not self._connected or self._imap is None:
            logger.warning("IMAP not connected; call connect() first")
            return []

        try:
            status, data = self._imap.search(None, "UNSEEN")
            if status != "OK" or not data or not data[0]:
                return []

            msg_nums = data[0].split()
            msg_nums = msg_nums[-limit:] if limit else msg_nums

            envelopes: list[EmailEnvelope] = []
            for num in reversed(msg_nums):
                try:
                    env = self._fetch_envelope(num)
                    if env is not None:
                        envelopes.append(env)
                except Exception as exc:
                    logger.warning("IMAP message fetch failed (%s)", type(exc).__name__)

            return envelopes
        except Exception as exc:
            logger.error("IMAP unread fetch failed (%s)", type(exc).__name__)
            return []

    def _fetch_envelope(self, msg_num: bytes) -> EmailEnvelope | None:
        assert self._imap is not None
        status, parts = self._imap.fetch(msg_num, "(UID FLAGS BODY.PEEK[HEADER])")  # type: ignore[arg-type]
        if status != "OK" or not parts:
            return None

        for index, part in enumerate(parts):
            if isinstance(part, tuple) and part[0].startswith(msg_num + b" ("):
                metadata, raw_headers = part
                # imaplib stores syntax after the literal as a separate fragment.
                tail = parts[index + 1] if index + 1 < len(parts) else None
                if isinstance(tail, bytes) and tail.startswith(b" "):
                    metadata += tail
                flags = imaplib.ParseFlags(metadata.upper())
                break
        else:
            return None

        if rb"\SEEN" in flags or rb"\DELETED" in flags:
            return None

        msg = email.message_from_bytes(raw_headers, policy=email.policy.default)
        from_addr = msg.get("From", "")
        subject = msg.get("Subject", "(no subject)")
        date_str = msg.get("Date", "")
        to_addrs_raw = msg.get("To", "")
        message_id = msg.get("Message-ID", str(msg_num))

        received_at = _parse_email_date(date_str) or datetime.now(UTC)
        snippet = subject[:200] if subject else ""
        to_addrs = [addr.strip() for addr in to_addrs_raw.split(",") if addr.strip()]

        return EmailEnvelope(
            message_id=message_id,
            from_addr=from_addr,
            subject=subject,
            snippet=snippet,
            received_at=received_at,
            to_addrs=to_addrs,
            labels=["unread"],
            flagged=rb"\FLAGGED" in flags,
            notice_key=self._notice_key(metadata),
        )

    def _notice_key(self, metadata: bytes) -> str | None:
        """Bind an Inbox notice to server metadata outside the message headers."""
        if self._uid_validity is None:
            return None
        uids = _UID_PATTERN.findall(_FLAGS_PATTERN.sub(b"", metadata))
        uid = _imap_identifier(uids[0]) if len(uids) == 1 else None
        if uid is None:
            return None
        return self._mailbox_key(self._uid_validity, uid)

    def _mailbox_key(self, validity: int, *uids: int) -> str:
        key = [
            self._imap_host.lower(),
            self._imap_port,
            self._username,
            "INBOX",
            validity,
            *uids,
        ]
        return hashlib.sha256(json.dumps(key).encode("ascii")).hexdigest()

    def list_mailboxes(self) -> list[str]:
        if not self._connected or self._imap is None:
            return []
        try:
            status, data = self._imap.list()
            if status != "OK" or not data:
                return []
            boxes: list[str] = []
            for item in data:
                if isinstance(item, bytes):
                    decoded = item.decode("utf-8", errors="replace")
                    parts = decoded.rsplit('"', 2)
                    if len(parts) >= 2:
                        boxes.append(parts[-2])
                    else:
                        boxes.append(decoded)
            return boxes
        except Exception as exc:
            logger.error("IMAP list_mailboxes failed: %s", exc)
            return []

    def mark_as_read(self, message_id: str) -> bool:
        if not self._connected or self._imap is None:
            return False
        try:
            status, data = self._imap.search(None, f'(HEADER Message-ID "{message_id}")')
            if status != "OK" or not data or not data[0]:
                return False
            for num in data[0].split():
                self._imap.store(num, "+FLAGS", "\\Seen")
            return True
        except Exception as exc:
            logger.error("IMAP mark_as_read failed for %s: %s", message_id, exc)
            return False

    # ------------------------------------------------------------------
    # Send operations
    # ------------------------------------------------------------------

    def send(
        self,
        *,
        from_addr: str,
        to_addrs: list[str],
        subject: str,
        body: str,
        reply_to: str | None = None,
    ) -> SendResult:
        try:
            msg = EmailMessage()
            msg["From"] = from_addr
            msg["To"] = ", ".join(to_addrs)
            msg["Subject"] = subject
            if reply_to:
                msg["Reply-To"] = reply_to
            msg.set_content(body)

            smtp_conn = self._create_smtp_connection()
            try:
                smtp_conn.login(self._username, self._password)
                smtp_conn.send_message(msg)
                logger.info(
                    "Email sent via SMTP to %s (subject=%r)",
                    to_addrs,
                    subject,
                )
                return SendResult(ok=True, message_id=msg.get("Message-ID"))
            finally:
                try:
                    smtp_conn.quit()
                except Exception:
                    pass
        except smtplib.SMTPAuthenticationError as exc:
            logger.error("SMTP authentication failed for %s: %s", self._username, exc)
            return SendResult(ok=False, error="SMTP authentication failed")
        except smtplib.SMTPException as exc:
            logger.error("SMTP send failed: %s", exc)
            return SendResult(ok=False, error=f"SMTP error: {exc}")
        except Exception as exc:
            logger.error("Email send failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    def _create_smtp_connection(self) -> smtplib.SMTP:
        if self._smtp_factory is not None:
            return self._smtp_factory()  # type: ignore[no-any-return, operator]

        if self._use_starttls:
            conn = smtplib.SMTP(
                host=self._smtp_host,
                port=self._smtp_port,
                timeout=self._timeout,
            )
            conn.ehlo()
            conn.starttls(context=self._ssl_ctx)
            conn.ehlo()
        else:
            conn = smtplib.SMTP_SSL(
                host=self._smtp_host,
                port=self._smtp_port,
                context=self._ssl_ctx,
                timeout=self._timeout,
            )
        return conn

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def disconnect(self) -> None:
        if self._imap is not None:
            try:
                # CLOSE can expunge messages in a read-write selected mailbox.
                self._imap.logout()
            except Exception:
                pass
            self._imap = None
        self._connected = False
        self._uid_validity = None

    @property
    def is_connected(self) -> bool:
        return self._connected


def _parse_email_date(date_str: str) -> datetime | None:
    if not date_str:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(date_str)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    except Exception:
        return None


__all__ = ["ImapSmtpEmailBackend"]
