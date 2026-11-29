"""Synthetic coverage of the authenticated Command History projection."""

from datetime import UTC, datetime

from flask import g

from rex.audit import AuditLogger, LogEntry
from rex.mobile_api.routes.audit_history import record_home_outcome
from rex.runtime_paths import user_data_dir
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens

_ROUTE = "/mobile/audit-log"
_STAMP = datetime(2026, 11, 24, tzinfo=UTC)


def _owner(client, name, scopes=("audit.read",)):
    owner = create_user(name, "correct-horse")
    tokens = paired_login_tokens(client, name, "correct-horse", scopes=list(scopes))
    return owner, auth_header(tokens["access_token"])


def test_history_shows_only_safe_outcomes_and_binds_cursor_to_owner_and_filter(client):
    alice, headers = _owner(client, "alice")
    bob, bob_headers = _owner(client, "bob")
    assert client.get(_ROUTE, headers=headers).get_json()["entries"] == []
    assert not (user_data_dir(alice) / "logs").exists()
    for status in ("verified", "attempted_unverified", "denied"):
        record_home_outcome(alice, status, "high", _STAMP)
    record_home_outcome(bob, "failed", "critical", _STAMP)
    store = AuditLogger(log_dir=user_data_dir(alice) / "logs")
    store.log(
        LogEntry(
            action_id="a" * 32,
            tool="chatgpt_plan",
            tool_call_args={"body": "PRIVATE-ARGUMENT"},
            tool_result={"outcome": "verified", "risk": "critical"},
            error="PRIVATE-ERROR",
            policy_decision="allowed",
        )
    )
    response = client.get(_ROUTE, headers=headers, query_string={"limit": 2, "user_id": bob})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Vary"] == "Authorization"
    page = response.get_json()
    assert page["history_version"] == "2026-11-24.audit.1"
    assert len(page["entries"]) == 2
    cursor = page["next_cursor"]
    query = {"cursor": cursor, "limit": 2}
    last = client.get(_ROUTE, headers=headers, query_string=query).get_json()
    assert last["next_cursor"] is None
    rows = page["entries"] + last["entries"]
    assert len({row["id"] for row in rows}) == 3
    assert {row["outcome"] for row in rows} == {"verified", "attempted_unverified", "denied"}
    assert all(set(row) == {"id", "timestamp", "kind", "outcome", "risk"} for row in rows)
    assert all(row["risk"] == "high" for row in rows)
    assert b"PRIVATE" not in response.data
    assert client.get(_ROUTE, headers=bob_headers, query_string=query).status_code == 400
    assert (
        client.get(
            _ROUTE, headers=headers, query_string={**query, "outcome": "verified"}
        ).status_code
        == 400
    )
    filtered = client.get(_ROUTE, headers=headers, query_string={"outcome": "verified"})
    assert [row["outcome"] for row in filtered.get_json()["entries"]] == ["verified"]


def test_history_requires_current_explicit_grant_and_rechecks_before_delivery(
    client, services, monkeypatch
):
    _, narrow = _owner(client, "alice", ("home.read",))
    bootstrap = login_tokens(client, "alice", "correct-horse")
    assert client.get(_ROUTE, headers=narrow).status_code == 403
    assert client.get(_ROUTE, headers=auth_header(bootstrap["access_token"])).status_code == 403
    assert client.get(_ROUTE).status_code == 401

    owner, headers = _owner(client, "bob")
    record_home_outcome(owner, "verified", "low", _STAMP)
    for invalid in ({"limit": 21}, {"outcome": "success"}, {"cursor": "x" * 257}):
        assert client.get(_ROUTE, headers=headers, query_string=invalid).status_code == 400
    original = AuditLogger.iter_entries

    def read_then_revoke(self, **kwargs):
        yield from original(self, **kwargs)
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")

    monkeypatch.setattr(AuditLogger, "iter_entries", read_then_revoke)
    response = client.get(_ROUTE, headers=headers)
    assert response.status_code == 401
    assert "entries" not in response.get_json()


def test_unreadable_store_returns_retryable_failure(client):
    owner, headers = _owner(client, "alice")
    (user_data_dir(owner) / "logs" / "audit.log").mkdir(parents=True)
    response = client.get(_ROUTE, headers=headers)
    assert response.status_code == 503
    assert response.get_json()["error"]["code"] == "BACKEND_UNAVAILABLE"


def test_history_rechecks_session_after_an_unreadable_page(client, services, monkeypatch):
    owner, headers = _owner(client, "alice")
    record_home_outcome(owner, "verified", "low", _STAMP)
    record_home_outcome(owner, "failed", "low", _STAMP)
    first = client.get(_ROUTE, headers=headers, query_string={"limit": 1}).get_json()
    assert first["next_cursor"]

    def revoke_then_fail(self, **kwargs):
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        raise OSError("synthetic audit read failure")

    monkeypatch.setattr(AuditLogger, "iter_entries", revoke_then_fail)
    response = client.get(_ROUTE, headers=headers, query_string={"cursor": first["next_cursor"]})
    assert response.status_code == 401
    assert "entries" not in response.get_json()
