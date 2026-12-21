"""GHX-01: the GitHub service enforces the authority before any network call."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from rex.audit import AuditLogger
from rex.credential_vault import InMemoryCredentialVault, generate_credential_ref
from rex.github_policy import (
    GitHubAuthority,
    GitHubGrant,
    GitHubOperation,
    GrantKind,
    RepositoryPolicy,
    agent_run_context,
)
from rex.github_service import (
    GitHubAuthorizationError,
    GitHubService,
    GitHubWriteUnverified,
    github_write_credential_account,
)
from rex.policy import PolicyDecision

REPO = "example-owner/rex-sample"


def _authority(
    *,
    permissions=None,
    expires_in=timedelta(minutes=30),
    revoked=False,
    credential_ref="vault:github/app/installation-1",
):
    grant = GitHubGrant(
        kind=GrantKind.APP_INSTALLATION,
        owner="example-owner",
        repositories=frozenset({REPO}),
        permissions=permissions
        or {"metadata": "read", "issues": "write", "contents": "write", "pull_requests": "write"},
        expires_at=datetime.now(UTC) + expires_in,
        credential_ref=credential_ref,
        revoked=revoked,
        rex_owner_user_id="alice",
    )
    policy = RepositoryPolicy(
        repository=REPO,
        allowed=frozenset(
            {
                GitHubOperation.READ,
                GitHubOperation.ISSUE_WRITE,
                GitHubOperation.CODE_WRITE,
                GitHubOperation.PR_WRITE,
            }
        ),
    )
    return GitHubAuthority((grant,), (policy,))


def _service(authority) -> GitHubService:
    service = GitHubService(authority=authority)
    service._policy_engine = MagicMock()
    service._policy_engine.decide.return_value = PolicyDecision(allowed=True, reason="fixture")
    service._audit_logger = MagicMock()
    # The token is looked up by the evaluated grant's credential reference.
    service._get_grant_token = lambda decision: (  # type: ignore[method-assign]
        "synthetic-test-token"
        if decision.credential_ref == "vault:github/app/installation-1"
        else ""
    )
    return service


def _no_network(*args, **kwargs):
    raise AssertionError("a denied operation must not reach the network")


@pytest.mark.parametrize(
    "authority_kwargs, reason",
    [
        ({"expires_in": timedelta(seconds=-1)}, "grant_expired"),
        ({"revoked": True}, "grant_revoked"),
        ({"permissions": {"metadata": "read"}}, "insufficient_grant"),
    ],
)
def test_denied_issue_write_never_reaches_github(authority_kwargs, reason) -> None:
    service = _service(_authority(**authority_kwargs))
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError) as excinfo:
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert excinfo.value.decision.reason == reason


def test_wrong_repository_is_denied_before_the_request() -> None:
    service = _service(_authority())
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError) as excinfo:
            service.create_issue("example-owner/other", "title", "body")
    assert excinfo.value.decision.reason == "no_repository_policy"


def test_commit_to_default_protected_branch_is_denied() -> None:
    service = _service(_authority())
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError) as excinfo:
            service.create_commit(REPO, "README.md", "msg", "content")  # default branch main
    assert excinfo.value.decision.reason == "protected_branch_write_forbidden"


def test_allowed_issue_write_reaches_github_once() -> None:
    response = MagicMock(status_code=201)
    response.json.return_value = {
        "number": 7,
        "title": "title",
        "body": "body",
        "state": "open",
        "html_url": f"https://github.com/{REPO}/issues/7",
        "user": {"login": "rex-app"},
        "created_at": "2026-11-21T12:00:00Z",
        "updated_at": "2026-11-21T12:00:00Z",
        "labels": [],
    }
    service = _service(_authority())
    with patch("requests.sessions.Session.request", return_value=response) as request:
        issue = service.create_issue(REPO, "title", "body", user_id="alice")
    assert issue.number == 7
    calls = [(c.kwargs["method"], c.kwargs["url"]) for c in request.call_args_list]
    # One write, then one independent read of the new issue.
    assert calls == [
        ("POST", f"https://api.github.com/repos/{REPO}/issues"),
        ("GET", f"https://api.github.com/repos/{REPO}/issues/7"),
    ]
    # The read-back uses the evaluated grant credential, never a default token.
    assert {c.kwargs["headers"]["Authorization"] for c in request.call_args_list} == {
        "token synthetic-test-token"
    }


def _created_issue_response(number: int = 7, **changes) -> MagicMock:
    response = MagicMock(status_code=201)
    response.json.return_value = {
        "number": number,
        "title": "title",
        "body": "body",
        "state": "open",
        "html_url": f"https://github.com/{REPO}/issues/{number}",
        "user": {"login": "rex-app"},
        "created_at": "2026-11-21T12:00:00Z",
        "updated_at": "2026-11-21T12:00:00Z",
        "labels": [],
        **changes,
    }
    return response


@pytest.fixture
def scoped_writer(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    monkeypatch.setenv("ASKREX_CONFIG_PATH", str(config))
    reference = generate_credential_ref()
    account = github_write_credential_account(REPO.upper())
    token = "synthetic-owner-write-token"
    vault = InMemoryCredentialVault(scope="user", user_id="alice")
    vault.set_secret(reference, token, integration="github", account=account, slot="token")
    entry = {"ref": reference, "integration": "github", "account": account, "slot": "token"}

    def set_reference(owner="alice", **changes):
        users = {owner: {f"github.{account}": entry | changes}}
        config.write_text(json.dumps({"credential_refs": {"users": users}}), encoding="utf-8")

    set_reference()
    open_vault = MagicMock(return_value=vault)
    monkeypatch.setattr("rex.github_service.get_credential_vault", open_vault)
    service = GitHubService(authority=_authority(credential_ref=reference))
    service._get_token = MagicMock(side_effect=AssertionError("legacy credential accessed"))
    service._policy_engine = MagicMock()
    service._policy_engine.decide.return_value = PolicyDecision(allowed=True, reason="fixture")
    return service, set_reference, open_vault, reference, token


def test_write_and_confirmation_use_only_the_current_owner_vault(scoped_writer) -> None:
    service, _, open_vault, _, token = scoped_writer
    response = _created_issue_response()
    with patch(
        "requests.sessions.Session.request", autospec=True, return_value=response
    ) as request:
        assert service.preview_create_issue(REPO, "title", "body", user_id="alice").decision.allowed
        request.assert_not_called()
        open_vault.assert_not_called()
        assert service.create_issue(REPO, "title", "body", user_id="alice").number == 7

    assert [call.kwargs["method"] for call in request.call_args_list] == ["POST", "GET"]
    for call in request.call_args_list:
        assert call.kwargs["headers"]["Authorization"] == f"token {token}"
        assert call.kwargs["allow_redirects"] is False
        assert call.args[0].trust_env is False
    assert open_vault.call_count == 2
    open_vault.assert_called_with(scope="user", user_id="alice")
    service._get_token.assert_not_called()


@pytest.mark.parametrize("mismatch", ["other_owner", "rotated", "wrong_scope", "other_api"])
def test_write_refuses_a_nonmatching_vault_context_before_sending(scoped_writer, mismatch) -> None:
    service, set_reference, open_vault, _, _ = scoped_writer
    if mismatch == "other_owner":
        set_reference("bob")
    elif mismatch == "rotated":
        set_reference(ref=generate_credential_ref())
    elif mismatch == "wrong_scope":
        set_reference(account="another-repository")
    else:
        service.api_base = "https://example.invalid"

    with patch("requests.sessions.Session.request") as request:
        with pytest.raises(RuntimeError, match="Failed to create issue"):
            service.create_issue(REPO, "title", "body", user_id="alice")
    request.assert_not_called()
    open_vault.assert_not_called()
    service._get_token.assert_not_called()


def test_issue_app_decision_cannot_be_carried_into_agent_credential_access(scoped_writer) -> None:
    service, _, open_vault, _, _ = scoped_writer
    decision = service.authorize(GitHubOperation.ISSUE_WRITE, REPO, user_id="alice")
    assert decision.allowed and service._authority.write_grant_is_current(decision)
    with (
        agent_run_context("automation"),
        patch("rex.github_service.read_user_secret_reference") as read,
        patch("requests.sessions.Session.request") as send,
    ):
        assert not service._authority.write_grant_is_current(decision)
        with pytest.raises(ValueError, match="no longer current"):
            service._get_grant_token(decision)
        with pytest.raises(ValueError, match="no longer current"):
            service._make_request("GET", f"/repos/{REPO}/issues/7", decision=decision)
        read.assert_not_called()
        open_vault.assert_not_called()
        send.assert_not_called()
    assert service._authority.write_grant_is_current(decision)


def test_credential_rotated_while_opening_vault_is_rejected_before_send(scoped_writer) -> None:
    service, set_reference, open_vault, _, _ = scoped_writer
    vault = open_vault.return_value

    def rotate(**_scope):
        set_reference(ref=generate_credential_ref())
        return vault

    open_vault.side_effect = rotate
    with patch("requests.sessions.Session.request") as request:
        with pytest.raises(RuntimeError, match="credential is no longer current"):
            service.create_issue(REPO, "title", "body", user_id="alice")
    request.assert_not_called()


def test_rotation_after_write_leaves_outcome_unconfirmed(scoped_writer) -> None:
    service, set_reference, _, _, _ = scoped_writer

    def rotate(**_request):
        set_reference(ref=generate_credential_ref())
        return _created_issue_response()

    with patch("requests.sessions.Session.request", side_effect=rotate) as request:
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body", user_id="alice")
    request.assert_called_once()
    assert request.call_args.kwargs["method"] == "POST"


def _bind_live_grants(
    service: GitHubService, reference: str, current_grants: list[GitHubGrant]
) -> None:
    grant = GitHubGrant(
        GrantKind.APP_INSTALLATION,
        "example-owner",
        frozenset({REPO}),
        {"metadata": "read", "issues": "write"},
        datetime.now(UTC) + timedelta(minutes=30),
        reference,
        rex_owner_user_id="alice",
    )
    current_grants.append(grant)
    policy = RepositoryPolicy(REPO, frozenset({GitHubOperation.ISSUE_WRITE}))
    service._authority = GitHubAuthority(lambda: tuple(current_grants), (policy,))


def test_grant_retired_while_opening_vault_blocks_dispatch(scoped_writer) -> None:
    service, _, open_vault, reference, _ = scoped_writer
    current_grants = []
    _bind_live_grants(service, reference, current_grants)
    vault = open_vault.return_value

    def retire(**_scope):
        current_grants.clear()
        return vault

    open_vault.side_effect = retire
    with patch("requests.sessions.Session.request", return_value=_created_issue_response()) as send:
        with pytest.raises(RuntimeError, match="grant is no longer current"):
            service.create_issue(REPO, "title", "body", user_id="alice")
    send.assert_not_called()


def test_grant_retired_after_post_leaves_outcome_unconfirmed(scoped_writer) -> None:
    service, _, _, reference, _ = scoped_writer
    current_grants = []
    _bind_live_grants(service, reference, current_grants)

    def retire(**_request):
        current_grants.clear()
        return _created_issue_response()

    with patch("requests.sessions.Session.request", side_effect=retire) as send:
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body", user_id="alice")
    send.assert_called_once()
    assert send.call_args.kwargs["method"] == "POST"


def test_redirected_scoped_write_is_unconfirmed_and_never_replayed(scoped_writer) -> None:
    service, _, _, _, _ = scoped_writer
    response = _created_issue_response()
    response.status_code = 307
    with patch("requests.sessions.Session.request", return_value=response) as request:
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body", user_id="alice")
    request.assert_called_once()
    assert request.call_args.kwargs["allow_redirects"] is False


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = MagicMock(status_code=status)
    return requests.exceptions.HTTPError(f"{status} synthetic", response=response)


def _undecodable_success() -> MagicMock:
    response = MagicMock(status_code=201)
    response.json.side_effect = requests.exceptions.JSONDecodeError("bad", "", 0)
    return response


@pytest.mark.parametrize("outcome", ["verified", "attempted_unverified", "failed"])
def test_write_audit_persists_only_settlement(outcome, tmp_path, caplog) -> None:
    service = _service(_authority())
    service._audit_logger = AuditLogger(log_dir=tmp_path)
    title = "synthetic private issue title"
    body = "synthetic private issue body"
    error_text = "synthetic private provider request text"
    responses = {
        "verified": [
            _created_issue_response(title=title, body=body),
            requests.exceptions.ReadTimeout(error_text),
            _created_issue_response(title=title, body=body),
        ],
        "attempted_unverified": [requests.exceptions.ReadTimeout(error_text)],
        "failed": [requests.exceptions.ConnectTimeout(error_text)],
    }
    with (
        patch("rex.retry.time.sleep"),
        patch("requests.sessions.Session.request", side_effect=responses[outcome]),
    ):
        if outcome == "verified":
            assert service.create_issue(REPO, title, body, user_id="alice").number == 7
        else:
            with pytest.raises(RuntimeError):
                service.create_issue(REPO, title, body, user_id="alice")

    (entry,) = service._audit_logger.read()
    assert entry.tool == "github_create_issue"
    assert entry.action_id
    assert entry.policy_decision == "allowed"
    assert entry.tool_result == {"outcome": outcome}
    assert entry.tool_call_args == {}
    assert entry.error is None
    logged = service._audit_logger.log_path.read_text(encoding="utf-8") + caplog.text
    assert all(value not in logged for value in (REPO, title, body, error_text))


@pytest.mark.parametrize("confirmed", [True, False])
def test_write_audit_failure_preserves_the_provider_outcome(confirmed, caplog) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    service._audit_logger.log.side_effect = RuntimeError("synthetic private audit error")
    responses = (
        [_created_issue_response(), _created_issue_response()]
        if confirmed
        else [requests.exceptions.ReadTimeout("synthetic timeout")]
    )
    with patch("requests.sessions.Session.request", side_effect=responses) as request:
        if confirmed:
            issue = service.create_issue(REPO, "title", "body", user_id="alice")
            assert issue.number == 7
        else:
            with pytest.raises(GitHubWriteUnverified):
                service.create_issue(REPO, "title", "body", user_id="alice")

    assert [call.kwargs["method"] for call in request.call_args_list] == (
        ["POST", "GET"] if confirmed else ["POST"]
    )
    service._audit_logger.log.assert_called_once()
    assert "GitHub write audit unavailable" in caplog.text
    assert "synthetic private audit error" not in caplog.text


@pytest.mark.parametrize(
    "post_outcome",
    [
        requests.exceptions.ReadTimeout("no response"),
        requests.exceptions.ConnectionError("dropped after send"),
        requests.exceptions.ChunkedEncodingError("truncated"),
        "http_502",
        "undecodable_201",
    ],
)
def test_write_with_unknown_outcome_is_unverified_and_not_retried(post_outcome) -> None:
    """A POST that may have reached GitHub is never reported as created or failed."""
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    if post_outcome == "http_502":
        response = MagicMock(status_code=502)
        response.raise_for_status.side_effect = _http_error(502)
        kwargs = {"return_value": response}
    elif post_outcome == "undecodable_201":
        kwargs = {"return_value": _undecodable_success()}
    else:
        kwargs = {"side_effect": post_outcome}
    with patch("requests.sessions.Session.request", **kwargs) as request:
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert request.call_count == 1  # no blind retry and nothing to read back
    assert excinfo.value.number is None
    assert service._audit_logger.log.call_args.args[0].tool_result == {
        "outcome": "attempted_unverified"
    }


@pytest.mark.parametrize(
    "post_failure",
    [requests.exceptions.ConnectTimeout("never connected"), _http_error(422), _http_error(403)],
)
def test_write_that_provably_did_not_happen_is_a_failure(post_failure) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    if isinstance(post_failure, requests.exceptions.HTTPError):
        response = MagicMock(status_code=post_failure.response.status_code)
        response.raise_for_status.side_effect = post_failure
        kwargs = {"return_value": response}
    else:
        kwargs = {"side_effect": post_failure}
    with patch("requests.sessions.Session.request", **kwargs) as request:
        with pytest.raises(RuntimeError) as excinfo:
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert not isinstance(excinfo.value, GitHubWriteUnverified)
    assert request.call_count == 1


@pytest.mark.parametrize("stage", ["credential", "final_grant", "session"])
def test_local_write_setup_error_is_definite_and_never_sends(stage, monkeypatch) -> None:
    service = _service(_authority())
    error = RuntimeError("synthetic setup detail")
    # A Requests cause from local setup does not prove dispatch.
    error.__cause__ = requests.exceptions.ReadTimeout("unrelated")
    if stage == "credential":
        service._get_grant_token = MagicMock(side_effect=error)
    elif stage == "final_grant":
        service._require_current_write_grant = MagicMock(side_effect=[None, error])
    else:
        monkeypatch.setattr(requests.Session, "__enter__", MagicMock(side_effect=error))
    with (
        patch("requests.sessions.Session.request") as send,
        pytest.raises(RuntimeError, match="Failed to create issue") as failure,
    ):
        service.create_issue(REPO, "title", "body", user_id="alice")
    assert not isinstance(failure.value, GitHubWriteUnverified)
    assert "synthetic setup detail" not in str(failure.value)
    send.assert_not_called()
    service._audit_logger.log.assert_called_once()
    assert service._audit_logger.log.call_args.args[0].tool_result == {"outcome": "failed"}


@pytest.mark.parametrize(
    ("stage", "methods"),
    [
        ("send", ["POST"]),
        ("decode", ["POST"]),
        ("late_connect_timeout", ["POST"]),
        ("teardown", ["POST"]),
        ("projection", ["POST", "GET"]),
    ],
)
def test_unexpected_post_send_errors_are_redacted_and_exit_three(
    stage, methods, tmp_path, caplog, capsys, monkeypatch
) -> None:
    from rex.commands.devtools import cmd_gh

    service = _service(_authority())
    service._audit_logger = AuditLogger(log_dir=tmp_path)
    title, body, detail = "private title", "private body", "private response detail"
    accepted = _created_issue_response(title=title, body=body)
    fetched = _created_issue_response(title=title, body=body)
    if stage == "decode":
        accepted.json.side_effect = RuntimeError(detail)
    elif stage == "late_connect_timeout":
        accepted.json.side_effect = requests.exceptions.ConnectTimeout(detail)
    elif stage == "teardown":
        monkeypatch.setattr(requests.Session, "close", MagicMock(side_effect=RuntimeError(detail)))
    elif stage == "projection":
        monkeypatch.setattr("rex.github_service.Issue", MagicMock(side_effect=ValueError(detail)))

    # The ordinary CLI has no authorized actor. Bind a synthetic one in the
    # fixture only, keeping the real service, transport boundary and CLI handler.
    actor = SimpleNamespace(create_issue=partial(service.create_issue, user_id="alice"))
    args = argparse.Namespace(
        gh_command="issue-create", repo=REPO, title=title, body=body, labels=None, dry_run=False
    )
    with (
        patch("rex.cli.get_github_service", return_value=actor),
        patch(
            "requests.sessions.Session.request",
            side_effect=OSError(detail) if stage == "send" else [accepted, fetched],
        ) as send,
    ):
        assert cmd_gh(args) == 3
    assert [call.kwargs["method"] for call in send.call_args_list] == methods
    out = capsys.readouterr()
    assert out.out.startswith("Unconfirmed:")
    assert "Do not repeat" in out.out
    assert "failed" not in out.out.lower()
    (entry,) = service._audit_logger.read()
    assert entry.tool_result == {"outcome": "attempted_unverified"}
    assert entry.tool_call_args == {}
    assert entry.error is None
    logged = service._audit_logger.log_path.read_text(encoding="utf-8") + caplog.text
    for value in (REPO, title, body, detail, "synthetic-test-token"):
        assert value not in out.out + out.err + logged


@pytest.mark.parametrize("kind", ["pr", "comment"])
def test_unexpected_post_send_exception_never_retries_other_posts(kind) -> None:
    service = _service(_authority())
    with (
        patch("requests.sessions.Session.request", side_effect=ValueError("unexpected")) as send,
        pytest.raises(GitHubWriteUnverified),
    ):
        if kind == "pr":
            service.create_pr(REPO, "feature", "main", "title", "body", user_id="alice")
        else:
            service.comment_issue(REPO, 7, "comment", user_id="alice")
    send.assert_called_once()
    assert send.call_args.kwargs["method"] == "POST"
    assert service._audit_logger.log.call_args.args[0].tool_result == {
        "outcome": "attempted_unverified"
    }


def test_unreadable_new_issue_is_unverified_after_read_retries() -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with (
        patch("rex.retry.time.sleep", lambda *_: None),
        patch(
            "requests.sessions.Session.request",
            side_effect=[_created_issue_response()]
            + [requests.exceptions.ConnectionError("read failed")] * 3,
        ) as request,
    ):
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.create_issue(REPO, "title", "body", user_id="alice")
    methods = [c.kwargs["method"] for c in request.call_args_list]
    assert methods == ["POST", "GET", "GET", "GET"]
    assert excinfo.value.number == 7


@pytest.mark.parametrize(
    "read_back",
    [
        {"html_url": "https://github.com/example-owner/other/issues/7"},
        {"html_url": f"https://github.com/{REPO}/pull/7"},
        {"html_url": f"https://github.com/{REPO}/issues/70"},
        {"html_url": f"http://github.com/{REPO}/issues/7"},
        {"html_url": f"https:///{REPO}/issues/7"},
        {"title": "someone else's title"},
    ],
)
def test_read_back_must_name_this_repository_and_issue(read_back) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_created_issue_response(), _created_issue_response(**read_back)],
    ):
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body", user_id="alice")


@pytest.mark.parametrize("damage", [{"user": None}, {"state": None, "user": "rex-app"}])
def test_confirmed_issue_with_an_unusable_description_is_not_a_failure(damage) -> None:
    """The read-back matched, so the issue exists; a malformed field cannot make it 'failed'."""
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    read_back = _created_issue_response()
    body = dict(read_back.json.return_value)
    for key, value in damage.items():
        if value is None:
            body.pop(key)
        else:
            body[key] = value
    read_back.json.return_value = body
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_created_issue_response(), read_back],
    ):
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert excinfo.value.number == 7


def _json_response(body: dict, status: int = 200) -> MagicMock:
    response = MagicMock(status_code=status)
    response.json.return_value = body
    return response


def _comment(**changes) -> dict:
    return {
        "id": 11,
        "body": "c",
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/7",
        "html_url": f"https://github.com/{REPO}/issues/7#issuecomment-11",
        "created_at": "2026-11-21T12:00:00Z",
        **changes,
    }


def test_comment_is_confirmed_by_reading_it_back_with_the_grant_credential() -> None:
    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_json_response(_comment(), 201), _json_response(_comment())],
    ) as request:
        result = service.comment_issue(REPO, 7, "c", user_id="alice")
    assert result["id"] == 11
    calls = [(c.kwargs["method"], c.kwargs["url"]) for c in request.call_args_list]
    assert calls == [
        ("POST", f"https://api.github.com/repos/{REPO}/issues/7/comments"),
        ("GET", f"https://api.github.com/repos/{REPO}/issues/comments/11"),
    ]
    assert {c.kwargs["headers"]["Authorization"] for c in request.call_args_list} == {
        "token synthetic-test-token"
    }


@pytest.mark.parametrize(
    "read_back",
    [
        {"body": "a different comment"},
        {"id": 12},
        {"id": 11.0},
        {"issue_url": f"https://api.github.com/repos/{REPO}/issues/8"},
        {"issue_url": "https://api.github.com/repos/example-owner/other/issues/7"},
        {"html_url": "https://github.com/example-owner/other/issues/7"},
        {"html_url": f"http://github.com/{REPO}/issues/7"},
        {"created_at": None},
    ],
)
def test_comment_read_back_must_match_this_issue_and_text(read_back) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_json_response(_comment(), 201), _json_response(_comment(**read_back))],
    ):
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.comment_issue(REPO, 7, "c", user_id="alice")
    assert excinfo.value.number == 11


def test_comment_with_unknown_outcome_is_unverified_and_not_retried() -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=requests.exceptions.ReadTimeout("no response"),
    ) as request:
        with pytest.raises(GitHubWriteUnverified):
            service.comment_issue(REPO, 7, "c", user_id="alice")
    assert request.call_count == 1


COMMIT = "a" * 40
BLOB = "b" * 40


def _commit_written(**commit_changes) -> dict:
    return {
        "content": {"path": "docs/a.md", "sha": BLOB},
        "commit": {"sha": COMMIT, "html_url": f"https://github.com/{REPO}/commit/{COMMIT}"}
        | commit_changes,
    }


def _file_read(**changes) -> dict:
    import base64

    return {
        "type": "file",
        "path": "docs/a.md",
        "sha": BLOB,
        "encoding": "base64",
        "content": base64.encodebytes(b"text").decode(),
        **changes,
    }


def test_commit_is_confirmed_by_reading_the_file_on_the_branch() -> None:
    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_json_response(_commit_written()), _json_response(_file_read())],
    ) as request:
        result = service.create_commit(
            REPO, "docs/a.md", "m", "text", branch="feature", user_id="alice"
        )
    assert result["sha"] == COMMIT
    put, read = request.call_args_list
    assert (put.kwargs["method"], read.kwargs["method"]) == ("PUT", "GET")
    assert read.kwargs["url"] == f"https://api.github.com/repos/{REPO}/contents/docs/a.md"
    assert read.kwargs["params"] == {"ref": "feature"}
    assert read.kwargs["headers"]["Authorization"] == "token synthetic-test-token"


def test_commit_and_confirmation_encode_the_same_exact_file_path() -> None:
    service = _service(_authority())
    path = "docs/notes #%.md"
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_json_response(_commit_written()), _json_response(_file_read(path=path))],
    ) as request:
        service.create_commit(REPO, path, "m", "text", branch="feature", user_id="alice")
    assert [call.kwargs["url"] for call in request.call_args_list] == [
        f"https://api.github.com/repos/{REPO}/contents/docs/notes%20%23%25.md",
    ] * 2


def test_commit_rejects_dot_segments_before_dispatch() -> None:
    service = _service(_authority())
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        with pytest.raises(ValueError, match="exact repository file path"):
            service.create_commit(
                REPO, "docs/../a.md", "m", "text", branch="feature", user_id="alice"
            )


@pytest.mark.parametrize(
    ("written", "read_back"),
    [
        (_commit_written(), _file_read(content="b3RoZXI=\n")),  # other bytes
        (_commit_written(), _file_read(sha="c" * 40)),  # a later blob on the branch
        (_commit_written(), _file_read(type="dir")),
        (_commit_written(), _file_read(path="docs/b.md")),
        (_commit_written(), _file_read(encoding="none", content="")),  # too large to compare
        (_commit_written(), _file_read(content="not base64!")),
        (
            _commit_written(html_url=f"https://example.invalid/{REPO}/commit/{COMMIT}"),
            _file_read(),
        ),
        (_commit_written(sha="abc123"), _file_read()),  # not a full commit SHA
        (
            _commit_written(html_url=f"https://github.com/example-owner/other/commit/{COMMIT}"),
            _file_read(),
        ),
    ],
)
def test_commit_read_back_must_match_the_written_file(written, read_back) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_json_response(written), _json_response(read_back)],
    ):
        with pytest.raises(GitHubWriteUnverified):
            service.create_commit(REPO, "docs/a.md", "m", "text", branch="feature", user_id="alice")
    entry = service._audit_logger.log.call_args.args[0]
    assert entry.tool_result == {"outcome": "attempted_unverified"}
    assert entry.tool_call_args == {}


def test_rejected_commit_is_a_failure_not_unconfirmed() -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    conflict = MagicMock(status_code=409)
    conflict.raise_for_status.side_effect = _http_error(409)
    with patch("requests.sessions.Session.request", return_value=conflict) as request:
        with pytest.raises(RuntimeError) as excinfo:
            service.create_commit(REPO, "docs/a.md", "m", "text", branch="feature", user_id="alice")
    assert not isinstance(excinfo.value, GitHubWriteUnverified)
    assert request.call_count == 1


def test_issue_read_back_must_include_requested_labels() -> None:
    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=[
            _created_issue_response(labels=[{"name": "reviewed"}]),
            _created_issue_response(),
        ],
    ) as request:
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body", ["reviewed"], user_id="alice")
    assert [call.kwargs["method"] for call in request.call_args_list] == ["POST", "GET"]


@pytest.mark.parametrize(
    "url",
    [
        f"https://example.invalid/{REPO}/issues/7",
        f"https://github.com/{REPO}/issues/7?extra=1",
        f"https://[invalid/{REPO}/issues/7",
    ],
)
def test_scoped_receipt_rejects_untrusted_or_malformed_links(url: str) -> None:
    service = _service(_authority())
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_created_issue_response(), _created_issue_response(html_url=url)],
    ) as request:
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert [call.kwargs["method"] for call in request.call_args_list] == ["POST", "GET"]


@pytest.mark.parametrize("target", [0, -1, True, "7"])
def test_comment_requires_a_positive_issue_number_before_dispatch(target) -> None:
    service = _service(_authority())
    with patch("requests.sessions.Session.request") as request:
        with pytest.raises(ValueError, match="issue number"):
            service.comment_issue(REPO, target, "c", user_id="alice")
    request.assert_not_called()


@pytest.mark.parametrize("branch", [None, "", " "])
def test_commit_requires_an_explicit_branch_before_dispatch(branch) -> None:
    service = _service(_authority())
    with patch("requests.sessions.Session.request") as request:
        with pytest.raises(ValueError, match="branch"):
            service.create_commit(REPO, "a.md", "m", "text", branch=branch, user_id="alice")
    request.assert_not_called()


def test_unreadable_successful_response_is_never_retried() -> None:
    service = _service(_authority())
    response = _created_issue_response()
    response.json.side_effect = RecursionError("synthetic provider detail")
    with patch("requests.sessions.Session.request", return_value=response) as request:
        with pytest.raises(GitHubWriteUnverified) as error:
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert "synthetic provider detail" not in str(error.value)
    request.assert_called_once()


def test_comment_receipt_requires_the_exact_api_issue_and_comment_link() -> None:
    service = _service(_authority())
    for change in (
        {"issue_url": f"https://example.invalid/repos/{REPO}/issues/7"},
        {"issue_url": f"https://api.github.com/other/repos/{REPO}/issues/7"},
        {"html_url": f"https://example.invalid/{REPO}/issues/7#issuecomment-11"},
        {"html_url": f"https://github.com/{REPO}/issues/7#issuecomment-12"},
        {"html_url": f"https://github.com/{REPO}/issues/7"},
    ):
        with patch(
            "requests.sessions.Session.request",
            side_effect=[_json_response(_comment(), 201), _json_response(_comment(**change))],
        ) as request:
            with pytest.raises(GitHubWriteUnverified):
                service.comment_issue(REPO, 7, "c", user_id="alice")
        assert [call.kwargs["method"] for call in request.call_args_list] == ["POST", "GET"]


def test_write_failure_does_not_surface_provider_text() -> None:
    service = _service(_authority())
    sentinel = "synthetic provider detail"
    with patch(
        "requests.sessions.Session.request",
        side_effect=requests.exceptions.ConnectTimeout(sentinel),
    ) as request:
        with pytest.raises(RuntimeError, match="Failed to create issue") as error:
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert sentinel not in str(error.value)
    assert error.value.__suppress_context__
    assert not isinstance(error.value, GitHubWriteUnverified)
    request.assert_called_once()


def test_issue_receipt_requires_an_integer_number() -> None:
    service = _service(_authority())
    fetched = _created_issue_response()
    fetched.json.return_value["number"] = 7.0
    with patch(
        "requests.sessions.Session.request", side_effect=[_created_issue_response(), fetched]
    ) as request:
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body", user_id="alice")
    assert [call.kwargs["method"] for call in request.call_args_list] == ["POST", "GET"]


def test_read_back_accepts_the_canonical_repository_case() -> None:
    service = _service(_authority())
    canonical = {"html_url": f"https://github.com/{REPO.upper()}/issues/7/"}
    with patch(
        "requests.sessions.Session.request",
        side_effect=[_created_issue_response(), _created_issue_response(**canonical)],
    ):
        assert service.create_issue(REPO, "title", "body", user_id="alice").number == 7


def test_a_supplied_read_decision_that_is_not_allowed_is_refused() -> None:
    from rex.github_policy import Decision, GitHubDecision

    service = _service(_authority())
    denied = GitHubDecision(Decision.DENY, "grant_revoked", GitHubOperation.ISSUE_WRITE, REPO)
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError):
            service._make_request("GET", f"/repos/{REPO}/issues/7", decision=denied)


def test_failed_write_is_not_blindly_retried() -> None:
    service = _service(_authority())
    decision = service.authorize(
        GitHubOperation.ISSUE_WRITE, REPO, arguments={"title": "t"}, user_id="alice"
    )
    with patch(
        "requests.sessions.Session.request",
        side_effect=requests.exceptions.ConnectionError("dropped"),
    ) as request:
        with pytest.raises(RuntimeError):
            service._make_request(
                "POST", f"/repos/{REPO}/issues", data={"title": "t"}, decision=decision
            )
    assert request.call_count == 1


def test_reads_still_retry_transient_failures() -> None:
    service = _service(None)
    service._get_token = MagicMock(return_value="synthetic-read-token")
    ok = MagicMock(status_code=200)
    ok.json.return_value = []
    with (
        patch("rex.retry.time.sleep", lambda *_: None),
        patch(
            "requests.sessions.Session.request",
            side_effect=[requests.exceptions.ConnectionError("blip"), ok],
        ) as request,
    ):
        assert service._make_request("GET", "/user/repos") == []
    assert request.call_count == 2


def test_without_an_authority_writes_fail_closed() -> None:
    # F3: the least-privilege layer is not optional; no legacy write fallback.
    service = _service(None)
    with pytest.raises(GitHubAuthorizationError) as excinfo:
        service.authorize(GitHubOperation.ISSUE_WRITE, REPO)
    assert excinfo.value.decision.reason == "authority_not_configured"
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError):
            service.create_issue(REPO, "title", "body", user_id="alice")
        with pytest.raises(GitHubAuthorizationError):
            service._make_request("POST", f"/repos/{REPO}/issues", data={"title": "t"})


@pytest.mark.parametrize(
    "decision",
    [
        PolicyDecision(allowed=False, denied=True, reason="denied"),
        PolicyDecision(allowed=True, requires_approval=True, reason="review"),
    ],
)
def test_local_patch_refuses_before_path_access_or_git(decision, tmp_path) -> None:
    service = _service(None)
    service._policy_engine.decide.return_value = decision
    with (
        patch("rex.github_service.Path") as path,
        patch("rex.github_service.subprocess.run") as run,
        pytest.raises(PermissionError),
    ):
        service.apply_patch(str(tmp_path), "feature", "change.diff", "message")
    assert service._policy_engine.decide.call_args.args[0].tool == "github_apply_patch"
    path.assert_not_called()
    run.assert_not_called()


def test_local_patch_auto_allowed_still_uses_the_reviewed_branch_and_file(tmp_path) -> None:
    service = _service(None)
    patch_file = tmp_path / "change.diff"
    patch_file.write_text("synthetic", encoding="utf-8")
    with patch("rex.github_service.subprocess.run") as run:
        result = service.apply_patch(str(tmp_path), "feature", str(patch_file))
    assert [call.args[0] for call in run.call_args_list] == [
        ["git", "checkout", "feature"],
        ["git", "apply", str(patch_file.resolve())],
    ]
    assert all(
        call.kwargs["cwd"] == str(tmp_path) and call.kwargs["check"] for call in run.call_args_list
    )
    assert result["status"] == "success"
    assert result["committed"] is False
