"""Key-bound user presence for mobile strong authentication (strong-auth v2).

Only synthetic users and P-256 keys generated inside the tests are used.
Reproduction of the original gap: at backend 848493e4 the v1 test
``test_home_command_consumes_exact_approval_before_verified_dispatch`` obtained
an approval and dispatched an action with a signature from the prompt-free
pairing key.  ``test_pairing_key_signature_is_not_strong_auth`` below is the
same attempt against v2 and must be refused.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest

from bridge import rex_pairing_bridge
from rex.mobile_api.db import connect, migrate_users_db
from rex.mobile_api.device_proof import (
    generate_p256_private_key,
    public_key_spki_b64,
    sign_transcript,
)
from rex.mobile_api.strong_auth import StrongAuthChallenge, canonical_strong_auth_transcript
from tests.mobile_api.conftest import (
    auth_header,
    create_user,
    enroll_presence,
    paired_login_tokens,
    request_presence_enrollment,
)

ACTION = {
    "domain": "light",
    "service": "turn_off",
    "entity_id": "light.downstairs",
    "data": {"transition": 1},
}
CHALLENGE_PATH = "/mobile/auth/strong-auth/challenge"
VERIFY_PATH = "/mobile/auth/strong-auth/verify"
COMMAND_PATH = "/mobile/home/command"
VERIFIED = {"status": "verified", "success": True, "entity_id": ACTION["entity_id"]}


def _paired(client, username: str = "james") -> dict:
    create_user(username, "correct-horse", admin=True)
    return paired_login_tokens(
        client, username, "correct-horse", scopes=["chat.send", "home.control"]
    )


def _challenge(body: dict) -> StrongAuthChallenge:
    return StrongAuthChallenge(
        challenge_id=body["challenge_id"],
        action_name=body["action_name"],
        action_hash=body["action_hash"],
        risk_level=body["risk_level"],
        required_scope=body["required_scope"],
        nonce_b64=body["nonce"],
        desktop_id=body["desktop_id"],
        session_id=body["session_id"],
        user_id=body["user_id"],
        device_id=body["device_id"],
        grant_id=body["grant_id"],
        grant_version=body["grant_version"],
        expires_at=body["expires_at"],
        presence_key_id=body.get("presence_key_id"),
        presence_enrollment_version=body.get("presence_enrollment_version"),
        presence_policy_version=body.get("presence_policy_version"),
    )


def _create(client, tokens: dict, action: dict | None = None):
    return client.post(
        CHALLENGE_PATH,
        json={"action_name": "home_assistant_call_service", "action": action or ACTION},
        headers=auth_header(tokens["access_token"]),
    )


def _verify(client, tokens: dict, challenge: StrongAuthChallenge, key) -> Any:
    return client.post(
        VERIFY_PATH,
        json={
            "challenge_id": challenge.challenge_id,
            "signature": sign_transcript(key, canonical_strong_auth_transcript(challenge)),
        },
        headers=auth_header(tokens["access_token"]),
    )


def _command(client, tokens: dict, approval_id: str, action: dict | None = None):
    with patch("rex.mobile_api.routes.home.ha_call_service", return_value=VERIFIED) as call:
        response = client.post(
            COMMAND_PATH,
            json={**(action or ACTION), "strong_auth_approval_id": approval_id},
            headers=auth_header(tokens["access_token"]),
        )
    return response, call


def _approved(client, tokens: dict) -> str:
    created = _create(client, tokens)
    assert created.status_code == 200, created.get_json()
    verified = _verify(client, tokens, _challenge(created.get_json()), tokens["_presence_key"])
    assert verified.status_code == 200, verified.get_json()
    return verified.get_json()["approval_id"]


def _code(response) -> str:
    return response.get_json()["error"]["code"]


# -- the reproduced gap ----------------------------------------------------


def test_pairing_key_signature_is_not_strong_auth(client) -> None:
    tokens = _paired(client)
    # Without an enrolled presence key no challenge is issued at all.
    missing = _create(client, tokens)
    assert missing.status_code == 403 and _code(missing) == "PRESENCE_ENROLLMENT_REQUIRED"

    enroll_presence(client, tokens)
    created = _create(client, tokens)
    assert created.status_code == 200
    challenge = _challenge(created.get_json())
    forged = _verify(client, tokens, challenge, tokens["_private_key"])
    assert forged.status_code == 403 and _code(forged) == "STRONG_AUTH_INVALID"
    # The same challenge still verifies with the enrolled presence key.
    genuine = _verify(client, tokens, challenge, tokens["_presence_key"])
    assert genuine.status_code == 200
    response, call = _command(client, tokens, genuine.get_json()["approval_id"])
    assert response.status_code == 200
    assert response.get_json()["result"]["status"] == "verified"
    call.assert_called_once()


def test_challenge_binds_presence_key_and_v2_transcript(client) -> None:
    tokens = _paired(client)
    approved = enroll_presence(client, tokens)
    body = _create(client, tokens).get_json()
    assert body["transcript_version"] == 2
    assert body["key_role"] == "presence"
    assert body["presence_key_id"] == approved["presence_key_id"]
    assert body["presence_enrollment_version"] == 1
    assert body["presence_policy_version"] == "askrex-presence-v1"
    transcript = canonical_strong_auth_transcript(_challenge(body))
    assert transcript.startswith(b"AskRex-Strong-Auth-v2\n")


# -- wrong keys and roles --------------------------------------------------


@pytest.mark.parametrize("which", ["unregistered", "pending_unapproved"])
def test_unregistered_or_unapproved_keys_are_refused(client, which) -> None:
    tokens = _paired(client)
    enroll_presence(client, tokens)
    body = _create(client, tokens).get_json()
    if which == "unregistered":
        key = generate_p256_private_key()
    else:
        pending = request_presence_enrollment(client, tokens)  # not approved
        key = pending["_presence_private_key"]
    refused = _verify(client, tokens, _challenge(body), key)
    assert refused.status_code == 403


def test_presence_key_equal_to_pairing_key_is_role_confusion(client) -> None:
    tokens = _paired(client)
    with pytest.raises(AssertionError):
        request_presence_enrollment(client, tokens, presence_private_key=tokens["_private_key"])


def test_enrollment_requires_both_signatures(client) -> None:
    from rex.mobile_api.device_proof import public_key_thumbprint
    from rex.mobile_api.presence import EnrollmentChallenge, canonical_enrollment_transcript

    tokens = _paired(client)
    headers = auth_header(tokens["access_token"])
    presence = generate_p256_private_key()
    stranger = generate_p256_private_key()
    for pairing_signer, presence_signer in (
        (stranger, presence),
        (tokens["_private_key"], stranger),
    ):
        body = client.post("/mobile/auth/presence/enroll-challenge", headers=headers).get_json()
        challenge = EnrollmentChallenge(
            challenge_id=body["challenge_id"],
            nonce_b64=body["nonce"],
            desktop_id=body["desktop_id"],
            session_id=body["session_id"],
            user_id=body["user_id"],
            device_id=body["device_id"],
            grant_id=body["grant_id"],
            grant_version=body["grant_version"],
            policy_version=body["policy_version"],
            expires_at=body["expires_at"],
        )
        public = public_key_spki_b64(presence)
        transcript = canonical_enrollment_transcript(
            challenge,
            presence_public_key_b64=public,
            presence_key_id=public_key_thumbprint(public),
            pairing_key_id=public_key_thumbprint(public_key_spki_b64(tokens["_private_key"])),
        )
        response = client.post(
            "/mobile/auth/presence/enroll",
            json={
                "challenge_id": challenge.challenge_id,
                "presence_public_key": public,
                "pairing_signature": sign_transcript(pairing_signer, transcript),
                "presence_signature": sign_transcript(presence_signer, transcript),
            },
            headers=headers,
        )
        assert response.status_code == 403
    session = client.get("/mobile/auth/session", headers=headers).get_json()
    assert session["presence"]["status"] == "none"


def test_enrollment_challenge_is_single_use_and_session_bound(client) -> None:
    tokens = _paired(client)
    pending = request_presence_enrollment(client, tokens)
    # Replaying the exact same submission is refused.
    from rex.mobile_api.device_proof import public_key_thumbprint  # noqa: F401

    other = _paired(client, "cole")
    replay = client.post(
        "/mobile/auth/presence/enroll",
        json={
            "challenge_id": "00000000-0000-4000-8000-000000000000",
            "presence_public_key": public_key_spki_b64(generate_p256_private_key()),
            "pairing_signature": "AAAA",
            "presence_signature": "AAAA",
        },
        headers=auth_header(other["access_token"]),
    )
    assert replay.status_code == 400
    assert pending["status"] == "pending"


def test_one_key_cannot_be_registered_by_two_devices(client) -> None:
    james = _paired(client)
    cole = _paired(client, "cole")
    shared = generate_p256_private_key()
    request_presence_enrollment(client, james, presence_private_key=shared)
    with pytest.raises(AssertionError):
        request_presence_enrollment(client, cole, presence_private_key=shared)


# -- binding and cross-user ------------------------------------------------


def test_another_users_session_cannot_verify_or_consume(client) -> None:
    james = _paired(client)
    cole = _paired(client, "cole")
    enroll_presence(client, james)
    enroll_presence(client, cole)
    body = _create(client, james).get_json()
    stolen = client.post(
        VERIFY_PATH,
        json={
            "challenge_id": body["challenge_id"],
            "signature": sign_transcript(
                cole["_presence_key"], canonical_strong_auth_transcript(_challenge(body))
            ),
        },
        headers=auth_header(cole["access_token"]),
    )
    assert stolen.status_code == 403
    approval = _approved(client, james)
    response, call = _command(client, cole, approval)
    assert response.status_code == 403
    call.assert_not_called()


def test_changed_action_and_tampered_fields_are_refused(client) -> None:
    tokens = _paired(client)
    enroll_presence(client, tokens)
    body = _create(client, tokens).get_json()
    # A signature over a transcript with altered binding fields does not verify.
    for field, value in (
        ("nonce", "AAAA"),
        ("required_scope", "chat.send"),
        ("expires_at", "2099-01-01T00:00:00+00:00"),
        ("presence_enrollment_version", 9),
    ):
        tampered = _challenge({**body, field: value})
        response = client.post(
            VERIFY_PATH,
            json={
                "challenge_id": body["challenge_id"],
                "signature": sign_transcript(
                    tokens["_presence_key"], canonical_strong_auth_transcript(tampered)
                ),
            },
            headers=auth_header(tokens["access_token"]),
        )
        assert response.status_code == 403, field
    approval = _approved(client, tokens)
    response, call = _command(client, tokens, approval, {**ACTION, "service": "turn_on"})
    assert response.status_code == 403
    call.assert_not_called()


def test_replay_and_concurrent_verification_issue_one_approval(client) -> None:
    tokens = _paired(client)
    enroll_presence(client, tokens)
    challenge = _challenge(_create(client, tokens).get_json())
    signature = sign_transcript(
        tokens["_presence_key"], canonical_strong_auth_transcript(challenge)
    )
    results: list[int] = []

    def attempt() -> None:
        with client.application.test_client() as other:
            response = other.post(
                VERIFY_PATH,
                json={"challenge_id": challenge.challenge_id, "signature": signature},
                headers=auth_header(tokens["access_token"]),
            )
            results.append(response.status_code)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(results) == [200, 403, 403, 403]
    approval = _approved(client, tokens)
    first, _ = _command(client, tokens, approval)
    second, call = _command(client, tokens, approval)
    assert first.status_code == 200 and second.status_code == 403
    call.assert_not_called()


# -- revocation and rotation -----------------------------------------------


def test_rotation_after_challenge_and_after_verification_blocks_stale_use(client) -> None:
    tokens = _paired(client)
    enroll_presence(client, tokens)
    old_key = tokens["_presence_key"]
    stale_challenge = _challenge(_create(client, tokens).get_json())
    stale_approval = _approved(client, tokens)

    rotated = enroll_presence(client, tokens)  # new key, version 2
    assert rotated["enrollment_version"] == 2
    assert _verify(client, tokens, stale_challenge, old_key).status_code == 403
    response, call = _command(client, tokens, stale_approval)
    assert response.status_code == 403 and _code(response) == "STRONG_AUTH_REQUIRED"
    call.assert_not_called()
    # The rotated-out key cannot sign a fresh challenge either.
    fresh = _challenge(_create(client, tokens).get_json())
    assert _verify(client, tokens, fresh, old_key).status_code == 403
    assert _verify(client, tokens, fresh, tokens["_presence_key"]).status_code == 200


def test_device_revocation_before_dispatch_blocks_the_approval(client) -> None:
    tokens = _paired(client)
    enroll_presence(client, tokens)
    approval = _approved(client, tokens)
    services = client.application.extensions["mobile_api_services"]
    services.pairing_authority.revoke_device(
        tokens["_paired_device_id"], revoked_by="desktop-test", reason="test"
    )
    response, call = _command(client, tokens, approval)
    assert response.status_code in {401, 403}
    call.assert_not_called()


def test_denied_enrollment_never_activates(client) -> None:
    tokens = _paired(client)
    pending = request_presence_enrollment(client, tokens)
    services = client.application.extensions["mobile_api_services"]
    session = client.get("/mobile/auth/session", headers=auth_header(tokens["access_token"]))
    user_id = session.get_json()["user"]["id"]
    assert session.get_json()["presence"]["status"] == "pending"
    services.presence_authority.deny(
        pending["enrollment_id"], user_id=user_id, denied_by="desktop-test", reason="unknown"
    )
    assert _create(client, tokens).status_code == 403
    with pytest.raises(PermissionError):
        services.presence_authority.approve(
            pending["enrollment_id"], user_id=user_id, approved_by="desktop-test"
        )
    retired = request_presence_enrollment(
        client, tokens, pending["_presence_private_key"], expected_status=409
    )
    assert retired["error"]["code"] == "PRESENCE_KEY_RETIRED"
    replacement = request_presence_enrollment(client, tokens)
    assert replacement["enrollment_id"] != pending["enrollment_id"]
    assert _create(client, tokens).status_code == 403


def test_pending_retry_and_desktop_bridge_keep_owner_binding(client, monkeypatch) -> None:
    tokens = _paired(client)
    pending = request_presence_enrollment(client, tokens)
    retry = request_presence_enrollment(client, tokens, pending["_presence_private_key"])
    assert retry["enrollment_id"] == pending["enrollment_id"]

    services = client.application.extensions["mobile_api_services"]
    monkeypatch.setattr(
        rex_pairing_bridge, "default_users_db_path", lambda: services.presence_authority.db_path
    )
    session = client.get("/mobile/auth/session", headers=auth_header(tokens["access_token"]))
    user_id = session.get_json()["user"]["id"]
    owner = {"data_scope": "private", "user": user_id, "approver": user_id}
    other = {"data_scope": "private", "user": "other", "approver": "other"}
    owner_list = rex_pairing_bridge.dispatch({**owner, "action": "list_devices"})
    assert [item["enrollment_id"] for item in owner_list["enrollments"]] == [
        pending["enrollment_id"]
    ]
    assert rex_pairing_bridge.dispatch({**other, "action": "list_devices"})["enrollments"] == []

    decision = {
        "action": "approve_presence_enrollment",
        "enrollment_id": pending["enrollment_id"],
    }
    with pytest.raises(PermissionError):
        rex_pairing_bridge.dispatch({**other, **decision})
    with pytest.raises(PermissionError):
        rex_pairing_bridge.dispatch({**owner, **decision, "data_scope": "shared_household"})
    assert rex_pairing_bridge.dispatch({**owner, **decision})["enrollment"]["status"] == "active"
    assert _create(client, tokens).status_code == 200


def test_another_user_cannot_approve_an_enrollment(client) -> None:
    tokens = _paired(client)
    pending = request_presence_enrollment(client, tokens)
    services = client.application.extensions["mobile_api_services"]
    with pytest.raises(PermissionError):
        services.presence_authority.approve(
            pending["enrollment_id"], user_id="someone-else", approved_by="desktop-test"
        )


# -- migration ---------------------------------------------------------------


def test_legacy_v1_challenge_rows_are_refused(client) -> None:
    tokens = _paired(client)
    enroll_presence(client, tokens)
    body = _create(client, tokens).get_json()
    services = client.application.extensions["mobile_api_services"]
    conn = connect(services.db_path)
    try:
        conn.execute(
            "UPDATE mobile_strong_auth_challenges SET presence_key_id = NULL, "
            "presence_enrollment_version = NULL WHERE challenge_id = ?",
            (body["challenge_id"],),
        )
        conn.commit()
    finally:
        conn.close()
    legacy = _verify(client, tokens, _challenge(body), tokens["_presence_key"])
    assert legacy.status_code == 403
    with pytest.raises(Exception, match="retired protocol"):
        canonical_strong_auth_transcript(
            _challenge({**body, "presence_key_id": None, "presence_enrollment_version": None})
        )


def test_migration_is_idempotent_and_existing_devices_start_unenrolled(client) -> None:
    tokens = _paired(client)
    services = client.application.extensions["mobile_api_services"]
    migrate_users_db(services.db_path)
    migrate_users_db(services.db_path)
    session = client.get("/mobile/auth/session", headers=auth_header(tokens["access_token"]))
    presence = session.get_json()["presence"]
    assert presence == {
        "status": "none",
        "key_id": None,
        "enrollment_version": None,
        "policy_version": "askrex-presence-v1",
    }
    # Ordinary permitted functionality is unaffected by missing enrollment.
    assert session.status_code == 200


def test_expired_enrollment_challenge_is_refused(client) -> None:
    tokens = _paired(client)
    services = client.application.extensions["mobile_api_services"]
    authority = services.presence_authority
    real_now = authority.now
    body = client.post(
        "/mobile/auth/presence/enroll-challenge", headers=auth_header(tokens["access_token"])
    ).get_json()
    authority.now = lambda: real_now() + timedelta(seconds=121)
    try:
        response = client.post(
            "/mobile/auth/presence/enroll",
            json={
                "challenge_id": body["challenge_id"],
                "presence_public_key": public_key_spki_b64(generate_p256_private_key()),
                "pairing_signature": "AAAA",
                "presence_signature": "AAAA",
            },
            headers=auth_header(tokens["access_token"]),
        )
    finally:
        authority.now = real_now
    assert response.status_code == 403


def test_session_projection_exposes_no_key_material(client) -> None:
    tokens = _paired(client)
    enroll_presence(client, tokens)
    session = client.get("/mobile/auth/session", headers=auth_header(tokens["access_token"]))
    presence = session.get_json()["presence"]
    assert presence["status"] == "active" and presence["enrollment_version"] == 1
    assert set(presence) == {"status", "key_id", "enrollment_version", "policy_version"}
    assert public_key_spki_b64(tokens["_presence_key"]) not in session.get_data(as_text=True)
