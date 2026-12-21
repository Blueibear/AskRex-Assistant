"""Orphaned monitor runs are closed truthfully after their process ends.

A run is interrupted only when its holder process provably no longer exists.
Interrupted runs keep their claimed occurrence, so a scheduler replay still
cannot re-attempt possibly dispatched work.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rex.agents.run import AgentOccurrenceClaimed, AgentRunStatus, AgentRunStore, MonitorOccurrence
from rex.runtime.turn import ResponseMode
from tests.test_agent_run import OTHER, OWNER, _context, _definition

REPO_ROOT = Path(__file__).resolve().parents[1]
DUE = datetime(2026, 11, 22, 16, tzinfo=UTC)


def _automation_context(owner: str = OWNER):
    return replace(_context(owner), response_mode=ResponseMode.AUTOMATION)


def _start_monitor_run(store: AgentRunStore, trigger: str = "synthetic-monitor"):
    return store.start(
        _definition(),
        _automation_context(),
        workspace_scope="private-workspace",
        monitor_occurrence=MonitorOccurrence("schedule", trigger, DUE),
    )


def _status(store: AgentRunStore, run_id: str) -> AgentRunStatus:
    run = store.get(run_id, actor_user_id=OWNER, workspace_scope="private-workspace")
    assert run is not None
    return run.status


def test_live_holder_in_same_process_is_never_interrupted(tmp_path):
    first = AgentRunStore(root=tmp_path)
    second = AgentRunStore(root=tmp_path)
    run = _start_monitor_run(first)

    assert first.reconcile_interrupted(actor_user_id=OWNER) == ()
    assert second.reconcile_interrupted(actor_user_id=OWNER) == ()
    assert _status(second, run.run_id) is AgentRunStatus.RUNNING


def test_released_holder_run_becomes_interrupted_and_stays_claimed(tmp_path):
    crashed = AgentRunStore(root=tmp_path)
    run = _start_monitor_run(crashed)
    crashed.close()  # the process (and its OS lock) is gone

    recovered = AgentRunStore(root=tmp_path)
    interrupted = recovered.reconcile_interrupted(actor_user_id=OWNER)

    assert [r.run_id for r in interrupted] == [run.run_id]
    assert interrupted[0].status is AgentRunStatus.INTERRUPTED
    assert interrupted[0].duration_ms is None
    assert "holder" not in str(interrupted[0].audit_projection())
    # Idempotent and replay-safe: no second transition, no rerun, no new actions.
    assert recovered.reconcile_interrupted(actor_user_id=OWNER) == ()
    with pytest.raises(AgentOccurrenceClaimed):
        _start_monitor_run(recovered)
    with pytest.raises(PermissionError):
        recovered.record_action(run, "tool_" + "a" * 32)
    assert not (tmp_path / OWNER / "agents" / "holders" / f"{crashed.holder_id}.lock").exists()


def test_missing_holder_evidence_does_not_claim_a_run_interrupted(tmp_path):
    runner = AgentRunStore(root=tmp_path)
    run = _start_monitor_run(runner)
    runner.close()
    (tmp_path / OWNER / "agents" / "holders" / f"{runner.holder_id}.lock").unlink()
    verifier = AgentRunStore(root=tmp_path)
    assert verifier.reconcile_interrupted(actor_user_id=OWNER) == ()
    assert _status(verifier, run.run_id) is AgentRunStatus.RUNNING
    with pytest.raises(RuntimeError, match="closed to new runs"):
        _start_monitor_run(runner)


def test_reconciliation_rollback_keeps_the_holder_evidence(tmp_path, monkeypatch):
    runner = AgentRunStore(root=tmp_path)
    run = _start_monitor_run(runner)
    runner.close()
    verifier = AgentRunStore(root=tmp_path)

    def fail(_row):
        raise RuntimeError("cannot project run")

    with monkeypatch.context() as patch:
        patch.setattr(verifier, "_record", fail)
        with pytest.raises(RuntimeError, match="cannot project run"):
            verifier.reconcile_interrupted(actor_user_id=OWNER)
    assert (tmp_path / OWNER / "agents" / "holders" / f"{runner.holder_id}.lock").is_file()
    assert _status(verifier, run.run_id) is AgentRunStatus.RUNNING
    assert verifier.reconcile_interrupted(actor_user_id=OWNER)[0].run_id == run.run_id


def test_reconciliation_is_owner_scoped(tmp_path):
    crashed = AgentRunStore(root=tmp_path)
    run = _start_monitor_run(crashed)
    crashed.close()

    recovered = AgentRunStore(root=tmp_path)
    assert recovered.reconcile_interrupted(actor_user_id=OTHER) == ()
    assert _status(recovered, run.run_id) is AgentRunStatus.RUNNING
    with pytest.raises(ValueError):
        recovered.reconcile_interrupted(actor_user_id="../" + OWNER)


def test_pre_migration_running_rows_are_reconciled(tmp_path):
    store = AgentRunStore(root=tmp_path)
    run = _start_monitor_run(store)
    with store._connect(OWNER) as connection:
        connection.execute("UPDATE agent_runs SET holder_id = NULL WHERE run_id = ?", (run.run_id,))

    other = AgentRunStore(root=tmp_path)
    assert [r.run_id for r in other.reconcile_interrupted(actor_user_id=OWNER)] == [run.run_id]


def test_malformed_holder_identity_is_not_trusted_as_dead(tmp_path):
    store = AgentRunStore(root=tmp_path)
    run = _start_monitor_run(store)
    with store._connect(OWNER) as connection:
        connection.execute(
            "UPDATE agent_runs SET holder_id = '../../escape' WHERE run_id = ?", (run.run_id,)
        )
    assert AgentRunStore(root=tmp_path).reconcile_interrupted(actor_user_id=OWNER) == ()


async def test_scheduled_monitor_reconciles_once_before_admitting_and_fails_closed(tmp_path):
    import asyncio
    from datetime import timedelta

    from rex.proactivity.scheduled_monitor import ScheduledAgentMonitor
    from rex.scheduler import ScheduledJobDeferred, Scheduler

    now = DUE + timedelta(minutes=5)
    calls: list[str] = []
    observed = []
    with closing(AgentRunStore(root=tmp_path / "fixture")) as runs:
        completed = replace(
            _start_monitor_run(runs), status=AgentRunStatus.COMPLETED, duration_ms=1
        )

    class FakeRuntime:
        fail = True

        def reconcile_interrupted(self, owner, *, workspace_scope, require_current=None):
            assert workspace_scope == "private-workspace"
            assert require_current is None
            calls.append(f"reconcile:{owner}")
            if self.fail:
                raise OSError("journal unavailable")
            return ()

        async def invoke_unattended_monitor(self, *_args, **_kwargs):
            calls.append("invoke")
            return completed, "fixture status"

    runtime = FakeRuntime()
    scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=lambda: now)
    job = scheduler.add_job(
        job_id="synthetic-monitor",
        name="Synthetic monitor",
        schedule="interval:30",
        callback_name="agent_monitor",
    )
    job.next_run = DUE
    callback = ScheduledAgentMonitor(
        runtime,  # type: ignore[arg-type]
        core_loop=asyncio.get_running_loop(),
        job_id=job.job_id,
        agent_id="reporter-private",
        owner_user_id=OWNER,
        workspace_scope="private-workspace",
        clock=lambda: now,
        observe_result=observed.append,
    )
    with pytest.raises(ScheduledJobDeferred):
        await asyncio.to_thread(callback, job)
    assert calls == [f"reconcile:{OWNER}"]
    assert observed == []

    runtime.fail = False
    await asyncio.to_thread(callback, job)
    await asyncio.to_thread(callback, job)
    assert calls == [f"reconcile:{OWNER}"] * 2 + ["invoke", "invoke"]
    assert observed == [completed, completed]


_CHILD = textwrap.dedent("""
    import sys
    from dataclasses import replace
    from datetime import UTC, datetime
    from pathlib import Path
    sys.path.insert(0, sys.argv[2])
    from rex.agents.run import AgentRunStore, MonitorOccurrence
    from rex.runtime.turn import ResponseMode
    from tests.test_agent_run import _context, _definition
    store = AgentRunStore(root=Path(sys.argv[1]))
    run = store.start(
        _definition(),
        replace(_context(), response_mode=ResponseMode.AUTOMATION),
        workspace_scope="private-workspace",
        monitor_occurrence=MonitorOccurrence(
            "schedule", "child-monitor", datetime(2026, 11, 22, 16, tzinfo=UTC)
        ),
    )
    print(run.run_id, flush=True)
    sys.stdin.readline()
""")


def test_real_process_liveness_decides_interruption(tmp_path):
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(tmp_path), str(REPO_ROOT)],
        cwd=REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        run_id = child.stdout.readline().strip()
        assert len(run_id) == 32

        observer = AgentRunStore(root=tmp_path)
        assert observer.reconcile_interrupted(actor_user_id=OWNER) == ()
        assert _status(observer, run_id) is AgentRunStatus.RUNNING
    finally:
        child.kill()
        child.wait(timeout=30)

    # Windows can signal process exit before releasing its file locks.
    deadline = time.monotonic() + 3
    interrupted = observer.reconcile_interrupted(actor_user_id=OWNER)
    while not interrupted and time.monotonic() < deadline:
        time.sleep(0.02)
        interrupted = observer.reconcile_interrupted(actor_user_id=OWNER)
    assert [r.run_id for r in interrupted] == [run_id]
    assert _status(observer, run_id) is AgentRunStatus.INTERRUPTED
