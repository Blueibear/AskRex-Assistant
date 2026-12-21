from __future__ import annotations

from types import SimpleNamespace

import pytest
from flask import g

from rex.credential_vault import generate_credential_ref
from rex.media.accounts import MediaAccountStore
from rex.media.models import AudioTarget, MediaCapability, TargetKind
from rex.media.registry import AudioTargetRegistry
from rex.output_routing.service import OutputRoutingService
from tests.mobile_api.conftest import auth_header, create_user, paired_login_tokens


def _backend(tmp_path, user_id: str, other_user_id: str | None = None):
    target = AudioTarget(
        id="ha:media_player.kitchen",
        native_id="media_player.kitchen",
        provider="ha",
        kind=TargetKind.SPEAKER,
        display_name="Kitchen",
        aliases=(),
        room="Kitchen",
        capabilities=frozenset({MediaCapability.PLAY}),
        online=True,
        health="healthy",
    )
    authorized = {user_id: {target.id}}
    if other_user_id is not None:
        authorized[other_user_id] = {target.id}
    registry = AudioTargetRegistry(
        (target,),
        authorized_target_ids=authorized,
    )
    routing = OutputRoutingService(registry, root=tmp_path / "routing")
    accounts = MediaAccountStore(tmp_path / "accounts")
    accounts.put(
        user_id,
        "apple_music",
        "main",
        generate_credential_ref(),
        "James Apple Music",
    )
    return registry, routing, accounts


def test_mobile_output_policy_is_user_bound_and_shared_with_backend(
    client, monkeypatch, tmp_path
) -> None:
    user_id = create_user("james", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read", "settings.write"],
    )
    backend = _backend(tmp_path, user_id)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_routing_backend",
        lambda: backend,
    )

    response = client.put(
        "/mobile/settings/output-routing",
        headers=auth_header(tokens["access_token"]),
        json={"media_target_id": "ha:media_player.kitchen"},
    )
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["policy"]["media_target_id"] == "ha:media_player.kitchen"
    assert backend[1].get_policy(user_id).media_target_id == "ha:media_player.kitchen"

    loaded = client.get(
        "/mobile/settings/output-routing",
        headers=auth_header(tokens["access_token"]),
    )
    assert loaded.status_code == 200
    assert loaded.get_json()["policy"]["media_target_id"] == "ha:media_player.kitchen"


def test_mobile_cannot_write_another_users_routing_policy(client, monkeypatch, tmp_path) -> None:
    user_id = create_user("james", "pw-123456")
    other_user_id = create_user("cole", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read", "settings.write"],
    )
    backend = _backend(tmp_path, user_id, other_user_id)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_routing_backend",
        lambda: backend,
    )

    response = client.put(
        "/mobile/settings/output-routing",
        headers=auth_header(tokens["access_token"]),
        json={"user_id": other_user_id, "media_target_id": "ha:media_player.kitchen"},
    )
    assert response.status_code == 403
    assert backend[1].get_policy(user_id).media_target_id is None
    assert backend[1].get_policy(other_user_id).media_target_id is None


def test_mobile_settings_write_scope_is_required(client, monkeypatch, tmp_path) -> None:
    user_id = create_user("james", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read"],
    )
    backend = _backend(tmp_path, user_id)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_routing_backend",
        lambda: backend,
    )

    response = client.put(
        "/mobile/settings/output-routing",
        headers=auth_header(tokens["access_token"]),
        json={"media_target_id": "ha:media_player.kitchen"},
    )
    assert response.status_code == 403


def test_mobile_media_accounts_expose_safe_metadata_only(client, monkeypatch, tmp_path) -> None:
    user_id = create_user("james", "pw-123456")
    tokens = paired_login_tokens(
        client,
        "james",
        "pw-123456",
        scopes=["settings.read"],
    )
    backend = _backend(tmp_path, user_id)
    monkeypatch.setattr(
        "rex.mobile_api.routes.settings._build_routing_backend",
        lambda: backend,
    )

    response = client.get(
        "/mobile/settings/output-routing/accounts",
        headers=auth_header(tokens["access_token"]),
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["accounts"] == [
        {
            "provider": "apple_music",
            "account_id": "main",
            "display_name": "James Apple Music",
        }
    ]
    assert "credential" not in repr(body).lower()


@pytest.mark.parametrize("listing", ["targets", "accounts"])
def test_mobile_routing_listing_discards_results_after_session_revocation(
    client, monkeypatch, tmp_path, listing
) -> None:
    user_id = create_user("user1", "pw-123456")
    tokens = paired_login_tokens(client, "user1", "pw-123456", scopes=["settings.read"])
    backend = _backend(tmp_path, user_id)
    services = client.application.extensions["mobile_api_services"]
    monkeypatch.setattr("rex.mobile_api.routes.settings._build_routing_backend", lambda: backend)
    request = f"/mobile/settings/output-routing/{listing}"
    headers = auth_header(tokens["access_token"])
    current = client.get(request, headers=headers)
    assert current.status_code == 200
    assert len(current.get_json()[listing]) == 1

    from rex.mobile_api.routes import settings

    handle = settings.handle_output_routing_request

    def revoke_after_read(*args, **kwargs):
        body, code = handle(*args, **kwargs)
        assert code == 0 and len(body[listing]) == 1
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        return body, code

    monkeypatch.setattr(settings, "handle_output_routing_request", revoke_after_read)
    response = client.get(request, headers=headers)
    assert response.status_code == 401
    assert listing not in response.get_json()


@pytest.mark.parametrize("retire_at", ["policy_read", "target_resolution", "file_sync"])
def test_mobile_output_patch_cannot_commit_after_session_revocation(
    client, monkeypatch, tmp_path, retire_at
) -> None:
    from rex import file_transactions

    user_id = create_user("user1", "pw-123456")
    tokens = paired_login_tokens(client, "user1", "pw-123456", scopes=["settings.write"])
    backend = _backend(tmp_path, user_id)
    registry, routing, _ = backend
    monkeypatch.setattr("rex.mobile_api.routes.settings._build_routing_backend", lambda: backend)
    services = client.application.extensions["mobile_api_services"]
    load = routing.get_policy
    owner, name = {
        "policy_read": (routing, "get_policy"),
        "target_resolution": (registry, "resolve"),
        "file_sync": (file_transactions.os, "fsync"),
    }[retire_at]
    original = getattr(owner, name)
    revoked = False

    def revoke_after_lookup(*args, **kwargs):
        nonlocal revoked
        result = original(*args, **kwargs)
        principal = getattr(g, "mobile_principal", None)
        if principal is not None and not revoked:
            revoked = True
            services.session_store.revoke_session(principal.session_id, "logout")
        return result

    monkeypatch.setattr(owner, name, revoke_after_lookup)
    response = client.put(
        "/mobile/settings/output-routing",
        headers=auth_header(tokens["access_token"]),
        json={"media_target_id": "ha:media_player.kitchen"},
    )
    assert revoked
    assert response.status_code == 401
    assert load(user_id).media_target_id is None
    assert not list((tmp_path / "routing").rglob("*.tmp"))


@pytest.mark.parametrize("retire_at", [None, "target_resolution", "client_setup", "played"])
def test_mobile_test_playback_uses_current_session_at_dispatch_and_delivery(
    client, monkeypatch, tmp_path, retire_at
) -> None:
    user_id = create_user("user1", "pw-123456")
    tokens = paired_login_tokens(client, "user1", "pw-123456", scopes=["settings.write"])
    backend = _backend(tmp_path, user_id)
    monkeypatch.setattr("rex.mobile_api.routes.settings._build_routing_backend", lambda: backend)
    services = client.application.extensions["mobile_api_services"]
    registry = backend[0]
    original_resolve = registry.resolve
    events = []

    def revoke():
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")

    def resolve(*args, **kwargs):
        result = original_resolve(*args, **kwargs)
        if retire_at == "target_resolution":
            revoke()
        return result

    def speak(message, *, entity_id):
        events.append((message, entity_id))
        if retire_at == "played":
            revoke()
        return SimpleNamespace(ok=True)

    def build_client():
        events.append("client_setup")
        if retire_at == "client_setup":
            revoke()
        return SimpleNamespace(speak=speak)

    monkeypatch.setattr(registry, "resolve", resolve)
    monkeypatch.setattr("rex.ha_tts.client.build_ha_tts_client", build_client)
    response = client.post(
        "/mobile/settings/output-routing/test",
        headers=auth_header(tokens["access_token"]),
        json={"target_id": "ha:media_player.kitchen"},
    )
    played = ("Rex audio routing test.", "media_player.kitchen")
    if retire_at is None:
        assert response.status_code == 200
        assert response.get_json() == {"ok": True, "target_id": "ha:media_player.kitchen"}
        assert events == ["client_setup", played]
    else:
        assert response.status_code == 401
        assert "target_id" not in response.get_json()
        assert (
            events
            == {
                "target_resolution": [],
                "client_setup": ["client_setup"],
                "played": ["client_setup", played],
            }[retire_at]
        )
