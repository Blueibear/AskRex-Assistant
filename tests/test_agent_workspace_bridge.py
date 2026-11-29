"""Exercise the desktop adapter against copied synthetic permission stores."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridge.rex_agent_workspaces_bridge import manage_workspaces
from bridge.rex_tasks_bridge import _handle_list
from rex import file_transactions
from rex.actions.lifecycle import lifecycle_from_legacy_status
from rex.agents.definition import AgentDefinition
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import resolve_agent_limits
from rex.agents.run import AgentRunStore
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.capabilities.registry import (
    Capability,
    CapabilityRegistry,
    procedure_dependency_fingerprint,
)
from rex.mcp.definition import McpServerDefinition
from rex.mcp.store import McpServerDefinitionStore
from rex.memory import LongTermMemory, MemoryEntry
from rex.model_router import ProviderRouteSelection
from rex.permissions import get_permissions, read_agent_workspace_grants, set_agent_workspace_grant
from rex.proactivity.unattended import UnattendedAuthority
from rex.procedural_memory import ProceduralMemory, ProcedureDefinition, ProcedureScope
from rex.runtime.events import EventKind, TurnEventStream
from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
from rex.runtime_paths import users_data_dir
from rex.scheduler import Scheduler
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


def test_run_history_is_a_bounded_read_of_the_current_owner_workspace(definitions):
    action = request(action="list_agent_runs", workspace="own-project", agent_id="fixture-agent")
    set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=True)
    empty = {"status": "agent_runs_ready", "runs": []}
    assert manage_workspaces(action, visit_open=lambda: True) == empty
    assert not (users_data_dir() / OWNER / "agents" / "runs.sqlite3").exists()

    store = AgentRunStore()
    owner_definition = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    other_definition = definitions.get(OTHER, "fixture-agent", actor_user_id=OTHER)

    def record(definition, result):
        context = TurnContext.create(
            user_id=definition.owner_user_id,
            scope="user",
            source="electron",
            device_id=None,
            response_mode="screen",
            authorization=AuthorizationSnapshotRef("policy", "permission"),
            identity_resolution="explicit",
            clock=lambda: 1_000_000,
        )
        run = store.start(
            replace(definition, lifecycle_status=AgentLifecycle.ACTIVE),
            context,
            workspace_scope=definition.workspace_scope,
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
        ids = [record(owner_definition, EventKind.COMPLETED) for _ in range(10)]
        last = record(owner_definition, None)
        record(other_definition, EventKind.FAILED)
        record(replace(owner_definition, workspace_scope="excluded"), EventKind.FAILED)
        record(replace(owner_definition, agent_id="excluded"), EventKind.FAILED)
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
                    "linkedActionCount": 2,
                    "actionOutcomes": ["verified", None],
                },
                *[
                    {
                        "runId": run_id,
                        "status": "completed",
                        "durationMs": 7,
                        "agentVersion": 1,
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
    legacy = manage_workspaces(action, visit_open=lambda: True)
    assert legacy == {
        "status": "agent_runs_ready",
        "runs": [
            dict(run, linkedActionCount=None, actionOutcomes=None) for run in observed["runs"]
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


def test_run_history_stops_private_queries_after_workspace_revocation(definitions, monkeypatch):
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
        return columns

    monkeypatch.setattr(AgentRunStore, "_action_columns", staticmethod(revoke_after_schema))
    with pytest.raises(PermissionError):
        manage_workspaces(action, visit_open=lambda: True)
    assert not any("agent_run_actions" in query for query in queries)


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
    draft = manage_workspaces(
        request(owner, **{**NEW_AGENT, "workspace": scope}), visit_open=lambda: True
    )["draft"]
    assert draft["scope"] == scope
    assert manage_workspaces(request(owner))["localAgents"] == []
    manage_workspaces(request(owner, action="set", workspace=scope, allowed=False))
    assert manage_workspaces(bootstrap, visit_open=lambda: True) == {"status": "workspace_conflict"}
    assert not read_agent_workspace_grants(owner)


def test_first_workspace_retirement_at_commit_rolls_back_the_grant(definitions):
    owner = "fixture-new-owner"
    checks = iter((True, False))
    with pytest.raises(PermissionError):
        manage_workspaces(
            request(owner, action="create_first_workspace", workspace="private_" + "a" * 32),
            visit_open=lambda: next(checks),
        )
    assert not read_agent_workspace_grants(owner)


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
@pytest.mark.parametrize("action", ["get_agent_draft_text", "get_agent_note"])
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
        {"expected_revision": definition_revision(draft)}
        if action == "get_agent_draft_text"
        else {}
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
        "purpose": original.purpose,
        "instructions": original.instructions,
        "wallSeconds": 60,
        "toolCalls": 8,
        "readRetries": 1,
        "privateMemory": False,
        "clockAllowed": False,
        "inputTokens": 4096,
        "outputTokens": 256,
    }
    update = request(action="set_agent_draft_text", field="purpose", text="New purpose", **target)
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
    update = request(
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
    update = request(action="set_agent_draft_tool_limit", tool_calls=0, **target)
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
    update = request(action="set_agent_draft_token_limit", field=field, tokens=0, **target)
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
    update = request(action="set_agent_draft_read_retry_limit", read_retries=0, **target)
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
    update = request(action="set_agent_draft_private_memory", allowed=True, **target)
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
    update = request(action="set_agent_draft_private_memory", allowed=True, **target)
    assert manage_workspaces(update, visit_open=lambda: True) == {
        "status": "draft_validation_blocked"
    }
    assert definitions.get(OWNER, legacy.agent_id, actor_user_id=OWNER).memory_policy == {
        "read_private_workspace": 1
    }


def test_clock_access_edits_the_exact_draft_and_preserves_other_rules(definitions):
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
    update = request(action="set_agent_draft_clock", allowed=True, **target)

    def live():
        return True

    assert manage_workspaces(preview, visit_open=live)["clockAllowed"] is False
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
    assert receipt["status"] == "draft_clock_saved"
    assert receipt["clockAllowed"] is True
    assert receipt["draft"]["revision"] == definition_revision(saved)
    assert saved == replace(
        original,
        capability_bindings=other_rules + ({"capability_id": "time_now", "effect": "allow"},),
        updated_at=saved.updated_at,
    )
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}
    disable = {**update, "expected_revision": definition_revision(saved), "allowed": False}
    assert manage_workspaces(disable, visit_open=live)["clockAllowed"] is False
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
def test_clock_editor_preserves_existing_restrictive_rules(definitions, rule):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    legacy = definitions.save(replace(original, capability_bindings=(rule,)), actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, legacy.workspace_scope, actor_user_id=OWNER, allowed=True)
    target = {
        "agent_id": legacy.agent_id,
        "workspace": legacy.workspace_scope,
        "expected_revision": definition_revision(legacy),
    }
    preview = request(action="get_agent_draft_text", **target)
    assert manage_workspaces(preview, visit_open=lambda: True)["clockAllowed"] is None
    update = request(action="set_agent_draft_clock", allowed=True, **target)
    assert manage_workspaces(update, visit_open=lambda: True) == {
        "status": "draft_validation_blocked"
    }
    assert definitions.get(OWNER, legacy.agent_id, actor_user_id=OWNER) == legacy


def test_remove_draft_capability_preserves_deny_rules_and_other_allowances(definitions):
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    clock = {"capability_id": "time_now", "effect": "allow"}
    timing = {"capability_id": "timekeeping_read", "effect": "allow"}
    deny = {**timing, "effect": "deny"}
    draft = definitions.save(
        replace(
            original,
            capability_bindings=(timing, clock, deny, {**timing, "requires_approval": True}),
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
    update = request(
        action="remove_agent_draft_capability", capability_id="timekeeping_read", **target
    )

    def live():
        return True

    assert manage_workspaces(preview, visit_open=live)["removableCapabilities"] == [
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
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft

    saved = manage_workspaces(update, visit_open=live)
    current = definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER)
    assert saved["status"] == "draft_capability_removed"
    assert saved["capabilityId"] == "timekeeping_read"
    assert saved["draft"]["revision"] == definition_revision(current)
    assert current == replace(
        draft, capability_bindings=(clock, deny), updated_at=current.updated_at
    )
    assert manage_workspaces(update, visit_open=live) == {"status": "draft_conflict"}
    assert manage_workspaces(
        {**update, "expected_revision": definition_revision(current)}, visit_open=live
    ) == {"status": "draft_validation_blocked"}


def test_private_draft_text_read_and_save_recheck_authority(definitions, monkeypatch):
    result = manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = result["draftAgents"]
    target = {
        "agent_id": draft["agentId"],
        "workspace": draft["scope"],
        "expected_revision": draft["revision"],
    }
    original = definitions.get(OWNER, draft["agentId"], actor_user_id=OWNER)
    grants = iter([frozenset({"own-project"}), frozenset()])
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants",
        lambda _owner: next(grants),
    )
    with pytest.raises(PermissionError):
        manage_workspaces(request(action="get_agent_draft_text", **target), visit_open=lambda: True)
    grant = frozenset({"own-project"})

    def revoke_before_write(path, text, *, before_replace):
        nonlocal grant
        grant = frozenset()
        return file_transactions.atomic_write_text(path, text, before_replace=before_replace)

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", lambda _owner: grant
    )
    monkeypatch.setattr("rex.agents.store.atomic_write_text", revoke_before_write)
    assert manage_workspaces(
        request(action="set_agent_draft_text", field="instructions", text="Changed", **target),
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
    payload = request(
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


def test_owner_creates_only_an_inert_draft_in_a_granted_workspace(definitions):
    payload = request(**NEW_AGENT)
    with pytest.raises(ValueError):
        manage_workspaces(payload)
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: True)
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    with pytest.raises(PermissionError):
        manage_workspaces(request(user=OTHER, **NEW_AGENT), visit_open=lambda: True)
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
        payload = request(**NEW_AGENT)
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
        if action == "set_agent_draft_model":
            preview = manage_workspaces(
                request(action="get_agent_draft_model", **target), visit_open=lambda: True
            )
            payload["confirmed_model"] = preview["digest"]

    def replace_during_audit(owner, _action, _outcome):
        current = definitions.get(owner, payload["agent_id"], actor_user_id=owner)
        assert current.lifecycle_status is after_status
        definitions.save(replace(current, name="Newer revision"), actor_user_id=owner)

    monkeypatch.setattr("bridge.rex_agent_workspaces_bridge._audit_change", replace_during_audit)
    assert manage_workspaces(payload, visit_open=lambda: True) == {"status": "draft_conflict"}
    assert definitions.get(OWNER, payload["agent_id"], actor_user_id=OWNER).name == "Newer revision"


def test_workspace_revocation_at_draft_publication_leaves_no_record(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    write = file_transactions.atomic_write_text

    def revoke_before_write(path, text, *, before_replace):
        set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
        return write(path, text, before_replace=before_replace)

    monkeypatch.setattr("rex.agents.store.atomic_write_text", revoke_before_write)
    payload = request(**NEW_AGENT)
    with pytest.raises(PermissionError):
        manage_workspaces(payload, visit_open=lambda: True)
    assert definitions.get(OWNER, NEW_AGENT["agent_id"], actor_user_id=OWNER) is None


def test_draft_model_confirmation_binds_exact_revision_and_live_route(definitions, monkeypatch):
    current = ProviderRouteSelection("transformers", "fixture/local-model")
    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.configured_agent_route", lambda **_: current
    )
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    created = manage_workspaces(request(**NEW_AGENT), visit_open=lambda: True)["draft"]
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
    save = request(action="set_agent_draft_model", confirmed_model=preview["digest"], **target)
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
        request(action="set_agent_draft_model", confirmed_model=preview["digest"], **target),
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
            skill_refs=("private-fixture-skill",),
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
        "skills": "invalid_reference",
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
                "removableCapabilities": ["time_now"],
            }
            if expected == "resolved"
            else {}
        ),
    }
    assert definitions.get(OWNER, draft.agent_id, actor_user_id=OWNER) == draft
    assert manage_workspaces(query | {"expected_revision": "0" * 64}, visit_open=lambda: True) == {
        "status": "draft_conflict"
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"resource_policy": {"max_tool_calls": 65}},
        {"retry_policy": {"max_read_retries": 2}},
        {"verification_policy": {"unsupported": True}},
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

    def read_config():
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
    draft = definitions.save(
        replace(draft, skill_refs=(f"{procedure.procedure_id}@{skill_version}",)),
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
    assert result == {
        "status": "draft_references_checked",
        "capabilities": "none",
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


@pytest.mark.parametrize("retirement", ["catalog_edit", "skill_edit", "skill_revocation"])
def test_draft_reference_review_skips_reads_after_retirement(definitions, monkeypatch, retirement):
    from bridge import rex_agent_workspaces_bridge as bridge

    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    original = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    draft = definitions.save(
        replace(
            original,
            skill_refs=("proc_0123456789abcdef01234567@v1",),
            model_policy={"allowed_providers": ["transformers"], "allowed_models": ["test-local"]},
        ),
        actor_user_id=OWNER,
    )
    remaining_reads = []

    def review_catalog(_draft):
        if retirement == "catalog_edit":
            definitions.save(replace(draft, name="Edited during catalog read"), actor_user_id=OWNER)
        return "resolved", []

    def review_skills(_draft):
        remaining_reads.append("skills")
        if retirement == "skill_edit":
            definitions.save(replace(draft, name="Edited during skill read"), actor_user_id=OWNER)
        if retirement == "skill_revocation":
            set_agent_workspace_grant(
                OWNER, draft.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        return "resolved"

    def review_config(_draft):
        remaining_reads.append("config")
        return "outside_allowlist"

    monkeypatch.setattr(bridge, "_review_draft_capabilities", review_catalog)
    monkeypatch.setattr(bridge, "inspect_skill_references", review_skills)
    monkeypatch.setattr(bridge, "_inspect_configured_model", review_config)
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
    assert remaining_reads == ([] if retirement == "catalog_edit" else ["skills"])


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

    def read_grants(owner):
        nonlocal grant_reads
        grant_reads += 1
        if grant_reads == 3:
            definitions.save(edited, actor_user_id=OWNER)
        return read_agent_workspace_grants(owner)

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", read_grants
    )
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


@pytest.mark.parametrize("scenario", ["approve", "stale", "retired", "revoked", "unresolved"])
@pytest.mark.parametrize("source", [AgentLifecycle.VALIDATED, AgentLifecycle.REVOKED])
def test_approval_is_bound_to_exact_revision_and_live_owner_visit(
    definitions, monkeypatch, scenario, source
):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    draft = definitions.get(OWNER, "fixture-agent", actor_user_id=OWNER)
    validated = definitions.save(replace(draft, lifecycle_status=source), actor_user_id=OWNER)
    query = request(
        action="get_validated_agent_draft",
        agent_id=validated.agent_id,
        workspace=validated.workspace_scope,
        expected_revision=definition_revision(validated),
    )
    revoked = source is AgentLifecycle.REVOKED
    assert manage_workspaces(query)["status"] == (
        "draft_conflict" if revoked else "draft_approval_ready"
    )
    approval = query | {"action": "reapprove_agent" if revoked else "approve_agent_draft"}
    wrong_action = "approve_agent_draft" if revoked else "reapprove_agent"
    assert manage_workspaces(query | {"action": wrong_action}, visit_open=lambda: True) == {
        "status": "draft_conflict"
    }
    with pytest.raises(ValueError, match="Invalid workspace request"):
        manage_workspaces(approval)
    with pytest.raises(PermissionError):
        manage_workspaces(approval | {"user": OTHER}, visit_open=lambda: True)

    expected = validated
    if scenario == "stale":
        expected = definitions.save(replace(validated, name="Changed"), actor_user_id=OWNER)
    visit_open = True

    def references_resolve(checked):
        nonlocal visit_open
        assert checked == validated
        if scenario == "retired":
            visit_open = False
        if scenario == "revoked":
            set_agent_workspace_grant(
                OWNER, validated.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        return scenario != "unresolved"

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge._draft_references_resolve", references_resolve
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
    assert manage_workspaces(query)["status"] == (
        "draft_conflict" if paused else "draft_activation_ready"
    )
    query["action"] = "resume_agent" if paused else "activate_agent_draft"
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
            "confirmed_revision": definition_revision(approved),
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
    if retire:
        with pytest.raises(PermissionError, match="visit ended"):
            manage_workspaces(query, visit_open=lambda: current)
        assert stopped
    else:
        assert manage_workspaces(query, visit_open=lambda: current) == {
            "status": "activation_blocked"
        }


@pytest.mark.parametrize("retirement", ["grant", "visit"])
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
        if retirement == "grant":
            set_agent_workspace_grant(OWNER, "own-project", actor_user_id=OWNER, allowed=False)
        else:
            visit = False

    monkeypatch.setattr(file_transactions.os, "fsync", revoke_before_replace)
    result = manage_workspaces(
        request(
            action="rename_agent_draft",
            agent_id=draft["agentId"],
            workspace=draft["scope"],
            expected_revision=draft["revision"],
            name="Discarded rename",
        ),
        visit_open=lambda: visit,
    )
    assert result == {"status": "draft_conflict"}
    assert target.read_bytes() == old_bytes
    assert manage_workspaces(request())["draftAgents"] == ([] if retirement == "grant" else [draft])


@pytest.mark.parametrize("change", ["none", "revision", "state", "grant", "visit"])
def test_owner_can_archive_only_the_exact_reviewed_draft(definitions, monkeypatch, change):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    (draft,) = manage_workspaces(request())["draftAgents"]
    edit = {
        "action": "archive_agent_draft",
        "agent_id": draft["agentId"],
        "workspace": draft["scope"],
        "expected_revision": draft["revision"],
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


def test_desktop_lists_only_disabled_mcp_drafts_in_a_live_granted_workspace(
    definitions, monkeypatch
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
        return drafts

    monkeypatch.setattr(McpServerDefinitionStore, "list", revoke_while_reading)
    with pytest.raises(PermissionError):
        list_drafts(query)


def test_desktop_mcp_draft_inventory_stops_before_storage_when_visit_ends(definitions, monkeypatch):
    manage_workspaces(request(action="set", workspace="own-project", allowed=True))
    current = True

    def read_grants(_owner):
        nonlocal current
        current = False
        return frozenset({"own-project"})

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", read_grants
    )
    monkeypatch.setattr(McpServerDefinitionStore, "list", lambda *_a, **_kw: pytest.fail("read"))

    with pytest.raises(PermissionError):
        manage_workspaces(
            request(action="list_mcp_drafts", workspace="own-project"),
            visit_open=lambda: current,
        )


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

    monkeypatch.setattr(file_transactions.os, "fsync", retire_before_replace)
    with pytest.raises(PermissionError):
        manage_workspaces(edit, visit_open=lambda: visit)
    assert (
        store.get(OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=edit["workspace"])
        == draft
    )


def test_mcp_endpoint_edit_refuses_a_concurrent_saved_revision(mcp_endpoint_edit, monkeypatch):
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
        return transaction(path, **kwargs)

    monkeypatch.setattr(mcp_store, "file_transaction", save_before_lock)
    assert manage_workspaces(edit, visit_open=lambda: True) == {"status": "mcp_draft_conflict"}
    assert (
        store.get(OWNER, draft.server_id, actor_user_id=OWNER, workspace_scope=edit["workspace"])
        == newer
    )


def test_desktop_creates_an_inert_mcp_draft_in_only_the_current_workspace(definitions, monkeypatch):
    from rex.mcp import store as mcp_store

    workspace = "own-project"
    create = request(
        action="create_mcp_draft",
        workspace=workspace,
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


@pytest.mark.parametrize("retirement", ["visit", "workspace"])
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

    monkeypatch.setattr(file_transactions.os, "fsync", retire_before_replace)
    with pytest.raises(PermissionError):
        manage_workspaces(
            request(
                action="create_mcp_draft",
                workspace=workspace,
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
        confirmed_digest=preview["digest"],
        interval_seconds=3600,
    )
    with pytest.raises(PermissionError):
        manage_workspaces(approve | {"user": OTHER})
    with pytest.raises(ValueError):
        manage_workspaces(approve | {"interval_seconds": 60})
    definitions.save(
        replace(current, instructions="Updated synthetic instructions"), actor_user_id=OWNER
    )
    with pytest.raises(PermissionError, match="definition changed"):
        manage_workspaces(approve)
    (refreshed,) = manage_workspaces(request())["monitorCandidates"]
    updated = approve | {"confirmed_digest": refreshed["digest"]}
    assert Scheduler(jobs_file).list_jobs() == []
    assert manage_workspaces(updated) == {"status": "scheduled"}
    assert manage_workspaces(updated) == {"status": "scheduled"}
    (saved,) = Scheduler(jobs_file).list_jobs()
    assert saved.owner_user_id == OWNER
    assert (
        saved.agent_monitor is not None
        and saved.agent_monitor.definition_digest == refreshed["digest"]
    )
    assert saved.schedule == "interval:3600"
    assert manage_workspaces(request())["monitorCandidates"] == []
    authority.revoke(owner_user_id=OWNER, actor_user_id=OWNER, grant_id=grant.grant_id)
    with pytest.raises(PermissionError):
        manage_workspaces(updated)


def test_monitoring_can_be_revoked_during_an_independent_workspace_outage(definitions, monkeypatch):
    def unavailable(_owner):
        raise OSError("Synthetic workspace outage")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", unavailable
    )
    get_request = request(action="get_scheduled_monitoring")
    set_request = request(action="set_scheduled_monitoring", allowed=True)
    assert manage_workspaces(get_request)["monitoring"] == {"expiresAt": None, "paused": False}
    with pytest.raises(ValueError):
        manage_workspaces(set_request | {"kind": "act"})
    with pytest.raises(ValueError):
        manage_workspaces(set_request | {"allowed": "true"})
    assert manage_workspaces(set_request)["monitoring"]["expiresAt"] is not None
    assert manage_workspaces(get_request | {"user": OTHER})["monitoring"]["expiresAt"] is None
    assert manage_workspaces(set_request | {"allowed": False})["monitoring"]["expiresAt"] is None
    assert manage_workspaces(get_request)["monitoring"]["expiresAt"] is None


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
    first = manage_workspaces(get)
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
    assert manage_workspaces(get)["monitorExpiresAt"] is None

    grant["confirmed_binding"] = manage_workspaces(get)["binding"]
    saved = manage_workspaces(grant, visit_open=lambda: True)
    assert saved["monitorExpiresAt"] is not None
    assert saved["notifyExpiresAt"] is None
    assert "source" not in saved and "binding" not in saved
    notices = manage_workspaces(grant | {"kind": "notify"}, visit_open=lambda: True)
    assert notices["notifyExpiresAt"] is not None
    assert manage_workspaces(get | {"user": OTHER})["monitorExpiresAt"] is None
    withdrawn = manage_workspaces(
        grant | {"allowed": False, "confirmed_binding": None}, visit_open=lambda: True
    )
    assert withdrawn["monitorExpiresAt"] is None
    assert withdrawn["notifyExpiresAt"] == notices["notifyExpiresAt"]
    source["source"] = "http://example.invalid/feed.ics"
    assert manage_workspaces(get)["configured"] is False
    manage_workspaces(
        grant | {"kind": "notify", "allowed": False, "confirmed_binding": None},
        visit_open=lambda: True,
    )
    source["source"] = str(tmp_path / "replacement.ics")
    assert manage_workspaces(get)["notifyExpiresAt"] is None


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
    get = request(action="get_calendar_consent")
    preview = manage_workspaces(get)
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
    changed = manage_workspaces(get)
    assert changed["source"] == preview["source"] and changed["binding"] != preview["binding"]
    assert changed["monitorExpiresAt"] is None
    with pytest.raises(PermissionError):
        manage_workspaces(grant, visit_open=lambda: True)


def test_resume_requires_fresh_owner_confirmation_for_the_paused_schedule(
    definitions, tmp_path, monkeypatch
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
    manage_workspaces(request(action="set_scheduled_monitoring", allowed=True))
    (preview,) = manage_workspaces(request())["monitorCandidates"]
    register = request(
        action="register_monitor",
        agent_id="fixture-agent",
        confirmed_digest=preview["digest"],
        interval_seconds=3600,
    )
    manage_workspaces(register)
    scheduler = Scheduler(jobs_file)
    (saved,) = scheduler.list_jobs()
    scheduler.update_job(saved.job_id, enabled=False)
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)
    (task,) = _handle_list(OWNER)["tasks"]
    assert task["agentMonitor"] is True and task["status"] == "paused"
    assert _handle_list(OTHER)["tasks"] == []
    (paused,) = manage_workspaces(request())["monitorCandidates"]
    assert manage_workspaces(request(OTHER))["monitorCandidates"] == []
    resume = register | {"action": "resume_monitor", "confirmed_schedule": paused["resume"]}
    with pytest.raises(PermissionError):
        manage_workspaces(resume | {"user": OTHER})
    assert manage_workspaces(resume) == {"status": "resumed"}
    (enabled,) = Scheduler(jobs_file).list_jobs()
    assert enabled.enabled and enabled.job_id == saved.job_id
    assert enabled.next_run > saved.next_run
    assert enabled.run_count == saved.run_count

    scheduler.update_job(saved.job_id, enabled=False)
    with pytest.raises(PermissionError):
        manage_workspaces(resume)
    (paused_again,) = manage_workspaces(request())["monitorCandidates"]
    fresh = resume | {"confirmed_schedule": paused_again["resume"]}
    manage_workspaces(request(action="set_scheduled_monitoring", allowed=False))
    with pytest.raises(PermissionError):
        manage_workspaces(fresh)
    manage_workspaces(request(action="set_scheduled_monitoring", allowed=True))
    scheduler.remove_job(saved.job_id)
    with pytest.raises(PermissionError):
        manage_workspaces(fresh)
    assert scheduler.list_jobs() == []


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

    def retire_visit(_owner):
        nonlocal current
        current = False
        return frozenset({"own-project"})

    def unexpected_read(**_kwargs):
        pytest.fail("Retired visit opened the private memory snapshot")

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", retire_visit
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

    def workspace_grants(_owner):
        nonlocal current
        if grant == "visit_retired":
            current = False
        return frozenset({"own-project"}) if admitted else frozenset()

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
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants", workspace_grants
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
    granted = frozenset({"own-project"})
    original_save = LongTermMemory.set_agent_note

    def revoke_and_save(**kwargs):
        nonlocal granted
        granted = frozenset()
        return original_save(**kwargs)

    monkeypatch.setattr(
        "bridge.rex_agent_workspaces_bridge.read_agent_workspace_grants",
        lambda _owner: granted,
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
