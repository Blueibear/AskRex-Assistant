"""Tests for CLI devtools commands."""

import argparse
from unittest.mock import Mock, patch

from rex.cli import cmd_browser, cmd_code, cmd_gh, cmd_os


class TestBrowserCLI:
    """Tests for browser CLI commands."""

    def test_cmd_browser_sessions(self):
        """Test 'rex browser sessions' command."""
        with patch("rex.cli.get_browser_service") as mock_service:
            mock_service.return_value.list_sessions.return_value = []

            args = argparse.Namespace(
                browser_command="sessions",
                verbose=False,
            )

            result = cmd_browser(args)
            assert result == 0

    def test_cmd_browser_screenshots(self):
        """Test 'rex browser screenshots' command."""
        with patch("rex.cli.get_browser_service") as mock_service:
            mock_service.return_value.list_screenshots.return_value = []

            args = argparse.Namespace(
                browser_command="screenshots",
                verbose=False,
            )

            result = cmd_browser(args)
            assert result == 0


class TestOSCLI:
    """Tests for OS CLI commands."""

    def test_cmd_os_run_allowed(self):
        """Test 'rex os run' command with allowed command."""
        with patch("rex.cli.get_os_service") as mock_service:
            mock_result = Mock()
            mock_result.returncode = 0
            mock_result.stdout = "hello\n"
            mock_result.stderr = ""
            mock_result.duration_ms = 10

            mock_service.return_value.run_command.return_value = mock_result

            args = argparse.Namespace(
                os_command="run",
                command="echo hello",
                verbose=False,
            )

            result = cmd_os(args)
            assert result == 0

    def test_cmd_os_trash(self):
        """Test 'rex os trash' command."""
        with patch("rex.cli.get_os_service") as mock_service:
            mock_service.return_value.list_trash.return_value = []

            args = argparse.Namespace(
                os_command="trash",
                verbose=False,
            )

            result = cmd_os(args)
            assert result == 0


class TestGitHubCLI:
    """Tests for GitHub CLI commands."""

    def test_cmd_gh_repos(self):
        """Test 'rex gh repos' command."""
        with patch("rex.cli.get_github_service") as mock_service:
            from rex.github_service import Repository

            mock_repo = Repository(
                name="test-repo",
                full_name="user/test-repo",
                owner="user",
                url="https://github.com/user/test-repo",
                description="Test repo",
                private=False,
                default_branch="main",
            )

            mock_service.return_value.list_repos.return_value = [mock_repo]

            args = argparse.Namespace(
                gh_command="repos",
                verbose=False,
            )

            result = cmd_gh(args)
            assert result == 0

    def test_cmd_gh_prs(self):
        """Test 'rex gh prs' command."""
        with patch("rex.cli.get_github_service") as mock_service:
            mock_service.return_value.list_prs.return_value = []

            args = argparse.Namespace(
                gh_command="prs",
                repo="user/repo",
                state="open",
                verbose=False,
            )

            result = cmd_gh(args)
            assert result == 0


def _gated_github_service():
    from datetime import UTC, datetime, timedelta

    from rex.github_approvals import GitHubApprovalLedger
    from rex.github_policy import (
        GitHubAuthority,
        GitHubGrant,
        GitHubOperation,
        GrantKind,
        RepositoryPolicy,
    )
    from rex.github_service import GitHubService
    from rex.policy import ActionPolicy
    from rex.policy_engine import PolicyEngine

    grant = GitHubGrant(
        kind=GrantKind.APP_INSTALLATION,
        owner="example-owner",
        repositories=frozenset({"example-owner/sample"}),
        permissions={"metadata": "read", "issues": "write", "pull_requests": "write"},
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        credential_ref="vault:synthetic/github-1",
        rex_owner_user_id="alice",
    )
    policy = RepositoryPolicy(
        repository="example-owner/sample",
        allowed=frozenset({GitHubOperation.ISSUE_WRITE, GitHubOperation.PR_WRITE}),
        require_approval=frozenset({GitHubOperation.ISSUE_WRITE}),
    )
    service = GitHubService(
        authority=GitHubAuthority((grant,), (policy,), approvals=GitHubApprovalLedger())
    )
    service._policy_engine = PolicyEngine(
        policies=[ActionPolicy(tool_name="github_create_pr", allow_auto=True)]
    )

    def no_token(credential_name=None):
        raise AssertionError("a dry run must not read a credential")

    service._get_token = no_token  # type: ignore[method-assign]
    service._get_grant_token = no_token  # type: ignore[method-assign]
    return service


class TestGitHubDryRunCLI:
    """`rex gh issue-create|pr-create --dry-run` evaluates without side effects."""

    def _run(self, service, capsys, **values):
        import json

        def no_network(*args, **kwargs):
            raise AssertionError("a dry run must not reach the network")

        args = argparse.Namespace(dry_run=True, verbose=False, **values)
        with (
            patch("rex.cli.get_github_service", return_value=service),
            patch("requests.sessions.Session.request", side_effect=no_network),
        ):
            code = cmd_gh(args)
        return code, json.loads(capsys.readouterr().out)

    def test_gated_issue_needs_approval_and_shows_the_binding(self, capsys):
        code, summary = self._run(
            _gated_github_service(),
            capsys,
            gh_command="issue-create",
            repo="example-owner/sample",
            title="Private title",
            body="Private body",
            labels=None,
            user="alice",
        )
        assert code == 2
        assert summary["decision"] == "require_approval"
        assert summary["approval_required"] is True
        assert summary["approval_binding_ready"] is True
        assert "Private" not in json_text(summary)

    def test_allowed_pull_request_preview_exits_zero(self, capsys):
        code, summary = self._run(
            _gated_github_service(),
            capsys,
            gh_command="pr-create",
            repo="example-owner/sample",
            head="feature",
            base="main",
            title="t",
            body="b",
            user="alice",
        )
        assert (code, summary["decision"], summary["method"]) == (0, "allow", "POST")

    def test_unconfigured_authority_is_denied(self, capsys):
        from rex.github_service import GitHubService

        code, summary = self._run(
            GitHubService(authority=None),
            capsys,
            gh_command="issue-create",
            repo="example-owner/sample",
            title="t",
            body="b",
            labels=None,
            user="alice",
        )
        assert (code, summary["reason"]) == (1, "authority_not_configured")

    def test_parser_accepts_dry_run_and_user(self):
        import rex.cli as cli

        parser = cli.create_parser()
        args = parser.parse_args(
            [
                "gh",
                "issue-create",
                "o/r",
                "--title",
                "t",
                "--body",
                "b",
                "--dry-run",
                "--user",
                "alice",
            ]
        )
        assert args.dry_run is True and args.user == "alice"


def json_text(value) -> str:
    import json

    return json.dumps(value)


class TestGitHubUnconfirmedCreateCLI:
    """An unconfirmed create is reported as such, never as created or as an error."""

    def test_unconfirmed_issue_exits_three(self, capsys):
        from rex.github_service import GitHubWriteUnverified

        service = Mock()
        service.create_issue.side_effect = GitHubWriteUnverified("issue", 7)
        args = argparse.Namespace(
            gh_command="issue-create",
            repo="example-owner/sample",
            title="t",
            body="b",
            labels=None,
            dry_run=False,
            verbose=False,
        )
        with patch("rex.cli.get_github_service", return_value=service):
            code = cmd_gh(args)
        out = capsys.readouterr().out
        assert code == 3
        assert out.startswith("Unconfirmed:")
        assert "created" not in out.lower()
        assert "Error" not in out

    def test_unconfirmed_pull_request_exits_three(self, capsys):
        from rex.github_service import GitHubWriteUnverified

        service = Mock()
        service.create_pr.side_effect = GitHubWriteUnverified("pull request")
        args = argparse.Namespace(
            gh_command="pr-create",
            repo="example-owner/sample",
            head="feature",
            base="main",
            title="t",
            body="b",
            dry_run=False,
            verbose=False,
        )
        with patch("rex.cli.get_github_service", return_value=service):
            code = cmd_gh(args)
        assert code == 3
        assert "Check the repository" in capsys.readouterr().out


class TestCodeCLI:
    """Tests for code CLI commands."""

    def test_cmd_code_open(self):
        """Test 'rex code open' command."""
        with patch("rex.cli.get_vscode_service") as mock_service:
            mock_service.return_value.open_file.return_value = {
                "status": "success",
                "path": "/path/to/file.txt",
                "content": "test content",
                "lines": 1,
                "size": 12,
                "modified": "2024-01-01T00:00:00",
            }

            args = argparse.Namespace(
                code_command="open",
                path="file.txt",
                verbose=False,
            )

            result = cmd_code(args)
            assert result == 0

    def test_cmd_code_test(self):
        """Test 'rex code test' command."""
        with patch("rex.cli.get_vscode_service") as mock_service:
            from rex.vscode_service import PyTestRunResult

            mock_result = PyTestRunResult(
                success=True,
                total=10,
                passed=10,
                failed=0,
                errors=0,
                skipped=0,
                duration_seconds=1.5,
                output="All tests passed",
            )

            mock_service.return_value.run_tests.return_value = mock_result

            args = argparse.Namespace(
                code_command="test",
                path=None,
                pattern=None,
                verbose=False,
            )

            result = cmd_code(args)
            assert result == 0
