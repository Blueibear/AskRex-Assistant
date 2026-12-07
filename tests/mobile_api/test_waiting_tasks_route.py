"""Paired, read-only summaries of exact owner-scoped workflow reviews."""

import pytest
from flask import g

from rex.contracts import ToolCall
from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource
from rex.runtime.turn_engine import TurnEngine
from rex.workflow import Workflow, WorkflowApproval, WorkflowStep
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens

ROUTE = "/mobile/tasks?type=waiting"
APPROVALS = "/mobile/approvals"
SCOPES = ["tasks.read", "approvals.read"]


@pytest.fixture
def store(tmp_path, monkeypatch):
    root = tmp_path / "users"
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(root))
    return root


def _pair(client, name, scopes=SCOPES):
    owner = create_user(name, "correct-horse")
    tokens = paired_login_tokens(client, name, "correct-horse", scopes=scopes)
    return owner, auth_header(tokens["access_token"])


def _review(owner, title):
    context = TurnContext.create(
        source=TurnSource.ELECTRON,
        scope=TurnScope.USER,
        user_id=owner,
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permissions"),
    )
    step = WorkflowStep(
        description="Check status", tool_call=ToolCall(tool="status", args={"private": "canary"})
    )
    plan = Workflow(title=title, steps=[step])

    def save_review(_):
        draft = plan.save_owned_draft(context)
        return Workflow.request_owned_step_review(draft.workflow_id, step.step_id, context)

    return TurnEngine().execute(context, save_review)


@pytest.mark.parametrize(("route", "row_key"), [(ROUTE, "tasks"), (APPROVALS, "approvals")])
def test_reviews_are_current_read_only_and_owner_scoped(client, store, route, row_key):
    owner, headers = _pair(client, "alice")
    other, _ = _pair(client, "bob")
    assert client.get(route, headers=headers).get_json() == {row_key: [], "next_cursor": None}
    assert not store.exists()
    current = _review(owner, "Backup")
    stale = _review(owner, "Stale draft")
    foreign = _review(other, "Foreign draft")
    directory = store / owner / "approvals"
    (directory / f"{foreign.approval_id}.json").write_text(foreign.model_dump_json(), "utf-8")
    WorkflowApproval(
        approval_id="apr_" + "f" * 32,
        workflow_id=current.workflow_id,
        step_id=current.step_id,
    ).save(directory)
    draft_path = Workflow.record_path(stale.workflow_id, store / owner / "workflows")
    draft = Workflow.model_validate_json(draft_path.read_text("utf-8"))
    draft.steps[0].description = "Changed step"
    draft_path.write_text(draft.model_dump_json(), "utf-8")

    separator = "&" if "?" in route else "?"
    response = client.get(f"{route}{separator}user_id={other}", headers=headers)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Vary"] == "Authorization"
    assert response.get_json() == {
        row_key: [
            {
                "id": current.approval_id,
                "workflow_name": "Backup",
                "step": "Check status",
                "waiting_since": current.requested_at.isoformat().replace("+00:00", "Z"),
            }
        ],
        "next_cursor": None,
    }
    assert client.post(route, headers=headers).status_code == 405


def test_waiting_cursors_and_explicit_read_grants(client, store):
    owner, headers = _pair(client, "alice")
    _, foreign = _pair(client, "bob")
    for title in ("First", "Second"):
        _review(owner, title)
    first = client.get(ROUTE + "&limit=1", headers=headers).get_json()
    cursor = first["next_cursor"]
    assert cursor
    second = client.get(ROUTE + "&cursor=" + cursor, headers=headers).get_json()
    assert {row["workflow_name"] for row in first["tasks"] + second["tasks"]} == {"First", "Second"}
    assert second["next_cursor"] is None
    assert client.get(ROUTE + "&cursor=" + cursor, headers=foreign).status_code == 400
    other_grant = paired_login_tokens(client, "alice", "correct-horse", scopes=SCOPES)
    other_headers = auth_header(other_grant["access_token"])
    assert client.get(ROUTE + "&cursor=" + cursor, headers=other_headers).status_code == 400
    assert client.get("/mobile/tasks?cursor=" + cursor, headers=headers).status_code == 400
    assert client.get(ROUTE + "&limit=51", headers=headers).status_code == 400
    assert client.get(ROUTE).status_code == 401
    bootstrap = login_tokens(client, "alice", "correct-horse")
    assert client.get(ROUTE, headers=auth_header(bootstrap["access_token"])).status_code == 403
    for scope in ("tasks.read", "approvals.read", "approvals.respond"):
        tokens = paired_login_tokens(client, "alice", "correct-horse", scopes=[scope])
        assert client.get(ROUTE, headers=auth_header(tokens["access_token"])).status_code == 403


def test_inbox_requires_its_own_scope_and_cursor(client, store):
    owner, headers = _pair(client, "alice", ["approvals.read"])
    _, foreign = _pair(client, "bob", ["approvals.read"])
    for title in ("First", "Second"):
        _review(owner, title)
    first = client.get(APPROVALS + "?limit=1", headers=headers).get_json()
    cursor = first["next_cursor"]
    assert cursor
    second = client.get(APPROVALS, query_string={"cursor": cursor}, headers=headers).get_json()
    assert {row["workflow_name"] for row in first["approvals"] + second["approvals"]} == {
        "First",
        "Second",
    }
    assert second["next_cursor"] is None
    assert (
        client.get(APPROVALS, query_string={"cursor": cursor}, headers=foreign).status_code == 400
    )
    tokens = paired_login_tokens(client, "alice", "correct-horse", scopes=SCOPES)
    other_grant = auth_header(tokens["access_token"])
    assert (
        client.get(APPROVALS, query_string={"cursor": cursor}, headers=other_grant).status_code
        == 400
    )
    waiting = client.get(ROUTE + "&limit=1", headers=other_grant).get_json()
    assert (
        client.get(
            APPROVALS, query_string={"cursor": waiting["next_cursor"]}, headers=other_grant
        ).status_code
        == 400
    )
    assert client.get(ROUTE, headers=headers).status_code == 403
    assert client.get(APPROVALS + "?limit=51", headers=headers).status_code == 400
    assert client.get(APPROVALS).status_code == 401
    for tokens in (
        login_tokens(client, "alice", "correct-horse"),
        paired_login_tokens(client, "alice", "correct-horse", scopes=["tasks.read"]),
        paired_login_tokens(client, "alice", "correct-horse", scopes=["approvals.respond"]),
    ):
        assert client.get(APPROVALS, headers=auth_header(tokens["access_token"])).status_code == 403


@pytest.mark.parametrize("route", [ROUTE, APPROVALS])
@pytest.mark.parametrize("fails", [False, True])
def test_review_delivery_rechecks_the_session(client, services, store, monkeypatch, fails, route):
    owner, headers = _pair(client, "alice")
    _review(owner, "Private draft title")
    read = Workflow.list_owned_step_reviews

    def read_then_revoke(**kwargs):
        page = read(**kwargs)
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        if fails:
            raise OSError("Private path canary")
        return page

    monkeypatch.setattr(Workflow, "list_owned_step_reviews", read_then_revoke)
    response = client.get(route, headers=headers)
    assert response.status_code == 401
    assert b"Private" not in response.data


@pytest.mark.parametrize("route", [ROUTE, APPROVALS])
def test_review_store_failure_is_retryable(client, store, caplog, route):
    owner, headers = _pair(client, "alice")
    review = _review(owner, "Backup")
    (store / owner / "approvals" / f"{review.approval_id}.json").write_text(
        "private canary", "utf-8"
    )
    response = client.get(route, headers=headers)
    assert response.status_code == 503
    assert response.get_json()["error"]["retryable"] is True
    assert "private canary" not in caplog.text
