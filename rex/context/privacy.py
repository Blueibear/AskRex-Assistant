"""Owner-bound context/privacy settings shared by desktop and mobile adapters."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rex.context.location_policy import LocationGrantStore
from rex.context.situational import REVIEWED_COMMUTE_READERS, CurrentInfoReader
from rex.context.source_policy import (
    COMMUTE_DESTINATION_CONSENT_PREFIX,
    DREAMING_SOURCE_ID,
    PROCEDURAL_MEMORY_SOURCE_ID,
    STRUCTURED_MEMORY_SOURCE_ID,
    AudienceScope,
    ContextSourcePolicy,
    ContextSourcePolicyStore,
    ContextSourceType,
    DisclosurePolicy,
)
from rex.file_transactions import atomic_write_text, file_transaction
from rex.identity import validate_user_id
from rex.runtime_paths import user_data_path
from rex.suggestions.interruption_budget import DEFAULT_CONTEXTUAL_DAILY_LIMIT

if TYPE_CHECKING:
    from rex.memory_dreaming import DreamingReview

_SCHEMA_VERSION = 1
_OPT_IN_MEMORY_SOURCES = (STRUCTURED_MEMORY_SOURCE_ID, PROCEDURAL_MEMORY_SOURCE_ID)


@dataclass(frozen=True, slots=True)
class ContextPrivacyPreferences:
    owner_user_id: str
    proactive_assistance: bool = False
    contextual_daily_limit: int = DEFAULT_CONTEXTUAL_DAILY_LIMIT

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner_user_id", validate_user_id(self.owner_user_id))
        if not isinstance(self.proactive_assistance, bool):
            raise ValueError("proactive_assistance must be boolean")
        if type(self.contextual_daily_limit) is not int or self.contextual_daily_limit not in (
            1,
            DEFAULT_CONTEXTUAL_DAILY_LIMIT,
        ):
            raise ValueError("contextual_daily_limit must be one or two")


class ContextPrivacyPreferenceStore:
    """Persist one user's proactive-assistance preference with owner-only mutation."""

    def __init__(self, root: Path | str | None = None) -> None:
        self._root = Path(root) if root is not None else None

    def _path(self, owner_user_id: str) -> Path:
        owner = validate_user_id(owner_user_id)
        if self._root is not None:
            return self._root / owner / "context_preferences.json"
        return user_data_path(owner, "context", "preferences.json")

    def get(self, owner_user_id: str) -> ContextPrivacyPreferences:
        owner = validate_user_id(owner_user_id)
        path = self._path(owner)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return ContextPrivacyPreferences(owner)
        except (OSError, ValueError) as exc:
            raise ValueError("Context privacy preferences are unreadable") from exc
        if not isinstance(payload, dict) or payload.get("version") != _SCHEMA_VERSION:
            raise ValueError("Context privacy preferences have invalid schema")
        if payload.get("owner_user_id") != owner:
            raise ValueError("Context privacy preferences have invalid ownership")
        enabled = payload.get("proactive_assistance")
        if not isinstance(enabled, bool):
            raise ValueError("Context privacy preferences have invalid schema")
        return ContextPrivacyPreferences(
            owner, enabled, payload.get("contextual_daily_limit", DEFAULT_CONTEXTUAL_DAILY_LIMIT)
        )

    def set_proactive_assistance(
        self,
        *,
        owner_user_id: str,
        enabled: bool,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> ContextPrivacyPreferences:
        return self._update(
            owner_user_id,
            actor_user_id,
            lambda saved: replace(saved, proactive_assistance=enabled),
            check_owner=check_owner,
        )

    def set_contextual_daily_limit(
        self, *, owner_user_id: str, actor_user_id: str, limit: int
    ) -> ContextPrivacyPreferences:
        return self._update(
            owner_user_id, actor_user_id, lambda saved: replace(saved, contextual_daily_limit=limit)
        )

    def _update(
        self,
        owner_user_id: str,
        actor_user_id: str,
        update: Callable[[ContextPrivacyPreferences], ContextPrivacyPreferences],
        *,
        check_owner: Callable[[], None] | None = None,
    ) -> ContextPrivacyPreferences:
        owner = validate_user_id(owner_user_id)
        actor = validate_user_id(actor_user_id)
        if owner != actor:
            raise PermissionError("owner authorization required")
        path = self._path(owner)
        with file_transaction(path):
            if check_owner is not None:
                check_owner()
            saved = update(self.get(owner))
            payload = {
                "version": _SCHEMA_VERSION,
                "owner_user_id": owner,
                "proactive_assistance": saved.proactive_assistance,
                "contextual_daily_limit": saved.contextual_daily_limit,
            }
            atomic_write_text(
                path, json.dumps(payload, indent=2) + "\n", before_replace=check_owner
            )
        return saved


class ContextPrivacyService:
    """Canonical owner-authority boundary for context/privacy settings."""

    def __init__(
        self,
        *,
        source_policy_store: ContextSourcePolicyStore,
        location_grant_store: LocationGrantStore,
        knowledge_base: Any,
        preference_store: ContextPrivacyPreferenceStore,
        commute_readers: Mapping[str, CurrentInfoReader] | None = None,
    ) -> None:
        self.source_policy_store = source_policy_store
        self.location_grant_store = location_grant_store
        self.knowledge_base = knowledge_base
        self.preference_store = preference_store
        readers = REVIEWED_COMMUTE_READERS if commute_readers is None else commute_readers
        self._commute_choices = {
            reader.destination_consent_id(kind): (kind, reader.provider_id)
            for kind, reader in readers.items()
        }

    @staticmethod
    def _require_owner(owner_user_id: str, actor_user_id: str) -> str:
        owner = validate_user_id(owner_user_id)
        actor = validate_user_id(actor_user_id)
        if owner != actor:
            raise PermissionError("owner authorization required")
        return owner

    @staticmethod
    def _source_payload(policy: Any, actor_user_id: str) -> dict[str, Any]:
        return {
            "source_id": policy.source_id,
            "source_type": policy.source_type.value,
            "audience_scope": policy.audience_scope.value,
            "context_enabled": policy.context_enabled,
            "disclosure_policy": policy.disclosure_policy.value,
            "mutable": policy.owner_user_id == actor_user_id,
        }

    @staticmethod
    def _upload_payload(doc: Any) -> dict[str, Any]:
        return {
            "doc_id": doc.doc_id,
            "title": doc.title,
            "audience_scope": doc.audience_scope,
            "context_enabled": doc.context_enabled,
        }

    def get_assistance_preferences(self, user_id: str) -> dict[str, bool]:
        owner = validate_user_id(user_id)
        return {
            "location_assist": self.location_grant_store.get(owner).location_assist,
            "proactive_assistance": self.preference_store.get(owner).proactive_assistance,
        }

    def get_state(self, user_id: str) -> dict[str, Any]:
        user = validate_user_id(user_id)
        sources = [
            self._source_payload(policy, user)
            for policy in self.source_policy_store.list_for_user(user)
            if policy.source_id != DREAMING_SOURCE_ID
            and not policy.source_id.startswith(COMMUTE_DESTINATION_CONSENT_PREFIX)
        ]
        saved_source_ids = {source["source_id"] for source in sources}
        for source_id in _OPT_IN_MEMORY_SOURCES:
            if source_id not in saved_source_ids:
                sources.append(self._source_payload(self._memory_policy(user, source_id), user))
        uploads = [
            self._upload_payload(doc)
            for doc in self.knowledge_base.list_documents_for_user(
                user,
                context_only=False,
                limit=100,
            )
            if doc.owner_user_id == user
        ]
        grants = self.location_grant_store.get(user)
        preferences = self.preference_store.get(user)
        return {
            "sources": sources,
            "uploads": uploads,
            "location": {
                "location_assist": grants.location_assist,
                "shared_with": list(grants.shared_with),
            },
            "proactive_assistance": preferences.proactive_assistance,
            "contextual_daily_limit": preferences.contextual_daily_limit,
        }

    def set_source_context(
        self,
        *,
        owner_user_id: str,
        source_id: str,
        enabled: bool,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        if source_id == DREAMING_SOURCE_ID:
            raise PermissionError("Private memory rehearsal consent requires its own control")
        if source_id.startswith(COMMUTE_DESTINATION_CONSENT_PREFIX):
            raise PermissionError("Commute destination disclosure requires its own control")
        if check_owner is not None:
            check_owner()
        policy = self.source_policy_store.get(source_id, subject_user_id=owner)
        if policy is None and source_id in _OPT_IN_MEMORY_SOURCES:
            if type(enabled) is not bool:
                raise ValueError("enabled must be boolean")
            default = self._memory_policy(owner, source_id)
            if not enabled:
                return self._source_payload(default, owner)
            saved = self.source_policy_store.put(
                replace(default, context_enabled=True), check_owner=check_owner
            )
            return self._source_payload(saved, owner)
        if policy is None or policy.owner_user_id != owner:
            raise PermissionError("owner authorization required")
        if policy.source_type is ContextSourceType.UPLOAD:
            self.knowledge_base.assign_document_policy(
                source_id.removeprefix("upload:"),
                owner_user_id=owner,
                actor_user_id=actor_user_id,
                audience_scope=None,
                context_enabled=enabled,
                check_owner=check_owner,
            )
            current = self.source_policy_store.get(source_id, subject_user_id=owner)
            if (
                current is None
                or current.owner_user_id != owner
                or current.context_enabled != enabled
            ):
                raise OSError("Unable to verify the saved upload context preference")
            return self._source_payload(current, owner)
        saved = self.source_policy_store.set_context_enabled(
            owner, source_id, enabled, check_owner=check_owner
        )
        return self._source_payload(saved, owner)

    def get_dreaming_consent(self, user_id: str) -> bool:
        return self.source_policy_store.get_dreaming_consent(user_id) is not None

    def review_dreaming_conflicts(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        check_owner: Callable[[], None],
    ) -> DreamingReview:
        from rex.memory_dreaming import review_dreaming_conflicts

        owner = self._require_owner(owner_user_id, actor_user_id)
        return review_dreaming_conflicts(
            user_id=owner, source_policy_store=self.source_policy_store, check_owner=check_owner
        )

    def get_commute_destination_consents(self, user_id: str) -> list[dict[str, str | bool]]:
        """Describe reviewed choices without returning any destination or source data."""
        owner = validate_user_id(user_id)
        return [
            {
                "source_id": source_id,
                "kind": kind,
                "provider_id": provider_id,
                "enabled": self.source_policy_store.get_commute_destination_consent(
                    owner, source_id
                )
                is not None,
            }
            for source_id, (kind, provider_id) in sorted(self._commute_choices.items())
        ]

    def set_commute_destination_consent(
        self, *, owner_user_id: str, actor_user_id: str, source_id: str, enabled: bool
    ) -> bool:
        owner = self._require_owner(owner_user_id, actor_user_id)
        if source_id not in self._commute_choices:
            raise ValueError("This commute provider configuration is no longer available")
        return self.source_policy_store.set_commute_destination_consent(owner, source_id, enabled)

    def set_dreaming_consent(
        self,
        *,
        owner_user_id: str,
        enabled: bool,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> bool:
        owner = self._require_owner(owner_user_id, actor_user_id)
        return self.source_policy_store.set_dreaming_consent(
            owner, enabled, check_owner=check_owner
        )

    def reset_dreaming_checkpoint(
        self,
        *,
        owner_user_id: str,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> None:
        from rex.memory_dreaming import reset_dreaming_checkpoint

        owner = self._require_owner(owner_user_id, actor_user_id)
        reset_dreaming_checkpoint(
            user_id=owner, source_policy_store=self.source_policy_store, check_owner=check_owner
        )

    @staticmethod
    def _memory_policy(owner: str, source_id: str) -> ContextSourcePolicy:
        return ContextSourcePolicy(
            source_id=source_id,
            source_type=ContextSourceType.MEMORY,
            owner_user_id=owner,
            audience_scope=AudienceScope.PRIVATE,
            context_enabled=False,
            disclosure_policy=DisclosurePolicy.OWNER_ONLY,
        )

    def update_upload_policy(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        audience_scope: str,
        context_enabled: bool,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        saved = self.knowledge_base.assign_document_policy(
            doc_id,
            owner_user_id=owner,
            actor_user_id=actor_user_id,
            audience_scope=audience_scope,
            context_enabled=context_enabled,
            check_owner=check_owner,
        )
        return self._upload_payload(saved)

    def set_location_assist(
        self,
        *,
        owner_user_id: str,
        enabled: bool,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        grants = self.location_grant_store.set_assist(
            owner_user_id=owner,
            enabled=enabled,
            actor_user_id=actor_user_id,
            check_owner=check_owner,
        )
        return {
            "location_assist": grants.location_assist,
            "shared_with": list(grants.shared_with),
        }

    def set_location_share(
        self,
        *,
        owner_user_id: str,
        recipient_user_id: str,
        enabled: bool,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        grants = self.location_grant_store.set_share(
            owner_user_id=owner,
            recipient_user_id=recipient_user_id,
            enabled=enabled,
            actor_user_id=actor_user_id,
            check_owner=check_owner,
        )
        return {
            "location_assist": grants.location_assist,
            "shared_with": list(grants.shared_with),
        }

    def set_proactive_assistance(
        self,
        *,
        owner_user_id: str,
        enabled: bool,
        actor_user_id: str,
        check_owner: Callable[[], None] | None = None,
    ) -> bool:
        owner = self._require_owner(owner_user_id, actor_user_id)
        saved = self.preference_store.set_proactive_assistance(
            owner_user_id=owner,
            enabled=enabled,
            actor_user_id=actor_user_id,
            check_owner=check_owner,
        )
        return saved.proactive_assistance

    def set_contextual_daily_limit(
        self, *, owner_user_id: str, actor_user_id: str, limit: int
    ) -> int:
        saved = self.preference_store.set_contextual_daily_limit(
            owner_user_id=owner_user_id, actor_user_id=actor_user_id, limit=limit
        )
        return saved.contextual_daily_limit


_DEFAULT_SERVICE: ContextPrivacyService | None = None
_DEFAULT_SERVICE_LOCK = threading.Lock()


def get_context_privacy_service() -> ContextPrivacyService:
    global _DEFAULT_SERVICE
    with _DEFAULT_SERVICE_LOCK:
        if _DEFAULT_SERVICE is None:
            from rex.knowledge_base import get_knowledge_base

            source_policy = ContextSourcePolicyStore()
            _DEFAULT_SERVICE = ContextPrivacyService(
                source_policy_store=source_policy,
                location_grant_store=LocationGrantStore(source_policy_store=source_policy),
                knowledge_base=get_knowledge_base(),
                preference_store=ContextPrivacyPreferenceStore(),
            )
        return _DEFAULT_SERVICE


__all__ = [
    "ContextPrivacyPreferences",
    "ContextPrivacyPreferenceStore",
    "ContextPrivacyService",
    "get_context_privacy_service",
]
