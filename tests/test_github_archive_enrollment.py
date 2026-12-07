"""Fixture checks for archive token scope and the owner vault transaction."""

from __future__ import annotations

import json
import ssl
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rex import github_observation
from rex.credential_vault import InMemoryCredentialVault, VaultUnavailableError
from rex.credentials import CredentialManager
from rex.github_archive_enrollment import (
    RepositoryArchiveAppSelection,
    RepositoryArchiveEnrollment,
    enroll_repository_archive_app,
    issue_repository_archive_grant,
)
from rex.github_observation import RepositoryArchiveTarget
from rex.github_policy import GitHubAuthority, GitHubOperation, GitHubRequest, RepositoryPolicy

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
