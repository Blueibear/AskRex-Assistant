"""Exercise private file triggers through resident scheduling and the run journal."""

import asyncio
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import PureWindowsPath
from unittest.mock import Mock

import pytest

from rex.agents.run import FILE_AGENT_SOURCE, AgentOccurrenceClaimed, AgentRunStore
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
from tests.test_agent_run import OTHER, OWNER, _definition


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


@pytest.mark.anyio
@pytest.mark.parametrize("revoke_at", [None, "journal_insert", "while_observing", "real_probe"])
async def test_resident_file_admission_rebaselines_and_checks_revocation(
    tmp_path, monkeypatch, revoke_at
):
    if os.name != "nt":
        return
    start = datetime.now(UTC) - timedelta(seconds=125)
    clock = Mock(return_value=start)
    ticks = Mock(return_value=10.0)
    monkeypatch.setattr(file_monitor, "monotonic", ticks)
    selected_root = tmp_path / "PrivateFolder"
    selected_root.mkdir()
    path = selected_root / "private.txt"
    path.write_bytes(b"synthetic private fixture")
    definition = _definition(
        capability_bindings=(
            {"capability_id": "read_status", "effect": "allow"},
            {"capability_id": "write_status", "effect": "allow"},
        ),
    )
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    target = AgentConsentTarget(
        definition.agent_id, definition.workspace_scope, definition_revision(definition)
    )

    def current():
        return True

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

    def revoke():
        authority.clear_file_agent_consent(
            owner_user_id=OWNER, actor_user_id=OWNER, require_current_review=lambda: None
        )

    samples = file_monitor.BoundedFileObserver
    native_observe = samples.observe
    metadata = FileMetadata(1, 200, 7)

    def observe(self, reviewed, *, is_current):
        nonlocal metadata
        assert reviewed == source
        assert is_current() is True
        if revoke_at == "real_probe":
            sample = native_observe(self, reviewed, is_current=is_current)
            assert sample is not None
            metadata = sample
        if revoke_at == "while_observing" and metadata.changed_at == 2:
            revoke()
        return metadata if is_current() is True else None

    monkeypatch.setattr(samples, "observe", observe)

    class Runs(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:

                def retire(statement):
                    if revoke_at == "journal_insert" and statement.startswith(
                        "INSERT INTO agent_runs"
                    ):
                        revoke()

                db.set_trace_callback(retire)
                yield db

    journal = Runs(root=tmp_path / "journal")
    read = Mock(return_value="ready")
    write = Mock()
    tools = ToolRegistry()
    tools.register(Tool("read_status", "Fixture read", [], [], read))
    tools.register(Tool("write_status", "Fixture write", [], [], write, operation="mutation"))
    dispatcher = ToolDispatcher(tools)

    def workspaces(owner):
        return frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()

    async def pipeline(events, *_args):
        assert events.context.user_id == OWNER
        assert dispatcher.dispatch("write_status", {}, {"user_id": OWNER}).status == "denied"
        assert dispatcher.dispatch("read_status", {}, {"user_id": OWNER}).success
        return "ready"

    runtime = AgentRuntime(
        definitions=definitions,
        runs=journal,
        engine=TurnEngine(),
        registry=tools.capability_registry,
        read_workspaces=workspaces,
        read_permissions=lambda _: frozenset(),
        pipeline=pipeline,
        tools=tools,
        unattended_authority=authority,
    )
    scheduler = Scheduler(tmp_path / "jobs.json", now_func=clock)

    def install():
        file_monitor.install_resident_file_monitor(
            scheduler,
            asyncio.get_running_loop(),
            runtime,
            definitions,
            authority,
            read_workspaces=workspaces,
            is_stopping=lambda: False,
        )

    async def poll():
        clock.return_value += timedelta(seconds=60)
        ticks.return_value += 60
        assert FILE_AGENT_JOB_ID in await asyncio.to_thread(
            scheduler.run_due_jobs, owner_automation_only=True
        )

    install()
    assert scheduler.get_job(FILE_AGENT_JOB_ID) is not None
    await poll()
    read.assert_not_called()
    metadata = FileMetadata(2, 200, 7)
    path.write_bytes(b"different private fixture")
    await poll()
    write.assert_not_called()
    history = journal.recent_for_agent(
        definition.agent_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
    )
    if revoke_at in {"journal_insert", "while_observing"}:
        read.assert_not_called()
        assert history == ()
        assert authority.file_agent_approval(OWNER, is_current=current) is None
        return

    read.assert_called_once()
    assert len(history) == 1 and history[0][3] == FILE_AGENT_SOURCE

    def context(owner):
        return TurnContext.create(
            user_id=owner,
            scope="user",
            source="assistant",
            device_id=None,
            response_mode="automation",
            authorization=AuthorizationSnapshotRef("test-policy", "test-grant"),
        )

    observation = FileObservation(
        approval.grant.grant_id,
        approval.revision,
        "fixture-generation",
        clock() + timedelta(seconds=1),
        ticks(),
        metadata,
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
    install()
    metadata = FileMetadata(3, 200, 7)
    path.write_bytes(b"third synthetic fixture")
    await poll()
    read.assert_called_once()
