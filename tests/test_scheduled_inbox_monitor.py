"""Exercise resident IMAP trigger admission with a synthetic mailbox source."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import Mock

import pytest

from rex import permissions
from rex.agents.run import AgentRunStore
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.email_backends.imap_smtp import ImapInboxPosition
from rex.email_service import EmailInboxPoll, EmailInboxPosition, EmailService
from rex.proactivity import inbox_monitor
from rex.proactivity.scheduled_monitor import OwnerAgentMonitors
from rex.proactivity.unattended import AgentConsentTarget, UnattendedAuthority, UnattendedGrantStore
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import INBOX_AGENT_JOB_ID, Scheduler
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _definition

MAILBOX = "a" * 64
GENERATION = "b" * 64
MESSAGE_KEYS = ("c" * 64, "d" * 64)


def _inbox_recovery_journal(change, recovery_reads, retire):
    class RestartedJournal(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:
                if change in {"expiry", "mailbox", "revocation", "recovery"}:

                    def trace(statement):
                        if "status = 'running' ORDER BY rowid" in statement:
                            recovery_reads.append(statement)
                        if statement.startswith("INSERT INTO agent_runs") or (
                            change == "recovery" and statement == "BEGIN IMMEDIATE"
                        ):
                            retire()

                    db.set_trace_callback(trace)
                yield db

    return RestartedJournal


async def _pause_during_inbox_approval(
    monkeypatch, authority, scheduler, tick, workspace_reads, email, effects
):
    read_approval = authority.inbox_agent_approval
    approval_reads = 0

    def pause_during_recheck(*args, **kwargs):
        nonlocal approval_reads
        approval = read_approval(*args, **kwargs)
        approval_reads += 1
        if approval_reads == 2:
            assert approval is not None
            scheduler.update_job(INBOX_AGENT_JOB_ID, enabled=False)
        return approval

    with monkeypatch.context() as patch:
        patch.setattr(authority, "inbox_agent_approval", pause_during_recheck)
        await tick(scheduler)
    assert approval_reads == 2
    assert workspace_reads == []
    email.poll_inbox_arrivals.assert_not_called()
    assert effects == []
    scheduler.update_job(INBOX_AGENT_JOB_ID, enabled=True)


async def _poll_after_pause(change, authority, scheduler, tick, observations):
    if change == "pause":
        authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=True)
        await tick(scheduler)
        assert observations == [None]
        authority.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=False)
    if change == "scheduler-pause":
        scheduler.update_job(INBOX_AGENT_JOB_ID, enabled=False)
        await tick(scheduler)
        assert observations == [None]
        scheduler.update_job(INBOX_AGENT_JOB_ID, enabled=True)
    await tick(scheduler)
    if change in {"pause", "scheduler-pause"}:
        assert observations == [None, None]
    else:
        assert observations[-1].mailbox.next_uid == 16


def _assert_inbox_journal(runs, claimed_effects):
    with runs._connect(OWNER) as db:
        keys = db.execute("SELECT trigger_id FROM agent_monitor_occurrences ORDER BY trigger_id")
        assert [row[0] for row in keys] == (list(MESSAGE_KEYS) if claimed_effects else [])
        assert db.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == (
            2 if claimed_effects else 0
        )
        if claimed_effects:
            assert db.execute("SELECT next_uid FROM agent_inbox_position").fetchone()[0] == 18


def _renew_inbox_workspace(monkeypatch, runtime, workspace, renewed):
    invoke = runtime.invoke_inbox_monitor

    async def renew_then_invoke(*args, **kwargs):
        if not renewed.is_set():
            for allowed in (False, True):
                permissions.set_agent_workspace_grant(
                    OWNER, workspace, actor_user_id=OWNER, allowed=allowed
                )
            renewed.set()
        return await invoke(*args, **kwargs)

    monkeypatch.setattr(runtime, "invoke_inbox_monitor", renew_then_invoke)


def _inbox_arrivals(observations, clock):
    def poll(*, user_id, account_id, expected_account_key, after, authorized):
        assert (user_id, account_id, expected_account_key) == (OWNER, "inbox", MAILBOX)
        assert authorized(user_id, account_id)
        observations.append(after)
        if after is None:
            # UID 15 and below were present at the post-approval baseline.
            return EmailInboxPoll(
                EmailInboxPosition(MAILBOX, ImapInboxPosition(GENERATION, 16), clock()), ()
            )
        return EmailInboxPoll(
            EmailInboxPosition(MAILBOX, ImapInboxPosition(GENERATION, 18), clock()),
            MESSAGE_KEYS,
            after.observed_from,
        )

    return poll


async def _check_replayed_arrivals(change, renewed, effects, runs, tick, scheduler, observations):
    if change == "workspace":
        assert renewed.is_set() and effects == []
        with runs._connect(OWNER) as db:
            assert db.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 0
            assert db.execute("SELECT next_uid FROM agent_inbox_position").fetchone()[0] == 16
        await tick(scheduler)
    assert effects == ["read"]
    await tick(scheduler)
    assert observations[-1].mailbox.next_uid == 16
    assert effects == ["read", "read"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        "replay",
        "pause",
        "scheduler-pause",
        "scheduler-pause-during-approval-read",
        "mailbox",
        "revocation",
        "expiry",
        "recovery",
        "workspace",
        "unsupported_policy",
    ],
)
async def test_resident_inbox_uses_the_post_consent_cursor_and_claims_only_live_work(
    tmp_path, monkeypatch, change
):
    now = datetime(2030, 1, 5, 12, tzinfo=UTC)
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path), clock=lambda: now)
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    agent = definitions.save(
        _definition(
            capability_bindings=(
                {"capability_id": "read_status", "effect": "allow"},
                {"capability_id": "write_status", "effect": "allow"},
            ),
            memory_policy=(
                {"read_private_workspace": "yes"} if change == "unsupported_policy" else {}
            ),
        ),
        actor_user_id=OWNER,
    )
    workspace = agent.workspace_scope
    target = AgentConsentTarget(agent.agent_id, workspace, definition_revision(agent))
    review = {
        "owner_user_id": OWNER,
        "actor_user_id": OWNER,
        "target": target,
        "mailbox_key": MAILBOX,
    }
    selected_mailbox = MAILBOX
    effects = []
    observations = []
    recovery_reads = []
    workspace_reads = []
    claimed_effects = change in {"replay", "workspace", "scheduler-pause-during-approval-read"}
    renewed = Event()
    if change == "workspace":
        monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "users.db")
        permissions.set_agent_workspace_grant(OWNER, workspace, actor_user_id=OWNER, allowed=True)
    tools = ToolRegistry()
    tools.register(Tool("read_status", "Read status", [], [], lambda **_: effects.append("read")))
    tools.register(
        Tool(
            "write_status",
            "Write status",
            [],
            [],
            lambda **_: effects.append("write"),
            operation="mutation",
        )
    )
    dispatcher = ToolDispatcher(tools)
    email = Mock(spec=EmailService)
    resolver = Mock()
    resolver.configured_user_ids.return_value = [OWNER, OTHER]
    resolver.resolve_account_id.side_effect = lambda owner: "inbox" if owner == OWNER else None
    email.inbox_arrival_account_key.side_effect = lambda **_: selected_mailbox
    monkeypatch.setattr(inbox_monitor.EmailAccountResolver, "load", lambda: resolver)
    monkeypatch.setattr(inbox_monitor, "get_email_service", lambda: email)

    email.poll_inbox_arrivals.side_effect = _inbox_arrivals(observations, lambda: now)

    def workspaces(owner):
        workspace_reads.append(owner)
        return frozenset({workspace}) if owner == OWNER else frozenset()

    async def pipeline(events, active, _authorize):
        assert events.context.user_id == OWNER
        assert active == agent
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        dispatcher.dispatch("read_status", {}, {"user_id": OWNER})
        return "private result"

    def open_scheduler(runs):
        workspace_options = {} if change == "workspace" else {"read_workspaces": workspaces}
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            registry=tools.capability_registry,
            tools=tools,
            engine=TurnEngine(),
            read_permissions=lambda _owner: frozenset(),
            unattended_authority=authority,
            pipeline=pipeline,
            **workspace_options,
        )
        if change == "workspace":
            _renew_inbox_workspace(monkeypatch, runtime, workspace, renewed)
        scheduler = Scheduler(tmp_path / "jobs.json", now_func=lambda: now)
        OwnerAgentMonitors(
            scheduler, runtime, definitions, authority, inbox_runs=runs, **workspace_options
        ).install_callback(asyncio.get_running_loop())
        assert scheduler.get_job(INBOX_AGENT_JOB_ID) is not None
        return scheduler

    async def tick(scheduler):
        nonlocal now
        now += timedelta(minutes=1)
        await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)

    def retire():
        nonlocal now, selected_mailbox
        if change == "expiry":
            now = observations[-1].observed_from + timedelta(minutes=10)
        elif change == "mailbox":
            selected_mailbox = "e" * 64
        else:
            authority.clear_inbox_agent_consent(
                owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
            )

    RestartedJournal = _inbox_recovery_journal(change, recovery_reads, retire)

    with closing(AgentRunStore(root=tmp_path)) as runs:
        scheduler = open_scheduler(runs)
        await tick(scheduler)
        assert observations == []
        authority.set_inbox_agent_consent(
            **review,
            confirmed_digest=authority.review_inbox_agent_consent(**review),
            require_current_review=lambda: None,
        )
        if change == "scheduler-pause-during-approval-read":
            await _pause_during_inbox_approval(
                monkeypatch, authority, scheduler, tick, workspace_reads, email, effects
            )
        await tick(scheduler)
        if change == "unsupported_policy":
            email.poll_inbox_arrivals.assert_not_called()
            assert observations == [] and effects == []
            return
        assert observations == [None] and effects == []

    with closing(RestartedJournal(root=tmp_path)) as runs:
        scheduler = open_scheduler(runs)
        await _poll_after_pause(change, authority, scheduler, tick, observations)
        if claimed_effects:
            await _check_replayed_arrivals(
                change, renewed, effects, runs, tick, scheduler, observations
            )
        _assert_inbox_journal(runs, claimed_effects)
    assert effects == (["read", "read"] if claimed_effects else [])
    if change == "recovery":
        assert not recovery_reads
