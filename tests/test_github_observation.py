"""Exercise the actual GitHub metadata adapter without touching a repository."""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import ssl
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock, call

import pytest

from bridge import rex_agent_workspaces_bridge as workspace_bridge
from rex import github_observation, permissions
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.run import REPOSITORY_AGENT_SOURCE, AgentRunStore, MonitorOccurrence
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore, definition_revision
from rex.credential_vault import InMemoryCredentialVault
from rex.github_observation import RepositoryArchiveTarget, read_repository_archive
from rex.github_policy import (
    GitHubAuthority,
    GitHubGrant,
    GitHubOperation,
    GitHubRequest,
    GrantKind,
    RepositoryPolicy,
)
from rex.proactivity.repository_monitor import (
    RepositoryAgentReview,
    RepositoryArchiveEnrollmentReview,
    _settle_repository_occurrence,
    read_approved_repository_archive,
    repository_archive_authority,
)
from rex.proactivity.scheduled_monitor import OwnerAgentMonitors
from rex.proactivity.unattended import (
    AgentConsentTarget,
    RepositoryAgentTarget,
    UnattendedAuthority,
    UnattendedGrantStore,
    UnattendedKind,
)
from rex.proactivity.workspace_grant import ResidentWorkspaceGrant
from rex.runtime.turn_engine import TurnEngine
from rex.scheduler import Scheduler
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.registry import Tool, ToolRegistry
from tests.test_agent_run import _definition

_NOW = datetime(2026, 12, 5, tzinfo=UTC)
_REF = "cred_" + "a" * 32
_OTHER_REF = "cred_" + "b" * 32
_TARGET = RepositoryArchiveTarget("Example/Source", 42, _REF, "1")
_PAYLOAD = {"id": 42, "full_name": "Example/Source", "archived": False}
_BINDING = {"integration": "github", "account": _TARGET.credential_account, "slot": "token"}
_TOKEN = "synthetic_fixture_value"


@pytest.fixture
def source(monkeypatch, tmp_path):
    grant = GitHubGrant(
        GrantKind.APP_INSTALLATION,
        "example",
        frozenset({_TARGET.repository}),
        {"metadata": "read"},
        _NOW + timedelta(hours=1),
        _REF,
        installation_id=37,
        rex_owner_user_id="alice",
        observation_repository_id=_TARGET.repository_id,
    )
    policy = RepositoryPolicy(_TARGET.repository, frozenset({GitHubOperation.READ}))
    vault = InMemoryCredentialVault(scope="user", user_id="alice")
    vault.set_secret(_REF, _TOKEN, **_BINDING)
    alice_registry = {"github.repo-42": {"ref": _REF, **_BINDING}}
    config_path = tmp_path / "config.json"
    config = {"credential_refs": {"users": {"alice": alice_registry}}}

    def save_registry():
        config_path.write_text(json.dumps(config), encoding="utf-8")

    save_registry()
    monkeypatch.setattr("rex.config_manager.resolve_config_path", lambda: config_path)
    vault_for = Mock(return_value=vault)
    monkeypatch.setattr(github_observation, "get_credential_vault", vault_for)

    stream = Mock()
    stream.status = 200
    headers = {"Content-Type": "application/json; charset=utf-8"}
    stream.getheader.side_effect = headers.get
    response_context = MagicMock()
    response_context.__enter__.return_value = stream
    response = BytesIO(json.dumps(_PAYLOAD).encode("utf-8"))
    stream.read1.side_effect = response.read1
    connection = Mock()
    connection.getresponse.return_value = response_context
    tls = Mock(return_value=connection)
    monkeypatch.setattr(github_observation, "HTTPSConnection", tls)

    data = SimpleNamespace(
        grant=grant,
        grants=[grant],
        policy=policy,
        now=_NOW,
        registry=alice_registry,
        config_path=config_path,
        save_registry=save_registry,
        headers=headers,
        stream=stream,
        response_context=response_context,
        connection=connection,
        tls=tls,
        vault_for=vault_for,
        consent=Mock(return_value=True),
        cancelled=Mock(return_value=False),
    )

    def read_authority():
        return GitHubAuthority(lambda: data.grants, (data.policy,), clock=lambda: data.now)

    def read(owner="alice", target=_TARGET):
        return read_repository_archive(
            owner,
            target,
            read_authority=read_authority,
            consent_is_current=data.consent,
            cancelled=data.cancelled,
        )

    data.read = read
    data.read_authority = read_authority
    return data


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("token", [_TOKEN, "synthetic_installation.header.body.signature"])
def test_exact_repository_uses_only_the_owner_vault_and_projects_a_boolean(source, archived, token):
    source.grants.insert(0, replace(source.grant, credential_ref=_OTHER_REF))
    source.vault_for.return_value.set_secret(_REF, token, **_BINDING)
    body = json.dumps({**_PAYLOAD, "archived": archived, "description": "ignored"}).encode()
    source.stream.read1.side_effect = BytesIO(body).read1
    before = datetime.now(UTC)

    sample = source.read()

    assert sample.archived is archived
    assert before <= sample.sampled_at <= datetime.now(UTC)
    assert set(sample.__slots__) == {"archived", "sampled_at"}
    assert source.tls.call_args.args == ("api.github.com",)
    context = source.tls.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    source.vault_for.assert_called_once_with(scope="user", user_id="alice")
    source.consent.assert_called_with("alice", _TARGET)
    source.connection.request.assert_called_once()
    request = source.connection.request.call_args
    assert request.args == ("GET", "/repos/example/source")
    assert request.kwargs["headers"]["Authorization"] == f"Bearer {token}"
    source.response_context.__exit__.assert_called_once()
    source.connection.close.assert_called_once()


@pytest.mark.parametrize(
    "reason",
    [
        "other_owner",
        "legacy_grant",
        "user_grant",
        "missing_installation",
        "invalid_installation",
        "expired",
        "revoked",
        "duplicate",
        "wrong_grant_repo",
        "multiple_repositories",
        "wrong_repository_id",
        "general_grant",
        "write_grant",
        "missing_metadata",
        "policy_revision",
        "policy_denies",
        "policy_requires_approval",
        "no_consent",
        "cancelled",
        "invalid_user",
    ],
)
def test_denied_authority_opens_neither_vault_nor_network(source, reason):
    owner = "alice"
    if reason == "other_owner":
        owner = "bob"
    elif reason == "legacy_grant":
        source.grants[:] = [replace(source.grant, rex_owner_user_id=None)]
    elif reason == "user_grant":
        source.grants[:] = [replace(source.grant, kind=GrantKind.USER_AUTHORIZATION)]
    elif reason == "missing_installation":
        source.grants[:] = [replace(source.grant, installation_id=None)]
    elif reason == "invalid_installation":
        source.grants[:] = [replace(source.grant, installation_id=True)]
    elif reason == "expired":
        source.now = source.grant.expires_at
    elif reason == "revoked":
        source.grants[:] = [replace(source.grant, revoked=True)]
    elif reason == "duplicate":
        source.grants.append(replace(source.grant, revoked=True))
    elif reason == "wrong_grant_repo":
        source.grants[:] = [replace(source.grant, repositories=frozenset({"example/other"}))]
    elif reason == "multiple_repositories":
        source.grants[:] = [
            replace(source.grant, repositories=frozenset({_TARGET.repository, "example/other"}))
        ]
    elif reason == "wrong_repository_id":
        source.grants[:] = [replace(source.grant, observation_repository_id=43)]
    elif reason == "general_grant":
        source.grants[:] = [replace(source.grant, observation_repository_id=None)]
    elif reason == "write_grant":
        source.grants[:] = [
            replace(source.grant, permissions={"metadata": "read", "issues": "write"})
        ]
    elif reason == "missing_metadata":
        source.grants[:] = [replace(source.grant, permissions={})]
    elif reason == "policy_revision":
        source.policy = replace(source.policy, policy_revision="2")
    elif reason == "policy_denies":
        source.policy = replace(source.policy, allowed=frozenset())
    elif reason == "policy_requires_approval":
        source.policy = replace(source.policy, require_approval=frozenset({GitHubOperation.READ}))
    elif reason == "no_consent":
        source.consent.return_value = False
    elif reason == "cancelled":
        source.cancelled.return_value = True
    else:
        owner = "../alice"

    assert source.read(owner) is None
    source.vault_for.assert_not_called()
    source.tls.assert_not_called()


def test_observation_grant_cannot_authorize_general_github_access(source):
    source.policy = replace(
        source.policy, allowed=frozenset({GitHubOperation.READ, GitHubOperation.ISSUE_WRITE})
    )
    for operation in source.policy.allowed:
        decision = source.read_authority().evaluate(
            GitHubRequest(operation, _TARGET.repository, owner="example", user_id="alice")
        )
        assert not decision.allowed
        assert decision.credential_ref is None


def test_reference_rotated_during_dispatch_policy_lookup_never_reaches_github(source):
    def read_grants():
        if source.connection.connect.called:
            source.registry["github.repo-42"]["ref"] = _OTHER_REF
            source.save_registry()
        return source.grants

    assert (
        read_repository_archive(
            "alice",
            _TARGET,
            read_authority=lambda: GitHubAuthority(
                read_grants, (source.policy,), clock=lambda: _NOW
            ),
            consent_is_current=source.consent,
            cancelled=source.cancelled,
        )
        is None
    )
    source.connection.connect.assert_called_once()
    source.connection.request.assert_not_called()


@pytest.mark.parametrize("wrong_field", ["ref", "account", "slot", "missing"])
def test_vault_reference_never_falls_back(source, monkeypatch, wrong_field):
    monkeypatch.setenv("GITHUB_TOKEN", "fallback_fixture_value")
    monkeypatch.setenv("REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK", "1")
    if wrong_field == "missing":
        source.registry.clear()
    else:
        source.registry["github.repo-42"][wrong_field] = _OTHER_REF
    source.save_registry()
    assert source.read() is None
    source.vault_for.assert_not_called()
    source.tls.assert_not_called()


@pytest.mark.parametrize("phase", ["vault", "tls", "body"])
@pytest.mark.parametrize("retired", ["grant", "policy", "reference", "consent", "cancellation"])
def test_current_authority_is_rechecked_before_dispatch_and_publish(source, phase, retired):
    def retire():
        if retired == "grant":
            source.grants.clear()
        elif retired == "policy":
            source.policy = replace(source.policy, policy_revision="2")
        elif retired == "reference":
            source.registry["github.repo-42"]["ref"] = _OTHER_REF
            source.save_registry()
        elif retired == "consent":
            source.consent.return_value = False
        else:
            source.cancelled.return_value = True

    if phase == "vault":
        vault = source.vault_for.return_value

        def open_vault(**kwargs):
            retire()
            return vault

        source.vault_for.side_effect = open_vault
    elif phase == "tls":
        source.connection.connect.side_effect = retire
    else:
        original = source.stream.read1.side_effect

        def finish_read(size):
            result = original(size)
            if not result:
                retire()
            return result

        source.stream.read1.side_effect = finish_read

    assert source.read() is None
    assert source.connection.request.call_count == (1 if phase == "body" else 0)


@pytest.mark.parametrize(
    "payload",
    [
        {"id": 41},
        {"id": 42.0},
        {"id": True},
        {"full_name": "Elsewhere/Source"},
        {"full_name": "Example/Renamed"},
        {"archived": "false"},
        {"archived": 1},
        {"archived": None},
        b"null",
        b"\xff",
        b'{"id":42,"full_name":"Example/Source","archived":true,"archived":false}',
    ],
)
def test_ambiguous_or_different_metadata_produces_no_sample(source, payload):
    body = json.dumps({**_PAYLOAD, **payload}).encode() if isinstance(payload, dict) else payload
    source.stream.read1.side_effect = BytesIO(body).read1
    assert source.read() is None


@pytest.mark.parametrize("status", [301, 302, 307, 401, 403, 404, 429, 500])
def test_redirects_and_provider_errors_do_not_read_body_or_retry(source, status):
    source.stream.status = status
    source.headers["Location"] = "https://other.invalid/"
    assert source.read() is None
    source.stream.read1.assert_not_called()
    source.connection.request.assert_called_once()


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Length": "70000"},
        {"Content-Length": "400"},
        {"Content-Encoding": "gzip"},
        {"Content-Type": "text/html"},
        {"Transfer-Encoding": "gzip"},
        {"Transfer-Encoding": "chunked", "Content-Length": "42"},
        {},
    ],
)
def test_response_limits_and_transport_metadata(source, headers):
    source.headers.update(headers)
    if not headers:
        source.stream.read1.side_effect = BytesIO(b" " * 70000).read1
    assert source.read() is None
    if not headers:
        assert sum(call.args[0] for call in source.stream.read1.call_args_list) == 65537


def test_expired_read_has_no_sample_even_if_the_body_would_have_matched(source, monkeypatch):
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(github_observation, "monotonic", clock)
    original = source.stream.read1.side_effect

    def late_read(size):
        clock.return_value = 15.0
        return original(size)

    source.stream.read1.side_effect = late_read
    assert source.read() is None
    source.connection.close.assert_called_once()


def test_deadline_interrupts_a_response_wait_before_headers_arrive(source, monkeypatch):
    monkeypatch.setattr(github_observation, "_DEADLINE_SECONDS", 0.5)
    interrupted = Event()
    source.connection.sock.shutdown.side_effect = lambda _: interrupted.set()

    def wait_for_headers():
        assert interrupted.wait(2), "the overall deadline did not interrupt the socket"
        raise OSError("synthetic socket shut down")

    source.connection.getresponse.side_effect = wait_for_headers
    assert source.read() is None
    source.connection.request.assert_called_once()
    source.connection.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    source.connection.close.assert_called_once()


@pytest.mark.parametrize(
    "name", ["example/..", "https://other/source", "example/a?b", "example/a%2fb", "example/a/b"]
)
def test_target_name_cannot_change_the_approved_endpoint(name):
    with pytest.raises(ValueError, match="exact GitHub repository"):
        replace(_TARGET, repository=name)


@pytest.fixture
def repository_consent(tmp_path, source):
    definition = _definition(owner_user_id="alice")
    definitions = AgentDefinitionStore(users_data_dir=tmp_path)
    definitions.save(definition, actor_user_id="alice")
    store = UnattendedGrantStore(tmp_path)
    authority = UnattendedAuthority(store, clock=lambda: source.now)
    target = RepositoryAgentTarget(
        AgentConsentTarget(
            definition.agent_id, definition.workspace_scope, definition_revision(definition)
        ),
        _TARGET,
    )
    request = {"owner_user_id": "alice", "actor_user_id": "alice", "target": target}
    digest = authority.review_repository_agent_consent(**request)
    return SimpleNamespace(
        definition=definition,
        definitions=definitions,
        store=store,
        authority=authority,
        request=request,
        digest=digest,
        source=source,
    )


def test_repository_review_is_exact_owner_bound_and_single_use(repository_consent):
    case = repository_consent
    authority, request = case.authority, case.request
    target = request["target"]
    with pytest.raises(PermissionError):
        authority.review_repository_agent_consent(**(request | {"actor_user_id": "bob"}))
    with pytest.raises(ValueError):
        authority.grant(
            owner_user_id="alice",
            actor_user_id="alice",
            kind=UnattendedKind.MONITOR,
            source="github_repository_agent",
            lifetime=timedelta(hours=1),
        )

    selections = [
        replace(target, repository=replace(_TARGET, repository=name))
        for name in ("example/other", "elsewhere/source")
    ] + [
        replace(target, repository=replace(_TARGET, repository_id=43)),
        replace(target, repository=replace(_TARGET, credential_ref=_OTHER_REF)),
        replace(target, repository=replace(_TARGET, policy_revision="2")),
        replace(target, agent=replace(target.agent, workspace_scope="other-workspace")),
        replace(target, agent=replace(target.agent, definition_digest="b" * 64)),
        replace(target, agent=replace(target.agent, agent_id="other-agent")),
    ]
    for selection in selections:
        with pytest.raises(PermissionError):
            authority.set_repository_agent_consent(
                **(request | {"target": selection}),
                confirmed_digest=case.digest,
                require_current_review=lambda: None,
            )

    current = Mock(side_effect=[None, PermissionError("review closed")])
    with pytest.raises(PermissionError):
        authority.set_repository_agent_consent(
            **request,
            confirmed_digest=case.digest,
            require_current_review=current,
        )
    assert authority.repository_agent_approval("alice") is None

    def save(**options):
        return authority.set_repository_agent_consent(
            **options, require_current_review=lambda: None
        )

    first = save(**request, confirmed_digest=case.digest)
    with pytest.raises(PermissionError):
        save(**request, confirmed_digest=case.digest)
    new_request = request | {"target": selections[0]}
    second = save(
        **new_request, confirmed_digest=authority.review_repository_agent_consent(**new_request)
    )
    assert second.grant.grant_id != first.grant.grant_id
    restored = UnattendedAuthority(case.store, clock=lambda: case.source.now)
    assert restored.repository_agent_approval("alice") == second
    assert restored.repository_agent_approval("bob") is None
    assert not restored.check("alice", UnattendedKind.MONITOR, second.grant.source).allowed
    assert not restored.check("alice", UnattendedKind.ACT, second.grant.source).allowed
    assert all(grant.revoked_at for grant in case.store.load("alice").grants[:-1])
    case.source.now += timedelta(hours=24)
    assert restored.repository_agent_approval("alice") is None


@pytest.fixture
def desktop_review(repository_consent):
    case = repository_consent
    workspace = case.definition.workspace_scope
    case.read_workspaces = Mock(return_value=frozenset({workspace}))
    case.visit_is_current = Mock(side_effect=lambda owner: owner == "alice")
    case.review = RepositoryAgentReview(
        authority=case.authority,
        definitions=case.definitions,
        read_workspaces=case.read_workspaces,
        read_github_authority=case.source.read_authority,
        visit_is_current=case.visit_is_current,
    )
    return case


def test_owner_review_confirms_metadata_consent_without_opening_vault_or_network(desktop_review):
    case = desktop_review
    target = case.request["target"]
    with pytest.raises(PermissionError):
        case.review.prepare("bob", target)
    case.read_workspaces.assert_not_called()
    digest = case.review.prepare("alice", target)
    assert case.authority.repository_agent_approval("alice") is None

    saved = case.review.confirm("alice", target, confirmed_digest=digest)

    assert case.authority.repository_agent_approval("alice") == saved
    assert saved.grant.repository_agent_target == target
    case.source.vault_for.assert_not_called()
    case.source.tls.assert_not_called()


@pytest.mark.parametrize("problem", ["malformed", "duplicate", "invalid_migration_metadata"])
def test_invalid_registry_stops_observation_and_review_without_repair(desktop_review, problem):
    case = desktop_review
    path = case.source.config_path
    original = path.read_text(encoding="utf-8")
    if problem == "malformed":
        invalid = "{"
    elif problem == "duplicate":
        invalid = '{"credential_refs": {},' + original[1:]
    else:
        case.source.registry["github.repo-42"]["migrated_from"] = []
        case.source.save_registry()
        invalid = path.read_text(encoding="utf-8")
    path.write_text(invalid, encoding="utf-8")

    assert case.source.read() is None
    with pytest.raises(PermissionError, match="credential is unavailable"):
        case.review.prepare("alice", case.request["target"])
    assert path.read_text(encoding="utf-8") == invalid
    case.source.vault_for.assert_not_called()
    case.source.tls.assert_not_called()


@pytest.fixture
def enrollment_review(desktop_review, monkeypatch):
    case = desktop_review
    for app_id in (12, 13):
        account = f"app-{app_id}"
        case.source.registry[f"github.{account}"] = {
            "ref": _REF,
            "integration": "github",
            "account": account,
            "slot": "private_key",
        }
    case.source.save_registry()
    case.enrollment_review = RepositoryArchiveEnrollmentReview(
        authority=case.authority,
        definitions=case.definitions,
        read_workspaces=case.read_workspaces,
        visit_is_current=case.visit_is_current,
    )
    case.app_selection = {
        "repository": "Example/Source",
        "repository_id": 42,
        "app_id": 12,
        "installation_id": 37,
    }
    case.agent_selection = case.request["target"].agent
    case.source.now = datetime.now(UTC)
    case.issued = replace(
        case.source.grant,
        credential_ref=_OTHER_REF,
        expires_at=case.source.now + timedelta(minutes=45),
    )

    def issue(*_args, **_kwargs):
        case.source.registry["github.repo-42"]["ref"] = _OTHER_REF
        case.source.save_registry()
        case.source.vault_for.return_value.set_secret(_OTHER_REF, _TOKEN, **_BINDING)
        return case.issued

    case.issue = issue
    case.exchange = Mock(side_effect=issue)
    monkeypatch.setattr(
        "rex.proactivity.repository_monitor.enroll_repository_archive_app", case.exchange
    )
    return case


@pytest.mark.anyio
@pytest.mark.parametrize("retirement", ["registration", "consent"])
async def test_repository_settlement_retires_before_next_consent_lookup(
    enrollment_review, monkeypatch, retirement
):
    case = enrollment_review
    approval = case.enrollment_review.enroll_after_native_confirmation(
        "alice",
        case.agent_selection,
        **case.app_selection,
        confirmed_digest=case.enrollment_review.prepare(
            "alice", case.agent_selection, **case.app_selection
        ),
    )
    current = Mock(return_value=True)
    read_approval = Mock(wraps=case.authority.repository_agent_approval)
    read_reference = RepositoryArchiveTarget.current_vault_reference

    def retire_after_reference(target, owner):
        reference = read_reference(target, owner)
        if retirement == "registration":
            current.return_value = False
        else:
            case.authority.clear_repository_agent_consent(
                owner_user_id=owner, actor_user_id=owner, require_current_review=lambda: None
            )
        return reference

    monkeypatch.setattr(case.authority, "repository_agent_approval", read_approval)
    monkeypatch.setattr(RepositoryArchiveTarget, "current_vault_reference", retire_after_reference)
    runtime = Mock()
    read_workspace = Mock(return_value="membership")
    occurrence = MonitorOccurrence(REPOSITORY_AGENT_SOURCE, "1" * 64, datetime.now(UTC))

    assert _settle_repository_occurrence(
        asyncio.get_running_loop(),
        runtime,
        case.definitions,
        case.authority,
        "alice",
        approval,
        occurrence,
        current,
        workspace=ResidentWorkspaceGrant("membership", read_workspace),
    )
    assert read_approval.call_args_list == [call("alice")] * (
        1 if retirement == "registration" else 2
    )
    read_workspace.assert_not_called()
    assert runtime.mock_calls == []


@pytest.mark.parametrize("change", ["retired", "revoked", "expired", "future"])
def test_repository_settlement_discards_a_stale_occurrence_before_handoff(
    enrollment_review, monkeypatch, change
):
    case = enrollment_review
    approval = case.enrollment_review.enroll_after_native_confirmation(
        "alice",
        case.agent_selection,
        **case.app_selection,
        confirmed_digest=case.enrollment_review.prepare(
            "alice", case.agent_selection, **case.app_selection
        ),
    )
    sampled = datetime.now(UTC)
    clock = Mock()
    clock.now.return_value = sampled
    monkeypatch.setattr("rex.proactivity.repository_monitor.datetime", clock)
    current = Mock(return_value=True)
    runtime = Mock()
    runtime.invoke_repository_monitor.side_effect = PermissionError

    def reconcile(_owner, *, workspace_scope, require_current):
        if change == "retired":
            current.return_value = False
        elif change == "revoked":
            case.authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=True)
        elif change == "expired":
            clock.now.return_value = sampled + timedelta(seconds=151)

    runtime.reconcile_interrupted.side_effect = reconcile
    due_at = sampled + timedelta(seconds=1) if change == "future" else sampled
    occurrence = MonitorOccurrence(REPOSITORY_AGENT_SOURCE, "1" * 64, due_at)

    assert _settle_repository_occurrence(
        Mock(),
        runtime,
        case.definitions,
        case.authority,
        "alice",
        approval,
        occurrence,
        current,
        workspace=ResidentWorkspaceGrant("membership", lambda: "membership"),
    )
    if change == "future":
        runtime.reconcile_interrupted.assert_not_called()
    else:
        runtime.reconcile_interrupted.assert_called_once_with(
            "alice", workspace_scope=case.agent_selection.workspace_scope, require_current=ANY
        )
    runtime.invoke_repository_monitor.assert_not_called()


def _archive_journal(case, tmp_path, monkeypatch, failure):
    def set_workspace(allowed):
        permissions.set_agent_workspace_grant(
            "alice", case.agent_selection.workspace_scope, actor_user_id="alice", allowed=allowed
        )

    workspace_options = {"read_workspaces": case.read_workspaces}
    if failure == "workspace_handoff":
        monkeypatch.setattr(permissions, "_get_db_path", lambda: tmp_path / "permissions.db")
        set_workspace(True)
        workspace_options = {}

    class Runs(AgentRunStore):
        renewed = False

        def reconcile_interrupted(self, **kwargs):
            result = super().reconcile_interrupted(**kwargs)
            if failure == "workspace_handoff" and not self.renewed:
                set_workspace(False)
                set_workspace(True)
                self.renewed = True
            return result

        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as db:

                def retire(statement):
                    if failure == "recovery_lock" and statement == "BEGIN IMMEDIATE":
                        case.authority.clear_repository_agent_consent(
                            owner_user_id="alice",
                            actor_user_id="alice",
                            require_current_review=lambda: None,
                        )
                    if "status = 'running' ORDER BY rowid" in statement:
                        self.recovery_reads.append(statement)
                    if not statement.startswith("INSERT INTO agent_runs"):
                        return
                    if failure == "revoke":
                        case.authority.clear_repository_agent_consent(
                            owner_user_id="alice",
                            actor_user_id="alice",
                            require_current_review=lambda: None,
                        )
                    if failure == "rotate":
                        case.source.registry["github.repo-42"]["ref"] = _REF
                        case.source.save_registry()

                db.set_trace_callback(retire)
                yield db

    runs = Runs(root=tmp_path)
    runs.recovery_reads = []
    return runs, workspace_options


def _fail_first_archive_claim(runs, monkeypatch, failure):
    original_start = runs.start
    first_attempt = True

    def start(definition, context, **kwargs):
        nonlocal first_attempt
        if first_attempt:
            first_attempt = False
            if failure == "journal":
                raise sqlite3.OperationalError("synthetic temporary journal failure")
            reason = (
                "agent_deadline_exceeded" if failure == "admission_deadline" else "explicit_cancel"
            )
            context.cancellation.cancel(reason)
        return original_start(definition, context, **kwargs)

    monkeypatch.setattr(runs, "start", start)


async def _poll_archive_transition(case, monitors, scheduler, job, poll, reads, records):
    monitors.install_callback(asyncio.get_running_loop())
    assert scheduler.get_job(job).schedule == "interval:60"
    assert not scheduler.run_job(job, manual=True)
    assert job in await poll(False)
    assert not reads and not records()
    assert job not in await poll(True, seconds=59)
    assert case.source.connection.request.call_count == 1
    assert job in await poll(True, seconds=1)
    return case.source.now


def _assert_archive_claimed(case, runs, reads, contexts, records, observed, failure):
    assert reads == ["alice"]
    assert len(records()) == 1
    assert datetime.fromisoformat(records()[0][0]) == observed
    if failure == "worker_timeout":
        assert contexts[0].cancellation.reason is None
        with runs._connect("alice") as db:
            assert db.execute("SELECT status FROM agent_runs").fetchone()[0] == "failed"
    assert all(call.kwargs["user_id"] == "alice" for call in case.source.vault_for.call_args_list)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "journal",
        "admission_deadline",
        "explicit_cancel",
        "revoke",
        "rotate",
        "recovery_lock",
        "workspace_handoff",
        "worker_timeout",
    ],
)
async def test_resident_archive_poll_uses_private_journal(
    enrollment_review, tmp_path, monkeypatch, failure
):
    case = enrollment_review
    base = case.source.now
    elapsed = Mock(return_value=0)
    monkeypatch.setattr("rex.proactivity.repository_monitor.monotonic", elapsed)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return case.source.now.astimezone(tz)

    for module in (
        "rex.github_observation",
        "rex.proactivity.repository_monitor",
        "rex.agents.runtime",
    ):
        monkeypatch.setattr(f"{module}.datetime", Clock, raising=False)

    case.enrollment_review.enroll_after_native_confirmation(
        "alice",
        case.agent_selection,
        **case.app_selection,
        confirmed_digest=case.enrollment_review.prepare(
            "alice", case.agent_selection, **case.app_selection
        ),
    )
    case.store.mutate("bob", lambda state: state)
    reads = []
    contexts = []
    registry = ToolRegistry()
    registry.register(Tool("fixture_write", "Fixture write", [], [], Mock(), operation="mutation"))
    dispatcher = ToolDispatcher(registry)

    async def pipeline(events, *_args):
        contexts.append(events.context)
        assert events.context.user_id == "alice"
        assert dispatcher.dispatch("fixture_write", {}, {"user_id": "alice"}).status == "denied"
        reads.append(events.context.user_id)
        if failure == "worker_timeout":
            raise TimeoutError("synthetic worker timeout")
        return "done"

    runs, workspace_options = _archive_journal(case, tmp_path, monkeypatch, failure)
    runtime = AgentRuntime(
        definitions=case.definitions,
        runs=runs,
        engine=TurnEngine(),
        registry=registry.capability_registry,
        **workspace_options,
        read_permissions=lambda _: frozenset(),
        pipeline=pipeline,
        tools=registry,
        unattended_authority=case.authority,
    )
    if failure in {"journal", "admission_deadline", "explicit_cancel"}:
        _fail_first_archive_claim(runs, monkeypatch, failure)

    scheduler = Scheduler(jobs_file=tmp_path / "jobs.json", now_func=lambda: case.source.now)
    monitors = OwnerAgentMonitors(
        scheduler,
        runtime,
        case.definitions,
        case.authority,
        **workspace_options,
        inbox_runs=runs,
    )
    job = "resident_repository_agent"

    async def poll(archived, *, seconds=60):
        elapsed.return_value += seconds
        case.source.now = base + timedelta(seconds=elapsed.return_value)
        data = _PAYLOAD | {"archived": archived}
        case.source.stream.read1.side_effect = BytesIO(json.dumps(data).encode("utf-8")).read1
        return await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)

    def records():
        with runs._connect("alice") as db:
            return db.execute("SELECT due_at FROM agent_monitor_occurrences").fetchall()

    try:
        observed = await _poll_archive_transition(
            case, monitors, scheduler, job, poll, reads, records
        )
        if failure == "workspace_handoff":
            assert runs.renewed and not records()
        assert reads == (["alice"] if failure in {None, "worker_timeout"} else [])
        assert job in await poll(True)
        if failure in {"revoke", "rotate", "recovery_lock"}:
            assert not reads and not records()
            assert case.source.connection.request.call_count == 2
            if failure == "recovery_lock":
                assert not runs.recovery_reads
            return
        if failure == "explicit_cancel":
            assert not reads and not records()
            return
        _assert_archive_claimed(case, runs, reads, contexts, records, observed, failure)

        await poll(False, seconds=116)  # A missed sample requires a silent baseline.
        monitors.install_callback(asyncio.get_running_loop())  # Core restart clears memory.
        await poll(True)
        await poll(None)  # An invalid provider result also breaks continuity.
        await poll(False)
        assert reads == ["alice"] and len(records()) == 1
    finally:
        runs.close()


def test_archive_enrollment_through_private_desktop_visit(enrollment_review, monkeypatch):
    case = enrollment_review
    current_time = _NOW.timestamp()
    visit = True
    monkeypatch.setattr(workspace_bridge, "time", lambda: current_time)
    monkeypatch.setattr(workspace_bridge, "UnattendedAuthority", lambda: case.authority)
    monkeypatch.setattr(workspace_bridge, "AgentDefinitionStore", lambda: case.definitions)
    monkeypatch.setattr(workspace_bridge, "read_agent_workspace_grants", case.read_workspaces)
    monkeypatch.setattr(workspace_bridge, "_audit_change", Mock())
    envelope = {
        "user": "alice",
        "session_id": "8993fab2-df86-4ab3-9552-1984b125c89a",
        "data_scope": "private",
    }
    selection = {
        "agent_id": case.agent_selection.agent_id,
        "workspace": case.agent_selection.workspace_scope,
        "repository": "example/source",
        "repository_id": "42",
        "app_id": "12",
        "installation_id": "37",
    }

    def manage(action, **fields):
        return workspace_bridge.manage_workspaces(
            {**envelope, "action": action, **fields}, visit_open=lambda: visit
        )

    with pytest.raises(ValueError):
        workspace_bridge.manage_workspaces(
            {**envelope, "action": "review_repository_agent", **selection}
        )
    with pytest.raises(ValueError):
        manage("review_repository_agent", **(selection | {"repository_id": 42.0}))
    case.read_workspaces.assert_not_called()
    preview = manage("review_repository_agent", **selection)
    assert preview["repository"] == selection["repository"]
    case.source.vault_for.assert_not_called()
    case.exchange.assert_not_called()

    save = selection | {
        "confirmed_digest": preview["digest"],
        "review_expires_at": str(int(current_time * 1000) + 60_000),
    }
    case.read_workspaces.reset_mock()
    current_time += 60
    with pytest.raises(PermissionError):
        manage("save_repository_agent_consent", **save)
    case.read_workspaces.assert_not_called()
    current_time -= 59
    visit = False
    with pytest.raises(PermissionError):
        manage("save_repository_agent_consent", **save)
    case.exchange.assert_not_called()

    visit = True
    issued = manage("save_repository_agent_consent", **save)
    assert issued["status"] == "repository_agent_consent_saved"
    case.exchange.assert_called_once()
    with pytest.raises(PermissionError):
        manage("save_repository_agent_consent", **save)
    assert manage("get_repository_agent_consent")["approval"] == {
        "name": case.definition.name,
        "scope": selection["workspace"],
        "repository": selection["repository"],
        "expiresAt": issued["expiresAt"],
    }

    case.read_workspaces.side_effect = AssertionError("revocation must not read workspaces")
    assert manage("clear_repository_agent_consent")["status"] == "repository_agent_consent_cleared"
    assert manage("get_repository_agent_consent")["approval"] is None
    case.exchange.assert_called_once()
    case.source.tls.assert_not_called()


@pytest.mark.parametrize("action", ["prepare", "confirm", "enrollment", "exchange"])
def test_repository_review_refuses_unsupported_policy_before_credentials(
    enrollment_review, monkeypatch, action
):
    case = enrollment_review
    definition = replace(case.definition, escalation_policy={"custom": True})
    case.definitions.save(definition, actor_user_id="alice")
    agent = replace(case.agent_selection, definition_digest=definition_revision(definition))
    target = replace(case.request["target"], agent=agent)
    credential = Mock(wraps=target.repository.current_vault_reference)
    monkeypatch.setattr(type(target.repository), "current_vault_reference", credential)
    enrollment_credential = Mock(return_value=_REF)
    monkeypatch.setattr(
        "rex.proactivity.repository_monitor.read_user_secret_reference", enrollment_credential
    )

    with pytest.raises(PermissionError, match="execution policy is unsupported"):
        if action == "prepare":
            case.review.prepare("alice", target)
        elif action == "confirm":
            case.review.confirm("alice", target, confirmed_digest="0" * 64)
        elif action == "enrollment":
            case.enrollment_review.prepare("alice", agent, **case.app_selection)
        else:
            case.enrollment_review.enroll_after_native_confirmation(
                "alice", agent, confirmed_digest="0" * 64, **case.app_selection
            )

    credential.assert_not_called()
    enrollment_credential.assert_not_called()
    case.exchange.assert_not_called()
    assert case.authority.repository_agent_approval("alice") is None


def test_native_enrollment_previews_the_exact_agent_and_app_before_exchange(enrollment_review):
    case = enrollment_review
    review = case.enrollment_review
    with pytest.raises(PermissionError):
        review.prepare("bob", case.agent_selection, **case.app_selection)
    case.read_workspaces.assert_not_called()

    digest = review.prepare("alice", case.agent_selection, **case.app_selection)
    case.source.vault_for.assert_not_called()
    case.exchange.assert_not_called()
    for changed in (
        {"repository": "Example/Elsewhere"},
        {"app_id": 13},
        {"installation_id": 38},
        {"repository_id": 43},
    ):
        with pytest.raises(PermissionError, match="selection changed"):
            review.enroll_after_native_confirmation(
                "alice",
                case.agent_selection,
                confirmed_digest=digest,
                **(case.app_selection | changed),
            )
    case.exchange.assert_not_called()

    approval = review.enroll_after_native_confirmation(
        "alice", case.agent_selection, confirmed_digest=digest, **case.app_selection
    )
    (selection,) = case.exchange.call_args.args
    assert selection.app_id == 12
    assert selection.enrollment.repository == "example/source"
    assert selection.enrollment.previous_reference == _REF
    case.exchange.assert_called_once()
    assert approval == case.authority.repository_agent_approval("alice")
    target = approval.grant.repository_agent_target
    assert target.installation_id == 37
    assert target.repository.credential_ref == _OTHER_REF
    assert approval.grant.expires_at == case.issued.expires_at

    registration = Mock(return_value=True)
    policy = repository_archive_authority(
        "alice", approval, case.authority, is_current=registration
    )
    assert target.repository.policy_allows("alice", policy)
    assert not target.repository.policy_allows("bob", policy)
    for operation in (GitHubOperation.READ, GitHubOperation.CODE_WRITE):
        assert not policy.evaluate(
            GitHubRequest(operation, "example/source", "example", user_id="alice")
        ).allowed
    assert (
        read_approved_repository_archive(
            "alice",
            approval,
            authority=case.authority,
            definitions=case.definitions,
            workspace_is_current=lambda: (
                case.definition.workspace_scope in case.read_workspaces("alice")
            ),
            registration_is_current=lambda: True,
            cancelled=lambda: False,
        ).archived
        is False
    )
    assert case.authority.revoke(
        owner_user_id="alice", actor_user_id="alice", grant_id=approval.grant.grant_id
    )
    assert not target.repository.policy_allows("alice", policy)


@pytest.mark.parametrize("after_lookup", [False, True])
def test_archive_policy_stops_at_a_retired_registration(enrollment_review, after_lookup):
    case = enrollment_review
    review = case.enrollment_review
    digest = review.prepare("alice", case.agent_selection, **case.app_selection)
    approval = review.enroll_after_native_confirmation(
        "alice", case.agent_selection, confirmed_digest=digest, **case.app_selection
    )
    registration = Mock(return_value=False)

    def read_approval(_owner):
        registration.return_value = False
        return approval

    approval_lookup = Mock(side_effect=read_approval)
    case.authority.repository_agent_approval = approval_lookup
    policy = repository_archive_authority(
        "alice", approval, case.authority, is_current=registration
    )
    registration.return_value = after_lookup
    assert not approval.grant.repository_agent_target.repository.policy_allows("alice", policy)
    assert approval_lookup.call_count == int(after_lookup)


@pytest.mark.parametrize(
    "changed",
    ["policy", "token", "signing_key", "installation", "expiry", "old_reference", "invalid_id"],
)
def test_issued_token_does_not_publish_when_enrollment_is_no_longer_valid(
    enrollment_review, changed
):
    case = enrollment_review
    review = case.enrollment_review
    if changed == "invalid_id":
        case.app_selection["installation_id"] = 1
        case.issued = replace(case.issued, installation_id=1)
    digest = review.prepare("alice", case.agent_selection, **case.app_selection)

    def issue(*args, **kwargs):
        grant = case.issue(*args, **kwargs)
        if changed == "policy":
            case.authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=True)
            case.authority.set_paused(owner_user_id="alice", actor_user_id="alice", paused=False)
        elif changed in {"token", "signing_key"}:
            name = "github.repo-42" if changed == "token" else "github.app-12"
            case.source.registry[name]["ref"] = "cred_" + "c" * 32
            case.source.save_registry()
        elif changed == "installation":
            return replace(grant, installation_id=38)
        elif changed == "invalid_id":
            return replace(grant, installation_id=True)
        elif changed == "old_reference":
            return replace(grant, credential_ref=_REF)
        else:
            case.source.now = grant.expires_at
        return grant

    case.exchange.side_effect = issue
    with pytest.raises(PermissionError):
        review.enroll_after_native_confirmation(
            "alice", case.agent_selection, confirmed_digest=digest, **case.app_selection
        )
    assert case.authority.repository_agent_approval("alice") is None
    assert case.store.load("alice").grants == ()
    case.source.tls.assert_not_called()


@pytest.mark.parametrize(
    "retired", ["app_key", "repository_token", "definition", "workspace", "visit"]
)
def test_native_enrollment_rejects_a_retired_preview(enrollment_review, retired):
    case = enrollment_review
    review = case.enrollment_review
    digest = review.prepare("alice", case.agent_selection, **case.app_selection)
    if retired in {"app_key", "repository_token"}:
        logical_name = "github.app-12" if retired == "app_key" else "github.repo-42"
        case.source.registry[logical_name]["ref"] = _OTHER_REF
        case.source.save_registry()
    elif retired == "definition":
        case.definitions.save(replace(case.definition, name="Changed"), actor_user_id="alice")
    elif retired == "workspace":
        case.read_workspaces.return_value = frozenset()
    else:
        case.visit_is_current.side_effect = None
        case.visit_is_current.return_value = False
    with pytest.raises(PermissionError):
        review.enroll_after_native_confirmation(
            "alice", case.agent_selection, confirmed_digest=digest, **case.app_selection
        )
    case.exchange.assert_not_called()


def test_native_enrollment_rechecks_the_agent_during_exchange(enrollment_review):
    case = enrollment_review
    review = case.enrollment_review
    digest = review.prepare("alice", case.agent_selection, **case.app_selection)

    def retire_during_exchange(selection, *, selection_is_current, cancelled):
        assert selection_is_current(selection)
        assert not cancelled()
        case.definitions.save(replace(case.definition, name="Changed"), actor_user_id="alice")
        selection_is_current(selection)
        pytest.fail("a stale agent definition was allowed to continue")

    case.exchange.side_effect = retire_during_exchange
    with pytest.raises(PermissionError, match="current active repository agent"):
        review.enroll_after_native_confirmation(
            "alice", case.agent_selection, confirmed_digest=digest, **case.app_selection
        )


@pytest.mark.parametrize("retired", ["workspace", "definition", "source", "reference", "visit"])
def test_owner_review_rechecks_current_authority_before_consent_replacement(
    desktop_review, monkeypatch, retired
):
    case = desktop_review
    target = case.request["target"]
    digest = case.review.prepare("alice", target)
    from rex.proactivity import unattended

    atomic_write_text = unattended.atomic_write_text

    def write(path, text, *, before_replace):
        if retired == "workspace":
            case.read_workspaces.return_value = frozenset()
        elif retired == "definition":
            case.definitions.save(replace(case.definition, name="Changed"), actor_user_id="alice")
        elif retired == "source":
            case.source.grants.clear()
        elif retired == "reference":
            case.source.registry["github.repo-42"]["ref"] = _OTHER_REF
            case.source.save_registry()
        else:
            case.visit_is_current.side_effect = None
            case.visit_is_current.return_value = False
        return atomic_write_text(path, text, before_replace=before_replace)

    monkeypatch.setattr(unattended, "atomic_write_text", write)
    with pytest.raises(PermissionError):
        case.review.confirm("alice", target, confirmed_digest=digest)
    assert case.authority.repository_agent_approval("alice") is None
    assert case.store.load("alice").revision == 0
    case.source.vault_for.assert_not_called()
    case.source.tls.assert_not_called()


@pytest.mark.parametrize("phase", ["before", "tls", "body"])
@pytest.mark.parametrize("retired", ["workspace", "agent", "definition", "revoke", "registration"])
def test_observation_requires_live_workspace_and_exact_saved_review(
    repository_consent, phase, retired
):
    case = repository_consent
    authority, request, source = case.authority, case.request, case.source
    approval = authority.set_repository_agent_consent(
        **request,
        confirmed_digest=case.digest,
        require_current_review=lambda: None,
    )
    workspace = Mock(return_value=frozenset({case.definition.workspace_scope}))
    current = Mock(return_value=True)

    def retire():
        if retired == "workspace":
            workspace.return_value = frozenset()
        elif retired == "agent":
            case.definitions.save(
                replace(case.definition, lifecycle_status=AgentLifecycle.PAUSED),
                actor_user_id="alice",
            )
        elif retired == "definition":
            case.definitions.save(
                replace(case.definition, instructions="Different"), actor_user_id="alice"
            )
        elif retired == "revoke":
            authority.revoke(
                owner_user_id="alice", actor_user_id="alice", grant_id=approval.grant.grant_id
            )
        else:
            current.return_value = False

    def read(owner):
        return read_approved_repository_archive(
            owner,
            approval,
            authority=authority,
            definitions=case.definitions,
            workspace_is_current=lambda: case.definition.workspace_scope in workspace(owner),
            registration_is_current=current,
            read_github_authority=source.read_authority,
            cancelled=source.cancelled,
        )

    assert read("bob") is None
    workspace.assert_not_called()
    source.vault_for.assert_not_called()
    if phase == "before":
        retire()
    elif phase == "tls":
        source.connection.connect.side_effect = retire
    else:
        original = source.stream.read1.side_effect

        def finish_read(size):
            result = original(size)
            if not result:
                retire()
            return result

        source.stream.read1.side_effect = finish_read

    assert read("alice") is None
    assert source.connection.request.call_count == (1 if phase == "body" else 0)


@pytest.mark.parametrize("unsupported_policy", [False, True])
def test_current_canonical_consent_reaches_the_metadata_adapter(
    repository_consent, unsupported_policy
):
    case = repository_consent
    if unsupported_policy:
        definition = replace(case.definition, escalation_policy={"custom": True})
        case.definitions.save(definition, actor_user_id="alice")
        target = case.request["target"]
        case.request["target"] = replace(
            target, agent=replace(target.agent, definition_digest=definition_revision(definition))
        )
        case.digest = case.authority.review_repository_agent_consent(**case.request)
    approval = case.authority.set_repository_agent_consent(
        **case.request,
        confirmed_digest=case.digest,
        require_current_review=lambda: None,
    )
    result = read_approved_repository_archive(
        "alice",
        approval,
        authority=case.authority,
        definitions=case.definitions,
        workspace_is_current=lambda: True,
        read_github_authority=case.source.read_authority,
        registration_is_current=lambda: True,
        cancelled=lambda: False,
    )
    if unsupported_policy:
        assert result is None
        case.source.vault_for.assert_not_called()
        case.source.connection.request.assert_not_called()
    else:
        assert result is not None and result.archived is False


@pytest.mark.parametrize("phase", ["first_approval", "workspace", "final_approval"])
@pytest.mark.parametrize("retirement", ["cancelled", "unregistered"])
def test_retired_repository_poll_stops_before_the_next_private_read(
    repository_consent, monkeypatch, phase, retirement
):
    case = repository_consent
    approval = case.authority.set_repository_agent_consent(
        **case.request, confirmed_digest=case.digest, require_current_review=lambda: None
    )
    registered = Mock(return_value=True)
    original_approval = case.authority.repository_agent_approval
    definition = Mock(wraps=case.definitions.get)
    monkeypatch.setattr(case.definitions, "get", definition)

    def retire():
        if retirement == "cancelled":
            case.source.cancelled.return_value = True
        else:
            registered.return_value = False

    def read_approval(owner):
        result = original_approval(owner)
        if (phase == "first_approval" and approvals.call_count == 1) or (
            phase == "final_approval" and approvals.call_count == 2
        ):
            retire()
        return result

    def read_workspace(_):
        if phase == "workspace":
            retire()
        return frozenset({case.definition.workspace_scope})

    approvals = Mock(side_effect=read_approval)
    workspace = Mock(side_effect=read_workspace)
    monkeypatch.setattr(case.authority, "repository_agent_approval", approvals)

    assert (
        read_approved_repository_archive(
            "alice",
            approval,
            authority=case.authority,
            definitions=case.definitions,
            workspace_is_current=lambda: case.definition.workspace_scope in workspace("alice"),
            read_github_authority=case.source.read_authority,
            registration_is_current=registered,
            cancelled=case.source.cancelled,
        )
        is None
    )
    assert workspace.call_count == (0 if phase == "first_approval" else 1)
    assert approvals.call_count == (2 if phase == "final_approval" else 1)
    definition.assert_not_called()
    case.source.vault_for.assert_not_called()
    case.source.tls.assert_not_called()
