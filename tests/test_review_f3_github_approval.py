"""F3: GitHub human approval comes only from the trusted, bound, single-use ledger.

Synthetic grants, policies, users, and credentials only.  No test contacts
GitHub: every denied path asserts that no request reaches the network.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from rex.github_approvals import (
    ApprovalBinding,
    ApprovalCheck,
    GitHubApprovalLedger,
    canonical_action_digest,
)
from rex.github_policy import (
    Decision,
    GitHubAuthority,
    GitHubGrant,
    GitHubOperation,
    GitHubRequest,
    GrantKind,
    RepositoryPolicy,
    agent_run_context,
)
from rex.github_service import GitHubAuthorizationError, GitHubService
from rex.policy import PolicyDecision
from rex.policy_engine import PolicyEngine

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
REPO = "example-owner/example-repo"
REF = "vault:synthetic/github-installation-1"
PERMS = {
    "metadata": "read",
    "contents": "write",
    "issues": "write",
    "pull_requests": "write",
    "administration": "write",
}


class _Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _grant(**overrides) -> GitHubGrant:
    values = {
        "kind": GrantKind.APP_INSTALLATION,
        "owner": "example-owner",
        "repositories": frozenset({REPO}),
        "permissions": dict(PERMS),
        "expires_at": NOW + timedelta(hours=1),
        "credential_ref": REF,
        "installation_id": 1,
        "rex_owner_user_id": "alice",
    }
    values.update(overrides)
    return GitHubGrant(**values)


def _setup(grants=None, *, require=frozenset()):
    clock = _Clock()
    ledger = GitHubApprovalLedger(clock=clock)
    policy = RepositoryPolicy(
        repository=REPO, allowed=frozenset(GitHubOperation), require_approval=require
    )
    held = grants if grants is not None else [_grant()]
    authority = GitHubAuthority(
        (lambda: tuple(held)) if isinstance(held, list) else held,
        (policy,),
        approvals=ledger,
        clock=clock,
    )
    return authority, ledger, clock, held


def _merge(**overrides) -> GitHubRequest:
    values = {
        "operation": GitHubOperation.MERGE,
        "repository": REPO,
        "owner": "example-owner",
        "branch": "main",
        "user_id": "alice",
        "action_digest": canonical_action_digest("merge", REPO, "main", {"pr": 7}),
    }
    values.update(overrides)
    return GitHubRequest(**values)


def _approve(authority, ledger, request=None, *, approver="alice", ttl=timedelta(minutes=5)):
    binding = authority.approval_binding_for(request or _merge())
    assert binding is not None
    return ledger.issue(binding, approved_by=approver, ttl=ttl)


@pytest.mark.parametrize("digest", ["fabricated", " ", "sha256:abc", "", "sha256:" + "0" * 64])
def test_arbitrary_strings_are_never_approval(digest) -> None:
    authority, _ledger, _clock, _held = _setup()
    decision = authority.evaluate(_merge(approval_digest=digest))
    assert decision.decision is Decision.REQUIRE_APPROVAL
    assert authority.authorize_mutation(_merge(approval_digest=digest)).decision is not (
        Decision.ALLOW
    )


def test_no_ledger_means_approval_required_even_with_a_string() -> None:
    authority = GitHubAuthority(
        (_grant(),),
        (RepositoryPolicy(repository=REPO, allowed=frozenset(GitHubOperation)),),
        clock=_Clock(),
    )
    assert authority.evaluate(_merge(approval_digest="anything")).decision is (
        Decision.REQUIRE_APPROVAL
    )


def test_ledger_issued_bound_approval_allows_once_then_replay_fails() -> None:
    authority, ledger, _clock, _held = _setup()
    approval_id = _approve(authority, ledger)
    request = _merge(approval_digest=approval_id)
    assert authority.evaluate(request).decision is Decision.ALLOW
    first = authority.authorize_mutation(request)
    assert first.allowed and first.credential_ref == REF
    replay = authority.authorize_mutation(request)
    assert replay.decision is Decision.REQUIRE_APPROVAL
    assert replay.reason == ApprovalCheck.CONSUMED.value


def test_expired_approval_is_refused() -> None:
    authority, ledger, clock, _held = _setup()
    approval_id = _approve(authority, ledger, ttl=timedelta(minutes=1))
    clock.now = NOW + timedelta(minutes=2)
    decision = authority.authorize_mutation(_merge(approval_digest=approval_id))
    assert decision.reason == ApprovalCheck.EXPIRED.value


@pytest.mark.parametrize(
    "changes",
    [
        {"user_id": "bob"},
        {"branch": "release"},
        {"action_digest": canonical_action_digest("merge", REPO, "main", {"pr": 8})},
        {"operation": GitHubOperation.RELEASE},
        {"user_id": None},
        {"action_digest": None},
    ],
)
def test_approval_does_not_transfer_to_a_different_request(changes) -> None:
    authority, ledger, _clock, _held = _setup()
    approval_id = _approve(authority, ledger)
    decision = authority.authorize_mutation(_merge(approval_digest=approval_id, **changes))
    expected = Decision.DENY if "user_id" in changes else Decision.REQUIRE_APPROVAL
    assert decision.decision is expected
    # The original exact request still works: nothing was consumed by the miss.
    assert authority.authorize_mutation(_merge(approval_digest=approval_id)).allowed


def test_approval_for_one_repository_does_not_cover_another() -> None:
    other = "example-owner/other-repo"
    grant = _grant(repositories=frozenset({REPO, other}))
    clock = _Clock()
    ledger = GitHubApprovalLedger(clock=clock)
    policies = tuple(
        RepositoryPolicy(repository=name, allowed=frozenset(GitHubOperation))
        for name in (REPO, other)
    )
    authority = GitHubAuthority((grant,), policies, approvals=ledger, clock=clock)
    approval_id = _approve(authority, ledger)
    decision = authority.authorize_mutation(_merge(repository=other, approval_digest=approval_id))
    assert decision.decision is Decision.REQUIRE_APPROVAL


def test_revocation_during_pending_work_denies_at_the_mutation_boundary() -> None:
    held = [_grant()]
    authority, ledger, _clock, _ = _setup(held)
    approval_id = _approve(authority, ledger)
    held[0] = _grant(revoked=True)
    decision = authority.authorize_mutation(_merge(approval_digest=approval_id))
    assert decision.decision is Decision.DENY and decision.reason == "grant_revoked"


def test_a_different_actual_credential_invalidates_the_approval() -> None:
    held = [_grant()]
    authority, ledger, _clock, _ = _setup(held)
    approval_id = _approve(authority, ledger)
    held[0] = _grant(credential_ref="vault:synthetic/another-installation", installation_id=2)
    decision = authority.authorize_mutation(_merge(approval_digest=approval_id))
    assert decision.reason == ApprovalCheck.MISMATCH.value


def test_policy_revision_change_invalidates_the_approval() -> None:
    clock = _Clock()
    ledger = GitHubApprovalLedger(clock=clock)
    v1 = RepositoryPolicy(repository=REPO, allowed=frozenset(GitHubOperation), policy_revision="1")
    v2 = RepositoryPolicy(repository=REPO, allowed=frozenset(GitHubOperation), policy_revision="2")
    first = GitHubAuthority((_grant(),), (v1,), approvals=ledger, clock=clock)
    approval_id = _approve(first, ledger)
    second = GitHubAuthority((_grant(),), (v2,), approvals=ledger, clock=clock)
    decision = second.authorize_mutation(_merge(approval_digest=approval_id))
    assert decision.reason == ApprovalCheck.MISMATCH.value


def test_one_user_cannot_approve_for_another() -> None:
    authority, ledger, _clock, _held = _setup()
    binding = authority.approval_binding_for(_merge())
    with pytest.raises(PermissionError):
        ledger.issue(binding, approved_by="bob")


def test_issue_rejects_unbounded_lifetimes_and_invalid_users() -> None:
    authority, ledger, _clock, _held = _setup()
    binding = authority.approval_binding_for(_merge())
    with pytest.raises(ValueError):
        ledger.issue(binding, approved_by="alice", ttl=timedelta(days=1))
    with pytest.raises(ValueError):
        ledger.issue(binding, approved_by="alice", ttl=timedelta(0))
    bad = ApprovalBinding(**{**binding.__dict__, "user_id": "../alice"})
    with pytest.raises(ValueError):
        ledger.issue(bad, approved_by="../alice")


def test_revoked_approval_is_refused() -> None:
    authority, ledger, _clock, _held = _setup()
    approval_id = _approve(authority, ledger)
    assert ledger.revoke_for_user("alice") == 1
    assert authority.authorize_mutation(_merge(approval_digest=approval_id)).reason == (
        ApprovalCheck.REVOKED.value
    )


def test_concurrent_consumers_get_exactly_one_success() -> None:
    authority, ledger, _clock, _held = _setup()
    approval_id = _approve(authority, ledger)
    request = _merge(approval_digest=approval_id)
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        results.append(authority.authorize_mutation(request).allowed)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1


def test_trusted_agent_context_cannot_be_cleared_by_a_request_flag() -> None:
    authority, ledger, _clock, _held = _setup()
    admin = _merge(operation=GitHubOperation.ADMIN, requested_by_agent=False)
    approval_id = _approve(authority, ledger, admin)
    with agent_run_context("synthetic-agent"):
        decision = authority.authorize_mutation(replace_digest(admin, approval_id))
    assert decision.decision is Decision.DENY and decision.reason == "agent_admin_forbidden"


def replace_digest(request: GitHubRequest, approval_id: str) -> GitHubRequest:
    from dataclasses import replace

    return replace(request, approval_digest=approval_id)


def test_ledger_persists_across_instances(tmp_path) -> None:
    path = tmp_path / "approvals.db"
    clock = _Clock()
    policy = RepositoryPolicy(repository=REPO, allowed=frozenset(GitHubOperation))
    first_ledger = GitHubApprovalLedger(path, clock=clock)
    authority = GitHubAuthority((_grant(),), (policy,), approvals=first_ledger, clock=clock)
    approval_id = _approve(authority, first_ledger)
    first_ledger.close()
    second_ledger = GitHubApprovalLedger(path, clock=clock)
    restarted = GitHubAuthority((_grant(),), (policy,), approvals=second_ledger, clock=clock)
    assert restarted.authorize_mutation(_merge(approval_digest=approval_id)).allowed
    assert not restarted.authorize_mutation(_merge(approval_digest=approval_id)).allowed
    assert approval_id not in path.read_bytes().decode("latin-1")


# --- Service boundary: altered arguments, replay, and credential binding ---------


def _service(authority) -> GitHubService:
    service = GitHubService(authority=authority)
    service._policy_engine = MagicMock()
    service._policy_engine.decide.return_value = PolicyDecision(allowed=True, reason="fixture")
    service._audit_logger = MagicMock()
    service._get_grant_token = lambda decision: (  # type: ignore[method-assign]
        "synthetic-token" if decision.credential_ref == REF else ""
    )
    return service


def _issue_response() -> MagicMock:
    response = MagicMock(status_code=201)
    response.json.return_value = {
        "number": 3,
        "title": "t",
        "body": "b",
        "state": "open",
        "html_url": f"https://github.com/{REPO}/issues/3",
        "user": {"login": "rex-app"},
        "created_at": "2026-11-21T12:00:00Z",
        "updated_at": "2026-11-21T12:00:00Z",
        "labels": [],
    }
    return response


def _issue_binding(authority, title: str, body: str) -> ApprovalBinding:
    request = GitHubRequest(
        operation=GitHubOperation.ISSUE_WRITE,
        repository=REPO,
        owner="example-owner",
        user_id="alice",
        action_digest=canonical_action_digest(
            "issue_write", REPO, None, {"title": title, "body": body, "labels": []}
        ),
    )
    binding = authority.approval_binding_for(request)
    assert binding is not None
    return binding


def test_service_consumes_a_bound_approval_once_and_uses_the_grant_credential() -> None:
    authority, ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    service = _service(authority)
    approval_id = ledger.issue(_issue_binding(authority, "t", "b"), approved_by="alice")
    with patch("requests.sessions.Session.request", return_value=_issue_response()) as request:
        issue = service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval_id)
        assert issue.number == 3
        # One write and its independent read-back, both with the grant credential.
        assert [c.kwargs["method"] for c in request.call_args_list] == ["POST", "GET"]
        assert {c.kwargs["headers"]["Authorization"] for c in request.call_args_list} == {
            "token synthetic-token"
        }
        with pytest.raises(GitHubAuthorizationError):
            service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval_id)
        assert request.call_count == 2


def test_issue_sends_reviewed_labels_when_caller_edits_original_list() -> None:
    authority, ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    service = _service(authority)
    labels = ["reviewed"]
    preview = service.preview_create_issue(REPO, "t", "b", labels, user_id="alice")
    assert preview.approval_binding is not None
    approval_id = ledger.issue(preview.approval_binding, approved_by="alice")

    def edit_labels(*_args, **_kwargs):
        labels[:] = ["unreviewed"]
        return PolicyDecision(allowed=True, reason="fixture")

    service._policy_engine.decide.side_effect = edit_labels
    response = _issue_response()
    response.json.return_value["labels"] = [{"name": "reviewed"}, {"name": "automatic"}]
    with patch("requests.sessions.Session.request", return_value=response) as request:
        service.create_issue(REPO, "t", "b", labels, user_id="alice", approval_id=approval_id)

    assert labels == ["unreviewed"]
    assert request.call_args_list[0].kwargs["json"]["labels"] == ["reviewed"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": "t", "body": "changed"},
        {"title": "changed", "body": "b"},
        {"title": "t", "body": "b", "labels": ["urgent"]},
    ],
)
def test_service_refuses_altered_arguments_without_network(kwargs) -> None:
    authority, ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    service = _service(authority)
    approval_id = ledger.issue(_issue_binding(authority, "t", "b"), approved_by="alice")

    def no_network(*args, **kw):
        raise AssertionError("a refused write must not reach the network")

    with patch("requests.sessions.Session.request", side_effect=no_network):
        with pytest.raises(GitHubAuthorizationError):
            service.create_issue(REPO, user_id="alice", approval_id=approval_id, **kwargs)


def test_service_refuses_a_fabricated_approval_without_network() -> None:
    authority, _ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    service = _service(authority)

    def no_network(*args, **kw):
        raise AssertionError("a refused write must not reach the network")

    with patch("requests.sessions.Session.request", side_effect=no_network):
        for fake in ("fabricated", " ", "sha256:abc"):
            with pytest.raises(GitHubAuthorizationError) as excinfo:
                service.create_issue(REPO, "t", "b", user_id="alice", approval_id=fake)
            assert excinfo.value.decision.decision is Decision.REQUIRE_APPROVAL


def test_tool_policy_approval_is_exact_and_consumed_once() -> None:
    authority, ledger, _clock, _held = _setup()
    service = _service(authority)
    auto_policy = service._policy_engine
    service._policy_engine = PolicyEngine()
    with patch("requests.sessions.Session.request", return_value=_issue_response()) as request:
        preview = service.preview_create_issue(REPO, "t", "b", user_id="alice")
        assert preview.decision.decision is Decision.REQUIRE_APPROVAL
        assert preview.approval_binding is not None
        approval_id = ledger.issue(preview.approval_binding, approved_by="alice")
        for body, approval in [("b", None), ("changed", approval_id)]:
            with pytest.raises(GitHubAuthorizationError):
                service.create_issue(REPO, "t", body, user_id="alice", approval_id=approval)
        request.assert_not_called()
        assert (
            service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval_id).number
            == 3
        )
        with pytest.raises(GitHubAuthorizationError):
            service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval_id)
        service._policy_engine = auto_policy
        with pytest.raises(GitHubAuthorizationError):
            service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval_id)
        assert [call.kwargs["method"] for call in request.call_args_list] == ["POST", "GET"]


def test_tool_policy_denial_is_previewed_and_keeps_approval_unspent() -> None:
    authority, ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    service = _service(authority)
    binding = _issue_binding(authority, "t", "b")
    approval_id = ledger.issue(binding, approved_by="alice")
    service._policy_engine.decide.return_value = PolicyDecision(
        allowed=False, denied=True, reason="fixture"
    )
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        preview = service.preview_create_issue(REPO, "t", "b", user_id="alice")
        assert preview.decision.decision is Decision.DENY
        with pytest.raises(GitHubAuthorizationError, match="tool_policy_denied"):
            service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval_id)
    assert ledger.check(approval_id, binding) is ApprovalCheck.VALID


# --- GHX-02 dry runs: evaluate the exact write, send and consume nothing ----------


def _no_network(*args, **kwargs):
    raise AssertionError("a dry run must not reach the network")


def _no_token(credential_name=None):
    raise AssertionError("a dry run must not read a credential")


@pytest.mark.parametrize("user_id", [None, "../alice", "bob"])
def test_write_preview_and_dispatch_refuse_out_of_scope_owner(user_id) -> None:
    authority, _ledger, _clock, _held = _setup([_grant(rex_owner_user_id="alice")])
    service = _service(authority)
    service._get_grant_token = _no_token  # type: ignore[method-assign]
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        preview = service.preview_create_issue(REPO, "t", "b", user_id=user_id)
        assert preview.decision.decision is Decision.DENY
        assert preview.decision.credential_ref is None
        assert preview.approval_binding is None
        with pytest.raises(GitHubAuthorizationError):
            service.create_issue(REPO, "t", "b", user_id=user_id)


def test_write_preview_keeps_the_grant_from_its_single_evaluation() -> None:
    original = _grant(rex_owner_user_id="alice")
    replacement = _grant(rex_owner_user_id="alice", credential_ref="vault:synthetic/replaced")
    snapshots = iter(
        [
            (_grant(rex_owner_user_id="bob"), original),
            (replacement,),
        ]
    )
    authority, ledger, _clock, _held = _setup(
        lambda: next(snapshots), require=frozenset({GitHubOperation.ISSUE_WRITE})
    )
    service = _service(authority)
    service._get_grant_token = _no_token  # type: ignore[method-assign]
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        preview = service.preview_create_issue(REPO, "t", "b", user_id="alice")
        assert preview.decision.decision is Decision.REQUIRE_APPROVAL
        assert preview.approval_binding is not None
        assert preview.decision.credential_ref == preview.approval_binding.credential_ref == REF
        approval = ledger.issue(preview.approval_binding, approved_by="alice")
        with pytest.raises(GitHubAuthorizationError) as error:
            service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval)
        assert error.value.decision.decision is Decision.REQUIRE_APPROVAL


@pytest.mark.parametrize(
    "grants",
    [
        [_grant(rex_owner_user_id=None)],
        [
            _grant(rex_owner_user_id="alice"),
            _grant(rex_owner_user_id="alice", credential_ref="vault:synthetic/duplicate"),
        ],
    ],
)
def test_write_preview_refuses_unbound_or_ambiguous_grants(grants) -> None:
    authority, _ledger, _clock, _held = _setup(grants)
    preview = _service(authority).preview_create_issue(REPO, "t", "b", user_id="alice")
    assert preview.decision.decision is Decision.DENY
    assert preview.approval_binding is None


def test_preview_reports_the_binding_a_human_must_approve_without_side_effects() -> None:
    authority, ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    service = _service(authority)
    real_token = service._get_grant_token
    service._get_grant_token = _no_token  # type: ignore[method-assign]
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        preview = service.preview_create_issue(REPO, "t", "b", user_id="alice")
    assert preview.decision.decision is Decision.REQUIRE_APPROVAL
    assert preview.approval_binding == _issue_binding(authority, "t", "b")
    assert (preview.method, preview.endpoint) == ("POST", f"/repos/{REPO}/issues")
    summary = preview.summary()
    assert summary["approval_required"] is True and summary["dry_run"] is True
    assert "t" not in summary.values() and "b" not in summary.values()

    # Approving exactly the previewed binding lets the identical real write run once.
    approval_id = ledger.issue(preview.approval_binding, approved_by="alice")
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        checked = service.preview_create_issue(
            REPO, "t", "b", user_id="alice", approval_id=approval_id
        )
        again = service.preview_create_issue(
            REPO, "t", "b", user_id="alice", approval_id=approval_id
        )
    assert checked.decision.allowed and again.decision.allowed  # checked, not consumed
    service._get_grant_token = real_token  # type: ignore[method-assign]
    with patch("requests.sessions.Session.request", return_value=_issue_response()) as request:
        service.create_issue(REPO, "t", "b", user_id="alice", approval_id=approval_id)
        writes = [c for c in request.call_args_list if c.kwargs["method"] == "POST"]
        assert len(writes) == 1
        assert writes[0].kwargs["url"].endswith(preview.endpoint)
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        spent = service.preview_create_issue(
            REPO, "t", "b", user_id="alice", approval_id=approval_id
        )
    assert spent.decision.decision is Decision.REQUIRE_APPROVAL


def test_preview_of_a_changed_write_does_not_reuse_an_approval() -> None:
    authority, ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    service = _service(authority)
    approval_id = ledger.issue(_issue_binding(authority, "t", "b"), approved_by="alice")
    changed = service.preview_create_issue(
        REPO, "t", "changed", user_id="alice", approval_id=approval_id
    )
    assert changed.decision.decision is Decision.REQUIRE_APPROVAL
    assert changed.approval_binding != _issue_binding(authority, "t", "b")


def test_preview_without_an_acting_user_reports_identity_required() -> None:
    authority, _ledger, _clock, _held = _setup(require=frozenset({GitHubOperation.ISSUE_WRITE}))
    preview = _service(authority).preview_create_issue(REPO, "t", "b")
    summary = preview.summary()
    assert summary["decision"] == "deny"
    assert summary["reason"] == "write_identity_required"
    assert summary["approval_required"] is False
    assert summary["approval_binding_ready"] is False


def test_preview_without_an_authority_is_denied() -> None:
    service = GitHubService(authority=None)
    service._get_grant_token = _no_token  # type: ignore[method-assign]
    with patch("requests.sessions.Session.request", side_effect=_no_network):
        preview = service.preview_create_pr(REPO, "feature", "main", "t", "b", user_id="alice")
    assert preview.decision.decision is Decision.DENY
    assert preview.decision.reason == "authority_not_configured"
    assert preview.approval_binding is None


@pytest.mark.parametrize(
    ("preview_call", "write_call", "method"),
    [
        (
            lambda s: s.preview_comment_issue(REPO, 7, "c", user_id="alice"),
            lambda s: s.comment_issue(REPO, 7, "c", user_id="alice"),
            "POST",
        ),
        (
            lambda s: s.preview_create_pr(REPO, "feature", "main", "t", "b", user_id="alice"),
            lambda s: s.create_pr(REPO, "feature", "main", "t", "b", user_id="alice"),
            "POST",
        ),
        (
            lambda s: s.preview_create_commit(
                REPO, "docs/a.md", "m", "text", branch="feature", user_id="alice"
            ),
            lambda s: s.create_commit(
                REPO, "docs/a.md", "m", "text", branch="feature", user_id="alice"
            ),
            "PUT",
        ),
    ],
)
def test_preview_matches_the_real_request_for_each_write(preview_call, write_call, method) -> None:
    authority, _ledger, _clock, _held = _setup()
    service = _service(authority)
    preview = preview_call(service)
    assert preview.decision.allowed and preview.approval_binding is None
    assert preview.method == method
    with patch("requests.sessions.Session.request", return_value=MagicMock()) as request:
        try:
            write_call(service)
        except RuntimeError:
            pass  # the synthetic response is not a real GitHub body
    assert request.call_count == 1
    assert request.call_args.kwargs["method"] == method
    assert request.call_args.kwargs["url"].endswith(preview.endpoint)
