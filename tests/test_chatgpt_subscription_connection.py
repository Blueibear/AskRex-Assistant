"""Exercise the owner-visit boundary with synthetic OAuth and vault fixtures."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rex import chatgpt_subscription_connection as connection
from rex.chatgpt_subscription import SCOPES, SubscriptionCode, SubscriptionSignInError
from rex.chatgpt_subscription_exchange import SubscriptionModel, VerifiedSubscription
from rex.chatgpt_subscription_inference import SubscriptionInferenceError
from rex.chatgpt_subscription_vault import (
    SubscriptionRegistrationStore,
    SubscriptionSessionVault,
    SubscriptionTokens,
)
from rex.credential_vault import InMemoryCredentialVault
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.events import EventKind
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.runtime.turn_engine import TurnEngine

pytestmark = pytest.mark.anyio


@pytest.fixture
def stores(tmp_path: Path):
    entries = {}

    def factory(*, scope, user_id):
        return InMemoryCredentialVault(
            scope=scope, user_id=user_id, store=entries.setdefault(user_id, {})
        )

    def directory(owner: str) -> Path:
        return tmp_path / owner

    def open_store(owner: str = "owner") -> SubscriptionRegistrationStore:
        return SubscriptionRegistrationStore(
            owner_user_id=owner, vault_factory=factory, owner_data_dir=directory
        )

    return open_store, factory, directory


def plan_tokens(label: str, scopes: str = SCOPES) -> SubscriptionTokens:
    return SubscriptionTokens(
        f"fake-access-{label}",
        f"fake-refresh-{label}",
        f"fake-id-{label}",
        scopes,
        int(time.time()) + 300,
    )


async def browser(_: str) -> bool:
    return True


def stub_capture(monkeypatch, attempts: list, hints: list | None = None) -> None:
    async def capture(*, owner_user_id, client_id, expected_subject, open_browser, id_token_hint):
        attempts.append((owner_user_id, client_id, expected_subject))
        if hints is not None:
            hints.append(id_token_hint)
        assert await open_browser("https://auth.openai.com/")
        return SubscriptionCode(
            owner_user_id,
            client_id or "oaiapp_fixture",
            "fixture-code",
            "verifier",
            "nonce",
            "http://127.0.0.1:9876/auth/callback",
            expected_subject,
        )

    monkeypatch.setattr(connection, "capture_subscription_code", capture)


async def test_registration_survives_restart_and_local_sign_out(stores, monkeypatch) -> None:
    open_store, factory, directory = stores
    attempts = []
    stub_capture(monkeypatch, attempts)
    monkeypatch.setattr(
        connection,
        "exchange_subscription_code",
        lambda code, *, check_before_send: VerifiedSubscription(
            code.owner_user_id, code.client_id, "subject", plan_tokens("1")
        ),
    )
    assert await connection.connect_chatgpt_subscription(
        open_store(), open_browser=browser, visit_is_current=lambda: True
    )
    state = open_store().snapshot()
    assert state is not None
    registration, saved = state
    assert saved is not None
    assert saved.access_token == "fake-access-1"
    assert open_store("guest").snapshot() is None
    assert SubscriptionSessionVault(
        registration, actor_user_id="owner", vault_factory=factory, owner_data_dir=directory
    ).clear_local()
    assert open_store().snapshot() == (registration, None)
    assert await connection.connect_chatgpt_subscription(
        open_store(),
        open_browser=browser,
        visit_is_current=lambda: True,
        account_id=registration.selection_id,
    )
    assert attempts == [("owner", None, None), ("owner", registration.client_id, "subject")]
    returned = open_store().snapshot()
    assert returned is not None and returned[0] == registration


async def test_returning_sign_in_passes_only_the_selected_registrations_retained_hint(
    stores, monkeypatch
):
    open_store, _, _ = stores
    store = open_store()
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=plan_tokens("owner"),
        expected=None,
        visit_is_current=lambda: True,
    )
    selected, _ = store.snapshot()
    hints: list = []
    stub_capture(monkeypatch, [], hints)
    monkeypatch.setattr(
        connection,
        "exchange_subscription_code",
        lambda code, *, check_before_send: VerifiedSubscription(
            code.owner_user_id, code.client_id, "subject", plan_tokens("new")
        ),
    )
    with pytest.raises(SubscriptionSignInError, match="changed before sign-in"):
        await connection.connect_chatgpt_subscription(
            store,
            open_browser=browser,
            visit_is_current=lambda: True,
            account_id="0" * 64,
        )
    assert await connection.connect_chatgpt_subscription(
        store,
        open_browser=browser,
        visit_is_current=lambda: True,
        account_id=selected.selection_id,
    )
    assert hints == ["fake-id-owner"]


async def test_ended_visit_during_exchange_cannot_save_credentials(stores, monkeypatch) -> None:
    open_store, _, _ = stores
    active = True
    stub_capture(monkeypatch, [])

    def exchange(code, *, check_before_send):
        nonlocal active
        active = False
        return VerifiedSubscription(code.owner_user_id, code.client_id, "subject", plan_tokens("1"))

    monkeypatch.setattr(connection, "exchange_subscription_code", exchange)
    with pytest.raises(SubscriptionSignInError, match="desktop visit ended"):
        await connection.connect_chatgpt_subscription(
            open_store(), open_browser=browser, visit_is_current=lambda: active
        )
    assert open_store().snapshot() is None


async def test_identity_only_registration_cannot_authorize_inference(stores, monkeypatch) -> None:
    open_store, factory, directory = stores
    stub_capture(monkeypatch, [])
    monkeypatch.setattr(
        connection,
        "exchange_subscription_code",
        lambda code, *, check_before_send: VerifiedSubscription(
            code.owner_user_id, code.client_id, "subject", plan_tokens("identity", "openid")
        ),
    )
    assert not await connection.connect_chatgpt_subscription(
        open_store(), open_browser=browser, visit_is_current=lambda: True
    )
    state = open_store().snapshot()
    assert state is not None
    session = SubscriptionSessionVault(
        state[0], actor_user_id="owner", vault_factory=factory, owner_data_dir=directory
    )
    with pytest.raises(SubscriptionSignInError, match="requires sign-in"):
        session.current_or_refresh(lambda _: pytest.fail("unexpected refresh"))


async def test_add_and_explicitly_select_accounts_with_the_same_email(stores, monkeypatch) -> None:
    open_store, _, _ = stores
    attempts = []
    stub_capture(monkeypatch, attempts)
    store = open_store()

    def owner_visit():
        return True

    def exchange(code, *, check_before_send):
        subject = f"subject-{len(attempts)}"
        return VerifiedSubscription(
            code.owner_user_id,
            code.client_id,
            subject,
            plan_tokens(subject),
            "same@example.test",
        )

    monkeypatch.setattr(connection, "exchange_subscription_code", exchange)
    assert await connection.connect_chatgpt_subscription(
        store, open_browser=browser, visit_is_current=owner_visit
    )
    first = store.snapshot()[0]
    assert await connection.connect_chatgpt_subscription(
        store, open_browser=browser, visit_is_current=owner_visit, add=True
    )
    assert attempts == [("owner", None, None), ("owner", None, None)]
    accounts, selected = open_store().account_snapshot()
    assert selected[0] == first
    second = next(account for account in accounts if account != first)
    assert first.email == second.email
    assert first.selection_id != second.selection_id
    with pytest.raises(SubscriptionSignInError, match="unavailable"):
        open_store("guest").select(second.selection_id, visit_is_current=owner_visit)
    with pytest.raises(SubscriptionSignInError, match="visit ended"):
        store.select(second.selection_id, visit_is_current=lambda: False)
    store.select(second.selection_id, visit_is_current=owner_visit)
    switched = open_store().snapshot()
    assert switched[0] == second
    assert switched[1].access_token == "fake-access-subject-2"
    with pytest.raises(SubscriptionSignInError, match="changed"):
        store.sign_out_selected(first.selection_id, lambda *_: pytest.fail("wrong account"))

    def catalog(tokens, *, check_current):
        check_current()
        assert tokens.access_token == "fake-access-subject-2"
        store.select(first.selection_id, visit_is_current=owner_visit)
        store.select(second.selection_id, visit_is_current=owner_visit)
        return (SubscriptionModel("stale-model", "Stale Model"),)

    monkeypatch.setattr(connection, "fetch_subscription_models", catalog)
    with pytest.raises(SubscriptionSignInError, match="connection changed"):
        connection.discover_chatgpt_subscription_models(store, visit_is_current=owner_visit)


def test_late_sign_in_cannot_replace_a_newer_generation_or_another_subject(stores) -> None:
    open_store, _, _ = stores
    store = open_store()
    original = plan_tokens("first")

    def save(subject, tokens, expected):
        store.save_verified(
            client_id="oaiapp_fixture",
            subject=subject,
            tokens=tokens,
            expected=expected,
            visit_is_current=lambda: True,
        )

    save("subject", original, None)
    selected = store.snapshot()
    with pytest.raises(SubscriptionSignInError, match="connection changed"):
        save("subject", plan_tokens("late"), None)
    with pytest.raises(SubscriptionSignInError, match="selected account"):
        save("other", plan_tokens("different"), selected)
    assert store.snapshot() == selected


@pytest.mark.parametrize(
    "change_selection", [False, True], ids=["retired-visit", "changed-selection"]
)
async def test_sign_in_does_not_send_exchange_code_after_authority_changes_during_tls(
    stores, monkeypatch, change_selection
):
    open_store, _, _ = stores
    store = open_store()
    active = True
    stub_capture(monkeypatch, [])
    transport = Mock()

    def connect():
        nonlocal active
        if change_selection:
            store.save_verified(
                client_id="oaiapp_fixture",
                subject="newer-subject",
                tokens=plan_tokens("newer"),
                expected=None,
                visit_is_current=lambda: True,
            )
        else:
            active = False

    transport.connect.side_effect = connect
    transport.request.side_effect = lambda *args, **kwargs: transport.connect()
    transport.getresponse.side_effect = SubscriptionSignInError("fixture exchange stopped")
    monkeypatch.setattr("http.client.HTTPSConnection", lambda *args, **kwargs: transport)

    reason = "connection changed" if change_selection else "desktop visit ended"
    with pytest.raises(SubscriptionSignInError, match=reason):
        await connection.connect_chatgpt_subscription(
            store, open_browser=browser, visit_is_current=lambda: active
        )
    transport.request.assert_not_called()
    transport.close.assert_called_once_with()
    selected = store.snapshot()
    if change_selection:
        assert selected is not None and selected[0].subject == "newer-subject"
    else:
        assert selected is None


@pytest.mark.parametrize("refresh_first", [False, True], ids=["catalog", "refresh"])
def test_model_discovery_does_not_send_credentials_after_owner_visit_ends(
    stores, monkeypatch, refresh_first
):
    open_store, _, _ = stores
    store = open_store()
    active = True
    tokens = plan_tokens("owner")
    if refresh_first:
        tokens = replace(tokens, expires_at=int(time.time()) + 30)
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=tokens,
        expected=None,
        visit_is_current=lambda: active,
    )
    transport = Mock()

    def connect():
        nonlocal active
        active = False

    # The real HTTP client connects lazily when request() is used directly.
    transport.connect.side_effect = connect
    transport.request.side_effect = lambda *args, **kwargs: transport.connect()
    transport.getresponse.side_effect = SubscriptionSignInError("connection changed")
    monkeypatch.setattr("http.client.HTTPSConnection", lambda *args, **kwargs: transport)

    with pytest.raises(SubscriptionSignInError, match="connection changed"):
        connection.discover_chatgpt_subscription_models(store, visit_is_current=lambda: active)
    transport.request.assert_not_called()
    transport.connect.assert_called_once_with()
    transport.close.assert_called_once_with()


@pytest.mark.parametrize("retire_after_send", [False, True])
def test_discovery_persists_an_already_sent_rotation(
    stores, monkeypatch, retire_after_send
) -> None:
    open_store, _, _ = stores
    store = open_store()
    old = replace(plan_tokens("old"), expires_at=int(time.time()) + 30)
    renewed = plan_tokens("renewed")
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=old,
        expected=None,
        visit_is_current=lambda: True,
    )
    selected = store.snapshot()
    assert selected is not None
    registration, _ = selected
    calls = []
    models = (SubscriptionModel("fixture-model", "Fixture Model"),)
    active = True

    def refresh(selected_registration, tokens, *, check_before_send):
        nonlocal active
        check_before_send()
        assert (selected_registration, tokens) == (registration, old)
        calls.append("refresh")
        if retire_after_send:
            active = False
        return renewed

    def catalog(tokens, *, check_current):
        check_current()
        assert tokens == renewed
        calls.append("catalog")
        return models

    monkeypatch.setattr(connection, "refresh_subscription_tokens", refresh)
    monkeypatch.setattr(connection, "fetch_subscription_models", catalog)
    if retire_after_send:
        with pytest.raises(SubscriptionSignInError, match="connection changed"):
            connection.discover_chatgpt_subscription_models(store, visit_is_current=lambda: active)
        assert calls == ["refresh"]
    else:
        assert (
            connection.discover_chatgpt_subscription_models(
                store, visit_is_current=lambda: active
            ).models
            == models
        )
        assert calls == ["refresh", "catalog"]
    with pytest.raises(SubscriptionSignInError, match="requires sign-in"):
        connection.discover_chatgpt_subscription_models(
            open_store("guest"), visit_is_current=lambda: True
        )
    assert store.snapshot() == (registration, renewed)


def test_model_preference_requires_a_current_catalog_for_the_exact_account(stores, monkeypatch):
    open_store, _, _ = stores
    store = open_store()
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=plan_tokens("only"),
        expected=None,
        visit_is_current=lambda: True,
    )
    registration, _ = store.snapshot()
    catalog = (SubscriptionModel("fixture-model", "Fixture Model"),)
    monkeypatch.setattr(
        connection, "fetch_subscription_models", lambda _, *, check_current: catalog
    )

    def models(choice=None, account_id=registration.selection_id):
        return connection.discover_chatgpt_subscription_models(
            open_store(), visit_is_current=lambda: True, account_id=account_id, choose_model=choice
        )

    assert models().saved_model is None
    with pytest.raises(connection.SubscriptionModelUnavailable):
        models("invented-model")
    with pytest.raises(SubscriptionSignInError, match="registration changed"):
        models("fixture-model", account_id="0" * 64)
    assert models("fixture-model").saved_model == "fixture-model"
    assert models().saved_model == "fixture-model"
    catalog = (SubscriptionModel("other-model", "Other Model"),)
    assert models().models == catalog
    assert models().saved_model == "fixture-model"
    with pytest.raises(connection.SubscriptionModelUnavailable):
        models("fixture-model")
    assert open_store().snapshot()[0].model_slug == "fixture-model"


@pytest.mark.parametrize("change", ["sign-out", "owner-visit", "renewed-generation"])
def test_discovery_discards_models_if_visit_or_session_changes(stores, monkeypatch, change):
    open_store, _, _ = stores
    store = open_store()
    tokens = plan_tokens("before")
    active = True
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=tokens,
        expected=None,
        visit_is_current=lambda: active,
    )
    selected = store.snapshot()
    assert selected is not None

    def catalog(_, *, check_current):
        check_current()
        nonlocal active
        if change == "sign-out":
            assert store.session_vault(selected[0]).clear_local()
        elif change == "owner-visit":
            active = False
        else:
            store.save_verified(
                client_id="oaiapp_fixture",
                subject="subject",
                tokens=plan_tokens("after"),
                expected=selected,
                visit_is_current=lambda: active,
            )
        return (SubscriptionModel("old-model", "Old Model"),)

    monkeypatch.setattr(connection, "fetch_subscription_models", catalog)
    with pytest.raises(SubscriptionSignInError, match="connection changed"):
        connection.discover_chatgpt_subscription_models(store, visit_is_current=lambda: active)


@pytest.mark.parametrize("change", ["sign-out", "owner-visit", "newer-choice"])
def test_model_save_withholds_receipt_if_superseded_after_write(stores, monkeypatch, change):
    open_store, _, _ = stores
    store = open_store()
    tokens = plan_tokens("choice")
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=tokens,
        expected=None,
        visit_is_current=lambda: True,
    )
    registration, _ = store.snapshot()
    models = (SubscriptionModel("reviewed-model", "Reviewed Model"),)
    monkeypatch.setattr(connection, "fetch_subscription_models", lambda *args, **kwargs: models)
    save = store.save_model
    active = True

    def save_then_change(*args, **kwargs):
        nonlocal active
        save(*args, **kwargs)
        other_process = open_store()
        selected, generation = other_process.selection_snapshot()
        assert selected[0].model_slug == "reviewed-model"
        if change == "sign-out":
            assert other_process.session_vault(selected[0]).clear_local()
        elif change == "owner-visit":
            active = False
        else:
            other_process.save_model(
                "newer-model",
                registration=selected[0],
                tokens=tokens,
                generation=generation,
                visit_is_current=lambda: True,
            )

    monkeypatch.setattr(store, "save_model", save_then_change)
    with pytest.raises(SubscriptionSignInError, match="connection changed"):
        connection.discover_chatgpt_subscription_models(
            store,
            account_id=registration.selection_id,
            choose_model="reviewed-model",
            visit_is_current=lambda: active,
        )
    final_registration, final_tokens = store.snapshot()
    assert final_registration.model_slug == (
        "newer-model" if change == "newer-choice" else "reviewed-model"
    )
    assert final_tokens == (None if change == "sign-out" else tokens)


@pytest.mark.parametrize("retired", ["declined", "visit", "credentials", "owner", "model"])
async def test_desktop_review_refuses_unconfirmed_or_superseded_disclosure(stores, retired):
    open_store, _, _ = stores
    store = open_store()
    tokens = plan_tokens("review")
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=tokens,
        expected=None,
        visit_is_current=lambda: True,
    )
    selected, generation = store.selection_snapshot()
    registration, _ = selected
    store.save_model(
        "review-model",
        registration=registration,
        tokens=tokens,
        generation=generation,
        visit_is_current=lambda: True,
    )
    submission = connection.ChatGPTPlanSubmission(
        "other" if retired == "owner" else "owner",
        "turn-id",
        registration.selection_id,
        "other-model" if retired == "model" else "review-model",
        "exact private text",
    )
    prompted = False
    current_visit = True

    async def confirm(reviewed):
        nonlocal prompted, current_visit
        assert reviewed is submission
        prompted = True
        if retired == "visit":
            current_visit = False
        if retired == "credentials":
            selected, generation = store.selection_snapshot()
            store.save_verified(
                client_id="oaiapp_fixture",
                subject="subject",
                tokens=plan_tokens("changed-review"),
                expected=selected,
                visit_is_current=lambda: True,
                expected_generation=generation,
            )
        return retired != "declined"

    assert (
        await connection.review_chatgpt_plan_submission(
            store, submission, confirm=confirm, visit_is_current=lambda: current_visit
        )
        is None
    )
    assert prompted == (retired not in {"owner", "model"})


@pytest.mark.parametrize(
    "scenario",
    [
        "completed",
        "fiction",
        "unsupported-action-claim",
        "invalid-output",
        "wrong-owner",
        "wrong-source",
        "wrong-account",
        "denied",
        "consent-changed-at-send",
        "different-text-at-send",
        "different-turn-approval",
        "expired-review",
        "reauthorized-after-review",
        "reauthorized-during-admission",
        "consent-changed-during-audit",
        "signed-out-during-audit",
        "credits-unverified",
        "credits-changed-at-send",
        "policy-unavailable",
        "slow-policy",
        "local-only",
        "policy-changed",
        "unlisted",
        "signed-out",
        "limit",
        "blank-request",
        "oversized-utf8-request",
        "malformed-unicode-request",
    ],
)
async def test_plan_turn_is_bound_to_desktop_owner_account_model_and_authority(
    stores, monkeypatch, scenario, tmp_path
):
    from rex.audit import AuditLogger

    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "audit-owners"))
    open_store, _, _ = stores
    store = open_store()
    tokens = plan_tokens("personal")
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="subject",
        tokens=tokens,
        expected=None,
        visit_is_current=lambda: True,
    )
    registration, _ = store.snapshot()
    model = "saved-text-model"
    choices = (SubscriptionModel(model, "Saved"),)
    monkeypatch.setattr(
        connection, "fetch_subscription_models", lambda _, *, check_current: choices
    )
    connection.discover_chatgpt_subscription_models(
        store,
        account_id=registration.selection_id,
        choose_model=model,
        visit_is_current=lambda: True,
    )
    seen = []
    now = 1_000_000
    at_send = False
    guard_reads = 0
    consent_active = True
    monkeypatch.setattr(connection, "time", SimpleNamespace(monotonic_ns=lambda: now))
    routing_mode = "local_only" if scenario == "local-only" else "local_preferred"
    user_text = (
        "Write a fictional story about private current text"
        if scenario == "fiction"
        else "private current text"
    )
    invalid_request = {
        "blank-request": (" \t\n", "blank_request"),
        "oversized-utf8-request": ("\u2603" * 50_000, "request_limit"),
        "malformed-unicode-request": ("broken \ud800", "unsupported"),
    }.get(scenario)
    if invalid_request is not None:
        user_text, _ = invalid_request

        def unexpected_session(*args, **kwargs):
            pytest.fail("Invalid text must be refused before consuming the selected session")

        monkeypatch.setattr(type(store), "selected_tokens", unexpected_session)
    answer = {
        "fiction": "Once upon a time, a dragon slept.",
        "unsupported-action-claim": "Okay. I unlocked the front door.",
        "invalid-output": "Provider API error: private reply contents",
    }.get(scenario, "Hello!")

    def catalog(session, *, check_current):
        check_current()
        nonlocal routing_mode
        assert session == tokens
        seen.append("catalog")
        if scenario == "policy-changed":
            routing_mode = "local_only"
        return () if scenario == "unlisted" else choices

    def respond(session, *, model, text, check_current):
        nonlocal at_send
        at_send = True
        check_current()
        at_send = False
        assert session == tokens and model == "saved-text-model" and text == user_text
        seen.append("post")
        if scenario == "signed-out":
            store.sign_out_selected(registration.selection_id, lambda *_: True)
        if scenario == "limit":
            raise SubscriptionInferenceError("usage_limit")
        return answer

    monkeypatch.setattr(connection, "fetch_subscription_models", catalog)
    monkeypatch.setattr(connection, "request_subscription_text", respond)
    context = TurnContext.create(
        user_id="other" if scenario == "wrong-owner" else "owner",
        scope=TurnScope.USER,
        source=TurnSource.MOBILE if scenario == "wrong-source" else TurnSource.ELECTRON,
        device_id=None,
        response_mode=ResponseMode.SCREEN,
        authorization=AuthorizationSnapshotRef(policy_ref="fixture", permission_ref="fixture"),
        clock=lambda: now,
        timeout_seconds=120 if scenario == "expired-review" else 1,
    )
    events = []

    if scenario in {"consent-changed-during-audit", "signed-out-during-audit"}:
        write_audit = AuditLogger.log

        def audit_then_revoke(logger, entry):
            nonlocal consent_active
            write_audit(logger, entry)
            if entry.tool_result != {"operation": "text_turn", "outcome": "completed"}:
                return
            if scenario == "consent-changed-during-audit":
                consent_active = False
            else:
                store.sign_out_selected(registration.selection_id, lambda *_: True)

        monkeypatch.setattr(AuditLogger, "log", audit_then_revoke)

    def cross_deadline_in_final_read():
        nonlocal guard_reads, now
        if at_send:
            guard_reads += 1
            # The connection guard checks before and after reading the vault.
            if guard_reads == 2:
                now = 2_000_000_000

    account_id = "0" * 64 if scenario == "wrong-account" else registration.selection_id
    valid_submission = connection.ChatGPTPlanSubmission(
        "owner", context.turn_id, registration.selection_id, model, user_text
    )
    approved = None
    if invalid_request is None:

        async def confirm(submission):
            assert submission is valid_submission
            return True

        approved = await connection.review_chatgpt_plan_submission(
            store, valid_submission, confirm=confirm, visit_is_current=lambda: True
        )
        assert approved is not None
        assert user_text not in repr(approved) and tokens.access_token not in repr(approved)
        if scenario == "expired-review":
            now += 60_000_000_000

    def reauthorize():
        current, generation = store.selection_snapshot()
        store.save_verified(
            client_id="oaiapp_fixture",
            subject="subject",
            tokens=plan_tokens("replacement"),
            expected=current,
            visit_is_current=lambda: True,
            expected_generation=generation,
        )

    if scenario == "reauthorized-after-review":
        reauthorize()
    if scenario == "reauthorized-during-admission":
        selected_tokens = type(store).selected_tokens

        def replace_before_vault_read(self, *args, **kwargs):
            reauthorize()
            return selected_tokens(self, *args, **kwargs)

        monkeypatch.setattr(type(store), "selected_tokens", replace_before_vault_read)

    def read_policy(submission):
        assert submission.owner_user_id == "owner" and submission.turn_id == context.turn_id
        assert (submission.account_id, submission.model, submission.text) == (
            account_id,
            model,
            user_text,
        )
        assert user_text not in repr(submission)
        if scenario == "policy-unavailable":
            raise OSError("synthetic private policy payload")
        if scenario == "slow-policy":
            cross_deadline_in_final_read()
        approval = approved
        assert approval is not None
        reviewed = submission
        if scenario == "different-text-at-send" and at_send:
            reviewed = replace(submission, text=submission.text + " ")
        if scenario == "different-turn-approval":
            reviewed = replace(submission, turn_id="previous-turn")
        if reviewed != submission:
            approval = replace(approval, disclosure_digest=reviewed.disclosure_digest)
        allowed = (
            consent_active
            and scenario != "denied"
            and not (scenario == "consent-changed-at-send" and at_send)
        )
        return connection.ChatGPTPlanDecision(
            approval=approval if allowed else None,
            credits_excluded=scenario != "credits-unverified"
            and not (scenario == "credits-changed-at-send" and at_send),
            routing_mode=routing_mode,
        )

    async def execute(events):
        return await connection.request_chatgpt_plan_turn(
            store,
            events=events,
            account_id=account_id,
            model=model,
            text=user_text,
            read_policy=read_policy,
        )

    async def invoke():
        return await TurnEngine(clock=lambda: now).execute_async(
            context, execute, on_event=events.append
        )

    if scenario in {"completed", "fiction"}:
        assert await invoke() == answer
    elif scenario == "unsupported-action-claim":
        from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE

        assert await invoke() == UNSUPPORTED_FACTUAL_RESPONSE
    elif scenario == "invalid-output":
        with pytest.raises(SubscriptionInferenceError) as exc:
            await invoke()
        assert exc.value.code == "invalid_response"
    elif invalid_request is not None:
        with pytest.raises(SubscriptionInferenceError) as exc:
            await invoke()
        assert exc.value.code == invalid_request[1]
    elif scenario in {"wrong-owner", "wrong-source"}:
        with pytest.raises(PermissionError):
            await invoke()
    elif scenario in {
        "denied",
        "wrong-account",
        "consent-changed-at-send",
        "consent-changed-during-audit",
        "different-text-at-send",
        "different-turn-approval",
        "expired-review",
    }:
        with pytest.raises(TurnCancelledError, match="chatgpt_plan_authority_changed"):
            await invoke()
    elif scenario in {"credits-unverified", "credits-changed-at-send"}:
        with pytest.raises(TurnCancelledError, match="chatgpt_plan_credit_policy_unverified"):
            await invoke()
    elif scenario == "policy-unavailable":
        with pytest.raises(TurnCancelledError, match="chatgpt_plan_policy_unavailable"):
            await invoke()
    elif scenario == "slow-policy":
        with pytest.raises(TurnCancelledError, match="chatgpt_plan_deadline"):
            await invoke()
    else:
        with pytest.raises(SubscriptionSignInError):
            await invoke()

    if scenario in {
        "completed",
        "fiction",
        "unsupported-action-claim",
        "invalid-output",
        "signed-out",
        "signed-out-during-audit",
        "consent-changed-during-audit",
        "limit",
    }:
        assert seen == ["catalog", "post"]
    elif scenario in {
        "unlisted",
        "policy-changed",
        "slow-policy",
        "consent-changed-at-send",
        "different-text-at-send",
        "credits-changed-at-send",
    }:
        assert seen == ["catalog"]
    else:
        assert seen == []
    outcomes = [
        event.details["outcome"] for event in events if event.kind is EventKind.MODEL_PROGRESS
    ]
    if scenario in {"completed", "fiction", "unsupported-action-claim"}:
        assert outcomes == ["completed"] and events[-1].kind is EventKind.COMPLETED
    elif scenario == "invalid-output":
        assert outcomes == ["completed"] and events[-1].kind is EventKind.FAILED
    elif scenario == "consent-changed-during-audit":
        assert outcomes == ["completed"] and events[-1].kind is EventKind.CANCELLED
    elif scenario == "signed-out-during-audit":
        assert outcomes == ["completed"] and events[-1].kind is EventKind.FAILED
    elif scenario == "limit":
        assert outcomes == ["usage_limit"] and events[-1].kind is EventKind.FAILED
    elif scenario in {"local-only", "policy-changed"}:
        assert outcomes == ["cloud_route_denied"] and events[-1].kind is EventKind.FAILED
    elif invalid_request is not None:
        assert outcomes == [invalid_request[1]] and events[-1].kind is EventKind.FAILED
    elif scenario in {
        "denied",
        "wrong-account",
        "slow-policy",
        "consent-changed-at-send",
        "different-text-at-send",
        "different-turn-approval",
        "expired-review",
        "credits-unverified",
        "credits-changed-at-send",
        "policy-unavailable",
    }:
        assert outcomes == [] and events[-1].kind is EventKind.CANCELLED
    if scenario == "unsupported-action-claim":
        assert any(event.details.get("status") == "evidence_unavailable" for event in events)
    assert all("private current text" not in str(event.details) for event in events)
    assert all(tokens.access_token not in str(event.details) for event in events)
    assert all(answer not in str(event.details) for event in events)
    record_path = tmp_path / "audit-owners" / "owner" / "logs" / "audit.log"
    if scenario in {"wrong-owner", "wrong-source"}:
        assert not record_path.exists()
    else:
        expected = {
            "completed": "completed",
            "fiction": "completed",
            "unsupported-action-claim": "evidence_unavailable",
            "local-only": "denied",
            "policy-changed": "denied",
            "denied": "cancelled",
            "wrong-account": "cancelled",
            "consent-changed-at-send": "cancelled",
            "different-text-at-send": "cancelled",
            "different-turn-approval": "cancelled",
            "expired-review": "cancelled",
            "credits-unverified": "cancelled",
            "credits-changed-at-send": "cancelled",
            "policy-unavailable": "cancelled",
            "slow-policy": "cancelled",
        }.get(scenario, "failed")
        entries = AuditLogger(log_path=record_path).read()
        if scenario in {"consent-changed-during-audit", "signed-out-during-audit"}:
            expected_outcomes = ["completed", "delivery_withheld"]
        else:
            expected_outcomes = [expected]
        assert [entry.tool_result for entry in entries] == [
            {"operation": "text_turn", "outcome": outcome} for outcome in expected_outcomes
        ]
        serialized = record_path.read_text(encoding="utf-8")
        assert all(
            secret not in serialized
            for secret in [user_text, answer, tokens.access_token, model, registration.selection_id]
        )
    if scenario == "completed":
        with pytest.raises(TurnCancelledError, match="chatgpt_plan_authority_changed"):
            await invoke()
        assert seen == ["catalog", "post"]
