from __future__ import annotations

import json
from pathlib import Path

import pytest
from flask import g

from rex import file_transactions
from rex.context.location_policy import LocationGrantStore
from rex.context.source_policy import (
    DREAMING_SOURCE_ID,
    STRUCTURED_MEMORY_SOURCE_ID,
    AudienceScope,
    ContextSourcePolicyStore,
    ContextSourceType,
)
from rex.knowledge_base import KnowledgeBase
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens


def test_settings_summary_returns_only_the_paired_owners_preferences(client, monkeypatch, tmp_path):
    vectors = json.loads(Path(__file__).with_name("contract_vectors.json").read_text("utf-8"))
    contract = vectors["http"]["settings_summary"]
    owner = create_user("james", "pw-123456", admin=True)
    other = create_user("cole", "pw-123456")
    tokens = paired_login_tokens(client, "james", "pw-123456", scopes=[contract["required_scope"]])
    backend = _backend(tmp_path)
    backend.set_location_assist(owner_user_id=owner, enabled=True, actor_user_id=owner)
    backend.set_proactive_assistance(owner_user_id=owner, enabled=False, actor_user_id=owner)
    backend.set_proactive_assistance(owner_user_id=other, enabled=True, actor_user_id=other)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service", lambda: backend
    )

    headers = auth_header(tokens["access_token"])
    response = client.get(contract["path"], headers=headers, query_string={"user_id": other})

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Vary"] == "Authorization"
    assert response.get_json() == contract["response"]
    assert vectors["captured_responses"]["settings_summary"] == {
        "http_status": response.status_code,
        "body": response.get_json(),
    }
    assert client.put(contract["path"], headers=headers).status_code == 405


def test_settings_summary_requires_an_explicit_paired_read_grant(client, monkeypatch):
    create_user("james", "pw-123456")
    bootstrap = login_tokens(client, "james", "pw-123456")
    paired = paired_login_tokens(client, "james", "pw-123456", scopes=["settings.write"])

    def unexpected_read():
        raise AssertionError("An unauthorized request reached the preference store")

    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service", unexpected_read
    )
    assert client.get("/mobile/settings").status_code == 401
    for tokens in (bootstrap, paired):
        response = client.get("/mobile/settings", headers=auth_header(tokens["access_token"]))
        assert response.status_code == 403


def test_settings_summary_discards_read_when_session_is_revoked(client, monkeypatch, tmp_path):
    create_user("james", "pw-123456")
    backend = _backend(tmp_path)
    services = client.application.extensions["mobile_api_services"]

    def revoke_during_read():
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        return backend

    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service", revoke_during_read
    )
    for path in ("/mobile/settings/context", "/mobile/settings"):
        tokens = paired_login_tokens(client, "james", "pw-123456", scopes=["settings.read"])
        response = client.get(path, headers=auth_header(tokens["access_token"]))
        assert response.status_code == 401
        assert "proactive_assistance" not in response.get_json()


def _backend(tmp_path, *, commute_readers=None):
    from rex.context.privacy import ContextPrivacyPreferenceStore, ContextPrivacyService

    policy = ContextSourcePolicyStore(tmp_path / "policy")
    location = LocationGrantStore(tmp_path / "location", source_policy_store=policy)
    knowledge = KnowledgeBase(
        tmp_path / "docs.json",
        tmp_path / "index.json",
        source_policy_store=policy,
    )
    preferences = ContextPrivacyPreferenceStore(tmp_path / "preferences")
    return ContextPrivacyService(
        source_policy_store=policy,
        location_grant_store=location,
        knowledge_base=knowledge,
        preference_store=preferences,
        commute_readers=commute_readers,
    )


def test_desktop_commute_consent_is_exact_private_and_revocable(tmp_path):
    from dataclasses import replace
    from datetime import UTC, datetime

    from bridge.rex_context_policy_bridge import handle_context_policy_request
    from rex.context.situational import (
        CurrentInfoReader,
        SituationalAssembler,
        SituationalFact,
        SituationalSnapshot,
    )

    reads = []
    now = datetime.now(UTC)

    def read(destination):
        reads.append(destination)
        return (SituationalFact("weather.delay_minutes", 12, "integration:weather", now),)

    reader = CurrentInfoReader("fixture-weather", read, "1" * 64)
    readers = {"weather": reader}
    reconfigured = {"weather": replace(reader, configuration_digest="2" * 64)}
    source_id = reader.destination_consent_id("weather")
    backend = _backend(tmp_path, commute_readers=readers)
    store = backend.source_policy_store
    store.register_source(
        source_id,
        ContextSourceType.LOCATION,
        owner_user_id="bob",
        audience_scope=AudienceScope.HOUSEHOLD,
        context_enabled=True,
    )
    for kind in ("calendar", "weather"):
        store.register_source(
            f"integration:{kind}",
            ContextSourceType.INTEGRATION,
            owner_user_id="alice",
            context_enabled=True,
        )
    snapshot = SituationalSnapshot(
        "alice",
        now,
        (
            SituationalFact(
                "calendar.next.destination", "Synthetic stop", "integration:calendar", now
            ),
        ),
    )

    def request(command, *, owner="alice", service=backend, **payload):
        return handle_context_policy_request(
            {"command": command, **payload},
            service=service,
            bound_user_id=owner,
        )

    assembler = SituationalAssembler(source_policy_store=store, current_info_readers=readers)
    command = "set_commute_destination_consent"
    (row,) = request("get_state")[0]["commute_destination_consents"]
    assert row == {
        "source_id": source_id,
        "kind": "weather",
        "provider_id": "fixture-weather",
        "enabled": False,
    }
    assert "commute_destination_consents" not in backend.get_state("alice")
    assert source_id not in {item["source_id"] for item in backend.get_state("alice")["sources"]}
    assert request(command, source_id=source_id, enabled="true")[1] == 1
    assert request(command, source_id=source_id, enabled=True, user_id="bob")[1] == 1
    assert request("set_source_context", source_id=source_id, enabled=True)[1] == 1
    assert assembler.enrich_current_info(snapshot, required=("weather",)) == snapshot
    assert reads == []

    assert request(command, source_id=source_id, enabled=True) == (
        {"ok": True, "commute_destination_consent": True},
        0,
    )
    assert request("get_state")[0]["commute_destination_consents"][0]["enabled"] is True
    assert (
        request("get_state", owner="bob")[0]["commute_destination_consents"][0]["enabled"] is False
    )
    assert request(command, source_id=source_id, enabled=True, service=_backend(tmp_path))[1] == 1
    changed = _backend(tmp_path, commute_readers=reconfigured)
    assert request(command, source_id=source_id, enabled=True, service=changed)[1] == 1
    changed_assembler = SituationalAssembler(
        source_policy_store=store, current_info_readers=reconfigured
    )
    assert changed_assembler.enrich_current_info(snapshot, required=("weather",)) == snapshot
    assert reads == []

    enriched = assembler.enrich_current_info(snapshot, required=("weather",))
    assert enriched.value("weather.delay_minutes") == 12
    assert reads == ["Synthetic stop"]
    assert request(command, source_id=source_id, enabled=False) == (
        {"ok": True, "commute_destination_consent": False},
        0,
    )
    assert not assembler.current_info_consents_are_current(enriched)
    assert assembler.enrich_current_info(snapshot, required=("weather",)) == snapshot
    assert reads == ["Synthetic stop"]


def test_desktop_dreaming_consent_is_private_and_revocable(tmp_path):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    backend = _backend(tmp_path)
    store = backend.source_policy_store
    store.register_source(
        DREAMING_SOURCE_ID,
        ContextSourceType.MEMORY,
        owner_user_id="bob",
        audience_scope=AudienceScope.HOUSEHOLD,
        context_enabled=True,
    )

    def request(command, owner="alice", **payload):
        return handle_context_policy_request(
            {"command": command, **payload}, service=backend, bound_user_id=owner
        )

    state, code = request("get_state")
    assert code == 0
    assert state["dreaming_consent"] is False
    assert all(source["source_id"] != DREAMING_SOURCE_ID for source in state["sources"])
    assert request("set_dreaming_consent", enabled=True, user_id="bob")[1] == 1
    assert request("set_dreaming_consent", enabled="true")[1] == 1
    assert request("set_dreaming_consent", enabled=True) == (
        {"ok": True, "dreaming_consent": True},
        0,
    )
    allowed = store.get(DREAMING_SOURCE_ID, subject_user_id="alice")
    assert allowed is not None and allowed.owner_user_id == "alice"
    assert allowed.audience_scope is AudienceScope.PRIVATE
    assert request("get_state", owner="bob")[0]["dreaming_consent"] is False
    assert request("set_dreaming_consent", enabled=False) == (
        {"ok": True, "dreaming_consent": False},
        0,
    )
    assert request("set_source_context", source_id=DREAMING_SOURCE_ID, enabled=True)[1] == 1
    assert request("get_state")[0]["dreaming_consent"] is False
    request("set_dreaming_consent", enabled=True)
    renewed = store.get(DREAMING_SOURCE_ID, subject_user_id="alice")
    assert renewed is not None and renewed.policy_revision > allowed.policy_revision


def test_desktop_dreaming_consent_is_bound_through_partition_replace(tmp_path, monkeypatch):
    from bridge.rex_context_policy_bridge import handle_context_policy_request
    from rex.context import source_policy

    backend = _backend(tmp_path)
    snapshot = ("alice", "current")
    monkeypatch.setattr(
        "bridge.rex_context_policy_bridge.get_desktop_owner_snapshot", lambda: snapshot
    )
    request = {
        "command": "set_dreaming_consent",
        "user": "alice",
        "data_scope": "private",
        "enabled": True,
    }
    for epoch in (None, "stale"):
        assert (
            handle_context_policy_request({**request, "selection_epoch": epoch}, service=backend)[1]
            == 1
        )
    assert not backend.get_dreaming_consent("alice")

    real_write = source_policy.atomic_write_text

    def retire_after_staging(path, text, *, before_replace):
        def retire():
            nonlocal snapshot
            snapshot = ("alice", "new-visit")
            before_replace()

        real_write(path, text, before_replace=retire)

    with monkeypatch.context() as patch:
        patch.setattr(source_policy, "atomic_write_text", retire_after_staging)
        assert (
            handle_context_policy_request(
                {**request, "selection_epoch": "current"}, service=backend
            )[1]
            == 1
        )
    assert not backend.get_dreaming_consent("alice")
    assert handle_context_policy_request(
        {**request, "selection_epoch": "new-visit"}, service=backend
    ) == ({"ok": True, "dreaming_consent": True}, 0)
    assert not backend.get_dreaming_consent("bob")


def test_desktop_dreaming_reset_stops_if_selection_retires_during_consent_read(
    tmp_path, monkeypatch
):
    from bridge.rex_context_policy_bridge import handle_context_policy_request
    from rex.memory import LongTermMemory

    monkeypatch.setattr("rex.memory._DATA_DIR", tmp_path / "memory")
    backend = _backend(tmp_path)
    owner = LongTermMemory(user_id="alice")
    owner.add_entry("facts", {"fixture": "owner"})
    checkpoint = owner.storage_path.with_name("dreaming_checkpoint.json")
    checkpoint.write_bytes(b"saved-progress")
    original = owner.storage_path.read_bytes()
    snapshot = ("alice", "current")
    monkeypatch.setattr(
        "bridge.rex_context_policy_bridge.get_desktop_owner_snapshot", lambda: snapshot
    )
    read_consent = backend.source_policy_store.get_dreaming_consent

    def retire_after_read(user_id):
        nonlocal snapshot
        consent = read_consent(user_id)
        snapshot = ("bob", "new-visit")
        return consent

    request = {
        "command": "reset_dreaming_checkpoint",
        "user": "alice",
        "data_scope": "private",
        "selection_epoch": "current",
    }
    with monkeypatch.context() as patch:
        patch.setattr(backend.source_policy_store, "get_dreaming_consent", retire_after_read)
        assert handle_context_policy_request(request, service=backend)[1] == 1
    assert checkpoint.read_bytes() == b"saved-progress"
    snapshot = ("alice", "current")
    assert handle_context_policy_request(request, service=backend) == ({"ok": True}, 0)
    assert not checkpoint.exists()
    assert owner.storage_path.read_bytes() == original


def test_desktop_dreaming_reset_uses_the_authenticated_owner(tmp_path, monkeypatch):
    from bridge.rex_context_policy_bridge import handle_context_policy_request
    from rex.memory import LongTermMemory

    monkeypatch.setattr("rex.memory._DATA_DIR", tmp_path / "memory")
    backend = _backend(tmp_path)
    owner = LongTermMemory(user_id="alice")
    owner.add_entry("facts", {"fixture": "owner"})
    original = owner.storage_path.read_bytes()
    checkpoint = owner.storage_path.with_name("dreaming_checkpoint.json")
    checkpoint.write_text("old-format checkpoint", encoding="utf-8")
    command = {"command": "reset_dreaming_checkpoint"}

    assert handle_context_policy_request(command, service=backend)[1] == 1
    wrong_owner = handle_context_policy_request(
        {**command, "user_id": "alice"}, service=backend, bound_user_id="bob"
    )
    assert wrong_owner[1] == 1
    assert checkpoint.is_file()
    assert handle_context_policy_request(command, service=backend, bound_user_id="alice") == (
        {"ok": True},
        0,
    )
    assert not checkpoint.exists()
    assert owner.storage_path.read_bytes() == original


def test_mobile_owner_can_toggle_location_assistance(client, monkeypatch, tmp_path):
    user_id = create_user("james", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read", "settings.write"],
    )
    backend = _backend(tmp_path)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service",
        lambda: backend,
    )

    response = client.put(
        "/mobile/settings/context/location",
        headers=auth_header(tokens["access_token"]),
        json={"location_assist": True},
    )

    assert response.status_code == 200, response.get_json()
    assert response.get_json()["location"]["location_assist"] is True
    assert backend.location_grant_store.get(user_id).location_assist is True


def test_mobile_admin_cannot_change_another_users_location_assist(client, monkeypatch, tmp_path):
    create_user("james", "pw-123456", admin=True)
    cole_id = create_user("cole", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read", "settings.write"],
    )
    backend = _backend(tmp_path)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service",
        lambda: backend,
    )

    response = client.put(
        "/mobile/settings/context/location",
        headers=auth_header(tokens["access_token"]),
        json={"user_id": cole_id, "location_assist": True},
    )

    assert response.status_code == 403
    assert backend.location_grant_store.get(cole_id).location_assist is False


@pytest.mark.parametrize("setting", ["location", "location-share", "proactive"])
def test_mobile_context_change_cannot_commit_after_session_revocation(
    client, monkeypatch, tmp_path, setting
):
    user_id = create_user("user1", "pw-123456")
    recipient_id = create_user("user2", "pw-123456")
    tokens = paired_login_tokens(client, "user1", "pw-123456", scopes=["settings.write"])
    services = client.application.extensions["mobile_api_services"]
    backend = _backend(tmp_path)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service", lambda: backend
    )
    prior_grants = backend.location_grant_store.get(user_id)
    prior_preferences = backend.preference_store.get(user_id)
    original_fsync = file_transactions.os.fsync
    revoked = False

    def revoke_after_staging(fd):
        nonlocal revoked
        original_fsync(fd)
        principal = getattr(g, "mobile_principal", None)
        if principal is not None and not revoked:
            revoked = True
            services.session_store.revoke_session(principal.session_id, "logout")

    monkeypatch.setattr(file_transactions.os, "fsync", revoke_after_staging)
    payload = {
        "location": {"location_assist": True},
        "location-share": {"recipient_user_id": recipient_id, "enabled": True},
        "proactive": {"enabled": True},
    }[setting]
    response = client.put(
        f"/mobile/settings/context/{setting}",
        headers=auth_header(tokens["access_token"]),
        json=payload,
    )
    assert revoked
    assert response.status_code == 401
    assert backend.location_grant_store.get(user_id) == prior_grants
    assert backend.preference_store.get(user_id) == prior_preferences
    assert backend.source_policy_store.get(f"location:{user_id}", subject_user_id=user_id) is None
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("existing", [False, True])
def test_mobile_source_consent_cannot_commit_after_session_revocation(
    client, monkeypatch, tmp_path, existing
):
    user_id = create_user("user1", "pw-123456")
    tokens = paired_login_tokens(client, "user1", "pw-123456", scopes=["settings.write"])
    services = client.application.extensions["mobile_api_services"]
    backend = _backend(tmp_path)
    store = backend.source_policy_store
    source_id = "integration:calendar" if existing else STRUCTURED_MEMORY_SOURCE_ID
    if existing:
        store.register_source(source_id, ContextSourceType.INTEGRATION, owner_user_id=user_id)
    prior = store.get(source_id, subject_user_id=user_id)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service", lambda: backend
    )
    original_fsync = file_transactions.os.fsync
    revoked = False

    def revoke_after_staging(fd):
        nonlocal revoked
        original_fsync(fd)
        if not revoked:
            revoked = True
            services.session_store.revoke_session(g.mobile_principal.session_id, "logout")

    monkeypatch.setattr(file_transactions.os, "fsync", revoke_after_staging)
    response = client.put(
        "/mobile/settings/context/source",
        headers=auth_header(tokens["access_token"]),
        json={"source_id": source_id, "enabled": not existing},
    )
    assert revoked
    assert response.status_code == 401
    assert store.get(source_id, subject_user_id=user_id) == prior
    assert not list(tmp_path.rglob("*.tmp"))


def test_mobile_context_settings_read_and_proactive_write(client, monkeypatch, tmp_path):
    user_id = create_user("james", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read", "settings.write"],
    )
    backend = _backend(tmp_path)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service",
        lambda: backend,
    )

    updated = client.put(
        "/mobile/settings/context/proactive",
        headers=auth_header(tokens["access_token"]),
        json={"enabled": False},
    )
    loaded = client.get(
        "/mobile/settings/context",
        headers=auth_header(tokens["access_token"]),
    )

    assert updated.status_code == 200
    assert updated.get_json()["proactive_assistance"] is False
    assert loaded.status_code == 200
    assert loaded.get_json()["proactive_assistance"] is False
    assert "dreaming_consent" not in loaded.get_json()
    assert backend.preference_store.get(user_id).proactive_assistance is False


def test_mobile_can_update_owned_source_and_upload_policy(client, monkeypatch, tmp_path):
    from rex.context.situational import CurrentInfoReader

    user_id = create_user("james", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read", "settings.write"],
    )
    backend = _backend(tmp_path)
    backend.source_policy_store.register_source(
        "integration:calendar",
        ContextSourceType.INTEGRATION,
        owner_user_id=user_id,
    )
    reader = CurrentInfoReader("sample", lambda _destination: (), "a" * 64)
    commute_id = reader.destination_consent_id("weather")
    consent = backend.source_policy_store.register_source(
        commute_id,
        ContextSourceType.LOCATION,
        owner_user_id=user_id,
    )
    doc = backend.knowledge_base.ingest_text(
        "private notes",
        "Trip",
        owner_user_id=user_id,
        audience_scope="private",
        context_enabled=False,
    )
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service",
        lambda: backend,
    )

    source_response = client.put(
        "/mobile/settings/context/source",
        headers=auth_header(tokens["access_token"]),
        json={"source_id": "integration:calendar", "enabled": False},
    )
    dreaming_response = client.put(
        "/mobile/settings/context/source",
        headers=auth_header(tokens["access_token"]),
        json={"source_id": DREAMING_SOURCE_ID, "enabled": True},
    )
    commute_response = client.put(
        "/mobile/settings/context/source",
        headers=auth_header(tokens["access_token"]),
        json={"source_id": commute_id, "enabled": True},
    )
    context_response = client.get(
        "/mobile/settings/context", headers=auth_header(tokens["access_token"])
    )
    upload_response = client.put(
        "/mobile/settings/context/upload",
        headers=auth_header(tokens["access_token"]),
        json={
            "doc_id": doc.doc_id,
            "audience_scope": "household",
            "context_enabled": True,
        },
    )

    assert source_response.status_code == 200
    assert source_response.get_json()["source"]["context_enabled"] is False
    assert dreaming_response.status_code == 403
    assert commute_response.status_code == 403
    assert context_response.status_code == 200
    assert commute_id not in [source["source_id"] for source in context_response.json["sources"]]
    assert backend.source_policy_store.get(commute_id, subject_user_id=user_id) == consent
    assert upload_response.status_code == 200
    assert upload_response.get_json()["upload"]["audience_scope"] == "household"
    saved = backend.knowledge_base.get_document_for_user(
        doc.doc_id,
        requester_user_id=user_id,
    )
    assert saved is not None and saved.context_enabled is True


@pytest.mark.parametrize("initial_audience", ["private", "household"])
@pytest.mark.parametrize("failure", ["retired", "document", "source"])
def test_upload_policy_aborts_without_changing_either_audience(
    client, monkeypatch, tmp_path, initial_audience, failure
):
    owner = create_user("user1", "pw-123456")
    other = create_user("user2", "pw-123456")
    tokens = paired_login_tokens(client, "user1", "pw-123456", scopes=["settings.write"])
    services = client.application.extensions["mobile_api_services"]
    backend = _backend(tmp_path)
    kb = backend.knowledge_base
    source_store = backend.source_policy_store
    initially_shared = initial_audience == "household"
    doc = kb.ingest_text(
        "synthetic upload",
        "Fixture",
        owner_user_id=owner,
        audience_scope=initial_audience,
        context_enabled=initially_shared,
    )
    revisions = (source_store.revision_for_user(owner), source_store.revision_for_user(other))
    original_source = source_store.get(doc.source_id, subject_user_id=owner)
    prior_bytes = kb.docs_path.read_bytes()
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service", lambda: backend
    )
    injected = False
    if failure == "retired":
        sync = file_transactions.os.fsync

        def retire_during_staging(fd):
            nonlocal injected
            sync(fd)
            if not injected:
                injected = True
                services.session_store.revoke_session(g.mobile_principal.session_id, "logout")

        monkeypatch.setattr(file_transactions.os, "fsync", retire_during_staging)
    else:
        replace = file_transactions.os.replace
        target = (
            kb.docs_path
            if failure == "document"
            else source_store._path(owner if initially_shared else None)
        )

        def fail_once(staged, destination):
            nonlocal injected
            if destination == target and not injected:
                injected = True
                raise OSError("synthetic storage failure")
            replace(staged, destination)

        monkeypatch.setattr(file_transactions.os, "replace", fail_once)

    response = client.put(
        "/mobile/settings/context/upload",
        headers=auth_header(tokens["access_token"]),
        json={
            "doc_id": doc.doc_id,
            "audience_scope": "private" if initially_shared else "household",
            "context_enabled": not initially_shared,
        },
    )
    assert injected
    assert response.status_code == (401 if failure == "retired" else 500)
    assert kb.docs_path.read_bytes() == prior_bytes
    assert (
        source_store.revision_for_user(owner),
        source_store.revision_for_user(other),
    ) == revisions
    assert source_store.get(doc.source_id, subject_user_id=owner) == original_source
    assert source_store.get(doc.source_id, subject_user_id=other) == (
        original_source if initially_shared else None
    )
    restarted = KnowledgeBase(kb.docs_path, kb.index_path, source_policy_store=source_store)
    for current in (kb, restarted):
        assert current.get_document_for_user(doc.doc_id, requester_user_id=owner) == doc
        assert current.get_document_for_user(doc.doc_id, requester_user_id=other) == (
            doc if initially_shared else None
        )


def test_desktop_upload_policy_requires_current_owner_at_save(tmp_path, monkeypatch):
    from bridge.rex_context_policy_bridge import handle_context_policy_request

    backend = _backend(tmp_path)
    doc = backend.knowledge_base.ingest_text(
        "synthetic upload",
        "Fixture",
        owner_user_id="user1",
        audience_scope="private",
        context_enabled=False,
    )
    selected = ("user1", "current")
    monkeypatch.setattr(
        "bridge.rex_context_policy_bridge.get_desktop_owner_snapshot", lambda: selected
    )
    sync = file_transactions.os.fsync

    def retire_during_staging(fd):
        nonlocal selected
        sync(fd)
        selected = ("user2", "next")

    monkeypatch.setattr(file_transactions.os, "fsync", retire_during_staging)
    _, code = handle_context_policy_request(
        {
            "command": "update_upload_policy",
            "data_scope": "private",
            "user": "user1",
            "selection_epoch": "current",
            "doc_id": doc.doc_id,
            "audience_scope": "household",
            "context_enabled": True,
        },
        service=backend,
    )
    assert code == 1
    assert (
        backend.knowledge_base.get_document_for_user(doc.doc_id, requester_user_id="user1") == doc
    )
    assert backend.source_policy_store.get(doc.source_id, subject_user_id="user2") is None


def test_upload_source_toggle_and_privacy_change_reach_warm_readers(tmp_path):
    backend = _backend(tmp_path)
    kb = backend.knowledge_base
    doc = kb.ingest_text(
        "synthetic upload",
        "Fixture",
        owner_user_id="user1",
        audience_scope="household",
        context_enabled=True,
    )
    warm = KnowledgeBase(
        kb.docs_path, kb.index_path, source_policy_store=backend.source_policy_store
    )
    assert warm.search_for_user("synthetic", requester_user_id="user2", context_only=True)
    updated = backend.set_source_context(
        owner_user_id="user1",
        source_id=doc.source_id,
        enabled=False,
        actor_user_id="user1",
    )
    assert updated["context_enabled"] is False
    assert not warm.search_for_user("synthetic", requester_user_id="user2", context_only=True)
    assert warm.get_document_for_user(doc.doc_id, requester_user_id="user2") is not None
    reopened = KnowledgeBase(
        kb.docs_path,
        kb.index_path,
        source_policy_store=backend.source_policy_store,
    )
    assert (
        reopened.get_document_for_user(doc.doc_id, requester_user_id="user1").context_enabled
        is False
    )

    backend.update_upload_policy(
        owner_user_id="user1",
        doc_id=doc.doc_id,
        audience_scope="private",
        context_enabled=False,
        actor_user_id="user1",
    )
    assert warm.get_document_for_user(doc.doc_id, requester_user_id="user2") is None
    assert warm.list_documents_for_user("user2") == []
    assert warm.search_for_user("synthetic", requester_user_id="user2", context_only=False) == []


def test_mobile_location_share_is_owner_controlled(client, monkeypatch, tmp_path):
    user_id = create_user("james", "pw-123456")
    cole_id = create_user("cole", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read", "settings.write"],
    )
    backend = _backend(tmp_path)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service",
        lambda: backend,
    )

    response = client.put(
        "/mobile/settings/context/location-share",
        headers=auth_header(tokens["access_token"]),
        json={"recipient_user_id": cole_id, "enabled": True},
    )

    assert response.status_code == 200
    assert cole_id in response.get_json()["location"]["shared_with"]
    assert backend.location_grant_store.can_share(user_id, cole_id)


def test_mobile_privacy_mutations_require_settings_write(client, monkeypatch, tmp_path):
    create_user("james", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read"],
    )
    backend = _backend(tmp_path)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_context_privacy_service",
        lambda: backend,
    )

    response = client.put(
        "/mobile/settings/context/proactive",
        headers=auth_header(tokens["access_token"]),
        json={"enabled": False},
    )

    assert response.status_code == 403
