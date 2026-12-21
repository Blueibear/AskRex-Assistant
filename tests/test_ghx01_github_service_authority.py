"""GHX-01: the GitHub service enforces the authority before any network call."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from rex.github_policy import (
    GitHubAuthority,
    GitHubGrant,
    GitHubOperation,
    GrantKind,
    RepositoryPolicy,
)
from rex.github_service import GitHubAuthorizationError, GitHubService

REPO = "example-owner/rex-sample"


def _authority(*, permissions=None, expires_in=timedelta(minutes=30), revoked=False):
    grant = GitHubGrant(
        kind=GrantKind.APP_INSTALLATION,
        owner="example-owner",
        repositories=frozenset({REPO}),
        permissions=permissions
        or {"metadata": "read", "issues": "write", "contents": "write", "pull_requests": "write"},
        expires_at=datetime.now(UTC) + expires_in,
        credential_ref="vault:github/app/installation-1",
        revoked=revoked,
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
    service._policy_engine.decide.return_value = MagicMock(allowed=True, reason="ok")
    service._audit_logger = MagicMock()
    # The token is looked up by the evaluated grant's credential reference.
    service._get_token = lambda credential_name=None: (  # type: ignore[method-assign]
        "synthetic-test-token" if credential_name == "vault:github/app/installation-1" else ""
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
    with patch("rex.github_service.requests.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError) as excinfo:
            service.create_issue(REPO, "title", "body")
    assert excinfo.value.decision.reason == reason


def test_wrong_repository_is_denied_before_the_request() -> None:
    service = _service(_authority())
    with patch("rex.github_service.requests.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError) as excinfo:
            service.create_issue("example-owner/other", "title", "body")
    assert excinfo.value.decision.reason == "no_repository_policy"


def test_commit_to_default_protected_branch_is_denied() -> None:
    service = _service(_authority())
    with patch("rex.github_service.requests.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError) as excinfo:
            service.create_commit(REPO, "README.md", "msg", "content")  # default branch main
    assert excinfo.value.decision.reason == "protected_branch_write_forbidden"


def test_allowed_issue_write_reaches_github_once() -> None:
    response = MagicMock(status_code=201)
    response.json.return_value = {
        "number": 7,
        "title": "title",
        "state": "open",
        "html_url": f"https://github.example.test/{REPO}/issues/7",
        "user": {"login": "rex-app"},
        "created_at": "2026-11-21T12:00:00Z",
        "updated_at": "2026-11-21T12:00:00Z",
        "labels": [],
    }
    service = _service(_authority())
    with patch("rex.github_service.requests.request", return_value=response) as request:
        issue = service.create_issue(REPO, "title", "body")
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
        "state": "open",
        "html_url": f"https://github.example.test/{REPO}/issues/{number}",
        "user": {"login": "rex-app"},
        "created_at": "2026-11-21T12:00:00Z",
        "updated_at": "2026-11-21T12:00:00Z",
        "labels": [],
        **changes,
    }
    return response


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = MagicMock(status_code=status)
    return requests.exceptions.HTTPError(f"{status} synthetic", response=response)


def _undecodable_success() -> MagicMock:
    response = MagicMock(status_code=201)
    response.json.side_effect = requests.exceptions.JSONDecodeError("bad", "", 0)
    return response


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
    with patch("rex.github_service.requests.request", **kwargs) as request:
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.create_issue(REPO, "title", "body")
    assert request.call_count == 1  # no blind retry and nothing to read back
    assert excinfo.value.number is None
    assert service._audit_logger.log.call_args.args[0].tool_result == {
        "outcome": "attempted_unverified",
        "number": None,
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
    with patch("rex.github_service.requests.request", **kwargs) as request:
        with pytest.raises(RuntimeError) as excinfo:
            service.create_issue(REPO, "title", "body")
    assert not isinstance(excinfo.value, GitHubWriteUnverified)
    assert request.call_count == 1


def test_unreadable_new_issue_is_unverified_after_read_retries() -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with (
        patch("rex.retry.time.sleep", lambda *_: None),
        patch(
            "rex.github_service.requests.request",
            side_effect=[_created_issue_response()]
            + [requests.exceptions.ConnectionError("read failed")] * 3,
        ) as request,
    ):
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.create_issue(REPO, "title", "body")
    methods = [c.kwargs["method"] for c in request.call_args_list]
    assert methods == ["POST", "GET", "GET", "GET"]
    assert excinfo.value.number == 7


@pytest.mark.parametrize(
    "read_back",
    [
        {"html_url": "https://github.example.test/example-owner/other/issues/7"},
        {"html_url": f"https://github.example.test/{REPO}/pull/7"},
        {"html_url": f"https://github.example.test/{REPO}/issues/70"},
        {"html_url": f"http://github.example.test/{REPO}/issues/7"},
        {"html_url": f"https:///{REPO}/issues/7"},
        {"title": "someone else's title"},
    ],
)
def test_read_back_must_name_this_repository_and_issue(read_back) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "rex.github_service.requests.request",
        side_effect=[_created_issue_response(), _created_issue_response(**read_back)],
    ):
        with pytest.raises(GitHubWriteUnverified):
            service.create_issue(REPO, "title", "body")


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
        "rex.github_service.requests.request",
        side_effect=[_created_issue_response(), read_back],
    ):
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.create_issue(REPO, "title", "body")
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
        "html_url": f"https://github.example.test/{REPO}/issues/7#issuecomment-11",
        "created_at": "2026-11-21T12:00:00Z",
        **changes,
    }


def test_comment_is_confirmed_by_reading_it_back_with_the_grant_credential() -> None:
    service = _service(_authority())
    with patch(
        "rex.github_service.requests.request",
        side_effect=[_json_response(_comment(), 201), _json_response(_comment())],
    ) as request:
        result = service.comment_issue(REPO, 7, "c")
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
        {"issue_url": f"https://api.github.com/repos/{REPO}/issues/8"},
        {"issue_url": "https://api.github.com/repos/example-owner/other/issues/7"},
        {"html_url": "https://github.example.test/example-owner/other/issues/7"},
        {"html_url": f"http://github.example.test/{REPO}/issues/7"},
        {"created_at": None},
    ],
)
def test_comment_read_back_must_match_this_issue_and_text(read_back) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "rex.github_service.requests.request",
        side_effect=[_json_response(_comment(), 201), _json_response(_comment(**read_back))],
    ):
        with pytest.raises(GitHubWriteUnverified) as excinfo:
            service.comment_issue(REPO, 7, "c")
    assert excinfo.value.number == 11


def test_comment_with_unknown_outcome_is_unverified_and_not_retried() -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "rex.github_service.requests.request",
        side_effect=requests.exceptions.ReadTimeout("no response"),
    ) as request:
        with pytest.raises(GitHubWriteUnverified):
            service.comment_issue(REPO, 7, "c")
    assert request.call_count == 1


COMMIT = "a" * 40
BLOB = "b" * 40


def _commit_written(**commit_changes) -> dict:
    return {
        "content": {"path": "docs/a.md", "sha": BLOB},
        "commit": {"sha": COMMIT, "html_url": f"https://github.example.test/{REPO}/commit/{COMMIT}"}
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
        "rex.github_service.requests.request",
        side_effect=[_json_response(_commit_written()), _json_response(_file_read())],
    ) as request:
        result = service.create_commit(REPO, "docs/a.md", "m", "text", branch="feature")
    assert result["sha"] == COMMIT
    put, read = request.call_args_list
    assert (put.kwargs["method"], read.kwargs["method"]) == ("PUT", "GET")
    assert read.kwargs["url"] == f"https://api.github.com/repos/{REPO}/contents/docs/a.md"
    assert read.kwargs["params"] == {"ref": "feature"}
    assert read.kwargs["headers"]["Authorization"] == "token synthetic-test-token"


@pytest.mark.parametrize(
    ("written", "read_back"),
    [
        (_commit_written(), _file_read(content="b3RoZXI=\n")),  # other bytes
        (_commit_written(), _file_read(sha="c" * 40)),  # a later blob on the branch
        (_commit_written(), _file_read(type="dir")),
        (_commit_written(), _file_read(path="docs/b.md")),
        (_commit_written(), _file_read(encoding="none", content="")),  # too large to compare
        (_commit_written(), _file_read(content="not base64!")),
        (_commit_written(sha="abc123"), _file_read()),  # not a full commit SHA
        (
            _commit_written(
                html_url=f"https://github.example.test/example-owner/other/commit/{COMMIT}"
            ),
            _file_read(),
        ),
    ],
)
def test_commit_read_back_must_match_the_written_file(written, read_back) -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    with patch(
        "rex.github_service.requests.request",
        side_effect=[_json_response(written), _json_response(read_back)],
    ):
        with pytest.raises(GitHubWriteUnverified):
            service.create_commit(REPO, "docs/a.md", "m", "text", branch="feature")
    entry = service._audit_logger.log.call_args.args[0]
    assert entry.tool_result == {"outcome": "attempted_unverified", "number": None}
    assert entry.tool_call_args == {"repo": REPO, "path": "docs/a.md", "branch": "feature"}


def test_rejected_commit_is_a_failure_not_unconfirmed() -> None:
    from rex.github_service import GitHubWriteUnverified

    service = _service(_authority())
    conflict = MagicMock(status_code=409)
    conflict.raise_for_status.side_effect = _http_error(409)
    with patch("rex.github_service.requests.request", return_value=conflict) as request:
        with pytest.raises(RuntimeError) as excinfo:
            service.create_commit(REPO, "docs/a.md", "m", "text", branch="feature")
    assert not isinstance(excinfo.value, GitHubWriteUnverified)
    assert request.call_count == 1


def test_read_back_accepts_the_canonical_repository_case() -> None:
    service = _service(_authority())
    canonical = {"html_url": f"https://github.example.test/{REPO.upper()}/issues/7/"}
    with patch(
        "rex.github_service.requests.request",
        side_effect=[_created_issue_response(), _created_issue_response(**canonical)],
    ):
        assert service.create_issue(REPO, "title", "body").number == 7


def test_a_supplied_read_decision_that_is_not_allowed_is_refused() -> None:
    from rex.github_policy import Decision, GitHubDecision

    service = _service(_authority())
    denied = GitHubDecision(Decision.DENY, "grant_revoked", GitHubOperation.ISSUE_WRITE, REPO)
    with patch("rex.github_service.requests.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError):
            service._make_request("GET", f"/repos/{REPO}/issues/7", decision=denied)


def test_failed_write_is_not_blindly_retried() -> None:
    service = _service(_authority())
    decision = service.authorize(GitHubOperation.ISSUE_WRITE, REPO, arguments={"title": "t"})
    with patch(
        "rex.github_service.requests.request",
        side_effect=requests.exceptions.ConnectionError("dropped"),
    ) as request:
        with pytest.raises(RuntimeError):
            service._make_request(
                "POST", f"/repos/{REPO}/issues", data={"title": "t"}, decision=decision
            )
    assert request.call_count == 1


def test_reads_still_retry_transient_failures() -> None:
    service = _service(None)
    ok = MagicMock(status_code=200)
    ok.json.return_value = []
    with (
        patch("rex.retry.time.sleep", lambda *_: None),
        patch(
            "rex.github_service.requests.request",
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
    with patch("rex.github_service.requests.request", side_effect=_no_network):
        with pytest.raises(GitHubAuthorizationError):
            service.create_issue(REPO, "title", "body")
        with pytest.raises(GitHubAuthorizationError):
            service._make_request("POST", f"/repos/{REPO}/issues", data={"title": "t"})
