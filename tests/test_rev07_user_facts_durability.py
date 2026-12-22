"""REV-07: remembered facts are committed durably or reported as not saved.

All stores are synthetic and live under ``tmp_path``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rex import user_facts
from rex.commands.memory import cmd_remember
from rex.user_facts import (
    FactRecord,
    UserFactsUnreadableError,
    UserFactsWriteError,
    facts_path,
    quarantine_unreadable_facts,
    recall,
    recall_all,
    recall_records,
    store,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def memory_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "Memory"
    monkeypatch.setattr(user_facts, "_MEMORY_ROOT", root)
    return root


def _remember_args(**kw) -> argparse.Namespace:
    base = {"fact": None, "key": None, "value": None, "user": "alice", "recover_damaged": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_store_returns_committed_value_and_survives_fresh_process(memory_root) -> None:
    assert store("alice", "dog_name", "Max") == "Max"
    script = (
        "import sys; from pathlib import Path; from rex import user_facts; "
        "print(user_facts.recall('alice', 'dog_name', memory_root=Path(sys.argv[1])))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script, str(memory_root)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        check=True,
    )
    assert out.stdout.strip() == "Max"


def test_denied_or_full_disk_write_raises_and_is_not_acknowledged(
    memory_root, monkeypatch, capsys
) -> None:
    store("alice", "city", "Austin")

    def disk_full(path, text):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(user_facts, "atomic_write_text", disk_full)
    with pytest.raises(UserFactsWriteError):
        store("alice", "dog_name", "Max")
    assert recall("alice", "dog_name") is None
    assert recall("alice", "city") == "Austin"

    code = cmd_remember(_remember_args(fact="x", key="dog_name", value="Max"))
    out = capsys.readouterr().out
    assert code == 1
    assert "Remembered" not in out
    assert "not saved" in out


def test_interrupted_replacement_keeps_previous_facts(memory_root, monkeypatch) -> None:
    store("alice", "city", "Austin")
    path = facts_path("alice")
    before = path.read_bytes()

    def crash(src, dst):
        raise OSError("simulated crash")

    monkeypatch.setattr("rex.file_transactions.os.replace", crash)
    with pytest.raises(UserFactsWriteError):
        store("alice", "dog_name", "Max")
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.parametrize("reopen", ["read", "write", "recover"])
def test_fact_snapshot_clears_only_its_own_abandoned_stage(memory_root, reopen) -> None:
    store("alice", "city", "Austin")
    store("bob", "city", "Boston")
    alice_path = facts_path("alice")
    alice_stage = memory_root / f".{alice_path.name}.abcdefgh.tmp"
    bob_stage = memory_root / f".{facts_path('bob').name}.abcdefgh.tmp"
    unrelated = memory_root / f".{alice_path.name}.manual-backup.tmp"
    for path in (alice_stage, bob_stage, unrelated):
        path.write_text("synthetic staged data", encoding="utf-8")

    if reopen == "read":
        assert recall("alice", "city") == "Austin"
    elif reopen == "write":
        assert store("alice", "country", "US") == "US"
    else:
        assert quarantine_unreadable_facts("alice") is None

    assert not alice_stage.exists()
    assert bob_stage.exists()
    assert unrelated.exists()
    assert recall("alice", "city") == "Austin"


def test_readback_mismatch_is_a_failure(memory_root, monkeypatch) -> None:
    real = user_facts.atomic_write_text

    def drops_value(path, text):
        data = json.loads(text)
        data.pop("dog_name", None)
        real(path, json.dumps(data))

    monkeypatch.setattr(user_facts, "atomic_write_text", drops_value)
    with pytest.raises(UserFactsWriteError, match="read back"):
        store("alice", "dog_name", "Max")


def test_cli_never_acknowledges_a_write_that_lost_its_provenance(
    memory_root, monkeypatch, capsys
) -> None:
    real = user_facts.atomic_write_text

    def drops_provenance(path, text):
        data = json.loads(text)
        data["dog_name"] = data["dog_name"]["value"]
        real(path, json.dumps(data))

    monkeypatch.setattr(user_facts, "atomic_write_text", drops_provenance)
    assert cmd_remember(_remember_args(fact="x", key="dog_name", value="Max")) == 1
    assert "Remembered" not in capsys.readouterr().out
    assert recall_records("alice") == {"dog_name": FactRecord("Max")}


def test_corrupt_store_is_preserved_never_overwritten(memory_root, capsys) -> None:
    path = facts_path("alice")
    path.parent.mkdir(parents=True)
    damaged = b'{"city": "Austin", "dog_na'
    path.write_bytes(damaged)

    with pytest.raises(UserFactsUnreadableError):
        store("alice", "dog_name", "Max")
    with pytest.raises(UserFactsUnreadableError):
        recall_all("alice")
    assert path.read_bytes() == damaged

    assert cmd_remember(_remember_args(fact="My dog is Max")) == 1
    out = capsys.readouterr().out
    assert "damaged" in out and "Remembered" not in out
    assert path.read_bytes() == damaged

    # Explicit recovery keeps the exact bytes and allows a fresh store.
    assert cmd_remember(_remember_args(recover_damaged=True)) == 0
    quarantined = [p for p in path.parent.iterdir() if ".unreadable-" in p.name]
    assert len(quarantined) == 1 and quarantined[0].read_bytes() == damaged
    assert store("alice", "dog_name", "Max") == "Max"
    assert quarantine_unreadable_facts("alice") is None  # readable stores never move


def test_non_object_json_is_unreadable_not_empty(memory_root) -> None:
    path = facts_path("alice")
    path.parent.mkdir(parents=True)
    path.write_text('["not", "a", "dict"]', encoding="utf-8")
    with pytest.raises(UserFactsUnreadableError):
        store("alice", "k", "v")
    assert json.loads(path.read_text(encoding="utf-8")) == ["not", "a", "dict"]


@pytest.mark.parametrize(
    "change",
    [{"source": "desktop"}, {"saved_at": "2026-12-21"}, {"_askrex_fact": 2}],
)
def test_malformed_fact_provenance_is_preserved_for_recovery(memory_root, change) -> None:
    store("alice", "city", "Austin", source="cli")
    path = facts_path("alice")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["city"].update(change)
    damaged = json.dumps(data).encode()
    path.write_bytes(damaged)

    with pytest.raises(UserFactsUnreadableError):
        recall_records("alice")
    with pytest.raises(UserFactsUnreadableError):
        store("alice", "pet", "Max")
    assert path.read_bytes() == damaged


def test_concurrent_threads_writing_distinct_keys_lose_nothing(memory_root) -> None:
    keys = [f"key_{index}" for index in range(16)]
    threads = [threading.Thread(target=store, args=("alice", key, key.upper())) for key in keys]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert recall_all("alice") == {key: key.upper() for key in keys}


_CHILD = textwrap.dedent("""
    import sys
    from pathlib import Path
    from rex import user_facts
    root, key, value = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    for _ in range(20):
        user_facts.store("alice", key, value, memory_root=root)
    """)


def test_two_processes_writing_distinct_keys_lose_nothing(memory_root, tmp_path) -> None:
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    children = [
        subprocess.Popen(
            [sys.executable, str(script), str(memory_root), key, value], env=env, cwd=tmp_path
        )
        for key, value in (("dog_name", "Max"), ("city", "Austin"), ("color", "blue"))
    ]
    assert [child.wait(120) for child in children] == [0, 0, 0]
    assert recall_all("alice") == {"dog_name": "Max", "city": "Austin", "color": "blue"}


def test_same_key_writes_serialize_and_last_commit_wins(memory_root) -> None:
    values = [f"v{index}" for index in range(10)]
    threads = [threading.Thread(target=store, args=("alice", "pet", value)) for value in values]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    final = recall("alice", "pet")
    assert final in values  # one complete committed value, never torn or empty
    record = recall_records("alice")["pet"]
    assert record.value == final
    assert record.source is None
    assert record.saved_at is not None
    assert record.saved_at.tzinfo == UTC


def test_owner_isolation(memory_root) -> None:
    store("alice", "dog_name", "Max")
    store("bob", "dog_name", "Rex")
    assert recall("alice", "dog_name") == "Max"
    assert recall("bob", "dog_name") == "Rex"
    with pytest.raises(ValueError):
        store("../alice", "dog_name", "Evil")


def test_context_cache_revision_changes_only_after_commit(memory_root, monkeypatch) -> None:
    from rex.context.revisions import _file_digest

    store("alice", "city", "Austin")
    before = _file_digest(facts_path("alice"))
    monkeypatch.setattr(
        user_facts, "atomic_write_text", lambda p, t: (_ for _ in ()).throw(OSError("denied"))
    )
    with pytest.raises(UserFactsWriteError):
        store("alice", "city", "Dallas")
    assert _file_digest(facts_path("alice")) == before
    monkeypatch.undo()
    monkeypatch.setattr(user_facts, "_MEMORY_ROOT", memory_root)
    store("alice", "city", "Dallas")
    assert _file_digest(facts_path("alice")) != before


def test_diagnostics_never_contain_fact_content_or_owner(memory_root, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="rex.user_facts")
    store("alice", "secret_key_name", "very private value")
    monkeypatch.setattr(
        user_facts, "atomic_write_text", lambda p, t: (_ for _ in ()).throw(OSError("denied"))
    )
    with pytest.raises(UserFactsWriteError):
        store("alice", "secret_key_name", "another private value")
    path = facts_path("alice")
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(UserFactsUnreadableError):
        recall_all("alice")
    text = " ".join(record.getMessage() for record in caplog.records)
    assert caplog.records
    for forbidden in ("alice", "secret_key_name", "private value", str(memory_root)):
        assert forbidden not in text


def test_cli_success_path_is_unchanged(memory_root, capsys) -> None:
    earliest = datetime.now(UTC)
    assert cmd_remember(_remember_args(fact="x", key="dog_name", value="Max")) == 0
    assert "Remembered: dog_name = Max" in capsys.readouterr().out
    assert recall("alice", "dog_name") == "Max"
    record = recall_records("alice")["dog_name"]
    assert record.source == "cli"
    assert record.saved_at is not None
    assert earliest <= record.saved_at <= datetime.now(UTC)


def test_remember_parser_has_no_automatic_default_profile(memory_root, monkeypatch, capsys) -> None:
    """Without --user the identity chain applies; no silent 'default' profile write."""
    import argparse as _argparse

    from rex.commands import memory as memory_commands

    parser = _argparse.ArgumentParser()
    memory_commands.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["remember", "My dog is Max"])
    assert args.user is None

    monkeypatch.setattr("rex.identity.resolve_active_user", lambda explicit, config=None: explicit)
    assert cmd_remember(args) == 1
    assert "No active user" in capsys.readouterr().out
    assert recall_all("default") == {}

    monkeypatch.setattr("rex.identity.resolve_active_user", lambda explicit, config=None: "alice")
    assert cmd_remember(args) == 0
    assert any("My dog is Max" in v for v in recall_all("alice").values())
    assert recall_all("default") == {}


def test_context_builder_treats_unreadable_facts_as_no_facts(memory_root) -> None:
    from rex.context.builder import ContextBuilder

    path = facts_path("alice")
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    builder = ContextBuilder.__new__(ContextBuilder)
    builder._user_id = None
    assert builder._get_user_facts("alice") == {}
    assert path.read_text(encoding="utf-8") == "{broken"
