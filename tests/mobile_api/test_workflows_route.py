"""Private workflow draft projection through the actual mobile gateway."""

from pathlib import Path

import pytest
from flask import g

from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource
from rex.runtime.turn_engine import TurnEngine
from rex.workflow import Workflow, WorkflowStep
from tests.mobile_api.conftest import auth_header, create_user, login_tokens, paired_login_tokens

ROUTE = "/mobile/workflows"


@pytest.fixture
def drafts_root(tmp_path, monkeypatch):
    path = tmp_path / "private"
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(path))
    return path


def _pair(client, name, scope="workflows.read"):
    owner = create_user(name, "correct-horse")
    tokens = paired_login_tokens(client, name, "correct-horse", scopes=[scope])
    return owner, auth_header(tokens["access_token"])


def _draft(owner: str, title: str) -> Workflow:
    context = TurnContext.create(
        source=TurnSource.ELECTRON,
        scope=TurnScope.USER,
        user_id=owner,
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permissions"),
    )
    plan = Workflow(title=title, steps=[WorkflowStep(description="Private step")])
    return TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))


def test_only_owned_draft_summaries_are_returned(client, drafts_root):
    alice, headers = _pair(client, "alice")
    bob, bob_headers = _pair(client, "bob")
    assert client.get(ROUTE, headers=headers).get_json() == {"workflows": [], "next_cursor": None}
    assert not drafts_root.exists()
    draft = _draft(alice, "Check backup")
    other = _draft(bob, "Bob's draft")
    folder = Path(drafts_root) / alice / "workflows"
    Workflow(title="Unowned legacy workflow").save(folder)
    Workflow.record_path(other.workflow_id, folder).write_text(other.model_dump_json(), "utf-8")
    response = client.get(ROUTE, headers=headers, query_string={"user_id": bob})
    assert response.status_code == 200
    assert response.get_json() == {
        "workflows": [{"id": draft.workflow_id, "title": "Check backup", "status": "draft"}],
        "next_cursor": None,
    }
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Vary"] == "Authorization"
    assert (
        client.get(ROUTE, headers=bob_headers).get_json()["workflows"][0]["id"] == other.workflow_id
    )
    assert client.post(ROUTE, headers=headers).status_code == 405


def test_draft_pages_are_bound_to_the_grant(client, drafts_root):
    alice, headers = _pair(client, "alice")
    _, other_headers = _pair(client, "bob")
    for title in ("One", "Two", "Three"):
        _draft(alice, title)
    new_tokens = paired_login_tokens(client, "alice", "correct-horse", scopes=["workflows.read"])
    same_owner_headers = auth_header(new_tokens["access_token"])
    first = client.get(ROUTE, headers=headers, query_string={"limit": 1}).get_json()
    cursor = first["next_cursor"]
    assert cursor
    second = client.get(ROUTE, headers=headers, query_string={"cursor": cursor}).get_json()
    rows = first["workflows"] + second["workflows"]
    assert len(rows) == 3
    assert {row["title"] for row in rows} == {"One", "Two", "Three"}
    assert second["next_cursor"] is None
    for denied_headers in (other_headers, same_owner_headers):
        assert (
            client.get(ROUTE, headers=denied_headers, query_string={"cursor": cursor}).status_code
            == 400
        )
    for query in ({"limit": 51}, {"cursor": "x" * 257}, {"cursor": cursor + "x"}):
        assert client.get(ROUTE, headers=headers, query_string=query).status_code == 400


@pytest.mark.parametrize("storage_failure", [False, True])
def test_draft_reads_require_live_grant(
    client, services, drafts_root, monkeypatch, storage_failure
):
    _pair(client, "alice", "tasks.read")
    bootstrap = auth_header(login_tokens(client, "alice", "correct-horse")["access_token"])
    no_scope = auth_header(
        paired_login_tokens(client, "alice", "correct-horse", scopes=["tasks.read"])["access_token"]
    )
    owner, headers = _pair(client, "bob")
    _draft(owner, "Private title")
    read = Workflow.list_owned_drafts
    owners = []

    def read_then_revoke(**kwargs):
        owners.append(kwargs["actor_user_id"])
        drafts = read(**kwargs)
        services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
        if storage_failure:
            raise OSError("Private path unavailable")
        return drafts

    monkeypatch.setattr(Workflow, "list_owned_drafts", read_then_revoke)
    assert client.get(ROUTE).status_code == 401
    assert client.get(ROUTE, headers=bootstrap).status_code == 403
    assert client.get(ROUTE, headers=no_scope).status_code == 403
    assert not owners
    denied = client.get(ROUTE, headers=headers)
    assert owners == [owner]
    assert denied.status_code == 401
    assert b"Private title" not in denied.data


@pytest.mark.parametrize("invalid_directory", [True, False])
def test_draft_store_outage_is_not_an_empty_page(client, drafts_root, invalid_directory, caplog):
    owner, headers = _pair(client, "alice")
    directory = drafts_root / owner / "workflows"
    directory.mkdir(parents=True)
    if invalid_directory:
        directory.rmdir()
        directory.write_text("not a directory", encoding="utf-8")
    else:
        (directory / "wf_000000000001.json").write_text("private malformed draft", encoding="utf-8")
    response = client.get(ROUTE, headers=headers)
    assert response.status_code == 503
    assert response.get_json()["error"]["retryable"] is True
    assert "private malformed draft" not in caplog.text
