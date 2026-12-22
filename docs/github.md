# GitHub Integration

Rex can connect to the GitHub API to list repositories, manage issues and pull requests, and create commits.

## Authentication

Repository listing uses the existing `github` credential in the canonical credential manager.
Writes and their confirming reads require a current repository grant for the acting Rex
owner. They resolve the exact grant reference through that owner's private vault. The
repository context is derived by `github_write_credential_account()` with integration
`github`, slot `token`, and registry name `github.<account>`. Scoped requests use the
GitHub.com API directly with redirects and environment-based request credentials disabled.

Core can stage an issue-write grant from an installation token that GitHub scoped
to a single reviewed repository. The grant expires with the token, uses a separate
vault entry from archive observation, and requires a fresh approval for each write.
The authenticated desktop flow still needs to publish the grant through repository
policy and issue the approval after native review. The CLI singleton has no write
authority. [GitHub App installation token documentation](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)

## CLI Commands

### `rex gh repos`

List repositories accessible to the authenticated user.

```bash
rex gh repos                # all repositories
rex gh repos --type owner   # only repos you own
rex gh repos --type member  # only repos you are a member of
```

### `rex gh prs`

List pull requests for a repository.

```bash
rex gh prs owner/repo                 # open PRs (default)
rex gh prs owner/repo --state closed  # closed PRs
rex gh prs owner/repo --state all     # all PRs
```

### `rex gh issue-create`

Preview issue creation with the current repository and tool policy.

```bash
rex gh issue-create owner/repo --dry-run --user alice \
  --title "Feature request" \
  --body "Detailed description" \
  --labels "bug,enhancement"
```

### `rex gh pr-create`

Create a pull request.

```bash
rex gh pr-create owner/repo --dry-run --user alice \
  --head feature-branch \
  --base main \
  --title "Add new feature" \
  --body "What this PR does..."
```

## Python API

```python
from rex.github_service import get_github_service

svc = get_github_service()

# List repos
repos = svc.list_repos(type_filter="owner")

# List issues
issues = svc.list_issues("owner/repo", state="open")

# Preview an issue
preview = svc.preview_create_issue(
    repo="owner/repo",
    title="Bug report",
    body="Description",
    user_id="alice",
)
```

## Mock Mode

For development and testing without a real GitHub token:

```python
from rex.github_service import GitHubService

svc = GitHubService(mock_mode=True, mock_data_path="data/mock_github.json")
repos = svc.list_repos()
```

Mock data is loaded from the JSON file at `mock_data_path`. Keys follow the
format `"METHOD:/endpoint"`.

## Policy Controls

The GitHub write service enforces both repository grant policy and Rex tool policy.
When either requires confirmation, dispatch consumes one unexpired ledger approval
bound to the exact owner, grant, repository, policy revision, operation and arguments.
The service rechecks the live grant before opening the private credential and before
sending the write or its confirming read. If the grant ends after the write is sent,
the outcome stays unconfirmed unless a confirming read was already admitted.
The dry run reads neither credentials nor provider data and consumes no approval.
It returns exit 0 for allowed, 2 for approval required, or 1 for denied.

Write settlement audits retain the action identifier, tool, policy decision, outcome
and duration. Provider data and private write details stay out of these records.

## Error Handling

Reads can retry transient network failures. A write that may have reached the API
without a matching independent read raises `GitHubWriteUnverified`. The CLI exits 3
and tells the owner to check the repository before trying again.
Issue creation checks the submitted title, body and requested labels against that
read. GitHub may add other labels independently. Pull requests must match the
submitted title, body and both branch names. A comment needs the same ID and
body, the exact issue API URL and a link to that comment. A file change needs
the matching blob and bytes on the selected branch. The service checks the
complete GitHub.com links, including the repository and object identifiers.
Malformed receipts leave the outcome unconfirmed. Write errors omit provider
details.

```python
try:
    repos = svc.list_repos()
except RuntimeError as e:
    print(f"GitHub API error: {e}")
```
