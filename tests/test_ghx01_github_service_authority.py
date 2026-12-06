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
    assert request.call_count == 1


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
