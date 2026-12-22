"""Paired scheduled-task read authorization, pagination, and projection."""

import json
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest
from flask import g

from rex.planner import Planner
from rex.proactivity.unattended import QuietHours, UnattendedAuthority
from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import ScheduledLightBinding, ScheduledLightRegistration, Scheduler
from rex.workflow import Workflow
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens

_ROUTE = "/mobile/tasks"
_DUE = datetime(2026, 11, 28, 17, tzinfo=UTC)


def _paired(client, name, scope="tasks.read"):
    owner = create_user(name, "correct-horse")
    tokens = paired_login_tokens(client, name, "correct-horse", scopes=[scope])
    return owner, auth_header(tokens["access_token"])


@pytest.fixture
def scheduler(tmp_path, services):
    services.scheduler_jobs_path = tmp_path / "jobs.json"
    return Scheduler(services.scheduler_jobs_path, now_func=lambda: _DUE - timedelta(hours=1))


def _add(scheduler, job_id, owner, scope="private", **overrides):
    fields = {
        "job_id": job_id,
        "name": job_id,
        "metadata": {"owner_user_id": owner, "data_scope": scope, "prompt": "private payload"},
        "callback_name": "internal-handler",
    }
    fields.update(overrides)
    return scheduler.add_job(**fields)


def test_tasks_expose_only_current_private_summary(client, scheduler):
    vectors = json.loads(Path(__file__).with_name("contract_vectors.json").read_text("utf-8"))
    contract = vectors["http"]["scheduled_tasks"]
    owner, headers = _paired(client, "alice", contract["required_scope"])
    other, _ = _paired(client, "bob")
    assert client.get(_ROUTE, headers=headers).get_json() == {"tasks": [], "next_cursor": None}
    assert not scheduler.jobs_file.exists()

    _add(scheduler, "task_fixture", owner, name="Check backup")
    _add(scheduler, "foreign", other)
    _add(scheduler, "unowned", None)
    _add(scheduler, "other-scope", owner, "household")
    response = client.get(contract["list_path"], headers=headers, query_string={"user_id": other})
    assert response.status_code == 200
    assert response.get_json() == contract["list_response"]
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Vary"] == "Authorization"
    assert client.post(_ROUTE, headers=headers).status_code == 405

    scheduler.update_job("task_fixture", enabled=False)
    saved = json.loads(scheduler.jobs_file.read_text("utf-8"))
    next(row for row in saved if row["job_id"] == "task_fixture")[
        "last_interrupted_at"
    ] = "2026-11-24T17:00:00-06:00"
    scheduler.jobs_file.write_text(json.dumps(saved), encoding="utf-8")
    task = client.get(_ROUTE, headers=headers).get_json()["tasks"][0]
    assert task == (
        contract["list_response"]["tasks"][0]
        | {"enabled": False, "scheduled_at": None, "last_interrupted_at": "2026-11-24T23:00:00Z"}
    )


def test_cursors_are_bounded_and_owner_bound(client, scheduler):
    owner, headers = _paired(client, "alice")
    _, other_headers = _paired(client, "bob")
    for job_id in ("one", "two", "three"):
        _add(scheduler, job_id, owner)
    cursor = None
    first = None
    names = set()
    for _ in range(3):
        query = {"limit": 1}
        if cursor:
            query["cursor"] = cursor
        response = client.get(_ROUTE, headers=headers, query_string=query)
        assert response.status_code == 200
        page = response.get_json()
        assert len(page["tasks"]) == 1
        names.add(page["tasks"][0]["name"])
        cursor = page["next_cursor"]
        first = first or cursor
    assert names == {"one", "two", "three"}
    assert cursor is None
    assert (
        client.get(_ROUTE, headers=other_headers, query_string={"cursor": first}).status_code == 400
    )
    for query in ({"cursor": f"{first}x"}, {"cursor": "x" * 257}, {"limit": 51}, {"type": "other"}):
        assert client.get(_ROUTE, headers=headers, query_string=query).status_code == 400
    waiting = client.get(f"{_ROUTE}?type=waiting", headers=headers)
    assert waiting.status_code == 403
    assert waiting.get_json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.parametrize("stop", ["expiry", "revocation", "pause", "last_occurrence", "review"])
def test_light_task_requires_current_consent_covering_its_next_run(
    client, scheduler, monkeypatch, stop
):
    owner, headers = _paired(client, "alice")
    clock = [_DUE - timedelta(hours=1)]
    authority = UnattendedAuthority(clock=lambda: clock[0])
    monkeypatch.setattr("rex.proactivity.unattended.UnattendedAuthority", lambda: authority)
    monkeypatch.setattr("rex.scheduler._utc_now", lambda: clock[0])

    def desktop_turn():
        return TurnContext.create(
            user_id=owner,
            scope=TurnScope.USER,
            source=TurnSource.ELECTRON,
            device_id=None,
            response_mode="screen",
            authorization=AuthorizationSnapshotRef("policy", "permissions"),
        )

    plan = Workflow(
        title="Reading light", steps=[Planner.light_power_draft_step("light.reading", "on")]
    )
    context = desktop_turn()
    draft = TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))
    step = draft.steps[0]
    context = desktop_turn()
    review = TurnEngine().execute(
        context,
        lambda _: Workflow.request_owned_step_review(draft.workflow_id, step.step_id, context),
    )
    context = desktop_turn()
    digest = step.approval_digest()
    TurnEngine().execute(
        context,
        lambda _: Workflow.record_owned_step_review_decision(
            review.approval_id, context, expected_digest=digest, decision="approved"
        ),
    )
    binding = ScheduledLightBinding(review.approval_id, digest, _DUE, 3600, "3" * 64)
    grant = authority.grant_scheduled_light(
        owner_user_id=owner,
        actor_user_id=owner,
        binding_digest=binding.digest(),
        first_run=_DUE,
        require_current_consent=lambda: None,
    )
    job = scheduler.add_scheduled_light(
        ScheduledLightRegistration(owner, grant.grant_id, binding),
        check_registration=lambda: True,
    )
    assert job is not None

    def listed():
        response = client.get(_ROUTE, headers=headers)
        assert response.status_code == 200
        return response.get_json()["tasks"][0]

    assert listed()["enabled"] is True
    clock[0] = _DUE + timedelta(minutes=1)
    assert listed()["scheduled_at"] == (_DUE + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    clock[0] = _DUE - timedelta(hours=1)
    authority.set_quiet_hours(
        owner_user_id=owner,
        actor_user_id=owner,
        quiet_hours=QuietHours(time(0), time(23, 59), "UTC"),
    )
    assert listed()["enabled"] is True
    if stop == "revocation":
        assert authority.revoke(owner_user_id=owner, grant_id=grant.grant_id, actor_user_id=owner)
    elif stop == "pause":
        assert authority.set_paused(owner_user_id=owner, actor_user_id=owner, paused=True)
    elif stop == "review":
        draft.title = "Replacement light draft"
        Workflow._owned_path(owner, draft.workflow_id).write_text(
            draft.model_dump_json(), encoding="utf-8"
        )
    elif stop == "last_occurrence":
        clock[0] = grant.expires_at - timedelta(minutes=30)
        assert listed()["enabled"] is False
        assert scheduler.get_job(job.job_id).next_run == _DUE
        restarted = Scheduler(scheduler.jobs_file, now_func=lambda: clock[0])
        restarted.register_scheduled_light_callback(
            lambda _: pytest.fail("Missed occurrences cannot dispatch"),
            check_admission=lambda _: True,
        )
        assert restarted.run_due_jobs(owner_automation_only=True) == []
        assert restarted.get_job(job.job_id).next_run == grant.expires_at
    else:
        clock[0] = grant.expires_at
    assert listed()["enabled"] is False
    assert listed()["scheduled_at"] is None
    assert scheduler.get_job(job.job_id).enabled is True


@pytest.mark.parametrize("read_fails", [False, True])
def test_no_grant_or_revocation_denies_private_rows(
    client, scheduler, services, monkeypatch, read_fails
):
    _, no_scope = _paired(client, "alice", "chat.send")
    bootstrap = auth_header(login_tokens(client, "alice", "correct-horse")["access_token"])
    owner, headers = _paired(client, "bob")
    _add(scheduler, "private task", owner)
    reads = []
    original = Scheduler.list_jobs

    def read_and_revoke(self):
        reads.append(True)
        jobs = original(self)
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        if read_fails:
            raise OSError("store unavailable")
        return jobs

    monkeypatch.setattr(Scheduler, "list_jobs", read_and_revoke)
    assert client.get(_ROUTE).status_code == 401
    assert client.get(_ROUTE, headers=bootstrap).status_code == 403
    assert client.get(_ROUTE, headers=no_scope).status_code == 403
    assert not reads
    response = client.get(_ROUTE, headers=headers)
    assert reads == [True]
    assert response.status_code == 401
    assert b"private task" not in response.data


def test_corrupt_store_returns_unavailable_without_repair(client, scheduler):
    _, headers = _paired(client, "alice")
    scheduler.jobs_file.write_bytes(b'{"jobs":[')
    response = client.get(_ROUTE, headers=headers)
    assert response.status_code == 503
    assert scheduler.jobs_file.read_bytes() == b'{"jobs":['
