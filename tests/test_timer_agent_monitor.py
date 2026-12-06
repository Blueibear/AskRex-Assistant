"""Exercise reviewed timer occurrences through the resident scheduler and run journal."""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from rex.agents.run import (
    TIMER_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.agents.runtime import AgentMonitorGrantDenied, AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.proactivity import timer_monitor
from rex.proactivity.unattended import (
    AgentConsentTarget,
    TimerAgentTarget,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)
from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import TIMER_AGENT_JOB_ID, Scheduler
from rex.timekeeping.service import TimekeepingService
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _definition


@pytest.fixture
def timer_case(tmp_path):
    clock = Mock(return_value=datetime.now(UTC))
    timers = TimekeepingService(tmp_path / "timers.json", now_func=clock)
    timer = timers.create_timer(OWNER, 60, name="Private fixture timer")
    definition = _definition(
        capability_bindings=(
            {"capability_id": "read_status", "effect": "allow"},
            {"capability_id": "write_status", "effect": "allow"},
        ),
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    store = UnattendedGrantStore(tmp_path)
    authority = UnattendedAuthority(store, clock=clock)

    def approve(agent):
        selection = {
            "owner_user_id": OWNER,
            "actor_user_id": OWNER,
            "target": TimerAgentTarget(
                AgentConsentTarget(
                    agent.agent_id, agent.workspace_scope, definition_revision(agent)
                ),
                timer.timer_id,
                timer.deadline_at,
                timer.schedule_revision,
            ),
        }
        return authority.set_timer_agent_consent(
            **selection,
            confirmed_digest=authority.review_timer_agent_consent(**selection),
            require_current_review=lambda: None,
        )

    return clock, timers, timer, definition, definitions, authority, approve


def test_only_a_current_exact_committed_timer_can_be_projected(timer_case):
    clock, timers, timer, definition, _, authority, approve = timer_case
    with pytest.raises(ValueError):
        authority.grant(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind=UnattendedKind.MONITOR,
            source=TIMER_AGENT_SOURCE,
            lifetime=timedelta(minutes=5),
        )
    approval = approve(definition)
    assert authority.check(OWNER, UnattendedKind.MONITOR, TIMER_AGENT_SOURCE).allowed is False
    assert not timer_monitor.committed_timer_occurrence(approval, timer, clock())
    clock.return_value = timer.deadline_at
    timers.claim_due_events()
    committed = timers.get_timer(timer.timer_id, OWNER)
    occurrence = timer_monitor.committed_timer_occurrence(approval, committed, clock())
    assert occurrence == MonitorOccurrence(
        TIMER_AGENT_SOURCE,
        approval.grant.timer_agent_target.occurrence_key(OWNER),
        timer.deadline_at,
    )
    for replaced in (
        {"user_id": OTHER},
        {"fired_deadline_at": None},
        {"fired_deadline_at": timer.deadline_at - timedelta(seconds=1)},
        {"fired_at": timer.deadline_at - timedelta(seconds=1)},
        {"schedule_revision": committed.schedule_revision + 1},
    ):
        assert not timer_monitor.committed_timer_occurrence(
            approval, committed.model_copy(update=replaced), clock()
        )
    assert not timer_monitor.committed_timer_occurrence(
        approval, committed, approval.grant.expires_at
    )
    with pytest.raises(PermissionError):
        approve(definition)


def test_pause_retires_timer_permission_without_retiring_other_grants(timer_case):
    clock, timers, timer, definition, _, authority, approve = timer_case
    authority.grant(
        owner_user_id=OWNER,
        actor_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source="schedule",
        lifetime=timedelta(hours=1),
    )
    approve(definition)
    authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=True)
    clock.return_value = timer.deadline_at
    assert len(timers.claim_due_events()) == 1
    authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=False)
    assert authority.timer_agent_approval(OWNER) is None
    assert authority.check(OWNER, UnattendedKind.MONITOR, "schedule").allowed


@pytest.mark.anyio
@pytest.mark.parametrize("retire_at", [None, "service_lookup", "journal_insert"])
async def test_resident_timer_recovers_one_committed_read_only_run(
    tmp_path, monkeypatch, timer_case, retire_at
):
    clock, timers, timer, definition, definitions, authority, approve = timer_case
    approval = approve(definition)
    # A separate supported writer owns the durable transition before the resident poll starts.
    clock.return_value = timer.deadline_at
    other_writer = TimekeepingService(timers.storage_path, now_func=clock)
    assert len(other_writer.claim_due_events()) == 1
    assert timers.claim_due_events() == []

    def retire_consent():
        authority.clear_timer_agent_consent(
            owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
        )

    def get_timers():
        if retire_at == "service_lookup":
            retire_consent()
        return timers

    monkeypatch.setattr(timer_monitor, "get_timekeeping_service", get_timers)
    read = Mock(return_value="ready")
    write = Mock()
    tools = ToolRegistry()
    tools.register(Tool("read_status", "Fixture read", [], [], read))
    tools.register(Tool("write_status", "Fixture write", [], [], write, operation="mutation"))
    dispatcher = ToolDispatcher(tools)

    class Runs(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:

                def retire(statement):
                    if retire_at == "journal_insert" and statement.startswith(
                        "INSERT INTO agent_runs"
                    ):
                        retire_consent()

                db.set_trace_callback(retire)
                yield db

    async def pipeline(events, *_args):
        assert events.context.user_id == OWNER
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        return "ready"

    db_root = tmp_path / "journal"

    def read_workspaces(owner):
        return frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()

    def install():
        journal = Runs(root=db_root)
        scheduler = Scheduler(tmp_path / "jobs.json", now_func=clock)
        runtime = AgentRuntime(
            definitions=definitions,
            runs=journal,
            engine=TurnEngine(),
            registry=tools.capability_registry,
            read_workspaces=read_workspaces,
            read_permissions=lambda _: frozenset(),
            pipeline=pipeline,
            tools=tools,
            unattended_authority=authority,
        )
        timer_monitor.install_resident_timer_monitor(
            scheduler,
            asyncio.get_running_loop(),
            runtime,
            journal,
            definitions,
            authority,
            read_workspaces=read_workspaces,
            is_stopping=lambda: False,
        )
        return scheduler, journal, runtime

    scheduler, journal, runtime = install()
    occurrence = timer_monitor.committed_timer_occurrence(
        approval, timers.get_timer(timer.timer_id, OWNER), clock()
    )
    ctx = TurnContext.create(
        user_id=OWNER,
        scope="user",
        source="assistant",
        device_id=None,
        response_mode="automation",
        authorization=AuthorizationSnapshotRef("test-policy", "test-grant"),
    )
    with pytest.raises(AgentMonitorGrantDenied):
        await runtime.invoke_timer_monitor(
            ctx,
            approval=approval,
            occurrence=replace(occurrence, trigger_id="f" * 64),
            source_is_current=lambda: True,
        )
    with pytest.raises(AgentMonitorGrantDenied):
        await runtime.invoke_unattended_monitor(
            definition.agent_id,
            ctx,
            workspace_scope=definition.workspace_scope,
            source=TIMER_AGENT_SOURCE,
            trigger_id=occurrence.trigger_id,
            due_at=occurrence.due_at,
        )
    assert not scheduler.run_job(TIMER_AGENT_JOB_ID, manual=True)
    read_timer = Mock(wraps=timers.get_timer)
    monkeypatch.setattr(timers, "get_timer", read_timer)
    clock.return_value += timedelta(minutes=1)
    try:
        assert TIMER_AGENT_JOB_ID in await asyncio.to_thread(
            scheduler.run_due_jobs, owner_automation_only=True
        )
        assert journal.has_timer_occurrence(occurrence, actor_user_id=OWNER) == (retire_at is None)
        assert read.call_count == (1 if retire_at is None else 0)
        write.assert_not_called()
        if retire_at == "service_lookup":
            read_timer.assert_not_called()
        if retire_at is not None:
            return
        history = journal.recent_for_agent(
            definition.agent_id,
            actor_user_id=OWNER,
            workspace_scope=definition.workspace_scope,
            is_current_visit=lambda: True,
        )
        assert len(history) == 1 and history[0][3] == TIMER_AGENT_SOURCE
    finally:
        journal.close()

    restarted, reopened, _ = install()
    clock.return_value += timedelta(minutes=1)
    try:
        assert TIMER_AGENT_JOB_ID in await asyncio.to_thread(
            restarted.run_due_jobs, owner_automation_only=True
        )
        assert reopened.has_timer_occurrence(occurrence, actor_user_id=OWNER)
        assert read.call_count == 1
        with pytest.raises(AgentOccurrenceClaimed):
            reopened.start(
                replace(definition, workspace_scope="new-workspace"),
                ctx,
                workspace_scope="new-workspace",
                monitor_occurrence=replace(occurrence, due_at=clock()),
                check_admission=lambda: None,
            )
    finally:
        reopened.close()
