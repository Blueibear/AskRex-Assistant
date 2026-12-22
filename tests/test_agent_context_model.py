"""Synthetic checks of request-local agent context, model and cancellation."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from rex import file_transactions
from rex.actions.lifecycle import lifecycle_from_legacy_status
from rex.agents.invocation import current_agent_invocation
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import ProviderRouteSelection
from rex.agents.run import AgentRunStatus, AgentRunStore
from rex.agents.runtime import AgentAdmissionDenied, AgentResultWithheld, AgentRuntime
from rex.agents.store import AgentDefinitionStore, activation_review_digest, definition_revision
from rex.assistant import Assistant
from rex.capabilities.registry import (
    Capability,
    CapabilityRegistry,
    procedure_dependency_fingerprint,
)
from rex.context.budget import ModelContextBudget
from rex.context.builder import ContextBuilder
from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE
from rex.llm_client import (
    GenerationConfig,
    LanguageModel,
    TransformersStrategy,
    _TransformersRuntime,
)
from rex.memory import AgentNoteReadbackDenied, LongTermMemory, MemoryEntry
from rex.permissions import (
    grant_permission,
    read_agent_workspace_grant_revision,
    revoke_permission,
    set_agent_workspace_grant,
)
from rex.procedural_memory import ProceduralMemory, ProcedureDefinition, ProcedureScope
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.events import TurnEventStream
from rex.runtime.turn_engine import TurnEngine
from rex.runtime.warm import WarmComponentSpec, WarmRuntimeManager
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import get_default_registry
from tests.procedure_fixtures import seed_verified_procedure
from tests.test_agent_run import OTHER, OWNER, _context, _definition


def _runtime(tmp_path, definition, pipeline):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    runs = AgentRunStore(root=tmp_path)
    runtime = AgentRuntime(
        definitions=definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=CapabilityRegistry(),
        read_workspaces=lambda owner: (
            frozenset({definition.workspace_scope}) if owner == OWNER else frozenset()
        ),
        read_permissions=lambda _owner: frozenset(),
        pipeline=pipeline,
    )
    return runtime, definitions, runs


async def test_agent_context_omits_private_inputs_and_denies_foreign_owner(tmp_path, monkeypatch):
    def private_read(*_args, **_kwargs):
        pytest.fail("private assistant context accessed")

    definition = _definition()
    builder = ContextBuilder(
        SimpleNamespace(default_location="synthetic private location"),
        [],
        OWNER,
        history_provider=private_read,
    )
    for method in ("_resolve_private_artifacts", "_format_active_context", "_followups_text"):
        monkeypatch.setattr(builder, method, private_read)
    budget = ModelContextBudget("transformers", "synthetic", 512, 32, 4, 32, "test")

    async def pipeline(_events, _definition, _authorize):
        with pytest.raises(PermissionError):
            builder.build("status?", active_user_id=OTHER, model_budget=budget)
        return builder.build("status?", active_user_id=OWNER, model_budget=budget)

    runtime, _, _ = _runtime(tmp_path, definition, pipeline)
    run, context = await runtime.invoke(
        definition.agent_id, _context(), workspace_scope=definition.workspace_scope
    )
    assert context.session_id == run.turn_id
    assert context.user_facts == {}
    assert context.messages == [
        {"role": "system", "content": definition.instructions},
        {"role": "user", "content": "status?"},
    ]
    assert OWNER not in context.prompt
    assert "synthetic private location" not in context.prompt


def _memory_entry(text: str, **fields) -> MemoryEntry:
    return MemoryEntry(category="facts", content={"note": text}, **fields)


@pytest.mark.parametrize("reader", ["context", "note"])
def test_agent_memory_discards_snapshot_when_access_ends_during_read(tmp_path, monkeypatch, reader):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    scope = {"owner": OWNER, "workspace": "sample", "agent_id": "sample-agent"}
    LongTermMemory.set_agent_note(
        **scope,
        actor_user_id=OWNER,
        note="Synthetic private note",
        expected_revision=None,
        authorize=lambda: True,
    )
    path, _ = LongTermMemory._agent_context_path(**scope)
    data = path.read_bytes()
    current = True
    original_open = Path.open

    class Snapshot(BytesIO):
        def read(self, size=-1):
            nonlocal current
            current = False
            return super().read(size)

    def open_path(candidate, *args, **kwargs):
        if candidate == path:
            return Snapshot(data)
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_path)

    def authorize():
        return current

    if reader == "context":
        assert LongTermMemory.read_agent_context_entries(**scope, authorize=authorize) == ((), None)
    else:
        with pytest.raises(PermissionError, match="private agent memory is unavailable"):
            LongTermMemory.agent_note(**scope, actor_user_id=OWNER, authorize=authorize)
    assert not current


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("reader", ["context", "note"])
def test_agent_memory_discards_reads_after_owner_path_changes(
    tmp_path, monkeypatch, reader, missing
):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    scope = {"owner": OWNER, "workspace": "sample", "agent_id": "sample-agent"}
    LongTermMemory.set_agent_note(
        **scope,
        actor_user_id=OWNER,
        note="Synthetic private note",
        expected_revision=None,
        authorize=lambda: True,
    )
    path, _ = LongTermMemory._agent_context_path(**scope)
    data = path.read_bytes()
    redirected = False
    original_open = Path.open

    class Snapshot(BytesIO):
        def read(self, size=-1):
            nonlocal redirected
            redirected = True
            return super().read(size)

    def open_path(candidate, *args, **kwargs):
        nonlocal redirected
        if candidate != path:
            return original_open(candidate, *args, **kwargs)
        if missing:
            redirected = True
            raise FileNotFoundError
        return Snapshot(data)

    monkeypatch.setattr(Path, "open", open_path)
    monkeypatch.setattr(
        file_transactions,
        "is_redirected_path",
        lambda candidate: redirected and candidate == path.parent,
    )
    if reader == "context":
        assert LongTermMemory.read_agent_context_entries(**scope) == ((), None)
    else:
        with pytest.raises(ValueError, match="agent memory path"):
            LongTermMemory.agent_note(**scope, actor_user_id=OWNER)
    assert redirected


@pytest.mark.parametrize("stage", ["lock", "wait_replace", "wait_note", "authorize"])
def test_agent_memory_refuses_redirects_through_the_write_transaction(tmp_path, monkeypatch, stage):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    scope = {"owner": OWNER, "workspace": "sample", "agent_id": "sample-agent"}
    path, _ = LongTermMemory._agent_context_path(**scope)
    lock = file_transactions.lock_path_for(path)
    redirected = lock if stage == "lock" else None
    entered = False
    original_open = Path.open

    def open_snapshot(candidate, *args, **kwargs):
        assert candidate != path, "redirected agent note snapshot must not be opened"
        return original_open(candidate, *args, **kwargs)

    @contextmanager
    def transaction(target):
        nonlocal redirected, entered
        assert target == path
        entered = True
        if stage.startswith("wait_"):
            redirected = path.parent
        yield

    def authorize():
        nonlocal redirected
        if stage == "authorize":
            redirected = path
        return True

    monkeypatch.setattr(Path, "open", open_snapshot)
    monkeypatch.setattr(file_transactions, "file_transaction", transaction)
    monkeypatch.setattr(
        file_transactions, "is_redirected_path", lambda candidate: candidate == redirected
    )
    with pytest.raises(ValueError, match="agent memory path"):
        if stage in {"lock", "wait_replace"}:
            LongTermMemory.replace_agent_context_entries(**scope, actor_user_id=OWNER, entries=[])
        else:
            LongTermMemory.set_agent_note(
                **scope,
                actor_user_id=OWNER,
                note="Sample",
                expected_revision=None,
                authorize=authorize,
            )
    assert entered is (stage != "lock")
    assert not path.exists()


def test_agent_note_withdrawal_during_write_staging_preserves_previous_note(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    scope = {"owner": OWNER, "workspace": "sample", "agent_id": "sample-agent"}
    note_scope = {**scope, "actor_user_id": OWNER}
    authorized = True
    LongTermMemory.set_agent_note(
        **note_scope, note="Previous note", expected_revision=None, authorize=lambda: authorized
    )
    previous, revision = LongTermMemory.agent_note(**note_scope)
    path, _ = LongTermMemory._agent_context_path(**scope)
    original = path.read_bytes()

    def write_then_withdraw(target, text, *, before_replace=None):
        def withdraw_after_flush():
            nonlocal authorized
            authorized = False
            if before_replace is not None:
                before_replace()

        file_transactions.atomic_write_text(target, text, before_replace=withdraw_after_flush)

    monkeypatch.setattr("rex.memory.atomic_write_text", write_then_withdraw)
    with pytest.raises(PermissionError, match="private agent memory changed"):
        LongTermMemory.set_agent_note(
            **note_scope,
            note="Replacement note",
            expected_revision=revision,
            authorize=lambda: authorized,
        )

    assert not authorized
    assert path.read_bytes() == original
    assert LongTermMemory.agent_note(**note_scope) == (previous, revision)


def test_agent_note_requires_the_exact_staged_snapshot_on_readback(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    scope = {"owner": OWNER, "workspace": "sample", "agent_id": "sample-agent"}
    note_scope = {**scope, "actor_user_id": OWNER}
    path, _ = LongTermMemory._agent_context_path(**scope)

    def write_then_replace(target, text, *, before_replace=None):
        file_transactions.atomic_write_text(target, text, before_replace=before_replace)
        replacement = json.loads(text)
        replacement["entries"].append(_memory_entry("Another entry").model_dump(mode="json"))
        file_transactions.atomic_write_text(target, json.dumps(replacement))

    monkeypatch.setattr("rex.memory.atomic_write_text", write_then_replace)
    with pytest.raises(OSError, match="could not verify the saved agent note"):
        LongTermMemory.set_agent_note(
            **note_scope, note="Sample note", expected_revision=None, authorize=lambda: True
        )

    assert LongTermMemory.agent_note(**note_scope)[0] == "Sample note"
    assert len(json.loads(path.read_bytes())["entries"]) == 2


def test_agent_note_skips_private_readback_when_scope_is_withdrawn_after_replace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    scope = {"owner": OWNER, "workspace": "sample", "agent_id": "sample-agent"}
    path, _ = LongTermMemory._agent_context_path(**scope)
    authorized = True
    original_open = Path.open

    def write_then_withdraw(target, text, *, before_replace=None):
        nonlocal authorized
        file_transactions.atomic_write_text(target, text, before_replace=before_replace)
        authorized = False

    def open_snapshot(candidate, *args, **kwargs):
        assert candidate != path or authorized, "retired saves must not reopen private notes"
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr("rex.memory.atomic_write_text", write_then_withdraw)
    monkeypatch.setattr(Path, "open", open_snapshot)
    with pytest.raises(AgentNoteReadbackDenied, match="private agent memory is unavailable"):
        LongTermMemory.set_agent_note(
            **scope,
            actor_user_id=OWNER,
            note="Sample note",
            expected_revision=None,
            authorize=lambda: authorized,
        )

    assert not authorized
    authorized = True
    assert LongTermMemory.agent_note(**scope, actor_user_id=OWNER)[0] == "Sample note"


async def test_agent_memory_matches_owner_workspace_and_agent_and_ranks_for_local_turn(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    definition = _definition(memory_policy={"read_private_workspace": True})
    workspace = definition.workspace_scope
    agent_id = definition.agent_id
    local_budget = ModelContextBudget("transformers", "synthetic", 1024, 32, 1, 150, "test")
    builder = ContextBuilder(SimpleNamespace(), [], OWNER)

    def write(owner, scope, agent, *entries):
        LongTermMemory.replace_agent_context_entries(
            owner=owner, actor_user_id=owner, workspace=scope, agent_id=agent, entries=entries
        )

    with pytest.raises(PermissionError):
        LongTermMemory.replace_agent_context_entries(
            owner=OWNER, actor_user_id=OTHER, workspace=workspace, agent_id=agent_id, entries=[]
        )
    write(OTHER, workspace, agent_id, _memory_entry("other owner private data"))
    write(OWNER, workspace.upper(), agent_id, _memory_entry("other workspace private data"))
    write(OWNER, workspace, agent_id.upper(), _memory_entry("other agent private data"))
    write(
        OWNER,
        workspace,
        agent_id,
        _memory_entry("unrelated context"),
        _memory_entry("inventory counted"),
        _memory_entry("inventory sensitive", sensitive=True),
        _memory_entry("inventory expired", expires_at=datetime.now(UTC) - timedelta(seconds=1)),
    )

    async def pipeline(_events, _definition, _authorize):
        cloud = builder.build("inventory?", model_budget=replace(local_budget, provider="openai"))
        assert "Private agent memory" not in cloud.prompt
        return builder.build("inventory?", model_budget=local_budget)

    runtime, definitions, _ = _runtime(tmp_path, definition, pipeline)
    _, package = await runtime.invoke(agent_id, _context(), workspace_scope=workspace)
    assert "inventory counted" in package.prompt
    assert "unrelated context" not in package.prompt
    assert "private data" not in package.prompt
    assert "inventory expired" not in package.prompt and "inventory sensitive" not in package.prompt
    assert package.user_facts == {}
    assert package.messages[-2]["role"] == "user"
    assert "inventory counted" in package.messages[-2]["content"]

    # An exact scope copy cannot transplant the contents into another namespace.
    path, _ = LongTermMemory._agent_context_path(OWNER, workspace, agent_id)
    foreign, _ = LongTermMemory._agent_context_path(OTHER, workspace, agent_id)
    path.write_bytes(foreign.read_bytes())
    _, copied = await runtime.invoke(agent_id, _context(), workspace_scope=workspace)
    assert "Private agent memory" not in copied.prompt

    definitions.save(replace(definition, memory_policy={}), actor_user_id=OWNER)
    write(OWNER, workspace, agent_id, _memory_entry("inventory private"))
    _, disabled = await runtime.invoke(agent_id, _context(), workspace_scope=workspace)
    assert "Private agent memory" not in disabled.prompt


async def test_agent_context_withholds_prompt_after_workspace_withdrawal_during_ranking(
    tmp_path, monkeypatch
):
    from rex.context import builder as context_builder

    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    definition = _definition(memory_policy={"read_private_workspace": True})
    workspace = definition.workspace_scope
    LongTermMemory.replace_agent_context_entries(
        owner=OWNER,
        actor_user_id=OWNER,
        workspace=workspace,
        agent_id=definition.agent_id,
        entries=[_memory_entry("Synthetic inventory note")],
    )
    budget = ModelContextBudget("transformers", "synthetic", 1024, 32, 1, 150, "test")
    builder = ContextBuilder(SimpleNamespace(), [], OWNER)
    original_select = context_builder.select_memories
    granted = True
    prompt_returned = False

    def select_then_withdraw(*args, **kwargs):
        nonlocal granted
        selection = original_select(*args, **kwargs)
        if selection.records:
            granted = False
        return selection

    async def pipeline(_events, _definition, _authorize):
        nonlocal prompt_returned
        package = builder.build("inventory?", model_budget=budget)
        prompt_returned = True
        return package

    monkeypatch.setattr(context_builder, "select_memories", select_then_withdraw)
    runtime, _, runs = _runtime(tmp_path, definition, pipeline)
    monkeypatch.setattr(
        runtime,
        "_read_workspaces",
        lambda _owner: frozenset({workspace}) if granted else frozenset(),
    )
    try:
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await runtime.invoke(definition.agent_id, _context(), workspace_scope=workspace)
    finally:
        runs.close()
    assert not granted
    assert not prompt_returned


@pytest.mark.parametrize("phase", ["initial", "revision"])
@pytest.mark.parametrize("retire_on", [2, 3], ids=["first-check", "final-check"])
def test_agent_memory_does_not_open_after_path_check_retires_visit(
    tmp_path, monkeypatch, phase, retire_on
):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    definition = _definition(memory_policy={"read_private_workspace": True})
    scope = {
        "owner": OWNER,
        "workspace": definition.workspace_scope,
        "agent_id": definition.agent_id,
    }
    LongTermMemory.replace_agent_context_entries(
        **scope, actor_user_id=OWNER, entries=[_memory_entry("Synthetic memory")]
    )
    path, _ = LongTermMemory._agent_context_path(**scope)
    original_path = LongTermMemory._agent_context_path
    original_open = Path.open
    armed = False
    current = True
    resolutions = 0
    retired_opens = []

    def resolve_path(*args, **kwargs):
        nonlocal current, resolutions
        result = original_path(*args, **kwargs)
        if armed:
            resolutions += 1
            if resolutions == retire_on:
                current = False
        return result

    def open_path(candidate, *args, **kwargs):
        if candidate == path and not current:
            retired_opens.append(candidate)
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(LongTermMemory, "_agent_context_path", resolve_path)
    monkeypatch.setattr(Path, "open", open_path)

    async def pipeline(_events, _definition, _authorize):
        nonlocal armed
        invocation = current_agent_invocation()
        assert invocation is not None
        if phase == "initial":
            armed = True
            invocation.private_memory_entries()
        else:
            entries = invocation.private_memory_entries()
            assert entries[0].content == {"note": "Synthetic memory"}
            armed = True
            invocation.check_current()

    runtime, _, runs = _runtime(tmp_path, definition, pipeline)
    try:
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            asyncio.run(
                runtime.invoke(
                    definition.agent_id,
                    _context(source="electron"),
                    workspace_scope=definition.workspace_scope,
                    is_current_desktop_visit=lambda: current,
                )
            )
    finally:
        runs.close()
    assert not current
    assert retired_opens == []


async def test_owner_memory_opt_out_stops_running_turn_and_later_reads(tmp_path, monkeypatch):
    from rex.agents.store import definition_revision

    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    definition = _definition(memory_policy={"read_private_workspace": True})
    scope = {
        "owner": OWNER,
        "actor_user_id": OWNER,
        "workspace": definition.workspace_scope,
        "agent_id": definition.agent_id,
    }
    LongTermMemory.replace_agent_context_entries(**scope, entries=[_memory_entry("inventory kept")])
    budget = ModelContextBudget("transformers", "synthetic", 1024, 32, 1, 150, "test")
    builder = ContextBuilder(SimpleNamespace(), [], OWNER)
    withdraw_during_turn = True

    async def pipeline(_events, _definition, _authorize):
        invocation = current_agent_invocation()
        assert invocation is not None
        package = builder.build("inventory?", model_budget=budget)
        if withdraw_during_turn:
            assert "inventory kept" in package.prompt
            definitions.withdraw_private_memory(
                definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER),
                actor_user_id=OWNER,
                confirmed_revision=definition_revision(definition),
                authorize=lambda: True,
            )
            invocation.check_current()
        return package

    runtime, definitions, runs = _runtime(tmp_path, definition, pipeline)
    try:
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await runtime.invoke(
                definition.agent_id, _context(), workspace_scope=definition.workspace_scope
            )
        narrowed = definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER)
        assert narrowed.lifecycle_status is AgentLifecycle.ACTIVE
        assert narrowed.memory_policy == {}
        withdraw_during_turn = False
        _, later = await runtime.invoke(
            definition.agent_id, _context(), workspace_scope=definition.workspace_scope
        )
        assert "Private agent memory" not in later.prompt
        assert "inventory kept" not in later.prompt
    finally:
        runs.close()
    # The private records themselves are preserved for the owner.
    entries, _ = LongTermMemory.read_agent_context_entries(
        owner=OWNER,
        workspace=definition.workspace_scope,
        agent_id=definition.agent_id,
        authorize=lambda: True,
    )
    assert [entry.content for entry in entries] == [{"note": "inventory kept"}]


async def test_agent_memory_withdrawal_during_journal_write_withholds_result(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    definition = _definition(memory_policy={"read_private_workspace": True})
    scope = {
        "owner": OWNER,
        "actor_user_id": OWNER,
        "workspace": definition.workspace_scope,
        "agent_id": definition.agent_id,
    }
    LongTermMemory.replace_agent_context_entries(**scope, entries=[_memory_entry("private")])

    async def pipeline(_events, _definition, _authorize):
        budget = ModelContextBudget("transformers", "synthetic", 1024, 32, 1, 150, "test")
        builder = ContextBuilder(SimpleNamespace(), [], OWNER)
        return builder.build("What is private?", model_budget=budget).prompt

    runtime, _, runs = _runtime(tmp_path, definition, pipeline)
    finish = runs.finish

    def withdraw(*args, **kwargs):
        result = finish(*args, **kwargs)
        LongTermMemory.replace_agent_context_entries(**scope, entries=[])
        return result

    monkeypatch.setattr(runs, "finish", withdraw)
    with pytest.raises(AgentResultWithheld, match="agent_authority_changed"):
        await runtime.invoke(
            definition.agent_id, _context(), workspace_scope=definition.workspace_scope
        )


async def test_delegated_agent_does_not_open_either_private_namespace(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    parent = _definition(delegation_policy={"allowed_targets": ["child"]})
    child = _definition(agent_id="child", memory_policy={"read_private_workspace": True})
    budget = ModelContextBudget("transformers", "synthetic", 1024, 32, 1, 150, "test")

    def unexpected_read(**_kwargs):
        pytest.fail("a delegated turn attempted to read private memory")

    monkeypatch.setattr(LongTermMemory, "read_agent_context_entries", unexpected_read)

    async def pipeline(_events, definition, _authorize):
        if definition.agent_id == parent.agent_id:
            _, prompt = await runtime.delegate(child.agent_id)
            return prompt
        builder = ContextBuilder(SimpleNamespace(), [], OWNER)
        return builder.build("Check inventory", model_budget=budget).prompt

    runtime, definitions, _ = _runtime(tmp_path, parent, pipeline)
    definitions.save(child, actor_user_id=OWNER)
    _, prompt = await runtime.invoke(
        parent.agent_id, _context(), workspace_scope=parent.workspace_scope
    )
    assert "Private agent memory" not in prompt


def _local_model(generate, *, window=32):
    manager = WarmRuntimeManager(max_cost_mb=4)
    data = _TransformersRuntime(
        torch=SimpleNamespace(
            manual_seed=lambda _seed: None,
            cuda=SimpleNamespace(is_available=lambda: False),
        ),
        pipeline=generate,
        tokenizer=SimpleNamespace(
            pad_token_id=0,
            model_max_length=window,
            encode=lambda text, **_kwargs: list(text),
        ),
    )
    manager.register(WarmComponentSpec("synthetic", loader=lambda: data, estimated_cost_mb=1))
    strategy = TransformersStrategy.__new__(TransformersStrategy)
    strategy._model_name = "synthetic"
    strategy._warm_manager = manager
    strategy._warm_component_name = "synthetic"
    model = LanguageModel.__new__(LanguageModel)
    model.provider = "transformers"
    model.model_name = "synthetic"
    model.strategy = strategy
    model.generation = GenerationConfig(10, 0, 1, 0, 0)
    return model, manager


async def test_agent_model_uses_resident_allowlisted_model_and_run_budget(tmp_path):
    definition = _definition(
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["synthetic"]},
        resource_policy={"max_tokens": 3, "max_input_tokens": 12},
    )
    calls = []

    def generate(prompt, **kwargs):
        calls.append(kwargs["max_new_tokens"])
        return [{"generated_text": prompt + " reply"}]

    model, manager = _local_model(generate)

    async def pipeline(_events, _definition, _authorize):
        with pytest.raises(PermissionError, match="cold or busy"):
            model.generate("status?")
        assert manager.peek("synthetic") is None
        assert manager.warm("synthetic")
        with manager.acquire("synthetic"):
            with pytest.raises(PermissionError, match="cold or busy"):
                model.generate("status?")
        with pytest.raises(PermissionError, match="input budget"):
            model.generate(" " * 200 + "status?")
        assert await asyncio.to_thread(model.generate, "status?") == "reply"
        with pytest.raises(PermissionError, match="output budget"):
            model.generate("status?")
        return model.stream("status?")

    runtime, _, _ = _runtime(tmp_path, definition, pipeline)
    _, late_stream = await runtime.invoke(
        definition.agent_id, _context(), workspace_scope=definition.workspace_scope
    )
    with pytest.raises(PermissionError, match="scope"):
        next(late_stream)
    assert calls == [3]


@pytest.mark.parametrize("interrupt", ["revoke", "cancel"])
def test_agent_checks_current_scope_after_model_setup(tmp_path, interrupt):
    asyncio.run(_verify_agent_scope_after_model_setup(tmp_path, interrupt))


async def _verify_agent_scope_after_model_setup(tmp_path, interrupt):
    definition = _definition(
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["synthetic"]},
    )
    context = _context()
    calls = []

    def generate(prompt, **_kwargs):
        calls.append(prompt)
        return [{"generated_text": prompt + " reply"}]

    model, manager = _local_model(generate)
    assert manager.warm("synthetic")

    def interrupt_during_setup(_seed):
        if interrupt == "revoke":
            definitions.save(
                replace(definition, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
            )
        else:
            context.cancellation.cancel("test_cancelled")

    manager.peek("synthetic").torch.manual_seed = interrupt_during_setup

    async def pipeline(_events, _definition, _authorize):
        return model.generate("status?")

    runtime, definitions, _ = _runtime(tmp_path, definition, pipeline)
    reason = "agent_authority_changed" if interrupt == "revoke" else "test_cancelled"
    with pytest.raises(TurnCancelledError, match=reason):
        await runtime.invoke(
            definition.agent_id, context, workspace_scope=definition.workspace_scope
        )
    assert calls == []


@pytest.mark.parametrize(
    ("routing_mode", "answer", "expected"),
    [
        ("local_only", "I can help you brainstorm.", "I can help you brainstorm."),
        ("local_preferred", "I scheduled the appointment.", UNSUPPORTED_FACTUAL_RESPONSE),
        ("cloud_only", "", None),
    ],
)
def test_assistant_agent_text_uses_admitted_local_scope(tmp_path, routing_mode, answer, expected):
    asyncio.run(_verify_assistant_agent_text(tmp_path, routing_mode, answer, expected))


async def _verify_assistant_agent_text(tmp_path, routing_mode, answer, expected):
    prompts = []

    def generate(prompt, **_kwargs):
        prompts.append(prompt)
        return [{"generated_text": prompt + answer}]

    def private_read(*_args, **_kwargs):
        pytest.fail("ordinary assistant state was accessed")

    assistant = Assistant.__new__(Assistant)
    assistant._llm, manager = _local_model(generate, window=512)
    assistant._settings = SimpleNamespace(llm_routing_mode=routing_mode)
    assistant._context_builder = ContextBuilder(
        assistant._settings,
        [],
        OTHER,
        history_provider=private_read,
        model_budget_provider=lambda _voice: ModelContextBudget(
            "transformers", "synthetic", 512, 32, 4, 32, "test"
        ),
    )
    assert manager.warm("synthetic")
    definition = _definition(
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["synthetic"]},
    )
    question = "Help me brainstorm."
    with pytest.raises(PermissionError, match="admitted agent turn"):
        await assistant.run_local_agent_text(TurnEventStream(_context()), question)

    async def pipeline(events, _definition, _authorize):
        with pytest.raises(PermissionError, match="admitted agent turn"):
            await assistant.run_local_agent_text(TurnEventStream(_context()), question)
        return await assistant.run_local_agent_text(events, question)

    runtime, _, _ = _runtime(tmp_path, definition, pipeline)
    if expected is None:
        with pytest.raises(PermissionError, match="model route is unavailable"):
            await runtime.invoke(
                definition.agent_id, _context(), workspace_scope=definition.workspace_scope
            )
        assert prompts == []
    else:
        _, output = await runtime.invoke(
            definition.agent_id, _context(), workspace_scope=definition.workspace_scope
        )
        assert output == expected
        assert len(prompts) == 1
        assert definition.instructions in prompts[0]
        assert question in prompts[0]
        assert OTHER not in prompts[0]


async def test_agent_revoke_cancels_pending_work(tmp_path):
    await _verify_cancelled_wait(tmp_path, "agent_authority_changed")


async def test_agent_memory_withdrawal_cancels_pending_work(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    definition = _definition(memory_policy={"read_private_workspace": True})
    scope = {
        "owner": OWNER,
        "actor_user_id": OWNER,
        "workspace": definition.workspace_scope,
        "agent_id": definition.agent_id,
    }
    note = "Synthetic note eligible before withdrawal"
    LongTermMemory.replace_agent_context_entries(**scope, entries=[_memory_entry(note)])
    ready = asyncio.Event()
    stopped = asyncio.Event()

    async def pipeline(_events, _definition, _authorize):
        try:
            budget = ModelContextBudget("transformers", "synthetic", 1024, 32, 1, 150, "test")
            context = ContextBuilder(SimpleNamespace(), [], OWNER).build(
                "What is the synthetic note?", model_budget=budget
            )
            assert note in context.prompt
            ready.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()
            ready.set()

    runtime, _, runs = _runtime(tmp_path, definition, pipeline)
    context = _context()
    task = asyncio.create_task(
        runtime.invoke(definition.agent_id, context, workspace_scope=definition.workspace_scope)
    )
    await asyncio.wait_for(ready.wait(), timeout=5)
    LongTermMemory.replace_agent_context_entries(**scope, entries=[])

    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        await asyncio.wait_for(task, timeout=2)
    assert stopped.is_set()
    with runs._connect(OWNER) as connection:
        status = connection.execute(
            "SELECT status FROM agent_runs WHERE turn_id = ?", (context.turn_id,)
        ).fetchone()[0]
    assert status == AgentRunStatus.CANCELLED


@pytest.mark.parametrize("stage", ["watchdog", "pipeline return", "result delivery"])
@pytest.mark.parametrize(
    "interruption", ["deadline", "cancellation", "visit closed", "visit closes during memory read"]
)
def test_agent_skips_private_memory_when_visit_check_interrupts(
    tmp_path, monkeypatch, interruption, stage
):
    asyncio.run(
        _verify_private_memory_visit_interruption(tmp_path, monkeypatch, interruption, stage)
    )


async def _verify_private_memory_visit_interruption(tmp_path, monkeypatch, interruption, stage):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    definition = _definition(
        memory_policy={"read_private_workspace": True}, resource_policy={"max_wall_seconds": 5}
    )
    context = _context(source="electron")
    note = "Synthetic private inventory"
    LongTermMemory.replace_agent_context_entries(
        owner=OWNER,
        actor_user_id=OWNER,
        workspace=definition.workspace_scope,
        agent_id=definition.agent_id,
        entries=[_memory_entry(note)],
    )
    now = 0
    ready = False
    interrupted = False
    late_reads = []
    slept_after_interruption = False
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: now)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", lambda: now)
    original_read = LongTermMemory.read_agent_context_entries

    if stage == "watchdog" and interruption == "visit closes during memory read":

        async def watchdog_sleep(_delay):
            nonlocal slept_after_interruption
            slept_after_interruption |= interrupted
            await asyncio.sleep(0)

        monkeypatch.setattr(
            "rex.agents.runtime.asyncio",
            SimpleNamespace(
                sleep=watchdog_sleep,
                timeout=asyncio.timeout,
                create_task=asyncio.create_task,
                gather=asyncio.gather,
            ),
        )

    def read_memory(**kwargs):
        nonlocal interrupted
        if ready:
            late_reads.append(True)
            if interruption == "visit closes during memory read":
                interrupted = True
        return original_read(**kwargs)

    monkeypatch.setattr(LongTermMemory, "read_agent_context_entries", read_memory)

    def current_visit():
        nonlocal now, interrupted
        if ready:
            if interruption == "visit closes during memory read":
                return not interrupted
            interrupted = True
            if interruption == "deadline":
                now = 5_000_000_000
            elif interruption == "cancellation":
                context.cancellation.cancel("synthetic_visit_cancelled")
            else:
                return False
        return True

    async def pipeline(_events, _definition, _authorize):
        nonlocal ready
        budget = ModelContextBudget("transformers", "synthetic", 1024, 32, 1, 150, "test")
        prompt = (
            ContextBuilder(SimpleNamespace(), [], OWNER)
            .build("Check synthetic inventory", model_budget=budget)
            .prompt
        )
        assert note in prompt
        if stage != "result delivery":
            ready = True
        if stage == "watchdog":
            await asyncio.Event().wait()
        return "Synthetic result"

    runtime, _, runs = _runtime(tmp_path, definition, pipeline)
    finish = runs.finish

    def finish_before_result(*args, **kwargs):
        nonlocal ready
        finished = finish(*args, **kwargs)
        ready = True
        return finished

    if stage == "result delivery":
        monkeypatch.setattr(runs, "finish", finish_before_result)
    reason = {
        "deadline": "agent_deadline_exceeded",
        "cancellation": "synthetic_visit_cancelled",
        "visit closed": "agent_authority_changed",
        "visit closes during memory read": "agent_authority_changed",
    }[interruption]
    error = AgentResultWithheld if stage == "result delivery" else TurnCancelledError
    try:
        with pytest.raises(error, match=reason):
            await asyncio.wait_for(
                runtime.invoke(
                    definition.agent_id,
                    context,
                    workspace_scope=definition.workspace_scope,
                    is_current_desktop_visit=current_visit,
                ),
                timeout=10,
            )
        assert interrupted
        assert not slept_after_interruption, "the watchdog waited after the desktop visit retired"
        assert len(late_reads) == (1 if interruption == "visit closes during memory read" else 0)
        with runs._connect(OWNER) as connection:
            status = connection.execute(
                "SELECT status FROM agent_runs WHERE turn_id = ?", (context.turn_id,)
            ).fetchone()[0]
        expected = (
            AgentRunStatus.COMPLETED if stage == "result delivery" else AgentRunStatus.CANCELLED
        )
        assert status == expected
    finally:
        runs.close()


async def test_desktop_agent_uses_canonical_local_text_with_exact_owner_and_scope(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "policy.db")
    definition = _definition(
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["synthetic"]},
    )
    AgentDefinitionStore().save(definition, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=True)
    prompts = []

    def generate(prompt, **_kwargs):
        prompts.append(prompt)
        return [{"generated_text": prompt + "I can help you brainstorm."}]

    assistant = Assistant.__new__(Assistant)
    assistant._llm, manager = _local_model(generate, window=512)
    assert manager.warm("synthetic")
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")
    assistant._context_builder = ContextBuilder(
        assistant._settings,
        [],
        OWNER,
        model_budget_provider=lambda _voice: ModelContextBudget(
            "transformers", "synthetic", 512, 32, 4, 32, "test"
        ),
    )
    arguments = {
        "agent_id": definition.agent_id,
        "workspace_scope": definition.workspace_scope,
        "transcript": "Help me brainstorm.",
        "is_current_visit": lambda: True,
    }
    for context in (_context(OTHER, source="electron"), _context(source="mobile")):
        with pytest.raises(AgentAdmissionDenied):
            await assistant.invoke_desktop_agent(context, **arguments)
    with pytest.raises(AgentAdmissionDenied):
        await assistant.invoke_desktop_agent(
            _context(source="electron"), **{**arguments, "is_current_visit": lambda: False}
        )
    assert not prompts
    run, output = await assistant.invoke_desktop_agent(_context(source="electron"), **arguments)
    assert run.status is AgentRunStatus.COMPLETED
    assert output == "I can help you brainstorm."
    assert len(prompts) == 1
    assert definition.instructions in prompts[0]


@pytest.mark.parametrize(
    "state",
    [
        "current",
        "wrong_version",
        "other_owner",
        "agent_denied",
        "approval_needed",
        "dependency_changed",
        "duplicate_version",
        "permission_revoked",
        "procedure_revoked_during_result_authorization",
        "permission_revoked_during_readback",
        "procedure_revalidated_before_dispatch",
        "activation_record_current",
        "activation_record_changed",
        "visit_retired_before_open",
        "memory_current",
        "memory_changed_during_procedure",
    ],
)
def test_resident_desktop_agent_uses_only_authorized_exact_procedure(tmp_path, monkeypatch, state):
    asyncio.run(_verify_resident_desktop_agent_procedure(tmp_path, monkeypatch, state))


def _seed_desktop_procedure(monkeypatch, state):
    card = Capability(name="fixture_read", description="Synthetic reader", procedure_version="1")
    fingerprint = procedure_dependency_fingerprint([card])
    assert fingerprint is not None
    registry = CapabilityRegistry()
    registry.register(
        replace(card, procedure_version="2") if state == "dependency_changed" else card
    )
    monkeypatch.setattr(
        "rex.tools.registry.get_default_registry",
        lambda: SimpleNamespace(capability_registry=registry),
    )
    memory = ProceduralMemory()

    def seed(name, owner, evidence):
        return seed_verified_procedure(
            memory,
            lifecycle_from_legacy_status("verified", action_id=evidence),
            ProcedureDefinition(
                name=name,
                description="Synthetic description outside the prompt",
                capabilities=(card.id,),
                required_permissions=("computer_control",),
                version="v1",
                dependency_fingerprint=fingerprint,
                steps=(card.id,),
            ),
            owner_id=owner,
            scope=ProcedureScope.USER,
        )

    linked = seed("Inventory tally", OTHER if state == "other_owner" else OWNER, "linked")
    seed("Inventory unrelated", OWNER, "unlinked")
    if state == "duplicate_version":
        path = memory._private_path(OWNER)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["procedures"].append(linked.model_dump(mode="json") | {"name": "Inventory forged"})
        path.write_text(json.dumps(payload), encoding="utf-8")
    version = "v2" if state == "wrong_version" else "v1"
    with_memory = state in {"memory_current", "memory_changed_during_procedure"}
    definition = _definition(
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["synthetic"]},
        skill_refs=(f"{linked.procedure_id}@{version}",),
        memory_policy={"read_private_workspace": True} if with_memory else {},
        capability_bindings=(
            {
                "capability_id": card.id,
                "effect": "deny" if state == "agent_denied" else "allow",
                "requires_approval": state == "approval_needed",
            },
        ),
    )
    activation_review = state in {"activation_record_current", "activation_record_changed"}
    if activation_review:
        definition = replace(definition, lifecycle_status=AgentLifecycle.APPROVED)
    AgentDefinitionStore().save(definition, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=True)
    grant_permission(OWNER, "computer_control")
    scope = {
        "owner": OWNER,
        "workspace": definition.workspace_scope,
        "agent_id": definition.agent_id,
        "actor_user_id": OWNER,
    }
    if with_memory:
        LongTermMemory.replace_agent_context_entries(
            **scope, entries=[_memory_entry("Inventory private note")]
        )
    return SimpleNamespace(
        definition=definition,
        card=card,
        memory=memory,
        linked=linked,
        fingerprint=fingerprint,
        scope=scope,
    )


def _procedure_model(monkeypatch, state, fixture, prompts):
    memory, linked = fixture.memory, fixture.linked
    fingerprint, scope = fixture.fingerprint, fixture.scope

    def generate(prompt, **_kwargs):
        prompts.append(prompt)
        return [{"generated_text": prompt + "I can help you brainstorm."}]

    assistant = Assistant.__new__(Assistant)
    assistant._llm, manager = _local_model(generate, window=512)
    assert manager.warm("synthetic")
    memory_changed = False
    if state == "procedure_revalidated_before_dispatch":

        def revalidate_during_model_setup(_seed):
            refreshed = memory.revalidate(
                linked.procedure_id,
                requester_user_id=OWNER,
                outcome=lifecycle_from_legacy_status("verified", action_id="fresh-linked"),
                dependency_fingerprint=fingerprint,
            )
            assert refreshed.version == linked.version
            assert refreshed != linked

        manager.peek("synthetic").torch.manual_seed = revalidate_during_model_setup
    if state == "memory_changed_during_procedure":
        read_entries = ProceduralMemory.read_context_entries
        model_ready = False

        def mark_model_ready(_seed):
            nonlocal model_ready
            model_ready = True

        def read_then_replace_note(self, **kwargs):
            nonlocal memory_changed
            records = read_entries(self, **kwargs)
            if model_ready and records and not memory_changed:
                LongTermMemory.replace_agent_context_entries(
                    **scope, entries=[_memory_entry("Inventory revised note")]
                )
                memory_changed = True
            return records

        manager.peek("synthetic").torch.manual_seed = mark_model_ready
        monkeypatch.setattr(ProceduralMemory, "read_context_entries", read_then_replace_note)
    assistant._settings = SimpleNamespace(llm_routing_mode="local_only")
    assistant._context_builder = ContextBuilder(
        assistant._settings,
        [],
        OWNER,
        model_budget_provider=lambda _voice: ModelContextBudget(
            "transformers", "synthetic", 512, 32, 4, 128, "test"
        ),
    )
    return assistant, lambda: memory_changed


def _activate_procedure_for_review(monkeypatch, state, fixture, assistant):
    definition, linked = fixture.definition, fixture.linked
    memory, fingerprint = fixture.memory, fixture.fingerprint
    monkeypatch.setattr(
        "rex.agents.policy.configured_agent_route",
        lambda **_: ProviderRouteSelection("transformers", "synthetic"),
    )
    workspace_revision = read_agent_workspace_grant_revision(OWNER, definition.workspace_scope)
    assert workspace_revision is not None
    assert (
        assistant.activate_confirmed_agent_draft(
            owner=OWNER,
            agent_id=definition.agent_id,
            workspace_scope=definition.workspace_scope,
            confirmed_activation=activation_review_digest(
                definition_revision(definition), workspace_revision, (linked,)
            ),
            is_current_visit=lambda: True,
        )
        == "activated"
    )
    if state == "activation_record_changed":
        refreshed = memory.revalidate(
            linked.procedure_id,
            requester_user_id=OWNER,
            outcome=lifecycle_from_legacy_status("verified", action_id="activation-followup"),
            dependency_fingerprint=fingerprint,
        )
        assert refreshed.version == linked.version and refreshed != linked
        return workspace_revision, refreshed
    return workspace_revision, linked


def _revoke_during_procedure(monkeypatch, state, memory, linked):
    if state == "permission_revoked":
        finish = AgentRunStore.finish

        def finish_then_revoke(self, *args, **kwargs):
            result = finish(self, *args, **kwargs)
            revoke_permission(OWNER, "computer_control")
            return result

        monkeypatch.setattr(AgentRunStore, "finish", finish_then_revoke)
    if state == "procedure_revoked_during_result_authorization":
        from rex.permissions import get_permissions

        finish = AgentRunStore.finish
        settled = False
        result_permission_reads = 0

        def mark_settled(self, *args, **kwargs):
            nonlocal settled
            result = finish(self, *args, **kwargs)
            settled = True
            return result

        def read_permissions_then_revoke(owner):
            nonlocal result_permission_reads
            permissions = get_permissions(owner)
            if settled:
                result_permission_reads += 1
                if result_permission_reads == 2:
                    memory.revoke(linked.procedure_id, requester_user_id=OWNER)
            return permissions

        monkeypatch.setattr(AgentRunStore, "finish", mark_settled)
        monkeypatch.setattr("rex.permissions.get_permissions", read_permissions_then_revoke)
    if state == "permission_revoked_during_readback":
        read_entries = ProceduralMemory.read_context_entries
        reads = 0

        def read_then_revoke(self, **kwargs):
            nonlocal reads
            records = read_entries(self, **kwargs)
            reads += 1
            if reads == 2:
                revoke_permission(OWNER, "computer_control")
            return records

        monkeypatch.setattr(ProceduralMemory, "read_context_entries", read_then_revoke)


def _assert_procedure_prompt(state, prompts, card):
    (prompt,) = prompts
    assert ('"Inventory tally"' in prompt) == (
        state
        in {
            "current",
            "activation_record_current",
            "permission_revoked",
            "procedure_revoked_during_result_authorization",
            "memory_current",
        }
    )
    assert ("Inventory private note" in prompt) == (state == "memory_current")
    assert "Inventory unrelated" not in prompt
    assert "Inventory forged" not in prompt
    assert "outside the prompt" not in prompt
    assert card.id not in prompt


async def _verify_procedure_dispatch(state, invoke, prompts, definition, memory_changed):
    if state in {"permission_revoked", "procedure_revoked_during_result_authorization"}:
        with pytest.raises(AgentResultWithheld):
            await invoke()
    elif state in {"memory_changed_during_procedure", "procedure_revalidated_before_dispatch"}:
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await invoke()
        if state == "memory_changed_during_procedure":
            assert memory_changed()
        assert not prompts
        return False
    else:
        run, output = await invoke()
        assert run.status is AgentRunStatus.COMPLETED
        assert output == "I can help you brainstorm."
        runs = AgentRunStore()
        try:
            assert not runs.action_ids(
                run.run_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
            )
        finally:
            runs.close()
    return True


async def _verify_resident_desktop_agent_procedure(tmp_path, monkeypatch, state):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "policy.db")
    fixture = _seed_desktop_procedure(monkeypatch, state)
    definition = fixture.definition
    prompts = []
    assistant, memory_changed = _procedure_model(monkeypatch, state, fixture, prompts)
    if state in {"activation_record_current", "activation_record_changed"}:
        workspace_revision, refreshed = _activate_procedure_for_review(
            monkeypatch, state, fixture, assistant
        )
    visit_open = True
    opened_procedures = []
    if state == "visit_retired_before_open":
        require_store_path = ProceduralMemory._require_store_path
        open_path = Path.open

        def retire_visit(path):
            nonlocal visit_open
            require_store_path(path)
            visit_open = False

        def observe_open(path, *args, **kwargs):
            if path.name == "procedures.json":
                opened_procedures.append(path)
            return open_path(path, *args, **kwargs)

        monkeypatch.setattr(ProceduralMemory, "_require_store_path", staticmethod(retire_visit))
        monkeypatch.setattr(Path, "open", observe_open)
    _revoke_during_procedure(monkeypatch, state, fixture.memory, fixture.linked)

    async def invoke():
        return await assistant.invoke_desktop_agent(
            _context(source="electron"),
            agent_id=definition.agent_id,
            workspace_scope=definition.workspace_scope,
            transcript="Help me brainstorm an inventory tally.",
            is_current_visit=lambda: visit_open,
        )

    if state == "visit_retired_before_open":
        with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
            await invoke()
        assert not visit_open
        assert not opened_procedures
        assert not prompts
        return
    if not await _verify_procedure_dispatch(state, invoke, prompts, definition, memory_changed):
        return
    _assert_procedure_prompt(state, prompts, fixture.card)
    if state == "activation_record_changed":
        definitions = AgentDefinitionStore()
        active = definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER)
        assert active is not None
        paused = definitions.restrict_definition(
            active,
            actor_user_id=OWNER,
            confirmed_revision=definition_revision(active),
            target_status=AgentLifecycle.PAUSED,
            authorize=lambda: True,
        )
        assert (
            assistant.activate_confirmed_agent_draft(
                owner=OWNER,
                agent_id=definition.agent_id,
                workspace_scope=definition.workspace_scope,
                confirmed_activation=activation_review_digest(
                    definition_revision(paused), workspace_revision, (refreshed,)
                ),
                is_current_visit=lambda: True,
            )
            == "activated"
        )
        run, _ = await invoke()
        assert run.status is AgentRunStatus.COMPLETED
        assert len(prompts) == 2 and '"Inventory tally"' in prompts[1]


@pytest.mark.parametrize(
    ("effect", "requires_approval", "max_tool_calls", "location", "expected", "attempted"),
    [
        (None, False, 1, "London", "Clock access is unavailable for this agent.", False),
        ("deny", False, 1, "London", "Clock access is unavailable for this agent.", False),
        ("allow", True, 1, "London", "Clock access is unavailable for this agent.", False),
        ("allow", False, 0, "London", "Clock access is unavailable for this agent.", False),
        ("allow", False, 1, "London", " (Europe/London).", True),
        ("allow", False, 1, None, " (UTC).", True),
        ("allow", False, 1, "utc", " (UTC).", True),
        ("allow", False, 1, "Synthetic Town", "I couldn't read the clock for that location.", True),
    ],
)
@pytest.mark.parametrize("typed_plan", [False, True])
def test_resident_desktop_agent_clock_uses_canonical_tool_policy(
    tmp_path,
    monkeypatch,
    effect,
    requires_approval,
    max_tool_calls,
    location,
    expected,
    attempted,
    typed_plan,
):
    asyncio.run(
        _verify_resident_desktop_agent_clock(
            tmp_path,
            monkeypatch,
            effect,
            requires_approval,
            max_tool_calls,
            location,
            expected,
            attempted,
            typed_plan,
        )
    )


async def _verify_resident_desktop_agent_clock(
    tmp_path,
    monkeypatch,
    effect,
    requires_approval,
    max_tool_calls,
    location,
    expected,
    attempted,
    typed_plan,
):
    from rex.actions import typed_plan_service

    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "policy.db")
    bindings = ()
    if effect is not None:
        bindings = (
            {"capability_id": "time_now", "effect": effect, "requires_approval": requires_approval},
        )
    definition = _definition(
        capability_bindings=bindings,
        resource_policy={"max_tool_calls": max_tool_calls},
        model_policy={"allowed_providers": ["transformers"], "allowed_models": ["synthetic"]},
    )
    AgentDefinitionStore().save(definition, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=True)
    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(typed_plans_enabled=True)
    assistant._tool_dispatcher = ToolDispatcher(get_default_registry())

    def model_fallback(*_args, **_kwargs):
        pytest.fail("a desktop clock request must settle through the canonical tool path")

    def ambient_location():
        pytest.fail("the desktop agent clock cannot use ambient location")

    monkeypatch.setattr(assistant, "run_local_agent_text", model_fallback)
    monkeypatch.setattr("rex.openclaw.tool_executor.get_cached_timezone", ambient_location)
    plan_runs = []
    run_plan = typed_plan_service.run_admitted_clock_plan

    def capture_plan(*args, **kwargs):
        outcome = run_plan(*args, **kwargs)
        plan_runs.append(outcome)
        return outcome

    monkeypatch.setattr(typed_plan_service, "run_admitted_clock_plan", capture_plan)
    question = f"What time is it in {location}?" if location else "What time is it?"
    run, reply = await assistant.invoke_desktop_agent(
        _context(source="electron"),
        agent_id=definition.agent_id,
        workspace_scope=definition.workspace_scope,
        transcript=f"/plan {question}" if typed_plan else question,
        is_current_visit=lambda: True,
    )
    assert run.status is AgentRunStatus.COMPLETED
    if typed_plan:
        [planned] = plan_runs
        assert planned.model_calls == 0
        assert planned.result is not None, planned.report()
    if expected.startswith(" ("):
        assert reply.endswith(expected), planned.result.graph_result if typed_plan else reply
        clock = reply.removesuffix(expected)
        if typed_plan:
            assert clock.startswith("Clock plan completed. ")
            clock = clock.removeprefix("Clock plan completed. ")
        datetime.strptime(clock, "%Y-%m-%d %H:%M")
    else:
        assert reply == ("The clock plan could not read the time." if typed_plan else expected)
    runs = AgentRunStore()
    try:
        action_ids = runs.action_ids(
            run.run_id, actor_user_id=OWNER, workspace_scope=definition.workspace_scope
        )
        assert len(action_ids) == int(attempted)
        if attempted and typed_plan:
            assert action_ids == (f"{run.run_id}:clock",)
    finally:
        runs.close()


@pytest.mark.parametrize(
    ("transcript", "enabled", "expected"),
    [
        ("/plan current time", False, "Typed plans are turned off."),
        (
            "/plan set the volume",
            True,
            "This agent only supports clock plans. Try /plan current time in UTC.",
        ),
        (
            "/plan",
            True,
            "This agent only supports clock plans. Try /plan current time in UTC.",
        ),
    ],
)
def test_desktop_agent_does_not_fall_back_from_clock_plan(
    tmp_path, monkeypatch, transcript, enabled, expected
):
    asyncio.run(
        _verify_desktop_agent_does_not_fall_back_from_clock_plan(
            tmp_path, monkeypatch, transcript, enabled, expected
        )
    )


async def _verify_desktop_agent_does_not_fall_back_from_clock_plan(
    tmp_path, monkeypatch, transcript, enabled, expected
):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "policy.db")
    definition = _definition(
        capability_bindings=({"capability_id": "time_now", "effect": "allow"},)
    )
    AgentDefinitionStore().save(definition, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=True)
    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(typed_plans_enabled=enabled)
    assistant._tool_dispatcher = ToolDispatcher(get_default_registry())

    def unexpected(*_args, **_kwargs):
        pytest.fail("a disabled or unsupported plan cannot call a tool or model")

    monkeypatch.setattr(assistant, "run_local_agent_text", unexpected)
    monkeypatch.setattr(assistant._tool_dispatcher, "dispatch", unexpected)
    _, reply = await assistant.invoke_desktop_agent(
        _context(source="electron"),
        agent_id=definition.agent_id,
        workspace_scope=definition.workspace_scope,
        transcript=transcript,
        is_current_visit=lambda: True,
    )
    assert reply == expected


@pytest.mark.parametrize("retire", ["visit", "workspace"])
def test_desktop_agent_clock_plan_rechecks_authority_after_action_claim(
    tmp_path, monkeypatch, retire
):
    asyncio.run(_verify_clock_plan_retirement(tmp_path, monkeypatch, retire))


async def _verify_clock_plan_retirement(tmp_path, monkeypatch, retire):
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr("rex.permissions._get_db_path", lambda: tmp_path / "policy.db")
    definition = _definition(
        capability_bindings=({"capability_id": "time_now", "effect": "allow"},),
        resource_policy={"max_tool_calls": 1},
    )
    AgentDefinitionStore().save(definition, actor_user_id=OWNER)
    set_agent_workspace_grant(OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=True)
    registry = get_default_registry()
    clock = registry.get("time_now")
    assert clock is not None
    calls = []
    claims = []
    visit_current = True
    record_action = AgentRunStore.record_action

    def retire_authority(store, run, action_id):
        nonlocal visit_current
        record_action(store, run, action_id)
        claims.append(action_id)
        if retire == "workspace":
            set_agent_workspace_grant(
                OWNER, definition.workspace_scope, actor_user_id=OWNER, allowed=False
            )
        else:
            visit_current = False

    monkeypatch.setattr(AgentRunStore, "record_action", retire_authority)
    monkeypatch.setattr(clock, "handler", lambda **kwargs: calls.append(kwargs))
    assistant = Assistant.__new__(Assistant)
    assistant._settings = SimpleNamespace(typed_plans_enabled=True)
    assistant._tool_dispatcher = ToolDispatcher(registry)
    with pytest.raises(TurnCancelledError, match="agent_authority_changed"):
        await assistant.invoke_desktop_agent(
            _context(source="electron"),
            agent_id=definition.agent_id,
            workspace_scope=definition.workspace_scope,
            transcript="/plan current time in UTC",
            is_current_visit=lambda: visit_current,
        )
    assert len(claims) == 1
    assert claims[0].endswith(":clock")
    assert calls == []


@pytest.mark.parametrize("end_at", ["claim", "generation", "result"])
def test_desktop_agent_drops_authority_when_current_visit_ends(tmp_path, monkeypatch, end_at):
    asyncio.run(_verify_desktop_agent_visit_ends(tmp_path, monkeypatch, end_at))


async def _verify_desktop_agent_visit_ends(tmp_path, monkeypatch, end_at):
    definition = _definition()
    context = _context(source="electron")
    started = asyncio.Event()
    visit_current = True

    async def pipeline(_events, _definition, _authorize):
        started.set()
        if end_at == "generation":
            await asyncio.Event().wait()
        return "private reply"

    runtime, _, runs = _runtime(tmp_path, definition, pipeline)
    if end_at == "claim":
        original_start = runs.start

        def start(*args, **kwargs):
            nonlocal visit_current
            visit_current = False
            return original_start(*args, **kwargs)

        monkeypatch.setattr(runs, "start", start)
    if end_at == "result":
        original_finish = runs.finish

        def finish(*args, **kwargs):
            nonlocal visit_current
            result = original_finish(*args, **kwargs)
            visit_current = False
            return result

        monkeypatch.setattr(runs, "finish", finish)
    try:
        task = asyncio.create_task(
            runtime.invoke(
                definition.agent_id,
                context,
                workspace_scope=definition.workspace_scope,
                is_current_desktop_visit=lambda: visit_current,
            )
        )
        if end_at == "generation":
            await asyncio.wait_for(started.wait(), timeout=3)
            visit_current = False
        error = AgentResultWithheld if end_at == "result" else TurnCancelledError
        with pytest.raises(error, match="agent_authority_changed"):
            await asyncio.wait_for(task, timeout=3)
        with runs._connect(OWNER) as connection:
            record = connection.execute(
                "SELECT status FROM agent_runs WHERE turn_id = ?", (context.turn_id,)
            ).fetchone()
        if end_at == "claim":
            assert not started.is_set()
            assert record is None
        else:
            expected = AgentRunStatus.COMPLETED if end_at == "result" else AgentRunStatus.CANCELLED
            assert record is not None and record[0] == expected
    finally:
        runs.close()


async def test_agent_deadline_cancels_pending_work(tmp_path, monkeypatch):
    # Keep disk latency during journal admission outside this test of the
    # real event-loop timeout for a pipeline that has already started.
    monkeypatch.setattr("rex.agents.runtime.monotonic_ns", lambda: 0)
    monkeypatch.setattr("rex.agents.invocation.monotonic_ns", lambda: 0)
    await _verify_cancelled_wait(tmp_path, "agent_deadline_exceeded")


async def _verify_cancelled_wait(tmp_path, reason):
    wall_seconds = 1 if reason == "agent_deadline_exceeded" else 30
    definition = _definition(resource_policy={"max_wall_seconds": wall_seconds})
    ready = asyncio.Event()
    stopped = asyncio.Event()

    async def pipeline(_events, _definition, _authorize):
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    runtime, definitions, runs = _runtime(tmp_path, definition, pipeline)
    context = _context()
    task = asyncio.create_task(
        runtime.invoke(definition.agent_id, context, workspace_scope=definition.workspace_scope)
    )
    await asyncio.wait_for(ready.wait(), timeout=10)
    if reason == "agent_authority_changed":
        definitions.save(
            replace(definition, lifecycle_status=AgentLifecycle.REVOKED), actor_user_id=OWNER
        )
    with pytest.raises(TurnCancelledError, match=reason):
        await asyncio.wait_for(task, timeout=3)
    await asyncio.wait_for(stopped.wait(), timeout=1)
    with runs._connect(OWNER) as connection:
        assert (
            connection.execute(
                "SELECT status FROM agent_runs WHERE turn_id = ?", (context.turn_id,)
            ).fetchone()[0]
            == AgentRunStatus.CANCELLED
        )
