"""
Tests for the scheduler.

This test module supports BOTH scheduler variants that have appeared in the
codebase:

Variant A (legacy/simple persisted scheduler):
- Scheduler(storage_path=Path, now_func=callable)
- register_handler(name, handler)
- add_job(name, interval_seconds, handler_name, ...)
- run_job(job_id, manual=True/False)
- run_due_jobs()
- get_job(job_id) -> JobDefinition with last_run_at/next_run_at

Variant B (newer/background scheduler with pydantic jobs):
- Scheduler(jobs_file=Path)
- ScheduledJob model
- register_callback(name, callback)
- add_job(job_id, name, schedule="interval:seconds", ...)
- run_job(job_id, force=False)
- start()/stop()
- persistence via jobs_file

The tests auto-detect which API is available at runtime and skip incompatible
tests. This keeps CI green while implementations converge.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from rex.scheduler import AGENT_MONITOR_CALLBACK, AgentMonitorBinding, Scheduler


@pytest.mark.parametrize(
    "contents",
    [
        b"private canary: invalid json",
        b'{"jobs": "private canary"}',
        b'["private canary"]',
        b'[{"id": "private canary"}, {"job_id": "private canary"}]',
    ],
)
def test_scheduler_refuses_unreadable_snapshots_without_exposing_contents(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, contents: bytes
) -> None:
    path = tmp_path / "jobs.json"
    path.write_bytes(contents)

    with pytest.raises(OSError, match="Could not read scheduled jobs"):
        Scheduler(jobs_file=path)

    assert path.read_bytes() == contents
    assert "private canary" not in caplog.text


def test_scheduler_reads_legacy_jobs_without_writing_the_store(tmp_path: Path) -> None:
    path = tmp_path / "new-store" / "jobs.json"
    assert Scheduler(jobs_file=path).list_jobs() == []
    assert not path.exists()

    content = b'{"jobs": [{"id": "legacy", "interval_seconds": 60, "handler_name": "read"}]}'
    path.write_bytes(content)
    (job,) = Scheduler(jobs_file=path).list_jobs()
    assert (job.job_id, job.schedule, job.callback_name) == ("legacy", "interval:60", "read")
    assert path.read_bytes() == content


@pytest.mark.parametrize("operation", ["add", "replace", "remove", "update", "reschedule"])
def test_scheduler_management_reports_failed_writes_without_changing_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from rex import scheduler as scheduler_module

    path = tmp_path / "jobs.json"
    scheduler = Scheduler(jobs_file=path)
    original_job = scheduler.add_job(job_id="existing", name="Original")
    before_job = original_job.to_dict()
    before_file = path.read_bytes()

    def refuse_write(_path, _content):
        raise OSError("private failure path")

    mutations = {
        "add": lambda: scheduler.add_job(job_id="new", name="Added"),
        "replace": lambda: scheduler.add_job(job_id="existing", name="Replaced"),
        "remove": lambda: scheduler.remove_job("existing"),
        "update": lambda: scheduler.update_job("existing", name="Edited", enabled=False),
        "reschedule": lambda: scheduler.update_next_run("existing"),
    }
    monkeypatch.setattr(scheduler_module, "atomic_write_text", refuse_write)
    with pytest.raises(OSError, match="Could not save scheduled jobs"):
        mutations[operation]()
    assert scheduler.get_job("new") is None
    assert scheduler.get_job("existing") is original_job
    assert original_job.to_dict() == before_job
    assert path.read_bytes() == before_file


def test_desktop_task_bridge_returns_safe_failure_when_scheduler_cannot_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import rex_tasks_bridge
    from rex import scheduler as scheduler_module

    scheduler = Scheduler(jobs_file=tmp_path / "jobs.json")

    def refuse_write(_path, _content):
        raise OSError("private failure path")

    monkeypatch.setattr(scheduler_module, "get_scheduler", lambda: scheduler)
    monkeypatch.setattr(scheduler_module, "atomic_write_text", refuse_write)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps({"command": "save", "user": "james", "data_scope": "private", "task": {}})
        ),
    )
    rex_tasks_bridge.main()
    assert json.loads(capsys.readouterr().out) == {
        "ok": False,
        "error": "Could not save scheduled jobs.",
    }


def test_default_scheduler_uses_the_same_runtime_store_across_working_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / "runtime"
    other_process_directory = tmp_path / "other-process"
    other_process_directory.mkdir()
    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("REX_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    writer = Scheduler()
    writer.add_job(job_id="task-1", name="Review backup")

    monkeypatch.chdir(other_process_directory)
    reader = Scheduler()
    assert reader.jobs_file == runtime / "data" / "scheduler" / "jobs.json"
    assert [job.job_id for job in reader.list_jobs()] == ["task-1"]
    assert not (other_process_directory / "data").exists()


def test_default_scheduler_honors_the_shared_data_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASKREX_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("REX_DATA_DIR", str(tmp_path / "shared-data"))

    assert Scheduler().jobs_file == tmp_path / "shared-data" / "scheduler" / "jobs.json"
    assert not (tmp_path / "runtime").exists()


def test_scheduler_preserves_independent_edits_from_stale_instances(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    first = Scheduler(path)
    second = Scheduler(path)
    first.add_job(job_id="first", name="First")
    second.add_job(job_id="second", name="Second")

    assert first.remove_job("first") is True
    assert [job.job_id for job in second.list_jobs()] == ["second"]
    assert [job.job_id for job in Scheduler(path).list_jobs()] == ["second"]


def test_scheduler_dispatch_keeps_concurrent_process_edits_and_claims_once(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    now = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
    scheduler = Scheduler(path, now_func=lambda: now)
    scheduler.add_job(job_id="due", name="Original", schedule="interval:60", callback_name="run")
    now += timedelta(minutes=1)
    child = []

    def callback(_job):
        child.append(
            subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    """from datetime import datetime
from pathlib import Path
import sys
from rex.scheduler import Scheduler

scheduler = Scheduler(Path(sys.argv[1]), now_func=lambda: datetime.fromisoformat(sys.argv[2]))
scheduler.update_job('due', name='Edited while running')
scheduler.add_job(job_id='unrelated', name='Keep me')
scheduler.register_callback('run', lambda job: None)
print(scheduler.run_due_jobs())
""",
                    str(path),
                    now.isoformat(),
                ],
                text=True,
                timeout=15,
            ).strip()
        )

    scheduler.register_callback("run", callback)
    assert scheduler.run_due_jobs() == ["due"]
    assert child == ["[]"]
    stored = Scheduler(path, now_func=lambda: now)
    due = stored.get_job("due")
    unrelated = stored.get_job("unrelated")
    assert due is not None and due.name == "Edited while running" and due.run_count == 1
    assert unrelated is not None and unrelated.name == "Keep me"
    assert stored.run_due_jobs() == []


def test_scheduler_does_not_replay_after_failed_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rex import scheduler as scheduler_module

    path = tmp_path / "jobs.json"
    now = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
    scheduler = Scheduler(path, now_func=lambda: now)
    scheduler.add_job(job_id="due", name="Task", schedule="interval:60", callback_name="run")
    now += timedelta(minutes=1)
    calls = []

    def refuse_write(_path, _content):
        raise OSError("synthetic replacement failure")

    def run(job):
        calls.append(job.next_run)
        patch.setattr(scheduler_module, "atomic_write_text", refuse_write)

    scheduler.register_callback("run", run)
    with monkeypatch.context() as patch:
        assert scheduler.run_due_jobs() == []
        metrics = scheduler.get_metrics()
        assert metrics["successful_runs"] == 0
        assert metrics["interrupted_runs"] == 1

    restarted = Scheduler(path, now_func=lambda: now)
    restarted.register_callback("run", lambda job: calls.append(job.next_run))
    assert restarted.run_due_jobs() == []
    assert calls == [now]
    stored = restarted.get_job("due")
    assert stored is not None
    assert stored.last_interrupted_at == now
    assert stored.last_run_at is None
    assert stored.run_count == 0
    assert stored.next_run == now + timedelta(minutes=1)
    now += timedelta(minutes=1)
    assert restarted.run_due_jobs() == ["due"]
    assert len(calls) == 2


@pytest.mark.parametrize("remove", [False, True])
def test_scheduler_preserves_legacy_dispatch_without_counting_retired_occurrence_as_success(
    tmp_path: Path, remove: bool
) -> None:
    path = tmp_path / "jobs.json"
    now = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
    scheduler = Scheduler(path, now_func=lambda: now)
    editor = Scheduler(path, now_func=lambda: now)
    scheduler.add_job(job_id="due", name="Original", schedule="interval:60", callback_name="run")
    now += timedelta(minutes=1)

    def retire_occurrence(_job):
        if remove:
            assert editor.remove_job("due")
        else:
            assert editor.update_job("due", schedule="interval:120") is not None

    scheduler.register_callback("run", retire_occurrence)
    assert scheduler.run_due_jobs() == ["due"]
    current = editor.get_job("due")
    if remove:
        assert current is None
    else:
        assert current is not None
        assert current.next_run == now + timedelta(minutes=2)
        assert current.run_count == 0
    metrics = scheduler.get_metrics()
    assert metrics["successful_runs"] == 0
    assert metrics["interrupted_runs"] == 1


def test_scheduler_settles_a_paused_monitor_without_reporting_success(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    now = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
    scheduler = Scheduler(path, now_func=lambda: now)
    editor = Scheduler(path, now_func=lambda: now)
    job = scheduler.add_agent_monitor(
        AgentMonitorBinding("alice", "monitor", "workspace", "a" * 64),
        name="Synthetic monitor",
        interval_seconds=3600,
        check_registration=lambda: True,
    )
    assert job is not None
    now += timedelta(hours=1)

    def pause_occurrence(_job):
        assert editor.update_job(job.job_id, enabled=False) is not None

    scheduler.register_callback(AGENT_MONITOR_CALLBACK, pause_occurrence)
    assert scheduler.run_due_jobs(agent_monitors_only=True) == []
    current = editor.get_job(job.job_id)
    assert current is not None and not current.enabled
    assert current.last_interrupted_at == now
    assert current.last_run_at is None
    assert scheduler.get_metrics()["successful_runs"] == 0


def test_scheduler_requires_a_persisted_claim_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rex import scheduler as scheduler_module

    path = tmp_path / "jobs.json"
    now = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
    scheduler = Scheduler(path, now_func=lambda: now)
    scheduler.add_job(job_id="due", name="Task", schedule="interval:60", callback_name="run")
    now += timedelta(minutes=1)
    calls = []
    scheduler.register_callback("run", lambda job: calls.append(job.next_run))

    def refuse_write(_path, _content):
        raise OSError("synthetic replacement failure")

    with monkeypatch.context() as patch:
        patch.setattr(scheduler_module, "atomic_write_text", refuse_write)
        with pytest.raises(OSError, match="Could not save scheduled jobs"):
            scheduler.run_due_jobs()
    assert calls == []
    assert scheduler.run_due_jobs() == ["due"]
    assert calls == [now]


def test_scheduler_recovers_an_interrupted_child_process_without_replaying(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    now = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
    scheduler = Scheduler(path, now_func=lambda: now)
    scheduler.add_job(job_id="due", name="Task", schedule="interval:60", callback_name="run")
    now += timedelta(minutes=1)

    stopped = subprocess.run(
        [
            sys.executable,
            "-c",
            """from datetime import datetime
import os
from pathlib import Path
import sys
from rex.scheduler import Scheduler

scheduler = Scheduler(Path(sys.argv[1]), now_func=lambda: datetime.fromisoformat(sys.argv[2]))
scheduler.register_callback('run', lambda job: os._exit(17))
scheduler.run_due_jobs()
""",
            str(path),
            now.isoformat(),
        ],
        check=False,
        timeout=15,
    )
    assert stopped.returncode == 17
    calls = []
    scheduler.register_callback("run", lambda job: calls.append(job.job_id))
    assert scheduler.run_due_jobs() == []
    assert calls == []
    recovered = Scheduler(path).get_job("due")
    assert recovered is not None and recovered.last_interrupted_at == now
    assert recovered.next_run == now + timedelta(minutes=1)


def _has_attr(obj: Any, name: str) -> bool:
    return hasattr(obj, name)


def _scheduled_job_class():
    try:
        from rex.scheduler import ScheduledJob  # type: ignore

        return ScheduledJob
    except Exception:
        return None


def _is_variant_a() -> bool:
    """
    Detect legacy scheduler:
    - Scheduler accepts storage_path and/or now_func
    - has register_handler / run_due_jobs
    """
    try:
        # If init accepts these kwargs, this will work.
        _ = Scheduler(storage_path=Path("dummy.json"), now_func=lambda: datetime.now(UTC))  # type: ignore[call-arg]
        return True
    except TypeError:
        return False
    except Exception:
        # It accepted the signature but failed for other reasons (unlikely).
        return True


def _is_variant_b() -> bool:
    """
    Detect newer scheduler:
    - Scheduler accepts jobs_file kwarg
    - has start/stop, register_callback, callbacks dict, etc.
    """
    try:
        _ = Scheduler(jobs_file=Path("dummy.json"))  # type: ignore[call-arg]
        return True
    except TypeError:
        return False
    except Exception:
        return True


# -------------------------------------------------------------------
# Variant A tests (legacy simple scheduler)
# -------------------------------------------------------------------


@pytest.mark.skipif(
    not _is_variant_a(),
    reason="Legacy Scheduler(storage_path, now_func) API not available in this build.",
)
def test_scheduler_persistence_and_manual_run(tmp_path: Path) -> None:
    now = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    storage = tmp_path / "jobs.json"
    calls: list[str] = []

    scheduler = Scheduler(storage_path=storage, now_func=lambda: now)  # type: ignore[call-arg]
    scheduler.register_handler("test_handler", lambda job: calls.append(job.job_id))  # type: ignore[attr-defined]
    job = scheduler.add_job("Test job", 60, "test_handler")  # type: ignore[attr-defined]

    assert job.next_run_at == now + timedelta(seconds=60)
    assert scheduler.run_job(job.job_id, manual=True) is True  # type: ignore[attr-defined]
    assert calls == [job.job_id]
    assert job.last_run_at == now

    scheduler_reload = Scheduler(storage_path=storage, now_func=lambda: now)  # type: ignore[call-arg]
    loaded = scheduler_reload.get_job(job.job_id)  # type: ignore[attr-defined]
    assert loaded is not None
    assert loaded.name == "Test job"
    assert loaded.last_run_at == now


@pytest.mark.skipif(
    not _is_variant_a(),
    reason="Legacy Scheduler(storage_path, now_func) API not available in this build.",
)
def test_scheduler_run_due_jobs(tmp_path: Path) -> None:
    now = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    later = now + timedelta(minutes=5)
    storage = tmp_path / "jobs.json"
    calls: list[str] = []

    scheduler = Scheduler(storage_path=storage, now_func=lambda: now)  # type: ignore[call-arg]
    scheduler.register_handler("test_handler", lambda job: calls.append(job.job_id))  # type: ignore[attr-defined]
    job = scheduler.add_job("Test due job", 60, "test_handler")  # type: ignore[attr-defined]

    scheduler_due = Scheduler(storage_path=storage, now_func=lambda: later)  # type: ignore[call-arg]
    scheduler_due.register_handler("test_handler", lambda j: calls.append(j.job_id))  # type: ignore[attr-defined]
    ran = scheduler_due.run_due_jobs()  # type: ignore[attr-defined]

    assert job.job_id in ran
    assert calls == [job.job_id]


# -------------------------------------------------------------------
# Variant B fixtures (newer scheduler)
# -------------------------------------------------------------------


@pytest.fixture
def temp_jobs_file(tmp_path: Path) -> Path:
    return tmp_path / "test_jobs.json"


@pytest.fixture
def scheduler(temp_jobs_file: Path) -> Scheduler:
    return Scheduler(jobs_file=temp_jobs_file)  # type: ignore[call-arg]


# -------------------------------------------------------------------
# Variant B tests (newer pydantic/background scheduler)
# -------------------------------------------------------------------


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_scheduler_initialization(temp_jobs_file: Path) -> None:
    s = Scheduler(jobs_file=temp_jobs_file)  # type: ignore[call-arg]
    assert getattr(s, "jobs", {}) == {}
    assert getattr(s, "jobs_file", None) == temp_jobs_file


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_add_job(scheduler: Scheduler) -> None:
    ScheduledJob = _scheduled_job_class()
    assert ScheduledJob is not None

    job = scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
        enabled=True,
    )

    assert isinstance(job, ScheduledJob)
    assert job.job_id == "test-job"
    assert job.name == "Test Job"
    assert job.schedule == "interval:60"
    assert job.enabled is True
    assert job.run_count == 0
    assert job.next_run > datetime.now()


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_add_job_with_callback(scheduler: Scheduler) -> None:
    def test_callback(job):
        return None

    scheduler.register_callback("test_cb", test_callback)  # type: ignore[attr-defined]

    job = scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job-cb",
        name="Test Job with Callback",
        schedule="interval:60",
        callback_name="test_cb",
    )

    assert job.callback_name == "test_cb"


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_add_job_with_workflow(scheduler: Scheduler) -> None:
    job = scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job-wf",
        name="Test Job with Workflow",
        schedule="interval:60",
        workflow_id="workflow-123",
    )
    assert job.workflow_id == "workflow-123"


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_remove_job(scheduler: Scheduler) -> None:
    scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
    )

    assert scheduler.remove_job("test-job") is True  # type: ignore[attr-defined]
    assert scheduler.get_job("test-job") is None  # type: ignore[attr-defined]
    assert scheduler.remove_job("non-existent") is False  # type: ignore[attr-defined]


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_list_jobs(scheduler: Scheduler) -> None:
    scheduler.add_job(job_id="job1", name="Job 1", schedule="interval:60")  # type: ignore[attr-defined]
    scheduler.add_job(job_id="job2", name="Job 2", schedule="interval:120")  # type: ignore[attr-defined]

    jobs = scheduler.list_jobs()  # type: ignore[attr-defined]
    assert len(jobs) == 2
    assert {job.job_id for job in jobs} == {"job1", "job2"}


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_get_job(scheduler: Scheduler) -> None:
    scheduler.add_job(job_id="test-job", name="Test Job", schedule="interval:60")  # type: ignore[attr-defined]
    job = scheduler.get_job("test-job")  # type: ignore[attr-defined]
    assert job is not None
    assert job.job_id == "test-job"
    assert scheduler.get_job("non-existent") is None  # type: ignore[attr-defined]


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_update_job(scheduler: Scheduler) -> None:
    scheduler.add_job(job_id="test-job", name="Test Job", schedule="interval:60")  # type: ignore[attr-defined]
    updated = scheduler.update_job("test-job", name="Updated Job", enabled=False)  # type: ignore[attr-defined]
    assert updated is not None
    assert updated.name == "Updated Job"
    assert updated.enabled is False
    assert scheduler.update_job("non-existent", name="Foo") is None  # type: ignore[attr-defined]


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_run_job_with_callback(scheduler: Scheduler) -> None:
    executed: list[str] = []

    def test_callback(job):
        executed.append(job.job_id)

    scheduler.register_callback("test_cb", test_callback)  # type: ignore[attr-defined]

    job = scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
        callback_name="test_cb",
    )

    initial_run_count = job.run_count
    initial_next_run = job.next_run

    result = scheduler.run_job("test-job")  # type: ignore[attr-defined]
    assert result is True
    assert "test-job" in executed

    job2 = scheduler.get_job("test-job")  # type: ignore[attr-defined]
    assert job2 is not None
    assert job2.run_count == initial_run_count + 1
    assert job2.next_run > initial_next_run


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_run_job_disabled(scheduler: Scheduler) -> None:
    executed: list[str] = []

    def test_callback(job):
        executed.append(job.job_id)

    scheduler.register_callback("test_cb", test_callback)  # type: ignore[attr-defined]
    scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
        callback_name="test_cb",
        enabled=False,
    )

    assert scheduler.run_job("test-job", force=False) is False  # type: ignore[attr-defined]
    assert len(executed) == 0

    assert scheduler.run_job("test-job", force=True) is True  # type: ignore[attr-defined]
    assert len(executed) == 1


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_run_job_max_runs(scheduler: Scheduler) -> None:
    executed: list[str] = []

    def test_callback(job):
        executed.append(job.job_id)

    scheduler.register_callback("test_cb", test_callback)  # type: ignore[attr-defined]
    scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
        callback_name="test_cb",
        max_runs=2,
    )

    assert scheduler.run_job("test-job") is True  # type: ignore[attr-defined]
    assert scheduler.run_job("test-job") is True  # type: ignore[attr-defined]
    assert scheduler.run_job("test-job", force=False) is False  # type: ignore[attr-defined]
    assert scheduler.run_job("test-job", force=True) is True  # type: ignore[attr-defined]
    assert len(executed) == 3


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_run_due_jobs_idempotent(temp_jobs_file: Path) -> None:
    now = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    executed: list[str] = []

    scheduler = Scheduler(jobs_file=temp_jobs_file, now_func=lambda: now)  # type: ignore[call-arg]

    def test_callback(job):
        executed.append(job.job_id)

    scheduler.register_callback("test_cb", test_callback)  # type: ignore[attr-defined]
    job = scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
        callback_name="test_cb",
    )

    job.next_run = now
    scheduler.run_due_jobs()  # type: ignore[attr-defined]
    scheduler.run_due_jobs()  # type: ignore[attr-defined]

    assert executed == [job.job_id]


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_calculate_next_run(scheduler: Scheduler) -> None:
    now = datetime.now()

    next_run = scheduler._calculate_next_run("interval:60", from_time=now)  # type: ignore[attr-defined]
    expected = now + timedelta(seconds=60)
    assert abs((next_run - expected).total_seconds()) < 1

    next_run = scheduler._calculate_next_run("interval:3600", from_time=now)  # type: ignore[attr-defined]
    expected = now + timedelta(seconds=3600)
    assert abs((next_run - expected).total_seconds()) < 1


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_update_next_run(scheduler: Scheduler) -> None:
    job = scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
    )

    initial_next_run = job.next_run
    time.sleep(0.1)

    scheduler.update_next_run("test-job")  # type: ignore[attr-defined]
    job2 = scheduler.get_job("test-job")  # type: ignore[attr-defined]
    assert job2 is not None
    assert job2.next_run > initial_next_run


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_persistence(scheduler: Scheduler, temp_jobs_file: Path) -> None:
    scheduler.add_job(job_id="job1", name="Job 1", schedule="interval:60", enabled=True)  # type: ignore[attr-defined]
    scheduler.add_job(job_id="job2", name="Job 2", schedule="interval:120", enabled=False)  # type: ignore[attr-defined]

    scheduler2 = Scheduler(jobs_file=temp_jobs_file)  # type: ignore[call-arg]
    jobs = scheduler2.list_jobs()  # type: ignore[attr-defined]
    assert len(jobs) == 2

    job1 = scheduler2.get_job("job1")  # type: ignore[attr-defined]
    assert job1 is not None
    assert job1.name == "Job 1"
    assert job1.enabled is True

    job2 = scheduler2.get_job("job2")  # type: ignore[attr-defined]
    assert job2 is not None
    assert job2.name == "Job 2"
    assert job2.enabled is False


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_scheduler_start_stop(scheduler: Scheduler) -> None:
    scheduler.start()  # type: ignore[attr-defined]
    assert getattr(scheduler, "_running", False) is True
    assert getattr(scheduler, "_thread", None) is not None

    scheduler.stop()  # type: ignore[attr-defined]
    assert getattr(scheduler, "_running", True) is False


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_scheduled_execution(scheduler: Scheduler) -> None:
    executed: list[str] = []

    def test_callback(job):
        executed.append(job.job_id)

    scheduler.register_callback("test_cb", test_callback)  # type: ignore[attr-defined]
    scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:2",
        callback_name="test_cb",
    )

    job = scheduler.get_job("test-job")  # type: ignore[attr-defined]
    assert job is not None
    job.next_run = datetime.now() - timedelta(seconds=1)
    scheduler._save_jobs()  # type: ignore[attr-defined]

    scheduler.start()  # type: ignore[attr-defined]
    time.sleep(3)
    scheduler.stop()  # type: ignore[attr-defined]

    assert "test-job" in executed


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_run_job_nonexistent(scheduler: Scheduler) -> None:
    result = scheduler.run_job("non-existent")  # type: ignore[attr-defined]
    assert result is False


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_register_callback(scheduler: Scheduler) -> None:
    def callback1(job):
        return None

    def callback2(job):
        return None

    scheduler.register_callback("cb1", callback1)  # type: ignore[attr-defined]
    scheduler.register_callback("cb2", callback2)  # type: ignore[attr-defined]

    callbacks = getattr(scheduler, "callbacks", {})
    assert "cb1" in callbacks
    assert "cb2" in callbacks


@pytest.mark.skipif(
    not _is_variant_b(),
    reason="Newer Scheduler(jobs_file=...) API not available in this build.",
)
def test_job_with_metadata(scheduler: Scheduler) -> None:
    metadata = {"key1": "value1", "key2": 123}

    job = scheduler.add_job(  # type: ignore[attr-defined]
        job_id="test-job",
        name="Test Job",
        schedule="interval:60",
        metadata=metadata,
    )

    assert job.metadata == metadata
