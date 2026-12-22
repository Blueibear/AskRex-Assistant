"""Synthetic fixtures for private webhook authentication and journal replay."""

import hashlib
import hmac
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import Mock
from uuid import UUID

import pytest

from rex.agents.run import AgentOccurrenceClaimed, AgentRunStore
from rex.credential_vault import (
    InMemoryCredentialVault,
    VaultUnavailableError,
    generate_credential_ref,
)
from rex.credentials import CredentialManager
from rex.proactivity.unattended import AgentConsentTarget, UnattendedAuthority, UnattendedGrantStore
from rex.proactivity.webhook_source import (
    WEBHOOK_INTEGRATION,
    WEBHOOK_PATH,
    WebhookEnvelope,
    WebhookEnvelopeError,
    WebhookSender,
    WebhookSenderConsent,
)
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import ResponseMode
from tests.test_agent_run import OTHER, OWNER, _context, _definition

NOW = datetime(2026, 12, 6, 6, 57, tzinfo=UTC)
BODY = b'{"event":"ready"}'
EVENT = str(UUID(int=4))
KEY = hashlib.sha256(b"synthetic private webhook fixture").digest()


def _sender() -> WebhookSender:
    return WebhookSender(
        OWNER, str(UUID(int=1)), str(UUID(int=2)), str(UUID(int=3)), generate_credential_ref()
    )


def _request(sender, *, when=NOW, signing_key=KEY, event_id=EVENT):
    timestamp = str(int(when.timestamp()))
    transcript = (
        f"askrex-agent-event/v1\nPOST\n{WEBHOOK_PATH}\n{sender.recipient_id}\n"
        f"{sender.sender_id}\n{sender.key_id}\n{event_id}\n{timestamp}\n"
        f"{hashlib.sha256(BODY).hexdigest()}\n"
    ).encode("ascii")
    return {
        "method": "POST",
        "path": WEBHOOK_PATH,
        "content_type": "application/json",
        "headers": (
            ("X-Rex-Sender", sender.sender_id),
            ("X-Rex-Key", sender.key_id),
            ("X-Rex-Event", event_id),
            ("X-Rex-Time", timestamp),
            ("X-Rex-Signature", hmac.digest(signing_key, transcript, "sha256").hex()),
        ),
        "body": BODY,
    }


def _credentials(sender, *, owner=OWNER, secret=KEY):
    vault = InMemoryCredentialVault(scope="user", user_id=owner)
    context = {
        "integration": WEBHOOK_INTEGRATION,
        "account": sender.sender_id,
        "slot": sender.key_id,
    }
    vault.set_secret(sender.credential_ref, secret.hex(), **context)
    manager = CredentialManager(
        scope="user",
        user_id=owner,
        vault=vault,
        vault_refs={sender.credential_name: {"ref": sender.credential_ref, **context}},
    )

    def get(requested_owner):
        assert requested_owner == owner
        return manager

    return get


def _authenticate(request, sender, **kwargs):
    options = {
        "clock": lambda: NOW,
        "current_sender": lambda: sender,
        "credentials_for_owner": _credentials(sender, owner=sender.owner_user_id),
        **kwargs,
    }
    return WebhookEnvelope.parse(**request).authenticate(sender, **options)


@pytest.fixture
def sender_consent(tmp_path, monkeypatch):
    sender = _sender()
    target = AgentConsentTarget("agent-test", "private-workspace", "a" * 64)
    clock = Mock(return_value=NOW)
    store = UnattendedGrantStore(tmp_path / "grants")
    authority = UnattendedAuthority(store, clock=clock)
    vault = InMemoryCredentialVault(scope="user", user_id=OWNER)
    context = {
        "integration": WEBHOOK_INTEGRATION,
        "account": sender.sender_id,
        "slot": sender.key_id,
    }
    vault.set_secret(sender.credential_ref, KEY.hex(), **context)
    refs = {sender.credential_name: {"ref": sender.credential_ref, **context}}
    vault_factory = Mock(return_value=vault)
    monkeypatch.setattr("rex.credential_vault.get_credential_vault", vault_factory)
    monkeypatch.setattr("rex.proactivity.webhook_source.get_credential_vault", vault_factory)
    monkeypatch.setattr(
        "rex.config_manager.load_config", lambda: {"credential_refs": {"users": {OWNER: refs}}}
    )
    return sender, target, clock, store, authority, vault, context, refs, vault_factory


def test_webhook_owner_confirm_is_exact_single_use_and_expiring(sender_consent):
    sender, target, clock, store, authority, _, _, _, vault_factory = sender_consent
    service = WebhookSenderConsent(authority)
    require_current = Mock()
    with pytest.raises(PermissionError, match="owner authorization"):
        service.review(sender, target, actor_user_id=OTHER, require_current=require_current)
    require_current.assert_not_called()
    vault_factory.assert_not_called()
    review = service.review(sender, target, actor_user_id=OWNER, require_current=require_current)
    assert store.load(OWNER).grants == ()

    vault_factory.reset_mock()
    with pytest.raises(PermissionError, match="current private webhook review"):
        service.confirm(
            sender,
            replace(target, definition_digest="b" * 64),
            review,
            actor_user_id=OWNER,
            require_confirmed_review=require_current,
        )
    vault_factory.assert_not_called()
    clock.return_value = review.expires_at
    with pytest.raises(PermissionError, match="current private webhook review"):
        service.confirm(
            sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
        )
    assert store.load(OWNER).grants == ()

    review = service.review(sender, target, actor_user_id=OWNER, require_current=require_current)
    grant = service.confirm(
        sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
    )
    vault_factory.assert_called_with(scope="user", user_id=OWNER)
    assert grant.expires_at == clock.return_value + timedelta(hours=1)
    assert authority.admit_webhook_agent(OWNER, sender.consent_binding(target)) is not None
    with pytest.raises(PermissionError):
        service.confirm(
            sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
        )
    clock.return_value = grant.expires_at
    assert authority.admit_webhook_agent(OWNER, sender.consent_binding(target)) is None


def test_webhook_confirmation_rechecks_the_key_at_publication(sender_consent, monkeypatch):
    sender, target, _, store, authority, _, _, refs, _ = sender_consent
    service = WebhookSenderConsent(authority)
    require_current = Mock()
    review = service.review(sender, target, actor_user_id=OWNER, require_current=require_current)
    original = store.save

    def replace_registry_at_save(*args, **kwargs):
        refs[sender.credential_name]["ref"] = generate_credential_ref()
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "save", replace_registry_at_save)
    with pytest.raises(PermissionError, match="signing key unavailable"):
        service.confirm(
            sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
        )
    assert store.load(OWNER).grants == ()


def test_webhook_requires_saved_registration_for_recheck_and_fresh_review(
    sender_consent, monkeypatch
):
    sender, target, _, store, authority, _, _, _, _ = sender_consent
    service = WebhookSenderConsent(authority)
    binding = sender.consent_binding(target)
    require_current = Mock()

    def enroll():
        review = service.review(
            sender, target, actor_user_id=OWNER, require_current=require_current
        )
        return service.confirm(
            sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
        )

    first = enroll()
    ticket = authority.admit_webhook_agent(OWNER, binding)
    assert ticket is not None
    # Simulate an older or restored grant that retains the digest and state revision.
    legacy_grants = (replace(first, webhook_registration=None),)
    state = store.load(OWNER)
    with monkeypatch.context() as patch:
        patch.setattr(store, "load", Mock(return_value=replace(state, grants=legacy_grants)))
        assert not authority.recheck(ticket).allowed
    store.mutate(OWNER, lambda current: replace(current, grants=legacy_grants))
    assert authority.admit_webhook_agent(OWNER, binding) is None

    second = enroll()
    assert second.grant_id != first.grant_id
    assert store.load(OWNER).grants == (second,)
    assert authority.admit_webhook_agent(OWNER, binding) is not None


def test_webhook_retirement_closes_admission_before_key_removal_and_can_retry(
    sender_consent, monkeypatch
):
    sender, target, _, store, authority, vault, context, refs, vault_factory = sender_consent
    service = WebhookSenderConsent(authority)
    require_current = Mock()
    review = service.review(sender, target, actor_user_id=OWNER, require_current=require_current)
    grant = service.confirm(
        sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
    )

    def retire(binding=sender, actor=OWNER):
        service.retire(
            binding,
            target,
            actor_user_id=actor,
            grant_id=grant.grant_id,
            require_current=require_current,
        )

    replacement_ref = generate_credential_ref()
    vault.set_secret(replacement_ref, KEY.hex(), **context)
    refs[sender.credential_name]["ref"] = replacement_ref
    vault_factory.reset_mock()
    with pytest.raises(PermissionError):
        retire(actor=OTHER)
    with pytest.raises(PermissionError, match="exact private webhook grant"):
        retire(binding=replace(sender, credential_ref=replacement_ref))
    vault_factory.assert_not_called()

    delete = vault.delete_secret

    def failed_vault_write(*_args, **_kwargs):
        assert authority.admit_webhook_agent(OWNER, sender.consent_binding(target)) is None
        raise VaultUnavailableError("synthetic vault failure")

    monkeypatch.setattr(vault, "delete_secret", failed_vault_write)
    with pytest.raises(VaultUnavailableError):
        retire()
    assert store.load(OWNER).grants[0].revoked_at == NOW
    assert vault.has_secret(sender.credential_ref, **context)

    monkeypatch.setattr(vault, "delete_secret", delete)
    retire()
    assert store.load(OWNER).grants == ()
    assert not vault.has_secret(sender.credential_ref, **context)
    assert vault.has_secret(replacement_ref, **context)


def test_webhook_retirement_rechecks_the_visit_before_key_readback(sender_consent, monkeypatch):
    sender, target, _, store, authority, vault, _, _, _ = sender_consent
    service = WebhookSenderConsent(authority)
    require_current = Mock()
    review = service.review(sender, target, actor_user_id=OWNER, require_current=require_current)
    grant = service.confirm(
        sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
    )
    delete = vault.delete_secret
    readback = Mock(wraps=vault.has_secret)

    def delete_during_retirement(*args, **kwargs):
        delete(*args, **kwargs)
        require_current.side_effect = PermissionError("visit ended")

    def retire():
        service.retire(
            sender,
            target,
            actor_user_id=OWNER,
            grant_id=grant.grant_id,
            require_current=require_current,
        )

    monkeypatch.setattr(vault, "delete_secret", delete_during_retirement)
    monkeypatch.setattr(vault, "has_secret", readback)
    with pytest.raises(PermissionError, match="visit ended"):
        retire()
    readback.assert_not_called()
    assert store.load(OWNER).grants[0].revoked_at == NOW
    assert authority.admit_webhook_agent(OWNER, sender.consent_binding(target)) is None

    require_current.side_effect = None
    monkeypatch.setattr(vault, "delete_secret", delete)
    retire()
    readback.assert_called_once()
    assert store.load(OWNER).grants == ()


def test_webhook_private_registration_supports_restart_cleanup(sender_consent, tmp_path):
    sender, target, clock, store, authority, vault, context, _, _ = sender_consent
    service = WebhookSenderConsent(authority)
    require_current = Mock()
    review = service.review(sender, target, actor_user_id=OWNER, require_current=require_current)
    grant = service.confirm(
        sender, target, review, actor_user_id=OWNER, require_confirmed_review=require_current
    )

    reopened = UnattendedAuthority(UnattendedGrantStore(tmp_path / "grants"), clock=clock)
    reopened.set_paused(owner_user_id=OWNER, actor_user_id=OWNER, paused=True)
    clock.return_value = grant.expires_at
    assert reopened.admit_webhook_agent(OWNER, sender.consent_binding(target)) is None
    projected = str(reopened.list_grants(OWNER, actor_user_id=OWNER))
    for value in (sender.sender_id, sender.recipient_id, sender.key_id, sender.credential_ref):
        assert value not in projected
        assert value not in repr(store.load(OWNER))

    with pytest.raises(PermissionError, match="owner authorization"):
        reopened.read_webhook_agent_registration(
            owner_user_id=OWNER, actor_user_id=OTHER, require_current=require_current
        )
    visit_retired = Mock(side_effect=(None, PermissionError("visit ended")))
    with pytest.raises(PermissionError, match="visit ended"):
        reopened.read_webhook_agent_registration(
            owner_user_id=OWNER, actor_user_id=OWNER, require_current=visit_retired
        )

    saved = reopened.read_webhook_agent_registration(
        owner_user_id=OWNER, actor_user_id=OWNER, require_current=require_current
    )
    assert saved is not None
    grant_id, registration = saved
    assert (grant_id, registration.sender, registration.target) == (grant.grant_id, sender, target)

    path = tmp_path / "grants" / OWNER / "unattended_grants.json"
    original = path.read_text(encoding="utf-8")
    payload = json.loads(original)
    assert KEY.hex() not in original
    payload["grants"][0]["webhook_registration"][0][3] = generate_credential_ref()
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="registration binding"):
        reopened.read_webhook_agent_registration(
            owner_user_id=OWNER, actor_user_id=OWNER, require_current=require_current
        )

    path.write_text(original, encoding="utf-8")
    WebhookSenderConsent(reopened).retire(
        registration.sender,
        registration.target,
        actor_user_id=OWNER,
        grant_id=grant_id,
        require_current=require_current,
    )
    assert not vault.has_secret(sender.credential_ref, **context)
    assert store.load(OWNER).grants == ()


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"method": "GET"}, 400),
        ({"path": WEBHOOK_PATH + "?early=1"}, 400),
        ({"content_type": "text/plain"}, 400),
        ({"body": b'{"event": "ready"}'}, 400),
        ({"body": b'{"event":"ready","owner":"private"}'}, 400),
        ({"body": b"x" * 257}, 413),
    ],
)
def test_webhook_rejects_wrong_shape(change, status):
    with pytest.raises(WebhookEnvelopeError) as error:
        WebhookEnvelope.parse(**(_request(_sender()) | change))
    assert error.value.status == status


@pytest.mark.parametrize("header", [("x-rex-sender", EVENT), ("X-Rex-Unexpected", EVENT)])
def test_webhook_rejects_duplicate_or_unknown_header(header):
    request = _request(_sender())
    request["headers"] = (*request["headers"][:-1], header)
    with pytest.raises(WebhookEnvelopeError) as error:
        WebhookEnvelope.parse(**request)
    assert error.value.status == 400


@pytest.mark.parametrize(("offset", "allowed"), [(-61, False), (-60, True), (5, True), (6, False)])
def test_webhook_checks_both_freshness_boundaries(offset, allowed):
    sender = _sender()
    occurred_at = NOW + timedelta(seconds=offset)
    request = _request(sender, when=occurred_at)
    if allowed:
        assert _authenticate(request, sender).due_at == occurred_at
    else:
        credentials = Mock()
        with pytest.raises(WebhookEnvelopeError) as error:
            _authenticate(request, sender, credentials_for_owner=credentials)
        assert error.value.status == 403
        credentials.assert_not_called()


def test_webhook_rejects_wrong_destination_sender_key_and_vault_reference():
    sender = _sender()
    request = _request(sender)
    for binding in (
        replace(sender, recipient_id=str(UUID(int=8))),
        replace(sender, sender_id=str(UUID(int=8))),
        replace(sender, key_id=str(UUID(int=8))),
        replace(sender, credential_ref=generate_credential_ref()),
    ):
        with pytest.raises(WebhookEnvelopeError) as error:
            _authenticate(request, binding, credentials_for_owner=_credentials(sender))
        assert error.value.status == 403
    with pytest.raises(WebhookEnvelopeError) as error:
        _authenticate(_request(sender, signing_key=b"wrong key"), sender)
    assert error.value.status == 403


def test_webhook_rechecks_owner_authority_and_clock_after_vault_access():
    sender = _sender()
    for replacement in (None, replace(sender, owner_user_id=OTHER)):
        with pytest.raises(WebhookEnvelopeError) as error:
            _authenticate(
                _request(sender),
                sender,
                current_sender=Mock(side_effect=[sender, sender, replacement]),
            )
        assert error.value.status == 403
    with pytest.raises(WebhookEnvelopeError) as error:
        _authenticate(
            _request(sender), sender, clock=Mock(side_effect=[NOW, NOW + timedelta(seconds=61)])
        )
    assert error.value.status == 403


def test_webhook_rejects_key_reference_replaced_during_vault_read(sender_consent, monkeypatch):
    sender, target, _, store, authority, vault, _, refs, _ = sender_consent
    service = WebhookSenderConsent(authority)
    require_current = Mock()
    original_get = vault.get_secret
    replacement_ref = generate_credential_ref()

    def get_then_rotate(*args, **kwargs):
        secret = original_get(*args, **kwargs)
        refs[sender.credential_name]["ref"] = replacement_ref
        return secret

    monkeypatch.setattr(vault, "get_secret", get_then_rotate)

    def owner_credentials(owner):
        return CredentialManager(scope="user", user_id=owner)

    with pytest.raises(WebhookEnvelopeError) as error:
        _authenticate(_request(sender), sender, credentials_for_owner=owner_credentials)
    assert error.value.status == 403
    refs[sender.credential_name]["ref"] = sender.credential_ref
    with pytest.raises(PermissionError, match="signing key unavailable"):
        service.review(sender, target, actor_user_id=OWNER, require_current=require_current)
    assert store.load(OWNER).grants == ()


def test_webhook_claim_is_owner_scoped_and_survives_key_rotation_and_restart(tmp_path):
    sender = _sender()
    occurrence = _authenticate(_request(sender), sender)
    definition = _definition()
    journal = AgentRunStore(root=tmp_path)
    with pytest.raises(PermissionError, match="current admission"):
        journal.start(
            definition,
            replace(_context(), response_mode=ResponseMode.AUTOMATION),
            workspace_scope=definition.workspace_scope,
            monitor_occurrence=occurrence,
        )
    journal.start(
        definition,
        replace(_context(), response_mode=ResponseMode.AUTOMATION),
        workspace_scope=definition.workspace_scope,
        monitor_occurrence=occurrence,
        check_admission=lambda: None,
    )
    journal.close()
    reopened = AgentRunStore(root=tmp_path)
    rotated = replace(sender, key_id=str(UUID(int=5)), credential_ref=generate_credential_ref())
    other_key = hashlib.sha256(b"synthetic rotated webhook key").digest()
    changed_time = NOW + timedelta(seconds=1)
    retry = _authenticate(
        _request(rotated, when=changed_time, signing_key=other_key),
        rotated,
        credentials_for_owner=_credentials(rotated, secret=other_key),
    )
    assert retry.trigger_id == occurrence.trigger_id
    assert reopened.webhook_occurrence_time(retry, actor_user_id=OWNER) == NOW
    assert retry.due_at != NOW
    assert reopened.webhook_occurrence_time(retry, actor_user_id=OTHER) is None
    other_sender = replace(sender, owner_user_id=OTHER)
    assert _authenticate(_request(other_sender), other_sender).trigger_id != occurrence.trigger_id
    new_workspace = replace(definition, workspace_scope="other-workspace")
    with pytest.raises(AgentOccurrenceClaimed):
        reopened.start(
            new_workspace,
            replace(_context(), response_mode=ResponseMode.AUTOMATION),
            workspace_scope=new_workspace.workspace_scope,
            monitor_occurrence=retry,
            check_admission=lambda: None,
        )
    reopened.close()


def test_webhook_journal_allows_one_concurrent_claim(tmp_path):
    sender = _sender()
    occurrence = _authenticate(_request(sender), sender)
    definition = _definition()
    journal = AgentRunStore(root=tmp_path)
    together = Barrier(2)

    def claim():
        context = replace(_context(), response_mode=ResponseMode.AUTOMATION)
        together.wait(timeout=5)
        try:
            journal.start(
                definition,
                context,
                workspace_scope=definition.workspace_scope,
                monitor_occurrence=occurrence,
                check_admission=lambda: None,
            )
        except AgentOccurrenceClaimed:
            return False
        return True

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(claim) for _ in range(2)]
            assert sorted(result.result(timeout=10) for result in results) == [False, True]
    finally:
        journal.close()


@pytest.mark.parametrize("interrupt", ["cancel", "unavailable"])
def test_webhook_claim_can_retry_after_transaction_rolls_back(tmp_path, interrupt):
    sender = _sender()
    occurrence = _authenticate(_request(sender), sender)
    definition = _definition()
    first_turn = replace(_context(), response_mode=ResponseMode.AUTOMATION)
    failure = interrupt

    class Journal(AgentRunStore):
        @contextmanager
        def _connect(self, owner, **kwargs):
            with super()._connect(owner, **kwargs) as connection:

                def admit(action, table, *_args):
                    if action != sqlite3.SQLITE_INSERT or table != "agent_runs":
                        return sqlite3.SQLITE_OK
                    if failure == "cancel":
                        first_turn.cancellation.cancel("synthetic_cancel")
                    elif failure == "unavailable":
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                connection.set_authorizer(admit)
                yield connection

    journal = Journal(root=tmp_path)
    options = {
        "workspace_scope": definition.workspace_scope,
        "monitor_occurrence": occurrence,
        "check_admission": lambda: None,
    }
    with pytest.raises((TurnCancelledError, sqlite3.DatabaseError)):
        journal.start(definition, first_turn, **options)
    assert journal.webhook_occurrence_time(occurrence, actor_user_id=OWNER) is None
    failure = None
    journal.start(definition, replace(_context(), response_mode=ResponseMode.AUTOMATION), **options)
    assert journal.webhook_occurrence_time(occurrence, actor_user_id=OWNER) == NOW
    journal.close()
