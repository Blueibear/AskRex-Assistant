"""Verify the isolated resident Home light trigger and its durable run boundary."""

import asyncio
import hashlib
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from rex.agents.run import HOME_LIGHT_AGENT_SOURCE, AgentRunStore, MonitorOccurrence
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.ha.configured import HAConnection
from rex.permissions import Permission, grant_permission, list_home_permission_owners
from rex.proactivity import home_light_monitor as monitor
from rex.proactivity.unattended import (
    AgentConsentTarget,
    HomeLightAgentTarget,
    UnattendedAuthority,
    UnattendedGrantStore,
)
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import HOME_LIGHT_AGENT_JOB_ID, Scheduler
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _definition


@pytest.mark.anyio
@pytest.mark.parametrize("retire_in_journal", [False, True])
async def test_resident_light_baselines_and_claims_only_a_fresh_authorized_transition(
    tmp_path, monkeypatch, retire_in_journal
):
    now = datetime.now(UTC)
    scheduler_clock = Mock(return_value=now - timedelta(seconds=120))
    observation_clock = Mock(return_value=0.0)
    monkeypatch.setattr(monitor, "monotonic", observation_clock)
    definition = _definition(
        capability_bindings=(
            {"capability_id": "write_status", "effect": "allow"},
            {"capability_id": "read_status", "effect": "allow"},
        )
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path), clock=lambda: scheduler_clock())
    connection = HAConnection("https://home.example.invalid", "fixture-token", 2, True)
    selection = {
        "owner_user_id": OWNER,
        "actor_user_id": OWNER,
        "target": HomeLightAgentTarget(
            AgentConsentTarget(
                definition.agent_id, definition.workspace_scope, definition_revision(definition)
            ),
            "light.fixture",
            connection.digest(),
        ),
    }
    approval = authority.set_home_light_agent_consent(
        **selection,
        confirmed_digest=authority.review_home_light_agent_consent(**selection),
        require_current_review=lambda: None,
    )
    monkeypatch.setattr(HAConnection, "read_current", lambda: connection)
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "permissions.db")
    grant_permission(OWNER, Permission.ha_control)
    grant_permission(OWNER, Permission.admin)
    grant_permission(OTHER, Permission.ha_control)
    grant_permission("email-only", Permission.email_send)
    assert list_home_permission_owners() == (OWNER, OTHER)
    client = Mock()
    monkeypatch.setattr(HAConnection, "client", lambda _self: client)
    effects = []
    tools = ToolRegistry()
    tools.register(
        Tool("read_status", "Fixture read", [], [], lambda **_: effects.append("read") or "ready")
    )
    tools.register(
        Tool(
            "write_status",
            "Fixture write",
            [],
            [],
            lambda **_: effects.append("write"),
            operation="mutation",
        )
    )
    dispatcher = ToolDispatcher(tools)

    class Runs(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:
                if retire_in_journal:

                    def retire(statement):
                        if statement.startswith("INSERT INTO agent_runs"):
                            authority.clear_home_light_agent_consent(
                                owner_user_id=owner,
                                actor_user_id=owner,
                                require_current_review=lambda: None,
                            )

                    db.set_trace_callback(retire)
                yield db

    async def pipeline(*_args):
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        return "ready"

    def workspaces(owner):
        return frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()

    runs = Runs(root=tmp_path)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=workspaces,
        read_permissions=lambda _: frozenset({"ha_control"}),
        tools=tools,
        unattended_authority=authority,
        pipeline=pipeline,
    )
    scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=scheduler_clock)

    def install():
        monitor.install_resident_home_light_monitor(
            scheduler,
            asyncio.get_running_loop(),
            runtime,
            runs,
            definitions,
            authority,
            read_workspaces=workspaces,
            is_stopping=lambda: False,
        )

    async def poll(state, changed_at, seconds=60):
        scheduler_clock.return_value += timedelta(seconds=seconds)
        observation_clock.return_value += seconds
        client.get_state.return_value = (
            None if state is None else {"state": state, "last_changed": changed_at.isoformat()}
        )
        await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)

    def counts():
        with runs._connect(OWNER) as db:
            return (
                db.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0],
            )

    try:
        install()
        assert not scheduler.run_job(HOME_LIGHT_AGENT_JOB_ID, manual=True)
        old_change = now - timedelta(hours=1)
        await poll("off", old_change)
        assert effects == [] and counts() == (0, 0)
        first_sample_wall_time = datetime.now(UTC)
        transition = first_sample_wall_time + timedelta(milliseconds=1)
        await asyncio.sleep(0.007)
        await poll("on", transition)
        claimed = 0 if retire_in_journal else 1
        assert counts() == (claimed, claimed)
        assert effects == ([] if retire_in_journal else ["read"])
        if retire_in_journal:
            assert authority.home_light_agent_approval(OWNER) is None
            return

        assert approval == authority.home_light_agent_approval(OWNER)
        key = hashlib.sha256(
            f"{selection['target'].binding(OWNER)}:{transition.isoformat()}:on".encode("ascii")
        ).hexdigest()
        assert runs.has_monitor_occurrence(
            MonitorOccurrence(HOME_LIGHT_AGENT_SOURCE, key, transition),
            actor_user_id=OWNER,
            workspace_scope=definition.workspace_scope,
        )
        await poll("on", transition)
        await poll(None, None)
        await poll("off", datetime.now(UTC))
        await poll("on", datetime.now(UTC), seconds=240)
        install()  # Resident restart discards the old in-memory baseline.
        await poll("off", datetime.now(UTC))
        authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=True)
        authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=False)
        await poll("on", datetime.now(UTC))
        await poll("off", transition)  # A reordered old observation is not admitted.
        assert counts() == (1, 1) and effects == ["read"]
        client.get_state.assert_called_with("light.fixture")
    finally:
        runs.close()
