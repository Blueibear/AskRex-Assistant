"""GHX-01: least-privilege GitHub authority fails closed (no live account)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from rex.github_policy import (
    Decision,
    GitHubAuthority,
    GitHubGrant,
    GitHubOperation,
    GitHubRequest,
    GrantKind,
    RepositoryPolicy,
)

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
REPO = "example-owner/rex-sample"
ALL_WRITE = {
    "metadata": "read",
    "contents": "write",
    "issues": "write",
    "pull_requests": "write",
    "actions": "write",
    "administration": "write",
}


def _grant(**overrides) -> GitHubGrant:
    values = {
        "kind": GrantKind.APP_INSTALLATION,
        "owner": "example-owner",
        "repositories": frozenset({REPO}),
        "permissions": dict(ALL_WRITE),
        "expires_at": NOW + timedelta(minutes=30),
        "credential_ref": "vault:github/app/installation-1",
        "installation_id": 1,
        "rex_owner_user_id": "alice",
    }
    values.update(overrides)
    return GitHubGrant(**values)


def _policy(**overrides) -> RepositoryPolicy:
    values = {
        "repository": REPO,
        "allowed": frozenset(GitHubOperation),
        "require_approval": frozenset(),
    }
    values.update(overrides)
    return RepositoryPolicy(**values)


def _authority(grants=None, policies=None) -> GitHubAuthority:
    return GitHubAuthority(
        tuple(grants if grants is not None else [_grant()]),
        tuple(policies if policies is not None else [_policy()]),
        clock=lambda: NOW,
    )


def _request(operation=GitHubOperation.READ, **overrides) -> GitHubRequest:
    values = {
        "operation": operation,
        "repository": REPO,
        "owner": "example-owner",
        "user_id": "alice",
    }
    values.update(overrides)
    return GitHubRequest(**values)


def test_read_with_a_valid_grant_and_policy_is_allowed() -> None:
    decision = _authority().evaluate(_request())
    assert decision.decision is Decision.ALLOW
    assert decision.audit_record()["reason"] == "allowed"


def test_read_cannot_select_another_owners_private_grant() -> None:
    assert _authority().evaluate(_request(user_id="bob")).reason == "no_grant"
    shared = _grant(rex_owner_user_id=None)
    assert _authority(grants=[shared]).evaluate(_request(user_id=None)).allowed


@pytest.mark.parametrize(
    "request_kwargs, reason",
    [
        ({"repository": "example-owner/other-repo"}, "no_repository_policy"),
        ({"repository": "someone-else/rex-sample"}, "wrong_owner"),
        ({"repository": None}, "repository_required"),
        ({"repository": "no-slash"}, "repository_required"),
    ],
)
def test_wrong_repository_or_owner_fails_closed(request_kwargs, reason) -> None:
    decision = _authority().evaluate(_request(**request_kwargs))
    assert decision.decision is Decision.DENY
    assert decision.reason == reason


def test_policy_for_a_repository_not_in_the_grant_is_denied() -> None:
    other = "example-owner/other-repo"
    authority = _authority(policies=[_policy(), _policy(repository=other)])
    decision = authority.evaluate(_request(repository=other))
    assert decision.reason == "repository_not_in_grant"


@pytest.mark.parametrize(
    "grant_kwargs, reason",
    [
        ({"expires_at": NOW - timedelta(seconds=1)}, "grant_expired"),
        ({"expires_at": NOW}, "grant_expired"),
        ({"revoked": True}, "grant_revoked"),
        ({"owner": "someone-else"}, "wrong_owner"),
    ],
)
def test_expired_revoked_or_foreign_grants_fail_closed(grant_kwargs, reason) -> None:
    decision = _authority(grants=[_grant(**grant_kwargs)]).evaluate(_request())
    assert decision.decision is Decision.DENY
    assert decision.reason == reason


def test_no_grant_at_all_is_denied() -> None:
    assert _authority(grants=[]).evaluate(_request()).reason == "no_grant"


def test_insufficient_permissions_name_what_is_missing() -> None:
    grant = _grant(permissions={"metadata": "read", "contents": "read"})
    decision = _authority(grants=[grant]).evaluate(
        _request(GitHubOperation.PR_WRITE, branch="feature/x")
    )
    assert decision.decision is Decision.DENY
    assert decision.reason == "insufficient_grant"
    assert decision.missing_permissions == ("pull_requests",)


def test_policy_must_allow_the_operation_class() -> None:
    policy = _policy(allowed=frozenset({GitHubOperation.READ}))
    decision = _authority(policies=[policy]).evaluate(
        _request(GitHubOperation.CODE_WRITE, branch="feature/x")
    )
    assert decision.reason == "operation_not_allowed_by_policy"


@pytest.mark.parametrize(
    "operation",
    [
        GitHubOperation.MERGE,
        GitHubOperation.RELEASE,
        GitHubOperation.ADMIN,
        GitHubOperation.DESTRUCTIVE,
    ],
)
def test_consequential_operations_always_need_human_approval(operation) -> None:
    decision = _authority().evaluate(_request(operation))
    assert decision.decision is Decision.REQUIRE_APPROVAL
    # F3: a caller-supplied string is never a human approval.  The positive
    # path through a ledger-issued, bound approval is covered in
    # tests/test_review_f3_github_approval.py.
    unverified = _authority().evaluate(_request(operation, approval_digest="sha256:abc"))
    assert unverified.decision is Decision.REQUIRE_APPROVAL


def test_repository_creation_is_gated_and_never_names_an_existing_repo() -> None:
    authority = _authority(grants=[_grant(repositories=frozenset())])
    create = _request(GitHubOperation.REPO_CREATE, repository=None)
    assert authority.evaluate(create).decision is Decision.REQUIRE_APPROVAL
    existing = _request(GitHubOperation.REPO_CREATE)
    assert authority.evaluate(existing).reason == "repository_must_not_exist"


@pytest.mark.parametrize("operation", [GitHubOperation.ADMIN, GitHubOperation.DESTRUCTIVE])
def test_agents_can_never_request_administration_even_with_approval(operation) -> None:
    decision = _authority().evaluate(
        _request(operation, requested_by_agent=True, approval_digest="sha256:abc")
    )
    assert decision.decision is Decision.DENY
    assert decision.reason == "agent_admin_forbidden"


@pytest.mark.parametrize(
    "flag, reason",
    [
        ("changes_permissions", "self_escalation_forbidden"),
        ("weakens_protection", "protection_weakening_forbidden"),
        ("bypasses_checks", "check_bypass_forbidden"),
    ],
)
def test_invariants_cannot_be_lifted_by_any_grant_or_approval(flag, reason) -> None:
    decision = _authority().evaluate(
        _request(GitHubOperation.ADMIN, approval_digest="sha256:abc", **{flag: True})
    )
    assert decision.decision is Decision.DENY
    assert decision.reason == reason


def test_protected_branch_writes_and_force_pushes_are_denied() -> None:
    authority = _authority()
    assert (
        authority.evaluate(_request(GitHubOperation.CODE_WRITE, branch="master")).reason
        == "protected_branch_write_forbidden"
    )
    assert (
        authority.evaluate(
            _request(GitHubOperation.CODE_WRITE, branch="main", force_push=True)
        ).reason
        == "force_push_protected_forbidden"
    )
    assert authority.evaluate(_request(GitHubOperation.CODE_WRITE, branch="feature/x")).allowed


def test_routine_work_does_not_imply_authority_changing_operations() -> None:
    grant = _grant(permissions={k: v for k, v in ALL_WRITE.items() if k != "administration"})
    authority = _authority(grants=[grant])
    assert authority.evaluate(_request(GitHubOperation.PR_WRITE, branch="feature/x")).allowed
    admin = authority.evaluate(_request(GitHubOperation.ADMIN, approval_digest="sha256:abc"))
    assert admin.reason == "insufficient_grant"


def test_decisions_are_content_free() -> None:
    record = _authority(grants=[_grant(revoked=True)]).evaluate(_request()).audit_record()
    assert set(record) == {
        "decision",
        "reason",
        "operation",
        "repository",
        "policy_revision",
        "missing_permissions",
    }
    assert "vault" not in str(record)


def test_naive_expiry_is_rejected() -> None:
    with pytest.raises(ValueError):
        _grant(expires_at=datetime(2026, 11, 21, 12, 0))
