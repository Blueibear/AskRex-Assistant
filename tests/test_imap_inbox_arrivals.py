"""Offline checks for the IMAP mailbox arrival boundary."""

import hashlib
import json
import os
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from rex.credential_vault import InMemoryCredentialVault, generate_credential_ref
from rex.credentials import CredentialManager
from rex.email_accounts import EmailAccountResolver, EmailIdentityError
from rex.email_backends.imap_smtp import ImapInboxPosition, ImapSmtpEmailBackend
from rex.email_service import INBOX_ARRIVAL_WINDOW, EmailService
from tests.helpers.fake_imap import FakeIMAP4SSL


class Mailbox(FakeIMAP4SSL):
    def __init__(self, next_uid=b"13", validity=b"2", search=b"12 10", *, non_sticky=False):
        super().__init__(uid_validity=validity)
        self.next_uid = next_uid
        self.search = search
        self.non_sticky = non_sticky
        self.readonly = False
        self.uid_calls = []

    def response(self, code):
        if code == "UIDNEXT":
            return code, [self.next_uid]
        if code == "UIDNOTSTICKY" and self.non_sticky:
            return code, [b""]
        return super().response(code)

    def select(self, mailbox="INBOX", readonly=False):
        self.readonly = readonly
        return super().select(mailbox, readonly)

    def uid(self, *args):
        self.uid_calls.append(args)
        return "OK", [self.search]


def backend(mailbox, username="test@example.test"):
    return ImapSmtpEmailBackend(
        imap_host="Imap.Example.test",
        smtp_host="smtp.example.test",
        username=username,
        password="synthetic",
        imap_client_factory=lambda: mailbox,
    )


def mailbox_key(*ids):
    return hashlib.sha256(
        json.dumps(["imap.example.test", 993, "test@example.test", "INBOX", *ids]).encode("ascii")
    ).hexdigest()


def test_baseline_then_search_only_new_mailbox_uids():
    first = Mailbox(next_uid=b"10")
    initial = backend(first).poll_inbox_arrivals(after=None, authorized=lambda: True)
    assert initial is not None
    assert initial.position == ImapInboxPosition(mailbox_key(2), 10)
    assert initial.notice_keys == ()
    assert initial.caught_up
    assert first.readonly and first.uid_calls == [] and first.logout_calls == 1

    second = Mailbox()
    result = backend(second).poll_inbox_arrivals(after=initial.position, authorized=lambda: True)
    assert result is not None
    assert result.position == ImapInboxPosition(mailbox_key(2), 13)
    assert result.caught_up
    assert result.notice_keys == (mailbox_key(2, 10), mailbox_key(2, 12))
    assert second.uid_calls == [("SEARCH", None, "UID", "10:12", "UNDELETED")]
    assert second.search_calls == second.fetch_calls == second.store_calls == []
    assert second.readonly and second.logout_calls == 1 and second.close_calls == 0


def test_sparse_range_is_bounded_and_success_without_messages_advances():
    mailbox = Mailbox(next_uid=b"400", search=b"")
    result = backend(mailbox).poll_inbox_arrivals(
        after=ImapInboxPosition(mailbox_key(2), 10), authorized=lambda: True
    )
    assert result is not None
    assert result.position.next_uid == 110
    assert result.notice_keys == ()
    assert not result.caught_up
    assert mailbox.uid_calls == [("SEARCH", None, "UID", "10:109", "UNDELETED")]


@pytest.mark.parametrize("search", [None, b"10 10", b"9", b"13", b"1:*", b"0", b" " * 1101])
def test_ambiguous_or_out_of_range_result_never_advances(search):
    mailbox = Mailbox(search=search)
    assert (
        backend(mailbox).poll_inbox_arrivals(
            after=ImapInboxPosition(mailbox_key(2), 10), authorized=lambda: True
        )
        is None
    )
    assert mailbox.logout_calls == 1


@pytest.mark.parametrize(
    "mailbox,username,cursor",
    [
        (Mailbox(validity=b"3"), "test@example.test", 10),
        (Mailbox(), "other@example.test", 10),
        (Mailbox(non_sticky=True), "test@example.test", 10),
        (Mailbox(next_uid=None), "test@example.test", 10),
        (Mailbox(next_uid=b"9"), "test@example.test", 10),
        (Mailbox(), "test@example.test", True),
    ],
)
def test_retired_or_unavailable_position_never_searches(mailbox, username, cursor):
    assert (
        backend(mailbox, username).poll_inbox_arrivals(
            after=ImapInboxPosition(mailbox_key(2), cursor), authorized=lambda: True
        )
        is None
    )
    assert mailbox.uid_calls == []


@pytest.mark.parametrize(
    "retired_after",
    ["before_connection", "before_login", "before_select", "before_search", "after_search"],
)
def test_consent_loss_withholds_metadata(retired_after):
    mailbox = Mailbox()
    adapter = backend(mailbox)
    connecting = False

    def connect():
        nonlocal connecting
        connecting = True
        return mailbox

    adapter._imap_factory = connect

    def authorized():
        return not {
            "before_connection": True,
            "before_login": connecting,
            "before_select": bool(mailbox.login_calls),
            "before_search": bool(mailbox.select_calls),
            "after_search": bool(mailbox.uid_calls),
        }[retired_after]

    result = adapter.poll_inbox_arrivals(
        after=ImapInboxPosition(mailbox_key(2), 10), authorized=authorized
    )
    assert result is None
    assert bool(mailbox.uid_calls) is (retired_after == "after_search")
    assert bool(mailbox.select_calls) is (retired_after in {"before_search", "after_search"})
    assert bool(mailbox.login_calls) is (retired_after not in {"before_connection", "before_login"})


@pytest.fixture
def owner_mailbox(monkeypatch):
    logical_name = "email:primary"
    context = {"integration": "email", "account": "primary", "slot": "password"}
    reference = generate_credential_ref()
    vault = InMemoryCredentialVault(scope="user", user_id="alice")
    vault.set_secret(reference, "synthetic", **context)
    account = {
        "id": "primary",
        "address": "owner@example.test",
        "credential_ref": logical_name,
        "imap": {"host": "imap.example.test"},
        "smtp": {"host": "smtp.example.test"},
    }
    assignment = {"account_id": "primary", "backend": "imap", "credentials_key": logical_name}
    settings = {
        "email": {"accounts": [account]},
        "users": {"alice": {"email_accounts": [assignment]}},
        "credential_refs": {"users": {"alice": {logical_name: {"ref": reference, **context}}}},
    }
    open_vault = Mock(return_value=vault)
    mailbox = Mailbox()
    connect = Mock(return_value=mailbox)
    bus = Mock()
    monkeypatch.setattr("rex.email_service.get_credential_manager", lambda: None)
    monkeypatch.setattr("rex.credential_vault.get_credential_vault", open_vault)
    monkeypatch.setattr("rex.config_manager.load_config", lambda: settings)
    monkeypatch.setattr("imaplib.IMAP4_SSL", connect)
    service = EmailService(event_bus=bus)
    monkeypatch.setattr(
        service, "_get_resolver", lambda: EmailAccountResolver.from_raw_config(deepcopy(settings))
    )
    return service, settings, account, mailbox, open_vault, connect, bus


def poll_owner(service, *, after=None, authorized=lambda _owner, _account: True, account_key=None):
    return service.poll_inbox_arrivals(
        user_id="alice",
        account_id="primary",
        after=after,
        authorized=authorized,
        expected_account_key=account_key,
    )


def test_service_observes_its_own_vault_and_never_publishes(owner_mailbox):
    service, _, _, mailbox, open_vault, _, bus = owner_mailbox
    authorize = Mock(side_effect=lambda owner, account: (owner, account) == ("alice", "primary"))
    mailbox.next_uid = b"10"
    initial = poll_owner(service, authorized=authorize)
    assert initial is not None
    open_vault.assert_called_once_with(scope="user", user_id="alice")
    mailbox.next_uid = b"13"
    result = poll_owner(service, after=initial.position, authorized=authorize)
    assert result is not None and len(result.notice_keys) == 2
    assert mailbox.login_calls == [("owner@example.test", "synthetic")] * 2
    bus.publish.assert_not_called()


def test_service_never_refreshes_the_previous_bound_on_a_partial_scan(owner_mailbox, monkeypatch):
    service, _, _, mailbox, _, _, _ = owner_mailbox
    start = datetime(2026, 12, 5, 12, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr("rex.email_service.datetime", clock)
    clock.now.return_value = start
    mailbox.next_uid = b"10"
    initial = poll_owner(service)
    assert initial is not None
    assert initial.position.observed_from == start
    assert initial.arrival_not_before is None

    clock.now.return_value = start + timedelta(minutes=9)
    mailbox.next_uid = b"300"
    partial = poll_owner(service, after=initial.position)
    assert partial is not None
    assert partial.notice_keys
    assert partial.arrival_not_before == start
    assert partial.position.observed_from == start
    assert partial.position.mailbox.next_uid == 110

    clock.now.return_value = start + INBOX_ARRIVAL_WINDOW
    mailbox.uid_calls.clear()
    reset = poll_owner(service, after=partial.position)
    assert reset is not None
    assert reset.notice_keys == ()
    assert reset.arrival_not_before is None
    assert reset.position.mailbox.next_uid == 300
    assert reset.position.observed_from == clock.now.return_value
    assert mailbox.uid_calls == []


def test_service_withholds_an_arrival_that_ages_out_during_the_read(owner_mailbox, monkeypatch):
    service, _, _, mailbox, _, _, _ = owner_mailbox
    start = datetime(2026, 12, 5, 12, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr("rex.email_service.datetime", clock)
    clock.now.return_value = start
    mailbox.next_uid = b"10"
    initial = poll_owner(service)
    assert initial is not None

    before_expiry = start + INBOX_ARRIVAL_WINDOW - timedelta(seconds=1)
    clock.now.side_effect = [before_expiry, start + INBOX_ARRIVAL_WINDOW]
    mailbox.next_uid = b"13"
    late = poll_owner(service, after=initial.position)
    assert late is not None
    assert late.notice_keys == ()
    assert late.arrival_not_before is None
    assert late.position.observed_from == before_expiry
    assert mailbox.uid_calls


def test_denied_malformed_and_foreign_requests_never_read_the_vault(owner_mailbox, monkeypatch):
    service, _, _, _, open_vault, connect, _ = owner_mailbox
    arguments = {"account_id": "primary", "after": None, "authorized": lambda *_: True}
    with pytest.raises(EmailIdentityError):
        service.poll_inbox_arrivals(user_id="../alice", **arguments)
    assert service.poll_inbox_arrivals(user_id="bob", **arguments) is None
    resolver = Mock(side_effect=AssertionError("Consent must precede resolution"))
    monkeypatch.setattr(service, "_get_resolver", resolver)
    assert poll_owner(service, authorized=lambda *_: False) is None
    assert poll_owner(service, authorized=lambda *_: 1) is None
    assert service.poll_inbox_arrivals(user_id="alice", **dict(arguments, account_id="")) is None
    resolver.assert_not_called()
    open_vault.assert_not_called()
    connect.assert_not_called()


def test_cursor_cannot_follow_owner_or_account_edits(owner_mailbox):
    service, settings, account, _, open_vault, connect, _ = owner_mailbox
    initial = poll_owner(service)
    assert initial is not None
    open_vault.reset_mock()
    connect.reset_mock()
    settings["users"]["bob"] = deepcopy(settings["users"]["alice"])
    assert (
        service.poll_inbox_arrivals(
            user_id="bob", account_id="primary", after=initial.position, authorized=lambda *_: True
        )
        is None
    )
    account["credential_ref"] = "email:replacement"
    assert poll_owner(service, after=initial.position) is None
    open_vault.assert_not_called()
    connect.assert_not_called()


def test_reviewed_mailbox_binding_precedes_the_initial_poll(owner_mailbox):
    service, _, account, mailbox, open_vault, connect, _ = owner_mailbox
    approved = service.inbox_arrival_account_key(user_id="alice", account_id="primary")
    assert approved is not None
    assert service.inbox_arrival_account_key(user_id="bob", account_id="primary") is None
    open_vault.assert_not_called()
    connect.assert_not_called()

    account["address"] = "replacement@example.test"
    assert poll_owner(service, account_key=approved) is None
    open_vault.assert_not_called()
    connect.assert_not_called()

    approved = service.inbox_arrival_account_key(user_id="alice", account_id="primary")
    initial = poll_owner(service, account_key=approved)
    assert initial is not None and initial.position.account_key == approved
    assert initial.notice_keys == ()
    assert mailbox.login_calls == [("replacement@example.test", "synthetic")]


@pytest.mark.parametrize("change", ["assignment", "reference"])
def test_review_withholds_mailbox_key_changed_during_reference_lookup(
    owner_mailbox, monkeypatch, change
):
    service, settings, _, _, open_vault, connect, _ = owner_mailbox
    lookup = CredentialManager.contextual_vault_reference
    reference = settings["credential_refs"]["users"]["alice"]["email:primary"]
    replacement = generate_credential_ref()

    def replace_after_lookup(manager, *args, **kwargs):
        result = lookup(manager, *args, **kwargs)
        if change == "assignment":
            settings["users"].clear()
        else:
            reference["ref"] = replacement
        return result

    monkeypatch.setattr(CredentialManager, "contextual_vault_reference", replace_after_lookup)
    assert service.inbox_arrival_account_key(user_id="alice", account_id="primary") is None
    open_vault.assert_not_called()
    connect.assert_not_called()


def test_arrival_credential_cannot_substitute_the_reviewed_mailbox_login(owner_mailbox):
    service, settings, _, mailbox, open_vault, connect, _ = owner_mailbox
    ref = settings["credential_refs"]["users"]["alice"]["email:primary"]["ref"]
    context = {"integration": "email", "account": "primary", "slot": "password"}
    vault = open_vault.return_value
    vault.set_secret(ref, "another-owner@example.test:synthetic", **context)
    assert poll_owner(service) is None
    connect.assert_not_called()

    vault.set_secret(ref, "owner@example.test:synthetic", **context)
    assert poll_owner(service) is not None
    assert mailbox.login_calls == [("owner@example.test", "synthetic")]


def test_replacing_the_vault_reference_retires_review_and_inflight_observation(owner_mailbox):
    service, settings, _, mailbox, open_vault, connect, _ = owner_mailbox
    reference = settings["credential_refs"]["users"]["alice"]["email:primary"]
    original = reference["ref"]
    replacement = generate_credential_ref()
    open_vault.return_value.set_secret(
        replacement, "rotated-synthetic", integration="email", account="primary", slot="password"
    )
    approved = service.inbox_arrival_account_key(user_id="alice", account_id="primary")
    assert approved is not None
    reference["ref"] = replacement
    assert poll_owner(service, account_key=approved) is None
    open_vault.assert_not_called()
    connect.assert_not_called()

    reference["ref"] = original
    mailbox.next_uid = b"10"
    initial = poll_owner(service)
    assert initial is not None
    mailbox.next_uid = b"13"
    search = mailbox.uid

    def replace_reference(*args):
        reference["ref"] = replacement
        return search(*args)

    mailbox.uid = replace_reference
    assert poll_owner(service, after=initial.position) is None
    assert mailbox.uid_calls == [("SEARCH", None, "UID", "10:12", "UNDELETED")]


def test_context_mismatch_does_not_downgrade_to_other_credentials(owner_mailbox, monkeypatch):
    service, settings, _, _, open_vault, connect, _ = owner_mailbox
    monkeypatch.setenv("REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK", "1")
    monkeypatch.setenv("email:primary", "legacy-synthetic")
    reference = settings["credential_refs"]["users"]["alice"]["email:primary"]
    reference["slot"] = "token"
    assert poll_owner(service) is None
    reference["slot"] = "password"
    settings["credential_refs"]["household"] = {"email:primary": reference}
    settings["credential_refs"]["users"].clear()
    assert poll_owner(service) is None
    open_vault.assert_not_called()
    connect.assert_not_called()


def test_account_replacement_during_vault_access_prevents_connection(owner_mailbox):
    service, settings, _, _, open_vault, connect, _ = owner_mailbox
    vault = open_vault.return_value

    def replaced(**_):
        settings["users"].clear()
        return vault

    open_vault.side_effect = replaced
    assert poll_owner(service) is None
    connect.assert_not_called()


def test_consent_revoked_by_search_withholds_an_otherwise_valid_poll(owner_mailbox):
    service, _, _, mailbox, _, _, bus = owner_mailbox
    mailbox.next_uid = b"10"
    initial = poll_owner(service)
    assert initial is not None
    mailbox.next_uid = b"13"
    search = mailbox.uid
    revoked = False

    def retire(*args):
        nonlocal revoked
        revoked = True
        return search(*args)

    mailbox.uid = retire
    assert poll_owner(service, after=initial.position, authorized=lambda *_: not revoked) is None
    assert mailbox.uid_calls == [("SEARCH", None, "UID", "10:12", "UNDELETED")]
    bus.publish.assert_not_called()


def test_live_runtime_config_replacement_retires_mailbox_access(
    owner_mailbox, monkeypatch, tmp_path
):
    _, settings, _, mailbox, open_vault, connect, bus = owner_mailbox
    config = tmp_path / "runtime" / "accounts.json"
    config.parent.mkdir()
    config.write_text(json.dumps(settings), encoding="ascii")
    monkeypatch.setenv("ASKREX_CONFIG_PATH", str(config))
    monkeypatch.setattr(
        "rex.config_manager.load_config", lambda: json.loads(config.read_text(encoding="ascii"))
    )
    service = EmailService(event_bus=bus)
    mailbox.next_uid = b"10"
    initial = poll_owner(service)
    assert initial is not None

    search = mailbox.uid
    stat = config.stat()
    replacement = config.with_suffix(".tmp")
    settings["users"]["bruce"] = settings["users"].pop("alice")
    replacement.write_text(json.dumps(settings), encoding="ascii")
    assert replacement.stat().st_size == stat.st_size
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    def reassign(*args):
        replacement.replace(config)
        return search(*args)

    mailbox.uid = reassign
    mailbox.next_uid = b"13"
    assert poll_owner(service, after=initial.position) is None
    assert mailbox.uid_calls == [("SEARCH", None, "UID", "10:12", "UNDELETED")]
    open_vault.reset_mock()
    connect.reset_mock()
    assert poll_owner(service) is None
    open_vault.assert_not_called()
    connect.assert_not_called()
    bus.publish.assert_not_called()
