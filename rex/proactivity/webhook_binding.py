"""Identity bound to an exact private webhook sender review."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rex.credential_vault import validate_credential_ref
from rex.identity import validate_user_id

if TYPE_CHECKING:
    from rex.proactivity.unattended import AgentConsentTarget

WEBHOOK_INTEGRATION = "private_agent_webhook"
WEBHOOK_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True, slots=True, repr=False)
class WebhookSender:
    """Trusted owner-reviewed binding supplied by the private receiver."""

    owner_user_id: str
    recipient_id: str
    sender_id: str
    key_id: str
    credential_ref: str

    def __post_init__(self) -> None:
        validate_user_id(self.owner_user_id)
        for value in (self.recipient_id, self.sender_id, self.key_id):
            if not isinstance(value, str) or WEBHOOK_ID.fullmatch(value) is None:
                raise ValueError("webhook binding requires canonical installation and key IDs")
        validate_credential_ref(self.credential_ref)

    @property
    def credential_name(self) -> str:
        return f"{WEBHOOK_INTEGRATION}:{self.sender_id}:{self.key_id}"

    def to_json(self) -> list[str]:
        return [self.recipient_id, self.sender_id, self.key_id, self.credential_ref]

    @classmethod
    def from_json(cls, owner: str, value: object) -> WebhookSender:
        if (
            not isinstance(value, list)
            or len(value) != 4
            or any(not isinstance(field, str) for field in value)
        ):
            raise ValueError("invalid private webhook sender")
        return cls(owner, *value)

    def consent_binding(self, target: AgentConsentTarget) -> str:
        fields = [
            "askrex-agent-event/consent/v1",
            self.owner_user_id,
            *self.to_json(),
            "ready",
            *target.to_json(),
        ]
        return hashlib.sha256(json.dumps(fields).encode("ascii")).hexdigest()
