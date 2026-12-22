"""Tests for inert MCP configuration and its persisted scope."""

import json
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import rex.mcp.store as mcp_store
from rex import file_transactions
from rex.mcp.catalog import build_snapshot
from rex.mcp.definition import McpServerDefinition
from rex.mcp.store import (
    McpDraftConflictError,
    McpDraftLimitError,
    McpServerDefinitionStore,
    McpStoreError,
)


@pytest.fixture
def draft(tmp_path: Path) -> McpServerDefinition:
    return McpServerDefinition(
        "example", "owner", str(tmp_path / "server.exe"), workspace_scope="Desk"
    )


def test_round_trip_and_portable_scope_isolation(
    tmp_path: Path, draft: McpServerDefinition
) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    other_workspace = replace(draft, workspace_scope="desk", max_message_bytes=2048)
    other_owner = replace(draft, owner_user_id="Owner", max_message_bytes=4096)
    for item in (draft, other_workspace, other_owner):
        store.save(item, actor_user_id=item.owner_user_id, workspace_scope=item.workspace_scope)

    reopened = McpServerDefinitionStore(users_data_dir=tmp_path)
    for item in (draft, other_workspace, other_owner):
        assert reopened.list(
            item.owner_user_id,
            actor_user_id=item.owner_user_id,
            workspace_scope=item.workspace_scope,
        ) == [item]
        assert item.configuration_health == "disabled"
    assert reopened.get("owner", "missing", actor_user_id="owner", workspace_scope="Desk") is None


def test_owner_and_workspace_must_match(tmp_path: Path, draft: McpServerDefinition) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    with pytest.raises(PermissionError):
        store.save(draft, actor_user_id="guest", workspace_scope="Desk")
    with pytest.raises(PermissionError):
        store.save(draft, actor_user_id="owner", workspace_scope="desk")
    with pytest.raises(PermissionError):
        store.get("owner", "example", actor_user_id="guest", workspace_scope="Desk")
    with pytest.raises(PermissionError):
        store.list("owner", actor_user_id="guest", workspace_scope="Desk")
    with pytest.raises(ValueError):
        store.get("owner", "../example", actor_user_id="owner", workspace_scope="Desk")
    with pytest.raises(ValueError):
        store.list("owner", actor_user_id="owner", workspace_scope="../Desk")
    assert list(tmp_path.rglob("*.json")) == []


def test_review_cannot_confirm_a_draft_while_a_writer_holds_its_lock(tmp_path, draft):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    store.save(draft, actor_user_id="owner", workspace_scope="Desk")
    record = next(tmp_path.rglob("*.json"))

    def confirm() -> bool:
        return store.confirms_reviewed_draft(
            draft, actor_user_id="owner", is_current_visit=lambda: True
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with file_transactions.file_transaction(record):
            assert pool.submit(confirm).result(timeout=5) is False
        assert pool.submit(confirm).result(timeout=5) is True


@pytest.mark.parametrize("endpoint", ["http://127.0.0.1:8123/mcp", "https://[::1]/mcp"])
def test_streamable_http_draft_round_trip(tmp_path: Path, endpoint: str) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    draft = McpServerDefinition("example", "owner", workspace_scope="Desk", endpoint=endpoint)
    store.save(draft, **scope)
    assert store.get("owner", "example", **scope) == draft
    assert store.list("owner", **scope) == [draft]
    assert draft.configuration_health == "disabled"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost/mcp",
        "http://192.0.2.1/mcp",
        "http://127.0.0.1:65536/mcp",
        "http://127.0.0.1/mcp?token=sample",
        "http://synthetic-test-user:synthetic-test-password@127.0.0.1/mcp",
        "http://127.0.0.1/%2e%2e/mcp",
        "http://127.0.0.1/../mcp",
        "http://127.0.0.1/mcp#sample",
    ],
)
def test_streamable_http_draft_rejects_unapproved_endpoints(endpoint: str) -> None:
    with pytest.raises(ValueError, match="loopback URL"):
        McpServerDefinition("example", "owner", workspace_scope="Desk", endpoint=endpoint)


def test_streamable_http_draft_rejects_mixed_transport_or_enablement(draft) -> None:
    endpoint = "http://127.0.0.1:8123/mcp"
    with pytest.raises(ValueError, match="disabled"):
        replace(draft, endpoint=endpoint)
    with pytest.raises(ValueError, match="disabled"):
        replace(draft, command=None, endpoint=endpoint, enabled=True)


def test_streamable_http_draft_endpoint_change_invalidates_catalog_binding(draft) -> None:
    definition = replace(draft, command=None, endpoint="http://127.0.0.1:8123/mcp")
    moved = replace(definition, endpoint="http://127.0.0.1:8124/mcp")
    tool = {"name": "sample", "inputSchema": {"type": "object"}}
    original = build_snapshot(definition, "2026-07-28", [tool])
    moved_snapshot = build_snapshot(moved, "2026-07-28", [tool])
    assert original.digest != moved_snapshot.digest
    assert original.tools[0].digest != moved_snapshot.tools[0].digest


@pytest.mark.parametrize(
    "changes", [{"enabled": True}, {"args": ("opaque",)}, {"env": {"LANG": "C"}}]
)
def test_executable_configuration_is_rejected(
    tmp_path: Path, draft: McpServerDefinition, changes: dict
) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    store.save(draft, actor_user_id="owner", workspace_scope="Desk")
    with pytest.raises(McpStoreError):
        store.save(replace(draft, **changes), actor_user_id="owner", workspace_scope="Desk")
    assert store.list("owner", actor_user_id="owner", workspace_scope="Desk") == [draft]


def test_draft_list_withholds_oversized_inventory(tmp_path, draft, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    monkeypatch.setattr("rex.mcp.store._MAX_DRAFTS_PER_LIST", 1)
    assert store.list("owner", **scope) == []
    store.save(draft, **scope)
    assert store.list("owner", **scope) == [draft]
    second = replace(draft, server_id="second")
    with pytest.raises(McpDraftLimitError):
        store.save(second, **scope)
    assert store.get("owner", "second", **scope) is None
    # Existing inventories from earlier versions can already exceed the current limit.
    monkeypatch.setattr("rex.mcp.store._MAX_DRAFTS_PER_LIST", 2)
    store.save(second, **scope)
    monkeypatch.setattr("rex.mcp.store._MAX_DRAFTS_PER_LIST", 1)
    with pytest.raises(McpStoreError, match="exceeds the review limit"):
        store.list("owner", **scope)
    assert store.get("owner", "second", **scope) == second


def test_retired_draft_inventory_does_not_open_later_records(tmp_path, draft, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    store.save(draft, **scope)
    store.save(replace(draft, server_id="second"), **scope)
    read = store.get
    opened = []

    def retire(owner, server_id, **kwargs):
        opened.append(server_id)
        return read(owner, server_id, **kwargs)

    monkeypatch.setattr(store, "get", retire)
    with pytest.raises(PermissionError, match="inventory visit ended"):
        store.list("owner", **scope, is_current_visit=lambda: not opened)
    assert opened == [draft.server_id]


@pytest.mark.parametrize("creating", [False, True], ids=["list", "create"])
def test_draft_scan_stops_when_the_workspace_visit_ends(tmp_path, draft, monkeypatch, creating):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    names_read = []

    class Entry:
        @property
        def name(self):
            names_read.append("unrelated-entry")
            return "unrelated-entry"

    @contextmanager
    def scan(_):
        yield iter((Entry(), Entry()))

    monkeypatch.setattr(mcp_store, "os", SimpleNamespace(scandir=scan))

    def is_current():
        return not names_read

    with pytest.raises(PermissionError):
        if creating:
            store.save(draft, **scope, create_only=True, may_write=is_current)
        else:
            store.list("owner", **scope, is_current_visit=is_current)

    assert names_read == ["unrelated-entry"]
    assert store.get("owner", draft.server_id, **scope) is None


@pytest.mark.parametrize("same_id", [True, False])
def test_concurrent_creates_preserve_existing_drafts_and_the_review_limit(
    tmp_path, monkeypatch, same_id
):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    monkeypatch.setattr(mcp_store, "_MAX_DRAFTS_PER_LIST", 2)
    prior = McpServerDefinition(
        "prior", "owner", workspace_scope="Desk", endpoint="http://127.0.0.1/prior"
    )
    store.save(prior, **scope)
    first = replace(prior, server_id="first", endpoint="http://127.0.0.1/first")
    second = replace(
        first, server_id="first" if same_id else "second", endpoint="http://127.0.0.1/second"
    )
    blocked = McpDraftConflictError if same_id else McpDraftLimitError

    def create(item):
        try:
            store.save(item, **scope, create_only=True, may_write=lambda: True)
        except blocked:
            return None
        return item

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(create, (first, second)))
    assert outcomes.count(None) == 1
    accepted = next(item for item in outcomes if item is not None)
    assert store.list("owner", **scope) == sorted(
        (accepted, prior), key=lambda item: item.server_id
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"version": 1', '"version": 2'),
        ('"version": 1', '"version": 2, "version": 1'),
        ('"version": 1', '"version": true'),
        ('"version": 1', '"version": 1, "enabled": true'),
        ('"version": 1', '"version": 1, "args": ["opaque"]'),
        ('"workspace_scope": "Desk"', '"workspace_scope": "desk"'),
        ('"owner_user_id": "owner"', '"owner_user_id": "guest"'),
        ('"server_id": "example"', '"server_id": "other"'),
    ],
)
def test_untrusted_persisted_scope_and_authority_fail_closed(
    tmp_path: Path, draft: McpServerDefinition, old: str, new: str
) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    store.save(draft, actor_user_id="owner", workspace_scope="Desk")
    (path,) = tmp_path.rglob("*.json")
    damaged = path.read_text().replace(old, new)
    path.write_text(damaged)
    with pytest.raises(McpStoreError, match="invalid or unreadable"):
        store.list("owner", actor_user_id="owner", workspace_scope="Desk")
    assert path.read_text() == damaged


def test_streamable_http_draft_rejects_duplicate_endpoint(tmp_path: Path) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    endpoint = "http://127.0.0.1:8123/mcp"
    definition = McpServerDefinition("example", "owner", workspace_scope="Desk", endpoint=endpoint)
    store.save(definition, **scope)
    (path,) = tmp_path.rglob("*.json")
    saved = path.read_text(encoding="utf-8")
    damaged = saved.replace(
        f'"endpoint": "{endpoint}"',
        f'"endpoint": "http://127.0.0.1:8124/mcp", "endpoint": "{endpoint}"',
    )
    assert damaged != saved
    path.write_text(damaged, encoding="utf-8")
    with pytest.raises(McpStoreError, match="invalid or unreadable"):
        store.get("owner", "example", **scope)
    assert path.read_text(encoding="utf-8") == damaged


def test_legacy_http_draft_acquires_a_revision_on_save(tmp_path: Path) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    draft = McpServerDefinition(
        "example", "owner", workspace_scope="Desk", endpoint="http://127.0.0.1:8123/mcp"
    )
    store.save(draft, **scope)
    (path,) = tmp_path.rglob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("saved_revision")
    data["version"] = 2
    legacy_data = json.dumps(data)
    path.write_text(legacy_data, encoding="utf-8")

    legacy = store.get("owner", "example", **scope)
    assert legacy is not None and legacy.saved_revision is None
    assert path.read_text(encoding="utf-8") == legacy_data

    saved = store.save(draft, expected=legacy, may_write=lambda: True, **scope)
    reopened = McpServerDefinitionStore(users_data_dir=tmp_path)
    assert saved == draft and saved.saved_revision is not None
    assert saved.matches_saved_revision(reopened.get("owner", "example", **scope))
    assert not legacy.matches_saved_revision(saved)


@pytest.mark.parametrize("redirect", ["owner", "mcp", "server-example.json"])
def test_drafts_refuse_redirected_paths(
    tmp_path: Path, draft: McpServerDefinition, monkeypatch, redirect: str
) -> None:
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    store.save(draft, **scope)
    (path,) = tmp_path.rglob("*.json")
    saved = path.read_bytes()
    original_lstat = Path.lstat

    def lstat(path):
        if path.name == redirect:
            return SimpleNamespace(
                st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(McpStoreError, match="path is redirected"):
        store.save(replace(draft, max_message_bytes=2048), **scope)
    with pytest.raises(McpStoreError, match="path is redirected"):
        store.get("owner", "example", **scope)
    with pytest.raises(McpStoreError, match="path is redirected"):
        store.list("owner", **scope)
    assert path.read_bytes() == saved


def test_mcp_read_withholds_a_draft_redirected_during_open(tmp_path, draft, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    store.save(draft, **scope)
    (record,) = tmp_path.rglob("*.json")
    original_open = Path.open
    original_lstat = Path.lstat
    redirected = False

    def open_record(path, *args, **kwargs):
        nonlocal redirected
        handle = original_open(path, *args, **kwargs)
        if path == record:
            redirected = True
        return handle

    def lstat(path):
        if redirected and path == record.parent:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original_lstat(path)

    monkeypatch.setattr(Path, "open", open_record)
    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(McpStoreError, match="path is redirected"):
        store.get("owner", "example", **scope)


def test_mcp_save_rejects_a_write_that_leaves_the_prior_draft(tmp_path, draft, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    store.save(draft, **scope)
    monkeypatch.setattr(mcp_store, "atomic_write_text", lambda *_args, **_kwargs: None)

    with pytest.raises(McpStoreError, match="readback did not match"):
        store.save(replace(draft, max_message_bytes=2048), **scope)

    assert store.get("owner", "example", **scope) == draft


@pytest.mark.parametrize("component", ["root", "workspace", "record", "lock", "inventory_lock"])
def test_mcp_save_rechecks_paths_after_flushing_temp_file(tmp_path, draft, monkeypatch, component):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    store.save(draft, **scope)
    (record,) = tmp_path.rglob("*.json")
    previous = record.read_bytes()
    target = {
        "root": tmp_path.resolve(),
        "workspace": record.parent,
        "record": record,
        "lock": file_transactions.lock_path_for(record),
        "inventory_lock": file_transactions.lock_path_for(record.parent / "draft-inventory"),
    }[component]
    synced = False
    fsync = file_transactions.os.fsync

    def sync_and_redirect(fd):
        nonlocal synced
        fsync(fd)
        synced = True

    monkeypatch.setattr(file_transactions.os, "fsync", sync_and_redirect)
    monkeypatch.setattr(mcp_store, "is_redirected_path", lambda path: synced and path == target)
    with pytest.raises(McpStoreError, match="path is redirected"):
        store.save(replace(draft, max_message_bytes=2048), **scope)
    assert record.read_bytes() == previous


def test_mcp_save_rechecks_access_after_final_path_validation(tmp_path, draft, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    scope = {"actor_user_id": "owner", "workspace_scope": "Desk"}
    store.save(draft, **scope)
    (record,) = tmp_path.rglob("*.json")
    flushed = False
    allowed = True
    fsync = file_transactions.os.fsync
    is_redirected = mcp_store.is_redirected_path

    def flush(fd):
        nonlocal flushed
        fsync(fd)
        flushed = True

    def validate_path(path):
        nonlocal allowed
        if flushed and path == record:
            allowed = False
        return is_redirected(path)

    monkeypatch.setattr(file_transactions.os, "fsync", flush)
    monkeypatch.setattr(mcp_store, "is_redirected_path", validate_path)
    with pytest.raises(PermissionError, match="workspace access"):
        store.save(
            replace(draft, max_message_bytes=2048),
            expected=draft,
            may_write=lambda: allowed,
            **scope,
        )
    assert flushed and not allowed
    assert store.get("owner", "example", **scope) == draft


def test_missing_mcp_draft_read_rechecks_private_path(tmp_path, monkeypatch):
    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    owner_path = tmp_path.resolve() / "owner"
    redirected = False
    original_open = Path.open

    def open_missing_record(path, *args, **kwargs):
        nonlocal redirected
        if path.name == "server-missing.json":
            redirected = True
            raise FileNotFoundError
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_missing_record)
    monkeypatch.setattr(
        mcp_store, "is_redirected_path", lambda path: redirected and path == owner_path
    )
    with pytest.raises(McpStoreError, match="path is redirected"):
        store.get("owner", "missing", actor_user_id="owner", workspace_scope="Desk")


@pytest.mark.parametrize("redirect", ["lock", "after_lock"])
def test_mcp_save_rechecks_paths_through_lock(tmp_path, draft, monkeypatch, redirect):
    from rex.file_transactions import file_transaction

    store = McpServerDefinitionStore(users_data_dir=tmp_path)
    locked = False

    @contextmanager
    def transaction(path):
        nonlocal locked
        with file_transaction(path):
            locked = True
            yield

    def redirected(path):
        return (redirect == "lock" and path.name.endswith(".lock")) or (
            redirect == "after_lock" and locked and path.name == "mcp"
        )

    monkeypatch.setattr(mcp_store, "file_transaction", transaction, raising=False)
    monkeypatch.setattr(mcp_store, "is_redirected_path", redirected)
    with pytest.raises(McpStoreError, match="path is redirected"):
        store.save(draft, actor_user_id="owner", workspace_scope="Desk")
    assert locked == (redirect == "after_lock")
    assert not list(tmp_path.rglob("*.json"))
