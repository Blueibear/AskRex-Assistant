"""Owner-scoped mobile notification inbox (contract combined.5)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from flask import g

from rex.calendar_service import CalendarEvent, CalendarService
from rex.email_accounts import EmailAccountResolver
from rex.email_backends.imap_smtp import ImapSmtpEmailBackend
from rex.email_service import EmailService
from rex.notification import Notifier
from rex.notifications.models import Notification, NotificationStore
from rex.openclaw.event_bus import EventBus
from tests.helpers.fake_imap import FakeIMAP4SSL
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens

BASE = datetime(2026, 11, 22, 12, tzinfo=UTC)


@pytest.fixture()
def notifications_path(services, tmp_path):
    path = tmp_path / "household" / "notifications.db"
    services.notifications_db_path = path
    return path


def _seed(path, owner: str, count: int, *, prefix: str, source: str = "system") -> list[str]:
    store = NotificationStore(path, owner_user_id=owner)
    ids = []
    for index in range(count):
        item = Notification(
            id=f"{prefix}-{index:02d}",
            title=f"Synthetic {prefix} {index}",
            body="Synthetic body",
            source=source,
            priority="high" if index == 0 else "low",
            channel="digest",
            created_at=BASE + timedelta(minutes=index),
        )
        store.add(item)
        ids.append(item.id)
    return ids


def _user(client, name: str, scopes: list[str] | None = None) -> tuple[str, dict[str, str]]:
    user_id = create_user(name, "correct-horse")
    tokens = paired_login_tokens(
        client, name, "correct-horse", scopes=scopes or ["notifications.read"]
    )
    return user_id, auth_header(tokens["access_token"])


def test_owner_email_and_calendar_events_reach_paired_inbox_once(
    client, notifications_path, tmp_path, monkeypatch
):
    owner, headers = _user(client, "james")
    other, other_headers = _user(client, "cole")
    monkeypatch.setenv("ASKREX_HOUSEHOLD_DATA_DIR", str(notifications_path.parent))
    now = datetime.now(UTC)
    monkeypatch.setattr("rex.notification._utc_now", lambda: now)
    bus = EventBus()
    notifier = Notifier(storage_path=tmp_path / "legacy")
    monkeypatch.setattr("rex.openclaw.event_bridge._get_event_bus", lambda: bus)

    def reject_dispatch(*args):
        pytest.fail("Private Inbox events must not dispatch to a legacy channel")

    monkeypatch.setattr(notifier, "_dispatch_to_channel", reject_dispatch)
    notifier.setup_event_subscriptions()
    calendar = CalendarService(
        bus,
        mock_events=[
            CalendarEvent(
                event_id="fixture-event",
                title="Synthetic meeting",
                start_time=now + timedelta(minutes=5),
                end_time=now + timedelta(minutes=35),
            )
        ],
        owner_user_id=owner,
    )
    message = {
        "id": "fixture-message",
        "subject": "Synthetic mail",
        "importance_score": 0.9,
        "snippet": "private-message-preview",
    }
    raw_headers = (
        b"Subject: Synthetic mail\r\nMessage-ID: fixture-message\r\n"
        b"X-Unused: private-message-preview\r\n\r\n"
    )

    def mailbox(sequence: int, uid: int | None, validity: bytes = b"12"):
        metadata = rf"{sequence} (FLAGS (\Flagged) BODY[HEADER] {{200}}".encode("ascii")
        tail = f" UID {uid})".encode("ascii") if uid is not None else b")"
        return FakeIMAP4SSL(
            search_result=("OK", [str(sequence).encode("ascii")]),
            fetch_result=("OK", [(metadata, raw_headers), tail]),
            uid_validity=validity,
        )

    imap = mailbox(5, 20)
    backend = ImapSmtpEmailBackend(
        imap_host="imap.example.test",
        smtp_host="smtp.example.test",
        username="owner@example.test",
        password="",
        imap_client_factory=lambda: imap,
    )
    email_service = EmailService(
        event_bus=bus,
        backend=backend,
        backend_user_id=owner,
        account_resolver=EmailAccountResolver.from_raw_config({}),
    )
    mail = {"messages": [message]}
    bus.publish("email.unread", {**mail, "user_id": owner})
    bus.publish(f"email.unread.user.{other}", {**mail, "user_id": owner})
    email_service.fetch_unread(user_id=owner)
    calendar.refresh_upcoming(user_id=owner)

    response = client.get("/mobile/notifications", headers=headers)
    assert response.status_code == 200
    rows = response.get_json()["notifications"]
    assert {row["title"] for row in rows} == {"High Importance Email", "Upcoming Calendar Event"}
    assert all(not row["actionable"] for row in rows)
    assert "private-message-preview" not in response.get_data(as_text=True)

    email = next(row for row in rows if row["type"] == "warning")
    assert email["body"] == "Synthetic mail"
    assert "fixture-message" not in response.get_data(as_text=True)
    assert (
        client.post(
            "/mobile/notifications/read", headers=headers, json={"notification_id": email["id"]}
        ).status_code
        == 200
    )
    backend.disconnect()
    imap = mailbox(1, 20)
    assert backend.connect()
    email_service.fetch_unread(user_id=owner)
    calendar.refresh_upcoming(user_id=owner)
    repeated = client.get("/mobile/notifications", headers=headers).get_json()["notifications"]
    assert [row["id"] for row in repeated] == [row["id"] for row in rows]
    assert next(row for row in repeated if row["id"] == email["id"])["read"]
    for sequence, uid, validity in [(1, 21, b"12"), (1, 20, b"13"), (1, None, b"13")]:
        backend.disconnect()
        imap = mailbox(sequence, uid, validity)
        assert backend.connect()
        # The legacy summary still uses the same sender-provided Message-ID.
        assert email_service.fetch_unread(user_id=owner)[0].id == "fixture-message"
    rows = client.get("/mobile/notifications", headers=headers).get_json()["notifications"]
    mail_rows = [row for row in rows if row["type"] == "warning"]
    assert len(mail_rows) == 3
    assert [row["id"] for row in mail_rows if row["read"]] == [email["id"]]
    assert (
        client.get("/mobile/notifications", headers=other_headers).get_json()["notifications"] == []
    )


def test_lists_only_owner_records_newest_first_with_public_fields(client, notifications_path):
    james, headers = _user(client, "james")
    cole = create_user("cole", "correct-horse")
    _seed(notifications_path, james, 3, prefix="j")
    _seed(notifications_path, cole, 2, prefix="c", source="security")

    response = client.get("/mobile/notifications", headers=headers)

    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    body = response.get_json()
    assert set(body) == {"notifications", "next_cursor"}
    assert body["next_cursor"] is None
    assert [item["id"] for item in body["notifications"]] == ["j-02", "j-01", "j-00"]
    first = body["notifications"][-1]
    assert first == {
        "id": "j-00",
        "type": "warning",
        "title": "Synthetic j 0",
        "body": "Synthetic body",
        "timestamp": "2026-11-22T12:00:00Z",
        "read": False,
        "actionable": False,
        "actions": [],
    }
    assert "channel" not in response.get_data(as_text=True)


def test_pages_are_stable_bounded_and_cursor_is_owner_bound(client, notifications_path):
    james, james_headers = _user(client, "james")
    cole, cole_headers = _user(client, "cole")
    _seed(notifications_path, james, 5, prefix="j")
    _seed(notifications_path, cole, 5, prefix="c")

    seen: list[str] = []
    cursor = None
    for _ in range(4):
        query = "?limit=2" + (f"&cursor={cursor}" if cursor else "")
        body = client.get(f"/mobile/notifications{query}", headers=james_headers).get_json()
        seen.extend(item["id"] for item in body["notifications"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert seen == ["j-04", "j-03", "j-02", "j-01", "j-00"]

    first_page = client.get("/mobile/notifications?limit=2", headers=james_headers).get_json()
    foreign = client.get(
        f"/mobile/notifications?limit=2&cursor={first_page['next_cursor']}", headers=cole_headers
    )
    assert foreign.status_code == 400
    assert foreign.get_json()["error"]["code"] == "BAD_REQUEST"

    tampered = first_page["next_cursor"][:-2] + (
        "AA" if first_page["next_cursor"][-2:] != "AA" else "BB"
    )
    for bad in (tampered, "not-a-cursor", "a.b.c", "x" * 300):
        assert (
            client.get(f"/mobile/notifications?cursor={bad}", headers=james_headers).status_code
            == 400
        )
    for bad_limit in ("0", "51", "-1", "abc", "1000", "\u00b2", "\u0662"):
        response = client.get(f"/mobile/notifications?limit={bad_limit}", headers=james_headers)
        assert response.status_code == 400


def test_requires_notifications_scope_and_paired_grant(client, notifications_path):
    james, _ = _user(client, "james", scopes=["home.read"])
    _seed(notifications_path, james, 1, prefix="j")
    tokens = paired_login_tokens(client, "james", "correct-horse", scopes=["home.read"])
    denied = client.get("/mobile/notifications", headers=auth_header(tokens["access_token"]))
    assert denied.status_code == 403
    bootstrap = login_tokens(client, "james", "correct-horse")
    assert (
        client.get(
            "/mobile/notifications", headers=auth_header(bootstrap["access_token"])
        ).status_code
        == 403
    )
    assert client.get("/mobile/notifications").status_code == 401
    assert (
        client.post("/mobile/notifications/read", json={"notification_id": "j-00"}).status_code
        == 401
    )


def test_mark_read_is_owner_bound_truthful_and_idempotent(client, notifications_path):
    james, james_headers = _user(client, "james")
    cole, cole_headers = _user(client, "cole")
    _seed(notifications_path, james, 1, prefix="j")

    for headers, notification_id in (
        (cole_headers, "j-00"),
        (james_headers, "missing"),
        (james_headers, "../j-00"),
    ):
        response = client.post(
            "/mobile/notifications/read", json={"notification_id": notification_id}, headers=headers
        )
        assert response.status_code == 404
    assert NotificationStore(notifications_path, owner_user_id=james).get("j-00").read_at is None

    ok = client.post(
        "/mobile/notifications/read", json={"notification_id": "j-00"}, headers=james_headers
    )
    assert ok.status_code == 200
    assert ok.get_json() == {"notification_id": "j-00", "read": True}
    first_read = NotificationStore(notifications_path, owner_user_id=james).get("j-00").read_at
    assert first_read is not None
    again = client.post(
        "/mobile/notifications/read", json={"notification_id": "j-00"}, headers=james_headers
    )
    assert again.status_code == 200
    assert (
        NotificationStore(notifications_path, owner_user_id=james).get("j-00").read_at == first_read
    )
    listed = client.get("/mobile/notifications", headers=james_headers).get_json()
    assert listed["notifications"][0]["read"] is True

    for payload in ({}, {"notification_id": 5}, {"notification_id": "j-00", "user_id": cole}):
        response = client.post("/mobile/notifications/read", json=payload, headers=james_headers)
        assert response.status_code == 400


@pytest.mark.parametrize("operation", ["update", "upsert"])
def test_delivery_snapshot_cannot_revert_a_confirmed_read(client, notifications_path, operation):
    owner, headers = _user(client, "james")
    [notification_id] = _seed(notifications_path, owner, 1, prefix="j")
    store = NotificationStore(notifications_path, owner_user_id=owner)
    pending_delivery = store.get_unread()[0]

    confirmed = client.post(
        "/mobile/notifications/read", json={"notification_id": notification_id}, headers=headers
    )
    assert confirmed.get_json() == {"notification_id": notification_id, "read": True}
    first_read = store.get(notification_id).read_at

    # A delivery worker can hold a snapshot from before the phone read it.
    delivered = pending_delivery.model_copy(update={"delivered_at": BASE})
    getattr(store, operation)(delivered)
    stored = store.get(notification_id)
    assert stored.delivered_at == BASE
    assert stored.read_at == first_read
    assert store.get_unread() == []
    page = client.get("/mobile/notifications", headers=headers).get_json()
    assert page["notifications"][0]["read"] is True


def test_quarantined_legacy_rows_are_never_listed(client, notifications_path):
    james, headers = _user(client, "james")
    notifications_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(notifications_path)) as connection, connection:
        connection.execute("""CREATE TABLE notifications (
                id TEXT PRIMARY KEY, title TEXT, body TEXT, source TEXT, priority TEXT,
                channel TEXT, digest_eligible INTEGER, quiet_hours_exempt INTEGER,
                created_at TEXT, delivered_at TEXT, read_at TEXT, escalation_due_at TEXT
            )""")
        connection.execute(
            "INSERT INTO notifications VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, NULL, NULL)",
            (
                "legacy",
                "Legacy",
                "Unowned private body",
                "system",
                "low",
                "desktop",
                BASE.isoformat(),
            ),
        )
    body = client.get("/mobile/notifications", headers=headers).get_json()
    assert body == {"notifications": [], "next_cursor": None}
    assert "Unowned" not in str(body)


@pytest.mark.parametrize("method", ["list_page", "mark_read"])
@pytest.mark.parametrize("revoked", [False, True])
def test_store_failure_rechecks_current_session(
    client, services, notifications_path, monkeypatch, method, revoked
):
    owner, headers = _user(client, "james")
    [notification_id] = _seed(notifications_path, owner, 1, prefix="j")

    def broken(*_args, **_kwargs):
        if revoked:
            services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(NotificationStore, method, broken)
    if method == "list_page":
        response = client.get("/mobile/notifications", headers=headers)
    else:
        response = client.post(
            "/mobile/notifications/read", json={"notification_id": notification_id}, headers=headers
        )
    assert response.status_code == (401 if revoked else 503)
    error = response.get_json()["error"]
    assert error["code"] == ("AUTH_SESSION_REVOKED" if revoked else "BACKEND_UNAVAILABLE")
    assert "disk" not in response.get_data(as_text=True)


def test_capability_reports_inbox_and_read_only_reviews(client, notifications_path):
    _james, headers = _user(client, "james", scopes=["notifications.read", "status.read"])
    features = client.get("/mobile/capabilities", headers=headers).get_json()["features"]
    assert features["notifications"] is True
    assert features["approval_reviews"] is True
    assert features["approvals"] is False
    assert client.get("/mobile/approvals", headers=headers).status_code == 403
