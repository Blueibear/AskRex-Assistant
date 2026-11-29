"""Concurrent first-run config creation must not fail or corrupt the file."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from rex.config_manager import load_config, save_config


def test_concurrent_first_run_load_config_creates_one_valid_file(tmp_path: Path) -> None:
    config_path = tmp_path / "config" / "rex_config.json"
    barrier = threading.Barrier(12)
    errors: list[BaseException] = []
    results: list[dict] = []

    def worker() -> None:
        try:
            barrier.wait()
            results.append(load_config(config_path))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(results) == 12
    assert json.loads(config_path.read_text(encoding="utf-8"))["active_profile"] == "default"
    assert sorted(p.name for p in config_path.parent.iterdir()) == [
        "rex_config.json",
        "rex_config.json.lock",
    ]


def test_concurrent_saves_leave_one_complete_document(tmp_path: Path) -> None:
    config_path = tmp_path / "config" / "rex_config.json"
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            barrier.wait()
            save_config({"active_profile": f"profile-{index}"}, config_path)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["active_profile"].startswith("profile-")


def test_concurrent_processes_initialize_only_once(tmp_path: Path) -> None:
    config_path = tmp_path / "config" / "rex_config.json"
    child_code = """
import sys
import time
from pathlib import Path
from rex import config_manager

root = Path(sys.argv[1])
index = sys.argv[2]
save = config_manager._save_config_locked

def record_save(config, path):
    (root / f'save-{index}').touch()
    time.sleep(0.15)
    save(config, path)

config_manager._save_config_locked = record_save
(root / f'ready-{index}').touch()
while not (root / 'start').exists():
    time.sleep(0.01)
assert config_manager.load_config(root / 'config' / 'rex_config.json')['active_profile'] == 'default'
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", child_code, str(tmp_path), str(index)],
            cwd=Path(__file__).resolve().parents[1],
        )
        for index in range(3)
    ]
    try:
        deadline = time.monotonic() + 20
        while len(list(tmp_path.glob("ready-*"))) < len(children):
            assert time.monotonic() < deadline, "Config subprocesses did not start"
            time.sleep(0.01)
        (tmp_path / "start").touch()
        assert [child.wait(timeout=20) for child in children] == [0] * len(children)
        assert len(list(tmp_path.glob("save-*"))) == 1
        assert json.loads(config_path.read_text(encoding="utf-8"))["active_profile"] == "default"
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()
