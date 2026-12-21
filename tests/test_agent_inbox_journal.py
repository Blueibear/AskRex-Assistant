from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from rex.agents.run import (
    INBOX_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.email_backends.imap_smtp import ImapInboxPosition
from rex.email_service import EmailInboxPosition
from rex.runtime.turn import ResponseMode
from tests.test_agent_run import OTHER, OWNER, _context, _definition

OBSERVED = datetime(2026, 12, 5, 13, tzinfo=UTC)
ACCOUNT = "a" * 64
CURSOR = EmailInboxPosition(ACCOUNT, ImapInboxPosition("b" * 64, 15), OBSERVED)


def still_current() -> None:
    pass


def test_inbox_position_survives_restart_and_compares_the_previous_position(tmp_path):
    store = AgentRunStore(root=tmp_path)
    scope = {"actor_user_id": OWNER, "grant_id": "first-grant"}
    guard = {"require_current": still_current}
    read = {"account_key": ACCOUNT, **scope, **guard}
    assert store.read_inbox_position(**read) is None
    assert store.save_inbox_position(CURSOR, expected=None, **scope, **guard)
    store.close()

    recovered = AgentRunStore(root=tmp_path)
    assert recovered.read_inbox_position(**read) == CURSOR
    assert recovered.read_inbox_position(**(read | {"actor_user_id": OTHER})) is None
    assert recovered.read_inbox_position(**(read | {"account_key": "c" * 64})) is None
    later = replace(CURSOR, mailbox=replace(CURSOR.mailbox, next_uid=16))
    assert not recovered.save_inbox_position(later, expected=None, **scope, **guard)
    assert recovered.save_inbox_position(later, expected=CURSOR, **scope, **guard)
    assert not recovered.save_inbox_position(later, expected=CURSOR, **scope, **guard)
    assert recovered.read_inbox_position(**read) == later

    assert recovered.read_inbox_position(**(read | {"grant_id": "new-grant"})) is None
    assert recovered.save_inbox_position(
        CURSOR, expected=None, actor_user_id=OWNER, grant_id="new-grant", **guard
    )
    assert recovered.read_inbox_position(**read) is None
    assert recovered.read_inbox_position(**(read | {"grant_id": "new-grant"})) == CURSOR


def test_inbox_position_rolls_back_when_permission_retires_before_commit(tmp_path):
    current = True

    def require_current() -> None:
        if not current:
            raise PermissionError("approval retired")

    def retire_during_write(statement: str) -> None:
        nonlocal current
        if statement.startswith("INSERT INTO agent_inbox_position"):
            current = False

    class RetiringStore(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as connection:
                connection.set_trace_callback(retire_during_write)
                yield connection

    store = RetiringStore(root=tmp_path)
    scope = {"actor_user_id": OWNER, "grant_id": "first-grant"}
    with pytest.raises(PermissionError, match="approval retired"):
        store.save_inbox_position(CURSOR, expected=None, require_current=require_current, **scope)
    assert (
        store.read_inbox_position(account_key=ACCOUNT, require_current=still_current, **scope)
        is None
    )


@pytest.mark.parametrize("operation", ["read", "advance", "claimed", "reconcile"])
def test_monitor_journal_does_not_open_after_path_validation_retires_consent(
    tmp_path, monkeypatch, operation
):
    current = True
    opens = []
    connect = sqlite3.connect

    class RetiringStore(AgentRunStore):
        def _check_storage(self, path, **kwargs):
            nonlocal current
            super()._check_storage(path, **kwargs)
            if path.suffix == ".sqlite3":
                current = False

    def require_current() -> None:
        if not current:
            raise PermissionError("approval retired")

    def track_open(path, *args, **kwargs):
        opens.append(path)
        return connect(path, *args, **kwargs)

    scope = {"actor_user_id": OWNER, "grant_id": "first-grant"}
    with closing(AgentRunStore(root=tmp_path)) as store:
        assert store.save_inbox_position(
            CURSOR, expected=None, require_current=still_current, **scope
        )

    monkeypatch.setattr(sqlite3, "connect", track_open)
    with closing(RetiringStore(root=tmp_path)) as store:
        with pytest.raises(PermissionError, match="approval retired"):
            if operation == "read":
                store.read_inbox_position(
                    account_key=ACCOUNT, require_current=require_current, **scope
                )
            elif operation == "advance":
                store.save_inbox_position(
                    CURSOR, expected=CURSOR, require_current=require_current, **scope
                )
            elif operation == "claimed":
                store.has_monitor_occurrence(
                    MonitorOccurrence(INBOX_AGENT_SOURCE, "c" * 64, OBSERVED),
                    actor_user_id=OWNER,
                    workspace_scope="private-workspace",
                    require_current=require_current,
                )
            else:
                store.reconcile_interrupted(actor_user_id=OWNER, require_current=require_current)
    assert opens == []


def test_inbox_claim_is_stable_per_owner_across_timestamps_and_workspaces(tmp_path):
    store = AgentRunStore(root=tmp_path)
    message_key = "c" * 64

    def start(store, owner, workspace, observed_at, check=still_current):
        return store.start(
            _definition(owner_user_id=owner, workspace_scope=workspace),
            replace(_context(owner), response_mode=ResponseMode.AUTOMATION),
            workspace_scope=workspace,
            monitor_occurrence=MonitorOccurrence(INBOX_AGENT_SOURCE, message_key, observed_at),
            check_admission=check,
        )

    checks = 0

    def revoke_before_commit():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise PermissionError("approval retired")

    with pytest.raises(PermissionError, match="current admission check"):
        start(store, OWNER, "private-workspace", OBSERVED, None)
    with pytest.raises(PermissionError, match="approval retired"):
        start(store, OWNER, "private-workspace", OBSERVED, revoke_before_commit)
    run = start(store, OWNER, "private-workspace", OBSERVED)
    store.close()

    recovered = AgentRunStore(root=tmp_path)
    assert recovered.reconcile_interrupted(actor_user_id=OWNER)[0].run_id == run.run_id
    later = OBSERVED + timedelta(seconds=1)
    with pytest.raises(AgentOccurrenceClaimed):
        start(recovered, OWNER, "private-workspace", later)
    with pytest.raises(AgentOccurrenceClaimed):
        start(recovered, OWNER, "another-workspace", later)
    assert start(recovered, OTHER, "private-workspace", later).owner_user_id == OTHER
    recovered.close()
