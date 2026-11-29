"""User facts resolve through rex.runtime_paths, never beside the package files."""

from __future__ import annotations

from pathlib import Path

import rex.runtime_paths as runtime_paths
import rex.user_facts as user_facts


def test_facts_follow_the_runtime_root_override(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.delenv("ASKREX_MEMORY_DIR", raising=False)
    monkeypatch.setattr(user_facts, "_MEMORY_ROOT", None)
    user_facts.store("alice", "dog_name", "Max")
    assert (tmp_path / "runtime" / "Memory" / "alice_facts.json").is_file()
    assert user_facts.recall("alice", "dog_name") == "Max"


def test_installed_package_uses_the_user_data_root(monkeypatch, tmp_path) -> None:
    package_dir = Path(user_facts.__file__).resolve().parent.parent
    monkeypatch.delenv("ASKREX_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("ASKREX_MEMORY_DIR", raising=False)
    monkeypatch.setattr(runtime_paths, "source_checkout_root", lambda start=None: None)
    monkeypatch.setattr(runtime_paths, "_platform_user_data_root", lambda: tmp_path / "AskRex")
    monkeypatch.setattr(user_facts, "_MEMORY_ROOT", None)
    user_facts.store("alice", "city", "Austin")
    stored = tmp_path / "AskRex" / "Memory" / "alice_facts.json"
    assert stored.is_file()
    assert not (package_dir / "Memory" / "alice_facts.json").exists()


def test_explicit_memory_root_still_wins(tmp_path) -> None:
    user_facts.store("bob", "team", "blue", memory_root=tmp_path)
    assert (tmp_path / "bob_facts.json").is_file()


def test_profile_and_history_follow_memory_override_after_import(monkeypatch, tmp_path) -> None:
    from rex import memory_utils

    memory_root = tmp_path / "memory"
    monkeypatch.setenv("ASKREX_MEMORY_DIR", str(memory_root))
    profile_dir = memory_root / "alice"
    profile_dir.mkdir(parents=True)
    (profile_dir / "core.json").write_text('{"name":"Alice"}', encoding="utf-8")

    assert memory_utils.resolve_user_key("alice", {}) == "alice"
    assert memory_utils.load_memory_profile("alice") == {"name": "Alice"}
    assert memory_utils.load_all_profiles() == {"alice": {"name": "Alice"}}
    memory_utils.append_history_entry("alice", {"role": "user", "text": "Hello"}, max_turns=1)
    assert (profile_dir / "history.jsonl").is_file()
    assert memory_utils.load_recent_history("alice")[0]["text"] == "Hello"
