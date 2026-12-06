"""REV-06: concurrent unattended-grant updates must never undo a revocation.

Every store here is synthetic and lives under ``tmp_path``.  The thread tests
use two independently constructed stores aimed at one owner file; the process
tests use real child interpreters synchronised through marker files.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import pytest

from rex.file_transactions import FileLockTimeoutError, file_transaction, lock_path_for
from rex.proactivity.unattended import (
    GateDecision,
    QuietHours,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)

NOW = datetime(2026, 11, 21, 15, 0, tzinfo=UTC)
REPO_ROOT = Path(__file__).resolve().parents[1]


def _clock() -> datetime:
    return NOW


def _authority(root: Path, **store_kw) -> UnattendedAuthority:
    return UnattendedAuthority(UnattendedGrantStore(root, **store_kw), clock=_clock)


def _grant_monitor(authority: UnattendedAuthority, source: str = "calendar"):
    return authority.grant(
        owner_user_id="alice",
        actor_user_id="alice",
        kind=UnattendedKind.MONITOR,
        source=source,
        lifetime=timedelta(days=7),
    )


class _PausingStore(UnattendedGrantStore):
    """Pauses inside the transaction after loading, before saving."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.loaded = threading.Event()
        self.release = threading.Event()
        self.armed = True

    def _apply(self, current, change):  # type: ignore[override]
        updated = change(current)
        if self.armed:
            self.armed = False
            self.loaded.set()
            assert self.release.wait(10)
        return updated


def _stale_writer(store: _PausingStore, change) -> threading.Thread:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            store.mutate("alice", change)
        except BaseException as exc:  # noqa: BLE001 - surfaced through errors
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.errors = errors  # type: ignore[attr-defined]
    thread.start()
    assert store.loaded.wait(10)
    return thread


def _run_in_thread(fn) -> tuple[threading.Thread, list]:
    results: list = []

    def run() -> None:
        try:
            results.append(("ok", fn()))
        except BaseException as exc:  # noqa: BLE001
            results.append(("error", exc))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, results


def test_stale_snapshot_cannot_restore_a_revoked_grant(tmp_path) -> None:
    root = tmp_path / "users"
    grant = _grant_monitor(_authority(root))
    stale = _PausingStore(root)
    # Writer A loaded the live grant and is about to save an unrelated change.
    writer_a = _stale_writer(stale, lambda state: state)
    revoker = _authority(root)
    revoke_thread, revoke_result = _run_in_thread(
        lambda: revoker.revoke(
            owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id
        )
    )
    # The revocation must wait for A's transaction rather than race it.
    revoke_thread.join(0.3)
    assert revoke_thread.is_alive()
    stale.release.set()
    writer_a.join(10)
    revoke_thread.join(10)
    assert not writer_a.errors  # type: ignore[attr-defined]
    assert revoke_result == [("ok", True)]
    fresh = _authority(root)
    assert fresh.check("alice", "monitor", "calendar").decision is GateDecision.DENY


def test_quiet_hours_update_cannot_unpause_or_unrevoke(tmp_path) -> None:
    root = tmp_path / "users"
    grant = _grant_monitor(_authority(root))
    stale = _PausingStore(root)
    quiet = QuietHours(dtime(22, 0), dtime(7, 0), "America/Chicago")
    from dataclasses import replace

    writer = _stale_writer(stale, lambda state: replace(state, quiet_hours=quiet))
    owner = _authority(root)
    revoke_thread, _ = _run_in_thread(
        lambda: owner.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)
    )
    pause_thread, _ = _run_in_thread(
        lambda: owner.set_paused(owner_user_id="alice", actor_user_id="alice", paused=True)
    )
    stale.release.set()
    for thread in (writer, revoke_thread, pause_thread):
        thread.join(10)
    state = UnattendedGrantStore(root).load("alice")
    assert state.paused is True
    assert state.quiet_hours == quiet
    assert all(g.revoked_at is not None for g in state.grants)
    assert state.revision == 4  # grant, quiet hours, revoke, pause: none lost


def test_admitted_ticket_denied_after_concurrent_revocation(tmp_path) -> None:
    root = tmp_path / "users"
    authority = _authority(root)
    grant = _grant_monitor(authority)
    _result, ticket = authority.admit("alice", "monitor", "calendar")
    assert ticket is not None
    other = _authority(root)
    assert other.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)
    assert authority.recheck(ticket).decision is GateDecision.DENY
    assert authority.check("alice", "monitor", "calendar").decision is GateDecision.DENY


def test_concurrent_additions_from_many_threads_lose_nothing(tmp_path) -> None:
    root = tmp_path / "users"
    sources = [f"source_{index}" for index in range(12)]
    threads = [
        threading.Thread(target=_grant_monitor, args=(_authority(root), source))
        for source in sources
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    state = UnattendedGrantStore(root).load("alice")
    assert sorted(g.source for g in state.grants) == sorted(sources)
    assert state.revision == len(sources)


def test_lock_contention_fails_closed_for_writers_and_readers(tmp_path) -> None:
    root = tmp_path / "users"
    authority = _authority(root)
    grant = _grant_monitor(authority)
    store_path = root / "alice" / "unattended_grants.json"
    busy = _authority(root, lock_timeout=0.2)
    hold = threading.Event()
    done = threading.Event()

    def holder() -> None:
        with file_transaction(store_path):
            hold.set()
            done.wait(10)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert hold.wait(5)
    try:
        with pytest.raises(FileLockTimeoutError):
            busy.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)
        result = busy.check("alice", "monitor", "calendar")
        assert result.decision is GateDecision.DENY
        assert result.reason == "grants_busy"
    finally:
        done.set()
        thread.join(5)
    # The timed-out revocation had no effect, and nothing was half-written.
    assert authority.check("alice", "monitor", "calendar").allowed


def test_failed_replacement_keeps_previous_state(tmp_path, monkeypatch) -> None:
    root = tmp_path / "users"
    authority = _authority(root)
    grant = _grant_monitor(authority)
    path = root / "alice" / "unattended_grants.json"
    before = path.read_bytes()

    def fail_replace(src, dst):
        raise OSError("simulated crash during replace")

    monkeypatch.setattr("rex.file_transactions.os.replace", fail_replace)
    with pytest.raises(OSError):
        authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert not [p for p in path.parent.iterdir() if p.suffix == ".tmp"]
    # Truthful: the revocation did not happen, so the grant still applies.
    assert authority.check("alice", "monitor", "calendar").allowed


def test_readback_mismatch_is_reported_not_accepted(tmp_path, monkeypatch) -> None:
    root = tmp_path / "users"
    authority = _authority(root)
    grant = _grant_monitor(authority)
    real_write = __import__("rex.file_transactions", fromlist=["x"]).atomic_write_text

    def tampering_write(path, text):
        data = json.loads(text)
        for item in data["grants"]:
            item["revoked_at"] = None  # a writer that silently drops the revocation
        real_write(path, json.dumps(data))

    monkeypatch.setattr("rex.proactivity.unattended.atomic_write_text", tampering_write)
    with pytest.raises(OSError, match="read back"):
        authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=grant.grant_id)


def test_corrupt_state_still_fails_closed_and_is_not_overwritten(tmp_path) -> None:
    root = tmp_path / "users"
    authority = _authority(root)
    _grant_monitor(authority)
    path = root / "alice" / "unattended_grants.json"
    path.write_text("{ truncated", encoding="utf-8")
    assert authority.check("alice", "monitor", "calendar").reason == "grants_unreadable"
    with pytest.raises(ValueError):
        _grant_monitor(authority)
    assert path.read_text(encoding="utf-8") == "{ truncated"


def test_owner_files_remain_isolated_under_concurrency(tmp_path) -> None:
    root = tmp_path / "users"
    alice = _authority(root)
    bob = UnattendedAuthority(UnattendedGrantStore(root), clock=_clock)
    threads = [
        threading.Thread(target=_grant_monitor, args=(alice,)),
        threading.Thread(
            target=lambda: bob.grant(
                owner_user_id="bob",
                actor_user_id="bob",
                kind="monitor",
                source="weather",
                lifetime=timedelta(days=1),
            )
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert alice.check("alice", "monitor", "calendar").allowed
    assert not alice.check("alice", "monitor", "weather").allowed
    assert bob.check("bob", "monitor", "weather").allowed
    assert not bob.check("bob", "monitor", "calendar").allowed


# -- real processes ----------------------------------------------------------

_CHILD = textwrap.dedent("""
    import sys, time
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from rex.proactivity.unattended import (
        UnattendedAuthority, UnattendedGrantStore, UnattendedKind,
    )

    root, action, arg, sync = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
    clock = lambda: datetime(2026, 11, 21, 15, 0, tzinfo=UTC)

    class Holding(UnattendedGrantStore):
        def _apply(self, current, change):
            updated = change(current)
            (sync / "holding").write_text("1")
            deadline = time.monotonic() + 20
            while not (sync / "release").exists():
                if time.monotonic() > deadline:
                    raise SystemExit(3)
                time.sleep(0.01)
            return updated

    if action == "stale_hold":
        Holding(root).mutate("alice", lambda state: replace(state, quiet_hours=None))
    elif action == "revoke":
        authority = UnattendedAuthority(UnattendedGrantStore(root), clock=clock)
        (sync / "revoke_started").write_text("1")
        hit = authority.revoke(owner_user_id="alice", actor_user_id="alice", grant_id=arg)
        (sync / "revoked").write_text("1" if hit else "0")
    elif action == "add":
        authority = UnattendedAuthority(UnattendedGrantStore(root), clock=clock)
        authority.grant(owner_user_id="alice", actor_user_id="alice",
                        kind=UnattendedKind.MONITOR, source=arg, lifetime=timedelta(days=1))
    """)


def _spawn(tmp_path: Path, *args: str) -> subprocess.Popen:
    script = tmp_path / "child.py"
    if not script.exists():
        script.write_text(_CHILD, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    return subprocess.Popen([sys.executable, str(script), *args], env=env, cwd=str(tmp_path))


def _wait_for(path: Path, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path.name}"
        time.sleep(0.02)


def test_two_processes_cannot_resurrect_a_revoked_grant(tmp_path) -> None:
    root = tmp_path / "users"
    sync = tmp_path / "sync"
    sync.mkdir()
    grant = _grant_monitor(_authority(root))
    stale = _spawn(tmp_path, str(root), "stale_hold", "-", str(sync))
    _wait_for(sync / "holding")
    revoker = _spawn(tmp_path, str(root), "revoke", grant.grant_id, str(sync))
    _wait_for(sync / "revoke_started")
    time.sleep(0.5)
    assert revoker.poll() is None, "revocation must wait for the in-flight transaction"
    assert not (sync / "revoked").exists()
    (sync / "release").write_text("1")
    assert stale.wait(30) == 0
    assert revoker.wait(30) == 0
    assert (sync / "revoked").read_text() == "1"
    assert _authority(root).check("alice", "monitor", "calendar").decision is GateDecision.DENY


def test_two_processes_adding_grants_lose_nothing(tmp_path) -> None:
    root = tmp_path / "users"
    sync = tmp_path / "sync"
    sync.mkdir()
    sources = [f"proc_{index}" for index in range(4)]
    children = [_spawn(tmp_path, str(root), "add", source, str(sync)) for source in sources]
    assert [child.wait(60) for child in children] == [0] * len(children)
    state = UnattendedGrantStore(root).load("alice")
    assert sorted(g.source for g in state.grants) == sorted(sources)
    assert state.revision == len(sources)


def test_first_transaction_does_not_write_into_the_advisory_lock_range(tmp_path) -> None:
    target = tmp_path / "grants.json"
    with file_transaction(target):
        assert lock_path_for(target).stat().st_size == 0
    # Reopening an empty lock file must also leave its lock range untouched.
    with file_transaction(target):
        assert lock_path_for(target).stat().st_size == 0
