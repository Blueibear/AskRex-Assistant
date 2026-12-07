from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from rex.ha.mutation_service import (
    HAMutation,
    HAMutationService,
    HAOutcome,
    HARisk,
    classify_ha_risk,
)


class FakeHAClient:
    def __init__(self, states: list[dict[str, Any] | None] | None = None) -> None:
        self.states = list(states or [])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.call_error: Exception | None = None
        self.state_error: Exception | None = None

    def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        self.calls.append((domain, service, data))
        if self.call_error:
            raise self.call_error

    def get_state(self, entity_id: str) -> dict[str, Any] | None:
        if self.state_error:
            raise self.state_error
        return self.states.pop(0) if self.states else None


def service(tmp_path: Path, client: FakeHAClient, **kwargs) -> HAMutationService:
    return HAMutationService(
        client,
        confirmation_secret=b"test-confirmation-secret",
        state_db=tmp_path / "ha.db",
        audit_path=tmp_path / "audit.jsonl",
        verification_interval_seconds=0,
        sleep=lambda _seconds: None,
        **kwargs,
    )


def mutation(
    *,
    user: str = "james",
    entity: str = "light.kitchen",
    domain: str = "light",
    action: str = "turn_on",
    parameters: dict[str, Any] | None = None,
    request_id: str = "request-1",
) -> HAMutation:
    return HAMutation(user, entity, domain, action, parameters or {}, request_id)


def test_risk_classification_is_fail_closed() -> None:
    assert classify_ha_risk("light", "turn_on") == HARisk.SAFE
    assert classify_ha_risk("lock", "unlock") == HARisk.SENSITIVE
    assert classify_ha_risk("alarm_control_panel", "alarm_disarm") == HARisk.SENSITIVE
    assert classify_ha_risk("cover", "open_cover") == HARisk.SENSITIVE
    assert classify_ha_risk("script", "turn_on") == HARisk.SENSITIVE
    assert classify_ha_risk("scene", "turn_on") == HARisk.SENSITIVE
    assert classify_ha_risk("unknown", "do_thing") == HARisk.PROHIBITED


def test_light_requires_observed_state_not_http_success(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "off", "attributes": {}}] * 4)
    result = service(tmp_path, client).execute(mutation())
    assert result.status == HAOutcome.ATTEMPTED_UNVERIFIED
    assert len(client.calls) == 1
    assert result.expected == {"state": "on", "attributes": {}}
    assert result.actual == {"state": "off", "attributes": {}}
    assert result.latency_ms >= 0


def test_light_verified_after_stale_state(tmp_path: Path) -> None:
    client = FakeHAClient(
        [
            {"state": "off", "attributes": {}},
            {"state": "on", "attributes": {"brightness": 128}},
        ]
    )
    command = mutation(parameters={"brightness_pct": 50})
    result = service(tmp_path, client).execute(command)
    assert result.status == HAOutcome.VERIFIED


def test_sensitive_confirmation_binds_user_action_and_expires(tmp_path: Path) -> None:
    now = [1000.0]
    client = FakeHAClient([{"state": "unlocked", "attributes": {}}])
    svc = service(tmp_path, client, now=lambda: now[0], confirmation_ttl_seconds=10)
    command = mutation(entity="lock.front", domain="lock", action="unlock")
    pending = svc.execute(command)
    assert pending.status == HAOutcome.CONFIRMATION_REQUIRED
    assert client.calls == []

    mismatched = svc.execute(
        replace(
            command,
            user_id="cole",
            request_id="request-cross-user",
            confirmation_token=pending.confirmation_token,
        )
    )
    assert mismatched.status == HAOutcome.DENIED
    now[0] = 1011.0
    expired = svc.execute(
        replace(
            command,
            request_id="request-expired",
            confirmation_token=pending.confirmation_token,
        )
    )
    assert expired.status == HAOutcome.DENIED
    assert "expired" in expired.detail.lower()


def test_confirmation_is_single_use_and_lock_state_is_verified(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "locked", "attributes": {}}])
    svc = service(tmp_path, client)
    first = mutation(entity="lock.front", domain="lock", action="lock")
    pending = svc.execute(first)
    confirmed = svc.execute(replace(first, confirmation_token=pending.confirmation_token))
    assert confirmed.status == HAOutcome.VERIFIED

    replay = svc.execute(
        replace(first, request_id="request-replay", confirmation_token=pending.confirmation_token)
    )
    assert replay.status == HAOutcome.DENIED
    assert "already been used" in replay.detail


def test_duplicate_request_returns_prior_result_without_second_write(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {}}])
    svc = service(tmp_path, client)
    command = mutation()
    first = svc.execute(command)
    replay = svc.execute(command)
    assert first.status == HAOutcome.VERIFIED
    assert replay.status == HAOutcome.VERIFIED
    assert (
        first.to_dict()["lifecycle"]["correlation"] == replay.to_dict()["lifecycle"]["correlation"]
    )
    assert first.to_dict()["lifecycle"]["correlation"]["action_id"] == command.request_id
    assert len(client.calls) == 1


def test_cross_user_request_id_is_denied(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {}}])
    svc = service(tmp_path, client)
    assert svc.execute(mutation()).status == HAOutcome.VERIFIED
    assert svc.execute(mutation(user="cole")).status == HAOutcome.DENIED


@pytest.mark.parametrize(
    "changed",
    [
        {"entity_id": "light.hall"},
        {"service": "turn_off"},
        {"parameters": {"brightness_pct": 10}},
        {"parameters": {"transition": 3}},
    ],
)
def test_request_replay_requires_exact_action(tmp_path: Path, changed: dict[str, Any]) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {"brightness": 128}}])
    command = mutation(parameters={"brightness_pct": 50})
    assert service(tmp_path, client).execute(command).status == HAOutcome.VERIFIED

    replay = service(tmp_path, client).execute(replace(command, **changed))

    assert replay.status == HAOutcome.DENIED
    assert replay.actual is None
    assert len(client.calls) == 1


def test_legacy_request_replay_withholds_unbound_evidence(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {}}])
    command = mutation()
    result = service(tmp_path, client).execute(command)
    assert result.status == HAOutcome.VERIFIED
    with sqlite3.connect(tmp_path / "ha.db") as connection:
        connection.execute(
            "UPDATE ha_requests SET result_json = ? WHERE request_id = ?",
            (json.dumps(result.to_dict()), command.request_id),
        )

    replay = service(tmp_path, client).execute(command)

    assert replay.status == HAOutcome.ATTEMPTED_UNVERIFIED
    assert replay.actual is None
    assert len(client.calls) == 1


def test_request_replay_requires_current_readback_authority(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {}}])
    command = mutation()
    svc = service(tmp_path, client)
    assert svc.execute(command).status == HAOutcome.VERIFIED

    def retired() -> None:
        raise PermissionError("Owner's grant retired")

    with pytest.raises(PermissionError, match="grant retired"):
        svc.execute(command, require_readback_authority=retired)
    assert service(tmp_path, client, authorized_users={"cole"}).execute(command).status == (
        HAOutcome.DENIED
    )
    assert len(client.calls) == 1


def test_inflight_request_is_not_dispatched_twice(tmp_path: Path) -> None:
    entered = Event()
    release = Event()

    class BlockingHAClient(FakeHAClient):
        def call_service(self, domain: str, action: str, data: dict[str, Any]) -> None:
            super().call_service(domain, action, data)
            entered.set()
            assert release.wait(5)

    client = BlockingHAClient([{"state": "on", "attributes": {}}])
    competing_client = FakeHAClient()
    command = mutation()
    first = service(tmp_path, client)
    competing = service(tmp_path, competing_client)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(first.execute, command)
        try:
            assert entered.wait(5)
            assert competing.execute(command).status == HAOutcome.ATTEMPTED_UNVERIFIED
            assert (
                competing.execute(replace(command, service="turn_off")).status == HAOutcome.DENIED
            )
            assert competing_client.calls == []
        finally:
            release.set()
        assert active.result(timeout=5).status == HAOutcome.VERIFIED
    assert competing.execute(command).status == HAOutcome.VERIFIED
    assert competing_client.calls == []


def test_request_reservation_releases_when_dispatch_authority_fails(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {}}])
    svc = service(tmp_path, client)
    command = mutation()

    def deny() -> None:
        raise PermissionError("Authority retired before dispatch")

    with pytest.raises(PermissionError, match="retired before dispatch"):
        svc.execute(command, require_dispatch_authority=deny)
    assert client.calls == []
    assert svc.execute(command).status == HAOutcome.VERIFIED


def test_reopened_service_withholds_an_unfinished_readback(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {}}])
    command = mutation()

    def deny_readback() -> None:
        raise PermissionError("Authority retired after dispatch")

    with pytest.raises(PermissionError, match="retired after dispatch"):
        service(tmp_path, client).execute(command, require_readback_authority=deny_readback)
    assert len(client.calls) == 1

    replay = service(tmp_path, client).execute(command)

    assert replay.status == HAOutcome.ATTEMPTED_UNVERIFIED
    assert replay.actual is None
    assert len(client.calls) == 1


def test_timeout_after_possible_write_is_unverified_not_failed(tmp_path: Path) -> None:
    client = FakeHAClient()
    client.call_error = TimeoutError("network timeout")
    result = service(tmp_path, client).execute(mutation())
    assert result.status == HAOutcome.ATTEMPTED_UNVERIFIED


def test_transport_failure_is_failed(tmp_path: Path) -> None:
    client = FakeHAClient()
    client.call_error = ConnectionError("offline")
    result = service(tmp_path, client).execute(mutation())
    assert result.status == HAOutcome.FAILED


def test_state_query_failure_after_write_is_unverified(tmp_path: Path) -> None:
    client = FakeHAClient()
    client.state_error = ConnectionError("state endpoint unavailable")
    result = service(tmp_path, client).execute(mutation())
    assert result.status == HAOutcome.ATTEMPTED_UNVERIFIED


def test_invalid_or_prohibited_commands_never_dispatch(tmp_path: Path) -> None:
    client = FakeHAClient()
    svc = service(tmp_path, client)
    mismatch = mutation(entity="lock.front", domain="light")
    prohibited = mutation(entity="automation.cleanup", domain="automation")
    assert svc.execute(mismatch).status == HAOutcome.DENIED
    assert svc.execute(prohibited).status == HAOutcome.DENIED
    assert client.calls == []


def test_audit_evidence_is_redacted(tmp_path: Path) -> None:
    client = FakeHAClient([{"state": "on", "attributes": {}}])
    svc = service(tmp_path, client)
    svc.execute(mutation(parameters={"secret_code": "do-not-log"}))  # pragma: allowlist secret
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "do-not-log" not in audit
    assert "confirmation" not in audit
    assert '"status": "verified"' in audit
