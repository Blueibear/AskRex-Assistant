"""Fixture checks for archive token scope and the owner vault transaction."""

from __future__ import annotations

import asyncio
import json
import ssl
from contextlib import ExitStack, closing
from contextvars import copy_context
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rex import github_archive_enrollment, github_observation
from rex.credential_vault import InMemoryCredentialVault, VaultUnavailableError
from rex.credentials import CredentialManager
from rex.github_approvals import GitHubApprovalLedger
from rex.github_archive_enrollment import (
    RepositoryArchiveAppSelection,
    RepositoryArchiveEnrollment,
    RepositoryIssueAppSelection,
    enroll_repository_archive_app,
    enroll_repository_issue_app,
    issue_repository_archive_grant,
)
from rex.github_observation import RepositoryArchiveTarget
from rex.github_policy import (
    Decision,
    GitHubAuthority,
    GitHubGrant,
    GitHubOperation,
    GitHubRequest,
    GrantKind,
    RepositoryPolicy,
    agent_run_context,
    current_agent_run,
)
from rex.github_service import (
    GitHubAuthorizationError,
    GitHubService,
    github_write_credential_account,
)
from rex.policy import PolicyDecision

_NOW = datetime(2026, 12, 5, tzinfo=UTC)
_TOKEN = "synthetic_installation_value"
_LOGICAL_NAME = "github.repo-42"
_CONTEXT = {"integration": "github", "account": "repo-42", "slot": "token"}
_ENROLLMENT = RepositoryArchiveEnrollment("alice", "Example/Source", 42, 37, None)
_APP_CONTEXT = {"integration": "github", "account": "app-19", "slot": "private_key"}
_APP_REF = "cred_" + "a" * 32
_SELECTION = RepositoryArchiveAppSelection(_ENROLLMENT, 19, _APP_REF)


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / "rex_config.json"
    path.write_text('{"unrelated":{"keep":true}}', encoding="utf-8")
    monkeypatch.setenv("ASKREX_CONFIG_PATH", str(path))
    vault = InMemoryCredentialVault(scope="user", user_id="alice")
    open_vault = Mock(return_value=vault)
    monkeypatch.setattr("rex.credential_persistence.get_credential_vault", open_vault)
    monkeypatch.setattr("rex.credential_vault.get_credential_vault", open_vault)
    response = {
        "token": _TOKEN,
        "expires_at": "2026-12-05T01:00:00Z",
        "permissions": {"metadata": "read"},
        "repositories": [{"id": 42, "full_name": "Example/Source"}],
    }
    review = Mock(return_value=True)

    def exchange(endpoint, body, can_request):
        assert endpoint == "/app/installations/37/access_tokens"
        assert json.loads(body) == {"repository_ids": [42], "permissions": {"metadata": "read"}}
        assert can_request()
        return 201, json.dumps(response).encode()

    transport = Mock(side_effect=exchange)

    def issue(enrollment=_ENROLLMENT):
        return issue_repository_archive_grant(
            enrollment,
            request_installation_token=transport,
            enrollment_is_current=review,
            clock=lambda: _NOW,
        )

    return path, vault, open_vault, response, review, transport, issue


def test_exact_provider_grant_rotates_the_owner_reference_and_retires_old_consent(source):
    path, vault, open_vault, response, _, transport, issue = source
    first = issue()
    response["token"] = "synthetic_second.first-part.second-part.third-part"
    second = issue(replace(_ENROLLMENT, previous_reference=first.credential_ref))
    open_vault.assert_called_with(scope="user", user_id="alice")
    assert first.credential_ref != second.credential_ref
    assert vault.get_secret(first.credential_ref, **_CONTEXT) is None

    # Read back through the same code as a newly started archive observer.
    credentials = CredentialManager(scope="user", user_id="alice")
    assert (
        credentials.get_contextual_vault_secret(
            _LOGICAL_NAME, expected_ref=second.credential_ref, **_CONTEXT
        )
        == response["token"]
    )
    other = CredentialManager(scope="user", user_id="bob")
    assert other.get_contextual_vault_reference(_LOGICAL_NAME, **_CONTEXT) is None
    saved = path.read_text(encoding="utf-8")
    assert json.loads(saved)["unrelated"] == {"keep": True}
    assert _TOKEN not in saved and response["token"] not in saved
    assert second.installation_id == 37
    assert second.expires_at == _NOW + timedelta(hours=1)
    authority = GitHubAuthority(
        (second,),
        (RepositoryPolicy("example/source", frozenset({GitHubOperation.READ})),),
        clock=lambda: _NOW,
    )
    target = RepositoryArchiveTarget("example/source", 42, second.credential_ref, "1")
    assert target.policy_allows("alice", authority)
    assert not target.policy_allows("bob", authority)
    assert not authority.evaluate(
        GitHubRequest(GitHubOperation.READ, target.repository, "example")
    ).allowed

    # A delayed enrollment for the retired reference cannot mint another token.
    with pytest.raises(PermissionError):
        issue(replace(_ENROLLMENT, previous_reference=first.credential_ref))
    assert transport.call_count == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"permissions": {"metadata": "read", "contents": "read"}},
        {"permissions": {"metadata": "write"}},
        {"permissions": None},
        {"repositories": None},
        {"repositories": [{"id": 42, "full_name": "example/other"}]},
        {"repositories": [{"id": 43, "full_name": "example/source"}]},
        {"repositories": [{"id": 42, "full_name": "example/source"}] * 2},
        {"expires_at": "2026-12-05T00:00:00Z"},
        {"expires_at": "2026-12-05T01:00:01Z"},
        {"token": "line\nbreak"},
    ],
)
def test_uncertain_provider_scope_never_opens_the_vault(source, changes):
    path, _, open_vault, response, _, _, issue = source
    before = path.read_bytes()
    response.update(changes)
    with pytest.raises(ValueError, match="exact archive credential scope"):
        issue()
    open_vault.assert_not_called()
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "status, body",
    [(302, b"{}"), (201, b" " * 65_537), (201, b'{"permissions":{},"permissions":{}}')],
    ids=["redirect", "oversized", "duplicate-fields"],
)
def test_non_created_oversized_or_ambiguous_receipt_is_refused(source, status, body):
    _, _, open_vault, _, _, transport, issue = source
    transport.side_effect = None
    transport.return_value = status, body
    with pytest.raises(ValueError, match="exact archive credential scope"):
        issue()
    open_vault.assert_not_called()


@pytest.mark.parametrize("content", [b"{", b'{"credential_refs":{},"credential_refs":{}}'])
def test_unreadable_registry_blocks_exchange_without_repairing_config(source, content):
    path, _, open_vault, _, _, transport, issue = source
    path.write_bytes(content)
    with pytest.raises(RuntimeError, match="registry cannot be read"):
        issue()
    transport.assert_not_called()
    open_vault.assert_not_called()
    assert path.read_bytes() == content


def test_retired_owner_review_stops_exchange_and_publication(source, monkeypatch):
    path, vault, _, _, review, transport, issue = source
    review.return_value = False
    with pytest.raises(PermissionError):
        issue()
    transport.assert_not_called()
    review.return_value = True
    first = issue()
    before = path.read_bytes()
    read_secret = vault.get_secret
    staged = []

    def retire_during_readback(ref, **kwargs):
        staged.append(ref)
        review.return_value = False
        return read_secret(ref, **kwargs)

    monkeypatch.setattr(vault, "get_secret", retire_during_readback)
    with pytest.raises(PermissionError):
        issue(replace(_ENROLLMENT, previous_reference=first.credential_ref))
    assert path.read_bytes() == before
    assert read_secret(first.credential_ref, **_CONTEXT) == _TOKEN
    assert len(staged) == 1 and read_secret(staged[0], **_CONTEXT) is None


def test_failed_vault_readback_preserves_current_reference(source, monkeypatch):
    path, vault, _, _, _, _, issue = source
    first = issue()
    before = path.read_bytes()
    read_secret = vault.get_secret
    monkeypatch.setattr(vault, "get_secret", lambda *args, **kwargs: None)
    with pytest.raises(VaultUnavailableError, match="readback failed"):
        issue(replace(_ENROLLMENT, previous_reference=first.credential_ref))
    assert path.read_bytes() == before
    assert read_secret(first.credential_ref, **_CONTEXT) == _TOKEN


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def app(source, signing_key, monkeypatch):
    path, vault, open_vault, response, _, _, _ = source
    config = json.loads(path.read_bytes())
    config["credential_refs"] = {
        "users": {"alice": {"github.app-19": {"ref": _APP_REF, **_APP_CONTEXT}}}
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    vault.set_secret(
        _APP_REF,
        signing_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        **_APP_CONTEXT,
    )
    monkeypatch.setattr("rex.github_archive_enrollment.get_credential_vault", open_vault)

    stream = Mock(status=201)
    headers = {"Content-Type": "application/json"}
    stream.getheader.side_effect = headers.get
    stream.read1.side_effect = BytesIO(json.dumps(response).encode()).read1
    connection = Mock()
    result = MagicMock()
    result.__enter__.return_value = stream
    connection.getresponse.return_value = result
    tls = Mock(return_value=connection)
    monkeypatch.setattr(github_observation, "HTTPSConnection", tls)
    # The transport is synthetic. Drive elapsed time explicitly so slow CI
    # filesystem operations cannot consume the fake request's deadline.
    monotonic = Mock(return_value=10.0)
    monkeypatch.setattr(github_archive_enrollment, "monotonic", monotonic)
    monkeypatch.setattr(github_observation, "monotonic", monotonic)
    visit = Mock(side_effect=lambda selection: selection == _SELECTION)
    cancelled = Mock(return_value=False)

    def enroll(selection=_SELECTION):
        return enroll_repository_archive_app(
            selection, selection_is_current=visit, cancelled=cancelled, clock=lambda: _NOW
        )

    return SimpleNamespace(
        path=path,
        vault=vault,
        open_vault=open_vault,
        stream=stream,
        headers=headers,
        connection=connection,
        tls=tls,
        monotonic=monotonic,
        cancelled=cancelled,
        enroll=enroll,
    )


def test_app_exchange_signs_exact_scope_and_only_persists_installation_token(app, signing_key):
    grant = app.enroll()

    assert app.tls.call_args.args == ("api.github.com",)
    tls_context = app.tls.call_args.kwargs["context"]
    assert tls_context.verify_mode == ssl.CERT_REQUIRED and tls_context.check_hostname
    app.connection.request.assert_called_once()
    args, kwargs = app.connection.request.call_args
    assert args == ("POST", "/app/installations/37/access_tokens")
    assert json.loads(kwargs["body"]) == {
        "repository_ids": [42],
        "permissions": {"metadata": "read"},
    }
    bearer = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
    assert jwt.decode(
        bearer,
        signing_key.public_key(),
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    ) == {"iss": "19", "iat": int(_NOW.timestamp()) - 60, "exp": int(_NOW.timestamp()) + 120}
    assert grant.rex_owner_user_id == "alice" and grant.installation_id == 37
    assert app.vault.get_secret(grant.credential_ref, **_CONTEXT) == _TOKEN
    saved = app.path.read_text(encoding="utf-8")
    assert _TOKEN not in saved and bearer not in saved and "PRIVATE KEY" not in saved


@pytest.mark.parametrize("change", ["owner", "installation", "app", "reference", "cancelled"])
def test_unreviewed_app_selection_opens_no_vault_or_connection(app, change):
    selection = _SELECTION
    if change == "owner":
        selection = replace(selection, enrollment=replace(_ENROLLMENT, owner_user_id="bob"))
    elif change == "installation":
        selection = replace(selection, enrollment=replace(_ENROLLMENT, installation_id=38))
    elif change == "app":
        selection = replace(selection, app_id=20)
    elif change == "reference":
        app.path.write_text(app.path.read_text().replace(_APP_REF, "cred_" + "b" * 32))
    else:
        app.cancelled.return_value = True

    with pytest.raises(PermissionError):
        app.enroll(selection)
    app.open_vault.assert_not_called()
    app.tls.assert_not_called()


def test_bad_signing_key_never_connects(app):
    app.vault.set_secret(_APP_REF, "invalid fixture key", **_APP_CONTEXT)
    with pytest.raises(ValueError, match="signing key is invalid"):
        app.enroll()
    app.tls.assert_not_called()


def test_rotated_app_key_after_tls_connect_stops_post(app):
    def rotate():
        app.path.write_text(app.path.read_text().replace(_APP_REF, "cred_" + "b" * 32))

    app.connection.connect.side_effect = rotate
    with pytest.raises(ValueError, match="exchange was not confirmed"):
        app.enroll()
    app.connection.request.assert_not_called()


def test_app_exchange_refuses_to_post_after_the_connection_deadline(app):
    before = app.path.read_bytes()

    def expire():
        app.monotonic.return_value += github_observation._DEADLINE_SECONDS

    app.connection.connect.side_effect = expire
    with pytest.raises(ValueError, match="exchange was not confirmed"):
        app.enroll()

    app.connection.request.assert_not_called()
    assert app.path.read_bytes() == before


@pytest.mark.parametrize(
    "status, headers",
    [(302, {}), (403, {}), (201, {"Content-Length": "65537"}), (201, {"Content-Encoding": "gzip"})],
)
def test_unsafe_provider_response_does_not_read_body_or_save_token(app, status, headers):
    app.stream.status = status
    app.headers.update(headers)
    before = app.path.read_bytes()

    with pytest.raises(ValueError, match="exchange was not confirmed"):
        app.enroll()

    app.connection.request.assert_called_once()
    app.stream.read1.assert_not_called()
    assert app.path.read_bytes() == before


def test_cancelled_response_does_not_rotate_reference(app):
    before = app.path.read_bytes()
    read = app.stream.read1.side_effect

    def cancel(size):
        app.cancelled.return_value = True
        return read(size)

    app.stream.read1.side_effect = cancel
    with pytest.raises(ValueError, match="exchange was not confirmed"):
        app.enroll()
    assert app.path.read_bytes() == before


def enroll_issue(app, *, permissions=None, selection_change=None):
    selection = RepositoryIssueAppSelection(_ENROLLMENT, 19, _APP_REF)
    response = {
        "token": _TOKEN,
        "expires_at": "2026-12-05T01:00:00Z",
        "permissions": (
            permissions if permissions is not None else {"issues": "write", "metadata": "read"}
        ),
        "repositories": [{"id": 42, "full_name": "Example/Source"}],
    }
    app.stream.read1.side_effect = BytesIO(json.dumps(response).encode()).read1
    return enroll_repository_issue_app(
        selection if selection_change is None else selection_change(selection),
        selection_is_current=lambda candidate: candidate == selection,
        cancelled=app.cancelled,
        clock=lambda: _NOW,
    )


def test_issue_installation_scope_uses_its_own_vault_context_and_requires_review(app):
    archive = app.enroll()
    app.connection.request.reset_mock()
    issue = enroll_issue(app)

    args, kwargs = app.connection.request.call_args
    assert args == ("POST", "/app/installations/37/access_tokens")
    assert json.loads(kwargs["body"]) == {
        "repository_ids": [42],
        "permissions": {"issues": "write", "metadata": "read"},
    }
    assert issue.repositories == frozenset({"example/source"})
    assert issue.installation_id == 37
    assert issue.observation_repository_id is None
    assert issue.rex_owner_user_id == "alice"
    account = github_write_credential_account("example/source")
    manager = CredentialManager(scope="user", user_id="alice")
    assert (
        manager.get_contextual_vault_secret(
            f"github.{account}",
            expected_ref=issue.credential_ref,
            integration="github",
            account=account,
            slot="token",
        )
        == _TOKEN
    )
    assert app.vault.get_secret(archive.credential_ref, **_CONTEXT) == _TOKEN

    policy = RepositoryPolicy("example/source", frozenset(GitHubOperation))
    authority = GitHubAuthority((archive, issue), (policy,), clock=lambda: _NOW)
    request = GitHubRequest(
        GitHubOperation.ISSUE_WRITE,
        "example/source",
        "example",
        user_id="alice",
        action_digest="a" * 64,
    )
    assert authority.evaluate(request).decision is Decision.REQUIRE_APPROVAL
    assert authority.evaluate(replace(request, user_id="bob")).decision is Decision.DENY
    for operation in (GitHubOperation.CODE_WRITE, GitHubOperation.PR_WRITE, GitHubOperation.ADMIN):
        assert authority.evaluate(replace(request, operation=operation)).decision is Decision.DENY


@pytest.mark.parametrize(
    "permissions",
    [
        {"metadata": "read"},
        {"metadata": "read", "issues": "read"},
        {"metadata": "read", "issues": "write", "contents": "read"},
    ],
)
def test_issue_enrollment_refuses_under_or_over_scoped_receipts(app, permissions):
    before = app.path.read_bytes()
    with pytest.raises(ValueError, match="exact issue credential scope"):
        enroll_issue(app, permissions=permissions)
    assert app.path.read_bytes() == before


def test_issue_enrollment_refuses_owner_change_before_vault_lookup(app):
    with pytest.raises(PermissionError):
        enroll_issue(
            app,
            selection_change=lambda selection: replace(
                selection, enrollment=replace(_ENROLLMENT, owner_user_id="bob")
            ),
        )
    app.open_vault.assert_not_called()
    app.tls.assert_not_called()


def test_issue_enrollment_refuses_agent_and_archive_selection_before_vault_lookup(app):
    with agent_run_context("fixture-agent"), pytest.raises(PermissionError):
        enroll_issue(app)
    with pytest.raises(PermissionError):
        enroll_issue(app, selection_change=lambda _: _SELECTION)
    app.open_vault.assert_not_called()
    app.tls.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("cancel", [False, True])
async def test_canonical_agent_cannot_enroll_even_during_cancellation(
    app, tmp_path, monkeypatch, cancel
):
    from rex.agents.invocation import current_agent_invocation
    from rex.agents.run import AgentRunStatus, AgentRunStore
    from rex.agents.runtime import AgentRuntime
    from rex.agents.store import AgentDefinitionStore
    from rex.capabilities.registry import CapabilityRegistry
    from rex.runtime.cancellation import TurnCancelledError
    from rex.runtime.turn_engine import TurnEngine
    from tests.test_agent_run import _context, _definition

    definition = _definition(owner_user_id="alice", capability_bindings=())
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id="alice")
    before = app.path.read_bytes()
    registry_read = Mock(wraps=github_archive_enrollment.read_user_secret_reference)
    monkeypatch.setattr(github_archive_enrollment, "read_user_secret_reference", registry_read)
    monkeypatch.setattr("rex.github_service.read_user_secret_reference", registry_read)
    monkeypatch.setattr("rex.github_service.get_credential_vault", app.open_vault)
    repository = "example/source"
    operation = GitHubOperation.ISSUE_WRITE
    grant = GitHubGrant(
        GrantKind.APP_INSTALLATION,
        "example",
        frozenset({repository}),
        {"issues": "write"},
        _NOW + timedelta(minutes=5),
        "cred_" + "b" * 32,
        installation_id=37,
        rex_owner_user_id="alice",
    )
    authority = GitHubAuthority(
        (grant,), (RepositoryPolicy(repository, frozenset({operation})),), clock=lambda: _NOW
    )
    service = GitHubService(authority=authority)
    owner_decision = service.authorize(operation, repository, user_id="alice")
    assert authority.write_grant_is_current(owner_decision)
    captured = []

    def denied():
        assert current_agent_run() == definition.agent_id
        with pytest.raises(PermissionError, match="owner-reviewed"):
            enroll_issue(app)
        with pytest.raises(GitHubAuthorizationError) as refusal:
            service.authorize(operation, repository, user_id="alice")
        assert refusal.value.decision.reason == "agent_issue_app_forbidden"
        assert not authority.write_grant_is_current(owner_decision)
        with pytest.raises(ValueError, match="no longer current"):
            service._get_grant_token(owner_decision)

    async def pipeline(events, active, _authorize):
        invocation = current_agent_invocation()
        assert invocation is not None and invocation.run.agent_id == active.agent_id
        captured.append((invocation.run.run_id, copy_context()))
        denied()
        with agent_run_context("nested-automation"):
            await asyncio.to_thread(denied)
        denied()
        if cancel:
            events.context.cancellation.cancel("synthetic cancellation")
            denied()
            events.context.cancellation.raise_if_cancelled()
        return "synthetic"

    scope = definition.workspace_scope
    with closing(AgentRunStore(root=tmp_path)) as runs:
        runtime = AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=TurnEngine(clock=lambda: 10_000_000),
            registry=CapabilityRegistry(),
            read_workspaces=lambda owner: frozenset({scope}) if owner == "alice" else frozenset(),
            read_permissions=lambda _owner: frozenset(),
            pipeline=pipeline,
        )
        assert current_agent_run() is None
        work = runtime.invoke(definition.agent_id, _context("alice"), workspace_scope=scope)
        if cancel:
            with pytest.raises(TurnCancelledError):
                await work
        else:
            _, reply = await work
            assert reply == "synthetic"
        ((run_id, stale_context),) = captured
        row = runs.get(run_id, actor_user_id="alice", workspace_scope=scope)
        assert row.status is (AgentRunStatus.CANCELLED if cancel else AgentRunStatus.COMPLETED)

    # A worker with a captured, now-closed invocation cannot become an owner.
    stale_context.run(denied)
    assert current_agent_invocation() is None
    assert current_agent_run() is None
    assert authority.write_grant_is_current(owner_decision)
    registry_read.assert_not_called()
    app.open_vault.assert_not_called()
    app.tls.assert_not_called()
    assert app.path.read_bytes() == before
    assert enroll_issue(app).require_human_approval is True


@pytest.mark.parametrize("enter_at", ["review", "vault"])
def test_issue_enrollment_rechecks_agent_scope_at_credential_boundaries(app, monkeypatch, enter_at):
    selection = RepositoryIssueAppSelection(_ENROLLMENT, 19, _APP_REF)
    registry_read = Mock(wraps=github_archive_enrollment.read_user_secret_reference)
    monkeypatch.setattr(github_archive_enrollment, "read_user_secret_reference", registry_read)
    secret_read = Mock(wraps=app.vault.get_secret)
    monkeypatch.setattr(app.vault, "get_secret", secret_read)
    with ExitStack() as stack:

        def reviewed(candidate):
            if enter_at == "review":
                stack.enter_context(agent_run_context("nested-review"))
            return candidate == selection

        def open_vault(**_kwargs):
            stack.enter_context(agent_run_context("nested-vault"))
            return app.vault

        app.open_vault.side_effect = open_vault
        with pytest.raises(PermissionError):
            enroll_repository_issue_app(
                selection,
                selection_is_current=reviewed,
                cancelled=app.cancelled,
                clock=lambda: _NOW,
            )
        assert current_agent_run() is not None
    if enter_at == "review":
        registry_read.assert_not_called()
        app.open_vault.assert_not_called()
    else:
        app.open_vault.assert_called_once()
    secret_read.assert_not_called()
    app.tls.assert_not_called()
    assert current_agent_run() is None


def test_issued_grant_requires_one_exact_approval_for_the_scoped_write_and_readback(
    app, monkeypatch
):
    grant = enroll_issue(app)
    repository = "example/source"
    operation = GitHubOperation.ISSUE_WRITE
    ledger = GitHubApprovalLedger(clock=lambda: _NOW)
    authority = GitHubAuthority(
        (grant,),
        (RepositoryPolicy(repository, frozenset({operation})),),
        approvals=ledger,
        clock=lambda: _NOW,
    )
    service = GitHubService(authority=authority)
    monkeypatch.setattr("rex.github_service.get_credential_vault", app.open_vault)
    decision = PolicyDecision(allowed=True, reason="fixture")
    monkeypatch.setattr(service._policy_engine, "decide", lambda *_args, **_kwargs: decision)
    response = Mock(status_code=201)
    response.json.return_value = {
        "number": 8,
        "title": "A reviewed issue",
        "body": "Fixture description",
        "state": "open",
        "html_url": f"https://github.com/{repository}/issues/8",
        "user": {"login": "fixture-app"},
        "created_at": "2026-12-05T00:01:00Z",
        "updated_at": "2026-12-05T00:01:00Z",
        "labels": [],
    }
    transport = Mock(return_value=response)
    monkeypatch.setattr("requests.sessions.Session.request", transport)
    app.open_vault.reset_mock()

    title, body = "A reviewed issue", "Fixture description"
    preview = service.preview_create_issue(repository, title, body, user_id="alice")
    assert preview.approval_binding is not None
    app.open_vault.assert_not_called()
    transport.assert_not_called()
    approval = ledger.issue(preview.approval_binding, approved_by="alice")
    with agent_run_context("nested-automation"), pytest.raises(GitHubAuthorizationError) as denied:
        service.create_issue(repository, title, body, user_id="alice", approval_id=approval)
    assert denied.value.decision.reason == "agent_issue_app_forbidden"
    app.open_vault.assert_not_called()
    transport.assert_not_called()
    with pytest.raises(GitHubAuthorizationError):
        service.create_issue(repository, title, "Changed", user_id="alice", approval_id=approval)
    transport.assert_not_called()
    issue = service.create_issue(repository, title, body, user_id="alice", approval_id=approval)
    assert issue.number == 8
    with pytest.raises(GitHubAuthorizationError):
        service.create_issue(repository, title, body, user_id="alice", approval_id=approval)
    assert [(call.kwargs["method"], call.kwargs["url"]) for call in transport.call_args_list] == [
        ("POST", f"https://api.github.com/repos/{repository}/issues"),
        ("GET", f"https://api.github.com/repos/{repository}/issues/8"),
    ]
    assert {call.kwargs["headers"]["Authorization"] for call in transport.call_args_list} == {
        f"token {_TOKEN}"
    }
