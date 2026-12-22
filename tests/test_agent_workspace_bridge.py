"""Exercise the desktop adapter against copied synthetic permission stores."""

import hashlib
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bridge import rex_agent_workspaces_bridge as workspace_bridge
from bridge.rex_agent_workspaces_bridge import manage_workspaces
from bridge.rex_tasks_bridge import _handle_list, _handle_set_enabled
from rex import file_transactions, permissions
from rex.actions.lifecycle import lifecycle_from_legacy_status
from rex.agents import store as agent_store
from rex.agents.definition import AgentDefinition
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import delegation_targets, resolve_agent_limits
from rex.agents.run import (
    HOME_LIGHT_AGENT_SOURCE,
    REPOSITORY_AGENT_SOURCE,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.agents.store import (
    AgentDefinitionStore,
    AgentDraftConflictError,
    activation_review_digest,
    approval_review_digest,
    definition_revision,
)
from rex.capabilities.registry import (
    Capability,
    CapabilityRegistry,
    procedure_dependency_fingerprint,
)
from rex.credential_vault import (
    InMemoryCredentialVault,
    VaultUnavailableError,
    generate_credential_ref,
)
from rex.ha.configured import HAConnection
from rex.mcp.definition import McpServerDefinition
from rex.mcp.store import McpServerDefinitionStore
from rex.memory import LongTermMemory, MemoryEntry
from rex.model_router import ProviderRouteSelection
from rex.permissions import (
    get_permissions,
    read_agent_workspace_grant_revision,
    read_agent_workspace_grants,
    set_agent_workspace_grant,
)
from rex.proactivity.scheduled_monitor import monitor_registration_binding
from rex.proactivity.unattended import UnattendedAuthority, UnattendedGrantStore
from rex.proactivity.webhook_binding import WEBHOOK_INTEGRATION, WebhookSender
from rex.procedural_memory import ProceduralMemory, ProcedureDefinition, ProcedureScope
from rex.runtime.events import EventKind, TurnEventStream
from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
from rex.runtime_paths import users_data_dir
from rex.scheduler import Scheduler
from rex.timekeeping.service import TimekeepingService
from rex.tools.registry import get_default_registry
from tests.procedure_fixtures import seed_verified_procedure

OWNER = "fixture-owner"
OTHER = "fixture-other"


def request(user=OWNER, **fields):
    return {
        "user": user,
        "data_scope": "private",
        "session_id": "8993fab2-df86-4ab3-9552-1984b125c89a",
        "action": "list",
        **fields,
    }


def reviewed_edit(*, workspace, **fields):
    return request(
        workspace=workspace,
        workspace_grant_revision=read_agent_workspace_grant_revision(OWNER, workspace),
        **fields,
    )


@pytest.fixture
def definitions(tmp_path, monkeypatch):
    users = tmp_path / "users"
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(users))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "users.db")
    store = AgentDefinitionStore()
    for owner, workspace in [(OWNER, "own-project"), (OTHER, "other-project")]:
        store.save(
            AgentDefinition(
                agent_id="fixture-agent",
                name="Fixture",
                description="Synthetic configuration",
                purpose="Synthetic purpose",
                instructions="Synthetic instructions",
                owner_user_id=owner,
                workspace_scope=workspace,
            ),
            actor_user_id=owner,
        )
    return store


def test_owner_changes_only_workspace_membership(definitions):
    assert manage_workspaces(request())["workspaces"] == [
        {"scope": "own-project", "allowed": False}
    ]
    with pytest.raises(PermissionError):
        manage_workspaces(request(action="set", workspace="other-project", allowed=True))
    assert not read_agent_workspace_grants(OWNER)
    assert manage_workspaces(request(action="set", workspace="own-project", allowed=True))[
        "workspaces"
    ] == [{"scope": "own-project", "allowed": True}]
    assert not read_agent_workspace_grants(OTHER)
    assert not get_permissions(OWNER)
    assert manage_workspaces(request(action="set", workspace="own-project", allowed=False))[
        "workspaces"
    ] == [{"scope": "own-project", "allowed": False}]
    assert not read_agent_workspace_grants(OWNER)


def test_workspace_grant_revision_preserves_legacy_membership(definitions, tmp_path):
    scope = "own-project"
    with closing(sqlite3.connect(tmp_path / "users.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE agent_workspace_grants (owner_user_id TEXT NOT NULL, "
            "workspace_scope TEXT NOT NULL, PRIMARY KEY (owner_user_id, workspace_scope))"
        )
        conn.execute("INSERT INTO agent_workspace_grants VALUES (?, ?)", (OWNER, scope))

    original = permissions.read_agent_workspace_grant_revision(OWNER, scope)
    assert original is not None
    assert permissions.read_agent_workspace_grant_revision(OTHER, scope) is None
    set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=True)
    assert permissions.read_agent_workspace_grant_revision(OWNER, scope) == original
    set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=False)
    assert permissions.read_agent_workspace_grant_revision(OWNER, scope) is None
    set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=True)
    replacement = permissions.read_agent_workspace_grant_revision(OWNER, scope)
    assert replacement is not None and replacement != original
    set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=True)
    assert permissions.read_agent_workspace_grant_revision(OWNER, scope) == replacement
    assert read_agent_workspace_grants(OWNER) == {scope}

    with closing(sqlite3.connect(tmp_path / "users.db")) as conn, conn:
        conn.execute(
            "DELETE FROM agent_workspace_grants WHERE owner_user_id = ? AND workspace_scope = ?",
            (OWNER, scope),
        )
        conn.execute("INSERT OR IGNORE INTO agent_workspace_grants VALUES (?, ?)", (OWNER, scope))
    legacy_writer_revision = permissions.read_agent_workspace_grant_revision(OWNER, scope)
    assert legacy_writer_revision is not None and legacy_writer_revision != replacement
    assert read_agent_workspace_grants(OWNER) == {scope}


@pytest.mark.parametrize(
    "change",
    [
        None,
        "session",
        "visit",
        "owner",
        "recipient",
        "revision",
        "workspace_revoked",
        "state_changed",
        "expired",
        "vault_replaced",
        "visit_closed_at_key_read",
        "revoked_before_readback",
        "unsupported_policy",
    ],
)
def test_private_webhook_consent_requires_the_exact_live_desktop_review(
    definitions, monkeypatch, change
):
    active = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    active = replace(active, lifecycle_status=AgentLifecycle.ACTIVE)
    if change == "unsupported_policy":
        active = replace(active, resource_policy={"max_wall_seconds": -1})
    definitions.save(active, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, active.workspace_scope, actor_user_id=OWNER, allowed=True)
    store = UnattendedGrantStore()
    now = datetime(2026, 12, 6, 8, 10, tzinfo=UTC)
    authority = UnattendedAuthority(store, clock=lambda: now)
    monkeypatch.setattr(workspace_bridge, "UnattendedAuthority", lambda: authority)
    monkeypatch.setattr(workspace_bridge, "time", lambda: now.timestamp())
    # Core unit coverage uses a synthetic vault. No OS key provisioning is performed.
    monkeypatch.setattr(workspace_bridge, "sys", SimpleNamespace(platform="win32"))
    sender = WebhookSender(
        OWNER,
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        "00000000-0000-0000-0000-000000000003",
        generate_credential_ref(),
    )
    vault = InMemoryCredentialVault(scope="user", user_id=OWNER)
    context = {
        "integration": WEBHOOK_INTEGRATION,
        "account": sender.sender_id,
        "slot": sender.key_id,
    }
    vault.set_secret(sender.credential_ref, "a" * 64, **context)
    refs = {sender.credential_name: {"ref": sender.credential_ref, **context}}
    monkeypatch.setattr("rex.credential_vault.get_credential_vault", lambda **_: vault)
    monkeypatch.setattr(
        "rex.config_manager.load_config", lambda: {"credential_refs": {"users": {OWNER: refs}}}
    )
    preview = request(
        action="review_webhook_agent",
        agent_id=active.agent_id,
        workspace=active.workspace_scope,
        expected_revision=definition_revision(active),
        visit_id="982f1122-6445-43e1-a95e-53c0296deffd",
        recipient_id=sender.recipient_id,
        sender_id=sender.sender_id,
        key_id=sender.key_id,
    )
    live = True

    def current():
        return live

    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(preview)
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(preview | {"credential_ref": sender.credential_ref}, visit_open=current)
    before = store.load(OWNER)
    if change == "unsupported_policy":
        credentials = Mock(wraps=workspace_bridge.CredentialManager)
        monkeypatch.setattr(workspace_bridge, "CredentialManager", credentials)
        with pytest.raises(PermissionError, match="webhook agent execution policy is unsupported"):
            manage_workspaces(preview, visit_open=current)
        credentials.assert_not_called()
        assert store.load(OWNER) == before
        return
    review = manage_workspaces(preview, visit_open=current)
    assert review["status"] == "webhook_agent_review_ready"
    assert set(review) == {"status", "digest", "expiresAt"}
    assert store.load(OWNER) == before
    save = preview | {
        "action": "save_webhook_agent_consent",
        "confirmed_digest": review["digest"],
        "expires_at": review["expiresAt"],
    }
    with pytest.raises(PermissionError, match="exact private webhook review changed"):
        manage_workspaces(save | {"confirmed_digest": "f" * 64}, visit_open=current)
    if change == "session":
        save["session_id"] = "c8e9d906-b32c-488d-85dd-6cf43644cd6e"
    elif change == "visit":
        save["visit_id"] = "c5412a2b-0bdd-4c3f-a33c-ec40407d3d29"
    elif change == "owner":
        save["user"] = OTHER
    elif change == "recipient":
        save["recipient_id"] = "00000000-0000-0000-0000-000000000004"
    elif change == "revision":
        definitions.save(replace(active, name="Changed"), actor_user_id=OWNER)
    elif change == "workspace_revoked":
        set_agent_workspace_grant(OWNER, active.workspace_scope, actor_user_id=OWNER, allowed=False)
    elif change == "state_changed":
        store.mutate(OWNER, lambda state: replace(state, paused=True))
        store.mutate(OWNER, lambda state: replace(state, paused=False))
    elif change == "expired":
        now += timedelta(minutes=1)
    elif change == "vault_replaced":
        replacement = generate_credential_ref()
        vault.set_secret(replacement, "b" * 64, **context)
        refs[sender.credential_name]["ref"] = replacement
    elif change == "visit_closed_at_key_read":
        get_secret = vault.get_secret

        def close_during_read(*args, **kwargs):
            nonlocal live
            live = False
            return get_secret(*args, **kwargs)

        monkeypatch.setattr(vault, "get_secret", close_during_read)

    if change == "revoked_before_readback":

        def revoke_after_save(owner, kind, outcome):
            assert (owner, kind, outcome) == (OWNER, "webhook_agent_consent", "allowed")
            (saved_grant,) = store.load(owner).grants
            assert authority.revoke(
                owner_user_id=owner, actor_user_id=owner, grant_id=saved_grant.grant_id
            )

        monkeypatch.setattr(workspace_bridge, "_audit_change", revoke_after_save)
        with pytest.raises(PermissionError, match="consent unavailable on readback"):
            manage_workspaces(save, visit_open=current)
        (revoked_grant,) = store.load(OWNER).grants
        assert revoked_grant.revoked_at is not None
        assert revoked_grant.webhook_registration is not None
        retirement = request(action="review_webhook_agent_retirement", visit_id=preview["visit_id"])
        assert manage_workspaces(retirement, visit_open=current)["status"] == (
            "webhook_agent_retirement_ready"
        )
        return

    if change is not None:
        with pytest.raises(PermissionError):
            manage_workspaces(save, visit_open=current)
        assert not store.load(OWNER).grants
        assert not store.load(OTHER).grants
        return

    result = manage_workspaces(save, visit_open=current)
    (grant,) = store.load(OWNER).grants
    assert result == {
        "status": "webhook_agent_consent_saved",
        "expiresAt": grant.expires_at.isoformat(),
    }
    assert grant.webhook_registration is not None
    assert grant.webhook_registration.sender == sender
    assert grant.webhook_registration.target.definition_digest == definition_revision(active)
    with pytest.raises(PermissionError):
        manage_workspaces(save, visit_open=current)

    set_agent_workspace_grant(OWNER, active.workspace_scope, actor_user_id=OWNER, allowed=False)
    now += timedelta(hours=1)
    retiring = request(action="review_webhook_agent_retirement", visit_id=preview["visit_id"])
    assert manage_workspaces(retiring | {"user": OTHER}, visit_open=current) == {
        "status": "webhook_agent_not_enrolled"
    }
    review = manage_workspaces(retiring, visit_open=current)
    assert set(review) == {"status", "digest", "expiresAt", "recipientId", "senderId", "keyId"}
    assert review["status"] == "webhook_agent_retirement_ready"
    assert review["senderId"] == sender.sender_id
    assert review["keyId"] == sender.key_id
    retire = retiring | {
        "action": "retire_webhook_agent",
        "expires_at": review["expiresAt"],
        "confirmed_digest": review["digest"],
    }
    with pytest.raises(PermissionError, match="retirement review changed"):
        manage_workspaces(retire | {"confirmed_digest": "c" * 64}, visit_open=current)
    assert store.load(OWNER).grants == (grant,)
    monkeypatch.setattr("rex.proactivity.webhook_source.get_credential_vault", lambda **_: vault)
    original_delete = vault.delete_secret
    monkeypatch.setattr(vault, "delete_secret", Mock(side_effect=VaultUnavailableError("fixture")))
    with pytest.raises(VaultUnavailableError):
        manage_workspaces(retire, visit_open=current)
    (revoked,) = store.load(OWNER).grants
    assert revoked.revoked_at is not None
    assert revoked.grant_id == grant.grant_id
    assert vault.has_secret(sender.credential_ref, **context)
    monkeypatch.setattr(vault, "delete_secret", original_delete)
    assert manage_workspaces(retire, visit_open=current) == {"status": "webhook_agent_retired"}
    assert not vault.has_secret(sender.credential_ref, **context)
    assert not store.load(OWNER).grants
    with pytest.raises(PermissionError, match="retirement review changed"):
        manage_workspaces(retire, visit_open=current)


def test_run_history_is_a_bounded_read_of_the_current_owner_workspace(definitions):
    action = request(action="list_agent_runs", workspace="own-project", agent_id="fixture-agent")
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    empty = {"status": "agent_runs_ready", "runs": []}
    assert manage_workspaces(action, visit_open=lambda: True) == empty
    assert not (users_data_dir() / OWNER / "agents" / "runs.sqlite3").exists()

    store = AgentRunStore()
    owner_definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    other_definition = definitions.get(OTHER, "fixture-agent", actor_user_id=OTHER)

    def record(definition, result, monitor_source=None):
        context = TurnContext.create(
            user_id=definition.owner_user_id,
            scope="user",
            source="assistant" if monitor_source else "electron",
            device_id=None,
            response_mode="automation" if monitor_source else "screen",
            authorization=AuthorizationSnapshotRef("policy", "permission"),
            identity_resolution="explicit",
            clock=lambda: 1_000_000,
        )
        run = store.start(
            replace(definition, lifecycle_status=AgentLifecycle.ACTIVE),
            context,
            workspace_scope=definition.workspace_scope,
            monitor_occurrence=(
                MonitorOccurrence(
                    monitor_source,
                    (
                        "a" * 64
                        if monitor_source
                        in {"email_inbox_agent", HOME_LIGHT_AGENT_SOURCE, REPOSITORY_AGENT_SOURCE}
                        else "private-occurrence"
                    ),
                    datetime(2026, 12, 5, tzinfo=UTC),
                )
                if monitor_source
                else None
            ),
            check_admission=lambda: None,
        )
        if result is not None:
            events = TurnEventStream(context, clock=lambda: 8_000_000)
            terminal = events.finish(result, {"reason": "private synthetic input"})
            store.finish(run.run_id, terminal, workspace_scope=definition.workspace_scope)
        else:
            store.record_action(run, "tool_" + "a" * 32)
            store.record_action(run, "tool_" + "a" * 32)
            store.record_action(run, "tool_" + "b" * 32)
            store.record_action_outcome(
                run, lifecycle_from_legacy_status("verified", action_id="tool_" + "a" * 32)
            )
        return run.run_id

    try:
        ids = [record(owner_definition, EventKind.COMPLETED) for _ in range(5)]
        ids.append(record(owner_definition, EventKind.COMPLETED, "calendar_agent"))
        ids.append(record(owner_definition, EventKind.COMPLETED, "agent_schedule"))
        ids.append(record(owner_definition, EventKind.COMPLETED, "email_inbox_agent"))
        ids.append(record(owner_definition, EventKind.COMPLETED, HOME_LIGHT_AGENT_SOURCE))
        ids.append(record(owner_definition, EventKind.COMPLETED, REPOSITORY_AGENT_SOURCE))
        last = record(owner_definition, None)
        record(other_definition, EventKind.FAILED)
        record(replace(owner_definition, workspace_scope="excluded"), EventKind.FAILED)
        record(replace(owner_definition, agent_id="excluded"), EventKind.FAILED)
        journal = users_data_dir() / OWNER / "agents" / "runs.sqlite3"
        with closing(sqlite3.connect(journal)) as connection, connection:
            connection.executemany(
                """INSERT INTO agent_monitor_occurrences
                   (owner_user_id, workspace_scope, source, trigger_id, due_at, run_id)
                   VALUES (?, ?, ?, ?, '2026-12-05', ?)""",
                [
                    (OWNER, "excluded", "calendar_agent", "fixture-calendar", last),
                    (OTHER, "own-project", "calendar_agent", "fixture-calendar", last),
                    (OWNER, "excluded", "email_inbox_agent", "b" * 64, last),
                    (OTHER, "own-project", "email_inbox_agent", "b" * 64, last),
                    (OWNER, "excluded", HOME_LIGHT_AGENT_SOURCE, "c" * 64, last),
                    (OTHER, "own-project", HOME_LIGHT_AGENT_SOURCE, "c" * 64, last),
                    (OWNER, "excluded", REPOSITORY_AGENT_SOURCE, "d" * 64, last),
                    (OTHER, "own-project", REPOSITORY_AGENT_SOURCE, "d" * 64, last),
                ],
            )
        set_agent_workspace_grant(OTHER, "own-project", actor_user_id=OTHER, allowed=True)
        with pytest.raises(PermissionError):
            manage_workspaces({**action, "user": OTHER}, visit_open=lambda: True)
        with pytest.raises(ValueError):
            manage_workspaces(action)
        observed = manage_workspaces(action, visit_open=lambda: True)
        assert observed == {
            "status": "agent_runs_ready",
            "runs": [
                {
                    "runId": last,
                    "status": "running",
                    "durationMs": None,
                    "agentVersion": 1,
                    "calendarStarted": False,
                    "inboxStarted": False,
                    "linkedActionCount": 2,
                    "actionOutcomes": ["verified", None],
                },
                *[
                    {
                        "runId": run_id,
                        "status": "completed",
                        "durationMs": 7,
                        "agentVersion": 1,
                        "calendarStarted": run_id == ids[-5],
                        "inboxStarted": run_id == ids[-3],
                        **({"homeLightStarted": True} if run_id == ids[-2] else {}),
                        **({"repositoryStarted": True} if run_id == ids[-1] else {}),
                        "linkedActionCount": 0,
                        "actionOutcomes": [],
                    }
                    for run_id in reversed(ids[1:])
                ],
            ],
        }
    finally:
        store.close()
    journal = users_data_dir() / OWNER / "agents" / "runs.sqlite3"
    with closing(sqlite3.connect(journal)) as connection, connection:
        connection.execute("DROP TABLE agent_run_actions")
        connection.execute("DROP TABLE agent_monitor_occurrences")
    legacy = manage_workspaces(action, visit_open=lambda: True)
    assert legacy == {
        "status": "agent_runs_ready",
        "runs": [
            dict(
                {
                    field: value
                    for field, value in run.items()
                    if field not in {"homeLightStarted", "repositoryStarted"}
                },
                linkedActionCount=None,
                actionOutcomes=None,
                calendarStarted=False,
                inboxStarted=False,
            )
            for run in observed["runs"]
        ],
    }
    with closing(sqlite3.connect(journal)) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'agent_run_actions'"
            ).fetchone()
            is None
        )
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: True)


def test_run_history_checks_visit_and_grant_before_disclosing(definitions, monkeypatch):
    action = request(action="list_agent_runs", workspace="own-project", agent_id="fixture-agent")
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    current = True
    reads = []

    def read(*_args, is_current_visit, **_kwargs):
        nonlocal current
        reads.append(is_current_visit())
        current = False
        assert is_current_visit() is False
        return ()

    monkeypatch.setattr(AgentRunStore, "recent_for_agent", read, raising=False)
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: False)
    assert reads == []
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: current)
    assert reads == [True]

    def revoke(*_args, **_kwargs):
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
        return ()

    monkeypatch.setattr(AgentRunStore, "recent_for_agent", revoke)
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: True)


@pytest.mark.parametrize("retirement", ["visit", "workspace", "workspace-replaced"])
def test_run_history_checks_access_after_projection(definitions, monkeypatch, retirement):
    workspace = "own-project"
    action = request(action="list_agent_runs", workspace=workspace, agent_id="fixture-agent")
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    current = True

    class Status:
        @property
        def value(self):
            nonlocal current
            if retirement == "visit":
                current = False
            else:
                set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
                if retirement == "workspace-replaced":
                    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
            return "completed"

    run = SimpleNamespace(run_id="fixture-run", status=Status(), duration_ms=1, agent_version=1)
    monkeypatch.setattr(
        AgentRunStore, "recent_for_agent", lambda *_args, **_kwargs: [(run, 0, (), None)]
    )
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: current)


@pytest.mark.parametrize("retirement", ["visit", "workspace"])
def test_run_history_checks_access_after_definition_path_validation(
    definitions, monkeypatch, retirement
):
    action = request(action="list_agent_runs", workspace="own-project", agent_id="fixture-agent")
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    definition_path = definitions.path_for(OWNER, "fixture-agent")
    current = True
    opened = []
    check_path = AgentDefinitionStore._check_path
    read_text = Path.read_text

    def check_then_retire(store, path):
        nonlocal current
        check_path(store, path)
        if path == definition_path:
            if retirement == "visit":
                current = False
            else:
                set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)

    def observe_read(path, *args, **kwargs):
        if path == definition_path:
            opened.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(AgentDefinitionStore, "_check_path", check_then_retire)
    monkeypatch.setattr(Path, "read_text", observe_read)
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: current)
    assert opened == []


@pytest.mark.parametrize("restore_grant", [False, True])
def test_run_history_stops_private_queries_after_workspace_revocation(
    definitions, monkeypatch, restore_grant
):
    action = request(action="list_agent_runs", workspace="own-project", agent_id="fixture-agent")
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    context = TurnContext.create(
        user_id=OWNER,
        scope="user",
        source="electron",
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permission"),
        identity_resolution="explicit",
        clock=lambda: 1_000_000,
    )
    with closing(AgentRunStore()) as runs:
        run = runs.start(
            replace(definition, lifecycle_status=AgentLifecycle.ACTIVE),
            context,
            workspace_scope=definition.workspace_scope,
        )
        runs.record_action(run, "tool_" + "a" * 32)

    queries = []
    read_columns = AgentRunStore._action_columns

    def revoke_after_schema(connection):
        columns = read_columns(connection)
        connection.set_trace_callback(queries.append)
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
        if restore_grant:
            set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
        return columns

    monkeypatch.setattr(AgentRunStore, "_action_columns", staticmethod(revoke_after_schema))
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: True)
    assert not any("agent_run_actions" in query for query in queries)
    if restore_grant:
        monkeypatch.setattr(AgentRunStore, "_action_columns", staticmethod(read_columns))
        assert manage_workspaces(action, visit_open=lambda: True)["runs"][0]["runId"] == run.run_id


def test_authenticated_owner_can_bootstrap_only_a_fresh_private_workspace(definitions):
    owner = "fixture-new-owner"
    scope = "private_" + "a" * 32
    bootstrap = request(owner, action="create_first_workspace", workspace=scope)
    assert manage_workspaces(request(owner))["workspaces"] == []
    with pytest.raises(PermissionError):
        manage_workspaces(request(owner, action="set", workspace=scope, allowed=True))
    with pytest.raises(ValueError):
        manage_workspaces(bootstrap)
    with pytest.raises(PermissionError):
        manage_workspaces(bootstrap, visit_open=lambda: False)
    with pytest.raises(ValueError):
        manage_workspaces({**bootstrap, "workspace": "other-project"}, visit_open=lambda: True)
    assert not read_agent_workspace_grants(owner)

    assert manage_workspaces(bootstrap, visit_open=lambda: True) == {
        "status": "workspace_created",
        "scope": scope,
    }
    assert manage_workspaces(
        {**bootstrap, "workspace": "private_" + "b" * 32}, visit_open=lambda: True
    ) == {"status": "workspace_conflict"}
    assert manage_workspaces(request(owner))["workspaces"] == [{"scope": scope, "allowed": True}]
    assert manage_workspaces(request(OTHER))["workspaces"] == [
        {"scope": "other-project", "allowed": False}
    ]
    assert not get_permissions(owner)
    draft = manage_workspaces(_new_agent_request(owner, workspace=scope), visit_open=lambda: True)[
        "draft"
    ]
    assert draft["scope"] == scope
    assert manage_workspaces(request(owner))["localAgents"] == []
    manage_workspaces(request(owner, action="set", workspace=scope, allowed=False))
    assert manage_workspaces(bootstrap, visit_open=lambda: True) == {"status": "workspace_conflict"}
    assert not read_agent_workspace_grants(owner)


def test_first_workspace_retirement_at_commit_rolls_back_the_grant(definitions, monkeypatch):
    owner = "fixture-new-owner"
    active = True
    open_db = permissions._open_db

    def observe_insert(sql):
        nonlocal active
        if "INSERT INTO agent_workspace_grants" in sql:
            active = False

    def traced_connection():
        connection = open_db()
        connection.set_trace_callback(observe_insert)
        return connection

    monkeypatch.setattr(permissions, "_open_db", traced_connection)
    with pytest.raises(PermissionError):
        manage_workspaces(
            request(owner, action="create_first_workspace", workspace="private_" + "a" * 32),
            visit_open=lambda: active,
        )
    assert not active
    assert not read_agent_workspace_grants(owner)


@pytest.mark.parametrize("retire_during_readback", [False, True])
def test_first_workspace_withholds_receipt_when_visit_ends_after_commit(
    definitions, monkeypatch, retire_during_readback
):
    owner = "fixture-new-owner"
    scope = "private_" + "a" * 32
    active = True
    readbacks = []
    create_grant = workspace_bridge.create_first_agent_workspace_grant

    def create_and_maybe_retire(*args, **kwargs):
        nonlocal active
        created = create_grant(*args, **kwargs)
        if not retire_during_readback:
            active = False
        return created

    def readback(user):
        nonlocal active
        readbacks.append(user)
        grants = read_agent_workspace_grants(user)
        active = False
        return grants

    monkeypatch.setattr(
        workspace_bridge, "create_first_agent_workspace_grant", create_and_maybe_retire
    )
    monkeypatch.setattr(workspace_bridge, "read_agent_workspace_grants", readback)
    with pytest.raises(PermissionError, match="visit is no longer current"):
        manage_workspaces(
            request(owner, action="create_first_workspace", workspace=scope),
            visit_open=lambda: active,
        )
    assert readbacks == ([owner] if retire_during_readback else [])
    assert read_agent_workspace_grants(owner) == frozenset({scope})
    assert not read_agent_workspace_grants(OTHER)


def test_first_workspace_retirement_after_path_check_stops_private_definition_open(
    definitions, monkeypatch
):
    path = definitions.path_for(OWNER, "fixture-agent")
    check_path = AgentDefinitionStore._check_path
    read_text = Path.read_text
    active = True
    definition_reads = []

    def retire_visit(store, candidate):
        nonlocal active
        check_path(store, candidate)
        if candidate == path:
            active = False

    def observe_read(candidate, *args, **kwargs):
        if candidate == path:
            definition_reads.append(candidate)
        return read_text(candidate, *args, **kwargs)

    monkeypatch.setattr(AgentDefinitionStore, "_check_path", retire_visit)
    monkeypatch.setattr(Path, "read_text", observe_read)
    try:
        result = manage_workspaces(
            request(action="create_first_workspace", workspace="private_" + "a" * 32),
            visit_open=lambda: active,
        )
    except PermissionError:
        result = None
    assert not active
    assert definition_reads == []
    assert result is None
    assert not read_agent_workspace_grants(OWNER)


def test_settings_workspace_read_stops_before_private_open_after_path_check(
    definitions, monkeypatch
):
    path = definitions.path_for(OWNER, "fixture-agent")
    check_path = AgentDefinitionStore._check_path
    read_text = Path.read_text
    active = True
    definition_reads = []

    def retire_visit(store, candidate):
        nonlocal active
        check_path(store, candidate)
        if candidate == path:
            active = False

    def observe_read(candidate, *args, **kwargs):
        if candidate == path:
            definition_reads.append(candidate)
        return read_text(candidate, *args, **kwargs)

    monkeypatch.setattr(AgentDefinitionStore, "_check_path", retire_visit)
    monkeypatch.setattr(Path, "read_text", observe_read)
    with pytest.raises(PermissionError):
        manage_workspaces(request(action="list_settings_workspaces"), visit_open=lambda: active)
    assert not active
    assert definition_reads == []


@pytest.mark.parametrize("retirement", ["visit_at_open", "visit_during_scan", "grant_during_scan"])
def test_settings_workspace_inventory_stops_enumerating_when_authority_ends(
    definitions, monkeypatch, retirement
):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(replace(definition, agent_id="second-agent"), actor_user_id=OWNER)
    workspace = "own-project"
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    payload = request(action="list_settings_workspaces", workspace=workspace)
    agents_dir = definitions.path_for(OWNER, "fixture-agent").parent
    scandir = file_transactions.os.scandir
    visited = []
    closed = False
    visit_open = True

    @contextmanager
    def observe_scandir(directory):
        nonlocal visit_open, closed
        with scandir(directory) as entries:
            if Path(directory) != agents_dir:
                yield entries
                return
            if retirement == "visit_at_open":
                visit_open = False

            def observed_entries():
                nonlocal visit_open
                for entry in entries:
                    visited.append(entry.name)
                    if len(visited) == 1:
                        if retirement == "visit_during_scan":
                            visit_open = False
                        if retirement == "grant_during_scan":
                            set_agent_workspace_grant(
                                OWNER, workspace, actor_user_id=OWNER, allowed=False
                            )
                            set_agent_workspace_grant(
                                OWNER, workspace, actor_user_id=OWNER, allowed=True
                            )
                    yield entry

            try:
                yield observed_entries()
            finally:
                closed = True

    with monkeypatch.context() as patch:
        patch.setattr(file_transactions.os, "scandir", observe_scandir)
        get = Mock(side_effect=AssertionError("Retired inventory opened a definition"))
        patch.setattr(AgentDefinitionStore, "get", get)
        with pytest.raises(PermissionError, match="no longer current|access is unavailable"):
            manage_workspaces(payload, visit_open=lambda: visit_open)
        get.assert_not_called()
    assert closed
    assert len(visited) == (0 if retirement == "visit_at_open" else 1)
    ready = manage_workspaces(payload, visit_open=lambda: True)
    assert [row["agentId"] for row in ready["draftAgents"]] == ["fixture-agent", "second-agent"]


def test_settings_inventory_requires_visit_and_rechecks_after_final_grant_read(
    definitions, monkeypatch
):
    payload = request(action="list_settings_workspaces")
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    with pytest.raises(ValueError):
        manage_workspaces(payload)
    ready = manage_workspaces(payload, visit_open=lambda: True)
    assert ready["workspaces"] == [{"scope": "own-project", "allowed": True}]
    assert [row["agentId"] for row in ready["draftAgents"]] == ["fixture-agent"]

    reads = []

    def grant_read(owner):
        assert owner == OWNER
        reads.append(owner)
        return read_agent_workspace_grants(owner)

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", grant_read
    )
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: len(reads) < 2)
    assert len(reads) == 2


@pytest.mark.parametrize("allowed", [True, False])
def test_settings_workspace_change_rolls_back_when_visit_ends_during_write(
    definitions, monkeypatch, allowed
):
    scope = "own-project"
    set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=not allowed)
    active = True
    retire_on_write = True
    open_db = permissions._open_db

    def observe_write(sql):
        nonlocal active
        if retire_on_write and sql.startswith(
            ("INSERT OR IGNORE INTO agent_workspace_grants", "DELETE FROM agent_workspace_grants")
        ):
            active = False

    def traced_connection():
        connection = open_db()
        connection.set_trace_callback(observe_write)
        return connection

    monkeypatch.setattr(permissions, "_open_db", traced_connection)
    payload = request(action="set_settings_workspace_access", workspace=scope, allowed=allowed)
    with pytest.raises(ValueError):
        manage_workspaces(payload)
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: active)
    assert not active
    assert (scope in read_agent_workspace_grants(OWNER)) is not allowed

    active = True
    retire_on_write = False
    assert manage_workspaces(payload, visit_open=lambda: active) == {
        "status": "workspace_access_saved",
        "scope": scope,
        "allowed": allowed,
    }
    assert (scope in read_agent_workspace_grants(OWNER)) is allowed


def test_parallel_first_workspace_requests_create_one_grant(definitions):
    owner = "fixture-new-owner"
    scopes = ["private_" + char * 32 for char in "ab"]

    def create(scope):
        return manage_workspaces(
            request(owner, action="create_first_workspace", workspace=scope),
            visit_open=lambda: True,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create, scopes))
    assert {item["status"] for item in results} == {"workspace_created", "workspace_conflict"}
    created = next(item["scope"] for item in results if item["status"] == "workspace_created")
    assert read_agent_workspace_grants(owner) == {created}


@pytest.mark.parametrize("loss", ["visit", "workspace"])
@pytest.mark.parametrize("action", ["get_agent_draft_text", "get_agent_note", "get_agent_revision"])
def test_private_definition_is_not_opened_after_access_ends(definitions, monkeypatch, loss, action):
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert draft is not None
    draft = replace(draft, memory_policy={"read_private_workspace": True})
    definitions.save(draft, actor_user_id=OWNER)
    target = definitions.path_for(OWNER, draft.agent_id)
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    current = True
    opened = []
    check_path = AgentDefinitionStore._check_path
    read_text = Path.read_text

    def check_then_retire(store, path):
        nonlocal current
        check_path(store, path)
        if path == target:
            if loss == "visit":
                current = False
            elif "own-project" in read_agent_workspace_grants(OWNER):
                set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)

    def track_open(path, *args, **kwargs):
        if path == target:
            opened.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(AgentDefinitionStore, "_check_path", check_then_retire)
    monkeypatch.setattr(Path, "read_text", track_open)
    expected = (
        {"expected_revision": definition_revision(draft)} if action != "get_agent_note" else {}
    )
    with pytest.raises(PermissionError):
        manage_workspaces(
            request(
                action=action,
                workspace="own-project",
                agent_id=draft.agent_id,
                **expected,
            ),
            visit_open=lambda: current,
        )
    assert opened == []


def test_agent_revision_preview_is_exact_owner_scoped_and_read_only(definitions):
    agent_id = "fixture-agent"
    agent = definitions.get(OWNER, agent_id, actor_user_id=OWNER)
    assert agent is not None
    agent = replace(
        agent,
        lifecycle_status=AgentLifecycle.PAUSED,
        memory_policy={"read_private_workspace": True},
    )
    definitions.save(agent, actor_user_id=OWNER)
    revision = definition_revision(agent)
    payload = request(
        action="get_agent_revision",
        workspace=agent.workspace_scope,
        agent_id=agent_id,
        expected_revision=revision,
    )

    def current_visit() -> bool:
        return True

    with pytest.raises(ValueError):
        manage_workspaces(payload)
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=current_visit)
    set_agent_workspace_grant(OWNER, agent.workspace_scope, actor_user_id=OWNER, allowed=True)
    assert manage_workspaces(payload, visit_open=current_visit) == {
        "status": "agent_revision_ready",
        "draft": {
            "agentId": agent_id,
            "scope": agent.workspace_scope,
            "name": agent.name,
            "revision": revision,
        },
        "lifecycle": "paused",
        "privateMemory": True,
        "workspaceGrantRevision": read_agent_workspace_grant_revision(OWNER, agent.workspace_scope),
    }
    assert manage_workspaces(
        {**payload, "expected_revision": "a" * 64}, visit_open=current_visit
    ) == {"status": "draft_conflict"}
    with pytest.raises(PermissionError):
        manage_workspaces({**payload, "user": OTHER}, visit_open=current_visit)
    set_agent_workspace_grant(OTHER, "other-project", actor_user_id=OTHER, allowed=True)
    assert manage_workspaces(
        {**payload, "user": OTHER, "workspace": "other-project"}, visit_open=current_visit
    ) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, agent_id, actor_user_id=OWNER) == agent


def test_owner_can_rename_only_the_reviewed_draft(definitions):
    assert manage_workspaces(request())["draftAgents"] == []
    result = manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = result["draftAgents"]
    assert set(draft) == {"agentId", "scope", "name", "revision"}
    original = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    update = {
        "action": "rename_agent_draft",
        "agent_id": draft["agentId"],
        "workspace": draft["scope"],
        "expected_revision": draft["revision"],
        "workspace_grant_revision": read_agent_workspace_grant_revision(OWNER, draft["scope"]),
        "name": "New draft name",
    }
    with pytest.raises(ValueError):
        manage_workspaces(request(**update))
    with pytest.raises(PermissionError):
        manage_workspaces(request(**update), visit_open=lambda: False)
    with pytest.raises(PermissionError):
        manage_workspaces(request(user=OTHER, **update), visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(request(**{**update, "name": "A\nB"}), visit_open=lambda: True)
    rename = manage_workspaces(request(**update), visit_open=lambda: True)
    assert rename["status"] == "draft_ready"
    assert rename["draft"]["name"] == "New draft name"
    assert rename["draft"]["revision"] != draft["revision"]
    assert manage_workspaces(request(**update), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    saved = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    assert saved == replace(original, name="New draft name", updated_at=saved.updated_at)
    assert definitions.get(OTHER, draft["agentId"], actor_user_id=OTHER).name == "Fixture"


def test_private_draft_text_updates_only_the_reviewed_field_and_revision(definitions):
    result = manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = result["draftAgents"]
    target = {
        "agent_id": draft["agentId"],
        "workspace": draft["scope"],
        "expected_revision": draft["revision"],
    }
    original = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    other = definitions.get(OTHER, draft["agentId"], actor_user_id=OTHER)
    preview = request(action="get_agent_draft_text", **target)
    with pytest.raises(ValueError):
        manage_workspaces(preview)
    with pytest.raises(PermissionError):
        manage_workspaces(preview, visit_open=lambda: False)
    assert manage_workspaces(preview, visit_open=lambda: True) == {
        "status": "draft_text_ready",
        "draft": draft,
        "workspaceGrantRevision": read_agent_workspace_grant_revision(OWNER, draft["scope"]),
        "purpose": original.purpose,
        "instructions": original.instructions,
        "wallSeconds": 60,
        "toolCalls": 8,
        "readRetries": 1,
        "privateMemory": False,
        "clockAllowed": False,
        "motionAllowed": False,
        "manualTrigger": False,
        "inboxNotice": False,
        "inputTokens": 4096,
        "outputTokens": 256,
    }
    update = reviewed_edit(
        action="set_agent_draft_text", field="purpose", text="New purpose", **target
    )
    with pytest.raises(PermissionError):
        manage_workspaces({**preview, "user": OTHER}, visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    with pytest.raises(ValueError):
        manage_workspaces({**update, "field": "model_policy"}, visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces({**update, "text": "Private\u2028text"}, visit_open=lambda: True)

    result = manage_workspaces(update, visit_open=lambda: True)
    saved = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    assert saved == replace(original, purpose="New purpose", updated_at=saved.updated_at)
    assert result["text"] == saved.purpose
    assert result["draft"]["revision"] != draft["revision"]
    assert manage_workspaces(preview, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert manage_workspaces(update, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OTHER, draft["agentId"], actor_user_id=OTHER) == other


def test_draft_wall_limit_requires_current_private_visit_and_preserves_other_limits(
    definitions, monkeypatch
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    original = replace(original, resource_policy={"max_tokens": 42})
    definitions.save(original, actor_user_id=OWNER)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    update = reviewed_edit(
        action="set_agent_draft_wall_limit",
        agent_id=original.agent_id,
        workspace=original.workspace_scope,
        expected_revision=definition_revision(original),
        seconds=18,
    )
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(PermissionError):
        manage_workspaces({**update, "user": OTHER}, visit_open=lambda: True)
    for invalid in (True, 18.0, 0, 301, "18"):
        with pytest.raises(ValueError):
            manage_workspaces({**update, "seconds": invalid}, visit_open=lambda: True)

    open_visit = True

    def retire_before_write(path, text, *, before_replace):
        nonlocal open_visit
        open_visit = False
        return file_transactions.atomic_write_text(path, text, before_replace=before_replace)

    with monkeypatch.context() as patch:
        patch.setattr("rex.agents.store.atomic_write_text", retire_before_write)
        assert manage_workspaces(update, visit_open=lambda: open_visit) == {
            "status": "draft_conflict"
        }
        assert definitions.get(OWNER, original.agent_id, actor_user_id=OWNER) == original

    result = manage_workspaces(update, visit_open=lambda: True)
    saved = definitions.get(OWNER, original.agent_id, actor_user_id=OWNER)
    assert result["status"] == "draft_wall_limit_saved"
    assert result["wallSeconds"] == 18
    assert result["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(
        original,
        resource_policy={"max_tokens": 42, "max_wall_seconds": 18},
        updated_at=saved.updated_at,
    )
    assert manage_workspaces(update, visit_open=lambda: True) == {"status": "draft_conflict"}
    preview = request(
        action="get_agent_draft_text",
        agent_id=original.agent_id,
        workspace=original.workspace_scope,
        expected_revision=definition_revision(saved),
    )
    assert manage_workspaces(preview, visit_open=lambda: True)["wallSeconds"] == 18
    assert definitions.get(OTHER, original.agent_id, actor_user_id=OTHER).resource_policy == {}


def test_draft_tool_limit_edits_only_the_exact_owner_draft(definitions, monkeypatch):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    original = replace(original, resource_policy={"max_wall_seconds": 18, "max_tool_calls": 65})
    definitions.save(original, actor_user_id=OWNER)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    target = {
        "agent_id": original.agent_id,
        "workspace": original.workspace_scope,
        "expected_revision": definition_revision(original),
    }
    preview = request(action="get_agent_draft_text", **target)
    assert manage_workspaces(preview, visit_open=lambda: True)["toolCalls"] is None
    update = reviewed_edit(action="set_agent_draft_tool_limit", tool_calls=0, **target)
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(PermissionError):
        manage_workspaces({**update, "user": OTHER}, visit_open=lambda: True)
    for invalid in (True, 0.0, -1, 65, "0"):
        with pytest.raises(ValueError):
            manage_workspaces({**update, "tool_calls": invalid}, visit_open=lambda: True)

    def retire_during_save(path, text, *, before_replace):
        nonlocal current
        current = False
        return file_transactions.atomic_write_text(path, text, before_replace=before_replace)

    current = True
    with monkeypatch.context() as patch:
        patch.setattr("rex.agents.store.atomic_write_text", retire_during_save)
        assert manage_workspaces(update, visit_open=lambda: current) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, original.agent_id, actor_user_id=OWNER) == original

    result = manage_workspaces(update, visit_open=lambda: True)
    saved = definitions.get(OWNER, original.agent_id, actor_user_id=OWNER)
    assert result["status"] == "draft_tool_limit_saved"
    assert result["toolCalls"] == 0
    assert result["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(
        original,
        resource_policy={"max_wall_seconds": 18, "max_tool_calls": 0},
        updated_at=saved.updated_at,
    )
    assert manage_workspaces(update, visit_open=lambda: True) == {"status": "draft_conflict"}
    current = manage_workspaces(
        {**preview, "expected_revision": definition_revision(saved)}, visit_open=lambda: True
    )
    assert current["toolCalls"] == 0
    assert definitions.get(OTHER, original.agent_id, actor_user_id=OTHER).resource_policy == {}


@pytest.mark.parametrize(
    ("field", "key", "maximum"),
    [("inputTokens", "max_input_tokens", 32768), ("outputTokens", "max_tokens", 4096)],
)
def test_draft_token_limit_updates_only_the_confirmed_budget(definitions, field, key, maximum):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    policy = {"max_wall_seconds": 18, "max_input_tokens": 256, "max_tokens": 32}
    original = replace(original, resource_policy=policy)
    definitions.save(original, actor_user_id=OWNER)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    target = {
        "agent_id": original.agent_id,
        "workspace": original.workspace_scope,
        "expected_revision": definition_revision(original),
    }
    update = reviewed_edit(action="set_agent_draft_token_limit", field=field, tokens=0, **target)
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    with pytest.raises(PermissionError):
        manage_workspaces({**update, "user": OTHER}, visit_open=lambda: True)
    for invalid in (-1, maximum + 1, 1.5, True, "12"):
        with pytest.raises(ValueError):
            manage_workspaces({**update, "tokens": invalid}, visit_open=lambda: True)
    for invalid_field in ("toolCalls", [field]):
        with pytest.raises(ValueError):
            manage_workspaces({**update, "field": invalid_field}, visit_open=lambda: True)

    receipt = manage_workspaces(update, visit_open=lambda: True)
    saved = definitions.get(OWNER, original.agent_id, actor_user_id=OWNER)
    assert receipt["status"] == "draft_token_limit_saved"
    assert receipt[field] == 0
    assert receipt["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(
        original, resource_policy={**policy, key: 0}, updated_at=saved.updated_at
    )
    assert getattr(resolve_agent_limits(saved), key) == 0
    assert manage_workspaces(update, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OTHER, original.agent_id, actor_user_id=OTHER).resource_policy == {}


def test_draft_read_retry_limit_is_owner_confirmed_and_used_by_runtime(definitions):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    target = {
        "agent_id": original.agent_id,
        "workspace": original.workspace_scope,
        "expected_revision": definition_revision(original),
    }
    preview = request(action="get_agent_draft_text", **target)
    assert manage_workspaces(preview, visit_open=lambda: True)["readRetries"] == 1
    update = reviewed_edit(action="set_agent_draft_read_retry_limit", read_retries=0, **target)
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    with pytest.raises(PermissionError):
        manage_workspaces({**update, "user": OTHER}, visit_open=lambda: True)
    for invalid in (-1, 2, 0.5, True, "0"):
        with pytest.raises(ValueError):
            manage_workspaces({**update, "read_retries": invalid}, visit_open=lambda: True)

    receipt = manage_workspaces(update, visit_open=lambda: True)
    saved = definitions.get(OWNER, original.agent_id, actor_user_id=OWNER)
    assert receipt["status"] == "draft_read_retry_limit_saved"
    assert receipt["readRetries"] == 0
    assert receipt["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(
        original, retry_policy={"max_read_retries": 0}, updated_at=saved.updated_at
    )
    assert resolve_agent_limits(saved).max_read_retries == 0
    assert manage_workspaces(update, visit_open=lambda: True) == {"status": "draft_conflict"}
    updated_preview = manage_workspaces(
        {**preview, "expected_revision": definition_revision(saved)}, visit_open=lambda: True
    )
    assert updated_preview["readRetries"] == 0
    assert definitions.get(OTHER, original.agent_id, actor_user_id=OTHER).retry_policy == {}


def test_private_memory_opt_in_updates_only_the_exact_owner_draft(definitions):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, original.workspace_scope, actor_user_id=OWNER, allowed=True)

    def live():
        return True

    target = {
        "agent_id": original.agent_id,
        "workspace": original.workspace_scope,
        "expected_revision": definition_revision(original),
    }
    preview = request(action="get_agent_draft_text", **target)
    assert manage_workspaces(preview, visit_open=live)["privateMemory"] is False
    update = reviewed_edit(action="set_agent_draft_private_memory", allowed=True, **target)
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(ValueError):
        manage_workspaces({**update, "allowed": 1}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    set_agent_workspace_grant(OTHER, original.workspace_scope, actor_user_id=OTHER, allowed=True)
    assert manage_workspaces({**update, "user": OTHER}, visit_open=live) == {
        "status": "draft_conflict"
    }

    receipt = manage_workspaces(update, visit_open=live)
    saved = definitions.get(OWNER, original.agent_id, actor_user_id=OWNER)
    assert receipt["status"] == "draft_private_memory_saved"
    assert receipt["privateMemory"] is True
    assert receipt["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(
        original, memory_policy={"read_private_workspace": True}, updated_at=saved.updated_at
    )
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}

    disable = {**update, "expected_revision": definition_revision(saved), "allowed": False}
    assert manage_workspaces(disable, visit_open=live)["privateMemory"] is False
    assert definitions.get(OWNER, original.agent_id, actor_user_id=OWNER).memory_policy == {}
    assert definitions.get(OTHER, original.agent_id, actor_user_id=OTHER).memory_policy == {}


def test_private_memory_opt_in_preserves_unsupported_legacy_policy(definitions):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    legacy = definitions.save(
        replace(original, memory_policy={"read_private_workspace": 1}), actor_user_id=OWNER
    )
    set_agent_workspace_grant(OWNER, legacy.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": legacy.agent_id,
        "workspace": legacy.workspace_scope,
        "expected_revision": definition_revision(legacy),
    }
    preview = request(action="get_agent_draft_text", **target)
    assert manage_workspaces(preview, visit_open=lambda: True)["privateMemory"] is None
    update = reviewed_edit(action="set_agent_draft_private_memory", allowed=True, **target)
    assert manage_workspaces(update, visit_open=lambda: True) == {
        "status": "draft_validation_blocked"
    }
    assert definitions.get(OWNER, legacy.agent_id, actor_user_id=OWNER).memory_policy == {
        "read_private_workspace": 1
    }


@pytest.mark.parametrize(
    "capability,kind", [("time_now", "clock"), ("device.capabilities", "motion")]
)
def test_capability_access_edits_the_exact_draft_and_preserves_other_rules(
    definitions, capability, kind
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    other_rules = ({"capability_id": "timekeeping_read", "effect": "deny"},)
    original = definitions.save(
        replace(original, capability_bindings=other_rules), actor_user_id=OWNER
    )
    set_agent_workspace_grant(OWNER, original.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": original.agent_id,
        "workspace": original.workspace_scope,
        "expected_revision": definition_revision(original),
    }
    preview = request(action="get_agent_draft_text", **target)
    field = f"{kind}Allowed"
    update = reviewed_edit(action=f"set_agent_draft_{kind}", allowed=True, **target)

    def live():
        return True

    assert manage_workspaces(preview, visit_open=live)[field] is False
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(ValueError):
        manage_workspaces({**update, "allowed": 1}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    set_agent_workspace_grant(OTHER, original.workspace_scope, actor_user_id=OTHER, allowed=True)
    assert manage_workspaces({**update, "user": OTHER}, visit_open=live) == {
        "status": "draft_conflict"
    }

    receipt = manage_workspaces(update, visit_open=live)
    saved = definitions.get(OWNER, original.agent_id, actor_user_id=OWNER)
    assert receipt["status"] == f"draft_{kind}_saved"
    assert receipt[field] is True
    assert receipt["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(
        original,
        capability_bindings=other_rules + ({"capability_id": capability, "effect": "allow"},),
        updated_at=saved.updated_at,
    )
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}
    disable = {**update, "expected_revision": definition_revision(saved), "allowed": False}
    assert manage_workspaces(disable, visit_open=live)[field] is False
    assert definitions.get(OWNER, original.agent_id, actor_user_id=OWNER).capability_bindings == (
        other_rules
    )


@pytest.mark.parametrize(
    "rule",
    [
        {"capability_id": "time_now", "effect": "deny"},
        {"capability_id": "time_now", "effect": "allow", "requires_approval": True},
    ],
)
@pytest.mark.parametrize(
    "capability,kind", [("time_now", "clock"), ("device.capabilities", "motion")]
)
def test_capability_editor_preserves_existing_restrictive_rules(
    definitions, rule, capability, kind
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    rule = {**rule, "capability_id": capability}
    legacy = definitions.save(replace(original, capability_bindings=(rule,)), actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, legacy.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": legacy.agent_id,
        "workspace": legacy.workspace_scope,
        "expected_revision": definition_revision(legacy),
    }
    preview = request(action="get_agent_draft_text", **target)
    assert manage_workspaces(preview, visit_open=lambda: True)[f"{kind}Allowed"] is None
    update = reviewed_edit(action=f"set_agent_draft_{kind}", allowed=True, **target)
    assert manage_workspaces(update, visit_open=lambda: True) == {
        "status": "draft_validation_blocked"
    }
    assert definitions.get(OWNER, legacy.agent_id, actor_user_id=OWNER) == legacy


@pytest.mark.parametrize(
    "other_rules", [(), ({"capability_id": "retired_tool", "effect": "allow"},)]
)
def test_remove_draft_capability_preserves_deny_rules_and_other_allowances(
    definitions, other_rules
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    clock = {"capability_id": "time_now", "effect": "allow"}
    timing = {"capability_id": "timekeeping_read", "effect": "allow"}
    deny = {**timing, "effect": "deny"}
    draft = definitions.save(
        replace(
            original,
            capability_bindings=(
                timing,
                clock,
                deny,
                {**timing, "requires_approval": True},
                *other_rules,
            ),
        ),
        actor_user_id=OWNER,
    )
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": draft.agent_id,
        "workspace": draft.workspace_scope,
        "expected_revision": definition_revision(draft),
    }
    preview = request(action="inspect_agent_draft_references", **target)
    update = reviewed_edit(
        action="remove_agent_draft_capability", capability_id="timekeeping_read", **target
    )

    def live():
        return True

    checked = manage_workspaces(preview, visit_open=live)
    assert checked["capabilities"] == ("unknown_capability" if other_rules else "resolved")
    assert checked["removableCapabilities"] == [
        "time_now",
        "timekeeping_read",
    ]
    with pytest.raises(ValueError):
        manage_workspaces(update)
    with pytest.raises(ValueError):
        manage_workspaces({**update, "capability_id": "timekeeping_read\n"}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    set_agent_workspace_grant(OTHER, draft.workspace_scope, actor_user_id=OTHER, allowed=True)
    assert manage_workspaces({**update, "user": OTHER}, visit_open=live) == {
        "status": "draft_conflict"
    }
    assert manage_workspaces({**update, "capability_id": "unknown"}, visit_open=live) == {
        "status": "draft_validation_blocked"
    }
    if other_rules:
        assert manage_workspaces({**update, "capability_id": "retired_tool"}, visit_open=live) == {
            "status": "draft_validation_blocked"
        }
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft

    saved = manage_workspaces(update, visit_open=live)
    current = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert saved["status"] == "draft_capability_removed"
    assert saved["capabilityId"] == "timekeeping_read"
    assert saved["draft"]["revision"] == definition_revision(current)
    assert current == replace(
        draft, capability_bindings=(clock, deny, *other_rules), updated_at=current.updated_at
    )
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}
    assert manage_workspaces(
        {**update, "expected_revision": definition_revision(current)}, visit_open=live
    ) == {"status": "draft_validation_blocked"}


def test_remove_unknown_draft_allowances_is_bound_to_exact_review(definitions, monkeypatch):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    unknown = {"capability_id": "private-retired-reference", "effect": "allow"}
    deny = {**unknown, "effect": "deny"}
    clock = {"capability_id": "time_now", "effect": "allow"}
    draft = definitions.save(
        replace(
            original,
            capability_bindings=(unknown, deny, clock, {**unknown, "requires_approval": True}),
        ),
        actor_user_id=OWNER,
    )
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": draft.agent_id,
        "workspace": draft.workspace_scope,
        "expected_revision": definition_revision(draft),
    }

    def live():
        return True

    preview = request(action="inspect_agent_draft_references", **target)
    checked = manage_workspaces(preview, visit_open=live)
    assert checked["capabilities"] == "unknown_capability"
    assert checked["removableCapabilities"] == ["time_now"]
    assert checked["unknownAllowances"]["count"] == 2
    assert unknown["capability_id"] not in json.dumps(checked)
    update = request(
        action="remove_unknown_agent_draft_allowances",
        reviewed_allowances=checked["unknownAllowances"]["digest"],
        workspace_grant_revision=checked["workspaceGrantRevision"],
        **target,
    )
    assert manage_workspaces({**update, "reviewed_allowances": "0" * 64}, visit_open=live) == {
        "status": "draft_conflict"
    }
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    registered = get_default_registry().capability_registry
    changed = False

    def lookup(capability_id):
        if changed and capability_id == unknown["capability_id"]:
            return registered.get("time_now")
        return registered.get(capability_id)

    def change_registry_before_replace(*args, **kwargs):
        nonlocal changed
        changed = True
        return write(*args, **kwargs)

    write = agent_store.atomic_write_text
    with monkeypatch.context() as patch:
        patch.setattr(
            "rex.tools.registry.get_default_registry",
            lambda: SimpleNamespace(capability_registry=SimpleNamespace(get=lookup)),
        )
        patch.setattr(agent_store, "atomic_write_text", change_registry_before_replace)
        assert manage_workspaces(update, visit_open=live) == {"status": "draft_validation_blocked"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft
    saved = manage_workspaces(update, visit_open=live)
    current = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert saved == {
        "status": "draft_unknown_allowances_removed",
        "draft": {**checked["draft"], "revision": definition_revision(current)},
        "removedCount": 2,
    }
    assert current == replace(
        draft, capability_bindings=(deny, clock), updated_at=current.updated_at
    )
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}
    after = manage_workspaces(
        {**preview, "expected_revision": definition_revision(current)}, visit_open=live
    )
    assert after["capabilities"] == "unknown_capability"
    assert "unknownAllowances" not in after


@pytest.mark.parametrize("binding", ["allow", "deny", "approval", "none"])
def test_add_private_draft_procedure_requires_exact_review_and_current_authority(
    definitions, monkeypatch, binding
):
    from rex.permissions import grant_permission, revoke_permission

    card = Capability(
        name="time_now",
        description="Synthetic clock",
        procedure_version="1",
        required_permissions=("computer_control",),
    )
    registry = CapabilityRegistry()
    registry.register(card)
    monkeypatch.setattr(
        "rex.tools.registry.get_default_registry",
        lambda: SimpleNamespace(capability_registry=registry),
    )
    fingerprint = procedure_dependency_fingerprint([card])
    assert fingerprint is not None
    name = "Private fixture procedure"
    procedure = seed_verified_procedure(
        ProceduralMemory(),
        lifecycle_from_legacy_status("verified", action_id="fixture-action"),
        ProcedureDefinition(
            name=name,
            capabilities=(card.id,),
            steps=(card.id,),
            version="v1",
            dependency_fingerprint=fingerprint,
        ),
        owner_id=OWNER,
        scope=ProcedureScope.USER,
    )
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert original is not None
    bindings = (
        ()
        if binding == "none"
        else (
            {
                "capability_id": card.id,
                "effect": "allow",
                "requires_approval": binding == "approval",
            },
        )
    )
    if binding == "deny":
        bindings += ({"capability_id": card.id, "effect": "deny", "requires_approval": False},)
    other_reference = "proc_000000000000000000000000@older"
    draft = definitions.save(
        replace(original, capability_bindings=bindings, skill_refs=(other_reference,)),
        actor_user_id=OWNER,
    )
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": draft.agent_id,
        "workspace": draft.workspace_scope,
        "expected_revision": definition_revision(draft),
        "procedure_name": name,
    }
    preview = request(action="get_agent_draft_procedure", **target)

    def live():
        return True

    assert manage_workspaces(preview, visit_open=live) == {"status": "draft_procedure_unavailable"}
    grant_permission(OWNER, "computer_control")
    checked = manage_workspaces(preview, visit_open=live)
    if binding != "allow":
        assert checked == {"status": "draft_procedure_unavailable"}
        return
    assert checked["status"] == "draft_procedure_ready"
    assert checked["procedureVersion"] == "v1"
    assert procedure.procedure_id not in json.dumps(checked)
    with monkeypatch.context() as patch:
        patch.setattr(
            ProceduralMemory,
            "read_context_entries",
            lambda *_args, **_kwargs: (procedure, procedure.model_copy(update={"version": "v2"})),
        )
        assert manage_workspaces(preview, visit_open=live) == {
            "status": "draft_procedure_unavailable"
        }
    update = request(
        action="add_agent_draft_procedure",
        reviewed_procedure=checked["reviewDigest"],
        workspace_grant_revision=checked["workspaceGrantRevision"],
        **target,
    )
    assert manage_workspaces({**update, "reviewed_procedure": "0" * 64}, visit_open=live) == {
        "status": "draft_conflict"
    }
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)
    write = agent_store.atomic_write_text

    def withdraw_permission_before_replace(*args, **kwargs):
        revoke_permission(OWNER, "computer_control")
        return write(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(agent_store, "atomic_write_text", withdraw_permission_before_replace)
        assert manage_workspaces(update, visit_open=live) == {"status": "draft_validation_blocked"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft
    grant_permission(OWNER, "computer_control")
    receipt = manage_workspaces(update, visit_open=live)
    current = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert current == replace(
        draft,
        skill_refs=(other_reference, f"{procedure.procedure_id}@v1"),
        updated_at=current.updated_at,
    )
    assert receipt == {
        "status": "draft_procedure_added",
        "reviewDigest": checked["reviewDigest"],
        "draft": {**checked["draft"], "revision": definition_revision(current)},
    }
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}
    assert manage_workspaces(
        {**preview, "expected_revision": definition_revision(current)}, visit_open=live
    ) == {"status": "draft_procedure_unavailable"}

    unlink_target = {**target, "expected_revision": definition_revision(current)}
    unlink_preview = request(action="get_agent_draft_procedure_removal", **unlink_target)
    assert manage_workspaces(
        {**unlink_preview, "procedure_name": "Unlinked procedure"}, visit_open=live
    ) == {"status": "draft_procedure_unavailable"}
    revoke_permission(OWNER, "computer_control")
    removal = manage_workspaces(unlink_preview, visit_open=live)
    assert removal["status"] == "draft_procedure_removal_ready"
    assert removal["procedureVersion"] == "v1"
    assert procedure.procedure_id not in json.dumps(removal)
    unlink = request(
        action="remove_agent_draft_procedure",
        reviewed_procedure=removal["reviewDigest"],
        workspace_grant_revision=removal["workspaceGrantRevision"],
        **unlink_target,
    )
    assert manage_workspaces(
        {**unlink, "reviewed_procedure": checked["reviewDigest"]}, visit_open=live
    ) == {"status": "draft_conflict"}
    with pytest.raises(PermissionError):
        manage_workspaces(unlink, visit_open=lambda: False)

    def withdraw_workspace_before_replace(*args, **kwargs):
        set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False)
        return write(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(agent_store, "atomic_write_text", withdraw_workspace_before_replace)
        assert manage_workspaces(unlink, visit_open=live) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == current
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=True)
    memory = ProceduralMemory()
    memory.revoke(procedure.procedure_id, requester_user_id=OWNER)
    before = memory.list(requester_user_id=OWNER)
    assert manage_workspaces(unlink, visit_open=live) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == current
    refreshed = manage_workspaces(unlink_preview, visit_open=live)
    assert refreshed["reviewDigest"] == removal["reviewDigest"]
    assert refreshed["workspaceGrantRevision"] != removal["workspaceGrantRevision"]
    removed = manage_workspaces(
        {**unlink, "workspace_grant_revision": refreshed["workspaceGrantRevision"]}, visit_open=live
    )
    unlinked = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert unlinked == replace(draft, updated_at=unlinked.updated_at)
    assert removed == {
        "status": "draft_procedure_removed",
        "reviewDigest": removal["reviewDigest"],
        "draft": {**removal["draft"], "revision": definition_revision(unlinked)},
    }
    assert memory.list(requester_user_id=OWNER) == before
    assert manage_workspaces(unlink, visit_open=live) == {"status": "draft_conflict"}


def test_remove_obsolete_draft_procedures_preserves_stored_versions_and_bindings(
    definitions, monkeypatch
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    memory = ProceduralMemory()
    procedure = seed_verified_procedure(
        memory,
        lifecycle_from_legacy_status("verified", action_id="fixture-action"),
        ProcedureDefinition(
            name="Private fixture procedure",
            description="Synthetic private procedure",
            capabilities=("time_now",),
            steps=("time_now",),
            version="v1",
            dependency_fingerprint="fixture-v1",
        ),
        owner_id=OWNER,
        scope=ProcedureScope.USER,
    )
    memory.revoke(procedure.procedure_id, requester_user_id=OWNER)
    retained = f"{procedure.procedure_id}@v1"
    missing = f"{procedure.procedure_id}@v2"
    invalid = "retired-private-procedure"
    draft = definitions.save(
        replace(
            original,
            skill_refs=(missing, retained, invalid),
            capability_bindings=({"capability_id": "time_now", "effect": "deny"},),
        ),
        actor_user_id=OWNER,
    )
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": draft.agent_id,
        "workspace": draft.workspace_scope,
        "expected_revision": definition_revision(draft),
    }

    def live():
        return True

    preview = request(action="inspect_agent_draft_references", **target)
    checked = manage_workspaces(preview, visit_open=live)
    assert checked["capabilities"] == "deny_only"
    assert checked["obsoleteProcedures"]["count"] == 2
    assert all(ref not in json.dumps(checked) for ref in draft.skill_refs)
    update = request(
        action="remove_obsolete_agent_draft_procedures",
        reviewed_procedures=checked["obsoleteProcedures"]["digest"],
        workspace_grant_revision=checked["workspaceGrantRevision"],
        **target,
    )
    assert manage_workspaces({**update, "reviewed_procedures": "0" * 64}, visit_open=live) == {
        "status": "draft_conflict"
    }
    with pytest.raises(PermissionError):
        manage_workspaces(update, visit_open=lambda: False)

    write = agent_store.atomic_write_text
    read_versions = ProceduralMemory.read_private_reference_versions

    def restore_reference_before_replace(*args, **kwargs):
        patch.setattr(
            ProceduralMemory,
            "read_private_reference_versions",
            lambda self, *, user_id, can_read=None: read_versions(
                self, user_id=user_id, can_read=can_read
            )
            | {(procedure.procedure_id, "v2")},
        )
        return write(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(agent_store, "atomic_write_text", restore_reference_before_replace)
        assert manage_workspaces(update, visit_open=live) == {"status": "draft_validation_blocked"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft

    saved = manage_workspaces(update, visit_open=live)
    current = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert saved == {
        "status": "draft_obsolete_procedures_removed",
        "draft": {**checked["draft"], "revision": definition_revision(current)},
        "removedCount": 2,
    }
    assert current == replace(draft, skill_refs=(retained,), updated_at=current.updated_at)
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}
    after = manage_workspaces(
        {**preview, "expected_revision": definition_revision(current)}, visit_open=live
    )
    assert after["skills"] == "unavailable"
    assert "obsoleteProcedures" not in after


def test_private_draft_text_read_and_save_recheck_authority(definitions, monkeypatch):
    result = manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = result["draftAgents"]
    target = {
        "agent_id": draft["agentId"],
        "workspace": draft["scope"],
        "expected_revision": draft["revision"],
    }
    original = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    grant = read_agent_workspace_grant_revision(OWNER, draft["scope"])
    grants = iter([grant, None])
    monkeypatch.setattr(
        workspace_bridge, "read_agent_workspace_grant_revision", lambda _owner, _scope: next(grants)
    )
    with pytest.raises(PermissionError):
        manage_workspaces(request(action="get_agent_draft_text", **target), visit_open=lambda: True)

    def revoke_before_write(path, text, *, before_replace):
        nonlocal grant
        grant = None
        return file_transactions.atomic_write_text(path, text, before_replace=before_replace)

    monkeypatch.setattr(
        workspace_bridge, "read_agent_workspace_grant_revision", lambda _owner, _scope: grant
    )
    monkeypatch.setattr("rex.agents.store.atomic_write_text", revoke_before_write)
    assert manage_workspaces(
        request(
            action="set_agent_draft_text",
            field="instructions",
            text="Changed",
            workspace_grant_revision=grant,
            **target,
        ),
        visit_open=lambda: True,
    ) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER) == original


def test_private_draft_text_withholds_a_replaced_revision(definitions, monkeypatch):
    result = manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = result["draftAgents"]
    original_get = AgentDefinitionStore.get
    replaced = False

    def get_and_replace(store, owner, agent_id, *, actor_user_id, require_current_access=None):
        nonlocal replaced
        current = original_get(
            store,
            owner,
            agent_id,
            actor_user_id=actor_user_id,
            require_current_access=require_current_access,
        )
        if owner == OWNER and not replaced:
            replaced = True
            definitions.save_draft(
                replace(current, instructions="Replacement instructions"),
                actor_user_id=OWNER,
                expected_revision=draft["revision"],
                authorize=lambda: True,
            )
        return current

    monkeypatch.setattr(AgentDefinitionStore, "get", get_and_replace)
    payload = request(
        action="get_agent_draft_text",
        agent_id=draft["agentId"],
        workspace=draft["scope"],
        expected_revision=draft["revision"],
    )
    assert manage_workspaces(payload, visit_open=lambda: True) == {"status": "draft_conflict"}
    current = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    preview = manage_workspaces(
        {**payload, "expected_revision": definition_revision(current)}, visit_open=lambda: True
    )
    assert preview["instructions"] == "Replacement instructions"


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("rename_agent_draft", {"name": "Reviewed name"}),
        ("set_agent_draft_text", {"field": "purpose", "text": "Reviewed purpose"}),
        ("set_agent_draft_wall_limit", {"seconds": 18}),
        ("set_agent_draft_private_memory", {"allowed": True}),
    ],
)
def test_draft_edit_withholds_a_receipt_when_replaced_during_audit(
    definitions, monkeypatch, action, fields
):
    result = manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = result["draftAgents"]

    def replace_during_audit(owner, _action, _outcome):
        current = definitions.get(owner, draft["agentId"], actor_user_id=owner)
        assert definition_revision(current) != draft["revision"]
        definitions.save_draft(
            replace(current, instructions="Newer instructions"),
            actor_user_id=owner,
            expected_revision=definition_revision(current),
            authorize=lambda: True,
        )

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge._audit_change", replace_during_audit)
    payload = reviewed_edit(
        action=action,
        agent_id=draft["agentId"],
        workspace=draft["scope"],
        expected_revision=draft["revision"],
        **fields,
    )
    assert manage_workspaces(payload, visit_open=lambda: True) == {"status": "draft_conflict"}
    current = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    assert current.instructions == "Newer instructions"


NEW_AGENT = {
    "action": "create_agent_draft",
    "agent_id": "agent_4f6d1ae227a34bd9b8de231a950b72c1",
    "workspace": "own-project",
    "name": "Reading assistant",
    "purpose": "Summarize saved documents",
    "instructions": "Use clear, short sentences.",
}


def _new_agent_request(owner=OWNER, *, workspace=NEW_AGENT["workspace"]):
    return request(
        owner,
        **{**NEW_AGENT, "workspace": workspace},
        workspace_grant_revision=read_agent_workspace_grant_revision(owner, workspace),
    )


CLONE_ID = "agent_9a1b6f0c2d3e4f5a6b7c8d9e0f1a2b3c"


def _approved_source(definitions):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    return definitions.save(
        replace(
            original,
            lifecycle_status=AgentLifecycle.APPROVED,
            model_policy={
                "allowed_providers": ["transformers"],
                "allowed_models": ["fixture/local-model"],
            },
            delegation_policy={"allowed_targets": [CLONE_ID]},
            resource_policy={"max_tool_calls": 3, "max_wall_seconds": 45},
            retry_policy={"max_read_retries": 1},
        ),
        actor_user_id=OWNER,
    )


def _clone_request(source, **overrides):
    return request(
        action="clone_agent_draft",
        agent_id=source.agent_id,
        workspace=source.workspace_scope,
        expected_revision=definition_revision(source),
        workspace_grant_revision=read_agent_workspace_grant_revision(OWNER, source.workspace_scope),
        new_agent_id=CLONE_ID,
        name="Fixture variant",
        **overrides,
    )


def test_clone_copies_text_and_limits_into_an_inert_draft(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    source = _approved_source(definitions)
    source_path = definitions.path_for(OWNER, source.agent_id)
    original_write = agent_store.atomic_write_text

    def write_with_source_lock(path, text, *, before_replace):
        def check_locks():
            assert file_transactions.holds_file_transaction(source_path)
            assert file_transactions.holds_file_transaction(path)
            before_replace()

        original_write(path, text, before_replace=check_locks)

    monkeypatch.setattr(agent_store, "atomic_write_text", write_with_source_lock)

    result = manage_workspaces(_clone_request(source), visit_open=lambda: True)

    clone = definitions.get(OWNER, CLONE_ID, actor_user_id=OWNER)
    assert result == {
        "status": "draft_ready",
        "draft": {
            "agentId": CLONE_ID,
            "scope": "own-project",
            "revision": definition_revision(clone),
            "name": "Fixture variant",
        },
    }
    assert clone.lifecycle_status is AgentLifecycle.DRAFT
    assert clone.owner_user_id == OWNER
    assert (clone.purpose, clone.instructions) == (source.purpose, source.instructions)
    assert clone.resource_policy == {"max_tool_calls": 3, "max_wall_seconds": 45}
    assert clone.retry_policy == {"max_read_retries": 1}
    # Nothing that carries authority is copied; the clone must be chosen and approved anew.
    assert not any(
        (
            clone.model_policy,
            clone.capability_bindings,
            clone.trigger_definitions,
            clone.memory_policy,
            clone.delegation_policy,
            clone.skill_refs,
        )
    )
    assert definitions.get(OWNER, source.agent_id, actor_user_id=OWNER) == source
    assert manage_workspaces(_clone_request(source), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }


def test_clone_refuses_other_owners_stale_archived_and_unvisited_sources(definitions):
    source = _approved_source(definitions)
    with pytest.raises(PermissionError):
        manage_workspaces(_clone_request(source), visit_open=lambda: True)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    with pytest.raises(ValueError):
        manage_workspaces(_clone_request(source))
    with pytest.raises(PermissionError):
        manage_workspaces(_clone_request(source), visit_open=lambda: False)
    with pytest.raises(PermissionError):
        manage_workspaces(_clone_request(source, user=OTHER), visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(
            {**_clone_request(source), "new_agent_id": "fixture-agent"}, visit_open=lambda: True
        )
    with pytest.raises(ValueError):
        manage_workspaces({**_clone_request(source), "purpose": "extra"}, visit_open=lambda: True)

    stale = {**_clone_request(source), "expected_revision": "0" * 64}
    assert manage_workspaces(stale, visit_open=lambda: True) == {"status": "draft_conflict"}
    archived = definitions.save(
        replace(source, lifecycle_status=AgentLifecycle.ARCHIVED), actor_user_id=OWNER
    )
    assert manage_workspaces(_clone_request(archived), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    assert definitions.get(OWNER, CLONE_ID, actor_user_id=OWNER) is None


def test_clone_refuses_source_changed_after_the_reviewed_read(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    source = _approved_source(definitions)
    original_get = AgentDefinitionStore.get
    source_changed = False

    def get_and_archive(store, owner_user_id, agent_id, **kwargs):
        nonlocal source_changed
        current = original_get(store, owner_user_id, agent_id, **kwargs)
        if agent_id == source.agent_id and not source_changed:
            source_changed = True
            archived = replace(source, lifecycle_status=AgentLifecycle.ARCHIVED)
            store.save(archived, actor_user_id=OWNER)
        return current

    monkeypatch.setattr(AgentDefinitionStore, "get", get_and_archive)

    assert manage_workspaces(_clone_request(source), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    assert source_changed
    assert definitions.get(OWNER, CLONE_ID, actor_user_id=OWNER) is None
    archived = definitions.get(OWNER, source.agent_id, actor_user_id=OWNER)
    assert archived is not None
    assert archived.lifecycle_status is AgentLifecycle.ARCHIVED


def test_clone_stops_before_the_second_lock_if_the_visit_ends(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    source = _approved_source(definitions)
    original_transaction = agent_store.file_transaction
    locked_paths = []
    visit_active = True

    @contextmanager
    def acquire_then_retire(path):
        nonlocal visit_active
        with original_transaction(path):
            locked_paths.append(path)
            visit_active = False
            yield

    monkeypatch.setattr(agent_store, "file_transaction", acquire_then_retire)

    with pytest.raises(PermissionError, match="workspace access is unavailable"):
        manage_workspaces(_clone_request(source), visit_open=lambda: visit_active)

    source_path = definitions.path_for(OWNER, source.agent_id)
    clone_path = definitions.path_for(OWNER, CLONE_ID)
    assert locked_paths == [min(source_path, clone_path)]
    assert definitions.get(OWNER, CLONE_ID, actor_user_id=OWNER) is None


def test_owner_creates_only_an_inert_draft_in_a_granted_workspace(definitions):
    payload = _new_agent_request()
    with pytest.raises(ValueError):
        manage_workspaces(payload)
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: True)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    payload = _new_agent_request()
    with pytest.raises(PermissionError):
        manage_workspaces(payload | {"user": OTHER}, visit_open=lambda: True)
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: False)
    with pytest.raises(ValueError):
        manage_workspaces({**payload, "instructions": "First\u2028Second"}, visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces({**payload, "capability_bindings": []}, visit_open=lambda: True)

    result = manage_workspaces(payload, visit_open=lambda: True)
    saved = definitions.get(OWNER, NEW_AGENT["agent_id"], actor_user_id=OWNER)
    assert result == {
        "status": "draft_ready",
        "draft": {
            "agentId": saved.agent_id,
            "scope": saved.workspace_scope,
            "revision": definition_revision(saved),
            "name": NEW_AGENT["name"],
        },
    }
    assert saved.lifecycle_status is AgentLifecycle.DRAFT
    assert saved.owner_user_id == OWNER
    assert saved.purpose == NEW_AGENT["purpose"]
    assert saved.instructions == NEW_AGENT["instructions"]
    assert not any(
        (
            saved.model_policy,
            saved.capability_bindings,
            saved.trigger_definitions,
            saved.memory_policy,
        )
    )
    assert manage_workspaces(request())["localAgents"] == []
    assert manage_workspaces(request())["monitorCandidates"] == []
    assert manage_workspaces({**payload, "name": "Overwrite"}, visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    assert definitions.get(OWNER, saved.agent_id, actor_user_id=OWNER) == saved


def test_draft_creation_requires_a_fresh_review_after_grant_replacement(definitions):
    workspace = NEW_AGENT["workspace"]
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    review = request(action="list_settings_workspaces", workspace=workspace)
    consent = manage_workspaces(review, visit_open=lambda: True)["workspaceGrantRevision"]
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)

    payload = request(**NEW_AGENT, workspace_grant_revision=consent)
    assert manage_workspaces(payload, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, NEW_AGENT["agent_id"], actor_user_id=OWNER) is None
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(request(**NEW_AGENT), visit_open=lambda: True)
    fresh = manage_workspaces(review, visit_open=lambda: True)["workspaceGrantRevision"]
    assert fresh != consent
    assert (
        manage_workspaces(payload | {"workspace_grant_revision": fresh}, visit_open=lambda: True)[
            "status"
        ]
        == "draft_ready"
    )


@pytest.mark.parametrize(
    ("action", "before_status", "after_status"),
    [
        ("create_agent_draft", None, AgentLifecycle.DRAFT),
        ("set_agent_draft_model", AgentLifecycle.DRAFT, AgentLifecycle.DRAFT),
        ("validate_agent_draft", AgentLifecycle.DRAFT, AgentLifecycle.VALIDATED),
        ("approve_agent_draft", AgentLifecycle.VALIDATED, AgentLifecycle.APPROVED),
        ("reapprove_agent", AgentLifecycle.REVOKED, AgentLifecycle.APPROVED),
    ],
)
def test_draft_transition_withholds_replaced_receipts(
    definitions, monkeypatch, action, before_status, after_status
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.configured_agent_route",
        lambda **_: ProviderRouteSelection("transformers", "fixture/local-model"),
    )
    if before_status is None:
        payload = _new_agent_request()
    else:
        original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
        model_policy = (
            {}
            if action == "set_agent_draft_model"
            else {"allowed_providers": ["transformers"], "allowed_models": ["fixture/local-model"]}
        )
        draft = definitions.save(
            replace(original, lifecycle_status=before_status, model_policy=model_policy),
            actor_user_id=OWNER,
        )
        target = {
            "workspace": draft.workspace_scope,
            "agent_id": draft.agent_id,
            "expected_revision": definition_revision(draft),
        }
        payload = request(action=action, **target)
        if action in {"approve_agent_draft", "reapprove_agent"}:
            preview = manage_workspaces(
                request(
                    action=(
                        "get_validated_agent_draft"
                        if action == "approve_agent_draft"
                        else "get_revoked_agent_draft"
                    ),
                    **target,
                ),
                visit_open=lambda: True,
            )
            payload["workspace_grant_revision"] = preview["workspaceGrantRevision"]
            payload["confirmed_approval"] = preview["approvalDigest"]
        if action == "set_agent_draft_model":
            preview = manage_workspaces(
                request(action="get_agent_draft_model", **target), visit_open=lambda: True
            )
            payload["confirmed_model"] = preview["digest"]
            payload["workspace_grant_revision"] = preview["workspaceGrantRevision"]

    def replace_during_audit(owner, _action, _outcome):
        current = definitions.get(owner, payload["agent_id"], actor_user_id=owner)
        assert current.lifecycle_status is after_status
        definitions.save(replace(current, name="Newer revision"), actor_user_id=owner)

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge._audit_change", replace_during_audit)
    assert manage_workspaces(payload, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, payload["agent_id"], actor_user_id=OWNER).name == "Newer revision"


@pytest.mark.parametrize(
    ("action", "status"),
    [
        ("validate_agent_draft", AgentLifecycle.DRAFT),
        ("get_validated_agent_draft", AgentLifecycle.VALIDATED),
        ("approve_agent_draft", AgentLifecycle.VALIDATED),
        ("get_revoked_agent_draft", AgentLifecycle.REVOKED),
        ("reapprove_agent", AgentLifecycle.REVOKED),
    ],
)
@pytest.mark.parametrize(
    "revocation_point", ["route_lookup", "procedure_readback", "permission_free_procedure"]
)
def test_draft_review_rechecks_procedure_permission(
    definitions, monkeypatch, action, status, revocation_point
):
    from rex.permissions import grant_permission, revoke_permission
    from rex.tools.registry import get_default_registry

    card = get_default_registry().capability_registry.procedure_read_dependencies()["time_now"]
    fingerprint = procedure_dependency_fingerprint([card])
    assert fingerprint is not None
    permission_free = revocation_point == "permission_free_procedure"
    memory = ProceduralMemory()
    procedure = seed_verified_procedure(
        memory,
        lifecycle_from_legacy_status("verified", action_id="fixture-read"),
        ProcedureDefinition(
            name="Private fixture procedure",
            capabilities=(card.id,),
            required_permissions=() if permission_free else ("ha_control",),
            version="1",
            dependency_fingerprint=fingerprint,
            steps=(card.id,),
        ),
        owner_id=OWNER,
        scope=ProcedureScope.USER,
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    if permission_free:
        assert not card.required_permissions
    else:
        grant_permission(OWNER, "ha_control")
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            original,
            lifecycle_status=status,
            model_policy={"allowed_providers": ["transformers"], "allowed_models": ["local-a"]},
            capability_bindings=({"capability_id": card.id, "effect": "allow"},),
            skill_refs=(f"{procedure.procedure_id}@1",),
        ),
        actor_user_id=OWNER,
    )

    approval = {}
    if action in {"approve_agent_draft", "reapprove_agent"}:
        monkeypatch.setattr(
            workspace_bridge,
            "configured_agent_route",
            lambda: ProviderRouteSelection("transformers", "local-a"),
        )
        preview = manage_workspaces(
            request(
                action=(
                    "get_validated_agent_draft"
                    if action == "approve_agent_draft"
                    else "get_revoked_agent_draft"
                ),
                agent_id=draft.agent_id,
                workspace=draft.workspace_scope,
                expected_revision=definition_revision(draft),
            ),
            visit_open=lambda: True,
        )
        approval = {
            "workspace_grant_revision": preview["workspaceGrantRevision"],
            "confirmed_approval": preview["approvalDigest"],
        }

    def load_route():
        if revocation_point == "route_lookup":
            revoke_permission(OWNER, "ha_control")
        return ProviderRouteSelection("transformers", "local-a")

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.configured_agent_route", load_route)
    if revocation_point != "route_lookup":
        read_entries = ProceduralMemory.read_context_entries
        reads = 0

        def read_then_revoke(self, **kwargs):
            nonlocal reads
            records = read_entries(self, **kwargs)
            reads += 1
            if permission_free and reads == 1:
                memory.revoke(procedure.procedure_id, requester_user_id=OWNER)
            elif not permission_free and reads == 2:
                revoke_permission(OWNER, "ha_control")
            return records

        monkeypatch.setattr(ProceduralMemory, "read_context_entries", read_then_revoke)
    result = manage_workspaces(
        request(
            action=action,
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
            **approval,
        ),
        visit_open=lambda: True,
    )
    assert result == {"status": "draft_validation_blocked"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft
    if revocation_point != "route_lookup":
        assert reads == 2


@pytest.mark.parametrize(
    ("action", "status"),
    [
        ("get_validated_agent_draft", AgentLifecycle.VALIDATED),
        ("get_revoked_agent_draft", AgentLifecycle.REVOKED),
    ],
)
@pytest.mark.parametrize("replace_during", ["capability_check", "model_read"])
def test_approval_preview_stops_private_reads_for_a_replaced_revision(
    definitions, monkeypatch, action, status, replace_during
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    reviewed = definitions.save(
        replace(
            original,
            lifecycle_status=status,
            model_policy={"allowed_providers": ["transformers"], "allowed_models": ["local-a"]},
        ),
        actor_user_id=OWNER,
    )
    replacement = replace(reviewed, name="Replacement revision")

    def inspect_capabilities(*_):
        if replace_during == "capability_check":
            definitions.save(replacement, actor_user_id=OWNER)
        return "resolved"

    def load_route():
        if replace_during == "model_read":
            definitions.save(replacement, actor_user_id=OWNER)
        return ProviderRouteSelection("transformers", "local-a")

    model = Mock(side_effect=load_route)
    skills = Mock(return_value="none")
    monkeypatch.setattr("rex.agents.policy.inspect_capability_bindings", inspect_capabilities)
    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.configured_agent_route", model)
    monkeypatch.setattr("rex.agents.policy.inspect_skill_references", skills)
    result = manage_workspaces(
        request(
            action=action,
            agent_id=reviewed.agent_id,
            workspace=reviewed.workspace_scope,
            expected_revision=definition_revision(reviewed),
        ),
        visit_open=lambda: True,
    )
    assert result == {"status": "draft_conflict"}
    assert model.call_count == int(replace_during == "model_read")
    skills.assert_not_called()
    assert definitions.get(OWNER, reviewed.agent_id, actor_user_id=OWNER) == replacement


@pytest.mark.parametrize("restore_grant", [False, True])
def test_workspace_revocation_at_draft_publication_leaves_no_record(
    definitions, monkeypatch, restore_grant
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    write = file_transactions.atomic_write_text

    def revoke_before_write(path, text, *, before_replace):
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
        if restore_grant:
            set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
        return write(path, text, before_replace=before_replace)

    monkeypatch.setattr("rex.agents.store.atomic_write_text", revoke_before_write)
    payload = _new_agent_request()
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: True)
    assert definitions.get(OWNER, NEW_AGENT["agent_id"], actor_user_id=OWNER) is None


def test_draft_model_confirmation_binds_exact_revision_and_live_route(definitions, monkeypatch):
    current = ProviderRouteSelection("transformers", "fixture/local-model")
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.configured_agent_route", lambda **_: current
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    created = manage_workspaces(_new_agent_request(), visit_open=lambda: True)["draft"]
    target = {
        "agent_id": created["agentId"],
        "workspace": created["scope"],
        "expected_revision": created["revision"],
    }
    preview = manage_workspaces(
        request(action="get_agent_draft_model", **target), visit_open=lambda: True
    )
    assert preview["model"] == current.model
    assert preview["provider"] == current.provider
    assert preview["draft"] == created
    save = request(
        action="set_agent_draft_model",
        confirmed_model=preview["digest"],
        workspace_grant_revision=preview["workspaceGrantRevision"],
        **target,
    )
    original = definitions.get(OWNER, target["agent_id"], actor_user_id=OWNER)
    with pytest.raises(ValueError):
        manage_workspaces(save)
    with pytest.raises(PermissionError):
        manage_workspaces(save, visit_open=lambda: False)

    current = ProviderRouteSelection("transformers", "fixture/replacement-model")
    assert manage_workspaces(save, visit_open=lambda: True) == {"status": "draft_conflict"}
    current = ProviderRouteSelection("", "")
    assert manage_workspaces(
        request(action="get_agent_draft_model", **target), visit_open=lambda: True
    ) == {"status": "draft_model_unavailable"}
    current = ProviderRouteSelection("transformers", preview["model"])
    result = manage_workspaces(save, visit_open=lambda: True)
    after = definitions.get(OWNER, target["agent_id"], actor_user_id=OWNER)
    assert result["status"] == "draft_model_saved"
    assert result["draft"]["revision"] == definition_revision(after)
    assert after == replace(
        original,
        model_policy={"allowed_providers": ["transformers"], "allowed_models": [current.model]},
        updated_at=after.updated_at,
    )
    assert manage_workspaces(save, visit_open=lambda: True) == {"status": "draft_conflict"}
    validated = manage_workspaces(
        request(
            action="validate_agent_draft",
            workspace=after.workspace_scope,
            agent_id=after.agent_id,
            expected_revision=definition_revision(after),
        ),
        visit_open=lambda: True,
    )
    assert validated["status"] == "draft_validated"
    assert manage_workspaces(request())["localAgents"] == []


@pytest.mark.parametrize("change", ["visit", "grant", "revision"])
def test_draft_model_review_requires_current_visit(definitions, monkeypatch, change):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    payload = request(
        action="get_agent_draft_model",
        workspace=draft.workspace_scope,
        agent_id=draft.agent_id,
        expected_revision=definition_revision(draft),
    )
    active = True
    lookups = 0

    def change_during_lookup(**_):
        nonlocal active, lookups
        lookups += 1
        if change == "visit":
            active = False
        elif change == "grant":
            set_agent_workspace_grant(
                OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        else:
            definitions.save(replace(draft, name="Newer revision"), actor_user_id=OWNER)
        return ProviderRouteSelection("transformers", "fixture/local-model")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.configured_agent_route", change_during_lookup
    )
    with pytest.raises(ValueError):
        manage_workspaces(payload)
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: False)
    assert lookups == 0
    assert manage_workspaces(payload, visit_open=lambda: active) == {"status": "draft_conflict"}
    assert lookups == 1
    expected = replace(draft, name="Newer revision") if change == "revision" else draft
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == expected


@pytest.mark.parametrize("action", ["get_agent_draft_model", "set_agent_draft_model"])
def test_model_lookup_rejects_replaced_draft_before_reading_configuration(
    definitions, monkeypatch, action
):
    model = Mock(return_value=ProviderRouteSelection("transformers", "fixture/local-model"))
    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.configured_agent_route", model)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    target = {
        "agent_id": draft.agent_id,
        "workspace": draft.workspace_scope,
        "expected_revision": definition_revision(draft),
    }
    preview = manage_workspaces(
        request(action="get_agent_draft_model", **target), visit_open=lambda: True
    )
    if action == "set_agent_draft_model":
        target["confirmed_model"] = preview["digest"]
        target["workspace_grant_revision"] = preview["workspaceGrantRevision"]
    model.reset_mock()
    replacement = replace(draft, name="Replacement draft")
    original_get = AgentDefinitionStore.get
    replaced = False

    def get(*args, **kwargs):
        nonlocal replaced
        result = original_get(*args, **kwargs)
        if result == draft and not replaced:
            replaced = True
            definitions.save(replacement, actor_user_id=OWNER)
        return result

    monkeypatch.setattr(AgentDefinitionStore, "get", get)
    assert manage_workspaces(request(action=action, **target), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    assert replaced
    model.assert_not_called()
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == replacement


@pytest.mark.parametrize(
    ("action", "reader"),
    [
        ("add_agent_draft_procedure", "read_context_entries"),
        ("remove_agent_draft_procedure", "read_private_reference_versions"),
        ("remove_obsolete_agent_draft_procedures", "read_private_reference_versions"),
    ],
)
def test_procedure_edit_checks_current_draft_before_private_read(
    definitions, monkeypatch, action, reader
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(original, skill_refs=("proc_000000000000000000000000@v1",)),
        actor_user_id=OWNER,
    )
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=True)
    replacement = replace(draft, name="Replacement draft")
    original_get = AgentDefinitionStore.get
    replaced = False

    def get(*args, **kwargs):
        nonlocal replaced
        result = original_get(*args, **kwargs)
        if result == draft and not replaced:
            replaced = True
            definitions.save(replacement, actor_user_id=OWNER)
        return result

    read = Mock(return_value=())
    monkeypatch.setattr(AgentDefinitionStore, "get", get)
    monkeypatch.setattr(ProceduralMemory, reader, read)
    review = (
        {"reviewed_procedures": "0" * 64}
        if action == "remove_obsolete_agent_draft_procedures"
        else {"procedure_name": "Fixture procedure", "reviewed_procedure": "0" * 64}
    )
    update = reviewed_edit(
        action=action,
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
        **review,
    )
    assert manage_workspaces(update, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert replaced
    read.assert_not_called()
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == replacement


def test_model_route_change_at_publication_preserves_the_previous_draft(definitions, monkeypatch):
    current = ProviderRouteSelection("transformers", "fixture/local-model")
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.configured_agent_route", lambda **_: current
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    target = {
        "agent_id": original.agent_id,
        "workspace": original.workspace_scope,
        "expected_revision": definition_revision(original),
    }
    preview = manage_workspaces(
        request(action="get_agent_draft_model", **target), visit_open=lambda: True
    )
    write = file_transactions.atomic_write_text

    def change_model_before_write(path, text, *, before_replace):
        nonlocal current
        current = ProviderRouteSelection("transformers", "fixture/replacement-model")
        return write(path, text, before_replace=before_replace)

    monkeypatch.setattr("rex.agents.store.atomic_write_text", change_model_before_write)
    assert manage_workspaces(
        request(
            action="set_agent_draft_model",
            confirmed_model=preview["digest"],
            workspace_grant_revision=preview["workspaceGrantRevision"],
            **target,
        ),
        visit_open=lambda: True,
    ) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, original.agent_id, actor_user_id=OWNER) == original


@pytest.mark.parametrize(
    "lifecycle",
    [
        AgentLifecycle.DRAFT,
        AgentLifecycle.VALIDATED,
        AgentLifecycle.APPROVED,
        AgentLifecycle.ACTIVE,
        AgentLifecycle.PAUSED,
        AgentLifecycle.REVOKED,
    ],
)
def test_desktop_projects_only_granted_current_agent_revision(definitions, lifecycle):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    saved = definitions.save(replace(original, lifecycle_status=lifecycle), actor_user_id=OWNER)
    assert manage_workspaces(request())["agentRevisions"] == []
    assert manage_workspaces(request(user=OTHER))["agentRevisions"] == []

    granted = manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    assert granted["agentRevisions"] == [
        {
            "agentId": saved.agent_id,
            "scope": saved.workspace_scope,
            "name": saved.name,
            "revision": definition_revision(saved),
            "lifecycle": lifecycle.value,
        }
    ]
    assert (
        manage_workspaces(request(action="set", workspace="own-project", allowed=False))[
            "agentRevisions"
        ]
        == []
    )


@pytest.mark.parametrize(
    ("restriction", "expected"),
    [("pause", "paused"), ("revoke", "revoked"), ("private_memory", "private_memory_withdrawn")],
)
def test_agent_restriction_requires_the_workspace_grant_seen_at_review(
    definitions, restriction, expected
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    active = definitions.save(
        replace(
            original,
            lifecycle_status=AgentLifecycle.ACTIVE,
            memory_policy={"read_private_workspace": True},
        ),
        actor_user_id=OWNER,
    )
    workspace = active.workspace_scope
    manage_workspaces(request(action="set", workspace=workspace, allowed=True))
    selection = {
        "agent_id": active.agent_id,
        "workspace": workspace,
        "expected_revision": definition_revision(active),
    }
    preview = request(action="get_agent_revision", **selection)
    reviewed = manage_workspaces(preview, visit_open=lambda: True)
    assert reviewed.get("workspaceGrantRevision") == read_agent_workspace_grant_revision(
        OWNER, workspace
    )
    target = request(action="restrict_agent", restriction=restriction, **selection)
    manage_workspaces(request(action="set", workspace=workspace, allowed=False))
    manage_workspaces(request(action="set", workspace=workspace, allowed=True))
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(target, visit_open=lambda: True)
    target["workspace_grant_revision"] = reviewed["workspaceGrantRevision"]
    assert manage_workspaces(target, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, active.agent_id, actor_user_id=OWNER) == active

    fresh = manage_workspaces(preview, visit_open=lambda: True)
    assert fresh["workspaceGrantRevision"] != reviewed["workspaceGrantRevision"]
    target["workspace_grant_revision"] = fresh["workspaceGrantRevision"]
    assert manage_workspaces(target, visit_open=lambda: True)["status"] == expected


def test_owner_can_pause_and_revoke_only_the_current_agent_revision(definitions):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    active = definitions.save(
        replace(original, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace=active.workspace_scope, allowed=True))
    target = {
        "action": "restrict_agent",
        "agent_id": active.agent_id,
        "workspace": active.workspace_scope,
        "expected_revision": definition_revision(active),
        "workspace_grant_revision": read_agent_workspace_grant_revision(
            OWNER, active.workspace_scope
        ),
        "restriction": "pause",
    }
    with pytest.raises(ValueError):
        manage_workspaces(request(**target))
    with pytest.raises(PermissionError):
        manage_workspaces(request(**target), visit_open=lambda: False)
    with pytest.raises(PermissionError):
        manage_workspaces(request(user=OTHER, **target), visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(request(**{**target, "restriction": "resume"}), visit_open=lambda: True)
    assert manage_workspaces(request(**target), visit_open=lambda: True) == {"status": "paused"}
    assert manage_workspaces(request(**target), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    paused = definitions.get(OWNER, active.agent_id, actor_user_id=OWNER)
    assert paused == replace(
        active, lifecycle_status=AgentLifecycle.PAUSED, updated_at=paused.updated_at
    )

    target.update(expected_revision=definition_revision(paused), restriction="revoke")
    assert manage_workspaces(request(**target), visit_open=lambda: True) == {"status": "revoked"}
    revoked = definitions.get(OWNER, active.agent_id, actor_user_id=OWNER)
    assert revoked == replace(
        paused, lifecycle_status=AgentLifecycle.REVOKED, updated_at=revoked.updated_at
    )
    target.update(expected_revision=definition_revision(revoked), restriction="pause")
    assert manage_workspaces(request(**target), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }


@pytest.mark.parametrize(
    "lifecycle",
    [
        AgentLifecycle.APPROVED,
        AgentLifecycle.ACTIVE,
        AgentLifecycle.PAUSED,
        AgentLifecycle.REVOKED,
    ],
)
def test_owner_withdraws_private_memory_without_changing_lifecycle(definitions, lifecycle):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    current = definitions.save(
        replace(
            original,
            lifecycle_status=lifecycle,
            memory_policy={"read_private_workspace": True},
        ),
        actor_user_id=OWNER,
    )
    listed = manage_workspaces(
        request(action="set", workspace=current.workspace_scope, allowed=True)
    )
    assert [row["agentId"] for row in listed["memoryAgents"]] == [current.agent_id]
    target = {
        "action": "restrict_agent",
        "agent_id": current.agent_id,
        "workspace": current.workspace_scope,
        "expected_revision": definition_revision(current),
        "workspace_grant_revision": read_agent_workspace_grant_revision(
            OWNER, current.workspace_scope
        ),
        "restriction": "private_memory",
    }
    with pytest.raises(ValueError):
        manage_workspaces(request(**target))
    with pytest.raises(PermissionError):
        manage_workspaces(request(**target), visit_open=lambda: False)
    with pytest.raises(PermissionError):
        manage_workspaces(request(user=OTHER, **target), visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(request(**{**target, "restriction": "grant"}), visit_open=lambda: True)
    assert definitions.get(OWNER, current.agent_id, actor_user_id=OWNER) == current

    assert manage_workspaces(request(**target), visit_open=lambda: True) == {
        "status": "private_memory_withdrawn",
        "lifecycle": lifecycle.value,
    }
    narrowed = definitions.get(OWNER, current.agent_id, actor_user_id=OWNER)
    assert narrowed == replace(current, memory_policy={}, updated_at=narrowed.updated_at)
    assert manage_workspaces(request())["memoryAgents"] == []
    # The old revision and the already narrowed revision are both refused.
    assert manage_workspaces(request(**target), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    target["expected_revision"] = definition_revision(narrowed)
    assert manage_workspaces(request(**target), visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    assert definitions.get(OWNER, current.agent_id, actor_user_id=OWNER) == narrowed


@pytest.mark.parametrize(
    ("lifecycle", "memory_policy"),
    [
        (AgentLifecycle.DRAFT, {"read_private_workspace": True}),
        (AgentLifecycle.VALIDATED, {"read_private_workspace": True}),
        (AgentLifecycle.ARCHIVED, {"read_private_workspace": True}),
        (AgentLifecycle.ACTIVE, {"read_private_workspace": False}),
        (AgentLifecycle.ACTIVE, {"read_private_workspace": 1}),
        (AgentLifecycle.ACTIVE, {"read_private_workspace": True, "other": True}),
    ],
)
def test_private_memory_withdrawal_refuses_other_states_and_shapes(
    definitions, lifecycle, memory_policy
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    current = definitions.save(
        replace(original, lifecycle_status=lifecycle, memory_policy=memory_policy),
        actor_user_id=OWNER,
    )
    manage_workspaces(request(action="set", workspace=current.workspace_scope, allowed=True))
    result = manage_workspaces(
        request(
            action="restrict_agent",
            agent_id=current.agent_id,
            workspace=current.workspace_scope,
            expected_revision=definition_revision(current),
            workspace_grant_revision=read_agent_workspace_grant_revision(
                OWNER, current.workspace_scope
            ),
            restriction="private_memory",
        ),
        visit_open=lambda: True,
    )
    assert result == {"status": "draft_conflict"}
    assert definitions.get(OWNER, current.agent_id, actor_user_id=OWNER) == current


def test_private_memory_withdrawal_requires_current_visit_and_receipt(definitions, monkeypatch):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    active = definitions.save(
        replace(
            original,
            lifecycle_status=AgentLifecycle.ACTIVE,
            memory_policy={"read_private_workspace": True},
        ),
        actor_user_id=OWNER,
    )
    manage_workspaces(request(action="set", workspace=active.workspace_scope, allowed=True))
    target = request(
        action="restrict_agent",
        agent_id=active.agent_id,
        workspace=active.workspace_scope,
        expected_revision=definition_revision(active),
        workspace_grant_revision=read_agent_workspace_grant_revision(OWNER, active.workspace_scope),
        restriction="private_memory",
    )
    visit_open = True

    def retire_before_replace(path, text, *, before_replace):
        nonlocal visit_open
        visit_open = False
        file_transactions.atomic_write_text(path, text, before_replace=before_replace)

    with monkeypatch.context() as patched:
        patched.setattr("rex.agents.store.atomic_write_text", retire_before_replace)
        assert manage_workspaces(target, visit_open=lambda: visit_open) == {
            "status": "draft_conflict"
        }
    assert definitions.get(OWNER, active.agent_id, actor_user_id=OWNER) == active

    def replace_after_save(owner, action, _outcome):
        assert action == "agent_private_memory_withdrawal"
        saved = definitions.get(owner, active.agent_id, actor_user_id=owner)
        assert saved.memory_policy == {}
        definitions.save(replace(saved, name="Newer revision"), actor_user_id=owner)

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge._audit_change", replace_after_save)
    assert manage_workspaces(target, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, active.agent_id, actor_user_id=OWNER).name == "Newer revision"


def test_agent_restriction_rechecks_visit_at_record_replacement(definitions, monkeypatch):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    active = definitions.save(
        replace(original, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace=active.workspace_scope, allowed=True))
    visit_open = True

    def retire_before_replace(path, text, *, before_replace):
        nonlocal visit_open
        visit_open = False
        file_transactions.atomic_write_text(path, text, before_replace=before_replace)

    monkeypatch.setattr("rex.agents.store.atomic_write_text", retire_before_replace)
    result = manage_workspaces(
        request(
            action="restrict_agent",
            agent_id=active.agent_id,
            workspace=active.workspace_scope,
            expected_revision=definition_revision(active),
            workspace_grant_revision=read_agent_workspace_grant_revision(
                OWNER, active.workspace_scope
            ),
            restriction="revoke",
        ),
        visit_open=lambda: visit_open,
    )
    assert result == {"status": "draft_conflict"}
    assert definitions.get(OWNER, active.agent_id, actor_user_id=OWNER) == active


@pytest.mark.parametrize(
    ("action", "restriction", "before", "after"),
    [
        ("restrict_agent", "pause", AgentLifecycle.ACTIVE, AgentLifecycle.PAUSED),
        ("restrict_agent", "revoke", AgentLifecycle.ACTIVE, AgentLifecycle.REVOKED),
        ("archive_agent_draft", None, AgentLifecycle.DRAFT, AgentLifecycle.ARCHIVED),
    ],
)
def test_agent_restriction_and_archive_require_current_receipt(
    definitions, monkeypatch, action, restriction, before, after
):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    current = definitions.save(replace(original, lifecycle_status=before), actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, current.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = request(
        action=action,
        agent_id=current.agent_id,
        workspace=current.workspace_scope,
        expected_revision=definition_revision(current),
        workspace_grant_revision=read_agent_workspace_grant_revision(
            OWNER, current.workspace_scope
        ),
    )
    if restriction is not None:
        target["restriction"] = restriction

    def replace_after_save(owner, _action, _outcome):
        saved = definitions.get(owner, current.agent_id, actor_user_id=owner)
        assert saved.lifecycle_status is after
        definitions.save(replace(saved, name="Newer revision"), actor_user_id=owner)

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge._audit_change", replace_after_save)
    assert manage_workspaces(target, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, current.agent_id, actor_user_id=OWNER).name == "Newer revision"


@pytest.mark.parametrize(
    ("binding", "expected"),
    [
        (None, "none"),
        ({"capability_id": "time_now", "effect": "deny"}, "deny_only"),
        ({"capability_id": "time_now", "effect": "allow"}, "resolved"),
        ({"capability_id": "no-such-capability", "effect": "allow"}, "unknown_capability"),
        ({"capability_id": [], "effect": "allow"}, "invalid_binding"),
        (
            {"capability_id": "time_now", "effect": "allow", "requires_approval": 1},
            "invalid_binding",
        ),
    ],
)
def test_draft_capability_review_is_owner_scoped_and_read_only(definitions, binding, expected):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            draft,
            capability_bindings=() if binding is None else (binding,),
        ),
        actor_user_id=OWNER,
    )
    query = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )
    with pytest.raises(PermissionError):
        manage_workspaces(query | {"user": OTHER}, visit_open=lambda: True)
    assert manage_workspaces(query, visit_open=lambda: True) == {
        "status": "draft_references_checked",
        "capabilities": expected,
        "skills": "none",
        "model": "none",
        "configuredModel": "not_applicable",
        "residentModel": "not_applicable",
        "runtimePolicy": "supported",
        **(
            {
                "draft": {
                    "agentId": draft.agent_id,
                    "scope": draft.workspace_scope,
                    "name": draft.name,
                    "revision": definition_revision(draft),
                },
                "workspaceGrantRevision": read_agent_workspace_grant_revision(
                    OWNER, draft.workspace_scope
                ),
            }
            if expected in {"resolved", "unknown_capability"}
            else {}
        ),
        **({"removableCapabilities": ["time_now"]} if expected == "resolved" else {}),
        **(
            {"unknownAllowances": {"count": 1, "digest": hashlib.sha256(b"[0]").hexdigest()}}
            if expected == "unknown_capability"
            else {}
        ),
    }
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft
    assert manage_workspaces(query | {"expected_revision": "0" * 64}, visit_open=lambda: True) == {
        "status": "draft_conflict"
    }


@pytest.mark.parametrize(
    ("triggers", "notifications", "expected"),
    [(True, False, "triggers"), (False, True, "notifications"), (True, True, "both")],
)
def test_draft_automation_is_reported_as_stored_only(
    definitions, monkeypatch, triggers, notifications, expected
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.configured_agent_route",
        lambda **_: ProviderRouteSelection("transformers", "fixture/local-model"),
    )
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            original,
            trigger_definitions=({"type": "private-trigger"},) if triggers else (),
            notification_policy={"route": "private-route"} if notifications else {},
            model_policy={
                "allowed_providers": ["transformers"],
                "allowed_models": ["fixture/local-model"],
            },
        ),
        actor_user_id=OWNER,
    )

    def target(definition):
        return {
            "agent_id": definition.agent_id,
            "workspace": definition.workspace_scope,
            "expected_revision": definition_revision(definition),
        }

    queries = [
        ("inspect_agent_draft_references", "draft_references_checked"),
        ("validate_agent_draft", "draft_validated"),
        ("approve_agent_draft", "draft_approved"),
        ("get_approved_agent_draft", "draft_activation_ready"),
    ]
    current = draft
    for action, status in queries:
        payload = request(action=action, **target(current))
        if action == "approve_agent_draft":
            review = manage_workspaces(
                request(action="get_validated_agent_draft", **target(current)),
                visit_open=lambda: True,
            )
            payload["workspace_grant_revision"] = review["workspaceGrantRevision"]
            payload["confirmed_approval"] = review["approvalDigest"]
        reply = manage_workspaces(
            payload,
            visit_open=lambda: True,
            inspect_resident=lambda *_: "ready",
        )
        assert reply["status"] == status
        assert reply.get("storedAutomation") == (
            None if action == "approve_agent_draft" else expected
        )
        assert "private-trigger" not in repr(reply)
        assert "private-route" not in repr(reply)
        saved = definitions.get(OWNER, current.agent_id, actor_user_id=OWNER)
        assert saved.trigger_definitions == draft.trigger_definitions
        assert saved.notification_policy == draft.notification_policy
        if action in {"inspect_agent_draft_references", "get_approved_agent_draft"}:
            assert saved == current
        current = saved


@pytest.mark.parametrize("stored", ["triggers", "notifications", "both"])
def test_clear_draft_automation_requires_an_exact_private_draft_and_live_visit(definitions, stored):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            original,
            trigger_definitions=({"type": "private-trigger"},) if stored != "notifications" else (),
            notification_policy={"route": "private-route"} if stored != "triggers" else {},
        ),
        actor_user_id=OWNER,
    )
    revision = definition_revision(draft)
    preview = request(
        action="review_agent_draft_automation",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=revision,
    )
    summary = {
        "agentId": draft.agent_id,
        "name": draft.name,
        "scope": draft.workspace_scope,
        "revision": revision,
    }

    def live():
        return True

    review = manage_workspaces(preview, visit_open=live)
    assert review == {
        "status": "draft_automation_ready",
        "draft": summary,
        "workspaceGrantRevision": read_agent_workspace_grant_revision(OWNER, draft.workspace_scope),
        "storedAutomation": stored,
    }
    save = preview | {
        "action": "clear_agent_draft_automation",
        "workspace_grant_revision": review["workspaceGrantRevision"],
    }
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(save)
    with pytest.raises(PermissionError):
        manage_workspaces(save | {"user": OTHER}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(save, visit_open=lambda: False)
    assert manage_workspaces(save | {"expected_revision": "0" * 64}, visit_open=live) == {
        "status": "draft_conflict"
    }
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False)
    set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=True)
    assert manage_workspaces(save, visit_open=live) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft

    save["workspace_grant_revision"] = manage_workspaces(preview, visit_open=live)[
        "workspaceGrantRevision"
    ]
    result = manage_workspaces(save, visit_open=live)
    saved = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert result == {
        "status": "draft_automation_cleared",
        "draft": summary | {"revision": definition_revision(saved)},
    }
    assert saved == replace(
        draft, trigger_definitions=(), notification_policy={}, updated_at=saved.updated_at
    )
    assert manage_workspaces(save, visit_open=live) == {"status": "draft_conflict"}
    assert manage_workspaces(
        save | {"expected_revision": definition_revision(saved)}, visit_open=live
    ) == {"status": "draft_conflict"}


@pytest.mark.parametrize("field", ["manualTrigger", "inboxNotice"])
def test_edit_inactive_draft_automation_preserves_other_settings(definitions, field):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            original,
            trigger_definitions=({"type": "schedule", "name": "private-trigger"},),
            notification_policy={"route": "private-route"},
        ),
        actor_user_id=OWNER,
    )
    preview = request(
        action="get_agent_draft_text",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )

    def live():
        return True

    observed = manage_workspaces(preview, visit_open=live)
    assert observed["manualTrigger"] is None
    assert observed["inboxNotice"] is None
    assert "private-trigger" not in str(observed)
    assert "private-route" not in str(observed)

    edit = preview | {
        "action": "set_agent_draft_automation",
        "field": field,
        "selected": False,
        "workspace_grant_revision": observed["workspaceGrantRevision"],
    }
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(edit)
    with pytest.raises(PermissionError):
        manage_workspaces(edit | {"user": OTHER}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(edit, visit_open=lambda: False)
    with pytest.raises(ValueError, match="Invalid agent draft automation setting"):
        manage_workspaces(edit | {"selected": 0}, visit_open=live)
    assert manage_workspaces(edit | {"selected": True}, visit_open=live) == {
        "status": "draft_validation_blocked"
    }
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft

    removed = manage_workspaces(edit, visit_open=live)
    assert removed["status"] == "draft_automation_saved"
    assert removed[field] is False
    assert manage_workspaces(edit, visit_open=live) == {"status": "draft_conflict"}
    added = manage_workspaces(
        edit | {"selected": True, "expected_revision": removed["draft"]["revision"]},
        visit_open=live,
    )
    assert added["status"] == "draft_automation_saved"
    assert added[field] is True
    saved = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    expected_change = (
        {"trigger_definitions": ({"type": "manual"},)}
        if field == "manualTrigger"
        else {"notification_policy": {"channels": ["inbox"]}}
    )
    assert saved == replace(draft, **expected_change, updated_at=saved.updated_at)


@pytest.mark.parametrize(
    "overrides",
    [
        {"resource_policy": {"max_tool_calls": 65}},
        {"retry_policy": {"max_read_retries": 2}},
        {"verification_policy": {"unsupported": True}},
        {"escalation_policy": {"on_failure": "ask_owner"}},
        {"audit_policy": {"record_provenance": True}},
    ],
)
def test_draft_review_reports_unsupported_runtime_policy(definitions, overrides):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(replace(draft, **overrides), actor_user_id=OWNER)
    result = manage_workspaces(
        request(
            action="inspect_agent_draft_references",
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: True,
    )
    assert result["runtimePolicy"] == "blocked"
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft


@pytest.mark.parametrize("policy", ["verification", "escalation", "audit"])
def test_draft_clears_only_one_unsupported_policy_from_the_exact_review(definitions, policy):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    stored = {
        f"{name}_policy": {"private-rule": f"synthetic-{name}-value"}
        for name in ("verification", "escalation", "audit", "approval")
    }
    draft = definitions.save(replace(original, **stored), actor_user_id=OWNER)
    target = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )

    def live():
        return True

    preview = manage_workspaces(target, visit_open=live)
    assert preview["runtimePolicy"] == "blocked"
    assert preview["approvalPolicyBlocked"] is True
    assert preview["unsupportedPolicies"] == ["verification", "escalation", "audit"]
    assert "private-rule" not in json.dumps(preview)
    assert "synthetic-approval-value" not in json.dumps(preview)
    assert preview["draft"]["revision"] == target["expected_revision"]

    edit = target | {
        "action": "clear_agent_draft_policy",
        "policy": policy,
        "workspace_grant_revision": preview["workspaceGrantRevision"],
    }
    with pytest.raises(PermissionError):
        manage_workspaces(edit | {"user": OTHER}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(edit, visit_open=lambda: False)
    with pytest.raises(ValueError, match="Invalid draft policy"):
        manage_workspaces(edit | {"policy": "approval"}, visit_open=live)

    changed = definitions.save_draft(
        replace(draft, name="Current draft"),
        actor_user_id=OWNER,
        expected_revision=definition_revision(draft),
    )
    assert manage_workspaces(edit, visit_open=live) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == changed

    result = manage_workspaces(
        edit | {"expected_revision": definition_revision(changed)}, visit_open=live
    )
    saved = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert result["status"] == "draft_policy_cleared"
    assert result["policy"] == policy
    assert result["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(changed, **{f"{policy}_policy": {}}, updated_at=saved.updated_at)
    assert manage_workspaces(
        edit | {"expected_revision": definition_revision(saved)}, visit_open=live
    ) == {"status": "draft_conflict"}
    with pytest.raises(ValueError, match="unsupported"):
        resolve_agent_limits(saved)


def test_draft_review_reports_approval_policy_without_offering_a_repair(definitions):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    target = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )
    assert "approvalPolicyBlocked" not in manage_workspaces(target, visit_open=lambda: True)

    saved = definitions.save(
        replace(draft, approval_policy={"required": False}), actor_user_id=OWNER
    )
    current = target | {"expected_revision": definition_revision(saved)}
    result = manage_workspaces(current, visit_open=lambda: True)
    assert result["runtimePolicy"] == "blocked"
    assert result["approvalPolicyBlocked"] is True
    assert "unsupportedPolicies" not in result
    assert "draft" not in result
    assert manage_workspaces(target, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == saved
    with pytest.raises(ValueError, match="unsupported"):
        resolve_agent_limits(saved)


@pytest.mark.parametrize(
    ("policy", "unsupported"),
    [
        ({}, False),
        ({"allowed_targets": ["synthetic-private-agent"]}, False),
        ({"allowed_targets": "synthetic-private-agent"}, True),
        ({"allowed_targets": ["synthetic-private-agent", False]}, True),
        ({"allowed_targets": ["synthetic-private-agent"], "max_depth": 5}, True),
        ({"allowed_targets": ["synthetic-private-agent", "../invalid"]}, True),
    ],
)
def test_draft_can_reset_only_unsupported_delegation(definitions, policy, unsupported):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    stored = definitions.save(replace(draft, delegation_policy=policy), actor_user_id=OWNER)
    target = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(stored),
    )

    def live():
        return True

    preview = manage_workspaces(target, visit_open=live)
    assert "synthetic-private-agent" not in json.dumps(preview)
    edit = target | {
        "action": "clear_agent_draft_policy",
        "policy": "delegation",
        "workspace_grant_revision": read_agent_workspace_grant_revision(
            OWNER, draft.workspace_scope
        ),
    }
    if not unsupported:
        assert preview["runtimePolicy"] == "supported"
        assert "delegationPolicyBlocked" not in preview
        assert "unsupportedPolicies" not in preview
        assert manage_workspaces(edit, visit_open=live) == {"status": "draft_conflict"}
        assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == stored
        return

    assert preview["runtimePolicy"] == "blocked"
    assert preview["delegationPolicyBlocked"] is True
    assert preview["unsupportedPolicies"] == ["delegation"]
    with pytest.raises(ValueError, match="unsupported"):
        resolve_agent_limits(stored)
    with pytest.raises(PermissionError):
        manage_workspaces(edit | {"user": OTHER}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(edit, visit_open=lambda: False)
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == stored

    result = manage_workspaces(edit, visit_open=live)
    saved = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert result["status"] == "draft_policy_cleared"
    assert result["policy"] == "delegation"
    assert result["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(stored, delegation_policy={}, updated_at=saved.updated_at)
    assert delegation_targets(saved) == ()
    resolve_agent_limits(saved)
    assert manage_workspaces(edit, visit_open=live) == {"status": "draft_conflict"}


@pytest.mark.parametrize(
    ("category", "field", "other_category"),
    [
        ("resourceLimits", "resource_policy", "readRetries"),
        ("readRetries", "retry_policy", "resourceLimits"),
    ],
)
def test_draft_removes_only_unsupported_limit_keys(definitions, category, field, other_category):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    supported = {
        "resource_policy": {"max_wall_seconds": 40, "max_tool_calls": 0, "max_tokens": 123},
        "retry_policy": {"max_read_retries": 0},
    }
    draft = definitions.save(
        replace(
            original,
            **{
                key: {**value, "private-rule": "synthetic-private-value"}
                for key, value in supported.items()
            },
        ),
        actor_user_id=OWNER,
    )

    target = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )

    def live():
        return True

    preview = manage_workspaces(target, visit_open=live)
    assert preview["runtimePolicy"] == "blocked"
    assert preview["unsupportedPolicies"] == ["resourceLimits", "readRetries"]
    assert "private-rule" not in json.dumps(preview)
    assert "synthetic-private-value" not in json.dumps(preview)

    edit = target | {
        "action": "clear_agent_draft_policy",
        "policy": category,
        "workspace_grant_revision": preview["workspaceGrantRevision"],
    }
    with pytest.raises(PermissionError):
        manage_workspaces(edit | {"user": OTHER}, visit_open=live)
    with pytest.raises(PermissionError):
        manage_workspaces(edit, visit_open=lambda: False)
    result = manage_workspaces(edit, visit_open=live)
    saved = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert result["status"] == "draft_policy_cleared"
    assert result["policy"] == category
    assert result["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(draft, **{field: supported[field]}, updated_at=saved.updated_at)
    assert manage_workspaces(edit, visit_open=live) == {"status": "draft_conflict"}
    current = target | {"expected_revision": definition_revision(saved)}
    assert manage_workspaces(current, visit_open=live)["unsupportedPolicies"] == [other_category]
    result = manage_workspaces(
        edit | {"expected_revision": definition_revision(saved), "policy": other_category},
        visit_open=live,
    )
    assert result["status"] == "draft_policy_cleared"
    repaired = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert repaired == replace(draft, **supported, updated_at=repaired.updated_at)
    assert resolve_agent_limits(repaired).max_read_retries == 0
    settled = current | {"expected_revision": definition_revision(repaired)}
    assert "unsupportedPolicies" not in manage_workspaces(settled, visit_open=live)


@pytest.mark.parametrize(
    ("memory_policy", "unsupported"),
    [
        ({}, False),
        ({"read_private_workspace": False}, False),
        ({"read_private_workspace": True}, False),
        ({"read_private_workspace": 1}, True),
        ({"read_private_workspace": True, "legacy": "synthetic-private-value"}, True),
        ({"legacy": "synthetic-private-value"}, True),
    ],
)
def test_draft_resets_only_unsupported_private_memory(definitions, memory_policy, unsupported):
    scope = {"owner": OWNER, "workspace": "own-project", "agent_id": "fixture-agent"}
    entry = MemoryEntry(category="facts", content={"fixture": "existing record"})
    LongTermMemory.replace_agent_context_entries(**scope, actor_user_id=OWNER, entries=[entry])
    snapshot = LongTermMemory.read_agent_context_entries(**scope)
    assert snapshot[1] is not None
    manage_workspaces(request(action="set", workspace=scope["workspace"], allowed=True))
    original = definitions.get(OWNER, scope["agent_id"], actor_user_id=OWNER)
    draft = definitions.save(replace(original, memory_policy=memory_policy), actor_user_id=OWNER)
    target = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )

    def live():
        return True

    preview = manage_workspaces(target, visit_open=live)
    edit = target | {
        "action": "clear_agent_draft_policy",
        "policy": "privateMemory",
        "workspace_grant_revision": read_agent_workspace_grant_revision(
            OWNER, draft.workspace_scope
        ),
    }
    if unsupported:
        assert preview["runtimePolicy"] == "blocked"
        assert preview["unsupportedPolicies"] == ["privateMemory"]
        assert "synthetic-private-value" not in json.dumps(preview)
        with pytest.raises(ValueError, match="unsupported"):
            resolve_agent_limits(draft)
        with pytest.raises(PermissionError):
            manage_workspaces(edit | {"user": OTHER}, visit_open=live)
        with pytest.raises(PermissionError):
            manage_workspaces(edit, visit_open=lambda: False)
        result = manage_workspaces(edit, visit_open=live)
        saved = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
        assert result["status"] == "draft_policy_cleared"
        assert result["draft"]["revision"] == definition_revision(saved)
        assert saved == replace(draft, memory_policy={}, updated_at=saved.updated_at)
        assert manage_workspaces(edit, visit_open=live) == {"status": "draft_conflict"}
        resolve_agent_limits(saved)
    else:
        assert preview["runtimePolicy"] == "supported"
        assert "unsupportedPolicies" not in preview
        assert manage_workspaces(edit, visit_open=live) == {"status": "draft_conflict"}
        assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft
    assert LongTermMemory.read_agent_context_entries(**scope) == snapshot
    assert read_agent_workspace_grants(OWNER) == frozenset({scope["workspace"]})


@pytest.mark.parametrize(
    ("policy", "provider", "model", "mode", "expected", "configured"),
    [
        ({}, "transformers", "test-local", "local_only", "none", "not_applicable"),
        (
            {"allowed_providers": ["openai"], "allowed_models": ["test-cloud"]},
            "openai",
            "test-cloud",
            "cloud_only",
            "unsupported_provider",
            "not_applicable",
        ),
        (
            {"allowed_providers": ["transformers"], "allowed_models": [True]},
            "transformers",
            "test-local",
            "local_only",
            "invalid_policy",
            "not_applicable",
        ),
        (
            {"allowed_providers": ["transformers"], "allowed_models": [""]},
            "transformers",
            "test-local",
            "local_only",
            "invalid_policy",
            "not_applicable",
        ),
        (
            {"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
            "transformers",
            "test-local",
            "local_only",
            "local_policy",
            "matches_configuration",
        ),
        (
            {"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
            "transformers",
            "private-configured-model",
            "local_preferred",
            "local_policy",
            "outside_allowlist",
        ),
        (
            {"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
            "transformers",
            "test-local",
            "cloud_only",
            "local_policy",
            "route_unavailable",
        ),
        (
            {"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
            "openai",
            "test-local",
            "local_preferred",
            "local_policy",
            "route_unavailable",
        ),
    ],
)
def test_draft_model_review_reports_policy_without_claiming_model_availability(
    definitions, monkeypatch, policy, provider, model, mode, expected, configured
):
    from rex import config

    reads = []

    def read_config(*, reload):
        assert reload
        reads.append(True)
        return config.AppConfig(
            llm_provider=provider, llm_model=model, llm_routing_mode=mode, openai_model="test-cloud"
        )

    monkeypatch.setattr(config, "load_config", read_config)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(replace(draft, model_policy=policy), actor_user_id=OWNER)
    result = manage_workspaces(
        request(
            action="inspect_agent_draft_references",
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: True,
    )
    assert result == {
        "status": "draft_references_checked",
        "capabilities": "none",
        "skills": "none",
        "model": expected,
        "configuredModel": configured,
        "residentModel": (
            "unavailable" if configured == "matches_configuration" else "not_applicable"
        ),
        "runtimePolicy": "supported",
    }
    assert len(reads) == (1 if expected == "local_policy" else 0)
    if configured == "matches_configuration":
        revision = definition_revision(draft)

        def observe_model(reviewed, digest, visit_open):
            assert reviewed == draft and digest == revision
            assert visit_open()
            return "busy"

        live_result = manage_workspaces(
            request(
                action="inspect_agent_draft_references",
                agent_id=draft.agent_id,
                workspace=draft.workspace_scope,
                expected_revision=revision,
            ),
            visit_open=lambda: True,
            inspect_resident=observe_model,
        )
        assert live_result == {**result, "residentModel": "busy"}


@pytest.mark.parametrize("change", ["draft_replaced", "workspace_revoked", "final_grant_replaced"])
def test_draft_model_review_retires_on_private_authority_change(definitions, monkeypatch, change):
    from rex import config

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            draft,
            model_policy={"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
        ),
        actor_user_id=OWNER,
    )
    observations = []

    def read_config(*, reload):
        assert reload
        if change == "draft_replaced":
            definitions.save(replace(draft, name="Replaced draft"), actor_user_id=OWNER)
        if change == "final_grant_replaced" and observations:
            manage_workspaces(request(action="set", workspace="own-project", allowed=False))
            manage_workspaces(request(action="set", workspace="own-project", allowed=True))
        return config.AppConfig(llm_provider="transformers", llm_model="test-local")

    def observe_model(_draft, _revision, can_read):
        assert can_read()
        if change == "workspace_revoked":
            manage_workspaces(request(action="set", workspace="own-project", allowed=False))
        observations.append(can_read())
        return "ready"

    monkeypatch.setattr(config, "load_config", read_config)
    result = manage_workspaces(
        request(
            action="inspect_agent_draft_references",
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: True,
        inspect_resident=observe_model,
    )
    assert result == {"status": "draft_conflict"}
    expected_observations = {
        "draft_replaced": [],
        "workspace_revoked": [False],
        "final_grant_replaced": [True],
    }
    assert observations == expected_observations[change]


@pytest.mark.parametrize(
    ("skill_owner", "skill_version", "dependency_state", "expected"),
    [
        (OWNER, "v1", "current", "resolved"),
        (OWNER, "v2", "current", "unavailable"),
        (OTHER, "v1", "current", "unavailable"),
        (OWNER, "v1", "legacy", "unavailable"),
        (OWNER, "v1", "changed", "unavailable"),
        (OWNER, "v1", "disabled", "unavailable"),
        (OWNER, "v1", "unconfigured", "unavailable"),
        (OWNER, "v1", "permission-granted", "resolved"),
        (OWNER, "v1", "permission-missing-record-grant", "unavailable"),
        (OWNER, "v1", "permission-missing-current-grant", "unavailable"),
        (OWNER, "v1", "permission-other-owner", "unavailable"),
        (OWNER, "v1", "permission-read-outage", "unavailable"),
        (OWNER, "v1", "permission-read-revokes-procedure", "unavailable"),
        (OWNER, "v1", "no-allowance", "unavailable"),
        (OWNER, "v1", "explicit-deny", "unavailable"),
        (OWNER, "v1", "approval-required", "unavailable"),
    ],
)
def test_draft_reads_only_exact_versioned_private_procedure(
    definitions, monkeypatch, skill_owner, skill_version, dependency_state, expected
):
    from rex.permissions import get_permissions, grant_permission

    requires_permissions = dependency_state.startswith("permission-")
    card = Capability(
        name="time_now",
        description="Synthetic time reader",
        procedure_version="1",
        required_permissions=("ha_control",) if requires_permissions else (),
    )
    fingerprint = procedure_dependency_fingerprint([card])
    assert fingerprint is not None
    registry = CapabilityRegistry()
    registry.register(
        replace(
            card,
            procedure_version="2" if dependency_state == "changed" else card.procedure_version,
            enabled=dependency_state != "disabled",
            integration_state="unconfigured" if dependency_state == "unconfigured" else None,
        )
    )
    monkeypatch.setattr(
        "rex.tools.registry.get_default_registry",
        lambda: SimpleNamespace(capability_registry=registry),
    )
    memory = ProceduralMemory()
    procedure = seed_verified_procedure(
        memory,
        lifecycle_from_legacy_status("verified", action_id="fixture-action"),
        ProcedureDefinition(
            name="Private fixture skill",
            description="Synthetic private skill",
            capabilities=("time_now",),
            required_permissions=("computer_control",) if requires_permissions else (),
            version="v1",
            dependency_fingerprint="fixture-v1" if dependency_state == "legacy" else fingerprint,
            steps=("time_now",),
        ),
        owner_id=skill_owner,
        scope=ProcedureScope.USER,
    )
    if requires_permissions:
        grantee = OTHER if dependency_state == "permission-other-owner" else OWNER
        if dependency_state != "permission-missing-current-grant":
            grant_permission(grantee, "ha_control")
        if dependency_state != "permission-missing-record-grant":
            grant_permission(grantee, "computer_control")

    if dependency_state == "permission-read-outage":

        def unavailable(_owner):
            raise OSError("synthetic permission store outage")

        monkeypatch.setattr("rex.permissions.get_permissions", unavailable)
    elif dependency_state == "permission-read-revokes-procedure":

        def read_and_revoke(owner):
            grants = get_permissions(owner)
            memory.revoke(procedure.procedure_id, requester_user_id=OWNER)
            return grants

        monkeypatch.setattr("rex.permissions.get_permissions", read_and_revoke)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    bindings = (
        []
        if dependency_state == "no-allowance"
        else [
            {
                "capability_id": card.id,
                "effect": "allow",
                "requires_approval": dependency_state == "approval-required",
            }
        ]
    )
    if dependency_state == "explicit-deny":
        bindings.append({"capability_id": card.id, "effect": "deny", "requires_approval": False})
    draft = definitions.save(
        replace(
            draft,
            skill_refs=(f"{procedure.procedure_id}@{skill_version}",),
            capability_bindings=tuple(bindings),
        ),
        actor_user_id=OWNER,
    )
    query = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )
    with pytest.raises(PermissionError):
        manage_workspaces(query | {"user": OTHER}, visit_open=lambda: True)
    result = manage_workspaces(query, visit_open=lambda: True)
    if skill_owner != OWNER or skill_version != "v1":
        assert result.pop("obsoleteProcedures")["count"] == 1
    if bindings or skill_owner != OWNER or skill_version != "v1":
        assert result.pop("draft")["revision"] == definition_revision(draft)
    if bindings:
        assert result.pop("removableCapabilities") == [card.id]
        assert result.pop("workspaceGrantRevision") == read_agent_workspace_grant_revision(
            OWNER, draft.workspace_scope
        )
    assert result == {
        "status": "draft_references_checked",
        "capabilities": "resolved" if bindings else "none",
        "skills": expected,
        "model": "none",
        "configuredModel": "not_applicable",
        "residentModel": "not_applicable",
        "runtimePolicy": "supported",
    }
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft


@pytest.mark.parametrize("retire", ["workspace", "revision"])
def test_draft_capability_review_rechecks_after_catalog_read(definitions, monkeypatch, retire):
    from rex.tools import registry

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    catalog = registry.get_default_registry()

    def retire_during_catalog_read():
        if retire == "workspace":
            set_agent_workspace_grant(
                OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        else:
            definitions.save(replace(draft, name="Changed"), actor_user_id=OWNER)
        return catalog

    monkeypatch.setattr(registry, "get_default_registry", retire_during_catalog_read)
    assert manage_workspaces(
        request(
            action="inspect_agent_draft_references",
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: True,
    ) == {"status": "draft_conflict"}


@pytest.mark.parametrize(
    ("withdraw_during", "replacement"),
    [
        (None, None),
        ("configuration", None),
        ("resident", None),
        (None, "another-allowed-model"),
        (None, "outside-model"),
    ],
)
def test_draft_reference_review_reports_current_procedure_after_model_checks(
    definitions, monkeypatch, withdraw_during, replacement
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    card = get_default_registry().capability_registry.get("time_now")
    assert card is not None
    fingerprint = procedure_dependency_fingerprint([card])
    assert fingerprint is not None
    memory = ProceduralMemory()
    procedure = seed_verified_procedure(
        memory,
        lifecycle_from_legacy_status("verified", action_id="fixture-model-review"),
        ProcedureDefinition(
            name="Private fixture skill",
            description="Synthetic private skill",
            capabilities=(card.id,),
            version="v1",
            dependency_fingerprint=fingerprint,
            steps=(card.id,),
        ),
        owner_id=OWNER,
        scope=ProcedureScope.USER,
    )
    draft = definitions.save(
        replace(
            original,
            capability_bindings=({"capability_id": card.id, "effect": "allow"},),
            skill_refs=(f"{procedure.procedure_id}@{procedure.version}",),
            model_policy={
                "allowed_providers": ["transformers"],
                "allowed_models": ["test-local", "another-allowed-model"],
            },
        ),
        actor_user_id=OWNER,
    )

    current_model = "test-local"
    resident_observed = False
    inspect_skills = workspace_bridge.inspect_skill_references

    def read_route(**_):
        if withdraw_during == "configuration":
            memory.revoke(procedure.procedure_id, requester_user_id=OWNER)
        return ProviderRouteSelection("transformers", current_model)

    def inspect_and_change_route(checked, *, can_read):
        nonlocal current_model
        status = inspect_skills(checked, can_read=can_read)
        if resident_observed and replacement is not None:
            current_model = replacement
        return status

    def observe_model(_draft, revision, can_read):
        nonlocal resident_observed
        assert revision == definition_revision(draft)
        assert can_read()
        assert current_model == "test-local"
        resident_observed = True
        if withdraw_during == "resident":
            memory.revoke(procedure.procedure_id, requester_user_id=OWNER)
        return "ready"

    monkeypatch.setattr(workspace_bridge, "configured_agent_route", read_route)
    monkeypatch.setattr(workspace_bridge, "inspect_skill_references", inspect_and_change_route)
    result = manage_workspaces(
        request(
            action="inspect_agent_draft_references",
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: True,
        inspect_resident=observe_model,
    )
    assert result["status"] == "draft_references_checked"
    assert resident_observed
    if replacement == "outside-model":
        assert result["configuredModel"] == "outside_allowlist"
        assert result["residentModel"] == "not_applicable"
    else:
        assert result["configuredModel"] == "matches_configuration"
        assert result["residentModel"] == ("ready" if replacement is None else "unavailable")
    assert result["skills"] == ("resolved" if withdraw_during is None else "unavailable")
    assert "obsoleteProcedures" not in result
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft


def test_draft_reference_review_requires_a_live_visit(definitions, monkeypatch):
    from rex.tools import registry

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    query = request(
        action="inspect_agent_draft_references",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(query)
    with pytest.raises(PermissionError):
        manage_workspaces(query, visit_open=lambda: False)

    catalog = registry.get_default_registry()
    visit_open = True

    def retire_during_catalog_read():
        nonlocal visit_open
        visit_open = False
        return catalog

    monkeypatch.setattr(registry, "get_default_registry", retire_during_catalog_read)
    assert manage_workspaces(query, visit_open=lambda: visit_open) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft


@pytest.mark.parametrize("action", ["inspect_agent_draft_references", "validate_agent_draft"])
def test_draft_procedure_snapshot_stops_before_open_when_visit_retires(
    definitions, monkeypatch, action
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(original, skill_refs=("proc_0123456789abcdef01234567@v1",)),
        actor_user_id=OWNER,
    )
    snapshot = ProceduralMemory()._private_path(OWNER)
    snapshot.write_text('{"schema_version": 1, "procedures": []}', encoding="utf-8")
    visit_open = True
    opens = []
    check_path = ProceduralMemory._require_store_path
    open_path = Path.open

    def retire(path):
        nonlocal visit_open
        check_path(path)
        if path == snapshot:
            visit_open = False

    def observe_open(path, *args, **kwargs):
        if path == snapshot:
            opens.append(path)
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(ProceduralMemory, "_require_store_path", staticmethod(retire))
    monkeypatch.setattr(Path, "open", observe_open)
    result = manage_workspaces(
        request(
            action=action,
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: visit_open,
    )
    assert result == {"status": "draft_conflict"}
    assert not visit_open
    assert not opens
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft


@pytest.mark.parametrize(
    "retirement", ["catalog_edit", "model_only_draft_edit", "skill_edit", "skill_revocation"]
)
def test_draft_reference_review_skips_reads_after_retirement(definitions, monkeypatch, retirement):
    from bridge import rex_agent_workspaces_bridge as bridge

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    procedure_refs = (
        () if retirement == "model_only_draft_edit" else ("proc_0123456789abcdef01234567@v1",)
    )
    draft = definitions.save(
        replace(
            original,
            skill_refs=procedure_refs,
            model_policy={"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
        ),
        actor_user_id=OWNER,
    )
    remaining_reads = []

    def review_catalog(_draft):
        if retirement in {"catalog_edit", "model_only_draft_edit"}:
            definitions.save(replace(draft, name="Edited during catalog read"), actor_user_id=OWNER)
        return "resolved", [], []

    def review_skills(checked, *, can_read):
        if not checked.skill_refs:
            return "none"
        assert can_read()
        remaining_reads.append("skills")
        if retirement == "skill_edit":
            definitions.save(replace(draft, name="Edited during skill read"), actor_user_id=OWNER)
        if retirement == "skill_revocation":
            set_agent_workspace_grant(
                OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        return "resolved"

    def review_config(**_):
        remaining_reads.append("config")
        return ProviderRouteSelection("transformers", "other")

    monkeypatch.setattr(bridge, "_review_draft_capabilities", review_catalog)
    monkeypatch.setattr(bridge, "inspect_skill_references", review_skills)
    monkeypatch.setattr(bridge, "configured_agent_route", review_config)
    result = manage_workspaces(
        request(
            action="inspect_agent_draft_references",
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: True,
    )

    assert result == {"status": "draft_conflict"}
    assert remaining_reads == (["skills"] if retirement.startswith("skill_") else [])


def test_resident_draft_model_review_cancels_when_the_visit_closes(definitions, monkeypatch):
    import asyncio

    from bridge import rex_agent_workspaces_bridge as workspace_bridge

    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    visit_open = True
    cancelled = False

    async def observe(_state_dir, **_target):
        nonlocal visit_open, cancelled
        visit_open = False
        try:
            await asyncio.Future()
        finally:
            cancelled = True

    monkeypatch.setattr(workspace_bridge, "inspect_resident_agent_model", observe)
    assert (
        workspace_bridge._inspect_resident_model(
            draft, definition_revision(draft), lambda: visit_open
        )
        == "unavailable"
    )
    assert cancelled


def test_draft_review_discards_a_revision_changed_at_final_grant_read(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    edited = replace(draft, name="Concurrent edit")
    grant_reads = 0

    def read_grant(owner, workspace):
        nonlocal grant_reads
        grant_reads += 1
        if grant_reads == 4:
            definitions.save(edited, actor_user_id=OWNER)
        return read_agent_workspace_grant_revision(owner, workspace)

    monkeypatch.setattr(workspace_bridge, "read_agent_workspace_grant_revision", read_grant)
    assert manage_workspaces(
        request(
            action="inspect_agent_draft_references",
            agent_id=draft.agent_id,
            workspace=draft.workspace_scope,
            expected_revision=definition_revision(draft),
        ),
        visit_open=lambda: True,
    ) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == edited


@pytest.mark.parametrize(
    "scenario",
    [
        "resolve",
        "missing-capability",
        "route-changed",
        "grant-revoked",
        "visit-retired",
        "draft-edited",
        "invalid-runtime-limit",
        "unsupported-runtime-policy",
    ],
)
def test_draft_validation_is_bound_to_private_revision_and_current_references(
    definitions, monkeypatch, scenario
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            original,
            capability_bindings=(
                {
                    "capability_id": (
                        "missing-capability" if scenario == "missing-capability" else "time_now"
                    ),
                    "effect": "allow",
                },
            ),
            model_policy={
                "allowed_providers": ["transformers"],
                "allowed_models": ["fixture-local"],
            },
            resource_policy={"max_tool_calls": 65} if scenario == "invalid-runtime-limit" else {},
            retry_policy={"retry_mutations": 1} if scenario == "unsupported-runtime-policy" else {},
        ),
        actor_user_id=OWNER,
    )
    query = request(
        action="validate_agent_draft",
        agent_id=draft.agent_id,
        workspace=draft.workspace_scope,
        expected_revision=definition_revision(draft),
    )
    with pytest.raises(ValueError):
        manage_workspaces(query)
    with pytest.raises(PermissionError):
        manage_workspaces(query | {"user": OTHER}, visit_open=lambda: True)
    with pytest.raises(PermissionError):
        manage_workspaces(query, visit_open=lambda: False)
    expected = draft
    if scenario == "draft-edited":
        expected = definitions.save(replace(draft, name="New draft"), actor_user_id=OWNER)
    config_reads = 0
    visit_open = True

    def current_config():
        nonlocal config_reads, visit_open
        config_reads += 1
        if scenario == "grant-revoked":
            set_agent_workspace_grant(
                OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        elif scenario == "visit-retired":
            visit_open = False
        return SimpleNamespace(
            llm=SimpleNamespace(llm_provider="transformers"),
            llm_model="other-model" if scenario == "route-changed" else "fixture-local",
            llm_routing_mode="local_only",
        )

    monkeypatch.setattr("rex.config.load_config", current_config)
    result = manage_workspaces(query, visit_open=lambda: visit_open)
    saved = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    if scenario == "resolve":
        assert result == {
            "status": "draft_validated",
            "draft": {
                "agentId": draft.agent_id,
                "scope": draft.workspace_scope,
                "name": draft.name,
                "revision": definition_revision(saved),
            },
        }
        assert saved == replace(
            draft, lifecycle_status=AgentLifecycle.VALIDATED, updated_at=saved.updated_at
        )
        assert manage_workspaces(query, visit_open=lambda: visit_open) == {
            "status": "draft_conflict"
        }
    else:
        assert result == {
            "status": (
                "draft_conflict"
                if scenario in {"grant-revoked", "visit-retired", "draft-edited"}
                else "draft_validation_blocked"
            )
        }
        assert saved == expected
    assert config_reads == (
        0
        if scenario
        in {
            "draft-edited",
            "missing-capability",
            "invalid-runtime-limit",
            "unsupported-runtime-policy",
        }
        else 1
    )


@pytest.mark.parametrize(
    "scenario", ["approve", "stale", "retired", "revoked", "replacement_grant", "unresolved"]
)
@pytest.mark.parametrize("source", [AgentLifecycle.VALIDATED, AgentLifecycle.REVOKED])
def test_approval_is_bound_to_exact_revision_and_live_owner_visit(
    definitions, monkeypatch, scenario, source
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    validated = definitions.save(replace(draft, lifecycle_status=source), actor_user_id=OWNER)
    revoked = source is AgentLifecycle.REVOKED
    preview = "get_revoked_agent_draft" if revoked else "get_validated_agent_draft"
    wrong_preview = "get_validated_agent_draft" if revoked else "get_revoked_agent_draft"
    query = request(
        action=preview,
        agent_id=validated.agent_id,
        workspace=validated.workspace_scope,
        expected_revision=definition_revision(validated),
    )
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(query)
    with pytest.raises(PermissionError):
        manage_workspaces(query | {"user": OTHER}, visit_open=lambda: True)
    with pytest.raises(PermissionError):
        manage_workspaces(query, visit_open=lambda: False)
    with monkeypatch.context() as preview_context:
        preview_context.setattr(
            "bridge.rex_agent_workspaces_bridge._resolve_draft_references",
            lambda checked, *, can_read: () if checked == validated and can_read() else None,
        )
        reviewed = manage_workspaces(query, visit_open=lambda: True)
        assert reviewed["status"] == "draft_approval_ready"
        assert manage_workspaces(query | {"action": wrong_preview}, visit_open=lambda: True) == {
            "status": "draft_conflict"
        }
        assert definitions.get(OWNER, validated.agent_id, actor_user_id=OWNER) == validated
    approval = query | {
        "action": "reapprove_agent" if revoked else "approve_agent_draft",
        "workspace_grant_revision": reviewed["workspaceGrantRevision"],
        "confirmed_approval": reviewed["approvalDigest"],
    }
    wrong_action = "approve_agent_draft" if revoked else "reapprove_agent"
    assert manage_workspaces(approval | {"action": wrong_action}, visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(approval)
    with pytest.raises(PermissionError):
        manage_workspaces(approval | {"user": OTHER}, visit_open=lambda: True)

    expected = validated
    if scenario == "stale":
        expected = definitions.save(replace(validated, name="Changed"), actor_user_id=OWNER)
    if scenario == "replacement_grant":
        workspace = validated.workspace_scope
        set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
        set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    visit_open = True

    def references_resolve(checked, *, can_read):
        assert can_read()
        nonlocal visit_open
        assert checked == validated
        if scenario == "retired":
            visit_open = False
        if scenario == "revoked":
            set_agent_workspace_grant(
                OWNER, validated.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        return None if scenario == "unresolved" else ()

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge._resolve_draft_references", references_resolve
    )
    outcome = manage_workspaces(approval, visit_open=lambda: visit_open)
    saved = definitions.get(OWNER, validated.agent_id, actor_user_id=OWNER)
    if scenario == "approve":
        assert outcome == {
            "status": "draft_approved",
            "draft": {
                "agentId": saved.agent_id,
                "scope": saved.workspace_scope,
                "name": saved.name,
                "revision": definition_revision(saved),
            },
        }
        assert saved == replace(
            validated, lifecycle_status=AgentLifecycle.APPROVED, updated_at=saved.updated_at
        )
        assert manage_workspaces(approval, visit_open=lambda: True) == {"status": "draft_conflict"}
        assert manage_workspaces(request())["localAgents"] == []
    else:
        assert saved == expected
        assert outcome == {
            "status": "draft_validation_blocked" if scenario == "unresolved" else "draft_conflict"
        }


def test_reapproval_and_activation_are_bound_to_one_granted_workspace(definitions, monkeypatch):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    revoked = definitions.save(
        replace(
            original,
            lifecycle_status=AgentLifecycle.REVOKED,
            model_policy={
                "allowed_providers": ["transformers"],
                "allowed_models": ["fixture-local"],
            },
        ),
        actor_user_id=OWNER,
    )
    scope = revoked.workspace_scope
    for workspace in (scope, "second-project"):
        set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    route = Mock(return_value=ProviderRouteSelection("transformers", "fixture-local"))
    monkeypatch.setattr(workspace_bridge, "configured_agent_route", route)
    review = request(
        action="get_revoked_agent_draft",
        agent_id=revoked.agent_id,
        expected_revision=definition_revision(revoked),
        workspace=scope,
    )
    approve = review | {
        "action": "reapprove_agent",
        "workspace_grant_revision": read_agent_workspace_grant_revision(OWNER, scope),
    }
    for payload in (review, approve):
        wrong_scope = payload | {"workspace": "second-project"}
        if "workspace_grant_revision" in wrong_scope:
            wrong_scope["workspace_grant_revision"] = read_agent_workspace_grant_revision(
                OWNER, "second-project"
            )
            assert wrong_scope["workspace_grant_revision"] is not None
            wrong_scope["confirmed_approval"] = approval_review_digest(
                definition_revision(revoked), wrong_scope["workspace_grant_revision"], ()
            )
        result = manage_workspaces(wrong_scope, visit_open=lambda: True)
        assert result == {"status": "draft_conflict"}
    route.assert_not_called()
    preview = manage_workspaces(review, visit_open=lambda: True)
    assert preview["status"] == "draft_approval_ready"
    assert preview["workspaceGrantRevision"] == approve["workspace_grant_revision"]
    assert definitions.get(OWNER, revoked.agent_id, actor_user_id=OWNER) == revoked
    approve["confirmed_approval"] = preview["approvalDigest"]
    receipt = manage_workspaces(approve, visit_open=lambda: True)
    approved = definitions.get(OWNER, revoked.agent_id, actor_user_id=OWNER)
    assert approved.lifecycle_status is AgentLifecycle.APPROVED
    assert receipt == {
        "status": "draft_approved",
        "draft": workspace_bridge._draft_summary(approved),
    }
    assert manage_workspaces(approve, visit_open=lambda: True) == {"status": "draft_conflict"}
    grant = read_agent_workspace_grant_revision(OWNER, scope)
    assert grant is not None
    digest = activation_review_digest(definition_revision(approved), grant)
    activate = review | {
        "action": "activate_agent_draft",
        "expected_revision": definition_revision(approved),
        "confirmed_activation": digest,
    }

    def revoke_during_request(checked, review_digest, can_continue):
        assert checked == approved and review_digest == digest
        assert can_continue()
        set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=False)
        assert not can_continue()
        return "activated"

    monkeypatch.setattr(workspace_bridge, "_activate_resident", revoke_during_request)
    with pytest.raises(PermissionError):
        manage_workspaces(activate, visit_open=lambda: True)
    assert read_agent_workspace_grants(OWNER) == frozenset({"second-project"})
    assert definitions.get(OWNER, revoked.agent_id, actor_user_id=OWNER) == approved


@pytest.mark.parametrize("source", [AgentLifecycle.VALIDATED, AgentLifecycle.REVOKED])
def test_approval_rejects_same_version_procedure_revalidated_during_confirmation(
    definitions, monkeypatch, source
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    card = get_default_registry().capability_registry.procedure_read_dependencies()["time_now"]
    fingerprint = procedure_dependency_fingerprint([card])
    assert fingerprint is not None
    memory = ProceduralMemory()
    procedure = seed_verified_procedure(
        memory,
        lifecycle_from_legacy_status("verified", action_id="approval-review-read"),
        ProcedureDefinition(
            name="Private fixture procedure",
            capabilities=(card.id,),
            version="v1",
            dependency_fingerprint=fingerprint,
            steps=(card.id,),
        ),
        owner_id=OWNER,
        scope=ProcedureScope.USER,
    )
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    target = definitions.save(
        replace(
            draft,
            lifecycle_status=source,
            capability_bindings=({"capability_id": card.id, "effect": "allow"},),
            skill_refs=(f"{procedure.procedure_id}@{procedure.version}",),
            model_policy={"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
        ),
        actor_user_id=OWNER,
    )
    monkeypatch.setattr(
        workspace_bridge,
        "configured_agent_route",
        lambda: ProviderRouteSelection("transformers", "test-local"),
    )
    revoked = source is AgentLifecycle.REVOKED
    query = request(
        action="get_revoked_agent_draft" if revoked else "get_validated_agent_draft",
        agent_id=target.agent_id,
        workspace=target.workspace_scope,
        expected_revision=definition_revision(target),
    )
    review = manage_workspaces(query, visit_open=lambda: True)
    assert review["status"] == "draft_approval_ready"
    assert procedure.name not in str(review)

    updated = memory.revalidate(
        procedure.procedure_id,
        requester_user_id=OWNER,
        outcome=lifecycle_from_legacy_status("verified", action_id="later-review-read"),
        dependency_fingerprint=fingerprint,
    )
    assert updated.version == procedure.version and updated != procedure
    decision = query | {
        "action": "reapprove_agent" if revoked else "approve_agent_draft",
        "workspace_grant_revision": review["workspaceGrantRevision"],
        "confirmed_approval": review["approvalDigest"],
    }

    assert manage_workspaces(decision, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, target.agent_id, actor_user_id=OWNER) == target
    fresh = manage_workspaces(query, visit_open=lambda: True)
    assert fresh["approvalDigest"] != review["approvalDigest"]
    accepted = manage_workspaces(
        decision | {"confirmed_approval": fresh["approvalDigest"]}, visit_open=lambda: True
    )
    assert accepted["status"] == "draft_approved"


@pytest.mark.parametrize(
    "state", ["ready", "unavailable", "draft_conflict", "retired", "replaced", "replaced_before"]
)
@pytest.mark.parametrize("source", [AgentLifecycle.PAUSED, AgentLifecycle.APPROVED])
def test_activation_preview_rechecks_current_revision_after_resident_read(
    definitions, monkeypatch, state, source
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    target = definitions.save(replace(draft, lifecycle_status=source), actor_user_id=OWNER)
    paused = source is AgentLifecycle.PAUSED
    query = request(
        action="get_paused_agent_draft" if paused else "get_approved_agent_draft",
        agent_id=target.agent_id,
        workspace=target.workspace_scope,
        expected_revision=definition_revision(target),
    )
    live = True
    expected = target
    observations = []

    if state == "replaced_before":
        original_get = AgentDefinitionStore.get

        def get_then_replace(store, *args, **kwargs):
            nonlocal expected
            checked = original_get(store, *args, **kwargs)
            if checked == target and expected == target:
                expected = definitions.save(replace(target, name="Changed"), actor_user_id=OWNER)
            return checked

        monkeypatch.setattr(AgentDefinitionStore, "get", get_then_replace)

    def inspect_resident(checked, revision, can_read):
        nonlocal live, expected
        assert can_read() and checked == target and revision == definition_revision(target)
        observations.append(revision)
        if state == "retired":
            live = False
        elif state == "replaced":
            expected = definitions.save(replace(target, name="Changed"), actor_user_id=OWNER)
        return "ready" if state in {"retired", "replaced", "replaced_before"} else state

    result = manage_workspaces(query, visit_open=lambda: live, inspect_resident=inspect_resident)
    if state == "ready":
        grant = read_agent_workspace_grant_revision(OWNER, target.workspace_scope)
        assert grant is not None
        assert result == {
            "status": "draft_resume_ready" if paused else "draft_activation_ready",
            "draft": workspace_bridge._draft_summary(target),
            "activationDigest": activation_review_digest(definition_revision(target), grant),
        }
    else:
        assert result == {
            "status": "activation_blocked" if state == "unavailable" else "draft_conflict"
        }
    assert definitions.get(OWNER, target.agent_id, actor_user_id=OWNER) == expected
    assert observations == ([] if state == "replaced_before" else [definition_revision(target)])


@pytest.mark.parametrize("source", [AgentLifecycle.APPROVED, AgentLifecycle.PAUSED])
@pytest.mark.parametrize("replace_during", ["resident review", "native confirmation"])
def test_activation_review_requires_exact_linked_procedure(
    definitions, monkeypatch, source, replace_during
):
    from rex.assistant import Assistant

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    card = get_default_registry().capability_registry.procedure_read_dependencies()["time_now"]
    fingerprint = procedure_dependency_fingerprint([card])
    assert fingerprint is not None
    memory = ProceduralMemory()
    procedure = seed_verified_procedure(
        memory,
        lifecycle_from_legacy_status("verified", action_id="reviewed-read"),
        ProcedureDefinition(
            name="Private fixture skill",
            capabilities=(card.id,),
            version="v1",
            dependency_fingerprint=fingerprint,
            steps=(card.id,),
        ),
        owner_id=OWNER,
        scope=ProcedureScope.USER,
    )
    target = definitions.save(
        replace(
            draft,
            lifecycle_status=source,
            capability_bindings=({"capability_id": card.id, "effect": "allow"},),
            skill_refs=(f"{procedure.procedure_id}@{procedure.version}",),
            model_policy={"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
        ),
        actor_user_id=OWNER,
    )
    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")
    assistant._llm = SimpleNamespace(
        provider="transformers",
        active_model_name=lambda: "test-local",
        agent_model_resident_state=lambda: "ready",
    )
    monkeypatch.setattr(
        "rex.agents.policy.configured_agent_route",
        lambda **_: ProviderRouteSelection("transformers", "test-local"),
    )

    def revalidate():
        updated = memory.revalidate(
            procedure.procedure_id,
            requester_user_id=OWNER,
            outcome=lifecycle_from_legacy_status("verified", action_id="subsequent-read"),
            dependency_fingerprint=fingerprint,
        )
        assert updated.version == procedure.version and updated != procedure

    def inspect(checked, revision, can_read):
        state = assistant.inspect_agent_draft_model(
            owner=checked.owner_user_id,
            agent_id=checked.agent_id,
            workspace_scope=checked.workspace_scope,
            revision=revision,
            is_current_visit=can_read,
        )
        if replace_during == "resident review":
            revalidate()
        return state

    paused = source is AgentLifecycle.PAUSED
    query = request(
        action="get_paused_agent_draft" if paused else "get_approved_agent_draft",
        agent_id=target.agent_id,
        workspace=target.workspace_scope,
        expected_revision=definition_revision(target),
    )
    preview = manage_workspaces(query, visit_open=lambda: True, inspect_resident=inspect)
    if replace_during == "resident review":
        assert preview == {"status": "activation_blocked"}
        return

    assert preview["status"] == ("draft_resume_ready" if paused else "draft_activation_ready")
    revalidate()
    confirmation = query | {
        "action": "resume_agent" if paused else "activate_agent_draft",
        "confirmed_activation": preview["activationDigest"],
    }
    send = Mock(return_value="activated")
    monkeypatch.setattr(workspace_bridge, "_activate_resident", send)
    assert manage_workspaces(confirmation, visit_open=lambda: True) == {"status": "draft_conflict"}
    send.assert_not_called()

    def activate(digest):
        return assistant.activate_confirmed_agent_draft(
            owner=OWNER,
            agent_id=target.agent_id,
            workspace_scope=target.workspace_scope,
            confirmed_activation=digest,
            is_current_visit=lambda: True,
        )

    assert activate(preview["activationDigest"]) == "draft_conflict"
    assert definitions.get(OWNER, target.agent_id, actor_user_id=OWNER) == target
    fresh = manage_workspaces(query, visit_open=lambda: True, inspect_resident=inspect)
    assert fresh["activationDigest"] != preview["activationDigest"]
    assert activate(fresh["activationDigest"]) == "activated"


@pytest.mark.parametrize("source", [AgentLifecycle.APPROVED, AgentLifecycle.PAUSED])
def test_agent_activation_rechecks_configured_route_after_resident_probe(
    definitions, monkeypatch, source
):
    from rex.assistant import Assistant

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    target = definitions.save(
        replace(
            draft,
            lifecycle_status=source,
            model_policy={
                "allowed_providers": ["transformers"],
                "allowed_models": ["test-local", "another-local"],
            },
        ),
        actor_user_id=OWNER,
    )
    configured_model = "test-local"

    def resident_state():
        nonlocal configured_model
        configured_model = "another-local"
        return "ready"

    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")
    assistant._llm = SimpleNamespace(
        provider="transformers",
        active_model_name=lambda: "test-local",
        agent_model_resident_state=resident_state,
    )
    monkeypatch.setattr(
        "rex.agents.policy.configured_agent_route",
        lambda **_: ProviderRouteSelection("transformers", configured_model),
    )
    workspace = target.workspace_scope
    revision = definition_revision(target)
    grant = read_agent_workspace_grant_revision(OWNER, workspace)
    assert grant is not None

    state = assistant.inspect_agent_draft_model(
        owner=OWNER,
        agent_id=target.agent_id,
        workspace_scope=workspace,
        revision=revision,
        is_current_visit=lambda: True,
    )
    configured_model = "test-local"
    activated = assistant.activate_confirmed_agent_draft(
        owner=OWNER,
        agent_id=target.agent_id,
        workspace_scope=workspace,
        confirmed_activation=activation_review_digest(revision, grant),
        is_current_visit=lambda: True,
    )
    assert (state, activated) == ("route_unavailable", "activation_blocked")
    assert definitions.get(OWNER, target.agent_id, actor_user_id=OWNER) == target


@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("source", [AgentLifecycle.APPROVED, AgentLifecycle.PAUSED])
def test_activation_bridge_only_submits_exact_eligible_revision(
    definitions, monkeypatch, retire, source
):
    import asyncio

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    approved = definitions.save(replace(draft, lifecycle_status=source), actor_user_id=OWNER)
    query = request(
        action="get_approved_agent_draft",
        agent_id=approved.agent_id,
        workspace=approved.workspace_scope,
        expected_revision=definition_revision(approved),
    )
    paused = source is AgentLifecycle.PAUSED
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(query)
    with pytest.raises(PermissionError):
        manage_workspaces(query, visit_open=lambda: False)
    assert manage_workspaces(query, visit_open=lambda: True)["status"] == (
        "draft_conflict" if paused else "activation_blocked"
    )
    preview = manage_workspaces(
        query | {"action": "get_paused_agent_draft" if paused else "get_approved_agent_draft"},
        visit_open=lambda: True,
        inspect_resident=lambda *_: "ready",
    )
    query["action"] = "resume_agent" if paused else "activate_agent_draft"
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(query, visit_open=lambda: True)
    query["confirmed_activation"] = preview["activationDigest"]
    wrong_action = "activate_agent_draft" if paused else "resume_agent"
    assert manage_workspaces(query | {"action": wrong_action}, visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    current = True
    stopped = False

    async def send(_state_dir, **kwargs):
        nonlocal current, stopped
        assert kwargs == {
            "owner": OWNER,
            "agent": approved.agent_id,
            "workspace": approved.workspace_scope,
            "confirmed_activation": query["confirmed_activation"],
        }
        if retire:
            current = False
            try:
                await asyncio.sleep(100)
            finally:
                stopped = True
        return "activation_blocked"

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.activate_resident_agent_draft", send)
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(query)
    assert manage_workspaces(query | {"expected_revision": "a" * 64}, visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    set_agent_workspace_grant(OWNER, approved.workspace_scope, actor_user_id=OWNER, allowed=False)
    set_agent_workspace_grant(OWNER, approved.workspace_scope, actor_user_id=OWNER, allowed=True)
    assert manage_workspaces(query, visit_open=lambda: True) == {"status": "draft_conflict"}
    fresh = manage_workspaces(
        {key: value for key, value in query.items() if key != "confirmed_activation"}
        | {"action": "get_paused_agent_draft" if paused else "get_approved_agent_draft"},
        visit_open=lambda: True,
        inspect_resident=lambda *_: "ready",
    )
    fresh_digest = fresh["activationDigest"]
    assert fresh_digest != query["confirmed_activation"]
    query["confirmed_activation"] = fresh_digest
    if retire:
        with pytest.raises(PermissionError, match="visit ended"):
            manage_workspaces(query, visit_open=lambda: current)
        assert stopped
    else:
        assert manage_workspaces(query, visit_open=lambda: current) == {
            "status": "activation_blocked"
        }


@pytest.mark.parametrize("retirement", ["grant", "replacement_grant", "visit"])
def test_authority_ends_while_preparing_rename_prevents_replacement(
    definitions, monkeypatch, retirement
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = manage_workspaces(request())["draftAgents"]
    target = definitions.path_for(OWNER, draft["agentId"])
    old_bytes = target.read_bytes()
    fsync = file_transactions.os.fsync
    visit = True

    def revoke_before_replace(fd):
        nonlocal visit
        fsync(fd)
        if retirement in {"grant", "replacement_grant"}:
            set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
            if retirement == "replacement_grant":
                set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
        else:
            visit = False

    monkeypatch.setattr(file_transactions.os, "fsync", revoke_before_replace)
    result = manage_workspaces(
        request(
            action="rename_agent_draft",
            agent_id=draft["agentId"],
            workspace=draft["scope"],
            expected_revision=draft["revision"],
            workspace_grant_revision=read_agent_workspace_grant_revision(OWNER, draft["scope"]),
            name="Discarded rename",
        ),
        visit_open=lambda: visit,
    )
    assert result == {"status": "draft_conflict"}
    assert target.read_bytes() == old_bytes
    assert manage_workspaces(request())["draftAgents"] == ([] if retirement == "grant" else [draft])


def test_rename_withholds_saved_receipt_after_workspace_grant_replacement(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = manage_workspaces(request())["draftAgents"]
    original_grant = read_agent_workspace_grant_revision(OWNER, draft["scope"])

    def replace_grant(owner, _action, _outcome):
        set_agent_workspace_grant(owner, draft["scope"], actor_user_id=owner, allowed=False)
        set_agent_workspace_grant(owner, draft["scope"], actor_user_id=owner, allowed=True)

    monkeypatch.setattr(workspace_bridge, "_audit_change", replace_grant)
    with pytest.raises(PermissionError, match="workspace access is unavailable"):
        manage_workspaces(
            request(
                action="rename_agent_draft",
                agent_id=draft["agentId"],
                workspace=draft["scope"],
                expected_revision=draft["revision"],
                workspace_grant_revision=original_grant,
                name="Saved name",
            ),
            visit_open=lambda: True,
        )

    assert read_agent_workspace_grant_revision(OWNER, draft["scope"]) != original_grant
    assert definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER).name == "Saved name"


@pytest.mark.parametrize(
    ("preview_action", "action", "fields", "expected_status"),
    [
        ("get_agent_revision", "rename_agent_draft", {"name": "New name"}, "draft_ready"),
        (
            "get_agent_revision",
            "clone_agent_draft",
            {"name": "New draft", "new_agent_id": CLONE_ID},
            "draft_ready",
        ),
        ("get_agent_revision", "archive_agent_draft", {}, "draft_archived"),
        (
            "get_agent_draft_text",
            "set_agent_draft_text",
            {"field": "purpose", "text": "New purpose"},
            "draft_text_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_wall_limit",
            {"seconds": 30},
            "draft_wall_limit_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_private_memory",
            {"allowed": True},
            "draft_private_memory_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_tool_limit",
            {"tool_calls": 2},
            "draft_tool_limit_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_token_limit",
            {"field": "inputTokens", "tokens": 256},
            "draft_token_limit_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_read_retry_limit",
            {"read_retries": 0},
            "draft_read_retry_limit_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_clock",
            {"allowed": True},
            "draft_clock_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_motion",
            {"allowed": True},
            "draft_motion_saved",
        ),
        (
            "get_agent_draft_text",
            "set_agent_draft_automation",
            {"field": "manualTrigger", "selected": True},
            "draft_automation_saved",
        ),
        ("get_agent_draft_model", "set_agent_draft_model", {}, "draft_model_saved"),
    ],
)
def test_reviewed_draft_edit_requires_the_grant_seen_at_preview(
    definitions, monkeypatch, preview_action, action, fields, expected_status
):
    monkeypatch.setattr(
        workspace_bridge,
        "configured_agent_route",
        lambda **_: ProviderRouteSelection("transformers", "fixture/local-model"),
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = manage_workspaces(request())["draftAgents"]
    selection = {
        "agent_id": draft["agentId"],
        "workspace": draft["scope"],
        "expected_revision": draft["revision"],
    }
    preview = manage_workspaces(
        request(action=preview_action, **selection), visit_open=lambda: True
    )
    if action == "set_agent_draft_model":
        fields = {**fields, "confirmed_model": preview["digest"]}
    pending = request(
        action=action,
        **selection,
        **fields,
        workspace_grant_revision=preview["workspaceGrantRevision"],
    )
    manage_workspaces(request(action="set", workspace=draft["scope"], allowed=False))
    manage_workspaces(request(action="set", workspace=draft["scope"], allowed=True))

    assert manage_workspaces(pending, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert manage_workspaces(request())["draftAgents"] == [draft]

    missing_revision = {
        key: value for key, value in pending.items() if key != "workspace_grant_revision"
    }
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(missing_revision, visit_open=lambda: True)

    fresh = manage_workspaces(request(action=preview_action, **selection), visit_open=lambda: True)
    assert fresh["workspaceGrantRevision"] != preview["workspaceGrantRevision"]
    saved = manage_workspaces(
        {**pending, "workspace_grant_revision": fresh["workspaceGrantRevision"]},
        visit_open=lambda: True,
    )
    assert saved["status"] == expected_status


@pytest.mark.parametrize("change", ["none", "revision", "state", "grant", "visit"])
def test_owner_can_archive_only_the_exact_reviewed_draft(definitions, monkeypatch, change):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = manage_workspaces(request())["draftAgents"]
    edit = {
        "action": "archive_agent_draft",
        "agent_id": draft["agentId"],
        "workspace": draft["scope"],
        "expected_revision": draft["revision"],
        "workspace_grant_revision": read_agent_workspace_grant_revision(OWNER, draft["scope"]),
    }
    with pytest.raises(ValueError):
        manage_workspaces(request(**edit))
    with pytest.raises(PermissionError):
        manage_workspaces(request(user=OTHER, **edit), visit_open=lambda: True)
    original = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    other = definitions.get(OTHER, draft["agentId"], actor_user_id=OTHER)
    assert original is not None
    if change == "revision":
        original = definitions.save(replace(original, name="Edited draft"), actor_user_id=OWNER)
    if change == "state":
        original = definitions.save(
            replace(original, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
        )
    visit = True
    if change in {"grant", "visit"}:
        fsync = file_transactions.os.fsync

        def revoke_before_replace(fd):
            nonlocal visit
            fsync(fd)
            if change == "grant":
                set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
            else:
                visit = False

        monkeypatch.setattr(file_transactions.os, "fsync", revoke_before_replace)

    result = manage_workspaces(request(**edit), visit_open=lambda: visit)
    saved = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    assert definitions.get(OTHER, draft["agentId"], actor_user_id=OTHER) == other
    if change == "none":
        assert result == {"status": "draft_archived"}
        assert saved == replace(
            original, lifecycle_status=AgentLifecycle.ARCHIVED, updated_at=saved.updated_at
        )
        assert manage_workspaces(request())["draftAgents"] == []
        assert manage_workspaces(request(**edit), visit_open=lambda: True) == {
            "status": "draft_conflict"
        }
    else:
        assert result == {"status": "draft_conflict"}
        assert saved == original


@pytest.mark.parametrize("restore_grant", [False, True])
def test_desktop_lists_only_disabled_mcp_drafts_in_a_live_granted_workspace(
    definitions, monkeypatch, restore_grant
):
    store = McpServerDefinitionStore()
    for owner, workspace, name in [
        (OWNER, "own-project", "own-draft"),
        (OWNER, "different-project", "other-workspace"),
        (OTHER, "own-project", "different-owner"),
    ]:
        store.save(
            McpServerDefinition(
                server_id=name,
                owner_user_id=owner,
                workspace_scope=workspace,
                endpoint="http://127.0.0.1:19081/mcp",
            ),
            actor_user_id=owner,
            workspace_scope=workspace,
        )
    query = request(action="list_mcp_drafts", workspace="own-project")

    def list_drafts(payload):
        return manage_workspaces(payload, visit_open=lambda: True)

    with pytest.raises(PermissionError):
        list_drafts(query)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    result = list_drafts(query)
    assert result["status"] == "mcp_drafts_ready"
    (draft,) = result["drafts"]
    assert draft.pop("revision").isalnum()
    assert draft == {"serverId": "own-draft", "transport": "http"}
    with pytest.raises(PermissionError):
        list_drafts(query | {"user": OTHER})
    with pytest.raises(PermissionError):
        list_drafts(query | {"workspace": "different-project"})

    load_drafts = McpServerDefinitionStore.list

    def revoke_while_reading(self, *args, **kwargs):
        drafts = load_drafts(self, *args, **kwargs)
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
        if restore_grant:
            set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
        return drafts

    monkeypatch.setattr(McpServerDefinitionStore, "list", revoke_while_reading)
    with pytest.raises(PermissionError):
        list_drafts(query)
    if restore_grant:
        monkeypatch.setattr(McpServerDefinitionStore, "list", load_drafts)
        assert list_drafts(query)["drafts"][0]["serverId"] == "own-draft"


def test_desktop_mcp_draft_inventory_stops_before_storage_when_visit_ends(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    current = True

    def read_grant_revision(owner, workspace):
        nonlocal current
        revision = read_agent_workspace_grant_revision(owner, workspace)
        current = False
        return revision

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grant_revision",
        read_grant_revision,
    )
    monkeypatch.setattr(McpServerDefinitionStore, "list", lambda *_a, **_kw: pytest.fail("read"))

    with pytest.raises(PermissionError):
        manage_workspaces(
            request(action="list_mcp_drafts", workspace="own-project"),
            visit_open=lambda: current,
        )


@pytest.mark.parametrize("withdrawal", ["enumeration", "path_check", "first_read"])
@pytest.mark.parametrize("restore_grant", [False, True])
def test_desktop_mcp_draft_inventory_stops_opening_records_after_workspace_withdrawal(
    definitions, monkeypatch, withdrawal, restore_grant
):
    workspace = "own-project"
    manage_workspaces(request(action="set", workspace=workspace, allowed=True))
    store = McpServerDefinitionStore()
    for server in ("first", "second"):
        store.save(
            McpServerDefinition(
                server, OWNER, workspace_scope=workspace, endpoint="http://127.0.0.1:19081/mcp"
            ),
            actor_user_id=OWNER,
            workspace_scope=workspace,
        )

    def revoke():
        set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
        if restore_grant:
            set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)

    draft_names = McpServerDefinitionStore._draft_names
    require_direct_path = McpServerDefinitionStore._require_direct_path
    open_path = Path.open
    opened = []

    def enumerate_drafts(directory, require_access):
        names = draft_names(directory, require_access)
        if withdrawal == "enumeration":
            revoke()
        return names

    def check_path(path):
        require_direct_path(path)
        if withdrawal == "path_check" and path.name == "server-first.json":
            revoke()

    def open_draft(path, *args, **kwargs):
        if path.name in {"server-first.json", "server-second.json"}:
            opened.append(path.name)
            if withdrawal == "first_read" and path.name == "server-first.json":
                revoke()
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(McpServerDefinitionStore, "_draft_names", staticmethod(enumerate_drafts))
    monkeypatch.setattr(McpServerDefinitionStore, "_require_direct_path", staticmethod(check_path))
    monkeypatch.setattr(Path, "open", open_draft)

    with pytest.raises(PermissionError):
        manage_workspaces(
            request(action="list_mcp_drafts", workspace=workspace), visit_open=lambda: True
        )
    assert opened == (["server-first.json"] if withdrawal == "first_read" else [])


@pytest.fixture
def mcp_endpoint_edit(definitions):
    workspace = "own-project"
    manage_workspaces(request(action="set", workspace=workspace, allowed=True))
    store = McpServerDefinitionStore()
    draft = McpServerDefinition(
        server_id="fixture-mcp",
        owner_user_id=OWNER,
        workspace_scope=workspace,
        endpoint="http://127.0.0.1:19081/mcp",
        request_timeout_seconds=7,
        max_message_bytes=8192,
    )
    store.save(draft, actor_user_id=OWNER, workspace_scope=workspace)
    (row,) = manage_workspaces(
        request(action="list_mcp_drafts", workspace=workspace), visit_open=lambda: True
    )["drafts"]
    edit = request(
        action="replace_mcp_endpoint",
        workspace=workspace,
        server_id=draft.server_id,
        draft_revision=row["revision"],
        endpoint="https://[::1]:19082/catalog",
    )
    return store, draft, edit


def mcp_workspace_revision(workspace):
    return manage_workspaces(
        request(action="list_mcp_drafts", workspace=workspace), visit_open=lambda: True
    )["workspaceRevision"]


@pytest.mark.parametrize("renew_grant", [False, True])
def test_desktop_withholds_mcp_catalog_when_workspace_is_withdrawn_after_review(
    mcp_endpoint_edit, monkeypatch, renew_grant
):
    _, _, edit = mcp_endpoint_edit
    query = {key: value for key, value in edit.items() if key != "endpoint"}
    query["action"] = "review_mcp_catalog"

    def review(*_args, **_kwargs):
        set_agent_workspace_grant(OWNER, edit["workspace"], actor_user_id=OWNER, allowed=False)
        if renew_grant:
            set_agent_workspace_grant(OWNER, edit["workspace"], actor_user_id=OWNER, allowed=True)
        return SimpleNamespace(
            tools=[SimpleNamespace(name="fixture")],
            resources=[SimpleNamespace(name="Fixture Resource")],
            prompts=("fixture_prompt",),
            rejected=0,
        )

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.review_saved_loopback_catalog", review)
    with pytest.raises(PermissionError):
        manage_workspaces(query, visit_open=lambda: True)
    assert (edit["workspace"] in read_agent_workspace_grants(OWNER)) is renew_grant


@pytest.mark.parametrize("scope_change", ["owner", "workspace", "server", "grant", "restored"])
def test_mcp_catalog_review_requires_a_revision_from_the_exact_draft(
    mcp_endpoint_edit, monkeypatch, scope_change
):
    store, draft, edit = mcp_endpoint_edit
    if scope_change == "owner":
        other = replace(draft, owner_user_id=OTHER)
    elif scope_change == "workspace":
        other = replace(draft, workspace_scope="other-project")
    elif scope_change == "server":
        other = replace(draft, server_id="another-mcp")
    elif scope_change == "grant":
        other = draft
        set_agent_workspace_grant(OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False)
    else:
        other = draft
        store.save(
            replace(draft, endpoint=edit["endpoint"]),
            actor_user_id=OWNER,
            workspace_scope=draft.workspace_scope,
        )
    set_agent_workspace_grant(
        other.owner_user_id, other.workspace_scope, actor_user_id=other.owner_user_id, allowed=True
    )
    store.save(other, actor_user_id=other.owner_user_id, workspace_scope=other.workspace_scope)
    discovery = Mock(
        return_value=SimpleNamespace(
            tools=[],
            resources=[SimpleNamespace(name="Fixture Resource")],
            prompts=("fixture_prompt",),
            rejected=0,
        )
    )
    monkeypatch.setattr("rex.mcp.loopback.discover_loopback_catalog", discovery)

    def review(revision):
        return manage_workspaces(
            request(
                user=other.owner_user_id,
                action="review_mcp_catalog",
                workspace=other.workspace_scope,
                server_id=other.server_id,
                draft_revision=revision,
            ),
            visit_open=lambda: True,
        )

    with pytest.raises(PermissionError):
        review(edit["draft_revision"])
    discovery.assert_not_called()

    rows = manage_workspaces(
        request(
            user=other.owner_user_id, action="list_mcp_drafts", workspace=other.workspace_scope
        ),
        visit_open=lambda: True,
    )["drafts"]
    revision = next(row["revision"] for row in rows if row["serverId"] == other.server_id)
    result = review(revision)
    assert result["resources"] == ["Fixture Resource"]
    assert result["prompts"] == ("fixture_prompt",)
    discovery.assert_called_once()


@pytest.mark.parametrize("retirement", ["replacement", "restored", "deadline"])
def test_desktop_catalog_delivery_checks_draft_after_projecting_names(
    mcp_endpoint_edit, monkeypatch, retirement
):
    store, draft, edit = mcp_endpoint_edit
    query = {key: value for key, value in edit.items() if key != "endpoint"}
    query["action"] = "review_mcp_catalog"
    replacement = replace(draft, endpoint=edit["endpoint"])
    retire = False
    now = 0.0
    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.monotonic", lambda: now)

    class Tool:
        @property
        def name(self):
            nonlocal now
            if retire and retirement in {"replacement", "restored"}:
                store.save(replacement, actor_user_id=OWNER, workspace_scope=draft.workspace_scope)
                if retirement == "restored":
                    store.save(draft, actor_user_id=OWNER, workspace_scope=draft.workspace_scope)
            if retire and retirement == "deadline":
                now = 8.0
            return "fixture"

    monkeypatch.setattr(
        "rex.mcp.loopback.discover_loopback_catalog",
        lambda *_args, **_kwargs: SimpleNamespace(
            tools=[Tool()], resources=None, prompts=None, rejected=0
        ),
    )
    assert manage_workspaces(query, visit_open=lambda: True) == {
        "status": "mcp_catalog_ready",
        "workspace": draft.workspace_scope,
        "serverId": draft.server_id,
        "draftRevision": query["draft_revision"],
        "tools": ["fixture"],
        "resources": None,
        "prompts": None,
        "rejected": 0,
    }
    retire = True
    with pytest.raises(PermissionError):
        manage_workspaces(query, visit_open=lambda: True)
    assert store.get(
        OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=draft.workspace_scope
    ) == (replacement if retirement == "replacement" else draft)


def test_desktop_replaces_only_the_reviewed_disabled_endpoint(mcp_endpoint_edit, monkeypatch):
    store, draft, edit = mcp_endpoint_edit

    def unexpected_discovery(*args, **kwargs):
        pytest.fail("Saving a draft must not connect to the endpoint")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.review_saved_loopback_catalog", unexpected_discovery
    )
    with pytest.raises(ValueError):
        manage_workspaces(edit)
    with pytest.raises(PermissionError):
        manage_workspaces(edit | {"user": OTHER}, visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(
            edit | {"endpoint": "http://127.0.0.1:19081/mcp?token=synthetic"},
            visit_open=lambda: True,
        )
    assert manage_workspaces(edit, visit_open=lambda: True) == {"status": "mcp_draft_saved"}
    saved = store.get(
        OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=edit["workspace"]
    )
    assert saved == replace(draft, endpoint=edit["endpoint"])
    assert manage_workspaces(edit, visit_open=lambda: True) == {"status": "mcp_draft_conflict"}


@pytest.mark.parametrize("retirement", ["visit", "workspace"])
@pytest.mark.parametrize("read_to_interrupt", [1, 2], ids=["initial", "locked"])
def test_mcp_endpoint_edit_stops_before_opening_a_draft_after_retirement(
    mcp_endpoint_edit, monkeypatch, retirement, read_to_interrupt
):
    store, draft, edit = mcp_endpoint_edit
    source_name = f"server-{draft.server_id}.json"
    read_count = 0
    opened = []
    visit = True
    retired = False
    get_draft = McpServerDefinitionStore.get
    require_direct_path = McpServerDefinitionStore._require_direct_path
    open_path = Path.open

    def track_get(self, *args, **kwargs):
        nonlocal read_count
        read_count += 1
        return get_draft(self, *args, **kwargs)

    def retire_during_path_check(path):
        nonlocal visit, retired
        require_direct_path(path)
        if path.name != source_name or read_count != read_to_interrupt or retired:
            return
        retired = True
        if retirement == "visit":
            visit = False
        else:
            set_agent_workspace_grant(OWNER, edit["workspace"], actor_user_id=OWNER, allowed=False)

    def track_open(path, *args, **kwargs):
        if path.name == source_name:
            opened.append(read_count)
        return open_path(path, *args, **kwargs)

    with monkeypatch.context() as paths:
        paths.setattr(McpServerDefinitionStore, "get", track_get)
        paths.setattr(
            McpServerDefinitionStore, "_require_direct_path", staticmethod(retire_during_path_check)
        )
        paths.setattr(Path, "open", track_open)
        with pytest.raises(PermissionError):
            manage_workspaces(edit, visit_open=lambda: visit)

    assert retired
    assert opened == list(range(1, read_to_interrupt))
    assert (
        store.get(OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=edit["workspace"])
        == draft
    )


@pytest.mark.parametrize("retirement", ["visit", "workspace", "grant_replacement"])
def test_mcp_endpoint_edit_rechecks_authority_after_staging(
    mcp_endpoint_edit, monkeypatch, retirement
):
    store, draft, edit = mcp_endpoint_edit
    fsync = file_transactions.os.fsync
    visit = True

    def retire_before_replace(fd):
        nonlocal visit
        fsync(fd)
        if retirement == "visit":
            visit = False
        else:
            set_agent_workspace_grant(OWNER, edit["workspace"], actor_user_id=OWNER, allowed=False)
            if retirement == "grant_replacement":
                set_agent_workspace_grant(
                    OWNER, edit["workspace"], actor_user_id=OWNER, allowed=True
                )

    monkeypatch.setattr(file_transactions.os, "fsync", retire_before_replace)
    with pytest.raises(PermissionError):
        manage_workspaces(edit, visit_open=lambda: visit)
    assert (
        store.get(OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=edit["workspace"])
        == draft
    )


def test_mcp_endpoint_edit_requires_a_fresh_inventory_after_grant_replacement(mcp_endpoint_edit):
    store, draft, edit = mcp_endpoint_edit
    workspace = draft.workspace_scope
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)

    assert manage_workspaces(edit, visit_open=lambda: True) == {"status": "mcp_draft_conflict"}
    assert (
        store.get(OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=workspace) == draft
    )
    (row,) = manage_workspaces(
        request(action="list_mcp_drafts", workspace=workspace), visit_open=lambda: True
    )["drafts"]
    assert manage_workspaces(
        edit | {"draft_revision": row["revision"]}, visit_open=lambda: True
    ) == {"status": "mcp_draft_saved"}


@pytest.mark.parametrize("restored", [False, True], ids=["replaced", "restored"])
def test_mcp_endpoint_edit_refuses_a_concurrent_saved_revision(
    mcp_endpoint_edit, monkeypatch, restored
):
    from rex.mcp import store as mcp_store

    store, draft, edit = mcp_endpoint_edit
    transaction = mcp_store.file_transaction
    newer = replace(draft, request_timeout_seconds=8)
    changed = False

    def save_before_lock(path, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            store.save(newer, actor_user_id=OWNER, workspace_scope=edit["workspace"])
            if restored:
                store.save(draft, actor_user_id=OWNER, workspace_scope=edit["workspace"])
        return transaction(path, **kwargs)

    monkeypatch.setattr(mcp_store, "file_transaction", save_before_lock)
    assert manage_workspaces(edit, visit_open=lambda: True) == {"status": "mcp_draft_conflict"}
    assert store.get(
        OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=edit["workspace"]
    ) == (draft if restored else newer)


@pytest.mark.parametrize("creating", [False, True], ids=["edit", "create"])
@pytest.mark.parametrize("retirement", ["visit", "workspace"])
def test_mcp_draft_save_rechecks_access_before_committed_readback(
    mcp_endpoint_edit, monkeypatch, creating, retirement
):
    from rex.mcp import store as mcp_store

    store, draft, edit = mcp_endpoint_edit
    scope = {"actor_user_id": OWNER, "workspace_scope": edit["workspace"]}
    expected = replace(draft, endpoint=edit["endpoint"])
    payload = edit
    if creating:
        expected = McpServerDefinition(
            "new-mcp", OWNER, workspace_scope=edit["workspace"], endpoint=edit["endpoint"]
        )
        payload = request(
            action="create_mcp_draft",
            workspace=edit["workspace"],
            workspace_revision=mcp_workspace_revision(edit["workspace"]),
            server_id=expected.server_id,
            endpoint=expected.endpoint,
        )
    draft_name = f"server-{expected.server_id}.json"
    write = mcp_store.atomic_write_text
    open_path = Path.open
    committed = False
    visit = True
    audit = Mock()

    def retire_after_write(path, *args, **kwargs):
        nonlocal committed, visit
        write(path, *args, **kwargs)
        assert path.name == draft_name
        committed = True
        if retirement == "visit":
            visit = False
        else:
            set_agent_workspace_grant(OWNER, edit["workspace"], actor_user_id=OWNER, allowed=False)

    def guard_open(path, *args, **kwargs):
        if committed and path.name == draft_name:
            pytest.fail("Committed draft opened after access ended")
        return open_path(path, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(mcp_store, "atomic_write_text", retire_after_write)
        guard.setattr(Path, "open", guard_open)
        guard.setattr("bridge.rex_agent_workspaces_bridge._audit_change", audit)
        with pytest.raises(PermissionError):
            manage_workspaces(payload, visit_open=lambda: visit)

    assert committed
    audit.assert_called_once_with(
        OWNER, "mcp_draft_created" if creating else "mcp_draft_endpoint", "attempted_unverified"
    )
    assert store.get(OWNER, expected.server_id, **scope) == expected


def test_mcp_draft_save_withholds_receipt_after_another_writer_replaces_it(
    mcp_endpoint_edit, monkeypatch
):
    store, draft, edit = mcp_endpoint_edit
    scope = {"actor_user_id": OWNER, "workspace_scope": edit["workspace"]}
    newer = replace(draft, endpoint="http://127.0.0.1:19083/replacement")

    def replace_during_audit(owner, action, outcome):
        assert (owner, action, outcome) == (OWNER, "mcp_draft_endpoint", "saved")
        store.save(newer, **scope)

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge._audit_change", replace_during_audit)
    assert manage_workspaces(edit, visit_open=lambda: True) == {"status": "mcp_draft_conflict"}
    assert store.get(OWNER, draft.server_id, **scope) == newer


def test_desktop_creates_an_inert_mcp_draft_in_only_the_current_workspace(definitions, monkeypatch):
    from rex.mcp import store as mcp_store

    workspace = "own-project"
    create = request(
        action="create_mcp_draft",
        workspace=workspace,
        workspace_revision="0" * 64,
        server_id="fixture-mcp",
        endpoint="https://[::1]:19082/catalog",
    )

    def unexpected_discovery(*args, **kwargs):
        pytest.fail("Creating a draft must not connect to the endpoint")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.review_saved_loopback_catalog", unexpected_discovery
    )
    with pytest.raises(ValueError):
        manage_workspaces(create)
    with pytest.raises(PermissionError):
        manage_workspaces(create, visit_open=lambda: True)

    manage_workspaces(request(action="set", workspace=workspace, allowed=True))
    create["workspace_revision"] = mcp_workspace_revision(workspace)
    with pytest.raises(PermissionError):
        manage_workspaces(create | {"user": OTHER}, visit_open=lambda: True)
    for invalid in (
        {"server_id": "../other"},
        {"endpoint": None},
        {"enabled": True},
        {"endpoint": "https://[::1]/catalog?token=synthetic"},
    ):
        with pytest.raises(ValueError):
            manage_workspaces(create | invalid, visit_open=lambda: True)

    store = McpServerDefinitionStore()
    scope = {"actor_user_id": OWNER, "workspace_scope": workspace}
    assert store.list(OWNER, **scope) == []
    assert manage_workspaces(create, visit_open=lambda: True) == {"status": "mcp_draft_saved"}
    saved = McpServerDefinition(
        "fixture-mcp", OWNER, workspace_scope=workspace, endpoint=create["endpoint"]
    )
    assert manage_workspaces(
        create | {"endpoint": "http://127.0.0.1/other"}, visit_open=lambda: True
    ) == {"status": "mcp_draft_conflict"}
    monkeypatch.setattr(mcp_store, "_MAX_DRAFTS_PER_LIST", 1)
    assert manage_workspaces(create | {"server_id": "new-draft"}, visit_open=lambda: True) == {
        "status": "mcp_draft_limit"
    }
    assert store.list(OWNER, **scope) == [saved]


def test_mcp_draft_creation_requires_fresh_inventory_after_grant_replacement(definitions):
    workspace = "own-project"
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    create = request(
        action="create_mcp_draft",
        workspace=workspace,
        workspace_revision=mcp_workspace_revision(workspace),
        server_id="fixture-mcp",
        endpoint="http://127.0.0.1/catalog",
    )
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)

    with pytest.raises(PermissionError):
        manage_workspaces(create, visit_open=lambda: True)
    assert (
        McpServerDefinitionStore().list(OWNER, actor_user_id=OWNER, workspace_scope=workspace) == []
    )
    with pytest.raises(ValueError):
        manage_workspaces(
            {key: value for key, value in create.items() if key != "workspace_revision"},
            visit_open=lambda: True,
        )
    create["workspace_revision"] = mcp_workspace_revision(workspace)
    assert manage_workspaces(create, visit_open=lambda: True) == {"status": "mcp_draft_saved"}


@pytest.mark.parametrize("retirement", ["visit", "workspace", "grant_replacement"])
def test_mcp_draft_creation_rechecks_authority_after_staging(definitions, monkeypatch, retirement):
    workspace = "own-project"
    manage_workspaces(request(action="set", workspace=workspace, allowed=True))
    fsync = file_transactions.os.fsync
    visit = True

    def retire_before_replace(fd):
        nonlocal visit
        fsync(fd)
        if retirement == "visit":
            visit = False
        else:
            set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
            if retirement == "grant_replacement":
                set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)

    monkeypatch.setattr(file_transactions.os, "fsync", retire_before_replace)
    with pytest.raises(PermissionError):
        manage_workspaces(
            request(
                action="create_mcp_draft",
                workspace=workspace,
                workspace_revision=mcp_workspace_revision(workspace),
                server_id="fixture-mcp",
                endpoint="http://127.0.0.1/catalog",
            ),
            visit_open=lambda: visit,
        )
    assert (
        McpServerDefinitionStore().list(OWNER, actor_user_id=OWNER, workspace_scope=workspace) == []
    )


def test_grant_remains_removable_if_definition_store_is_damaged(definitions):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    path = definitions.path_for(OWNER, "fixture-agent")
    path.write_text(json.dumps({"invalid": "private fixture"}), encoding="utf-8")
    assert manage_workspaces(request()) == {
        "status": "ready",
        "definitionsAvailable": False,
        "draftAgents": [],
        "agentRevisions": [],
        "memoryAgents": [],
        "localAgents": [],
        "workspaces": [{"scope": "own-project", "allowed": True}],
        "monitorCandidates": [],
    }
    result = manage_workspaces(request(action="set", workspace="own-project", allowed=False))
    assert result["workspaces"] == []
    assert not read_agent_workspace_grants(OWNER)


def test_local_agent_picker_requires_an_active_owner_definition_and_workspace(definitions):
    owner_grant = request(action="set", workspace="own-project", allowed=True)
    assert manage_workspaces(owner_grant)["localAgents"] == []
    for user in (OWNER, OTHER):
        definition = definitions.get(user, "fixture-agent", actor_user_id=user)
        assert definition is not None
        definitions.save(
            replace(definition, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=user
        )
    assert manage_workspaces(request())["localAgents"] == [
        {"agentId": "fixture-agent", "name": "Fixture", "scope": "own-project"}
    ]
    assert manage_workspaces(request(OTHER))["localAgents"] == []
    assert manage_workspaces(owner_grant | {"allowed": False})["localAgents"] == []


def test_workspace_list_withholds_private_agents_after_grant_withdrawal(definitions, monkeypatch):
    workspace = "own-project"
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(
            definition,
            lifecycle_status=AgentLifecycle.ACTIVE,
            memory_policy={"read_private_workspace": True},
        ),
        actor_user_id=OWNER,
    )
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    UnattendedAuthority().grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=2),
    )

    class SchedulerRead:
        def list_jobs(self):
            set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
            return []

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.get_scheduler", SchedulerRead)

    result = manage_workspaces(request())
    for key in (
        "draftAgents",
        "agentRevisions",
        "localAgents",
        "memoryAgents",
        "monitorCandidates",
    ):
        assert result[key] == []
    assert result["workspaces"] == [{"scope": workspace, "allowed": False}]


@pytest.mark.parametrize(
    "invalid",
    [
        {"data_scope": "shared_household"},
        {"session_id": ""},
        {"owner_user_id": OTHER},
        {"workspace": "../own-project"},
        {"allowed": "true"},
    ],
)
def test_invalid_desktop_requests_leave_workspace_ungranted(definitions, invalid):
    payload = request(action="set", workspace="own-project", allowed=True)
    with pytest.raises((PermissionError, ValueError)):
        manage_workspaces(payload | invalid)
    assert not read_agent_workspace_grants(OWNER)


@pytest.mark.parametrize("existing_consent", [False, True])
def test_unsupported_monitor_inbox_consent_can_only_be_retired(
    definitions, tmp_path, monkeypatch, existing_consent
):
    scheduler = Scheduler(tmp_path / "jobs.json")
    monkeypatch.setattr(workspace_bridge, "get_scheduler", lambda: scheduler)
    agent = replace(
        definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER),
        lifecycle_status=AgentLifecycle.ACTIVE,
        escalation_policy={"custom": True},
    )
    definitions.save(agent, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, agent.workspace_scope, actor_user_id=OWNER, allowed=True)
    job = scheduler.add_agent_monitor(
        monitor_registration_binding(agent),
        name="Legacy monitor",
        interval_seconds=3600,
        check_registration=lambda: True,
    )
    assert job is not None
    digest = scheduler.monitor_inbox_revision(job)
    assert digest is not None
    authority = UnattendedAuthority()
    if existing_consent:
        expires = authority.set_monitor_inbox_consent(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            binding_digest=digest,
            allowed=True,
            require_current_consent=lambda: None,
        )
        (notice,) = manage_workspaces(request())["monitorInbox"]
        assert notice["expiresAt"] == expires.isoformat()
    else:
        assert not manage_workspaces(request()).get("monitorInbox")

    selection = request(
        action="set_monitor_inbox_consent",
        job_id=job.job_id,
        confirmed_digest=digest,
        allowed=True,
    )
    store = UnattendedGrantStore()
    before = store.load(OWNER)
    with pytest.raises(PermissionError, match="execution policy is unsupported"):
        manage_workspaces(selection, visit_open=lambda: True)
    assert store.load(OWNER) == before

    if existing_consent:
        assert manage_workspaces(selection | {"allowed": False}, visit_open=lambda: True) == {
            "status": "inbox_revoked"
        }
        assert authority.monitor_inbox_consent_deadlines(OWNER, actor_user_id=OWNER) == {}
        assert not manage_workspaces(request()).get("monitorInbox")


def test_monitor_confirmation_requires_the_current_exact_owner_definition(
    definitions, tmp_path, monkeypatch
):
    jobs_file = tmp_path / "jobs.json"
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.get_scheduler", lambda: Scheduler(jobs_file)
    )
    current = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert current is not None
    current = definitions.save(
        replace(current, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    assert manage_workspaces(request())["monitorCandidates"] == []
    authority = UnattendedAuthority()
    grant = authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind="monitor",
        source="schedule",
        lifetime=timedelta(hours=2),
    )
    (preview,) = manage_workspaces(request())["monitorCandidates"]
    assert preview["scope"] == "own-project"
    assert manage_workspaces(request(OTHER))["monitorCandidates"] == []
    approve = request(
        action="register_monitor",
        agent_id="fixture-agent",
        workspace="own-project",
        confirmed_digest=preview["digest"],
        interval_seconds=3600,
    )
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(approve)
    legacy_approval = {key: value for key, value in approve.items() if key != "workspace"}
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(legacy_approval)
    with pytest.raises(PermissionError):
        manage_workspaces(approve | {"user": OTHER}, visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(approve | {"interval_seconds": 60}, visit_open=lambda: True)
    definitions.save(
        replace(current, instructions="Updated synthetic instructions"), actor_user_id=OWNER
    )
    with pytest.raises(PermissionError, match="definition changed"):
        manage_workspaces(approve, visit_open=lambda: True)
    (refreshed,) = manage_workspaces(request())["monitorCandidates"]
    updated = approve | {"confirmed_digest": refreshed["digest"]}
    assert Scheduler(jobs_file).list_jobs() == []
    assert manage_workspaces(updated, visit_open=lambda: True) == {"status": "scheduled"}
    assert manage_workspaces(updated, visit_open=lambda: True) == {"status": "scheduled"}
    (saved,) = Scheduler(jobs_file).list_jobs()
    assert saved.owner_user_id == OWNER
    assert (
        saved.agent_monitor is not None
        and saved.agent_monitor.definition_digest == refreshed["digest"]
    )
    assert saved.schedule == "interval:3600"
    assert manage_workspaces(request())["monitorCandidates"] == []
    (inbox,) = manage_workspaces(request())["monitorInbox"]
    assert inbox["expiresAt"] is None and inbox["jobId"] == saved.job_id
    assert "monitorInbox" not in manage_workspaces(request(OTHER))
    consent = request(
        action="set_monitor_inbox_consent",
        job_id=saved.job_id,
        confirmed_digest=inbox["digest"],
        allowed=True,
    )
    with pytest.raises(ValueError):
        manage_workspaces(consent)
    with pytest.raises(PermissionError):
        manage_workspaces(consent | {"user": OTHER}, visit_open=lambda: True)
    assert manage_workspaces(consent, visit_open=lambda: True) == {"status": "inbox_allowed"}
    assert manage_workspaces(request())["monitorInbox"][0]["expiresAt"] is not None
    authority.revoke(owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id)
    assert manage_workspaces(consent | {"allowed": False}, visit_open=lambda: True) == {
        "status": "inbox_revoked"
    }
    assert manage_workspaces(request())["monitorInbox"][0]["expiresAt"] is None
    with pytest.raises(PermissionError):
        manage_workspaces(updated, visit_open=lambda: True)


@pytest.mark.parametrize("paused", [False, True])
def test_owner_can_review_a_monitor_again_after_definition_changes(
    definitions, tmp_path, monkeypatch, paused
):
    from rex.scheduler import MonitorScheduleConflict

    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file)
    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.get_scheduler", lambda: scheduler)
    current = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert current is not None
    current = definitions.save(
        replace(current, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))

    def visit_open():
        return True

    manage_workspaces(
        request(action="set_scheduled_monitoring", allowed=True), visit_open=visit_open
    )
    (initial,) = manage_workspaces(request())["monitorCandidates"]
    approval = request(
        action="register_monitor",
        agent_id="fixture-agent",
        workspace="own-project",
        confirmed_digest=initial["digest"],
        interval_seconds=3600,
    )
    assert manage_workspaces(approval, visit_open=visit_open) == {"status": "scheduled"}
    (notice,) = manage_workspaces(request())["monitorInbox"]
    inbox_approval = request(
        action="set_monitor_inbox_consent",
        job_id=notice["jobId"],
        confirmed_digest=notice["digest"],
        allowed=True,
    )
    assert manage_workspaces(inbox_approval, visit_open=visit_open) == {"status": "inbox_allowed"}
    if paused:
        scheduler.update_job(notice["jobId"], enabled=False)
    (prior,) = scheduler.list_jobs()
    current = definitions.save(
        replace(current, instructions="Updated synthetic instructions"), actor_user_id=OWNER
    )

    listing = manage_workspaces(request())
    (preview,) = listing["monitorCandidates"]
    assert "monitorInbox" not in listing
    assert "resume" not in preview and preview["digest"] != initial["digest"]
    assert manage_workspaces(request(OTHER))["monitorCandidates"] == []
    with pytest.raises(PermissionError):
        manage_workspaces(approval, visit_open=visit_open)

    # A concurrent owner edit invalidates the review and leaves the schedule intact.
    if paused:
        current = definitions.save(
            replace(current, instructions="A newer synthetic revision"), actor_user_id=OWNER
        )
    else:
        scheduler.update_job(prior.job_id, enabled=False)
    reviewed = approval | {"confirmed_digest": preview["digest"]}
    previous = jobs_file.read_bytes()
    with pytest.raises((PermissionError, MonitorScheduleConflict)):
        manage_workspaces(reviewed, visit_open=visit_open)
    assert jobs_file.read_bytes() == previous

    (latest,) = manage_workspaces(request())["monitorCandidates"]
    assert manage_workspaces(
        approval | {"confirmed_digest": latest["digest"]}, visit_open=visit_open
    ) == {"status": "scheduled"}
    (saved,) = Scheduler(jobs_file).list_jobs()
    assert saved.job_id == prior.job_id and saved.enabled
    assert saved.next_run > prior.next_run
    assert saved.agent_monitor == monitor_registration_binding(current)
    assert manage_workspaces(request())["monitorCandidates"] == []
    (new_notice,) = manage_workspaces(request())["monitorInbox"]
    assert new_notice["digest"] != notice["digest"] and new_notice["expiresAt"] is None
    with pytest.raises(PermissionError):
        manage_workspaces(inbox_approval, visit_open=visit_open)


@pytest.mark.parametrize("registration", ["new", "resume", "replace"])
def test_monitor_visit_retires_before_scheduler_replace(
    definitions, tmp_path, monkeypatch, registration
):
    from rex import scheduler as scheduler_module

    jobs_file = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file)
    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.get_scheduler", lambda: scheduler)
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definition = definitions.save(
        replace(definition, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    manage_workspaces(
        request(action="set_scheduled_monitoring", allowed=True), visit_open=lambda: True
    )
    (candidate,) = manage_workspaces(request())["monitorCandidates"]
    payload = request(
        action="register_monitor",
        agent_id="fixture-agent",
        workspace="own-project",
        confirmed_digest=candidate["digest"],
        interval_seconds=3600,
    )
    current = True
    if registration != "new":
        manage_workspaces(payload, visit_open=lambda: current)
        (saved,) = scheduler.list_jobs()
        if registration == "resume":
            scheduler.update_job(saved.job_id, enabled=False)
            (paused,) = manage_workspaces(request())["monitorCandidates"]
            payload |= {"action": "resume_monitor", "confirmed_schedule": paused["resume"]}
        else:
            definitions.save(
                replace(definition, instructions="New synthetic instructions"), actor_user_id=OWNER
            )
            (candidate,) = manage_workspaces(request())["monitorCandidates"]
            payload["confirmed_digest"] = candidate["digest"]
    previous = jobs_file.read_bytes() if jobs_file.exists() else None
    atomic_write = scheduler_module.atomic_write_text

    def retire_during_write(path, contents, **kwargs):
        nonlocal current
        current = False
        atomic_write(path, contents, **kwargs)

    monkeypatch.setattr(scheduler_module, "atomic_write_text", retire_during_write)
    with pytest.raises((PermissionError, ValueError), match="authority"):
        manage_workspaces(payload, visit_open=lambda: current)
    assert not current
    assert (jobs_file.read_bytes() if jobs_file.exists() else None) == previous
    assert scheduler.list_jobs() == Scheduler(jobs_file).list_jobs()


@pytest.mark.parametrize("resuming", [False, True])
@pytest.mark.parametrize("during_audit", ["unchanged", "paused", "retired"])
def test_monitor_registration_readback_survives_audit_only_if_current(
    definitions, tmp_path, monkeypatch, resuming, during_audit
):
    scheduler = Scheduler(tmp_path / "jobs.json")
    monkeypatch.setattr(workspace_bridge, "get_scheduler", lambda: scheduler)
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    definitions.save(
        replace(definition, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    manage_workspaces(
        request(action="set_scheduled_monitoring", allowed=True), visit_open=lambda: True
    )
    (candidate,) = manage_workspaces(request())["monitorCandidates"]
    payload = request(
        action="register_monitor",
        agent_id="fixture-agent",
        workspace="own-project",
        confirmed_digest=candidate["digest"],
        interval_seconds=3600,
    )
    if resuming:
        manage_workspaces(payload, visit_open=lambda: True)
        (job,) = scheduler.list_jobs()
        scheduler.update_job(job.job_id, enabled=False)
        (paused,) = manage_workspaces(request())["monitorCandidates"]
        payload |= {"action": "resume_monitor", "confirmed_schedule": paused["resume"]}
    current = True
    outcomes = []
    success = "resumed" if resuming else "scheduled"

    def audit(owner, action, outcome):
        nonlocal current
        assert (owner, action) == (OWNER, "agent_monitor_schedule")
        outcomes.append(outcome)
        if outcome == success and during_audit == "paused":
            (job,) = scheduler.list_jobs()
            scheduler.update_job(job.job_id, enabled=False)
        if outcome == success and during_audit == "retired":
            current = False

    monkeypatch.setattr(workspace_bridge, "_audit_change", audit)
    if during_audit == "unchanged":
        assert manage_workspaces(payload, visit_open=lambda: current) == {"status": success}
        assert outcomes == [success]
    else:
        with pytest.raises(OSError, match="authority ended|confirm the saved monitor"):
            manage_workspaces(payload, visit_open=lambda: current)
        assert outcomes == [success, "attempted_unverified"]
    (saved,) = scheduler.list_jobs()
    assert saved.enabled is (during_audit != "paused")


def test_monitoring_status_requires_an_open_desktop_visit(definitions, monkeypatch):
    query = request(action="get_scheduled_monitoring")
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(query)
    with pytest.raises(PermissionError, match="visit ended"):
        manage_workspaces(query, visit_open=lambda: False)
    assert manage_workspaces(query, visit_open=lambda: True)["monitoring"] == {
        "expiresAt": None,
        "paused": False,
    }
    current = True
    load = UnattendedAuthority.scheduled_monitoring_status

    def retire_after_read(*args, **kwargs):
        nonlocal current
        state = load(*args, **kwargs)
        current = False
        return state

    monkeypatch.setattr(UnattendedAuthority, "scheduled_monitoring_status", retire_after_read)
    with pytest.raises(PermissionError, match="visit ended"):
        manage_workspaces(query, visit_open=lambda: current)


def test_settings_inventory_stops_before_reading_schedules_when_scheduler_lookup_retires_visit(
    definitions, monkeypatch
):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    manage_workspaces(
        request(action="set_scheduled_monitoring", allowed=True), visit_open=lambda: True
    )
    current = True
    list_jobs = Mock(return_value=[])
    scheduler = SimpleNamespace(list_jobs=list_jobs)

    def retire_during_lookup():
        nonlocal current
        current = False
        return scheduler

    query = request(action="list_settings_workspaces")
    with monkeypatch.context() as patch:
        patch.setattr(workspace_bridge, "get_scheduler", retire_during_lookup)
        with pytest.raises(PermissionError, match="no longer current"):
            manage_workspaces(query, visit_open=lambda: current)
        list_jobs.assert_not_called()

    monkeypatch.setattr(workspace_bridge, "get_scheduler", lambda: scheduler)
    ready = manage_workspaces(query, visit_open=lambda: True)
    list_jobs.assert_called_once_with()
    assert [agent["agentId"] for agent in ready["monitorCandidates"]] == ["fixture-agent"]


def test_monitoring_can_be_revoked_during_an_independent_workspace_outage(definitions, monkeypatch):
    def unavailable(_owner):
        raise OSError("Synthetic workspace outage")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", unavailable
    )
    get_request = request(action="get_scheduled_monitoring")
    set_request = request(action="set_scheduled_monitoring", allowed=True)
    result = manage_workspaces(get_request, visit_open=lambda: True)
    assert result["monitoring"] == {"expiresAt": None, "paused": False}
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(set_request)
    with pytest.raises(ValueError):
        manage_workspaces(set_request | {"kind": "act"}, visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(set_request | {"allowed": "true"}, visit_open=lambda: True)
    granted = manage_workspaces(set_request, visit_open=lambda: True)
    assert granted["monitoring"]["expiresAt"] is not None
    other = manage_workspaces(get_request | {"user": OTHER}, visit_open=lambda: True)
    assert other["monitoring"]["expiresAt"] is None
    revoked = manage_workspaces(set_request | {"allowed": False}, visit_open=lambda: True)
    assert revoked["monitoring"]["expiresAt"] is None
    assert (
        manage_workspaces(get_request, visit_open=lambda: True)["monitoring"]["expiresAt"] is None
    )


def test_local_calendar_consent_checks_exact_source_and_current_visit(
    definitions, tmp_path, monkeypatch
):
    from rex.calendar_accounts import CalendarAccountResolver

    source = {"source": str(tmp_path / "assigned.ics")}
    raw = {
        "calendar": {"accounts": [{"id": "assigned", "ics": source}]},
        "users": {
            OWNER: {"calendar_accounts": ["assigned"]},
            OTHER: {"calendar_accounts": ["assigned"]},
        },
    }
    monkeypatch.setattr(
        CalendarAccountResolver, "load", classmethod(lambda cls: cls.from_raw_config(raw))
    )
    get = request(action="get_calendar_consent")
    review = request(action="review_calendar_consent")
    first = manage_workspaces(review, visit_open=lambda: True)
    assert first["configured"] and first["source"] == source["source"]
    assert first["sourceKind"] == "local"
    grant = request(
        action="set_calendar_consent",
        kind="monitor",
        allowed=True,
        confirmed_binding=first["binding"],
    )
    with pytest.raises(ValueError):
        manage_workspaces(grant)
    with pytest.raises(PermissionError):
        manage_workspaces(grant, visit_open=lambda: False)
    with pytest.raises(PermissionError):
        manage_workspaces(grant | {"user": OTHER}, visit_open=lambda: True)
    source["source"] = str(tmp_path / "replacement.ics")
    with pytest.raises(PermissionError):
        manage_workspaces(grant, visit_open=lambda: True)
    assert manage_workspaces(get, visit_open=lambda: True)["monitorExpiresAt"] is None

    grant["confirmed_binding"] = manage_workspaces(review, visit_open=lambda: True)["binding"]
    saved = manage_workspaces(grant, visit_open=lambda: True)
    assert saved["monitorExpiresAt"] is not None
    assert saved["notifyExpiresAt"] is None
    assert "source" not in saved and "binding" not in saved
    notices = manage_workspaces(grant | {"kind": "notify"}, visit_open=lambda: True)
    assert notices["notifyExpiresAt"] is not None
    other = manage_workspaces(get | {"user": OTHER}, visit_open=lambda: True)
    assert other["monitorExpiresAt"] is None
    withdrawn = manage_workspaces(
        grant | {"allowed": False, "confirmed_binding": None}, visit_open=lambda: True
    )
    assert withdrawn["monitorExpiresAt"] is None
    assert withdrawn["notifyExpiresAt"] == notices["notifyExpiresAt"]
    source["source"] = "http://example.invalid/feed.ics"
    assert manage_workspaces(get, visit_open=lambda: True)["configured"] is False
    manage_workspaces(
        grant | {"kind": "notify", "allowed": False, "confirmed_binding": None},
        visit_open=lambda: True,
    )
    source["source"] = str(tmp_path / "replacement.ics")
    assert manage_workspaces(get, visit_open=lambda: True)["notifyExpiresAt"] is None


@pytest.mark.parametrize("action", ["get_calendar_consent", "review_calendar_consent"])
def test_calendar_consent_read_requires_current_settings_visit(
    definitions, tmp_path, monkeypatch, action
):
    from rex.calendar_accounts import CalendarAccountResolver

    source = str(tmp_path / "assigned.ics")
    raw = {
        "calendar": {"accounts": [{"id": "assigned", "ics": {"source": source}}]},
        "users": {OWNER: {"calendar_accounts": ["assigned"]}},
    }
    monkeypatch.setattr(
        CalendarAccountResolver, "load", classmethod(lambda cls: cls.from_raw_config(raw))
    )
    preview = request(action=action)
    with pytest.raises(ValueError):
        manage_workspaces(preview)
    with pytest.raises(PermissionError, match="visit ended"):
        manage_workspaces(preview, visit_open=lambda: False)
    current = manage_workspaces(preview, visit_open=lambda: True)
    if action == "review_calendar_consent":
        assert current["source"] == source
    else:
        assert current == {
            "status": "calendar_consent_ready",
            "configured": True,
            "monitorExpiresAt": None,
            "notifyExpiresAt": None,
            "paused": False,
        }

    visit_open = True
    read_status = UnattendedAuthority.calendar_consent_status

    def retire_after_read(*args, **kwargs):
        nonlocal visit_open
        result = read_status(*args, **kwargs)
        visit_open = False
        return result

    monkeypatch.setattr(UnattendedAuthority, "calendar_consent_status", retire_after_read)
    with pytest.raises(PermissionError, match="visit ended"):
        manage_workspaces(preview, visit_open=lambda: visit_open)


@pytest.mark.parametrize("phase", ["review", "save"])
@pytest.mark.parametrize(
    ("source", "fields", "reader"),
    [
        ("calendar", {"calendar_agent_mode": "event_start"}, "calendar"),
        ("inbox", {}, "email"),
        ("home_light", {"entity_id": "light.fixture"}, "home"),
        ("timer", {"timer_id": "tmr_123456789abc"}, "timer"),
        (
            "file",
            {
                "folder": r"C:\synthetic",
                "file": r"C:\synthetic\fixture.txt",
                "visit_id": "982f1122-6445-43e1-a95e-53c0296deffd",
                "expires_at": 1_800_000_030_000,
                "folder_digest": "0" * 64,
            },
            "file",
        ),
    ],
)
def test_event_agent_enrollment_requires_supported_policy_before_source_access(
    definitions, monkeypatch, phase, source, fields, reader
):
    scope, agent_id = "own-project", "fixture-agent"
    agent = replace(
        definitions.get(OWNER, agent_id, actor_user_id=OWNER),
        lifecycle_status=AgentLifecycle.ACTIVE,
        escalation_policy={"custom": True},
    )
    definitions.save(agent, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, scope, actor_user_id=OWNER, allowed=True)
    permissions.grant_permission(OWNER, permissions.Permission.ha_control)
    monkeypatch.setattr(workspace_bridge, "time", lambda: 1_800_000_000.0)
    readers = {
        "calendar": (workspace_bridge.CalendarAccountResolver, "load"),
        "email": (workspace_bridge.EmailAccountResolver, "load"),
        "home": (HAConnection, "read_current"),
        "timer": (workspace_bridge, "get_timekeeping_service"),
        "file": (workspace_bridge.WorkspaceDirectoryReview, "prepare"),
    }
    probe = Mock(side_effect=AssertionError("unsupported agents cannot reach the source"))
    monkeypatch.setattr(*readers[reader], probe)
    action = f"review_{source}_agent"
    payload = dict(fields)
    if source == "file":
        payload["expected_revision"] = definition_revision(agent)
    if phase == "save":
        action = f"save_{source}_agent_consent"
        payload["confirmed_digest"] = "1" * 64
        if source == "timer":
            payload["review_expires_at"] = "1800000030000"
    store = UnattendedGrantStore()
    before = store.load(OWNER)

    with pytest.raises(PermissionError, match="execution policy is unsupported"):
        manage_workspaces(
            request(action=action, workspace=scope, agent_id=agent_id, **payload),
            visit_open=lambda: True,
        )

    probe.assert_not_called()
    assert store.load(OWNER) == before


@pytest.mark.parametrize("change", [None, "account", "key", "definition", "workspace", "visit"])
def test_inbox_agent_permission_tracks_the_exact_current_review(definitions, monkeypatch, change):
    from rex.email_accounts import EmailAccountResolver

    workspace = "own-project"
    agent_id = "fixture-agent"
    account, key = "primary", "a" * 64
    visit = True

    def account_id(owner):
        return account if owner == OWNER else None

    def account_key(*, user_id, account_id):
        assert (user_id, account_id) == (OWNER, account)
        return key

    resolver = Mock()
    resolver.resolve_account_id.side_effect = account_id
    email = Mock()
    email.inbox_arrival_account_key.side_effect = account_key
    monkeypatch.setattr(EmailAccountResolver, "load", lambda: resolver)
    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge.get_email_service", lambda: email)
    definition = definitions.get(OWNER, agent_id, actor_user_id=OWNER)
    active = replace(definition, lifecycle_status=AgentLifecycle.ACTIVE)
    definitions.save(active, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    selection = {"workspace": workspace, "agent_id": agent_id}
    review = request(action="review_inbox_agent", **selection)
    with pytest.raises(ValueError):
        manage_workspaces(review)
    preview = manage_workspaces(review, visit_open=lambda: visit)
    assert preview == {
        "status": "inbox_agent_review_ready",
        "digest": preview["digest"],
        "accountId": "primary",
        "name": "Fixture",
    }
    assert preview["digest"] != key
    assert UnattendedAuthority().admit_inbox_agent(OWNER, key) is None
    save = request(
        action="save_inbox_agent_consent", confirmed_digest=preview["digest"], **selection
    )

    if change == "account":
        account, key = "replacement", "b" * 64
    elif change == "key":
        key = "b" * 64
    elif change == "definition":
        definitions.save(replace(active, name="Replacement"), actor_user_id=OWNER)
    elif change == "workspace":
        set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
    elif change == "visit":
        visit = False
    if change is not None:
        with pytest.raises(PermissionError):
            manage_workspaces(save, visit_open=lambda: visit)
        assert UnattendedAuthority().admit_inbox_agent(OWNER, key) is None
    else:
        saved = manage_workspaces(save, visit_open=lambda: visit)
        with pytest.raises(PermissionError):
            manage_workspaces(save, visit_open=lambda: visit)
        status = request(action="get_inbox_agent_consent")
        assert manage_workspaces(status, visit_open=lambda: visit) == {
            "status": "inbox_agent_consent_ready",
            "approval": {"name": "Fixture", "scope": workspace, "expiresAt": saved["expiresAt"]},
        }
        account = None
        assert manage_workspaces(status, visit_open=lambda: visit)["approval"] is None
        clear = request(action="clear_inbox_agent_consent")
        assert manage_workspaces(clear, visit_open=lambda: visit) == {
            "status": "inbox_agent_consent_cleared"
        }
        assert UnattendedAuthority().admit_inbox_agent(OWNER, key) is None
    email.poll_inbox_arrivals.assert_not_called()


@pytest.mark.parametrize(
    "change", [None, "connection", "permission", "definition", "workspace", "visit", "replace"]
)
def test_home_light_permission_tracks_the_exact_current_review(definitions, monkeypatch, change):
    workspace = "own-project"
    agent_id = "fixture-agent"
    connection = HAConnection("https://home.example.invalid", "fixture-secret", 1.0, True)
    visit = True
    monkeypatch.setattr(HAConnection, "read_current", lambda: connection)
    client = Mock(side_effect=AssertionError("Review must not contact Home Assistant"))
    monkeypatch.setattr(HAConnection, "client", client)
    active = replace(
        definitions.get(OWNER, agent_id, actor_user_id=OWNER),
        lifecycle_status=AgentLifecycle.ACTIVE,
    )
    definitions.save(active, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    permissions.grant_permission(OWNER, permissions.Permission.ha_control)
    selection = {"workspace": workspace, "agent_id": agent_id, "entity_id": "light.fixture"}
    review = request(action="review_home_light_agent", **selection)
    with pytest.raises(ValueError):
        manage_workspaces(review)
    with pytest.raises(ValueError):
        manage_workspaces(review | {"entity_id": "switch.fixture"}, visit_open=lambda: visit)
    preview = manage_workspaces(review, visit_open=lambda: visit)
    assert preview == {
        "status": "home_light_agent_review_ready",
        "digest": preview["digest"],
        "name": "Fixture",
        "entityId": "light.fixture",
        "server": "https://home.example.invalid",
        "connectionReference": connection.digest()[:12],
    }
    authority = UnattendedAuthority()
    assert authority.home_light_agent_approval(OWNER) is None
    save = request(
        action="save_home_light_agent_consent", confirmed_digest=preview["digest"], **selection
    )

    if change == "connection":
        connection = replace(connection, token="rotated")
    elif change == "permission":
        permissions.revoke_permission(OWNER, permissions.Permission.ha_control)
    elif change == "definition":
        definitions.save(replace(active, name="Replacement"), actor_user_id=OWNER)
    elif change == "workspace":
        set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
    elif change == "visit":
        visit = False
    elif change == "replace":

        def retire_before_replace(target, content, *, before_replace=None):
            nonlocal visit
            visit = False
            if before_replace is not None:
                before_replace()
            raise AssertionError("A retired visit reached replacement")

        monkeypatch.setattr("rex.proactivity.unattended.atomic_write_text", retire_before_replace)

    if change is not None:
        with pytest.raises(PermissionError):
            manage_workspaces(save, visit_open=lambda: visit)
        assert authority.home_light_agent_approval(OWNER) is None
    else:
        with pytest.raises(PermissionError):
            manage_workspaces(save | {"entity_id": "light.other"}, visit_open=lambda: visit)
        saved = manage_workspaces(save, visit_open=lambda: visit)
        with pytest.raises(PermissionError):
            manage_workspaces(save, visit_open=lambda: visit)
        status = request(action="get_home_light_agent_consent")
        assert manage_workspaces(status, visit_open=lambda: visit) == {
            "status": "home_light_agent_consent_ready",
            "approval": {
                "name": "Fixture",
                "scope": workspace,
                "entityId": "light.fixture",
                "expiresAt": saved["expiresAt"],
            },
        }
        assert (
            manage_workspaces(status | {"user": OTHER}, visit_open=lambda: visit)["approval"]
            is None
        )
        connection = None
        assert manage_workspaces(status, visit_open=lambda: visit)["approval"] is None
        clear = request(action="clear_home_light_agent_consent")
        assert (
            manage_workspaces(clear, visit_open=lambda: visit)["status"]
            == "home_light_agent_consent_cleared"
        )
        assert authority.home_light_agent_approval(OWNER) is None
    client.assert_not_called()


@pytest.mark.parametrize(
    "change", [None, "deadline", "roundtrip", "definition", "workspace", "visit", "commit"]
)
def test_timer_permission_rechecks_owner_exact_deadline_and_native_visit(
    definitions, monkeypatch, tmp_path, change
):
    workspace = "own-project"
    agent_id = "fixture-agent"
    definition = definitions.get(OWNER, agent_id, actor_user_id=OWNER)
    active = replace(definition, lifecycle_status=AgentLifecycle.ACTIVE)
    definitions.save(active, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    now = datetime.now(UTC)
    timers = TimekeepingService(tmp_path / "timers.json", now_func=lambda: now)
    own = timers.create_timer(OWNER, 120, name="Synthetic tea")
    other = timers.create_timer(OTHER, 120, name="Synthetic private timer")
    timers.create_timer(OWNER, 90_000, name="Outside the review window")
    monkeypatch.setattr(workspace_bridge, "get_timekeeping_service", lambda: timers)
    authority = UnattendedAuthority(clock=lambda: now)
    monkeypatch.setattr(workspace_bridge, "UnattendedAuthority", lambda: authority)
    visit = True

    def current():
        return visit

    candidates = manage_workspaces(
        request(action="list_timer_agent_candidates"), visit_open=current
    )
    assert candidates == {
        "status": "timer_agent_candidates_ready",
        "timers": [
            {
                "timerId": own.timer_id,
                "name": "Synthetic tea",
                "deadlineAt": own.deadline_at.isoformat(),
            },
        ],
    }
    selection = {"workspace": workspace, "agent_id": agent_id, "timer_id": own.timer_id}
    review = request(action="review_timer_agent", **selection)
    with pytest.raises(PermissionError):
        manage_workspaces(review | {"timer_id": other.timer_id}, visit_open=current)
    preview = manage_workspaces(review, visit_open=current)
    assert preview["timerName"] == "Synthetic tea"
    assert authority.timer_agent_approval(OWNER) is None
    save = request(
        action="save_timer_agent_consent",
        confirmed_digest=preview["digest"],
        review_expires_at=str(int(now.timestamp() * 1000) + 60_000),
        **selection,
    )
    with pytest.raises(PermissionError):
        manage_workspaces(
            save | {"review_expires_at": str(int(now.timestamp() * 1000))}, visit_open=current
        )
    if change == "deadline":
        timers.adjust_timer(own.timer_id, OWNER, 30)
    elif change == "roundtrip":
        timers.pause_timer(own.timer_id, OWNER)
        assert timers.resume_timer(own.timer_id, OWNER).deadline_at == own.deadline_at
    elif change == "definition":
        definitions.save(replace(active, name="Replacement"), actor_user_id=OWNER)
    elif change == "workspace":
        set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
    elif change == "visit":
        visit = False
    elif change == "commit":

        def crossing_deadline(path, payload, *, before_replace):
            nonlocal now
            now = own.deadline_at
            before_replace()
            pytest.fail("A timer due during the write reached replacement")

        monkeypatch.setattr("rex.proactivity.unattended.atomic_write_text", crossing_deadline)

    if change is not None:
        with pytest.raises(PermissionError):
            manage_workspaces(save, visit_open=current)
        assert authority.timer_agent_approval(OWNER) is None
        return

    saved = manage_workspaces(save, visit_open=current)
    assert saved["status"] == "timer_agent_consent_saved"
    assert authority.timer_agent_approval(OTHER) is None
    with pytest.raises(PermissionError):
        manage_workspaces(save, visit_open=current)
    now = own.deadline_at
    timers.claim_due_events()
    status = manage_workspaces(request(action="get_timer_agent_consent"), visit_open=current)
    assert status["approval"]["name"] == active.name
    assert manage_workspaces(request(action="clear_timer_agent_consent"), visit_open=current) == {
        "status": "timer_agent_consent_cleared",
    }
    assert authority.timer_agent_approval(OWNER) is None


@pytest.mark.parametrize(
    ("action", "retire_at"),
    [
        ("review_timer_agent", 1),
        ("review_timer_agent", 2),
        ("save_timer_agent_consent", 1),
        ("save_timer_agent_consent", 2),
        ("get_timer_agent_consent", 1),
        ("get_timer_agent_consent", 2),
    ],
)
def test_timer_permission_discards_a_snapshot_if_the_agent_changes_during_lookup(
    definitions, monkeypatch, tmp_path, action, retire_at
):
    workspace = "own-project"
    agent_id = "fixture-agent"
    definition = definitions.get(OWNER, agent_id, actor_user_id=OWNER)
    active = replace(definition, lifecycle_status=AgentLifecycle.ACTIVE)
    definitions.save(active, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    now = datetime.now(UTC)
    timers = TimekeepingService(tmp_path / "timers.json", now_func=lambda: now)
    timer = timers.create_timer(OWNER, 120, name="Synthetic tea")
    monkeypatch.setattr(workspace_bridge, "get_timekeeping_service", lambda: timers)
    authority = UnattendedAuthority(clock=lambda: now)
    monkeypatch.setattr(workspace_bridge, "UnattendedAuthority", lambda: authority)

    def visit_open():
        return True

    selection = {"workspace": workspace, "agent_id": agent_id, "timer_id": timer.timer_id}
    preview = request(action="review_timer_agent", **selection)
    review = manage_workspaces(preview, visit_open=visit_open)
    save = request(
        action="save_timer_agent_consent",
        confirmed_digest=review["digest"],
        review_expires_at=str(int(now.timestamp() * 1000) + 60_000),
        **selection,
    )
    status = request(action="get_timer_agent_consent")
    if action == "get_timer_agent_consent":
        manage_workspaces(save, visit_open=visit_open)
    before = authority.timer_agent_approval(OWNER)

    get_timer = timers.get_timer
    reads = 0

    def replace_during_lookup(timer_id, owner):
        nonlocal reads
        reads += 1
        assert (timer_id, owner) == (timer.timer_id, OWNER)
        result = get_timer(timer_id, owner)
        if reads == retire_at:
            definitions.save(replace(active, name="Replacement"), actor_user_id=OWNER)
        return result

    monkeypatch.setattr(timers, "get_timer", replace_during_lookup)
    message = {preview["action"]: preview, save["action"]: save, status["action"]: status}[action]
    with pytest.raises(AgentDraftConflictError):
        manage_workspaces(message, visit_open=visit_open)
    assert reads == retire_at
    assert authority.timer_agent_approval(OWNER) == before


@pytest.mark.parametrize(
    "change",
    [
        None,
        "folder",
        "session",
        "visit",
        "visit_closed_during_read",
        "deadline",
        "expired",
        "definition",
        "workspace",
        "owner",
        "outside",
        "case_alias",
        "replaced_before_save",
    ],
)
def test_file_agent_bridge_checks_the_reviewed_folder_before_opening_a_file(
    definitions, monkeypatch, tmp_path, change
):
    selection = {"workspace": "own-project", "agent_id": "fixture-agent"}
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    active = replace(definition, lifecycle_status=AgentLifecycle.ACTIVE)
    definitions.save(active, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    folder = tmp_path / "private-folder"
    folder.mkdir()
    file = folder / "chosen.txt"
    file.write_text("synthetic fixture", encoding="utf-8")
    now = 1_800_000_000.0
    monkeypatch.setattr(workspace_bridge, "time", lambda: now)
    review_request = request(
        action="review_file_agent_folder",
        folder=str(folder),
        visit_id="982f1122-6445-43e1-a95e-53c0296deffd",
        expected_revision=definition_revision(active),
        **selection,
    )
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(review_request)
    with pytest.raises(PermissionError, match="visit ended"):
        manage_workspaces(review_request, visit_open=lambda: False)
    with pytest.raises(PermissionError, match="current active file agent"):
        manage_workspaces(review_request | {"expected_revision": "a" * 64}, visit_open=lambda: True)
    if sys.platform != "win32":
        with pytest.raises(PermissionError, match="reviewed workspace folder unavailable"):
            manage_workspaces(review_request, visit_open=lambda: True)
        return

    store = UnattendedGrantStore()
    initial = store.load(OWNER)
    review = manage_workspaces(review_request, visit_open=lambda: True)
    assert set(review) == {"status", "digest", "expiresAt"}
    assert review["status"] == "file_agent_folder_review_ready"
    assert review["expiresAt"] == 1_800_000_060_000
    file_request = review_request | {
        "action": "review_file_agent",
        "file": str(file),
        "expires_at": review["expiresAt"],
        "folder_digest": review["digest"],
    }
    probe = Mock(wraps=workspace_bridge.FileSourceReview.prepare)
    monkeypatch.setattr(workspace_bridge.FileSourceReview, "prepare", probe)

    visit_open = True

    def current():
        return visit_open

    denied = PermissionError
    if change == "folder":
        folder.rename(tmp_path / "former-folder")
        folder.mkdir()
        file.write_text("synthetic replacement", encoding="utf-8")
    elif change == "session":
        file_request["session_id"] = "c8e9d906-b32c-488d-85dd-6cf43644cd6e"
    elif change == "visit":
        file_request["visit_id"] = "c5412a2b-0bdd-4c3f-a33c-ec40407d3d29"
    elif change == "visit_closed_during_read":
        prepare = workspace_bridge.WorkspaceDirectoryReview.prepare

        def close_after_folder_check(*args, **kwargs):
            nonlocal visit_open
            checked = prepare(*args, **kwargs)
            assert checked is not None
            visit_open = False
            return checked

        monkeypatch.setattr(
            workspace_bridge.WorkspaceDirectoryReview, "prepare", close_after_folder_check
        )
    elif change == "deadline":
        file_request["expires_at"] -= 1
    elif change == "expired":
        now += 60
    elif change == "definition":
        definitions.save(replace(active, name="Updated fixture"), actor_user_id=OWNER)
    elif change == "workspace":
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
    elif change == "owner":
        set_agent_workspace_grant(OTHER, "other-project", actor_user_id=OTHER, allowed=True)
        other = definitions.get(OTHER, "fixture-agent", actor_user_id=OTHER)
        definitions.save(
            replace(other, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OTHER
        )
        file_request.update(user=OTHER, workspace="other-project")
    elif change == "outside":
        file_request["file"] = str(tmp_path / "outside.txt")
        denied = ValueError
    elif change == "case_alias":
        file_request["file"] = str(folder.with_name(folder.name.upper()) / file.name)
        denied = ValueError

    if change in (None, "replaced_before_save"):
        result = manage_workspaces(file_request, visit_open=current)
        assert set(result) == {"status", "digest", "expiresAt"}
        assert result["status"] == "file_agent_review_ready"
        assert result["expiresAt"] == review["expiresAt"]
        assert result["digest"] != review["digest"]
        probe.assert_called_once()
        save = file_request | {
            "action": "save_file_agent_consent",
            "confirmed_digest": result["digest"],
        }
        status = request(action="get_file_agent_consent")
        clear = request(action="clear_file_agent_consent")
        for operation in (save, status, clear):
            with pytest.raises(ValueError, match="Invalid workspace request"):
                manage_workspaces(operation)
        with pytest.raises(PermissionError, match="exact file agent review changed"):
            manage_workspaces(save | {"confirmed_digest": "c" * 64}, visit_open=current)
        assert store.load(OWNER) == initial
        if change == "replaced_before_save":
            file.rename(folder / "retired.txt")
            file.write_text("replacement", encoding="utf-8")
            with pytest.raises(PermissionError, match="exact file agent review changed"):
                manage_workspaces(save, visit_open=current)
            assert store.load(OWNER) == initial
            return
        saved = manage_workspaces(save, visit_open=current)
        assert saved == {
            "status": "file_agent_consent_saved",
            "expiresAt": store.load(OWNER).grants[-1].expires_at.isoformat(),
        }
        assert manage_workspaces(status, visit_open=current) == {
            "status": "file_agent_consent_ready",
            "expiresAt": saved["expiresAt"],
        }
        assert manage_workspaces(status | {"user": OTHER}, visit_open=current) == {
            "status": "file_agent_consent_ready",
            "expiresAt": None,
        }
        with pytest.raises(PermissionError, match="exact file agent review changed"):
            manage_workspaces(save, visit_open=current)
        with pytest.raises(PermissionError, match="file agent consent visit ended"):
            manage_workspaces(clear, visit_open=lambda: False)
        assert manage_workspaces(clear, visit_open=current) == {
            "status": "file_agent_consent_cleared"
        }
        assert not store.load(OWNER).grants
        return
    else:
        with pytest.raises(denied):
            manage_workspaces(file_request, visit_open=current)
        probe.assert_not_called()
    assert store.load(OWNER) == initial


@pytest.mark.parametrize("retire_at", ["service_lookup", "clock"])
def test_timer_candidates_stop_before_read_after_visit_retires(monkeypatch, tmp_path, retire_at):
    visit = True

    def clock():
        nonlocal visit
        if retire_at == "clock":
            visit = False
        return datetime.now(UTC)

    def get_timers():
        nonlocal visit
        if retire_at == "service_lookup":
            visit = False
        return timers

    timers = TimekeepingService(tmp_path / "timers.json", now_func=clock)
    list_timers = Mock(side_effect=AssertionError("retired visit read private timers"))
    monkeypatch.setattr(timers, "list_timers", list_timers)
    monkeypatch.setattr(workspace_bridge, "get_timekeeping_service", get_timers)

    with pytest.raises(PermissionError, match="timer agent review visit ended"):
        manage_workspaces(request(action="list_timer_agent_candidates"), visit_open=lambda: visit)
    list_timers.assert_not_called()


@pytest.mark.parametrize("change", [None, "feed", "definition", "read_grant", "visit", "workspace"])
@pytest.mark.parametrize("run_on_start", [False, True])
def test_calendar_agent_permission_is_separate_and_bound_to_current_review(
    definitions, monkeypatch, change, run_on_start
):
    from rex.calendar_accounts import CalendarAccountResolver
    from rex.proactivity.unattended import UnattendedGrantStore, UnattendedKind

    source = {"source": "https://example.invalid/private-calendar.ics?token=fixture"}
    raw = {
        "calendar": {"accounts": [{"id": "assigned", "ics": source}]},
        "users": {OWNER: {"calendar_accounts": ["assigned"]}},
    }
    monkeypatch.setattr(
        CalendarAccountResolver, "load", classmethod(lambda cls: cls.from_raw_config(raw))
    )
    store = UnattendedGrantStore()
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    definitions.save(
        replace(definition, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    calendar = request(action="review_calendar_consent")
    read_grant = request(
        action="set_calendar_consent",
        kind="monitor",
        allowed=True,
        confirmed_binding=manage_workspaces(calendar, visit_open=lambda: True)["binding"],
    )
    review = request(
        action="review_calendar_agent", workspace="own-project", agent_id="fixture-agent"
    )
    legacy_review = review
    if run_on_start:
        review = review | {"calendar_agent_mode": "event_start"}
    with pytest.raises(PermissionError):
        manage_workspaces(review, visit_open=lambda: True)
    grant = manage_workspaces(read_grant, visit_open=lambda: True)
    with pytest.raises(ValueError):
        manage_workspaces(review)
    with pytest.raises(PermissionError):
        manage_workspaces(review | {"user": OTHER}, visit_open=lambda: True)
    preview = manage_workspaces(review, visit_open=lambda: True)
    assert preview["feedId"] == "assigned"
    assert preview["source"] == "https://example.invalid"
    assert preview["name"] == "Fixture"
    assert not any(grant.source == "calendar_agent" for grant in store.load(OWNER).grants)
    save = review | {"action": "save_calendar_agent_consent", "confirmed_digest": preview["digest"]}
    if run_on_start:
        assert preview["calendarAgentMode"] == "event_start"
        legacy = manage_workspaces(legacy_review, visit_open=lambda: True)
        with pytest.raises(PermissionError):
            manage_workspaces(
                save | {"confirmed_digest": legacy["digest"]}, visit_open=lambda: True
            )

    if change == "read_grant":
        manage_workspaces(
            read_grant | {"allowed": False, "confirmed_binding": None}, visit_open=lambda: True
        )
        manage_workspaces(read_grant, visit_open=lambda: True)
    previous = store.load(OWNER)
    original_fsync = file_transactions.os.fsync
    replaced = False
    visiting = True

    def change_at_replace(fd):
        nonlocal replaced, visiting
        original_fsync(fd)
        if replaced:
            return
        replaced = True
        if change == "feed":
            source["source"] += "-replacement"
        if change == "definition":
            current = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
            definitions.save(replace(current, name="Changed"), actor_user_id=OWNER)
        if change == "visit":
            visiting = False
        if change == "workspace":
            set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)

    with monkeypatch.context() as patch:
        patch.setattr(file_transactions.os, "fsync", change_at_replace)
        if change is not None:
            with pytest.raises((PermissionError, agent_store.AgentDraftConflictError)):
                manage_workspaces(save, visit_open=lambda: visiting)
        else:
            saved = manage_workspaces(save, visit_open=lambda: visiting)
            assert saved == {
                "status": "calendar_agent_consent_saved",
                "expiresAt": grant["monitorExpiresAt"],
            }
    if change is not None:
        assert store.load(OWNER) == previous
        return

    consent = store.load(OWNER).grants[-1]
    assert consent.binding_digest == preview["digest"]
    assert consent.source == "calendar_agent"
    authority = UnattendedAuthority(store)
    _, monitor = authority.admit_calendar(OWNER, UnattendedKind.MONITOR, preview["feedReference"])
    assert monitor is not None
    assert authority.admit_calendar_agent(monitor) == (consent if run_on_start else None)
    status = request(action="get_calendar_agent_consent")
    empty = {"status": "calendar_agent_consent_ready", "approval": None}
    with pytest.raises(ValueError):
        manage_workspaces(status)
    with pytest.raises(PermissionError):
        manage_workspaces(status, visit_open=lambda: False)
    assert manage_workspaces(status | {"user": OTHER}, visit_open=lambda: True) == empty
    assert manage_workspaces(status, visit_open=lambda: True) == (
        {
            **empty,
            "approval": {
                "name": "Fixture",
                "scope": "own-project",
                "expiresAt": grant["monitorExpiresAt"],
            },
        }
        if run_on_start
        else empty
    )
    if run_on_start:
        assigned = source["source"]
        current = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
        definitions.save(replace(current, name="Changed"), actor_user_id=OWNER)
        assert manage_workspaces(status, visit_open=lambda: True) == empty
        definitions.save(current, actor_user_id=OWNER)
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
        assert manage_workspaces(status, visit_open=lambda: True) == empty
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
        source["source"] = assigned + "-replacement"
        assert manage_workspaces(status, visit_open=lambda: True) == empty
        source["source"] = assigned
        resolve_approval = UnattendedAuthority.admit_calendar_agent
        checks = 0

        def retire_feed_during_read(self, ticket):
            nonlocal checks
            checks += 1
            result = resolve_approval(self, ticket)
            if checks == 2:
                source["source"] = assigned + "-replacement"
            return result

        with monkeypatch.context() as patch:
            patch.setattr(UnattendedAuthority, "admit_calendar_agent", retire_feed_during_read)
            with pytest.raises(PermissionError):
                manage_workspaces(status, visit_open=lambda: True)
        source["source"] = assigned
        manage_workspaces(
            read_grant | {"allowed": False, "confirmed_binding": None}, visit_open=lambda: True
        )
        manage_workspaces(read_grant, visit_open=lambda: True)
        assert manage_workspaces(status, visit_open=lambda: True) == empty
    assert not authority.check(OWNER, "monitor", "calendar_agent").allowed
    with pytest.raises(ValueError, match="exact bounded consent"):
        authority.grant(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind="monitor",
            source="calendar_agent",
            lifetime=timedelta(minutes=10),
        )
    source["source"] = ""
    assert manage_workspaces(
        request(action="clear_calendar_agent_consent"), visit_open=lambda: True
    ) == {"status": "calendar_agent_consent_cleared"}
    grants = {item.grant_id: item for item in store.load(OWNER).grants}
    assert grants[consent.grant_id].revoked_at is not None
    assert any(item.source == "calendar" and item.revoked_at is None for item in grants.values())


@pytest.mark.parametrize("change", ["feed_replaced", "visit_ended", "revocation_visit_ended"])
def test_calendar_consent_rechecks_review_at_grant_replacement(
    definitions, tmp_path, monkeypatch, change
):
    from rex import file_transactions
    from rex.calendar_accounts import CalendarAccountResolver

    source = {"source": str(tmp_path / "assigned.ics")}
    raw = {
        "calendar": {"accounts": [{"id": "assigned", "ics": source}]},
        "users": {OWNER: {"calendar_accounts": ["assigned"]}},
    }
    monkeypatch.setattr(
        CalendarAccountResolver, "load", classmethod(lambda cls: cls.from_raw_config(raw))
    )
    get = request(action="get_calendar_consent")
    grant = request(
        action="set_calendar_consent",
        kind="monitor",
        allowed=True,
        confirmed_binding=manage_workspaces(
            request(action="review_calendar_consent"), visit_open=lambda: True
        )["binding"],
    )
    if change == "revocation_visit_ended":
        assert manage_workspaces(grant, visit_open=lambda: True)["monitorExpiresAt"] is not None
        grant |= {"allowed": False, "confirmed_binding": None}
    previous_expiry = manage_workspaces(get, visit_open=lambda: True)["monitorExpiresAt"]
    visit_open = True
    original_source = source["source"]
    fsync = file_transactions.os.fsync

    def change_before_replace(fd):
        nonlocal visit_open
        fsync(fd)
        if change == "feed_replaced":
            source["source"] = str(tmp_path / "replacement.ics")
        else:
            visit_open = False

    with monkeypatch.context() as patch:
        patch.setattr(file_transactions.os, "fsync", change_before_replace)
        with pytest.raises(PermissionError, match="Calendar consent (source changed|visit ended)"):
            manage_workspaces(grant, visit_open=lambda: visit_open)

    source["source"] = original_source
    assert manage_workspaces(get, visit_open=lambda: True)["monitorExpiresAt"] == previous_expiry


def test_https_calendar_consent_redacts_the_url_and_binds_the_exact_query(definitions, monkeypatch):
    from rex.calendar_accounts import CalendarAccountResolver

    source = {"source": "https://calendar.example.invalid:8443/private/path?proof=private-query"}
    raw = {
        "calendar": {"accounts": [{"id": "assigned", "ics": source}]},
        "users": {OWNER: {"calendar_accounts": ["assigned"]}},
    }
    monkeypatch.setattr(
        CalendarAccountResolver, "load", classmethod(lambda cls: cls.from_raw_config(raw))
    )
    get = request(action="review_calendar_consent")
    preview = manage_workspaces(get, visit_open=lambda: True)
    assert preview["configured"] and preview["sourceKind"] == "https"
    assert preview["source"] == "https://calendar.example.invalid:8443"
    assert "private" not in repr(preview)
    grant = request(
        action="set_calendar_consent",
        kind="monitor",
        allowed=True,
        confirmed_binding=preview["binding"],
    )
    assert manage_workspaces(grant, visit_open=lambda: True)["monitorExpiresAt"] is not None
    source["source"] += "2"
    changed = manage_workspaces(get, visit_open=lambda: True)
    assert changed["source"] == preview["source"] and changed["binding"] != preview["binding"]
    assert changed["monitorExpiresAt"] is None
    with pytest.raises(PermissionError):
        manage_workspaces(grant, visit_open=lambda: True)


@pytest.mark.parametrize("daily", [False, True])
def test_resume_requires_fresh_owner_confirmation_for_the_paused_schedule(
    definitions, tmp_path, monkeypatch, daily
):
    jobs_file = tmp_path / "jobs.json"
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.get_scheduler", lambda: Scheduler(jobs_file)
    )
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    manage_workspaces(
        request(action="set_scheduled_monitoring", allowed=True), visit_open=lambda: True
    )
    (preview,) = manage_workspaces(request())["monitorCandidates"]
    register = request(
        action="register_monitor",
        agent_id="fixture-agent",
        workspace="own-project",
        confirmed_digest=preview["digest"],
        interval_seconds=3600,
    )
    if daily:
        with pytest.raises(ValueError, match="time zone"):
            manage_workspaces(
                register | {"daily_schedule": "daily:09:00@Not/A_Zone"}, visit_open=lambda: True
            )
        assert Scheduler(jobs_file).list_jobs() == []
        register["daily_schedule"] = "daily:09:00@America/Chicago"
    manage_workspaces(register, visit_open=lambda: True)
    scheduler = Scheduler(jobs_file)
    (saved,) = scheduler.list_jobs()
    scheduler.update_job(saved.job_id, enabled=False)
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)
    (task,) = _handle_list(OWNER)["tasks"]
    assert task["agentMonitor"] is True and task["status"] == "paused"
    assert task["nextRun"] == ""
    assert task["schedule"] == ("Every day at 09:00 (America/Chicago)" if daily else "Every hour")
    assert _handle_list(OTHER)["tasks"] == []
    (paused,) = manage_workspaces(request())["monitorCandidates"]
    assert manage_workspaces(request(OTHER))["monitorCandidates"] == []
    resume = register | {"action": "resume_monitor", "confirmed_schedule": paused["resume"]}
    if daily:
        assert paused["fixedSchedule"] == register["daily_schedule"]
        with pytest.raises(PermissionError):
            manage_workspaces(
                resume | {"daily_schedule": "daily:10:00@America/Chicago"}, visit_open=lambda: True
            )
    with pytest.raises(PermissionError):
        manage_workspaces(resume | {"user": OTHER}, visit_open=lambda: True)
    assert manage_workspaces(resume, visit_open=lambda: True) == {"status": "resumed"}
    (enabled,) = Scheduler(jobs_file).list_jobs()
    assert enabled.enabled and enabled.job_id == saved.job_id
    if daily:
        assert enabled.next_run >= saved.next_run
        assert enabled.schedule == saved.schedule == register["daily_schedule"]
    else:
        assert enabled.next_run > saved.next_run
    assert enabled.run_count == saved.run_count

    scheduler.update_job(saved.job_id, enabled=False)
    with pytest.raises(PermissionError):
        manage_workspaces(resume, visit_open=lambda: True)
    (paused_again,) = manage_workspaces(request())["monitorCandidates"]
    fresh = resume | {"confirmed_schedule": paused_again["resume"]}
    manage_workspaces(
        request(action="set_scheduled_monitoring", allowed=False), visit_open=lambda: True
    )
    with pytest.raises(PermissionError):
        manage_workspaces(fresh, visit_open=lambda: True)
    manage_workspaces(
        request(action="set_scheduled_monitoring", allowed=True), visit_open=lambda: True
    )
    scheduler.remove_job(saved.job_id)
    with pytest.raises(PermissionError):
        manage_workspaces(fresh, visit_open=lambda: True)
    assert scheduler.list_jobs() == []


@pytest.mark.parametrize(
    "changed", ["consent", "workspace", "definition", "during_read", "definition_during_read"]
)
def test_tasks_shows_blocked_monitor_without_pausing_its_schedule(
    changed, definitions, tmp_path, monkeypatch
):
    jobs_path = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_path)
    for target in (
        "rex.scheduler.get_scheduler",
        "bridge.rex_agent_workspaces_bridge.get_scheduler",
    ):
        monkeypatch.setattr(target, lambda: scheduler)
    definition = replace(
        definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER),
        lifecycle_status=AgentLifecycle.ACTIVE,
    )
    definitions.save(definition, actor_user_id=OWNER)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))

    def set_consent(allowed):
        manage_workspaces(
            request(action="set_scheduled_monitoring", allowed=allowed), visit_open=lambda: True
        )

    set_consent(True)
    (preview,) = manage_workspaces(request())["monitorCandidates"]
    manage_workspaces(
        request(
            action="register_monitor",
            agent_id="fixture-agent",
            workspace="own-project",
            confirmed_digest=preview["digest"],
            interval_seconds=3600,
        ),
        visit_open=lambda: True,
    )
    (ready,) = _handle_list(OWNER)["tasks"]
    assert ready["status"] == "active" and ready["nextRun"]
    assert not ready.get("monitorBlocked")

    if changed == "consent":
        set_consent(False)
    elif changed == "workspace":
        manage_workspaces(request(action="set", workspace="own-project", allowed=False))
    elif changed == "definition":
        definitions.save(replace(definition, instructions="Updated fixture"), actor_user_id=OWNER)
    else:
        original_get = AgentDefinitionStore.get
        observed = False

        def update_after_read(*args, **kwargs):
            nonlocal observed
            result = original_get(*args, **kwargs)
            if not observed:
                observed = True
                if changed == "definition_during_read":
                    definitions.save(
                        replace(definition, instructions="Updated during read"),
                        actor_user_id=OWNER,
                    )
                else:
                    set_consent(False)
            return result

        monkeypatch.setattr(AgentDefinitionStore, "get", update_after_read)

    before = jobs_path.read_bytes()
    (blocked,) = _handle_list(OWNER)["tasks"]
    assert blocked["status"] == "active" and blocked["monitorBlocked"] is True
    assert blocked["nextRun"] == ""
    assert _handle_list(OTHER)["tasks"] == []
    assert jobs_path.read_bytes() == before

    paused = _handle_set_enabled(OWNER, blocked["id"], False)["task"]
    assert paused["status"] == "paused" and paused["nextRun"] == ""
    assert not paused.get("monitorBlocked")


def test_agent_note_save_refuses_a_newer_snapshot_with_the_same_text(definitions, monkeypatch):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    scope = {"owner": OWNER, "workspace": "own-project", "agent_id": "fixture-agent"}
    path, parts = LongTermMemory._agent_context_path(**scope)
    note = "Synthetic note"

    def add_record_after_save(*_args):
        rows, _ = LongTermMemory._agent_snapshot(path, parts)
        concurrent_record = MemoryEntry(category="facts", content={"fixture": "later record"})
        rows.append(concurrent_record.model_dump(mode="json"))
        LongTermMemory._write_agent_snapshot(path, parts, rows)

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge._audit_change", add_record_after_save)
    with pytest.raises(OSError, match="could not confirm the saved agent note"):
        manage_workspaces(
            request(
                action="set_agent_note",
                workspace="own-project",
                agent_id="fixture-agent",
                note=note,
                expected_revision=None,
            ),
            visit_open=lambda: True,
        )
    rows, _ = LongTermMemory._agent_snapshot(path, parts)
    assert [row["content"] for row in rows] == [{"agent_note": note}, {"fixture": "later record"}]


def test_agent_note_does_not_audit_verified_save_after_readback_retires_visit(
    definitions, monkeypatch
):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    current = True
    reads = 0
    original_snapshot = LongTermMemory._agent_snapshot
    note = "Synthetic readback note."

    def retire_after_readback(path, scope, **kwargs):
        nonlocal reads, current
        result = original_snapshot(path, scope, **kwargs)
        reads += 1
        if reads == 2:
            current = False
        return result

    monkeypatch.setattr(LongTermMemory, "_agent_snapshot", retire_after_readback)
    audited = []
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge._audit_change", lambda *args: audited.append(args)
    )
    with pytest.raises(PermissionError):
        manage_workspaces(
            request(
                action="set_agent_note",
                workspace="own-project",
                agent_id="fixture-agent",
                note=note,
                expected_revision=None,
            ),
            visit_open=lambda: current,
        )
    assert audited == [(OWNER, "agent_private_note", "attempted_unverified")]
    assert reads == 2
    path, scoped = LongTermMemory._agent_context_path(OWNER, "own-project", "fixture-agent")
    rows, _ = original_snapshot(path, scoped)
    assert LongTermMemory._agent_note(rows) == note


def test_owner_edits_one_agent_note_without_overwriting_other_memory(definitions):
    scoped = {"owner": OWNER, "workspace": "own-project", "agent_id": "fixture-agent"}
    get_note = request(action="get_agent_note", workspace="own-project", agent_id="fixture-agent")
    original = MemoryEntry(category="facts", content={"fixture": "existing record"})
    LongTermMemory.replace_agent_context_entries(**scoped, actor_user_id=OWNER, entries=[original])
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    assert manage_workspaces(request())["memoryAgents"] == []

    def open_visit():
        return True

    with pytest.raises(PermissionError):
        manage_workspaces(get_note, visit_open=open_visit)
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    assert manage_workspaces(request())["memoryAgents"] == [
        {"agentId": "fixture-agent", "name": "Fixture", "scope": "own-project"}
    ]
    assert manage_workspaces(request(OTHER))["memoryAgents"] == []
    before = manage_workspaces(get_note, visit_open=open_visit)
    assert before["status"] == "note_ready" and before["note"] == ""
    save = get_note | {
        "action": "set_agent_note",
        "note": "Fixture project uses a blue label.",
        "expected_revision": before["revision"],
    }
    with pytest.raises(PermissionError):
        manage_workspaces(save | {"user": OTHER}, visit_open=open_visit)
    with pytest.raises(PermissionError):
        manage_workspaces(save | {"workspace": "other-project"}, visit_open=open_visit)
    with pytest.raises(ValueError):
        manage_workspaces(save | {"note": "invalid\nvalue"}, visit_open=open_visit)
    saved = manage_workspaces(save, visit_open=open_visit)
    assert saved["note"] == save["note"] and saved["revision"] != before["revision"]
    entries, _ = LongTermMemory.read_agent_context_entries(**scoped)
    assert [entry.content for entry in entries] == [original.content, {"agent_note": save["note"]}]
    with pytest.raises(PermissionError):
        manage_workspaces(save | {"note": "different note"}, visit_open=open_visit)
    delete = save | {"note": "", "expected_revision": saved["revision"]}
    assert manage_workspaces(delete, visit_open=open_visit)["note"] == ""
    assert LongTermMemory.read_agent_context_entries(**scoped)[0] == (original,)


@pytest.mark.parametrize("failure", ["read_error", "different_snapshot"])
def test_agent_note_audits_unconfirmed_readback_after_replacement(
    definitions, monkeypatch, failure
):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    path, scope = LongTermMemory._agent_context_path(OWNER, "own-project", "fixture-agent")
    original_read = LongTermMemory._agent_snapshot
    audits = []

    def read_snapshot(path, scope, **kwargs):
        rows, digest = original_read(path, scope, **kwargs)
        if digest is not None:
            if failure == "read_error":
                raise OSError("synthetic private read failure")
            return rows, b"unexpected digest"
        return rows, digest

    monkeypatch.setattr(LongTermMemory, "_agent_snapshot", read_snapshot)
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge._audit_change", lambda *args: audits.append(args)
    )
    note = "Synthetic note."
    with pytest.raises(OSError):
        manage_workspaces(
            request(
                action="set_agent_note",
                workspace="own-project",
                agent_id="fixture-agent",
                note=note,
                expected_revision=None,
            ),
            visit_open=lambda: True,
        )
    assert audits == [(OWNER, "agent_private_note", "attempted_unverified")]
    rows, _ = original_read(path, scope)
    assert LongTermMemory._agent_note(rows) == note


@pytest.mark.parametrize("failure", ["withdrawn", "replaced"])
def test_agent_note_requires_final_bridge_readback_before_auditing_saved(
    definitions, monkeypatch, failure
):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    current = True
    audited = []
    original_note = LongTermMemory.agent_note

    def final_readback(**kwargs):
        nonlocal current
        note, revision = original_note(**kwargs)
        if failure == "withdrawn":
            current = False
            return note, revision
        return "Synthetic replacement", "a" * 64

    monkeypatch.setattr(LongTermMemory, "agent_note", final_readback)
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge._audit_change", lambda *args: audited.append(args)
    )
    with pytest.raises(PermissionError if failure == "withdrawn" else OSError):
        manage_workspaces(
            request(
                action="set_agent_note",
                workspace="own-project",
                agent_id="fixture-agent",
                note="Synthetic saved note",
                expected_revision=None,
            ),
            visit_open=lambda: current,
        )
    assert audited == [(OWNER, "agent_private_note", "attempted_unverified")]


def test_note_requires_an_open_desktop_visit_and_skips_read_after_retirement(
    definitions, monkeypatch
):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    action = request(action="get_agent_note", workspace="own-project", agent_id="fixture-agent")
    current = True

    def retire_visit(_owner, _workspace):
        nonlocal current
        current = False
        return "legacy"

    def unexpected_read(**_kwargs):
        pytest.fail("Retired visit opened the private memory snapshot")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grant_revision", retire_visit
    )
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(action)
    monkeypatch.setattr(LongTermMemory, "agent_note", unexpected_read)
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: current)
    assert not current


@pytest.mark.parametrize("grant", ["missing", "visit_retired", "revoked_during_definition_read"])
def test_private_note_checks_workspace_before_agent_lookup(definitions, monkeypatch, grant):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    definition = replace(definition, memory_policy={"read_private_workspace": True})
    action = request(action="get_agent_note", workspace="own-project", agent_id="fixture-agent")
    current = True
    admitted = grant != "missing"
    lookups = []

    def workspace_revision(_owner, _workspace):
        nonlocal current
        if grant == "visit_retired":
            current = False
        return "legacy" if admitted else None

    def get_definition(_store, owner, agent_id, *, actor_user_id, require_current_access=None):
        nonlocal admitted
        assert owner == actor_user_id == OWNER and agent_id == "fixture-agent"
        if require_current_access is not None:
            require_current_access()
        lookups.append((current, admitted))
        if grant == "revoked_during_definition_read":
            admitted = False
        return definition

    def unexpected_note(**_kwargs):
        pytest.fail("Read a private note after workspace access was lost")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grant_revision", workspace_revision
    )
    monkeypatch.setattr(AgentDefinitionStore, "get", get_definition)
    monkeypatch.setattr(LongTermMemory, "agent_note", unexpected_note)
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: current)
    expected = [(True, True)] if grant == "revoked_during_definition_read" else []
    assert lookups == expected


def test_revoked_workspace_during_note_save_leaves_snapshot_unwritten(definitions, monkeypatch):
    current = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert current is not None
    definitions.save(
        replace(current, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    revision = "legacy"
    original_save = LongTermMemory.set_agent_note

    def revoke_and_save(**kwargs):
        nonlocal revision
        revision = None
        return original_save(**kwargs)

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grant_revision",
        lambda _owner, _workspace: revision,
    )
    monkeypatch.setattr(LongTermMemory, "set_agent_note", revoke_and_save)
    with pytest.raises(PermissionError):
        manage_workspaces(
            request(
                action="set_agent_note",
                workspace="own-project",
                agent_id="fixture-agent",
                note="Synthetic note",
                expected_revision=None,
            ),
            visit_open=lambda: True,
        )
    assert LongTermMemory.read_agent_context_entries(
        owner=OWNER, workspace="own-project", agent_id="fixture-agent"
    ) == ((), None)


@pytest.mark.parametrize("saving", [False, True])
def test_replaced_workspace_grant_retires_private_note_operation(definitions, monkeypatch, saving):
    current = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    definitions.save(
        replace(current, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    workspace = current.workspace_scope
    set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    entry = {"workspace": workspace, "agent_id": current.agent_id}
    save = request(
        action="set_agent_note", note="Synthetic original", expected_revision=None, **entry
    )
    saved = manage_workspaces(save, visit_open=lambda: True)
    read = request(action="get_agent_note", **entry)
    pending = (
        save | {"note": "Synthetic replacement", "expected_revision": saved["revision"]}
        if saving
        else read
    )
    method = "set_agent_note" if saving else "agent_note"

    with monkeypatch.context() as patch:
        original = getattr(LongTermMemory, method)

        def replace_grant(**kwargs):
            set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=False)
            set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
            return original(**kwargs)

        patch.setattr(LongTermMemory, method, replace_grant)
        with pytest.raises(PermissionError):
            manage_workspaces(pending, visit_open=lambda: True)

    assert manage_workspaces(read, visit_open=lambda: True) == saved
    if saving:
        assert (
            manage_workspaces(pending, visit_open=lambda: True)["note"] == "Synthetic replacement"
        )


def test_private_note_stays_unopened_when_path_check_retires_visit(definitions, monkeypatch):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    scope = {"owner": OWNER, "workspace": "own-project", "agent_id": "fixture-agent"}
    path, _ = LongTermMemory._agent_context_path(**scope)
    original_path = LongTermMemory._agent_context_path
    original_open = Path.open
    current = True
    resolutions = 0
    opens = []

    def resolve_path(*args, **kwargs):
        nonlocal resolutions, current
        resolved = original_path(*args, **kwargs)
        resolutions += 1
        if resolutions == 2:
            current = False
        return resolved

    def record_open(candidate, *args, **kwargs):
        if candidate == path:
            opens.append(candidate)
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(LongTermMemory, "_agent_context_path", resolve_path)
    monkeypatch.setattr(Path, "open", record_open)
    action = request(
        action="get_agent_note", workspace=scope["workspace"], agent_id=scope["agent_id"]
    )
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: current)
    assert not current
    assert opens == []


@pytest.mark.parametrize("retire_on", [1, 2], ids=["before-edit", "after-write"])
def test_private_note_save_checks_authority_at_each_snapshot_open(
    definitions, monkeypatch, retire_on
):
    definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    assert definition is not None
    definitions.save(
        replace(definition, memory_policy={"read_private_workspace": True}), actor_user_id=OWNER
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    path, scope = LongTermMemory._agent_context_path(OWNER, "own-project", "fixture-agent")
    original_snapshot = LongTermMemory._agent_snapshot
    original_path = LongTermMemory._agent_context_path
    original_open = Path.open
    current = True
    reads = 0
    checking_snapshot = False
    retired_opens = []
    audited = []

    def read_snapshot(candidate, parts, **kwargs):
        nonlocal reads, checking_snapshot
        reads += 1
        checking_snapshot = True
        try:
            return original_snapshot(candidate, parts, **kwargs)
        finally:
            checking_snapshot = False

    def resolve_path(*args, **kwargs):
        nonlocal current
        result = original_path(*args, **kwargs)
        if checking_snapshot and reads == retire_on:
            current = False
        return result

    def record_open(candidate, *args, **kwargs):
        if candidate == path and not current:
            retired_opens.append(candidate)
        return original_open(candidate, *args, **kwargs)

    note = "Synthetic note."
    with monkeypatch.context() as patches:
        patches.setattr(LongTermMemory, "_agent_snapshot", read_snapshot)
        patches.setattr(LongTermMemory, "_agent_context_path", resolve_path)
        patches.setattr(Path, "open", record_open)
        patches.setattr(
            "bridge.rex_agent_workspaces_bridge._audit_change", lambda *args: audited.append(args)
        )
        with pytest.raises(PermissionError):
            manage_workspaces(
                request(
                    action="set_agent_note",
                    workspace="own-project",
                    agent_id="fixture-agent",
                    note=note,
                    expected_revision=None,
                ),
                visit_open=lambda: current,
            )

    assert reads == retire_on
    assert not current
    assert retired_opens == []
    assert audited == (
        [(OWNER, "agent_private_note", "attempted_unverified")] if retire_on == 2 else []
    )
    rows, _ = original_snapshot(path, scope)
    assert LongTermMemory._agent_note(rows) == (note if retire_on == 2 else "")
