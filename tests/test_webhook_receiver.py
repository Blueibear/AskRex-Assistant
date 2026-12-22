"""Synthetic private webhook admission through the run journal and TurnEngine."""

import asyncio
import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock
from uuid import UUID

import pytest

from rex import permissions
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import (
    WEBHOOK_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStatus,
    AgentRunStore,
)
from rex.agents.runtime import AgentMonitorGrantDenied, AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.credential_vault import generate_credential_ref
from rex.proactivity import webhook_receiver
from rex.proactivity.unattended import (
    AgentConsentTarget,
    UnattendedAuthority,
    UnattendedGrant,
    UnattendedGrantStore,
    UnattendedKind,
    WebhookAgentRegistration,
)
from rex.proactivity.webhook_receiver import PrivateWebhookReceiver
from rex.runtime.turn import ResponseMode
from rex.runtime.turn_engine import TurnEngine
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _context, _definition
from tests.test_webhook_source import (
    EVENT,
    KEY,
    NOW,
    _authenticate,
    _credentials,
    _request,
    _sender,
)


@pytest.mark.anyio
async def test_receiver_acknowledges_committed_admission_before_turn_finishes(
    tmp_path, caplog, monkeypatch
):
    sender = _sender()
    definition = _definition(
        capability_bindings=(
            {"capability_id": "read_status", "effect": "allow"},
            {"capability_id": "write_status", "effect": "allow"},
        )
    )
    target = AgentConsentTarget(
        definition.agent_id, definition.workspace_scope, definition_revision(definition)
    )
    clock = Mock(return_value=NOW)
    grants = UnattendedGrantStore(tmp_path / "grants")
    authority = UnattendedAuthority(grants, clock=clock)
    grant = UnattendedGrant(
        grant_id="synthetic-webhook-review",
        owner_user_id=OWNER,
        kind=UnattendedKind.MONITOR,
        source=WEBHOOK_AGENT_SOURCE,
        channel=None,
        action_class=None,
        created_at=NOW - timedelta(minutes=1),
        expires_at=NOW + timedelta(minutes=30),
        binding_digest=sender.consent_binding(target),
    )
    grants.mutate(OWNER, lambda state: replace(state, grants=(grant,)))
    definitions = AgentDefinitionStore(users_data_dir=tmp_path / "definitions")
    definitions.save(definition, actor_user_id=OWNER)
    monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "permissions.db")

    def set_workspace(allowed):
        permissions.set_agent_workspace_grant(
            OWNER, target.workspace_scope, actor_user_id=OWNER, allowed=allowed
        )

    set_workspace(True)
    retire_at_commit = True

    class Journal(AgentRunStore):
        @contextmanager
        def _connect(self, owner, *, before_commit=None):
            def check():
                if retire_at_commit:
                    grants.mutate(OWNER, lambda state: replace(state, paused=True))
                before_commit()

            with super()._connect(owner, before_commit=check if before_commit else None) as conn:
                yield conn

    journal = Journal(root=tmp_path / "journal")
    read = Mock(return_value="ready")
    write = Mock()
    tools = ToolRegistry()
    tools.register(Tool("read_status", "Fixture read", [], [], read))
    tools.register(Tool("write_status", "Fixture write", [], [], write, operation="mutation"))
    dispatcher = ToolDispatcher(tools)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pipeline(events, *_args):
        assert events.context.user_id == OWNER
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        entered.set()
        await release.wait()
        return "completed"

    def build_runtime(runs):
        return AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(),
            registry=tools.capability_registry,
            read_permissions=lambda _: frozenset(),
            pipeline=pipeline,
            tools=tools,
            unattended_authority=authority,
        )

    runtime = build_runtime(journal)
    credentials_for_owner = Mock(side_effect=_credentials(sender))
    receiver = PrivateWebhookReceiver(
        runtime,
        sender,
        target,
        current_sender=lambda: sender,
        credentials_for_owner=credentials_for_owner,
        clock=clock,
    )
    request = _request(sender)
    try:
        other_owner = replace(sender, owner_user_id=OTHER)
        other_credentials = Mock()
        wrong_owner = PrivateWebhookReceiver(
            runtime,
            other_owner,
            target,
            current_sender=lambda: other_owner,
            credentials_for_owner=other_credentials,
            clock=clock,
        )
        assert await wrong_owner.receive(**request) == 403
        other_credentials.assert_not_called()
        # A legacy digest-only grant cannot authenticate a sender or claim a run.
        assert await receiver.receive(**request) == 403
        credentials_for_owner.assert_not_called()
        grant = replace(grant, webhook_registration=WebhookAgentRegistration(sender, target))
        grants.mutate(OWNER, lambda state: replace(state, grants=(grant,)))
        with pytest.raises(AgentMonitorGrantDenied, match="requires exact review"):
            await runtime.invoke_unattended_monitor(
                definition.agent_id,
                replace(_context(), response_mode=ResponseMode.AUTOMATION),
                workspace_scope=target.workspace_scope,
                source=grant.source,
                trigger_id="untrusted-replay",
                due_at=NOW,
            )
        occurrence = _authenticate(request, sender)
        resolve_credentials = credentials_for_owner.side_effect
        renewed = False

        def resolve_during_replacement(owner):
            nonlocal renewed
            result = resolve_credentials(owner)
            if not renewed:
                set_workspace(False)
                set_workspace(True)
                renewed = True
            return result

        retire_at_commit = False
        with monkeypatch.context() as replaced:
            replaced.setattr(credentials_for_owner, "side_effect", resolve_during_replacement)
            assert await receiver.receive(**request) == 403
        assert renewed
        assert journal.webhook_occurrence_time(occurrence, actor_user_id=OWNER) is None
        read.assert_not_called()

        credentials_for_owner.reset_mock()
        set_workspace(False)
        assert await receiver.receive(**request) == 403
        credentials_for_owner.assert_not_called()
        set_workspace(True)

        retire_at_commit = True
        assert await receiver.receive(**request) == 403
        assert journal.webhook_occurrence_time(occurrence, actor_user_id=OWNER) is None
        read.assert_not_called()
        retire_at_commit = False
        grants.mutate(OWNER, lambda state: replace(state, paused=False))
        late_request = _request(sender, event_id=str(UUID(int=6)))
        late_occurrence = _authenticate(late_request, sender)
        start = journal.start

        def pause_after_first_commit(*args, **kwargs):
            run = start(*args, **kwargs)
            grants.mutate(OWNER, lambda state: replace(state, paused=True))
            return run

        with monkeypatch.context() as retired:
            retired.setattr(journal, "start", pause_after_first_commit)
            assert await receiver.receive(**late_request) == 403
        assert journal.webhook_occurrence_time(late_occurrence, actor_user_id=OWNER) == NOW
        [(run, _, _, _)] = journal.recent_for_agent(
            definition.agent_id, actor_user_id=OWNER, workspace_scope=target.workspace_scope
        )
        assert run.status is AgentRunStatus.CANCELLED
        grants.mutate(OWNER, lambda state: replace(state, paused=False))
        assert await receiver.receive(**late_request) == 202
        read.assert_not_called()

        slow_request = _request(sender, event_id=str(UUID(int=7)))
        slow_occurrence = _authenticate(slow_request, sender)
        admission_clock = Mock(return_value=0)

        def finish_commit_after_deadline(*args, **kwargs):
            run = start(*args, **kwargs)
            # Synchronous storage can return after the monotonic deadline
            # without giving the event loop time to deliver its timeout.
            admission_clock.return_value = webhook_receiver._ADMISSION_SECONDS * 1_000_000_000
            return run

        with monkeypatch.context() as slow:
            slow.setattr(webhook_receiver, "monotonic_ns", admission_clock)
            slow.setattr(journal, "start", finish_commit_after_deadline)
            assert await receiver.receive(**slow_request) == 503
        assert journal.webhook_occurrence_time(slow_occurrence, actor_user_id=OWNER) == NOW
        recent = journal.recent_for_agent(
            definition.agent_id, actor_user_id=OWNER, workspace_scope=target.workspace_scope
        )
        assert [run.status for run, _, _, _ in recent] == [AgentRunStatus.CANCELLED] * 2
        assert await receiver.receive(**slow_request) == 202
        read.assert_not_called()

        admission_clock.return_value = 0
        with monkeypatch.context() as active:
            active.setattr(webhook_receiver, "monotonic_ns", admission_clock)
            assert await receiver.receive(**request) == 202
            assert journal.webhook_occurrence_time(occurrence, actor_user_id=OWNER) == NOW
            await asyncio.wait_for(entered.wait(), timeout=10)
            assert await receiver.receive(**request) == 503
            admission_clock.return_value = webhook_receiver._ADMISSION_SECONDS * 1_000_000_000
            running = receiver._active
            assert running is not None
            release.set()
            await running
        recent = journal.recent_for_agent(
            definition.agent_id, actor_user_id=OWNER, workspace_scope=target.workspace_scope
        )
        assert [run.status for run, _, _, _ in recent].count(AgentRunStatus.COMPLETED) == 1
    finally:
        release.set()
        if receiver._active is not None:
            await receiver._active
        journal.close()

    rotated = replace(sender, key_id=str(UUID(int=5)), credential_ref=generate_credential_ref())
    rotated_grant = replace(
        grant,
        binding_digest=rotated.consent_binding(target),
        webhook_registration=WebhookAgentRegistration(rotated, target),
    )
    grants.mutate(OWNER, lambda state: replace(state, grants=(rotated_grant,)))
    reopened = AgentRunStore(root=tmp_path / "journal")
    rotated_key = hashlib.sha256(b"synthetic replacement signing key").digest()
    credentials = Mock(side_effect=_credentials(rotated, secret=rotated_key))
    receiver = PrivateWebhookReceiver(
        build_runtime(reopened),
        rotated,
        target,
        current_sender=lambda: rotated,
        credentials_for_owner=credentials,
        clock=clock,
    )
    try:
        retry = _request(rotated, signing_key=rotated_key)
        assert await receiver.receive(**retry) == 202
        changed_time = _request(rotated, when=NOW + timedelta(seconds=1), signing_key=rotated_key)
        assert await receiver.receive(**changed_time) == 403
        clock.return_value = NOW + timedelta(seconds=61)
        assert await receiver.receive(**retry) == 403
        clock.return_value = NOW

        start = reopened.start

        def pause_at_duplicate_claim(*args, **kwargs):
            try:
                return start(*args, **kwargs)
            except AgentOccurrenceClaimed:
                grants.mutate(OWNER, lambda state: replace(state, paused=True))
                raise

        with monkeypatch.context() as retired:
            read_replay = Mock(wraps=reopened.webhook_occurrence_time)
            retired.setattr(reopened, "start", pause_at_duplicate_claim)
            retired.setattr(reopened, "webhook_occurrence_time", read_replay)
            assert await receiver.receive(**retry) == 403
            read_replay.assert_not_called()

        grants.mutate(OWNER, lambda state: replace(state, paused=False))
        read_occurrence = reopened.webhook_occurrence_time
        check_storage = reopened._check_storage

        def pause_during_replay_read(*args, **kwargs):
            def pause_after_path_check(*path_args, **path_kwargs):
                check_storage(*path_args, **path_kwargs)
                grants.mutate(OWNER, lambda state: replace(state, paused=True))

            with monkeypatch.context() as replay:
                connection = Mock(wraps=sqlite3.connect)
                replay.setattr(reopened, "_check_storage", pause_after_path_check)
                replay.setattr(sqlite3, "connect", connection)
                try:
                    return read_occurrence(*args, **kwargs)
                finally:
                    connection.assert_not_called()

        with monkeypatch.context() as retired:
            read_replay = Mock(side_effect=pause_during_replay_read)
            retired.setattr(reopened, "webhook_occurrence_time", read_replay)
            assert await receiver.receive(**retry) == 403
            read_replay.assert_called_once()

        credentials.reset_mock()
        assert await receiver.receive(**retry) == 403
        credentials.assert_not_called()

        grants.mutate(OWNER, lambda state: replace(state, paused=False))

        def pause_after_replay_read(*args, **kwargs):
            original_time = read_occurrence(*args, **kwargs)
            definitions.restrict_definition(
                definition,
                actor_user_id=OWNER,
                confirmed_revision=target.definition_digest,
                target_status=AgentLifecycle.PAUSED,
                authorize=lambda: True,
            )
            return original_time

        with monkeypatch.context() as retired:
            retired.setattr(reopened, "webhook_occurrence_time", pause_after_replay_read)
            assert await receiver.receive(**retry) == 403
        credentials.reset_mock()
        assert await receiver.receive(**retry) == 403
        credentials.assert_not_called()

        legacy = _definition(agent_id="legacy-webhook", retry_policy={"retry_mutations": 1})
        definitions.save(legacy, actor_user_id=OWNER)
        legacy_target = AgentConsentTarget(
            legacy.agent_id, legacy.workspace_scope, definition_revision(legacy)
        )
        legacy_grant = replace(
            rotated_grant,
            binding_digest=rotated.consent_binding(legacy_target),
            webhook_registration=WebhookAgentRegistration(rotated, legacy_target),
        )
        grants.mutate(OWNER, lambda state: replace(state, grants=(legacy_grant,)))
        legacy_receiver = PrivateWebhookReceiver(
            build_runtime(reopened),
            rotated,
            legacy_target,
            current_sender=lambda: rotated,
            credentials_for_owner=credentials,
            clock=clock,
        )
        assert await legacy_receiver.receive(**retry) == 403
        credentials.assert_not_called()
        read.assert_called_once()
        write.assert_not_called()
        for private in (sender.sender_id, sender.credential_ref, KEY.hex(), EVENT):
            assert private not in caplog.text
    finally:
        reopened.close()
