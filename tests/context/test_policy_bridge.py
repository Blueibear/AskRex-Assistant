from __future__ import annotations

import pytest

from rex.context.location_policy import LocationGrantStore
from rex.context.source_policy import (
    PROCEDURAL_MEMORY_SOURCE_ID,
    STRUCTURED_MEMORY_SOURCE_ID,
    AudienceScope,
    ContextSourcePolicyStore,
    ContextSourceType,
    DisclosurePolicy,
)
from rex.knowledge_base import KnowledgeBase


def _service(tmp_path):
    from rex.context.privacy import ContextPrivacyPreferenceStore, ContextPrivacyService

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    location = LocationGrantStore(tmp_path / "location", source_policy_store=policy)
    knowledge = KnowledgeBase(
        tmp_path / "docs.json",
        tmp_path / "index.json",
        source_policy_store=policy,
    )
    preferences = ContextPrivacyPreferenceStore(tmp_path / "preferences")
    service = ContextPrivacyService(
        source_policy_store=policy,
        location_grant_store=location,
        knowledge_base=knowledge,
        preference_store=preferences,
    )
    return service, policy, location, knowledge, preferences


def test_dreaming_review_requires_the_current_desktop_owner_and_hides_parse_errors(
    tmp_path, monkeypatch
):
    from bridge import rex_context_policy_bridge as bridge
    from rex.memory import LongTermMemory
    from rex.memory_dreaming import run_dreaming_batch

    service, policy, _, _, _ = _service(tmp_path)
    monkeypatch.setattr("rex.memory._DATA_DIR", tmp_path / "memory")
    monkeypatch.setattr("rex.memory_dreaming.monotonic", lambda: 0.0)
    policy.set_dreaming_consent("alice", True)
    owner = LongTermMemory(user_id="alice")
    for value in ("blue", "green"):
        owner.add_entry("user_preferences", {"theme": value}, creation_source="desktop")
    assert (
        run_dreaming_batch(
            user_id="alice",
            is_current_owner=lambda: True,
            is_runtime_idle=lambda: True,
            source_policy_store=policy,
        )
        == "complete"
    )
    monkeypatch.setattr(bridge, "get_desktop_owner_snapshot", lambda: ("alice", "live"))
    request = {
        "command": "review_dreaming_conflicts",
        "user": "alice",
        "data_scope": "private",
        "selection_epoch": "live",
    }
    assert (
        bridge.handle_context_policy_request(request, service=service, bound_user_id="alice")[1]
        == 1
    )
    for change in ({"user": "bob"}, {"selection_epoch": "old"}):
        assert bridge.handle_context_policy_request({**request, **change}, service=service)[1] == 1
    body, code = bridge.handle_context_policy_request(request, service=service)
    assert code == 0 and len(body["dreaming_review"]["conflicts"]) == 1

    owner.storage_path.with_name("dreaming_checkpoint.json").write_text(
        '{"snapshot_digest":"private-canary"}', encoding="utf-8"
    )
    body, code = bridge.handle_context_policy_request(request, service=service)
    assert code == 1
    assert body == {"ok": False, "error": "Private memory review is unavailable."}


def test_admin_shaped_caller_cannot_enable_another_users_location(tmp_path):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    service, _policy, location, _knowledge, _preferences = _service(tmp_path)
    body, code = handle_context_policy_request(
        {
            "command": "set_location_assist",
            "user_id": "cole",
            "enabled": True,
            "caller_permissions": ["admin"],
        },
        service=service,
        bound_user_id="james",
    )

    assert code != 0
    assert body["ok"] is False
    assert location.get("cole").location_assist is False


def test_owner_can_promote_owned_upload_to_household(tmp_path):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    service, _policy, _location, knowledge, _preferences = _service(tmp_path)
    doc = knowledge.ingest_text(
        "private notes",
        "Trip",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=False,
    )

    body, code = handle_context_policy_request(
        {
            "command": "update_upload_policy",
            "doc_id": doc.doc_id,
            "audience_scope": "household",
            "context_enabled": True,
        },
        service=service,
        bound_user_id="james",
    )

    assert code == 0 and body["ok"] is True
    saved = knowledge.get_document_for_user(doc.doc_id, requester_user_id="james")
    assert saved is not None
    assert saved.audience_scope == "household"
    assert saved.context_enabled is True


def test_other_user_cannot_change_private_upload_policy(tmp_path):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    service, _policy, _location, knowledge, _preferences = _service(tmp_path)
    doc = knowledge.ingest_text(
        "private notes",
        "Trip",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )

    body, code = handle_context_policy_request(
        {
            "command": "update_upload_policy",
            "doc_id": doc.doc_id,
            "audience_scope": "household",
            "context_enabled": True,
        },
        service=service,
        bound_user_id="cole",
    )

    assert code != 0 and body["ok"] is False
    saved = knowledge.get_document_for_user(doc.doc_id, requester_user_id="james")
    assert saved is not None and saved.audience_scope == "private"


def test_owner_can_toggle_connected_source_and_proactivity(tmp_path):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    service, policy, _location, _knowledge, preferences = _service(tmp_path)
    policy.register_source(
        "integration:calendar",
        ContextSourceType.INTEGRATION,
        owner_user_id="james",
    )

    source_body, source_code = handle_context_policy_request(
        {
            "command": "set_source_context",
            "source_id": "integration:calendar",
            "enabled": False,
        },
        service=service,
        bound_user_id="james",
    )
    pref_body, pref_code = handle_context_policy_request(
        {"command": "set_proactive_assistance", "enabled": True},
        service=service,
        bound_user_id="james",
    )

    assert source_code == 0 and source_body["source"]["context_enabled"] is False
    assert pref_code == 0 and pref_body["proactive_assistance"] is True
    assert preferences.get("james").proactive_assistance is True


def test_state_lists_safe_owned_context_metadata(tmp_path):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    service, policy, location, knowledge, _preferences = _service(tmp_path)
    policy.register_source(
        "integration:calendar",
        ContextSourceType.INTEGRATION,
        owner_user_id="james",
    )
    knowledge.ingest_text(
        "secret contents must not appear",
        "Private Trip",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )
    location.set_assist(owner_user_id="james", enabled=True, actor_user_id="james")

    body, code = handle_context_policy_request(
        {"command": "get_state"},
        service=service,
        bound_user_id="james",
    )

    assert code == 0 and body["ok"] is True
    assert body["location"]["location_assist"] is True
    assert body["proactive_assistance"] is False
    assert body["uploads"][0]["title"] == "Private Trip"
    assert "secret contents" not in repr(body)
    assert any(item["source_id"] == "integration:calendar" for item in body["sources"])


def test_contextual_frequency_updates_only_the_authenticated_owners_preference(tmp_path):
    from bridge.rex_context_policy_bridge import handle_context_policy_request
    from rex.context.privacy import ContextPrivacyPreferenceStore

    service, _policy, _location, _knowledge, preferences = _service(tmp_path)
    root = tmp_path / "preferences"
    legacy = root / "james" / "context_preferences.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        '{"version": 1, "owner_user_id": "james", "proactive_assistance": true}', encoding="utf-8"
    )
    assert service.get_state("james")["contextual_daily_limit"] == 2

    request = {"command": "set_contextual_daily_limit", "limit": 1, "user_id": "james"}
    _, denied = handle_context_policy_request(request, service=service, bound_user_id="cole")
    assert denied != 0
    for invalid in (True, 0, 3, 1.0, "1", None):
        _, denied = handle_context_policy_request(
            {**request, "limit": invalid}, service=service, bound_user_id="james"
        )
        assert denied != 0
    assert preferences.get("james").contextual_daily_limit == 2

    body, code = handle_context_policy_request(request, service=service, bound_user_id="james")
    assert code == 0 and body == {"ok": True, "contextual_daily_limit": 1}
    assert service.get_state("james")["contextual_daily_limit"] == 1
    restarted = ContextPrivacyPreferenceStore(root)
    assert restarted.get("james").proactive_assistance
    restarted.set_proactive_assistance(owner_user_id="james", actor_user_id="james", enabled=False)
    assert not preferences.get("james").proactive_assistance
    assert preferences.get("james").contextual_daily_limit == 1
    assert preferences.get("cole").contextual_daily_limit == 2


def test_privacy_service_rejects_foreign_actor_even_without_transport(tmp_path):
    service, _policy, location, _knowledge, _preferences = _service(tmp_path)

    with pytest.raises(PermissionError, match="owner authorization"):
        service.set_location_assist(
            owner_user_id="cole",
            enabled=True,
            actor_user_id="james",
        )

    assert location.get("cole").location_assist is False


@pytest.mark.parametrize("caller_kind", ["openclaw", "self_maintenance", "developer_agent"])
def test_privileged_caller_labels_never_widen_privacy_authority(tmp_path, caller_kind):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    service, _policy, location, _knowledge, _preferences = _service(tmp_path)
    body, code = handle_context_policy_request(
        {
            "command": "set_location_assist",
            "user_id": "cole",
            "enabled": True,
            "caller_kind": caller_kind,
            "caller_permissions": ["admin", "self_modify"],
        },
        service=service,
        bound_user_id="james",
    )

    assert code != 0
    assert body["ok"] is False
    assert location.get("cole").location_assist is False


@pytest.mark.parametrize("source_id", [STRUCTURED_MEMORY_SOURCE_ID, PROCEDURAL_MEMORY_SOURCE_ID])
def test_private_memory_source_is_off_until_the_desktop_owner_enables_it(tmp_path, source_id):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    service, policy, _location, _knowledge, _preferences = _service(tmp_path)
    source = next(
        row for row in service.get_state("james")["sources"] if row["source_id"] == source_id
    )
    assert source["context_enabled"] is False
    assert policy.get(source_id, subject_user_id="james") is None
    request = {
        "command": "set_source_context",
        "source_id": source_id,
        "enabled": True,
    }
    _, denied = handle_context_policy_request(
        {**request, "user_id": "james"}, service=service, bound_user_id="cole"
    )
    assert denied != 0
    body, code = handle_context_policy_request(request, service=service, bound_user_id="james")
    assert code == 0 and body["source"]["context_enabled"] is True
    stored = policy.get(source_id, subject_user_id="james")
    assert stored is not None and stored.audience_scope is AudienceScope.PRIVATE
    assert stored.disclosure_policy is DisclosurePolicy.OWNER_ONLY
    assert policy.get(source_id, subject_user_id="cole") is None
    body, code = handle_context_policy_request(
        {**request, "enabled": False}, service=service, bound_user_id="james"
    )
    assert code == 0 and body["source"]["context_enabled"] is False
