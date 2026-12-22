"""Core-to-iPhone device capability requests: owner, device and grant bound, single result."""

import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from rex.mobile_api import device_capabilities
from rex.mobile_api.db import connect, migrate_users_db
from rex.mobile_api.device_capabilities import (
    DeviceBinding,
    DeviceCapabilityError,
    cancel_for_device,
    create_request,
    take_result,
)
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens

SCOPES = ["device.capabilities"]
LIST = "/mobile/device-capabilities/requests"
READING = {"samples": [{"x": 731.271, "y": 0.2, "z": 0.3}] * 2, "interval_ms": 100}


def _pair(client, name, scopes=SCOPES):
    user_id = create_user(name, "correct-horse")
    tokens = paired_login_tokens(client, name, "correct-horse", scopes=scopes)
    services = client.application.extensions["mobile_api_services"]
    conn = connect(services.db_path)
    try:
        row = conn.execute(
            """SELECT device_id, grant_id, desktop_id FROM mobile_device_grants
               WHERE user_id = ? AND revoked_at IS NULL ORDER BY version DESC LIMIT 1""",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    binding = DeviceBinding(user_id, row["device_id"], row["grant_id"], row["desktop_id"])
    return binding, auth_header(tokens["access_token"]), services


def _create(services, binding, **overrides):
    values = {
        "capability_id": "sensor.gyroscope",
        "skill_id": "skill.level",
        "purpose": "Check the phone is level",
        "access_mode": "once",
        "duration_seconds": 10,
        "parameters": {"sample_count": 2},
        "now": services.clock(),
    }
    values.update(overrides)
    return create_request(services.db_path, binding, **values)


def _result(client, headers, request_id, body):
    return client.post(f"{LIST}/{request_id}/result", headers=headers, json=body)


def test_agent_read_rechecks_pairing_after_post_commit_authorization(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from rex.runtime.cancellation import TurnCancellation

    db_path = tmp_path / "users.db"
    migrate_users_db(db_path)
    now = datetime(2026, 11, 30, tzinfo=UTC)
    timestamp = now.isoformat()
    binding = DeviceBinding("alice", "iphone", "grant", "desktop")
    with closing(connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO users (id, username, password, created) VALUES (?, ?, ?, ?)",
            (binding.user_id, "synthetic-alice", "unused", timestamp),
        )
        conn.execute(
            """INSERT INTO mobile_paired_devices
               (device_id, desktop_id, user_id, public_key_b64, key_thumbprint, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (binding.device_id, binding.desktop_id, binding.user_id, "unused", "unused", timestamp),
        )
        conn.execute(
            """INSERT INTO mobile_device_grants
               (grant_id, device_id, desktop_id, user_id, version, scopes_json, created_at, expires_at)
               VALUES (?, ?, ?, ?, 1, ?, ?, ?)""",
            (
                binding.grant_id,
                binding.device_id,
                binding.desktop_id,
                binding.user_id,
                json.dumps(SCOPES),
                timestamp,
                (now + timedelta(hours=1)).isoformat(),
            ),
        )

    invocation = SimpleNamespace(turn=SimpleNamespace(cancellation=TurnCancellation("synthetic")))
    consumed = False

    def authorize(target):
        assert target == binding
        if consumed:
            # Simulate the grant being revoked while the final agent policy check is in progress.
            with closing(connect(db_path)) as conn, conn:
                conn.execute(
                    "UPDATE mobile_device_grants SET revoked_at = ? WHERE grant_id = ?",
                    (timestamp, binding.grant_id),
                )
        return invocation

    def consume(*_args, **_kwargs):
        nonlocal consumed
        consumed = True
        return device_capabilities.DeviceCapabilityResult(
            "synthetic", "sensor.gyroscope", "ok", READING
        )

    monkeypatch.setattr(device_capabilities, "_authorized_agent", authorize)
    monkeypatch.setattr(device_capabilities, "_take_result", consume)
    result = device_capabilities.take_agent_result(db_path, binding, "synthetic", now=now)
    assert result is not None and (result.status, result.value) == ("cancelled", None)


def test_agent_read_uses_the_current_desktop_visit_and_exact_run_and_grant(
    client, tmp_path, monkeypatch
):
    import asyncio
    from dataclasses import replace

    from rex.agents.run import AgentRunStore
    from rex.agents.runtime import AgentRuntime
    from rex.agents.store import AgentDefinitionStore
    from rex.capabilities.registry import get_capability_registry
    from rex.mobile_api import device_capabilities
    from rex.mobile_api.device_capabilities import SCOPE, create_agent_request, take_agent_result
    from rex.runtime.turn_engine import TurnEngine
    from tests.test_agent_run import _context, _definition

    binding, headers, services = _pair(client, "alice")
    other, _, _ = _pair(client, "bob")
    # The fixture retains Flask context tokens across requests in the outer task.
    # The runtime pipeline uses a different asyncio context.
    phone = client.application.test_client()
    definition = _definition(
        owner_user_id=binding.user_id,
        capability_bindings=({"capability_id": SCOPE, "effect": "allow"},),
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=binding.user_id)
    runs = AgentRunStore(root=tmp_path)
    workspaces = {definition.workspace_scope}
    permissions = {SCOPE}
    visit = True
    request_id = ""
    pending_request_id = ""
    value = {"samples": [{"x": 1, "y": 2, "z": 3}], "interval_ms": 100}

    def context():
        return _context(binding.user_id, source="electron")

    def create(target=binding):
        return create_agent_request(
            services.db_path,
            target,
            capability_id="sensor.gyroscope",
            purpose="Check level",
            now=services.clock(),
        )

    def read(target=binding):
        return take_agent_result(services.db_path, target, request_id, now=services.clock())

    async def pipeline(_events, _definition, _authorize):
        nonlocal request_id, pending_request_id, visit
        if request_id:
            with pytest.raises(DeviceCapabilityError, match="Request not found"):
                read()
            return
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            create(other)

        check_binding = device_capabilities._active_binding

        def revoke_after_pairing_check(conn, target, now):
            check_binding(conn, target, now)
            permissions.clear()

        with monkeypatch.context() as scoped:
            scoped.setattr(device_capabilities, "_active_binding", revoke_after_pairing_check)
            with pytest.raises(DeviceCapabilityError, match="Request not found"):
                create()
        permissions.add(SCOPE)
        assert phone.get(LIST, headers=headers).get_json()["requests"] == []

        request_id = create()
        assert read() is None
        [item] = phone.get(LIST, headers=headers).get_json()["requests"]
        assert item["skill_id"] == definition.agent_id
        assert "requester_run_id" not in item
        assert (
            _result(phone, headers, request_id, {"status": "ok", "value": value}).status_code == 200
        )
        for mismatched in (other, replace(binding, grant_id="other-grant")):
            with pytest.raises(DeviceCapabilityError, match="Request not found"):
                read(mismatched)
        permissions.clear()
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            read()
        permissions.add(SCOPE)
        workspaces.clear()
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            read()
        workspaces.add(definition.workspace_scope)
        visit = False
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            read()
        visit = True
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            take_result(services.db_path, binding.user_id, request_id, now=services.clock())
        result = read()
        assert result is not None and (result.status, result.value) == ("ok", value)
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            read()
        # Leave an unread result and a pending prompt for run-scope retirement.
        request_id = create()
        assert (
            _result(phone, headers, request_id, {"status": "ok", "value": value}).status_code == 200
        )
        pending_request_id = create()

    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=get_capability_registry(),
        read_workspaces=lambda _owner: frozenset(workspaces),
        read_permissions=lambda _owner: frozenset(permissions),
        pipeline=pipeline,
    )

    async def no_visit(_events, _definition, _authorize):
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            create()

    untrusted = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=get_capability_registry(),
        read_workspaces=lambda _owner: frozenset(workspaces),
        read_permissions=lambda _owner: frozenset(permissions),
        pipeline=no_visit,
    )
    try:
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            create()
        asyncio.run(
            untrusted.invoke(
                definition.agent_id, context(), workspace_scope=definition.workspace_scope
            )
        )
        for _ in range(2):
            asyncio.run(
                runtime.invoke(
                    definition.agent_id,
                    context(),
                    workspace_scope=definition.workspace_scope,
                    is_current_desktop_visit=lambda: visit,
                )
            )
        assert phone.get(LIST, headers=headers).get_json()["requests"] == []
        assert (
            _result(
                phone, headers, pending_request_id, {"status": "ok", "value": value}
            ).status_code
            == 409
        )
        conn = connect(services.db_path)
        try:
            rows = conn.execute(
                """SELECT state, result_value FROM mobile_device_capability_requests
                   WHERE request_id IN (?, ?)""",
                (request_id, pending_request_id),
            ).fetchall()
            assert [tuple(row) for row in rows] == [("cancelled", None), ("cancelled", None)]
        finally:
            conn.close()
        with pytest.raises(DeviceCapabilityError, match="Request not found"):
            take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    finally:
        runs.close()


def test_a_request_is_delivered_once_to_its_device_and_its_value_is_read_once(client):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding)
    listed = client.get(LIST, headers=headers)
    assert listed.status_code == 200
    assert listed.headers["Cache-Control"] == "no-store"
    [item] = listed.get_json()["requests"]
    assert item["request_id"] == request_id
    assert item["purpose"] == "Check the phone is level"
    assert item["parameters"] == {"sample_count": 2}
    fixture = json.loads(
        Path(__file__).with_name("contract_vectors.json").read_text(encoding="utf-8")
    )
    contract = fixture["http"]["device_capabilities"]
    [example] = contract["list_response"]["requests"]
    assert contract["list_path"] == LIST
    assert contract["scope"] == SCOPES[0]
    assert item == {**example, "request_id": request_id, "expires_at": item["expires_at"]}
    assert take_result(services.db_path, binding.user_id, request_id, now=services.clock()) is None

    value = contract["result_request"]["value"]
    response = _result(client, headers, request_id, contract["result_request"])
    assert response.status_code == 200
    assert response.get_json() == {**contract["result_response"], "request_id": request_id}
    assert client.get(LIST, headers=headers).get_json() == {"requests": []}
    assert _result(client, headers, request_id, {"status": "denied"}).status_code == 409

    result = take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    assert (result.status, result.value) == ("ok", value)
    with pytest.raises(DeviceCapabilityError):
        take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    conn = connect(services.db_path)
    try:
        stored = conn.execute(
            "SELECT result_value FROM mobile_device_capability_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    finally:
        conn.close()
    assert stored["result_value"] is None


def test_other_users_cannot_see_answer_or_read_a_request(client):
    alice, alice_headers, services = _pair(client, "alice")
    bob, bob_headers, _ = _pair(client, "bob")
    request_id = _create(services, alice)
    assert client.get(LIST, headers=bob_headers).get_json() == {"requests": []}
    unknown = "dcr_" + "A" * 32
    assert _result(client, bob_headers, request_id, {"status": "ok", "value": 1}).status_code == 404
    assert _result(client, bob_headers, unknown, {"status": "ok", "value": 1}).status_code == 404
    with pytest.raises(DeviceCapabilityError):
        take_result(services.db_path, bob.user_id, request_id, now=services.clock())
    assert take_result(services.db_path, alice.user_id, request_id, now=services.clock()) is None


def test_the_scope_and_a_paired_device_are_required(client):
    binding, headers, services = _pair(client, "alice", scopes=["status.read"])
    assert client.get(LIST, headers=headers).status_code == 403
    with pytest.raises(DeviceCapabilityError) as missing_scope:
        _create(services, binding)
    assert missing_scope.value.code == "device_unavailable"
    create_user("carol", "correct-horse")
    bootstrap = login_tokens(client, "carol", "correct-horse")
    # A bootstrap session has no device grant; the gateway refuses it before the route runs.
    assert client.get(LIST, headers=auth_header(bootstrap["access_token"])).status_code in {
        401,
        403,
    }


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"capability_id": "sensor.ambient_light"}, "unknown_capability"),
        ({"access_mode": "background_feature"}, "unsupported_access_mode"),
        ({"duration_seconds": 61}, "invalid_duration"),
        ({"duration_seconds": True}, "invalid_duration"),
        ({"purpose": " "}, "invalid_purpose"),
        ({"purpose": "read\u202esecretly"}, "invalid_purpose"),
        ({"purpose": "x" * 201}, "invalid_purpose"),
        ({"skill_id": "bad id"}, "invalid_request"),
        ({"parameters": {"blob": "x" * 3000}}, "too_large"),
        ({"parameters": ["not", "an", "object"]}, "invalid_parameters"),
        ({"parameters": {"sample_count": True}}, "invalid_parameters"),
        ({"parameters": {"sample_count": 21}}, "invalid_parameters"),
        ({"parameters": {"interval_ms": 49}}, "invalid_parameters"),
        ({"parameters": {"extra": True}}, "invalid_parameters"),
        ({"ttl_seconds": 0}, "invalid_duration"),
    ],
)
def test_malformed_core_requests_are_refused(client, overrides, code):
    binding, headers, services = _pair(client, "alice")
    with pytest.raises(DeviceCapabilityError) as refused:
        _create(services, binding, **overrides)
    assert refused.value.code == code
    assert client.get(LIST, headers=headers).get_json() == {"requests": []}


@pytest.mark.parametrize(
    "body",
    [
        {"status": "granted"},
        {"status": []},
        {"status": {}},
        {"status": "ok"},
        {"status": "denied", "value": {"private": 1}},
        {"status": "denied", "value": None},
        {"status": "ok", "value": {"x": float("nan")}},
        {"status": "ok", "value": {**READING, "interval_ms": 101}},
        {"status": "ok", "value": {**READING, "samples": READING["samples"][:1]}},
        {"status": "ok", "value": {**READING, "samples": [{"x": True, "y": 0, "z": 0}] * 2}},
        {"status": "ok", "value": "x" * 20_000},
        {"value": 1},
        {"status": "ok", "value": 1, "extra": True},
        ["ok"],
    ],
)
def test_malformed_results_change_nothing(client, body):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding)
    raw = json.dumps(body, allow_nan=True)
    response = client.post(
        f"{LIST}/{request_id}/result",
        headers={**headers, "Content-Type": "application/json"},
        data=raw,
    )
    assert response.status_code in {400, 413}
    assert len(client.get(LIST, headers=headers).get_json()["requests"]) == 1


def test_expiry_withdraws_the_request_and_core_learns_it_expired(client, clock):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding, ttl_seconds=30)
    clock.current += timedelta(seconds=31)
    assert client.get(LIST, headers=headers).get_json() == {"requests": []}
    assert _result(client, headers, request_id, {"status": "ok", "value": 1}).status_code == 404
    result = take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    assert (result.status, result.value) == ("expired", None)


def test_expired_completed_reading_is_withheld(client, clock):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding, ttl_seconds=30)
    assert (
        _result(client, headers, request_id, {"status": "ok", "value": READING}).status_code == 200
    )
    clock.current += timedelta(seconds=31)
    result = take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    assert (result.status, result.value) == ("expired", None)


def test_waiting_to_take_a_reading_does_not_extend_its_deadline(tmp_path, clock, monkeypatch):
    db = tmp_path / "users.sqlite"
    migrate_users_db(db)
    binding = DeviceBinding("alice", "phone", "grant", "desktop")
    monkeypatch.setattr(device_capabilities, "_active_binding", lambda *_: None)
    request_id = create_request(
        db,
        binding,
        capability_id="sensor.gyroscope",
        skill_id="skill.level",
        purpose="Check whether the phone is level",
        parameters={"sample_count": 2},
        ttl_seconds=2,
        now=clock(),
    )
    device_capabilities.submit_result(
        db,
        binding,
        request_id,
        status="ok",
        value=READING,
        clock=clock,
    )
    original = device_capabilities._transaction

    def transaction(db_path):
        clock.current += timedelta(seconds=3)
        return original(db_path)

    monkeypatch.setattr(device_capabilities, "_transaction", transaction)
    monkeypatch.setattr(device_capabilities, "_now", lambda moment: moment or clock.current)
    result = take_result(db, binding.user_id, request_id)
    assert (result.status, result.value) == ("expired", None)


def test_grant_revocation_withholds_a_completed_reading(client):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding)
    assert (
        _result(client, headers, request_id, {"status": "ok", "value": READING}).status_code == 200
    )
    conn = connect(services.db_path)
    try:
        conn.execute(
            "UPDATE mobile_device_grants SET revoked_at = ? WHERE grant_id = ?",
            (services.clock().isoformat(), binding.grant_id),
        )
    finally:
        conn.close()
    result = take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    assert (result.status, result.value) == ("cancelled", None)


def test_pairing_revocation_clears_pending_and_unread_results_in_the_database(client):
    alice, alice_headers, services = _pair(client, "alice")
    bob, bob_headers, _ = _pair(client, "bob")
    pending = _create(services, alice)
    completed = _create(services, alice)
    other = _create(services, bob)
    assert (
        _result(client, alice_headers, completed, {"status": "ok", "value": READING}).status_code
        == 200
    )
    assert (
        _result(client, bob_headers, other, {"status": "ok", "value": READING}).status_code == 200
    )

    assert services.pairing_authority.revoke_device(alice.device_id, revoked_by=alice.user_id)
    conn = connect(services.db_path)
    try:
        rows = {
            row["request_id"]: (row["state"], row["result_status"], row["result_value"])
            for row in conn.execute(
                "SELECT request_id, state, result_status, result_value FROM mobile_device_capability_requests"
            )
        }
    finally:
        conn.close()
    assert rows[pending] == ("cancelled", None, None)
    assert rows[completed] == ("cancelled", None, None)
    assert rows[other][:2] == ("completed", "ok")
    assert json.loads(rows[other][2]) == READING
    assert client.get(LIST, headers=alice_headers).status_code in {401, 403}
    assert (
        take_result(services.db_path, alice.user_id, completed, now=services.clock()).status
        == "cancelled"
    )


def test_session_revoked_after_route_check_cannot_save_a_reading(client, monkeypatch):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding)
    original = device_capabilities._transaction

    def transaction(db_path):
        conn = connect(db_path)
        try:
            conn.execute(
                "UPDATE mobile_sessions SET revoked_at = ? WHERE user_id = ?",
                (services.clock().isoformat(), binding.user_id),
            )
        finally:
            conn.close()
        return original(db_path)

    monkeypatch.setattr(device_capabilities, "_transaction", transaction)
    assert (
        _result(client, headers, request_id, {"status": "ok", "value": READING}).status_code == 401
    )
    assert take_result(services.db_path, binding.user_id, request_id, now=services.clock()) is None


def test_waiting_to_list_does_not_show_an_expired_request(client, clock, monkeypatch):
    binding, headers, services = _pair(client, "alice")
    _create(services, binding, ttl_seconds=2)
    original = device_capabilities._transaction

    def transaction(db_path):
        clock.current += timedelta(seconds=3)
        return original(db_path)

    monkeypatch.setattr(device_capabilities, "_transaction", transaction)
    response = client.get(LIST, headers=headers)
    assert response.status_code == 200
    assert response.get_json() == {"requests": []}


def test_waiting_to_write_does_not_extend_the_request_deadline(client, clock, monkeypatch):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding, ttl_seconds=2)
    original = device_capabilities._transaction

    def transaction(db_path):
        clock.current += timedelta(seconds=3)
        return original(db_path)

    monkeypatch.setattr(device_capabilities, "_transaction", transaction)
    assert (
        _result(client, headers, request_id, {"status": "ok", "value": READING}).status_code == 404
    )
    result = take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    assert (result.status, result.value) == ("expired", None)


def test_revoked_or_replaced_grants_receive_nothing(client):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding)
    assert (
        cancel_for_device(
            services.db_path, binding.user_id, binding.device_id, now=services.clock()
        )
        == 1
    )
    assert client.get(LIST, headers=headers).get_json() == {"requests": []}
    result = take_result(services.db_path, binding.user_id, request_id, now=services.clock())
    assert result.status == "cancelled"

    conn = connect(services.db_path)
    try:
        conn.execute(
            "UPDATE mobile_device_grants SET revoked_at = ? WHERE grant_id = ?",
            (services.clock().isoformat(), binding.grant_id),
        )
    finally:
        conn.close()
    with pytest.raises(DeviceCapabilityError):
        _create(services, binding)
    assert client.get(LIST, headers=headers).status_code in {401, 403}


def test_pending_requests_per_device_are_bounded(client):
    binding, _headers, services = _pair(client, "alice")
    for index in range(8):
        _create(services, binding, skill_id=f"skill.n{index}")
    with pytest.raises(DeviceCapabilityError) as limited:
        _create(services, binding)
    assert limited.value.code == "too_many_pending"


def test_result_values_are_not_logged(client, caplog):
    binding, headers, services = _pair(client, "alice")
    request_id = _create(services, binding)
    caplog.set_level("DEBUG")
    assert (
        _result(client, headers, request_id, {"status": "ok", "value": READING}).status_code == 200
    )
    assert "731.271" not in caplog.text
    assert "Check the phone is level" not in caplog.text
