"""Exercise repository sample settlement without a resident provider or account."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from rex.agents.run import (
    REPOSITORY_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.agents.runtime import (
    AgentMonitorAdmissionCancelled,
    AgentMonitorGrantDenied,
    AgentResultWithheld,
    AgentRuntime,
)
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.github_observation import RepositoryArchiveObservation, RepositoryArchiveTarget
from rex.proactivity import repository_monitor
from rex.proactivity.unattended import (
    AgentConsentTarget,
    RepositoryAgentTarget,
    UnattendedAuthority,
    UnattendedGrantStore,
)
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
from rex.runtime.turn_engine import TurnEngine
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _definition


@pytest.fixture
def repository_agent(tmp_path):
    now = datetime.now(UTC) - timedelta(minutes=1)
    definition = _definition(
        capability_bindings=(
            {"capability_id": "read_status", "effect": "allow"},
            {"capability_id": "write_status", "effect": "allow"},
        ),
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path), clock=lambda: now)
    selection = {
        "owner_user_id": OWNER,
        "actor_user_id": OWNER,
        "target": RepositoryAgentTarget(
            AgentConsentTarget(
                definition.agent_id, definition.workspace_scope, definition_revision(definition)
            ),
            RepositoryArchiveTarget("example/source", 42, "cred_" + "a" * 32, "1"),
        ),
    }
    approval = authority.set_repository_agent_consent(
        **selection,
        confirmed_digest=authority.review_repository_agent_consent(**selection),
        require_current_review=lambda: None,
    )
    return definition, definitions, authority, approval


def test_repository_samples_baseline_and_emit_stable_opaque_occurrence(
    repository_agent, monkeypatch
):
    _, _, _, approval = repository_agent
    elapsed = Mock(return_value=100.0)
    monkeypatch.setattr(repository_monitor, "monotonic", elapsed)
    first = RepositoryArchiveObservation(False, approval.grant.created_at + timedelta(seconds=1))
    after = RepositoryArchiveObservation(True, first.sampled_at + timedelta(seconds=60))
    record = repository_monitor.record_repository_archive_sample

    baseline, occurrence = record(first, approval=approval, generation="1", previous=None)
    assert occurrence is None and baseline is not None
    elapsed.return_value += 60
    next_baseline, occurrence = record(after, approval=approval, generation="1", previous=baseline)
    assert occurrence is not None and occurrence.due_at == after.sampled_at
    assert occurrence.source == REPOSITORY_AGENT_SOURCE
    assert record(after, approval=approval, generation="1", previous=baseline)[1] == occurrence
    assert record(after, approval=approval, generation="1", previous=next_baseline) == (None, None)
    assert record(after, approval=approval, generation="2", previous=baseline)[1] is None
    assert record(after, approval=approval, generation="1", previous=None)[1] is None
    assert record(None, approval=approval, generation="1", previous=baseline) == (None, None)
    elapsed.return_value += 150
    assert record(after, approval=approval, generation="1", previous=baseline)[1] is None


def test_repository_sample_after_a_missed_poll_becomes_the_new_baseline(
    repository_agent, monkeypatch
):
    _, _, _, approval = repository_agent
    elapsed = Mock(return_value=100.0)
    monkeypatch.setattr(repository_monitor, "monotonic", elapsed)
    observed_at = approval.grant.created_at + timedelta(seconds=1)
    record = repository_monitor.record_repository_archive_sample
    before, _ = record(
        RepositoryArchiveObservation(False, observed_at),
        approval=approval,
        generation="1",
        previous=None,
    )

    # A skipped one-minute poll can leave a gap just under two minutes because read durations vary.
    elapsed.return_value += 116
    after, occurrence = record(
        RepositoryArchiveObservation(True, observed_at + timedelta(seconds=116)),
        approval=approval,
        generation="1",
        previous=before,
    )
    assert after is not None and occurrence is None

    elapsed.return_value += 60
    _, occurrence = record(
        RepositoryArchiveObservation(False, observed_at + timedelta(seconds=176)),
        approval=approval,
        generation="1",
        previous=after,
    )
    assert occurrence is not None


@pytest.mark.anyio
@pytest.mark.parametrize("retire_at", [None, "insert", "committed", "finished"])
async def test_repository_runtime_rechecks_source_through_claim_and_delivery(
    repository_agent, retire_at, tmp_path
):
    definition, definitions, authority, approval = repository_agent
    workspace = definition.workspace_scope
    source_current = Mock(return_value=True)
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

    def revoke():
        authority.clear_repository_agent_consent(
            owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
        )

    class Runs(AgentRunStore):
        def start(self, *args, **kwargs):
            run = super().start(*args, **kwargs)
            if retire_at == "committed":
                revoke()
            return run

        def finish(self, *args, **kwargs):
            run = super().finish(*args, **kwargs)
            if retire_at == "finished":
                revoke()
            return run

        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:

                def retire(statement):
                    if retire_at == "insert" and statement.startswith("INSERT INTO agent_runs"):
                        source_current.return_value = False

                db.set_trace_callback(retire)
                yield db

    async def pipeline(*_args):
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        return "ready"

    runs = Runs(root=tmp_path)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=lambda _: frozenset({workspace}),
        read_permissions=lambda _: frozenset(),
        tools=tools,
        unattended_authority=authority,
        pipeline=pipeline,
    )

    def context(actor=OWNER):
        return TurnContext.create(
            user_id=actor,
            scope="user",
            source="assistant",
            device_id=None,
            response_mode="automation",
            authorization=AuthorizationSnapshotRef("test-policy", "test-grant"),
        )

    due = datetime.now(UTC)
    occurrence = MonitorOccurrence(REPOSITORY_AGENT_SOURCE, "a" * 64, due)
    request = {"approval": approval, "occurrence": occurrence, "source_is_current": source_current}
    with pytest.raises(AgentMonitorGrantDenied):
        await runtime.invoke_repository_monitor(context(OTHER), **request)
    with pytest.raises(AgentMonitorGrantDenied):
        await runtime.invoke_repository_monitor(
            context(),
            **(request | {"occurrence": replace(occurrence, due_at=due + timedelta(minutes=1))}),
        )
    with pytest.raises(AgentMonitorGrantDenied):
        await runtime.invoke_unattended_monitor(
            definition.agent_id,
            context(),
            workspace_scope=workspace,
            source=REPOSITORY_AGENT_SOURCE,
            trigger_id=occurrence.trigger_id,
            due_at=due,
        )

    try:
        if retire_at == "insert":
            with pytest.raises(AgentMonitorAdmissionCancelled):
                await runtime.invoke_repository_monitor(context(), **request)
            assert not runs.has_monitor_occurrence(
                occurrence, actor_user_id=OWNER, workspace_scope=workspace
            )
            assert effects == []
        elif retire_at in {"committed", "finished"}:
            error = AgentResultWithheld if retire_at == "finished" else TurnCancelledError
            with pytest.raises(error, match="agent_authority_changed"):
                await runtime.invoke_repository_monitor(context(), **request)
            assert runs.has_monitor_occurrence(
                occurrence, actor_user_id=OWNER, workspace_scope=workspace
            )
            with runs._connect(OWNER) as db:
                status = db.execute("SELECT status FROM agent_runs").fetchone()[0]
            assert status == ("completed" if retire_at == "finished" else "cancelled")
            assert effects == (["read"] if retire_at == "finished" else [])
        else:
            _run, result = await runtime.invoke_repository_monitor(context(), **request)
            assert result == "ready" and effects == ["read"]
            assert runs.has_monitor_occurrence(
                occurrence, actor_user_id=OWNER, workspace_scope=workspace
            )
            assert not runs.has_monitor_occurrence(
                occurrence, actor_user_id=OWNER, workspace_scope="other"
            )
            with pytest.raises(AgentOccurrenceClaimed):
                await runtime.invoke_repository_monitor(context(), **request)
            assert effects == ["read"]
    finally:
        runs.close()
