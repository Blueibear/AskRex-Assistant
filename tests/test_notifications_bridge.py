"""Desktop notification inbox bridge over the canonical owner-scoped store.

Uses synthetic owners and notifications in temporary databases only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest

from rex.notifications.models import Notification, NotificationStore

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridge" / "rex_notifications_bridge.py"


def _load_bridge():
    spec = importlib.util.spec_from_file_location("rex_notifications_bridge_under_test", BRIDGE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = _load_bridge()


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "notifications.db"


def _seed(db: Path, owner: str, count: int, *, prefix: str) -> list[str]:
    store = NotificationStore(db, owner_user_id=owner)
    ids = []
    for index in range(count):
        item = Notification(
            id=f"{prefix}-{index}",
            title=f"Synthetic {prefix} {index}",
            body="Synthetic body",
            source="system",
            priority="medium",
        )
        store.add(item)
        ids.append(item.id)
    return ids


def _call(db: Path, **payload):
    payload.setdefault("data_scope", "private")
    return bridge.handle(payload, store_factory=partial(NotificationStore, db))


def test_list_returns_only_the_session_owner_rows(db: Path) -> None:
    _seed(db, "alice", 2, prefix="a")
    _seed(db, "bob", 3, prefix="b")
    result = _call(db, command="list", user="alice")
    assert result["ok"] is True
    assert {item["id"] for item in result["notifications"]} == {"a-0", "a-1"}
    assert result["has_more"] is False
    first = result["notifications"][0]
    assert set(first) == {
        "id",
        "title",
        "body",
        "source",
        "priority",
        "channel",
        "digest_eligible",
        "quiet_hours_exempt",
        "created_at",
    }
    assert first["created_at"].endswith("Z")
    assert "action_url" not in first and "owner_user_id" not in first


def test_empty_inbox_is_a_successful_empty_list(db: Path) -> None:
    assert _call(db, command="list", user="alice") == {
        "ok": True,
        "notifications": [],
        "has_more": False,
    }


def test_list_reports_more_pages_and_validates_limit(db: Path) -> None:
    _seed(db, "alice", 3, prefix="a")
    result = _call(db, command="list", user="alice", limit=2)
    assert len(result["notifications"]) == 2 and result["has_more"] is True
    for bad in (0, 201, "5", 2.0, True):
        assert _call(db, command="list", user="alice", limit=bad)["code"] == "bad_request"


@pytest.mark.parametrize(
    "payload",
    [
        {"user": "alice", "data_scope": "shared_household"},
        {"user": "alice", "data_scope": None},
        {"data_scope": "private"},
        {"user": "", "data_scope": "private"},
        {"user": "../alice", "data_scope": "private"},
        {"user": ["alice"], "data_scope": "private"},
    ],
)
def test_missing_or_invalid_identity_fails_closed(db: Path, payload: dict) -> None:
    _seed(db, "alice", 1, prefix="a")
    for command in ("list", "unread_count", "mark_read"):
        result = bridge.handle(
            {**payload, "command": command, "id": "a-0"},
            store_factory=partial(NotificationStore, db),
        )
        assert result == {
            "ok": False,
            "code": "identity_required",
            "error": "Notifications require the authenticated AskRex user.",
        }
    assert NotificationStore(db, owner_user_id="alice").get("a-0").read_at is None


def test_mark_read_records_the_read_and_returns_readback(db: Path) -> None:
    _seed(db, "alice", 1, prefix="a")
    result = _call(db, command="mark_read", user="alice", id="a-0")
    assert result["ok"] is True
    assert result["notification"]["id"] == "a-0"
    assert result["notification"]["read_at"].endswith("Z")
    stored = NotificationStore(db, owner_user_id="alice").get("a-0")
    assert stored is not None and stored.read_at is not None
    # Repeating keeps the original read time.
    again = _call(db, command="mark_read", user="alice", id="a-0")
    assert again["notification"]["read_at"] == result["notification"]["read_at"]


def test_another_owners_notification_is_indistinguishable_from_absent(db: Path) -> None:
    _seed(db, "bob", 1, prefix="b")
    foreign = _call(db, command="mark_read", user="alice", id="b-0")
    absent = _call(db, command="mark_read", user="alice", id="missing-1")
    assert (
        foreign == absent == {"ok": False, "code": "not_found", "error": "Notification not found."}
    )
    assert NotificationStore(db, owner_user_id="bob").get("b-0").read_at is None


@pytest.mark.parametrize("bad_id", ["", "../x", "a" * 129, 7, None, "with space"])
def test_malformed_ids_are_not_found(db: Path, bad_id: object) -> None:
    assert _call(db, command="mark_read", user="alice", id=bad_id)["code"] == "not_found"


def test_unread_count_is_owner_scoped(db: Path) -> None:
    _seed(db, "alice", 3, prefix="a")
    _seed(db, "bob", 5, prefix="b")
    _call(db, command="mark_read", user="alice", id="a-1")
    assert _call(db, command="unread_count", user="alice") == {"ok": True, "count": 2}
    assert _call(db, command="unread_count", user="bob") == {"ok": True, "count": 5}


def test_store_failure_is_reported_without_content(db: Path) -> None:
    secret = "synthetic-private-body-and-path"

    def broken(**_kwargs):
        raise sqlite3.OperationalError(f"disk failed at {secret}")

    for command in ("list", "unread_count", "mark_read", "mark_read_many"):
        result = bridge.handle(
            {
                "command": command,
                "user": "alice",
                "data_scope": "private",
                "id": "a-0",
                "ids": ["a-0"],
            },
            store_factory=broken,
        )
        assert result == {
            "ok": False,
            "code": "unavailable",
            "error": "Notifications are unavailable.",
        }
        assert secret not in json.dumps(result)


def test_mark_read_many_confirms_only_the_owners_rows(db: Path) -> None:
    _seed(db, "alice", 3, prefix="a")
    _seed(db, "bob", 1, prefix="b")
    result = _call(
        db,
        command="mark_read_many",
        user="alice",
        ids=["a-0", "a-2", "b-0", "missing-1", "../x"],
    )
    assert result["ok"] is True
    assert [item["id"] for item in result["notifications"]] == ["a-0", "a-2"]
    assert all(item["read_at"].endswith("Z") for item in result["notifications"])
    assert result["unconfirmed"] == 3
    assert NotificationStore(db, owner_user_id="bob").get("b-0").read_at is None
    assert NotificationStore(db, owner_user_id="alice").get("a-1").read_at is None


@pytest.mark.parametrize(
    "ids",
    [[], ["a-0", "a-0"], "a-0", None, [f"a-{index}" for index in range(201)]],
)
def test_mark_read_many_rejects_unbounded_or_duplicate_requests(db: Path, ids: object) -> None:
    _seed(db, "alice", 1, prefix="a")
    result = _call(db, command="mark_read_many", user="alice", ids=ids)
    assert result["code"] == "bad_request"
    assert NotificationStore(db, owner_user_id="alice").get("a-0").read_at is None


def test_unknown_command_is_rejected(db: Path) -> None:
    result = _call(db, command="inject", user="alice")
    assert result["ok"] is False and result["code"] == "bad_request"


def _run(payload: object, env_root: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["ASKREX_HOUSEHOLD_DATA_DIR"] = str(env_root / "household")
    env["ASKREX_USERS_DATA_DIR"] = str(env_root / "users")
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run(
        [sys.executable, str(BRIDGE)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        timeout=60,
        check=False,
    )


def test_real_bridge_process_reads_the_canonical_household_store(tmp_path: Path) -> None:
    store_path = tmp_path / "household" / "notifications.db"
    store_path.parent.mkdir(parents=True)
    _seed(store_path, "alice", 1, prefix="a")
    _seed(store_path, "bob", 1, prefix="b")
    listed = _run({"command": "list", "user": "alice", "data_scope": "private"}, tmp_path)
    assert listed.returncode == 0, listed.stderr
    assert [item["id"] for item in json.loads(listed.stdout)["notifications"]] == ["a-0"]
    read = _run(
        {"command": "mark_read", "user": "alice", "data_scope": "private", "id": "a-0"}, tmp_path
    )
    assert json.loads(read.stdout)["ok"] is True
    assert NotificationStore(store_path, owner_user_id="alice").get("a-0").read_at is not None


def test_real_bridge_process_rejects_bad_input(tmp_path: Path) -> None:
    result = _run("not json", tmp_path)
    assert result.returncode == 1
    assert json.loads(result.stdout) == {"ok": False, "code": "bad_request", "error": "Bad input."}
