"""Exercise calendar approval, pre-dispatch retirement and journal replay."""

from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from rex.agents.run import AgentOccurrenceClaimed, AgentRunStatus, AgentRunStore, MonitorOccurrence
from rex.agents.runtime import AgentAdmissionDenied, AgentMonitorGrantDenied, AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.proactivity.unattended import (
    CalendarAgentTarget,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import ResponseMode
from rex.runtime.turn_engine import TurnEngine
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _context, _definition


@pytest.fixture
def calendar_run(tmp_path):
    store = UnattendedGrantStore(tmp_path)
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    authority = UnattendedAuthority(store, clock=lambda: now)
    definition = _definition(
        capability_bindings=(
            {"capability_id": "read_status", "effect": "allow"},
            {"capability_id": "write_status", "effect": "allow"},
        )
    )
    target = CalendarAgentTarget(
        definition.agent_id, definition.workspace_scope, definition_revision(definition)
    )
    binding = "f" * 64

    def feed(allowed=True):
        authority.set_calendar_consent(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            kind=UnattendedKind.MONITOR,
            binding_digest=binding,
            allowed=allowed,
            require_current_consent=lambda: None,
        )
        return authority.admit_calendar(OWNER, UnattendedKind.MONITOR, binding)[1]

    def save(ticket, *, run=True):
        reviewed = target if run else None
        return authority.set_calendar_agent_consent(
            owner_user_id=OWNER,
            actor_user_id=OWNER,
            definition_digest=target.definition_digest,
            monitor=ticket,
            confirmed_digest=authority.calendar_agent_review_digest(
                target.definition_digest, ticket, target=reviewed
            ),
            require_current_review=lambda: None,
            target=reviewed,
        )

    return authority, definition, feed, save


def test_calendar_approval_cannot_follow_review_only_or_replaced_feed(calendar_run):
    authority, _, feed, save = calendar_run
    ticket = feed()
    save(ticket, run=False)
    assert authority.admit_calendar_agent(feed()) is None
    approved = save(feed())
    ticket = feed()
    # No-op feed consent still advances the snapshot revision, but keeps the grant ID.
    assert authority.admit_calendar_agent(ticket) == approved
    assert not authority.check(OWNER, UnattendedKind.MONITOR, "calendar_agent").allowed
    assert authority.admit_calendar_agent(replace(ticket, owner_user_id=OTHER)) is None
    assert authority.admit_calendar_agent(replace(ticket, grant_id="forged")) is None
    feed(False)
    assert authority.admit_calendar_agent(ticket) is None
    assert authority.admit_calendar_agent(feed()) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        "replay",
        "definition",
        "journal",
        "registration",
        "dispatch",
        "pre-consent",
        "expired",
        "expires-in-journal",
        "expires-after-claim",
    ],
)
async def test_calendar_approval_rechecked_in_runtime(calendar_run, tmp_path, monkeypatch, case):
    authority, definition, feed, save = calendar_run
    approved = save(feed())
    ticket = feed()
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    stored = replace(definition, name="Replacement") if case == "definition" else definition
    definitions.save(stored, actor_user_id=OWNER)
    tools = ToolRegistry()
    effects = []
    permission_reads = []
    live_registration = True
    tools.register(
        Tool(
            "read_status",
            "Synthetic status",
            [],
            [],
            lambda **_: effects.append("read") or "ready",
        )
    )
    tools.register(
        Tool(
            "write_status",
            "Synthetic write",
            [],
            [],
            lambda **_: effects.append("write"),
            operation="mutation",
        )
    )
    dispatcher = ToolDispatcher(tools)

    def move_past_start_window():
        monkeypatch.setattr(
            authority, "_clock", lambda: ticket.admitted_at + timedelta(minutes=10, seconds=1)
        )

    class CalendarRunStore(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:
                if case == "journal":
                    db.set_trace_callback(
                        lambda statement: (
                            feed(False) if statement.startswith("INSERT INTO agent_runs") else None
                        )
                    )
                if case == "expires-in-journal":
                    db.set_trace_callback(
                        lambda statement: (
                            move_past_start_window()
                            if statement.startswith("INSERT INTO agent_runs")
                            else None
                        )
                    )
                yield db

    runs = CalendarRunStore(root=tmp_path)

    def permissions(owner):
        nonlocal live_registration
        permission_reads.append(owner)
        if case == "registration":
            live_registration = False
        return frozenset()

    async def pipeline(*_args):
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        if case == "dispatch":
            feed(False)
        if case == "expires-after-claim":
            move_past_start_window()
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success == (
            case != "dispatch"
        )
        return "ready"

    def runtime(journal):
        return AgentRuntime(
            definitions=definitions,
            runs=journal,
            engine=TurnEngine(),
            registry=tools.capability_registry,
            read_workspaces=lambda _owner: frozenset({definition.workspace_scope}),
            read_permissions=permissions,
            tools=tools,
            unattended_authority=authority,
            pipeline=pipeline,
        )

    occurrence = MonitorOccurrence(
        "calendar_agent",
        "fixture-opaque-event",
        ticket.admitted_at - (timedelta(seconds=1) if case == "pre-consent" else timedelta()),
    )

    async def invoke(journal):
        return await runtime(journal).invoke_calendar_monitor(
            replace(_context(source="assistant"), response_mode=ResponseMode.AUTOMATION),
            monitor=ticket,
            approval=approved,
            occurrence=occurrence,
            source_is_current=lambda: live_registration,
        )

    try:
        if case == "expired":
            move_past_start_window()
        if case in {"replay", "expires-after-claim"}:
            run, result = await invoke(runs)
            assert run.status is AgentRunStatus.COMPLETED and result == "ready"
            runs.close()
            if case == "replay":
                with closing(AgentRunStore(root=tmp_path)) as restarted:
                    with pytest.raises(AgentOccurrenceClaimed):
                        await invoke(restarted)
            assert effects == ["read"]
            return
        expected = {
            "definition": AgentAdmissionDenied,
            "journal": TurnCancelledError,
            "registration": TurnCancelledError,
            "dispatch": TurnCancelledError,
            "pre-consent": AgentMonitorGrantDenied,
            "expired": AgentMonitorGrantDenied,
            "expires-in-journal": TurnCancelledError,
        }
        with pytest.raises(expected[case]):
            await invoke(runs)
        assert effects == []
        if case in {"definition", "pre-consent", "expired"}:
            assert permission_reads == []
        with runs._connect(OWNER) as db:
            claimed = 1 if case == "dispatch" else 0
            assert (
                db.execute("SELECT COUNT(*) FROM agent_monitor_occurrences").fetchone()[0]
                == claimed
            )
            assert db.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == claimed
    finally:
        runs.close()
