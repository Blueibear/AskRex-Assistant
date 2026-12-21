# Contributing to AskRex Assistant

AskRex is a source-available, local-first voice assistant. You can help by testing the Windows app, improving setup instructions, or contributing code.

## Good places to start

**Try a first task without installing AskRex.** Read the [Windows quickstart](README.windows.md). Pick one step that could confuse a new user. Share the step and a clearer version in the [welcome discussion](https://github.com/Blueibear/AskRex-Assistant/discussions/244).

- **Choose a task.** Browse [good first issues](https://github.com/Blueibear/AskRex-Assistant/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22), [help wanted](https://github.com/Blueibear/AskRex-Assistant/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22help%20wanted%22), or [documentation](https://github.com/Blueibear/AskRex-Assistant/issues?q=is%3Aissue%20is%3Aopen%20label%3Adocumentation). If those lists are empty, check the [open issues](https://github.com/Blueibear/AskRex-Assistant/issues) or suggest a task in [Discussions](https://github.com/Blueibear/AskRex-Assistant/discussions).
- **Share feedback.** Search existing issues first, then [report a bug](https://github.com/Blueibear/AskRex-Assistant/issues/new?template=bug_report.md) or [suggest a feature](https://github.com/Blueibear/AskRex-Assistant/issues/new?template=feature_request.md).
- **Report a security concern privately.** Follow the [security policy](SECURITY.md#reporting-a-vulnerability) before sharing any details.

Issues and discussions are public. Use sample data. Remove credentials, private URLs, personal details, voice recordings, and chat history from anything you post.

## Contribution rights

Contributions from individuals and commercial organizations are welcome. For new original contributions after the licensing transition, review the [contributor permission](docs/LICENSING.md#contributor-permission) and explicitly confirm it in your pull request before merge. Preserve all third-party terms and notices. The maintainer must verify the rights grant. Existing MIT grants are unaffected.

## First-time contributor checklist

Follow these steps to submit a change to the repository.

1. **Fork the repository.** Click **Fork** on the [AskRex Assistant repo](https://github.com/Blueibear/AskRex-Assistant). Replace `<your-username>` with your GitHub username and clone your fork.

   ```bash
   git clone https://github.com/<your-username>/AskRex-Assistant.git
   cd AskRex-Assistant
   ```

2. **Create a branch from `master`.** Use a short, descriptive name. See [Branch strategy](#branch-strategy) and [Commit message format](#commit-message-format) for naming and commit conventions.

   ```bash
   git checkout master
   git pull
   git checkout -b docs/short-description
   ```

3. **Install dependencies.** AskRex targets Python 3.11. On Windows, follow the [PowerShell install steps](README.windows.md#install) from the root of your fork, skipping the first two commands. With the virtual environment active, run `python -m pip install -r requirements-dev.txt`. See [Getting Started](README.md#getting-started) for desktop and voice setup.

   On macOS or Linux, run these commands from your fork.

   ```bash
   python3.11 -m venv .venv
   source .venv/bin/activate
   python -m pip install --upgrade pip setuptools wheel
   pip install .
   pip install -r requirements-dev.txt
   ```

4. **Run basic checks.** Make sure the test suite, linters, and the built-in health check pass before opening a PR.

   ```bash
   pytest -q
   ruff check .
   black --check .
   python -m rex doctor
   ```

5. **Commit your changes.** Use [Conventional Commits](#commit-message-format) (for example `docs: clarify install steps`). Push the branch to your fork.

   ```bash
   git push -u origin docs/short-description
   ```

6. **Open a pull request against `master`.** From your fork on GitHub, click **Compare & pull request**. Target the `master` branch of `Blueibear/AskRex-Assistant`. Complete the PR template and review the [pull request checklist](#pull-request-checklist).

### What to include in the PR description

- Summarize the change in one or two sentences.
- Identify the type of change, such as `feat`, `fix`, `docs`, `refactor`, `test`, `perf`, or `chore`.
- List the checks you ran and their results.
- For user-facing changes, include manual steps, sample commands, or redacted screenshots.
- Link the related issue if applicable (for example `Closes #123`).

## Ways to contribute

- Improving setup documentation
- Testing the install process on Windows, macOS, or Linux
- Improving Home Assistant setup instructions
- Improving the desktop GUI
- Fixing bugs
- Writing tests
- Improving error messages
- Suggesting better project structure
- Reviewing pull requests
- Improving accessibility and beginner usability

## Before opening a pull request

1. Check whether an issue already exists for the change.
2. Keep the pull request focused on one improvement.
3. Explain what changed and why.
4. Mention how you tested it.
5. Avoid committing secrets, tokens, passwords, private URLs, or local config files.

## Branch strategy

The canonical primary branch is `master`.

All feature work should be done on short-lived feature branches cut from `master`.

Pull requests must target `master`.

`claude/**` branches are AI-generated and follow the same PR process as human branches.

Do not merge directly to `master`. Always open a pull request so CI runs first. Do not merge a PR until every required GitHub check is green on the exact head being merged.

## Commit message format

All commits must follow the Conventional Commits specification.

### Format

```text
<type>[(<scope>)]: <short description>
```

### Allowed types

```text
feat | fix | test | docs | refactor | chore | perf | ci
```

### Examples

```text
feat: add wake-word sensitivity setting
fix(tts): handle empty transcript gracefully
chore(deps): bump openai to 1.30.0
docs: update installation instructions
```

## Installing Git hooks

A `commit-msg` hook is included in `.githooks/` to enforce the commit format locally before commits are recorded.

For formatting and linting hooks, install `pre-commit` and register the default Git hooks.

```bash
pip install pre-commit
pre-commit install
```

Install the Conventional Commits `commit-msg` hook separately in Bash.

```bash
cp .githooks/commit-msg .git/hooks/commit-msg
chmod +x .git/hooks/commit-msg
```

After installation, any commit message that does not match the Conventional Commits pattern will be rejected with a clear error.

## Pull request checklist

- The change is focused and easy to review.
- Documentation was updated if needed.
- Existing behavior was not intentionally broken.
- Any new user-facing text is clear and beginner-friendly.
- You described how the change was tested.

## Code style

AskRex is primarily a Python project with a desktop GUI.

Please keep changes readable, practical, and well-scoped. Avoid large rewrites unless they are discussed first.

## Security

Do not commit secrets, API keys, tokens, passwords, local configuration files, or private URLs.

If you suspect a vulnerability, [report it privately](SECURITY.md#reporting-a-vulnerability). Do not post exploit details in public issues or discussions.

## Questions

Ask a question in [GitHub Discussions](https://github.com/Blueibear/AskRex-Assistant/discussions). [@Blueibear](https://github.com/Blueibear) maintains AskRex.
