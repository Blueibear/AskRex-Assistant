"""Authenticate one private Agent Runtime webhook envelope before admission."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from rex.agents.run import WEBHOOK_AGENT_SOURCE, MonitorOccurrence
from rex.credential_vault import (
    CredentialVaultBackend,
    VaultCorruptedError,
    VaultUnavailableError,
    get_credential_vault,
)
from rex.credentials import CredentialManager
from rex.identity import validate_user_id
from rex.proactivity.unattended import (
    AgentConsentTarget,
    UnattendedAuthority,
    UnattendedGrant,
    WebhookAgentRegistration,
    WebhookAgentReview,
)
from rex.proactivity.webhook_binding import WEBHOOK_ID, WEBHOOK_INTEGRATION
from rex.proactivity.webhook_binding import WebhookSender as WebhookSender

WEBHOOK_PATH = "/internal/agent-events/v1"
WEBHOOK_BODY_LIMIT = 256
_READY_BODY = b'{"event":"ready"}'
_HEADER_NAMES = frozenset(
    {"x-rex-sender", "x-rex-key", "x-rex-event", "x-rex-time", "x-rex-signature"}
)
_SIGNATURE = re.compile(r"[0-9a-f]{64}")
_EPOCH_SECOND = re.compile(r"(?:0|[1-9][0-9]{0,11})")


def _read_current_signing_key(
    sender: WebhookSender, credentials: CredentialManager
) -> bytes | None:
    context = {
        "integration": WEBHOOK_INTEGRATION,
        "account": sender.sender_id,
        "slot": sender.key_id,
    }
    secret = credentials.get_contextual_vault_secret(
        sender.credential_name, expected_ref=sender.credential_ref, **context
    )
    if secret is None or _SIGNATURE.fullmatch(secret) is None:
        return None
    # The owner can replace the configured reference while the vault is reading it.
    current_ref = credentials.get_contextual_vault_reference(sender.credential_name, **context)
    if current_ref != sender.credential_ref:
        return None
    return bytes.fromhex(secret)


class WebhookEnvelopeError(ValueError):
    """Invalid request with a content-free response status."""

    def __init__(self, status: int) -> None:
        super().__init__("private webhook request rejected")
        self.status = status


class WebhookSenderConsent:
    """Owner review and key retirement for the in-process private sender pilot."""

    def __init__(self, authority: UnattendedAuthority) -> None:
        self._authority = authority

    @staticmethod
    def _vault(owner: str) -> CredentialVaultBackend:
        return get_credential_vault(scope="user", user_id=owner)

    @staticmethod
    def _require_key(sender: WebhookSender) -> None:
        credentials = CredentialManager(scope="user", user_id=sender.owner_user_id)
        if _read_current_signing_key(sender, credentials) is None:
            raise PermissionError("private webhook signing key unavailable")

    def review(
        self,
        sender: WebhookSender,
        target: AgentConsentTarget,
        *,
        actor_user_id: str,
        require_current: Callable[[], None],
    ) -> WebhookAgentReview:
        """Prepare the exact binding during a live, trusted owner visit."""
        if validate_user_id(actor_user_id) != sender.owner_user_id:
            raise PermissionError("owner authorization required")
        require_current()
        review = self._authority.review_webhook_agent_consent(
            owner_user_id=sender.owner_user_id,
            actor_user_id=actor_user_id,
            binding_digest=sender.consent_binding(target),
        )
        require_current()
        self._require_key(sender)
        require_current()
        return review

    def confirm(
        self,
        sender: WebhookSender,
        target: AgentConsentTarget,
        review: WebhookAgentReview,
        *,
        actor_user_id: str,
        require_confirmed_review: Callable[[], None],
    ) -> UnattendedGrant:
        """Publish only while the native confirmation, target and key remain current."""

        def require_current() -> None:
            require_confirmed_review()
            self._require_key(sender)
            require_confirmed_review()

        return self._authority.set_webhook_agent_consent(
            owner_user_id=sender.owner_user_id,
            actor_user_id=actor_user_id,
            registration=WebhookAgentRegistration(sender, target),
            review=review,
            require_current=require_current,
        )

    def retire(
        self,
        sender: WebhookSender,
        target: AgentConsentTarget,
        *,
        actor_user_id: str,
        grant_id: str,
        require_current: Callable[[], None],
    ) -> None:
        """Keep retirement possible after target or key registry changes."""

        def retire_key() -> None:
            require_current()
            vault = self._vault(sender.owner_user_id)
            require_current()
            vault.delete_secret(
                sender.credential_ref,
                integration=WEBHOOK_INTEGRATION,
                account=sender.sender_id,
                slot=sender.key_id,
            )
            require_current()
            if vault.has_secret(
                sender.credential_ref,
                integration=WEBHOOK_INTEGRATION,
                account=sender.sender_id,
                slot=sender.key_id,
            ):
                raise VaultUnavailableError("private webhook key retirement did not persist")

        self._authority.retire_webhook_agent_consent(
            owner_user_id=sender.owner_user_id,
            actor_user_id=actor_user_id,
            grant_id=grant_id,
            binding_digest=sender.consent_binding(target),
            require_current=require_current,
            retire_key=retire_key,
        )


@dataclass(frozen=True, slots=True, repr=False)
class WebhookEnvelope:
    sender_id: str
    key_id: str
    event_id: str
    timestamp: str
    signature: str

    @classmethod
    def parse(
        cls,
        *,
        method: str,
        path: str,
        content_type: str,
        headers: tuple[tuple[str, str], ...],
        body: bytes,
    ) -> WebhookEnvelope:
        """Parse the unmerged authentication headers and the exact v1 request."""
        if len(body) > WEBHOOK_BODY_LIMIT:
            raise WebhookEnvelopeError(413)
        if (
            method != "POST"
            or path != WEBHOOK_PATH
            or content_type != "application/json"
            or body != _READY_BODY
            or len(headers) != len(_HEADER_NAMES)
        ):
            raise WebhookEnvelopeError(400)
        values: dict[str, str] = {}
        for raw_name, value in headers:
            if len(raw_name) > len("x-rex-signature") or len(value) > 64:
                raise WebhookEnvelopeError(400)
            name = raw_name.lower()
            if name not in _HEADER_NAMES or name in values:
                raise WebhookEnvelopeError(400)
            values[name] = value
        sender = values["x-rex-sender"]
        key = values["x-rex-key"]
        event = values["x-rex-event"]
        timestamp = values["x-rex-time"]
        signature = values["x-rex-signature"]
        if (
            any(WEBHOOK_ID.fullmatch(value) is None for value in (sender, key, event))
            or _EPOCH_SECOND.fullmatch(timestamp) is None
            or _SIGNATURE.fullmatch(signature) is None
        ):
            raise WebhookEnvelopeError(400)
        return cls(sender, key, event, timestamp, signature)

    def _occurred_at(self) -> datetime:
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        try:
            return epoch + timedelta(seconds=int(self.timestamp))
        except OverflowError:
            raise WebhookEnvelopeError(400) from None

    def is_fresh(self, now: datetime) -> bool:
        return timedelta(seconds=-5) <= now - self._occurred_at() <= timedelta(seconds=60)

    def authenticate(
        self,
        sender: WebhookSender,
        *,
        current_sender: Callable[[], WebhookSender | None],
        clock: Callable[[], datetime],
        credentials_for_owner: Callable[[str], CredentialManager],
        require_fresh: bool = True,
    ) -> MonitorOccurrence:
        """Return only opaque private provenance after an exact live vault lookup."""
        if (
            self.sender_id != sender.sender_id
            or self.key_id != sender.key_id
            or (require_fresh and not self.is_fresh(clock()))
            or sender != current_sender()
        ):
            raise WebhookEnvelopeError(403)
        try:
            credentials = credentials_for_owner(sender.owner_user_id)
            if sender != current_sender():
                raise WebhookEnvelopeError(403)
            key = _read_current_signing_key(sender, credentials)
        except (VaultCorruptedError, VaultUnavailableError, OSError):
            raise WebhookEnvelopeError(403) from None
        if key is None:
            raise WebhookEnvelopeError(403)
        transcript = "\n".join(
            (
                "askrex-agent-event/v1",
                "POST",
                WEBHOOK_PATH,
                sender.recipient_id,
                self.sender_id,
                self.key_id,
                self.event_id,
                self.timestamp,
                hashlib.sha256(_READY_BODY).hexdigest(),
                "",
            )
        ).encode("ascii")
        expected = hmac.digest(key, transcript, "sha256").hex()
        if (
            not hmac.compare_digest(expected, self.signature)
            or sender != current_sender()
            or (require_fresh and not self.is_fresh(clock()))
        ):
            raise WebhookEnvelopeError(403)
        replay_scope = "\n".join(
            (
                "askrex-agent-event/replay/v1",
                sender.owner_user_id,
                sender.recipient_id,
                sender.sender_id,
                self.event_id,
                "",
            )
        ).encode("ascii")
        return MonitorOccurrence(
            WEBHOOK_AGENT_SOURCE, hashlib.sha256(replay_scope).hexdigest(), self._occurred_at()
        )
