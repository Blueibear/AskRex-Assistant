"""Gateway and store regressions for paired, read-only reminders."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from flask import g

from rex.reminder_service import ReminderService
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens

_ROUTE = "/mobile/reminders"
_DUE = datetime(2026, 11, 28, 17, tzinfo=UTC)


def _owner(client, name, scopes=None):
    owner = create_user(name, "correct-horse")
    tokens = paired_login_tokens(client, name, "correct-horse", scopes=scopes or ["tasks.read"])
    return owner, auth_header(tokens["access_token"])


@pytest.fixture
def store(services, tmp_path, monkeypatch):
    services.reminders_path = tmp_path / "reminders.json"
    monkeypatch.setattr(ReminderService, "_ensure_scheduler_job", lambda *_: None)
    return ReminderService(services.reminders_path)


def test_contract_uses_fresh_owner_snapshot_and_private_fields_stay_private(client, store):
    from pathlib import Path

    vectors = json.loads(Path(__file__).with_name("contract_vectors.json").read_text("utf-8"))
    contract = vectors["http"]["reminders"]
    owner, headers = _owner(client, "alice", scopes=[contract["required_scope"]])
    other, _ = _owner(client, "bob")
    path = contract["list_path"]
    assert client.get(path, headers=headers).get_json() == {"reminders": [], "next_cursor": None}
    assert not store.storage_path.exists()

    example = contract["list_response"]["reminders"][0]
    store.create_reminder(
        owner,
        example["title"],
        datetime.fromisoformat(example["due_at"]),
        reminder_id=example["id"],
        metadata={"internal": "private"},
        followup_prompt="private prompt",
    )
    ReminderService(store.storage_path).create_reminder(other, "Bob only", _DUE)
    response = client.get(path, headers=headers, query_string={"user_id": other})
    assert response.status_code == 200
    assert response.get_json() == contract["list_response"]
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Vary"] == "Authorization"
    assert client.post(path, headers=headers).status_code == 405


def test_cursor_is_bounded_owner_bound_and_stable_at_equal_due_times(client, store):
    owner, headers = _owner(client, "alice")
    _, other_headers = _owner(client, "bob")
    for reminder_id in ("one", "two", "three"):
        store.create_reminder(owner, reminder_id, _DUE, reminder_id=reminder_id)
    seen = set()
    query = {"limit": 1}
    first = None
    for _ in range(3):
        page = client.get(_ROUTE, headers=headers, query_string=query).get_json()
        assert len(page["reminders"]) == 1
        seen.add(page["reminders"][0]["id"])
        query["cursor"] = page["next_cursor"]
        first = first or query["cursor"]
    assert seen == {"one", "two", "three"}
    assert query["cursor"] is None
    assert (
        client.get(_ROUTE, headers=other_headers, query_string={"cursor": first}).status_code == 400
    )
    for invalid in ({"cursor": "x" * 257}, {"cursor": f"{first}x"}, {"limit": 51}):
        assert client.get(_ROUTE, headers=headers, query_string=invalid).status_code == 400


@pytest.mark.parametrize("read_fails", [False, True])
def test_missing_scope_or_revocation_never_reads_store(
    client, store, services, monkeypatch, read_fails
):
    _, headers = _owner(client, "alice", ["chat.send"])
    assert client.get(_ROUTE, headers=headers).status_code == 403
    boot = login_tokens(client, "alice", "correct-horse")
    assert client.get(_ROUTE, headers=auth_header(boot["access_token"])).status_code == 403
    assert client.get(_ROUTE).status_code == 401

    owner, headers = _owner(client, "bob")
    store.create_reminder(owner, "private", _DUE)
    original = ReminderService.list_reminders

    def read_then_revoke(self, *args, **kwargs):
        page = original(self, *args, **kwargs)
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        if read_fails:
            raise OSError("store unavailable")
        return page

    monkeypatch.setattr(ReminderService, "list_reminders", read_then_revoke)
    response = client.get(_ROUTE, headers=headers)
    assert response.status_code == 401
    assert b"private" not in response.data


def test_corrupt_store_is_unavailable_and_is_not_replaced(client, store):
    owner, headers = _owner(client, "alice")
    store.storage_path.write_bytes(b'{"reminders":')
    response = client.get(_ROUTE, headers=headers)
    assert response.status_code == 503
    assert "reminders" not in response.get_json()
    with pytest.raises(ValueError):
        store.create_reminder(owner, "new", _DUE)
    assert store.storage_path.read_bytes() == b'{"reminders":'


def test_legacy_read_is_local_and_read_only_then_concurrent_writes_keep_all_rows(
    tmp_path, monkeypatch
):
    data = tmp_path / "data"
    monkeypatch.setenv("REX_DATA_DIR", str(data))
    monkeypatch.setattr(ReminderService, "_ensure_scheduler_job", lambda *_: None)
    legacy = data / "followups" / "reminders.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        json.dumps(
            {
                "reminders": [
                    {
                        "id": "ignored",
                        "reminder_id": "old",
                        "title": "legacy",
                        "remind_at": _DUE.isoformat(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    reader = ReminderService()
    baseline = legacy.read_bytes()
    assert [r.reminder_id for r in reader.list_reminders("default")] == ["old"]
    assert reader.list_reminders("alice") == []
    assert ReminderService(tmp_path / "explicit.json").list_reminders("default") == []
    assert not reader.storage_path.parent.exists()

    def create(index):
        ReminderService().create_reminder("alice", f"Task {index}", _DUE, reminder_id=str(index))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(create, range(12)))
    assert {row.reminder_id for row in reader.list_reminders("alice")} == set(map(str, range(12)))
    assert [r.reminder_id for r in reader.list_reminders("default")] == ["old"]
    assert legacy.read_bytes() == baseline
