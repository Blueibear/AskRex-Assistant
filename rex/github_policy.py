"""Least-privilege GitHub capability model (GHX-01 foundation).

This module decides whether a requested GitHub operation may run, without
contacting GitHub.  It is the authority layer the GitHub service consults
before every call, so a UI check, a tool's success flag, or a model claim can
never stand in for it.

Effective authority is the intersection of:

1. the credential grant actually held (a short-lived GitHub App installation
   or an explicitly scoped user authorization), including its repositories,
   owner, GitHub permission levels, expiry, and revocation state;
2. the Rex owner policy for that repository (which operation classes are
   allowed, which need human approval, and which branches are protected);
3. permanent invariants that no grant or policy can lift: no self-escalation
   of permissions, no installation-scope expansion, no protection weakening,
   no check bypass, and no force push to a protected branch.

Every denial carries a stable reason code.  Decisions are content-free and
safe to audit: no tokens, file contents, or request bodies.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum

from rex.credential_vault import validate_credential_ref
from rex.github_approvals import ApprovalBinding, ApprovalCheck, GitHubApprovalLedger
from rex.identity import validate_user_id


class GitHubOperation(StrEnum):
    """Operation classes, ordered from least to most consequential."""

    READ = "read"  # repo metadata, files, issues, PRs, checks, logs
    ISSUE_WRITE = "issue_write"  # issues, labels, comments
    BRANCH_WRITE = "branch_write"  # create a non-protected branch
    CODE_WRITE = "code_write"  # commit to a non-protected branch
    PR_WRITE = "pr_write"  # open or update a pull request
    WORKFLOW_RUN = "workflow_run"  # dispatch or rerun an Actions workflow
    MERGE = "merge"
    RELEASE = "release"
    REPO_CREATE = "repo_create"
    ADMIN = "admin"  # settings, collaborators, webhooks, protections
    DESTRUCTIVE = "destructive"  # delete, transfer, archive


class Decision(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class GrantKind(StrEnum):
    APP_INSTALLATION = "app_installation"
    USER_AUTHORIZATION = "user_authorization"


# Minimum GitHub permission (name, level) each operation needs.  Levels are
# GitHub App permission levels: "read" < "write" < "admin".
_REQUIRED_PERMISSIONS: Mapping[GitHubOperation, tuple[tuple[str, str], ...]] = {
    GitHubOperation.READ: (("metadata", "read"),),
    GitHubOperation.ISSUE_WRITE: (("issues", "write"),),
    GitHubOperation.BRANCH_WRITE: (("contents", "write"),),
    GitHubOperation.CODE_WRITE: (("contents", "write"),),
    GitHubOperation.PR_WRITE: (("pull_requests", "write"),),
    GitHubOperation.WORKFLOW_RUN: (("actions", "write"),),
    GitHubOperation.MERGE: (("contents", "write"), ("pull_requests", "write")),
    GitHubOperation.RELEASE: (("contents", "write"),),
    GitHubOperation.REPO_CREATE: (("administration", "write"),),
    GitHubOperation.ADMIN: (("administration", "write"),),
    GitHubOperation.DESTRUCTIVE: (("administration", "write"),),
}
_LEVELS = {"none": 0, "read": 1, "write": 2, "admin": 3}

# Operations that always need explicit human approval, whatever the policy.
ALWAYS_HUMAN_GATED = frozenset(
    {
        GitHubOperation.MERGE,
        GitHubOperation.RELEASE,
        GitHubOperation.REPO_CREATE,
        GitHubOperation.ADMIN,
        GitHubOperation.DESTRUCTIVE,
    }
)
# Operations an agent or automation may never request, even with approval.
AGENT_FORBIDDEN = frozenset({GitHubOperation.ADMIN, GitHubOperation.DESTRUCTIVE})

# Additional restriction for automation outside AgentRuntime. A request
# flag may add a restriction but cannot remove either trusted context.
_AGENT_RUN: ContextVar[str | None] = ContextVar("askrex_github_agent_run", default=None)


@contextmanager
def agent_run_context(agent_id: str) -> Iterator[None]:
    """Mark GitHub requests made inside this context as agent-originated."""
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise ValueError("agent_id is required")
    token = _AGENT_RUN.set(agent_id)
    try:
        yield
    finally:
        _AGENT_RUN.reset(token)


def current_agent_run() -> str | None:
    """Keep even a closing or cancelled invocation restricted until scope exit."""
    from rex.agents.invocation import current_agent_invocation

    invocation = current_agent_invocation()
    if invocation is not None:
        return invocation.run.agent_id
    return _AGENT_RUN.get()


@dataclass(frozen=True)
class GitHubGrant:
    """A credential grant Rex actually holds (never the token itself)."""

    kind: GrantKind
    owner: str
    repositories: frozenset[str]  # "owner/name", lowercase; empty means none
    permissions: Mapping[str, str]
    expires_at: datetime
    credential_ref: str  # opaque vault reference
    installation_id: int | None = None
    revoked: bool = False
    rex_owner_user_id: str | None = None
    observation_repository_id: int | None = None
    require_human_approval: bool = False

    def __post_init__(self) -> None:
        if self.expires_at.tzinfo is None:
            raise ValueError("grant expiry must be timezone-aware")
        if self.rex_owner_user_id is not None:
            validate_user_id(self.rex_owner_user_id)
        object.__setattr__(
            self, "repositories", frozenset(repo.lower() for repo in self.repositories)
        )
        object.__setattr__(self, "owner", self.owner.lower())


@dataclass(frozen=True)
class RepositoryPolicy:
    """The Rex owner's policy for one repository."""

    repository: str  # "owner/name"
    allowed: frozenset[GitHubOperation]
    require_approval: frozenset[GitHubOperation] = frozenset()
    protected_branches: frozenset[str] = frozenset({"main", "master"})
    policy_revision: str = "1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "repository", self.repository.lower())


@dataclass(frozen=True)
class GitHubRequest:
    operation: GitHubOperation
    repository: str | None  # None only for REPO_CREATE
    owner: str
    branch: str | None = None
    force_push: bool = False
    changes_permissions: bool = False
    weakens_protection: bool = False
    bypasses_checks: bool = False
    requested_by_agent: bool = False
    # Opaque reference to a ledger-issued approval.  A free-form string here
    # is never itself an approval (F3); it only names a record to look up.
    approval_digest: str | None = None
    # The acting Rex user and the digest of the canonical operation arguments.
    # Both are required to match an approval binding; first-party service
    # code computes the digest from the arguments it will send.
    user_id: str | None = None
    action_digest: str | None = None
    # The enclosing Rex tool policy may require stricter approval.
    require_human_approval: bool = False


@dataclass(frozen=True)
class GitHubDecision:
    decision: Decision
    reason: str
    operation: GitHubOperation
    repository: str | None
    policy_revision: str | None = None
    missing_permissions: tuple[str, ...] = field(default_factory=tuple)
    # The vault reference of the grant this decision evaluated.  The caller
    # must use exactly this credential for the mutation.
    credential_ref: str | None = None
    # Exact binding from the evaluated grant. A required approval can be
    # previewed with it. An allowed decision must consume it before mutation.
    approval_binding: ApprovalBinding | None = None
    rex_owner_user_id: str | None = field(default=None, repr=False)

    @property
    def allowed(self) -> bool:
        return self.decision is Decision.ALLOW

    def audit_record(self) -> dict[str, object]:
        """Content-free fields suitable for the audit log."""
        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "operation": self.operation.value,
            "repository": self.repository,
            "policy_revision": self.policy_revision,
            "missing_permissions": list(self.missing_permissions),
        }


def _deny(
    request: GitHubRequest, reason: str, policy: RepositoryPolicy | None = None, **extra
) -> GitHubDecision:
    return GitHubDecision(
        Decision.DENY,
        reason,
        request.operation,
        request.repository,
        policy.policy_revision if policy else None,
        **extra,
    )


class GitHubAuthority:
    """Evaluates GitHub requests against held grants and owner policy."""

    def __init__(
        self,
        grants: tuple[GitHubGrant, ...] | Callable[[], Iterable[GitHubGrant]],
        policies: tuple[RepositoryPolicy, ...],
        *,
        approvals: GitHubApprovalLedger | None = None,
        clock=lambda: datetime.now(UTC),
    ) -> None:
        # A callable grant source is re-read on every evaluation, so a grant
        # revoked or expired while work is pending is seen at the mutation
        # boundary rather than trusted from an earlier snapshot.
        self._grant_source: Callable[[], Iterable[GitHubGrant]] = (
            grants if callable(grants) else (lambda: tuple(grants))
        )
        self._policies = {policy.repository: policy for policy in policies}
        self._approvals = approvals
        self._clock = clock

    def evaluate(self, request: GitHubRequest) -> GitHubDecision:
        return self._evaluate(request)

    def evaluate_repository_observation(
        self,
        repository: str,
        *,
        repository_id: int,
        rex_owner_user_id: str,
        credential_ref: str,
        policy_revision: str,
    ) -> GitHubDecision:
        """Require an exact Rex-owner binding for an unattended metadata read."""
        request = GitHubRequest(
            GitHubOperation.READ,
            repository,
            owner=repository.split("/", 1)[0],
            requested_by_agent=True,
            user_id=validate_user_id(rex_owner_user_id),
        )
        if type(repository_id) is not int or not 0 < repository_id < 2**63:
            return _deny(request, "observation_repository_id_invalid")
        decision = self._evaluate(
            request,
            observation_credential=validate_credential_ref(credential_ref),
            observation_repository_id=repository_id,
        )
        if decision.allowed and decision.policy_revision != policy_revision:
            return _deny(request, "observation_policy_changed")
        return decision

    def _evaluate(
        self,
        request: GitHubRequest,
        *,
        observation_credential: str | None = None,
        observation_repository_id: int | None = None,
    ) -> GitHubDecision:
        # Permanent invariants come first: no grant or policy lifts them.
        if request.changes_permissions:
            return _deny(request, "self_escalation_forbidden")
        if request.weakens_protection:
            return _deny(request, "protection_weakening_forbidden")
        if request.bypasses_checks:
            return _deny(request, "check_bypass_forbidden")
        by_agent = request.requested_by_agent or current_agent_run() is not None
        if by_agent and request.operation in AGENT_FORBIDDEN:
            return _deny(request, "agent_admin_forbidden")

        repository = request.repository.lower() if request.repository else None
        owner = request.owner.lower()
        if request.operation is GitHubOperation.REPO_CREATE:
            if repository is not None:
                return _deny(request, "repository_must_not_exist")
            policy = None
        else:
            if repository is None or "/" not in repository:
                return _deny(request, "repository_required")
            if repository.split("/", 1)[0] != owner:
                return _deny(request, "wrong_owner")
            policy = self._policies.get(repository)
            if policy is None:
                return _deny(request, "no_repository_policy")
            if request.operation not in policy.allowed:
                return _deny(request, "operation_not_allowed_by_policy", policy)
            protected = request.branch is not None and request.branch in policy.protected_branches
            if protected and request.force_push:
                return _deny(request, "force_push_protected_forbidden", policy)
            if protected and request.operation in {
                GitHubOperation.BRANCH_WRITE,
                GitHubOperation.CODE_WRITE,
            }:
                return _deny(request, "protected_branch_write_forbidden", policy)

        if observation_credential is None:
            is_write = request.operation is not GitHubOperation.READ
            if is_write:
                if request.user_id is None:
                    return _deny(request, "write_identity_required", policy)
                try:
                    validate_user_id(request.user_id)
                except ValueError:
                    return _deny(request, "write_identity_required", policy)
            grant, failure = self._grant_for(repository, owner, request.user_id, is_write=is_write)
        else:
            matching = [
                candidate
                for candidate in self._grant_source()
                if candidate.rex_owner_user_id == request.user_id
                and candidate.owner == owner
                and candidate.credential_ref == observation_credential
            ]
            if len(matching) != 1:
                return _deny(request, "observation_grant_not_unique", policy)
            grant = matching[0]
            if grant.revoked or grant.expires_at <= self._clock():
                return _deny(request, "observation_grant_inactive", policy)
            if (
                grant.kind is not GrantKind.APP_INSTALLATION
                or type(grant.installation_id) is not int
                or not 0 < grant.installation_id < 2**63
            ):
                return _deny(request, "observation_installation_required", policy)
            if (
                type(grant.observation_repository_id) is not int
                or grant.observation_repository_id != observation_repository_id
                or grant.repositories != frozenset({repository})
                or dict(grant.permissions) != {"metadata": "read"}
            ):
                return _deny(request, "observation_grant_scope_mismatch", policy)
            failure = "allowed"
        if grant is None:
            return _deny(request, failure, policy)
        if (
            request.operation is GitHubOperation.ISSUE_WRITE
            and grant.kind is GrantKind.APP_INSTALLATION
            and (by_agent or current_agent_run() is not None)
        ):
            return _deny(request, "agent_issue_app_forbidden", policy)
        missing = tuple(
            name
            for name, level in _REQUIRED_PERMISSIONS[request.operation]
            if _LEVELS.get(grant.permissions.get(name, "none"), 0) < _LEVELS[level]
        )
        if missing:
            return _deny(request, "insufficient_grant", policy, missing_permissions=missing)

        revision = policy.policy_revision if policy else None
        needs_approval = (
            request.require_human_approval
            or (grant.require_human_approval and request.operation is not GitHubOperation.READ)
            or request.operation in ALWAYS_HUMAN_GATED
            or (policy is not None and request.operation in policy.require_approval)
            or (
                request.operation is not GitHubOperation.READ
                and request.approval_digest is not None
            )
        )
        binding: ApprovalBinding | None = None
        if needs_approval:
            # Only a current ledger record bound to this exact user, repo,
            # operation, branch, argument digest, credential grant, and
            # policy revision counts.  Any other string, a well-formed hash,
            # or a missing ledger is "approval required", never "allow".
            binding = self._binding(request, grant, revision)
            status = self._approval_status(request, binding)
            if status is not ApprovalCheck.VALID:
                return GitHubDecision(
                    Decision.REQUIRE_APPROVAL,
                    "human_approval_required" if request.approval_digest is None else status.value,
                    request.operation,
                    request.repository,
                    revision,
                    credential_ref=grant.credential_ref,
                    approval_binding=binding,
                )
        return GitHubDecision(
            Decision.ALLOW,
            "allowed",
            request.operation,
            request.repository,
            revision,
            credential_ref=grant.credential_ref,
            approval_binding=binding,
            rex_owner_user_id=grant.rex_owner_user_id,
        )

    def authorize_mutation(self, request: GitHubRequest) -> GitHubDecision:
        """Re-evaluate immediately before a mutation and consume its approval once.

        Call this at the actual mutation boundary.  It re-reads current
        grants (so revocation during pending work is honored) and atomically
        consumes any approval the decision relies on, so a replayed or racing
        second attempt is refused.
        """
        decision = self.evaluate(request)
        if not decision.allowed or decision.approval_binding is None:
            return decision
        if self._approvals is None:
            return GitHubDecision(
                Decision.REQUIRE_APPROVAL,
                ApprovalCheck.UNKNOWN.value,
                request.operation,
                request.repository,
                decision.policy_revision,
                credential_ref=decision.credential_ref,
            )
        status = self._approvals.consume(request.approval_digest, decision.approval_binding)
        if status is not ApprovalCheck.VALID:
            return GitHubDecision(
                Decision.REQUIRE_APPROVAL,
                status.value,
                request.operation,
                request.repository,
                decision.policy_revision,
                credential_ref=decision.credential_ref,
            )
        return decision

    def write_grant_is_current(self, decision: GitHubDecision) -> bool:
        """Check transport admission without checking or consuming approval again."""
        if (
            not decision.allowed
            or decision.operation is GitHubOperation.READ
            or not decision.repository
            or not decision.rex_owner_user_id
        ):
            return False
        repository = decision.repository.lower()
        policy = self._policies.get(repository)
        if (
            policy is None
            or policy.policy_revision != decision.policy_revision
            or decision.operation not in policy.allowed
        ):
            return False
        grant, _ = self._grant_for(
            repository, repository.split("/", 1)[0], decision.rex_owner_user_id, is_write=True
        )
        return (
            grant is not None
            and grant.credential_ref == decision.credential_ref
            and grant.expires_at > self._clock()
            and not (
                decision.operation is GitHubOperation.ISSUE_WRITE
                and grant.kind is GrantKind.APP_INSTALLATION
                and current_agent_run() is not None
            )
            and (not grant.require_human_approval or decision.approval_binding is not None)
            and (
                decision.approval_binding is None
                or grant.installation_id == decision.approval_binding.installation_id
            )
            and all(
                _LEVELS.get(grant.permissions.get(name, "none"), 0) >= _LEVELS[level]
                for name, level in _REQUIRED_PERMISSIONS[decision.operation]
            )
        )

    def approval_binding_for(self, request: GitHubRequest) -> ApprovalBinding | None:
        """The binding a human must approve for *request*, or ``None``.

        A trusted approval surface shows the user this request and, after
        explicit confirmation, issues a ledger approval for this binding.
        """
        decision = self.evaluate(replace(request, approval_digest=None))
        if decision.decision is not Decision.REQUIRE_APPROVAL:
            return None
        return decision.approval_binding

    @staticmethod
    def _binding(
        request: GitHubRequest, grant: GitHubGrant, revision: str | None
    ) -> ApprovalBinding | None:
        if not request.user_id or not request.action_digest:
            return None
        return ApprovalBinding(
            user_id=request.user_id,
            repository=request.repository.lower() if request.repository else None,
            operation=request.operation.value,
            branch=request.branch,
            action_digest=request.action_digest,
            credential_ref=grant.credential_ref,
            installation_id=grant.installation_id,
            policy_revision=revision,
        )

    def _approval_status(
        self, request: GitHubRequest, binding: ApprovalBinding | None
    ) -> ApprovalCheck:
        if self._approvals is None or request.approval_digest is None:
            return ApprovalCheck.UNKNOWN
        if binding is None:
            return ApprovalCheck.MISMATCH
        return self._approvals.check(request.approval_digest, binding)

    def _grant_for(
        self, repository: str | None, owner: str, user_id: str | None, *, is_write: bool
    ) -> tuple[GitHubGrant | None, str]:
        now = self._clock()
        failure = "no_grant"
        selected = None
        for grant in self._grant_source():
            if grant.observation_repository_id is not None:
                continue
            if grant.rex_owner_user_id != user_id and (
                is_write or grant.rex_owner_user_id is not None
            ):
                continue
            if grant.owner != owner:
                failure = "wrong_owner" if failure == "no_grant" else failure
                continue
            if repository is not None and repository not in grant.repositories:
                failure = "repository_not_in_grant"
                continue
            if grant.revoked:
                failure = "grant_revoked"
                continue
            if grant.expires_at <= now:
                failure = "grant_expired"
                continue
            if not is_write:
                return grant, "allowed"
            if selected is not None:
                return None, "write_grant_ambiguous"
            selected = grant
        return (selected, "allowed") if selected is not None else (None, failure)


__all__ = [
    "AGENT_FORBIDDEN",
    "ALWAYS_HUMAN_GATED",
    "Decision",
    "GitHubAuthority",
    "GitHubDecision",
    "GitHubGrant",
    "GitHubOperation",
    "GitHubRequest",
    "GrantKind",
    "RepositoryPolicy",
    "agent_run_context",
    "current_agent_run",
]
