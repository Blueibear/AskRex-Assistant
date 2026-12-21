"""Synthetic checks for private agent-definition storage."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from rex import file_transactions
from rex.agents import (
    AgentDefinition,
    AgentDefinitionStore,
    AgentLifecycle,
    AgentStoreCorruptRecordError,
)
from rex.agents.store import AgentDraftConflictError, definition_revision
from rex.file_transactions import lock_path_for

OWNER = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def definition():
    return AgentDefinition(
        agent_id="private-reporter",
        name="Synthetic reporter",
        description="Synthetic fixture",
        purpose="Report synthetic status",
        instructions="Return a synthetic status",
        owner_user_id=OWNER,
        workspace_scope="private-workspace",
    )


def test_definition_check_rechecks_authority_before_reading_under_lock(
    tmp_path, monkeypatch, definition
):
    store = AgentDefinitionStore(users_data_dir=tmp_path)
    store.save(definition, actor_user_id=OWNER)
    access_current = True

    @contextmanager
    def retire_while_locking(path):
        nonlocal access_current
        with file_transactions.file_transaction(path):
            access_current = False
            yield

    def reject_private_read(*args, **kwargs):
        pytest.fail("the exact-draft check read the private definition after access ended")

    monkeypatch.setattr("rex.agents.store.file_transaction", retire_while_locking)
    monkeypatch.setattr(store, "get", reject_private_read)
    with pytest.raises(AgentDraftConflictError, match="access changed"):
        store.require_current_definition(
            definition, actor_user_id=OWNER, authorize=lambda: access_current
        )


def test_locked_definition_check_does_not_open_after_path_validation_retires_access(
    tmp_path, monkeypatch, definition
):
    store = AgentDefinitionStore(users_data_dir=tmp_path)
    store.save(definition, actor_user_id=OWNER)
    target = store.path_for(OWNER, definition.agent_id)
    check_path = store._check_path
    access_current = True
    record_checks = 0
    opened = []
    read_text = Path.read_text

    def retire_during_read_path_check(path):
        nonlocal access_current, record_checks
        check_path(path)
        if path == target:
            record_checks += 1
            if record_checks == 2:
                access_current = False

    def track_open(path, *args, **kwargs):
        if path == target:
            opened.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(store, "_check_path", retire_during_read_path_check)
    monkeypatch.setattr(Path, "read_text", track_open)
    with pytest.raises(AgentDraftConflictError, match="access changed"):
        store.require_current_draft(
            definition, actor_user_id=OWNER, authorize=lambda: access_current
        )
    assert opened == []


@pytest.mark.parametrize("record_state", ["valid", "missing", "unreadable"])
def test_definition_read_withholds_result_when_access_ends_during_read(
    tmp_path, monkeypatch, definition, record_state
):
    store = AgentDefinitionStore(users_data_dir=tmp_path)
    target = store.path_for(OWNER, definition.agent_id)
    if record_state != "missing":
        store.save(definition, actor_user_id=OWNER)
    if record_state == "unreadable":
        target.write_text("invalid json", encoding="utf-8")
    read_text = Path.read_text
    access_current = True

    def retire_access(path, *args, **kwargs):
        nonlocal access_current
        if path == target:
            access_current = False
        return read_text(path, *args, **kwargs)

    def require_current_access():
        if not access_current:
            raise PermissionError("agent access ended")

    monkeypatch.setattr(Path, "read_text", retire_access)
    with pytest.raises(PermissionError, match="agent access ended"):
        store.get(
            OWNER,
            definition.agent_id,
            actor_user_id=OWNER,
            require_current_access=require_current_access,
        )


def test_monitor_binding_rejects_replacement_during_final_authority_check(tmp_path, definition):
    store = AgentDefinitionStore(users_data_dir=tmp_path)
    active = store.save(
        replace(definition, lifecycle_status=AgentLifecycle.ACTIVE), actor_user_id=OWNER
    )
    revision = definition_revision(active)
    check_count = 0

    def authorize():
        nonlocal check_count
        check_count += 1
        if check_count == 3:
            store.restrict_definition(
                active,
                actor_user_id=OWNER,
                confirmed_revision=revision,
                target_status=AgentLifecycle.PAUSED,
                authorize=lambda: True,
            )
        return True

    with pytest.raises(AgentDraftConflictError, match="monitor definition changed"):
        store.require_active_revision(
            active.agent_id,
            actor_user_id=OWNER,
            workspace_scope=active.workspace_scope,
            expected_revision=revision,
            authorize=authorize,
        )


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [("schema_version", True), ("schema_version", 1.0), ("lifecycle_status", "unknown-stage")],
)
def test_definition_store_rejects_invalid_version_and_lifecycle(
    tmp_path, definition, field, bad_value
):
    store = AgentDefinitionStore(users_data_dir=tmp_path)
    store.save(definition, actor_user_id=OWNER)
    path = store.path_for(OWNER, definition.agent_id)
    path.write_text(json.dumps(definition.to_dict() | {field: bad_value}), encoding="utf-8")

    with pytest.raises(AgentStoreCorruptRecordError, match="record is unreadable"):
        store.get(OWNER, definition.agent_id, actor_user_id=OWNER)
    with pytest.raises(AgentStoreCorruptRecordError, match="record is unreadable"):
        store.list(OWNER, actor_user_id=OWNER)


@pytest.mark.parametrize("phase", ["none", "before", "after", "missing", "list"])
def test_definition_read_rejects_redirected_owner_storage(tmp_path, monkeypatch, phase, definition):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    if phase != "list":
        definitions.save(definition, actor_user_id=OWNER)
    owner_path = tmp_path / OWNER
    definition_path = definitions.path_for(OWNER, definition.agent_id)
    redirected = phase in {"before", "list"}
    read_text = Path.read_text

    def read_with_redirect(path, *args, **kwargs):
        nonlocal redirected
        if path == definition_path and phase != "none":
            assert phase != "before", "redirected file must not be opened"
            redirected = True
            if phase == "missing":
                raise FileNotFoundError
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_with_redirect)
    monkeypatch.setattr(
        "rex.agents.store.is_redirected_path", lambda path: path == owner_path and redirected
    )
    if phase == "none":
        assert definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER) == definition
        assert definitions.list(OWNER, actor_user_id=OWNER) == [definition]
    else:
        with pytest.raises(AgentStoreCorruptRecordError, match="agent definition storage"):
            if phase == "list":
                definitions.list(OWNER, actor_user_id=OWNER)
            else:
                definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER)


@pytest.mark.parametrize("component", ["root", "owner", "agents", "record", "lock"])
def test_definition_save_rejects_redirected_paths(tmp_path, monkeypatch, component, definition):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    path = definitions.path_for(OWNER, definition.agent_id)
    original = path.read_bytes()
    redirected = {
        "root": tmp_path,
        "owner": path.parent.parent,
        "agents": path.parent,
        "record": path,
        "lock": lock_path_for(path),
    }[component]
    monkeypatch.setattr("rex.agents.store.is_redirected_path", lambda item: item == redirected)

    with pytest.raises(AgentStoreCorruptRecordError, match="storage is redirected"):
        definitions.save(replace(definition, name="Updated"), actor_user_id=OWNER)

    assert path.read_bytes() == original


def test_definition_save_rechecks_path_before_replace(tmp_path, monkeypatch, definition):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    path = definitions.path_for(OWNER, definition.agent_id)
    original = path.read_bytes()
    redirected = False
    real_fsync = file_transactions.os.fsync

    def redirect_after_fsync(fd):
        nonlocal redirected
        real_fsync(fd)
        redirected = True

    monkeypatch.setattr(file_transactions.os, "fsync", redirect_after_fsync)
    monkeypatch.setattr(
        "rex.agents.store.is_redirected_path", lambda item: redirected and item == path.parent
    )

    with pytest.raises(AgentStoreCorruptRecordError, match="storage is redirected"):
        definitions.save(replace(definition, name="Updated"), actor_user_id=OWNER)

    assert redirected
    assert path.read_bytes() == original


def test_draft_save_rechecks_access_after_final_path_validation(tmp_path, monkeypatch, definition):
    store = AgentDefinitionStore(users_data_dir=tmp_path)
    store.save(definition, actor_user_id=OWNER)
    target = store.path_for(OWNER, definition.agent_id)
    original = target.read_bytes()
    access_current = True
    checking_replacement = False
    check_path = store._check_path

    def retire_during_final_path_check(path):
        nonlocal access_current
        check_path(path)
        if checking_replacement and path == lock_path_for(target):
            access_current = False

    def stage_write(path, encoded, *, before_replace):
        def validate_replacement():
            nonlocal checking_replacement
            checking_replacement = True
            before_replace()

        file_transactions.atomic_write_text(path, encoded, before_replace=validate_replacement)

    monkeypatch.setattr(store, "_check_path", retire_during_final_path_check)
    monkeypatch.setattr("rex.agents.store.atomic_write_text", stage_write)
    with pytest.raises(AgentDraftConflictError, match="access changed"):
        store.save_draft(
            replace(definition, name="Updated"),
            actor_user_id=OWNER,
            expected_revision=definition_revision(definition),
            authorize=lambda: access_current,
        )
    assert not access_current
    assert target.read_bytes() == original


@pytest.mark.parametrize("phase", ["admission", "readback", "during_readback"])
def test_draft_save_requires_live_access_for_private_reads(
    tmp_path, monkeypatch, definition, phase
):
    store = AgentDefinitionStore(users_data_dir=tmp_path)
    store.save(definition, actor_user_id=OWNER)
    target = store.path_for(OWNER, definition.agent_id)
    updated = replace(definition, name="Updated")
    access_current = True
    record_checks = 0
    opened = []
    replaced = False
    check_path = store._check_path
    read_text = Path.read_text
    real_replace = file_transactions.os.replace

    def track_replace(source, destination):
        nonlocal replaced
        real_replace(source, destination)
        if destination == target:
            replaced = True

    def check_and_retire(path):
        nonlocal record_checks, access_current
        check_path(path)
        if path == target:
            record_checks += 1
            if (phase == "admission" and record_checks == 3) or (phase == "readback" and replaced):
                access_current = False

    def track_open(path, *args, **kwargs):
        nonlocal access_current
        result = read_text(path, *args, **kwargs)
        if path == target:
            opened.append(access_current)
            if phase == "during_readback" and replaced:
                access_current = False
        return result

    monkeypatch.setattr(store, "_check_path", check_and_retire)
    monkeypatch.setattr(Path, "read_text", track_open)
    monkeypatch.setattr(file_transactions.os, "replace", track_replace)
    error = AgentDraftConflictError if phase == "admission" else AgentStoreCorruptRecordError
    with pytest.raises(error):
        store.save_draft(
            updated,
            actor_user_id=OWNER,
            expected_revision=definition_revision(definition),
            authorize=lambda: access_current,
        )
    assert opened == {"admission": [], "readback": [True], "during_readback": [True, True]}[phase]
    assert replaced == (phase != "admission")
    persisted = json.loads(target.read_bytes())
    assert persisted["name"] == (updated if replaced else definition).name


def test_definition_save_requires_exact_readback(tmp_path, monkeypatch, definition):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    path = definitions.path_for(OWNER, definition.agent_id)
    original = path.read_bytes()
    real_replace = file_transactions.os.replace

    def drop_definition_replace(source, target):
        if target == path:
            source.unlink()
            return
        real_replace(source, target)

    monkeypatch.setattr(file_transactions.os, "replace", drop_definition_replace)

    with pytest.raises(AgentStoreCorruptRecordError, match="readback did not match"):
        definitions.save(replace(definition, name="Updated"), actor_user_id=OWNER)

    assert path.read_bytes() == original


@pytest.mark.parametrize("substituted", [True, 1.0])
def test_definition_readback_preserves_json_value_types(
    tmp_path, monkeypatch, definition, substituted
):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definition = replace(definition, provenance={"fixture_counter": 1})
    path = definitions.path_for(OWNER, definition.agent_id)
    atomic_replace = file_transactions.os.replace

    def replace_with_different_type(source, target):
        if target == path:
            payload = json.loads(source.read_text(encoding="utf-8"))
            payload["provenance"]["fixture_counter"] = substituted
            source.write_text(json.dumps(payload), encoding="utf-8")
        atomic_replace(source, target)

    monkeypatch.setattr(file_transactions.os, "replace", replace_with_different_type)

    with pytest.raises(AgentStoreCorruptRecordError, match="readback did not match"):
        definitions.save(definition, actor_user_id=OWNER)


def test_draft_rejects_missing_duplicate_and_cross_owner_writes(tmp_path, definition):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    with pytest.raises(AgentDraftConflictError, match="revision changed"):
        definitions.save_draft(
            definition, actor_user_id=OWNER, expected_revision=definition_revision(definition)
        )
    with pytest.raises(PermissionError, match="owner authorization"):
        definitions.save_draft(
            definition,
            actor_user_id="00000000-0000-4000-8000-000000000002",
            expected_revision=None,
        )
    assert definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER) is None
    definitions.save_draft(definition, actor_user_id=OWNER, expected_revision=None)
    with pytest.raises(AgentDraftConflictError, match="revision changed"):
        definitions.save_draft(
            replace(definition, name="Other draft"), actor_user_id=OWNER, expected_revision=None
        )
    assert definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER) == definition


def test_draft_cannot_change_workspace_or_overwrite_active_definition(tmp_path, definition):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save_draft(definition, actor_user_id=OWNER, expected_revision=None)
    revision = definition_revision(definition)
    with pytest.raises(AgentDraftConflictError, match="workspace"):
        definitions.save_draft(
            replace(definition, workspace_scope="another"),
            actor_user_id=OWNER,
            expected_revision=revision,
        )
    active = replace(definition, lifecycle_status=AgentLifecycle.ACTIVE)
    with pytest.raises(AgentDraftConflictError, match="only agent drafts"):
        definitions.save_draft(active, actor_user_id=OWNER, expected_revision=revision)
    definitions.save(active, actor_user_id=OWNER)
    with pytest.raises(AgentDraftConflictError, match="revision changed"):
        definitions.save_draft(definition, actor_user_id=OWNER, expected_revision=revision)
    with pytest.raises(AgentDraftConflictError, match="no longer editable"):
        definitions.save_draft(
            definition, actor_user_id=OWNER, expected_revision=definition_revision(active)
        )
    assert definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER) == active


def test_two_editors_with_same_revision_cannot_both_replace_draft(tmp_path, definition):
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id=OWNER)
    revision = definition_revision(definition)
    ready = Barrier(2)

    def edit(name):
        draft = replace(definition, name=name)
        ready.wait(timeout=5)
        try:
            return AgentDefinitionStore(users_data_dir=tmp_path).save_draft(
                draft, actor_user_id=OWNER, expected_revision=revision
            )
        except AgentDraftConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(edit, ["First edit", "Second edit"]))

    assert results.count(None) == 1
    (saved,) = (item for item in results if item is not None)
    assert definitions.get(OWNER, definition.agent_id, actor_user_id=OWNER) == saved
