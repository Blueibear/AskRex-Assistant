"""Exercise reviewed timer occurrences through the resident scheduler and run journal."""

import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from rex import permissions
from rex.agents.run import (
    TIMER_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStatus,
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
from tests.test_agent_run import OTHER, OWNER, _context, _definition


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


def _prepare_committed_timer(timer_case, retire_at, monkeypatch):
    clock, timers, timer, definition, definitions, authority, approve = timer_case
    if retire_at == "unsupported_policy":
        definition = replace(definition, resource_policy={"max_tool_calls": True})
        definitions.save(definition, actor_user_id=OWNER)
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

    def replace_definition():
        changed = replace(definition, name="New timer agent definition")
        assert definition_revision(changed) != definition_revision(definition)
        definitions.save(changed, actor_user_id=OWNER)

    def get_timers():
        if retire_at == "service_lookup":
            retire_consent()
        if retire_at == "definition_service_lookup":
            replace_definition()
        return timers

    monkeypatch.setattr(timer_monitor, "get_timekeeping_service", get_timers)
    return definition, approval, retire_consent, replace_definition


def _timer_journal(retire_at, retire_consent, recovery_reads):
    retire_on_claim_lookup = retire_at == "claim_lookup"

    class Runs(AgentRunStore):
        claim_reads = 0

        def has_timer_occurrence(self, occurrence, **kwargs):
            nonlocal retire_on_claim_lookup
            if retire_on_claim_lookup:
                retire_on_claim_lookup = False
                retire_consent()
            return super().has_timer_occurrence(occurrence, **kwargs)

        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:

                def retire(statement):
                    if retire_at == "recovery_lock" and statement == "BEGIN IMMEDIATE":
                        retire_consent()
                    if "SELECT run_id, holder_id FROM agent_runs" in statement:
                        recovery_reads.append(statement)
                    if statement.startswith("SELECT 1 FROM agent_monitor_occurrences"):
                        self.claim_reads += 1
                    if retire_at == "journal_insert" and statement.startswith(
                        "INSERT INTO agent_runs"
                    ):
                        retire_consent()

                db.set_trace_callback(retire)
                yield db

    return Runs


def _timer_tools(retire_at, contexts):
    read = Mock(return_value="ready")
    write = Mock()
    tools = ToolRegistry()
    tools.register(Tool("read_status", "Fixture read", [], [], read))
    tools.register(Tool("write_status", "Fixture write", [], [], write, operation="mutation"))
    dispatcher = ToolDispatcher(tools)

    async def pipeline(events, *_args):
        contexts.append(events.context)
        assert events.context.user_id == OWNER
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        if retire_at == "worker_timeout":
            raise TimeoutError("synthetic worker timeout")
        return "ready"

    return read, write, tools, pipeline


def _observe_timer_read(monkeypatch, timers, retire_at, replace_definition):
    get_timer = timers.get_timer

    def read_then_replace(*args, **kwargs):
        record = get_timer(*args, **kwargs)
        if retire_at == "definition_after_read":
            replace_definition()
        return record

    read_timer = Mock(wraps=read_then_replace)
    monkeypatch.setattr(timers, "get_timer", read_timer)
    return read_timer


def _check_timer_history(retire_at, contexts, journal, definition, claimed):
    if retire_at == "worker_timeout":
        assert contexts[0].cancellation.reason is None
        with journal._connect(OWNER) as db:
            assert db.execute("SELECT status FROM agent_runs").fetchone()[0] == "failed"
    history = journal.recent_for_agent(
        definition.agent_id,
        actor_user_id=OWNER,
        workspace_scope=definition.workspace_scope,
        is_current_visit=lambda: True,
    )
    assert len(history) == int(claimed)
    if claimed:
        assert history[0][3] == TIMER_AGENT_SOURCE


async def _check_timer_restart(install, clock, occurrence, read, retire_at, definition, ctx):
    restarted, reopened, _ = install()
    clock.return_value += timedelta(minutes=1)
    try:
        assert TIMER_AGENT_JOB_ID in await asyncio.to_thread(
            restarted.run_due_jobs, owner_automation_only=True
        )
        assert reopened.has_timer_occurrence(occurrence, actor_user_id=OWNER)
        assert read.call_count == 1
        if retire_at == "workspace_handoff":
            clock.return_value += timedelta(minutes=1)
            await asyncio.to_thread(restarted.run_due_jobs, owner_automation_only=True)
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


def _check_timer_admission(retire_at, settled, journal, recovery_reads, workspace_read, read_timer):
    assert (TIMER_AGENT_JOB_ID in settled) == (retire_at != "registration_during_consent")
    if retire_at in {"claim_lookup", "definition_after_read"}:
        assert not journal.claim_reads
    if retire_at == "recovery_lock":
        assert not recovery_reads
    if retire_at == "registration_during_consent":
        workspace_read.assert_not_called()
        read_timer.assert_not_called()


def _pause_timer_after_consent(monkeypatch, authority, approval, scheduler):
    read_approval = authority.timer_agent_approval

    def pause_after_consent(owner):
        saved = read_approval(owner)
        assert saved == approval
        scheduler.update_job(TIMER_AGENT_JOB_ID, enabled=False)
        return saved

    monkeypatch.setattr(authority, "timer_agent_approval", pause_after_consent)


def _timer_workspace(tmp_path, monkeypatch, definition, retire_at):
    def set_workspace(allowed):
        permissions.set_agent_workspace_grant(
            OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=allowed
        )

    if retire_at == "workspace_handoff":
        monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "users.db")
        set_workspace(True)
    return set_workspace


@pytest.mark.anyio
@pytest.mark.parametrize(
    "retire_at",
    [
        None,
        "service_lookup",
        "definition_service_lookup",
        "definition_after_read",
        "claim_lookup",
        "recovery_lock",
        "workspace_handoff",
        "registration_during_consent",
        "journal_insert",
        "worker_timeout",
        "unsupported_policy",
    ],
)
async def test_resident_timer_recovers_one_committed_read_only_run(
    tmp_path, monkeypatch, timer_case, retire_at
):
    clock, timers, timer, _, definitions, authority, _ = timer_case
    definition, approval, retire_consent, replace_definition = _prepare_committed_timer(
        timer_case, retire_at, monkeypatch
    )
    recovery_reads = []
    Runs = _timer_journal(retire_at, retire_consent, recovery_reads)
    contexts = []
    read, write, tools, pipeline = _timer_tools(retire_at, contexts)
    workspace_renewed = False
    set_workspace = _timer_workspace(tmp_path, monkeypatch, definition, retire_at)
    db_root = tmp_path / "journal"

    def read_workspaces(owner):
        return frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()

    def read_workspace_revision(owner, scope):
        if retire_at == "workspace_handoff":
            return permissions.read_agent_workspace_grant_revision(owner, scope)
        return "membership" if scope in read_workspaces(owner) else None

    def install():
        journal = Runs(root=db_root)
        scheduler = Scheduler(tmp_path / "jobs.json", now_func=clock)
        workspace_options = (
            {} if retire_at == "workspace_handoff" else {"read_workspaces": read_workspaces}
        )
        runtime = AgentRuntime(
            definitions=definitions,
            runs=journal,
            engine=TurnEngine(),
            registry=tools.capability_registry,
            read_permissions=lambda _: frozenset(),
            pipeline=pipeline,
            tools=tools,
            unattended_authority=authority,
            **workspace_options,
        )
        if retire_at == "workspace_handoff":
            reconcile = runtime.reconcile_interrupted

            def renew_after_recovery(*args, **kwargs):
                nonlocal workspace_renewed
                reconcile(*args, **kwargs)
                if not workspace_renewed:
                    set_workspace(False)
                    set_workspace(True)
                    workspace_renewed = True

            monkeypatch.setattr(runtime, "reconcile_interrupted", renew_after_recovery)
        timer_monitor.install_resident_timer_monitor(
            scheduler,
            asyncio.get_running_loop(),
            runtime,
            journal,
            definitions,
            authority,
            read_workspace_revision=read_workspace_revision,
            is_stopping=lambda: False,
        )
        return scheduler, journal, runtime

    scheduler, journal, runtime = install()
    if retire_at in {"claim_lookup", "recovery_lock", "definition_after_read"}:
        # Exercise the existing journal rather than the missing-file fast path.
        with journal._connect(OWNER):
            pass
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
    read_timer = _observe_timer_read(monkeypatch, timers, retire_at, replace_definition)
    workspace_read = None
    if retire_at == "registration_during_consent":
        workspace_read = Mock(wraps=read_workspaces)
        _pause_timer_after_consent(monkeypatch, authority, approval, scheduler)
        read_workspaces = workspace_read
    clock.return_value += timedelta(minutes=1)
    try:
        settled = await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)
        _check_timer_admission(
            retire_at, settled, journal, recovery_reads, workspace_read, read_timer
        )
        claimed = retire_at in {None, "worker_timeout"}
        assert journal.has_timer_occurrence(occurrence, actor_user_id=OWNER) == claimed
        assert read.call_count == int(claimed)
        write.assert_not_called()
        if retire_at in {"service_lookup", "definition_service_lookup", "unsupported_policy"}:
            read_timer.assert_not_called()
        elif retire_at == "definition_after_read":
            read_timer.assert_called_once()
        if retire_at == "workspace_handoff":
            assert workspace_renewed
            read_timer.assert_called_once()
        elif not claimed:
            return
        _check_timer_history(retire_at, contexts, journal, definition, claimed)
    finally:
        journal.close()

    await _check_timer_restart(install, clock, occurrence, read, retire_at, definition, ctx)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "state",
    ["gone", "live", "owner_revoked", "other_workspace", "revoked_during_probe", "stopping"],
)
async def test_claimed_timer_only_recovers_an_authorized_orphan(
    tmp_path, monkeypatch, timer_case, state
):
    clock, timers, timer, definition, definitions, authority, approve = timer_case
    approval = approve(definition)
    clock.return_value = timer.deadline_at
    assert len(timers.claim_due_events()) == 1
    monkeypatch.setattr(timer_monitor, "get_timekeeping_service", lambda: timers)
    occurrence = timer_monitor.committed_timer_occurrence(
        approval, timers.get_timer(timer.timer_id, OWNER), clock()
    )
    assert occurrence is not None
    scope = definition.workspace_scope
    other = "other-workspace"
    workspaces = {scope, other}
    stopping = False

    def read_workspaces(owner):
        return frozenset(workspaces) if owner == OWNER else frozenset()

    def read_workspace_revision(owner, workspace):
        return "membership" if workspace in read_workspaces(owner) else None

    def require_approval():
        assert authority.timer_agent_approval(OWNER) == approval
        assert scope in read_workspaces(OWNER)

    root = tmp_path / "journal"
    with closing(AgentRunStore(root=root)) as holder, closing(AgentRunStore(root=root)) as runs:
        # Model the crash window after the real durable claim, before settlement.
        claimed = holder.start(
            definition,
            TurnContext.create(
                user_id=OWNER,
                scope="user",
                source="assistant",
                device_id=None,
                response_mode="automation",
                authorization=AuthorizationSnapshotRef("test-policy", "test-grant"),
            ),
            workspace_scope=scope,
            monitor_occurrence=occurrence,
            check_admission=require_approval,
        )
        unrelated = holder.start(
            replace(definition, workspace_scope=other), _context(), workspace_scope=other
        )
        foreign = holder.start(
            replace(definition, owner_user_id=OTHER), _context(OTHER), workspace_scope=scope
        )
        if state != "live":
            holder.close()
        if state == "owner_revoked":
            authority.clear_timer_agent_consent(
                owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
            )
        if state == "other_workspace":
            workspaces.remove(scope)

        probe = runs._holder_is_gone

        def check_holder(owner, holder_id):
            nonlocal stopping
            gone = probe(owner, holder_id)
            if state == "revoked_during_probe":
                workspaces.discard(scope)
            if state == "stopping":
                stopping = True
            return gone

        checked = Mock(side_effect=check_holder)
        monkeypatch.setattr(runs, "_holder_is_gone", checked)
        pipeline = AsyncMock()
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=ToolRegistry().capability_registry,
            read_workspaces=read_workspaces,
            read_permissions=lambda _: frozenset(),
            pipeline=pipeline,
            unattended_authority=authority,
        )
        invoke = AsyncMock(wraps=runtime.invoke_timer_monitor)
        monkeypatch.setattr(runtime, "invoke_timer_monitor", invoke)
        scheduler = Scheduler(tmp_path / "jobs.json", now_func=clock)
        timer_monitor.install_resident_timer_monitor(
            scheduler,
            asyncio.get_running_loop(),
            runtime,
            runs,
            definitions,
            authority,
            read_workspace_revision=read_workspace_revision,
            is_stopping=lambda: stopping,
        )
        for _ in range(2):
            clock.return_value += timedelta(minutes=1)
            settled = await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)
            assert (TIMER_AGENT_JOB_ID in settled) == (state != "stopping")
            assert runs.has_timer_occurrence(occurrence, actor_user_id=OWNER)
            for row in (claimed, unrelated, foreign):
                latest = runs.get(
                    row.run_id,
                    actor_user_id=row.owner_user_id,
                    workspace_scope=row.workspace_scope,
                )
                if row == claimed and state == "gone":
                    assert latest == replace(row, status=AgentRunStatus.INTERRUPTED)
                else:
                    assert latest == row
            invoke.assert_not_called()
            pipeline.assert_not_called()
        if state in {"owner_revoked", "other_workspace"}:
            checked.assert_not_called()
        else:
            assert checked.call_count == (2 if state == "live" else 1)
            checked.assert_called_with(OWNER, holder.holder_id)
