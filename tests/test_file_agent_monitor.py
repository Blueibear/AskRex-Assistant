"""Exercise private file triggers through resident scheduling and the run journal."""

import asyncio
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import PureWindowsPath
from unittest.mock import Mock

import pytest

from rex import permissions
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import FILE_AGENT_SOURCE, AgentOccurrenceClaimed, AgentRunStatus, AgentRunStore
from rex.agents.runtime import AgentMonitorGrantDenied, AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.proactivity import file_monitor
from rex.proactivity.file_observation import FileObservation
from rex.proactivity.file_source import FileMetadata, FileSourceReview, WorkspaceDirectoryReview
from rex.proactivity.unattended import AgentConsentTarget, UnattendedAuthority, UnattendedGrantStore
from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import FILE_AGENT_JOB_ID, Scheduler
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import OTHER, OWNER, _context, _definition


def test_file_baseline_requires_continuous_time_and_the_same_approval():
    start = datetime.now(UTC)
    baseline = FileObservation("grant", 1, "generation", start, 10, FileMetadata(1, 2, 10))
    change = replace(
        baseline,
        captured_at=start + timedelta(seconds=60),
        captured_monotonic=70,
        metadata=FileMetadata(2, 4, 10),
    )
    assert change.records_change_from(baseline)
    for reset in (
        {"grant_id": "new"},
        {"revision": 2},
        {"generation": "new"},
        {"captured_monotonic": 101},
        {"captured_monotonic": 9},
        {"captured_at": start + timedelta(seconds=91)},
        {"captured_at": start},
        {"metadata": FileMetadata(1, 5, 11)},
    ):
        assert not replace(change, **reset).records_change_from(baseline)


def _install_file_observer(monkeypatch, revoke_at, source, revoke):
    samples = file_monitor.BoundedFileObserver
    native_observe = samples.observe
    observations = Mock(return_value=FileMetadata(1, 200, 7))

    def observe(self, reviewed, *, is_current):
        metadata = observations()
        assert reviewed == source
        assert is_current() is True
        if revoke_at == "real_probe":
            sample = native_observe(self, reviewed, is_current=is_current)
            assert sample is not None
            observations.return_value = metadata = sample
        if revoke_at == "while_observing" and metadata.changed_at == 2:
            revoke()
        return metadata if is_current() is True else None

    monkeypatch.setattr(samples, "observe", observe)
    return observations


def _file_journal(tmp_path, monkeypatch, revoke_at, definition, definitions, target, revoke):
    recovery_readbacks = []
    pause_at_recovery = revoke_at == "recovery_definition"

    def set_workspace(allowed):
        permissions.set_agent_workspace_grant(
            OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=allowed
        )

    if revoke_at == "workspace_handoff":
        monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "permissions.db")
        set_workspace(True)

    class Runs(AgentRunStore):
        renewed = False

        def reconcile_interrupted(self, **kwargs):
            result = super().reconcile_interrupted(**kwargs)
            if revoke_at == "workspace_handoff" and not self.renewed:
                set_workspace(False)
                set_workspace(True)
                self.renewed = True
            return result

        def start(self, definition, context, **kwargs):
            nonlocal cancel_admission
            if cancel_admission:
                cancel_admission = False
                reason = (
                    "agent_deadline_exceeded"
                    if revoke_at == "admission_deadline"
                    else "explicit_cancel"
                )
                context.cancellation.cancel(reason)
            return super().start(definition, context, **kwargs)

        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:

                def retire(statement):
                    nonlocal pause_at_recovery
                    if statement.startswith("SELECT * FROM agent_runs WHERE run_id ="):
                        recovery_readbacks.append(statement)
                        if revoke_at == "recovery_readback":
                            revoke()
                        if pause_at_recovery:
                            pause_at_recovery = False
                            definitions.restrict_definition(
                                definition,
                                actor_user_id=OWNER,
                                confirmed_revision=target.definition_digest,
                                target_status=AgentLifecycle.PAUSED,
                                authorize=lambda: True,
                            )
                    if revoke_at == "recovery_write" and statement.startswith(
                        "UPDATE agent_runs SET status"
                    ):
                        revoke()
                    if revoke_at == "journal_insert" and statement.startswith(
                        "INSERT INTO agent_runs"
                    ):
                        revoke()

                db.set_trace_callback(retire)
                yield db

    cancel_admission = revoke_at in {"admission_deadline", "explicit_cancel"}
    journal = Runs(root=tmp_path / "journal")
    orphan = None
    if revoke_at in {"recovery_write", "recovery_readback", "recovery_definition"}:
        crashed = AgentRunStore(root=tmp_path / "journal")
        orphan = crashed.start(definition, _context(), workspace_scope=definition.workspace_scope)
        crashed.close()
    return journal, recovery_readbacks, orphan


def _file_runtime(
    revoke_at, definition, definitions, journal, authority, workspace_reads, contexts
):
    read = Mock(return_value="ready")
    write = Mock()
    tools = ToolRegistry()
    tools.register(Tool("read_status", "Fixture read", [], [], read))
    tools.register(Tool("write_status", "Fixture write", [], [], write, operation="mutation"))
    dispatcher = ToolDispatcher(tools)

    def workspaces(owner):
        return frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()

    def read_workspace_revision(owner, scope):
        workspace_reads()
        if revoke_at == "workspace_handoff":
            return permissions.read_agent_workspace_grant_revision(owner, scope)
        return "membership" if scope in workspaces(owner) else None

    async def pipeline(events, *_args):
        contexts.append(events.context)
        assert events.context.user_id == OWNER
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        if revoke_at == "worker_timeout":
            raise TimeoutError("synthetic worker timeout")
        return "ready"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=journal,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        **({} if revoke_at == "workspace_handoff" else {"read_workspaces": workspaces}),
        read_permissions=lambda _: frozenset(),
        pipeline=pipeline,
        tools=tools,
        unattended_authority=authority,
    )
    return runtime, read, write, read_workspace_revision


async def _pause_after_file_consent(
    monkeypatch, authority, scheduler, poll, workspace_reads, observations
):
    check_approval = authority.file_agent_approval_is_current

    def pause_after_consent(owner, admitted):
        allowed = check_approval(owner, admitted)
        assert allowed
        scheduler.update_job(FILE_AGENT_JOB_ID, enabled=False)
        return allowed

    with monkeypatch.context() as retiring:
        retiring.setattr(authority, "file_agent_approval_is_current", pause_after_consent)
        await poll(completes=False)
    workspace_reads.assert_not_called()
    observations.assert_not_called()
    scheduler.update_job(FILE_AGENT_JOB_ID, enabled=True)


def _check_file_recovery(
    recovery_readbacks, revoke_at, authority, current, journal, definition, orphan
):
    assert len(recovery_readbacks) == (0 if revoke_at == "recovery_write" else 1)
    assert (authority.file_agent_approval(OWNER, is_current=current) is not None) == (
        revoke_at == "recovery_definition"
    )
    assert (
        journal.get(
            orphan.run_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
        ).status
        is AgentRunStatus.RUNNING
    )
    assert journal.reconcile_interrupted(actor_user_id=OWNER)[0].run_id == orphan.run_id


async def _check_file_cancellation(read, history, poll, revoke_at, journal, definition):
    read.assert_not_called()
    assert history == ()
    await poll()
    if revoke_at == "explicit_cancel":
        read.assert_not_called()
        assert not journal.recent_for_agent(
            definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
        )
        return
    read.assert_called_once()
    history = journal.recent_for_agent(
        definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
    )
    assert len(history) == 1 and history[0][3] == FILE_AGENT_SOURCE
    await poll()
    read.assert_called_once()


async def _check_file_claim(runtime, definition, target, current, approval, observation):
    def context(owner):
        return TurnContext.create(
            user_id=owner,
            scope="user",
            source="assistant",
            device_id=None,
            response_mode="automation",
            authorization=AuthorizationSnapshotRef("test-policy", "test-grant"),
        )

    with pytest.raises(AgentMonitorGrantDenied):
        await runtime.invoke_unattended_monitor(
            definition.agent_id,
            context(OWNER),
            workspace_scope=target.workspace_scope,
            source=FILE_AGENT_SOURCE,
            trigger_id="a" * 64,
            due_at=observation.captured_at,
        )
    with pytest.raises(AgentMonitorGrantDenied):
        await runtime.invoke_file_monitor(
            context(OTHER),
            approval=approval,
            observation=observation,
            source_is_current=current,
        )
    with pytest.raises(AgentOccurrenceClaimed):
        await runtime.invoke_file_monitor(
            context(OWNER),
            approval=approval,
            observation=observation,
            source_is_current=current,
        )


def _approve_private_file(tmp_path, selected_root, target, current, clock):
    folder = WorkspaceDirectoryReview.prepare(
        OWNER, target, PureWindowsPath(selected_root), is_current=current
    )
    assert folder is not None
    source = FileSourceReview.prepare(
        OWNER, target, folder, PureWindowsPath("private.txt"), is_current=current
    )
    assert source is not None
    authority = UnattendedAuthority(UnattendedGrantStore(tmp_path), clock=clock)
    selection = {
        "owner_user_id": OWNER,
        "actor_user_id": OWNER,
        "source": source,
        "is_current": current,
    }
    authority.set_file_agent_consent(
        **selection, confirmed_review=authority.review_file_agent_consent(**selection)
    )
    approval = authority.file_agent_approval(OWNER, is_current=current)
    assert approval is not None
    return source, authority, approval


async def _check_file_worker_failure(contexts, journal, poll, read):
    assert contexts[0].cancellation.reason is None
    with journal._connect(OWNER) as db:
        assert db.execute("SELECT status FROM agent_runs").fetchone()[0] == "failed"
    await poll()
    read.assert_called_once()


async def _check_file_workspace_handoff(journal, read, definition, poll):
    assert journal.renewed
    read.assert_not_called()
    assert not journal.recent_for_agent(
        definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
    )
    await poll()
    await poll()


def _save_file_agent(tmp_path, revoke_at):
    definition = _definition(
        capability_bindings=(
            {"capability_id": "read_status", "effect": "allow"},
            {"capability_id": "write_status", "effect": "allow"},
        ),
    )
    if revoke_at == "unsupported_policy":
        definition = replace(definition, approval_policy={"require_review": True})
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    target = AgentConsentTarget(
        definition.agent_id, definition.workspace_scope, definition_revision(definition)
    )
    return definition, definitions, target


@pytest.mark.anyio
@pytest.mark.parametrize(
    "revoke_at",
    [
        None,
        "journal_insert",
        "recovery_write",
        "recovery_readback",
        "recovery_definition",
        "workspace_handoff",
        "registration_during_consent",
        "while_observing",
        "real_probe",
        "admission_deadline",
        "explicit_cancel",
        "worker_timeout",
        "unsupported_policy",
    ],
)
async def test_resident_file_admission_rebaselines_and_checks_revocation(
    tmp_path, monkeypatch, revoke_at
):
    if os.name != "nt":
        return
    start = datetime.now(UTC) - timedelta(seconds=125)
    if revoke_at == "registration_during_consent":
        start -= timedelta(seconds=60)
    clock = Mock(return_value=start)
    ticks = Mock(return_value=10.0)
    monkeypatch.setattr(file_monitor, "monotonic", ticks)
    selected_root = tmp_path / "PrivateFolder"
    selected_root.mkdir()
    path = selected_root / "private.txt"
    path.write_bytes(b"synthetic private fixture")
    definition, definitions, target = _save_file_agent(tmp_path, revoke_at)

    def current():
        return True

    source, authority, approval = _approve_private_file(
        tmp_path, selected_root, target, current, clock
    )

    def revoke():
        authority.clear_file_agent_consent(
            owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
        )

    observations = _install_file_observer(monkeypatch, revoke_at, source, revoke)
    journal, recovery_readbacks, orphan = _file_journal(
        tmp_path, monkeypatch, revoke_at, definition, definitions, target, revoke
    )
    contexts = []
    workspace_reads = Mock()
    runtime, read, write, read_workspace_revision = _file_runtime(
        revoke_at, definition, definitions, journal, authority, workspace_reads, contexts
    )
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=clock)

    def install():
        file_monitor.install_resident_file_monitor(
            scheduler,
            asyncio.get_running_loop(),
            runtime,
            definitions,
            authority,
            read_workspace_revision=read_workspace_revision,
            is_stopping=lambda: False,
        )

    async def poll(*, completes=True):
        clock.return_value += timedelta(seconds=60)
        ticks.return_value += 60
        settled = await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)
        assert (FILE_AGENT_JOB_ID in settled) == completes

    install()
    assert scheduler.get_job(FILE_AGENT_JOB_ID) is not None
    if revoke_at == "registration_during_consent":
        await _pause_after_file_consent(
            monkeypatch, authority, scheduler, poll, workspace_reads, observations
        )
    await poll()
    read.assert_not_called()
    observations.return_value = FileMetadata(2, 200, 7)
    path.write_bytes(b"different private fixture")
    await poll()
    write.assert_not_called()
    if revoke_at == "unsupported_policy":
        observations.assert_not_called()
        read.assert_not_called()
        return
    if revoke_at == "workspace_handoff":
        await _check_file_workspace_handoff(journal, read, definition, poll)
    if revoke_at in {"recovery_write", "recovery_readback", "recovery_definition"}:
        read.assert_not_called()
        _check_file_recovery(
            recovery_readbacks, revoke_at, authority, current, journal, definition, orphan
        )
        return
    history = journal.recent_for_agent(
        definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
    )
    if revoke_at in {"journal_insert", "while_observing"}:
        read.assert_not_called()
        assert history == ()
        assert authority.file_agent_approval(OWNER, is_current=current) is None
        return

    if revoke_at in {"admission_deadline", "explicit_cancel"}:
        await _check_file_cancellation(read, history, poll, revoke_at, journal, definition)
        return

    read.assert_called_once()
    assert len(history) == 1 and history[0][3] == FILE_AGENT_SOURCE
    if revoke_at == "workspace_handoff":
        return
    if revoke_at == "worker_timeout":
        await _check_file_worker_failure(contexts, journal, poll, read)
        return

    observation = FileObservation(
        approval.grant.grant_id,
        approval.revision,
        "fixture-generation",
        clock() + timedelta(seconds=1),
        ticks(),
        observations.return_value,
    )
    await _check_file_claim(runtime, definition, target, current, approval, observation)
    install()
    observations.return_value = FileMetadata(3, 200, 7)
    path.write_bytes(b"third synthetic fixture")
    await poll()
    read.assert_called_once()
