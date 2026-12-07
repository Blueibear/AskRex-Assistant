"""
GitHub integration service.

Provides GitHub API integration with:
- Repository listing
- Pull request management
- Issue management
- Branch and commit operations
- Policy-gated write operations
- Credential manager integration
"""

import base64
import hashlib
import json
import logging
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from rex.audit import LogEntry, get_audit_logger
from rex.contracts.core import ToolCall
from rex.credentials import get_credential_manager
from rex.github_approvals import ApprovalBinding, canonical_action_digest
from rex.github_policy import (
    Decision,
    GitHubAuthority,
    GitHubDecision,
    GitHubOperation,
    GitHubRequest,
)
from rex.policy_engine import get_policy_engine
from rex.retry import RetryPolicy, retry_call

logger = logging.getLogger(__name__)


class GitHubAuthorizationError(PermissionError):
    """A GHX-01 denial or missing approval; carries the content-free decision."""

    def __init__(self, decision: GitHubDecision) -> None:
        super().__init__(f"GitHub operation not authorized: {decision.reason}")
        self.decision = decision


@dataclass(frozen=True)
class _WriteSpec:
    """One GitHub write as both the real call and its preview compute it."""

    operation: GitHubOperation
    method: str
    endpoint: str
    branch: str | None
    arguments: dict[str, Any]


def _issue_spec(repo: str, title: str, body: str, labels: list[str] | None) -> _WriteSpec:
    return _WriteSpec(
        GitHubOperation.ISSUE_WRITE,
        "POST",
        f"/repos/{repo}/issues",
        None,
        {"title": title, "body": body, "labels": sorted(labels or [])},
    )


def _comment_spec(repo: str, issue_number: int, comment: str) -> _WriteSpec:
    return _WriteSpec(
        GitHubOperation.ISSUE_WRITE,
        "POST",
        f"/repos/{repo}/issues/{issue_number}/comments",
        None,
        {"issue_number": issue_number, "comment": comment},
    )


def _pr_spec(repo: str, head: str, base: str, title: str, body: str) -> _WriteSpec:
    return _WriteSpec(
        GitHubOperation.PR_WRITE,
        "POST",
        f"/repos/{repo}/pulls",
        head,
        {"base": base, "title": title, "body": body},
    )


def _commit_spec(
    repo: str, path: str, message: str, content: str, branch: str, sha: str | None
) -> _WriteSpec:
    return _WriteSpec(
        GitHubOperation.CODE_WRITE,
        "PUT",
        f"/repos/{repo}/contents/{path}",
        branch,
        {
            "path": path,
            "message": message,
            "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
            "sha": sha,
        },
    )


@dataclass(frozen=True)
class GitHubWritePreview:
    """What a GitHub write would do, evaluated without a token, network or approval use.

    ``decision`` is the current authority evaluation of the exact request. When it
    is ``require_approval``, ``approval_binding`` is what a trusted human surface
    must show and approve; a preview never issues or consumes an approval.
    """

    operation: GitHubOperation
    method: str
    endpoint: str
    branch: str | None
    action_digest: str
    decision: GitHubDecision
    approval_binding: ApprovalBinding | None

    def summary(self) -> dict[str, object]:
        """Content-free fields: no titles, bodies, file contents or tokens."""
        return {
            "dry_run": True,
            "operation": self.operation.value,
            "method": self.method,
            "repository": self.decision.repository,
            "branch": self.branch,
            "action_digest": self.action_digest,
            "decision": self.decision.decision.value,
            "reason": self.decision.reason,
            "approval_required": self.decision.decision is Decision.REQUIRE_APPROVAL,
            # False when approval is required but no binding could be formed,
            # for example without an acting user.
            "approval_binding_ready": self.approval_binding is not None,
        }


@dataclass
class Repository:
    """GitHub repository information."""

    name: str
    full_name: str
    owner: str
    url: str
    description: str | None
    private: bool
    default_branch: str


@dataclass
class PullRequest:
    """GitHub pull request information."""

    number: int
    title: str
    state: str
    url: str
    author: str
    head_branch: str
    base_branch: str
    created_at: str
    updated_at: str


@dataclass
class Issue:
    """GitHub issue information."""

    number: int
    title: str
    state: str
    url: str
    author: str
    created_at: str
    updated_at: str
    labels: list[str]


class GitHubService:
    """
    Service for GitHub API integration.

    Features:
    - List repositories and pull requests
    - Create issues and pull requests
    - Comment on issues/PRs
    - Apply patches to branches
    - Policy checks for write operations
    - Credential manager integration
    """

    def __init__(
        self,
        credential_name: str = "github",
        api_base: str = "https://api.github.com",
        mock_mode: bool = False,
        mock_data_path: str | None = None,
        authority: GitHubAuthority | None = None,
    ):
        """
        Initialize GitHub service.

        Args:
            credential_name: Name of credential in credential manager
            api_base: GitHub API base URL
            mock_mode: Use mock data instead of real API calls
            mock_data_path: Path to mock data JSON file
            authority: GHX-01 least-privilege authority.  When configured,
                every GitHub write is evaluated against the held grant and
                the owner's repository policy before any network call.
        """
        self.credential_name = credential_name
        self.api_base = api_base
        self.mock_mode = mock_mode
        self.mock_data_path = mock_data_path or "data/mock_github.json"

        self._credential_manager = get_credential_manager()
        self._audit_logger = get_audit_logger()
        self._policy_engine = get_policy_engine()
        self._authority = authority

        # Load mock data if in mock mode
        self._mock_data = {}
        if self.mock_mode and Path(self.mock_data_path).exists():
            with open(self.mock_data_path) as f:
                self._mock_data = json.load(f)

    def authorize(
        self,
        operation: GitHubOperation,
        repo: str,
        *,
        branch: str | None = None,
        approval_digest: str | None = None,
        user_id: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> GitHubDecision | None:
        """Authorize a write at the mutation boundary; fail closed (F3).

        Without a configured authority every write is denied with
        ``authority_not_configured``; there is no legacy fallback that writes
        with a personal token.  The only exception is ``mock_mode``, where
        :meth:`_make_request` never contacts GitHub, so ``None`` is returned.

        With an authority, the request is re-evaluated against current grants
        and policy, and any required human approval is consumed exactly once
        from the approval ledger.  ``arguments`` are the material operation
        arguments; their canonical digest binds the approval, so an altered
        argument invalidates it.  Raises :class:`GitHubAuthorizationError` for
        a denial or a missing approval, so no request is sent.
        """
        owner = repo.split("/", 1)[0] if "/" in repo else ""
        if self._authority is None:
            if self.mock_mode:
                return None
            raise GitHubAuthorizationError(
                GitHubDecision(Decision.DENY, "authority_not_configured", operation, repo)
            )
        digest = canonical_action_digest(operation.value, repo, branch, dict(arguments or {}))
        decision = self._authority.authorize_mutation(
            GitHubRequest(
                operation=operation,
                repository=repo,
                owner=owner,
                branch=branch,
                approval_digest=approval_digest,
                user_id=user_id,
                action_digest=digest,
            )
        )
        if not decision.allowed:
            raise GitHubAuthorizationError(decision)
        return decision

    def _preview(
        self,
        spec: _WriteSpec,
        repo: str,
        *,
        user_id: str | None,
        approval_id: str | None,
    ) -> GitHubWritePreview:
        """Evaluate *spec* against current grants and policy; send and consume nothing.

        The authority's ``evaluate`` only checks a supplied approval, so a later
        real write can still consume it. No credential is read.
        """
        owner = repo.split("/", 1)[0] if "/" in repo else ""
        digest = canonical_action_digest(spec.operation.value, repo, spec.branch, spec.arguments)
        request = GitHubRequest(
            operation=spec.operation,
            repository=repo,
            owner=owner,
            branch=spec.branch,
            approval_digest=approval_id,
            user_id=user_id,
            action_digest=digest,
        )
        if self._authority is None:
            decision = GitHubDecision(
                Decision.DENY, "authority_not_configured", spec.operation, repo
            )
            binding = None
        else:
            decision = self._authority.evaluate(request)
            binding = (
                self._authority.approval_binding_for(request)
                if decision.decision is Decision.REQUIRE_APPROVAL
                else None
            )
        return GitHubWritePreview(
            spec.operation, spec.method, spec.endpoint, spec.branch, digest, decision, binding
        )

    def preview_create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> GitHubWritePreview:
        """Dry run of :meth:`create_issue`."""
        return self._preview(
            _issue_spec(repo, title, body, labels), repo, user_id=user_id, approval_id=approval_id
        )

    def preview_comment_issue(
        self,
        repo: str,
        issue_number: int,
        comment: str,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> GitHubWritePreview:
        """Dry run of :meth:`comment_issue`."""
        return self._preview(
            _comment_spec(repo, issue_number, comment),
            repo,
            user_id=user_id,
            approval_id=approval_id,
        )

    def preview_create_pr(
        self,
        repo: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> GitHubWritePreview:
        """Dry run of :meth:`create_pr`."""
        return self._preview(
            _pr_spec(repo, head_branch, base_branch, title, body),
            repo,
            user_id=user_id,
            approval_id=approval_id,
        )

    def preview_create_commit(
        self,
        repo: str,
        path: str,
        message: str,
        content: str,
        branch: str = "main",
        sha: str | None = None,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> GitHubWritePreview:
        """Dry run of :meth:`create_commit`."""
        return self._preview(
            _commit_spec(repo, path, message, content, branch, sha),
            repo,
            user_id=user_id,
            approval_id=approval_id,
        )

    def _get_token(self, credential_name: str | None = None) -> str:
        """Get a GitHub token from the credential manager.

        Writes pass the vault reference of the grant their decision evaluated,
        so the credential used is the one the authority checked.
        """
        token = get_credential_manager().get_token(credential_name or self.credential_name)
        if token is None or not token.strip():
            raise ValueError("GitHub token not found")
        return token

    def _make_request(
        self,
        method: str,
        endpoint: str,
        data: dict | None = None,
        params: dict | None = None,
        *,
        decision: GitHubDecision | None = None,
    ) -> dict[str, Any]:
        """
        Make a GitHub API request.

        Args:
            method: HTTP method (GET, POST, PUT, PATCH, DELETE)
            endpoint: API endpoint (e.g., "/user/repos")
            data: Request body data
            params: Query parameters
            decision: For writes, the allowed GHX-01 decision from
                :meth:`authorize`.  A write without one is refused, and the
                token used is the evaluated grant's credential reference.

        Returns:
            Response JSON data
        """
        if self.mock_mode:
            # Return mock data
            mock_key = f"{method}:{endpoint}"
            if mock_key in self._mock_data:
                return self._mock_data[mock_key]  # type: ignore[no-any-return]
            return {"message": "Mock data not found"}

        is_write = method.upper() != "GET"
        if is_write and (decision is None or not decision.allowed or not decision.credential_ref):
            raise GitHubAuthorizationError(
                decision
                or GitHubDecision(
                    Decision.DENY, "write_without_authorization", GitHubOperation.READ, None
                )
            )
        token = (
            self._get_token(decision.credential_ref)
            if is_write and decision
            else (self._get_token())
        )
        url = f"{self.api_base}{endpoint}"

        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }

        def _do_request() -> dict[str, Any]:
            response = requests.request(
                method=method,
                url=url,
                headers=headers,
                json=data,
                params=params,
                timeout=30,
            )
            response.raise_for_status()

            if response.status_code == 204:  # No content
                return {"status": "success"}

            return response.json()  # type: ignore[no-any-return]

        retry_policy = RetryPolicy(
            attempts=3,
            initial_backoff_seconds=1.0,
            backoff_multiplier=2.0,
            max_backoff_seconds=8.0,
            retry_exceptions=(requests.exceptions.RequestException,),
        )

        if method.upper() != "GET":
            # A write whose outcome is unknown must be reconciled, never
            # blindly retried (it could create a duplicate issue or PR).
            try:
                return _do_request()
            except requests.exceptions.RequestException as e:
                raise RuntimeError(f"GitHub API request failed: {str(e)}") from e

        try:
            return retry_call(
                _do_request,
                policy=retry_policy,
                on_retry=lambda attempt, exc, delay: logger.warning(
                    "GitHub request failed (attempt %d/%d). Retrying in %.1fs: %s",
                    attempt,
                    retry_policy.attempts,
                    delay,
                    exc,
                ),
            )
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"GitHub API request failed: {str(e)}") from e

    def list_repos(self, type_filter: str = "all") -> list[Repository]:
        """
        List repositories accessible to the authenticated user.

        Args:
            type_filter: Repository type filter ("all", "owner", "member")

        Returns:
            List of Repository objects
        """
        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            params = {"type": type_filter, "per_page": 100}
            data = self._make_request("GET", "/user/repos", params=params)

            repos = []
            for item in data:
                repos.append(
                    Repository(
                        name=item["name"],  # type: ignore[index]
                        full_name=item["full_name"],  # type: ignore[index]
                        owner=item["owner"]["login"],  # type: ignore[index]
                        url=item["html_url"],  # type: ignore[index]
                        description=item.get("description"),  # type: ignore[attr-defined]
                        private=item["private"],  # type: ignore[arg-type, index]
                        default_branch=item["default_branch"],  # type: ignore[index]
                    )
                )

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            # Audit log
            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_list_repos",
                    tool_call_args={"type": type_filter},
                    policy_decision="allowed",
                    tool_result={"count": len(repos)},
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return repos

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Failed to list repositories: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_list_repos",
                    tool_call_args={"type": type_filter},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

    def list_prs(
        self,
        repo: str,
        state: str = "open",
    ) -> list[PullRequest]:
        """
        List pull requests for a repository.

        Args:
            repo: Repository in format "owner/repo"
            state: PR state filter ("open", "closed", "all")

        Returns:
            List of PullRequest objects
        """
        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            endpoint = f"/repos/{repo}/pulls"
            params = {"state": state, "per_page": 100}
            data = self._make_request("GET", endpoint, params=params)

            prs = []
            for item in data:
                prs.append(
                    PullRequest(
                        number=item["number"],  # type: ignore[arg-type, index]
                        title=item["title"],  # type: ignore[index]
                        state=item["state"],  # type: ignore[index]
                        url=item["html_url"],  # type: ignore[index]
                        author=item["user"]["login"],  # type: ignore[index]
                        head_branch=item["head"]["ref"],  # type: ignore[index]
                        base_branch=item["base"]["ref"],  # type: ignore[index]
                        created_at=item["created_at"],  # type: ignore[index]
                        updated_at=item["updated_at"],  # type: ignore[index]
                    )
                )

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            # Audit log
            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_list_prs",
                    tool_call_args={"repo": repo, "state": state},
                    policy_decision="allowed",
                    tool_result={"count": len(prs)},
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return prs

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Failed to list pull requests: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_list_prs",
                    tool_call_args={"repo": repo, "state": state},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> Issue:
        """
        Create an issue in a repository.

        Args:
            repo: Repository in format "owner/repo"
            title: Issue title
            body: Issue body
            labels: Optional list of label names
            user_id: Acting Rex user (binds any required approval)
            approval_id: Ledger approval reference, when policy requires one

        Returns:
            Created Issue object
        """
        spec = _issue_spec(repo, title, body, labels)
        authorization = self.authorize(
            spec.operation,
            repo,
            user_id=user_id,
            approval_digest=approval_id,
            arguments=spec.arguments,
        )
        # Policy check for write operation
        tool_call = ToolCall(
            tool="github_create_issue",
            args={"repo": repo, "title": title},
            requested_by="user",
            created_at=datetime.now(),
        )
        decision = self._policy_engine.decide(tool_call, metadata={})

        if not decision.allowed:
            raise PermissionError(f"Policy denied issue creation: {decision.reason}")

        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            endpoint = spec.endpoint
            data = {
                "title": title,
                "body": body,
            }
            if labels:
                data["labels"] = labels  # type: ignore[assignment]

            response = self._make_request("POST", endpoint, data=data, decision=authorization)

            issue = Issue(
                number=response["number"],
                title=response["title"],
                state=response["state"],
                url=response["html_url"],
                author=response["user"]["login"],
                created_at=response["created_at"],
                updated_at=response["updated_at"],
                labels=[label["name"] for label in response.get("labels", [])],
            )

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            # Audit log
            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_create_issue",
                    tool_call_args={"repo": repo, "title": title},
                    policy_decision="allowed",
                    tool_result={"issue_number": issue.number, "url": issue.url},
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return issue

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Failed to create issue: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_create_issue",
                    tool_call_args={"repo": repo, "title": title},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

    def comment_issue(
        self,
        repo: str,
        issue_number: int,
        comment: str,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Comment on an issue or pull request.

        Args:
            repo: Repository in format "owner/repo"
            issue_number: Issue or PR number
            comment: Comment text
            user_id: Acting Rex user (binds any required approval)
            approval_id: Ledger approval reference, when policy requires one

        Returns:
            Dictionary with comment information
        """
        spec = _comment_spec(repo, issue_number, comment)
        authorization = self.authorize(
            spec.operation,
            repo,
            user_id=user_id,
            approval_digest=approval_id,
            arguments=spec.arguments,
        )
        # Policy check for write operation
        tool_call = ToolCall(
            tool="github_comment_issue",
            args={"repo": repo, "issue_number": issue_number},
            requested_by="user",
            created_at=datetime.now(),
        )
        decision = self._policy_engine.decide(tool_call, metadata={})

        if not decision.allowed:
            raise PermissionError(f"Policy denied commenting: {decision.reason}")

        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            endpoint = spec.endpoint
            data = {"body": comment}

            response = self._make_request("POST", endpoint, data=data, decision=authorization)

            result = {
                "id": response["id"],
                "url": response["html_url"],
                "created_at": response["created_at"],
            }

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            # Audit log
            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_comment_issue",
                    tool_call_args={"repo": repo, "issue_number": issue_number},
                    policy_decision="allowed",
                    tool_result=result,
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return result

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Failed to comment: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_comment_issue",
                    tool_call_args={"repo": repo, "issue_number": issue_number},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

    def create_pr(
        self,
        repo: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> PullRequest:
        """
        Create a pull request.

        Args:
            repo: Repository in format "owner/repo"
            head_branch: Source branch
            base_branch: Target branch
            title: PR title
            body: PR body
            user_id: Acting Rex user (binds any required approval)
            approval_id: Ledger approval reference, when policy requires one

        Returns:
            Created PullRequest object
        """
        spec = _pr_spec(repo, head_branch, base_branch, title, body)
        authorization = self.authorize(
            spec.operation,
            repo,
            branch=spec.branch,
            user_id=user_id,
            approval_digest=approval_id,
            arguments=spec.arguments,
        )
        # Policy check for write operation
        tool_call = ToolCall(
            tool="github_create_pr",
            args={"repo": repo, "title": title},
            requested_by="user",
            created_at=datetime.now(),
        )
        decision = self._policy_engine.decide(tool_call, metadata={})

        if not decision.allowed:
            raise PermissionError(f"Policy denied PR creation: {decision.reason}")

        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            endpoint = spec.endpoint
            data = {
                "title": title,
                "body": body,
                "head": head_branch,
                "base": base_branch,
            }

            response = self._make_request("POST", endpoint, data=data, decision=authorization)

            pr = PullRequest(
                number=response["number"],
                title=response["title"],
                state=response["state"],
                url=response["html_url"],
                author=response["user"]["login"],
                head_branch=response["head"]["ref"],
                base_branch=response["base"]["ref"],
                created_at=response["created_at"],
                updated_at=response["updated_at"],
            )

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            # Audit log
            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_create_pr",
                    tool_call_args={"repo": repo, "title": title},
                    policy_decision="allowed",
                    tool_result={"pr_number": pr.number, "url": pr.url},
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return pr

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Failed to create PR: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_create_pr",
                    tool_call_args={"repo": repo, "title": title},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

    def list_issues(
        self,
        repo: str,
        state: str = "open",
    ) -> list[Issue]:
        """
        List issues for a repository.

        Args:
            repo: Repository in format "owner/repo"
            state: Issue state filter ("open", "closed", "all")

        Returns:
            List of Issue objects (pull requests excluded)
        """
        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            endpoint = f"/repos/{repo}/issues"
            params = {"state": state, "per_page": 100}
            data = self._make_request("GET", endpoint, params=params)

            issues = []
            for item in data:
                # GitHub issues endpoint also returns PRs; skip them
                if "pull_request" in item:
                    continue
                issues.append(
                    Issue(
                        number=item["number"],  # type: ignore[arg-type, index]
                        title=item["title"],  # type: ignore[index]
                        state=item["state"],  # type: ignore[index]
                        url=item["html_url"],  # type: ignore[index]
                        author=item["user"]["login"],  # type: ignore[index]
                        created_at=item["created_at"],  # type: ignore[index]
                        updated_at=item["updated_at"],  # type: ignore[index]
                        labels=[label["name"] for label in item.get("labels", [])],  # type: ignore[attr-defined]
                    )
                )

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_list_issues",
                    tool_call_args={"repo": repo, "state": state},
                    policy_decision="allowed",
                    tool_result={"count": len(issues)},
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return issues

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Failed to list issues: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_list_issues",
                    tool_call_args={"repo": repo, "state": state},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

    def create_commit(
        self,
        repo: str,
        path: str,
        message: str,
        content: str,
        branch: str = "main",
        sha: str | None = None,
        *,
        user_id: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Create or update a file in a repository via the GitHub Contents API.

        This creates a commit on the specified branch with the provided file content.

        Args:
            repo: Repository in format "owner/repo"
            path: File path within the repository
            message: Commit message
            content: File content (plain text; base64-encoded internally)
            branch: Branch to commit to
            sha: Blob SHA of the existing file (required when updating)

        Returns:
            Dictionary with commit sha, url, and message
        """
        spec = _commit_spec(repo, path, message, content, branch, sha)
        authorization = self.authorize(
            spec.operation,
            repo,
            branch=spec.branch,
            user_id=user_id,
            approval_digest=approval_id,
            arguments=spec.arguments,
        )
        # Policy check for write operation
        tool_call = ToolCall(
            tool="github_create_commit",
            args={"repo": repo, "path": path, "branch": branch},
            requested_by="user",
            created_at=datetime.now(),
        )
        decision = self._policy_engine.decide(tool_call, metadata={})

        if not decision.allowed:
            raise PermissionError(f"Policy denied commit creation: {decision.reason}")

        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            endpoint = spec.endpoint
            payload: dict[str, Any] = {
                "message": message,
                "content": base64.b64encode(content.encode()).decode(),
                "branch": branch,
            }
            if sha:
                payload["sha"] = sha

            response = self._make_request("PUT", endpoint, data=payload, decision=authorization)

            result: dict[str, Any] = {
                "sha": response.get("commit", {}).get("sha", ""),
                "url": response.get("commit", {}).get("html_url", ""),
                "message": message,
            }

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_create_commit",
                    tool_call_args={"repo": repo, "path": path, "branch": branch},
                    policy_decision="allowed",
                    tool_result=result,
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return result

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Failed to create commit: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_create_commit",
                    tool_call_args={"repo": repo, "path": path, "branch": branch},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

    def apply_patch(
        self,
        repo_path: str,
        branch: str,
        patch_file: str,
        commit_message: str | None = None,
    ) -> dict[str, Any]:
        """
        Apply a patch file to a local repository.

        Note: This operates on a local git repository, not via the GitHub API.

        Args:
            repo_path: Path to local git repository
            branch: Branch to apply patch to
            patch_file: Path to patch/diff file
            commit_message: Optional commit message

        Returns:
            Dictionary with apply status
        """
        # Policy check for write operation
        tool_call = ToolCall(
            tool="github_apply_patch",
            args={"repo_path": repo_path, "branch": branch},
            requested_by="user",
            created_at=datetime.now(),
        )
        decision = self._policy_engine.decide(tool_call, metadata={})

        if not decision.allowed:
            raise PermissionError(f"Policy denied patch application: {decision.reason}")

        action_id = str(uuid.uuid4())
        start_time = datetime.now()

        try:
            repo_path_obj = Path(repo_path)
            if not repo_path_obj.exists():
                raise FileNotFoundError(f"Repository not found: {repo_path}")

            patch_file_obj = Path(patch_file)
            if not patch_file_obj.exists():
                raise FileNotFoundError(f"Patch file not found: {patch_file}")

            # Checkout branch
            subprocess.run(
                ["git", "checkout", branch],
                cwd=repo_path,
                check=True,
                capture_output=True,
            )

            # Apply patch
            subprocess.run(
                ["git", "apply", str(patch_file_obj.resolve())],
                cwd=repo_path,
                check=True,
                capture_output=True,
            )

            # Commit if message provided
            if commit_message:
                subprocess.run(
                    ["git", "add", "-A"],
                    cwd=repo_path,
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "commit", "-m", commit_message],
                    cwd=repo_path,
                    check=True,
                    capture_output=True,
                )

            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

            result = {
                "status": "success",
                "repo_path": repo_path,
                "branch": branch,
                "committed": commit_message is not None,
            }

            # Audit log
            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_apply_patch",
                    tool_call_args={"repo_path": repo_path, "branch": branch},
                    policy_decision="allowed",
                    tool_result=result,
                    error=None,
                    duration_ms=duration_ms,
                )
            )

            return result

        except subprocess.CalledProcessError as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Patch application failed: {e.stderr.decode()}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_apply_patch",
                    tool_call_args={"repo_path": repo_path, "branch": branch},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e

        except Exception as e:
            duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            error_msg = f"Patch application failed: {str(e)}"

            self._audit_logger.log(
                LogEntry(
                    action_id=action_id,
                    tool="github_apply_patch",
                    tool_call_args={"repo_path": repo_path, "branch": branch},
                    policy_decision="allowed",
                    tool_result=None,
                    error=error_msg,
                    duration_ms=duration_ms,
                )
            )

            raise RuntimeError(error_msg) from e


# Singleton instance
_github_service: GitHubService | None = None


def get_github_service() -> GitHubService:
    """Get or create the global GitHub service."""
    global _github_service
    if _github_service is None:
        _github_service = GitHubService()
    return _github_service


def set_github_service(service: GitHubService) -> None:
    """Set the global GitHub service."""
    global _github_service
    _github_service = service


def reset_github_service() -> None:
    """Reset the global GitHub service (for testing)."""
    global _github_service
    _github_service = None
