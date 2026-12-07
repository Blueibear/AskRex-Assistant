"""Synthetic tests for the private desktop sign-in control pipe."""

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from bridge import rex_chatgpt_subscription_bridge as bridge
from rex import chatgpt_subscription_connection as connection
from rex.audit import AuditLogger
from rex.chatgpt_subscription import SCOPES
from rex.chatgpt_subscription_exchange import SubscriptionModel
from rex.chatgpt_subscription_vault import SubscriptionRegistrationStore, SubscriptionTokens
from rex.credential_vault import InMemoryCredentialVault
from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE

_VISIT = {
    "user": "owner-a",
    "session_id": "11b8235b-2072-4d36-b557-4364d62d4ab2",
    "data_scope": "private",
    "action": "connect",
}

_TURN_ID = "c2fd8321-113b-4768-a29e-72736ee31ac1"


@pytest.mark.parametrize(
    "override",
    [
        {"session_id": "not-a-visit"},
        {"data_scope": "shared"},
        {"target_user": "other"},
        {"action": "delete-registration"},
        {"action": "select", "account_id": "a"},
        {"action": "catalog"},
        {"action": "status", "account_id": "a" * 64},
    ],
)
def test_bridge_rejects_unbound_or_nonprivate_visits(override: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="Invalid desktop visit"):
        bridge._visit_request(json.dumps(_VISIT | override).encode())


def test_bridge_rejects_duplicate_owner_field() -> None:
    request = json.dumps(_VISIT).encode()
    ambiguous = b'{"user":"other",' + request[1:]
    with pytest.raises(ValueError, match="Invalid desktop visit"):
        bridge._visit_request(ambiguous)


@pytest.mark.parametrize(
    "overrides",
    [
        {"text": " "},
        {"text": "a" * 481},
        {"text": "\ud800"},
        {"text": 42},
        {"turn_id": "bad"},
        {"confirmation": True},
    ],
)
def test_bridge_rejects_invalid_review_envelopes(overrides: dict[str, object]) -> None:
    visit = _VISIT | {
        "action": "review_text",
        "account_id": "a" * 64,
        "model_slug": "fixture-model",
        "text": "Fixture exact text",
        "turn_id": _TURN_ID,
    }
    with pytest.raises(ValueError):
        bridge._visit_request(json.dumps(visit | overrides).encode())


@pytest.mark.parametrize(
    ("reply", "model", "review_needed", "status"),
    [
        (b"reviewed\n", "fixture-model", True, "reviewed_locally"),
        (b"declined\n", "fixture-model", True, "cancelled"),
        (b"unrecognized\n", "fixture-model", True, "review_incomplete"),
        (b"reviewed\n", "other-model", False, "review_incomplete"),
    ],
)
def test_desktop_plan_review_uses_the_current_private_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reply: bytes,
    model: str,
    review_needed: bool,
    status: str,
) -> None:
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "audit"))
    vault = InMemoryCredentialVault(scope="user", user_id="owner-a")
    store = SubscriptionRegistrationStore(
        owner_user_id="owner-a",
        owner_data_dir=lambda name: tmp_path / name,
        vault_factory=lambda **_: vault,
    )
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="synthetic-subject",
        tokens=SubscriptionTokens(
            "fake-access", "fake-refresh", "fake-id", SCOPES, int(time.time()) + 100
        ),
        expected=None,
        visit_is_current=lambda: True,
    )
    selected, generation = store.selection_snapshot()
    assert selected is not None and selected[1] is not None
    registration, tokens = selected
    store.save_model(
        "fixture-model",
        registration=registration,
        tokens=tokens,
        generation=generation,
        visit_is_current=lambda: True,
    )
    original_selection = store.selection_snapshot()
    monkeypatch.setattr(bridge, "SubscriptionRegistrationStore", lambda *, owner_user_id: store)
    visit = _VISIT | {
        "action": "review_text",
        "account_id": registration.selection_id,
        "model_slug": model,
        "text": "  Exact fixture text\nwith an accent: é  ",
        "turn_id": _TURN_ID,
    }
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb", buffering=0) as stream,
        os.fdopen(write_fd, "wb", buffering=0) as parent,
    ):
        parent.write(json.dumps(visit).encode() + b"\n")
        if review_needed:
            parent.write(reply)
        monkeypatch.setattr(bridge.sys, "stdin", stream)
        bridge.main()

    messages = list(map(json.loads, capsys.readouterr().out.splitlines()))
    assert messages == ([{"kind": "review"}] if review_needed else []) + [
        {"kind": "result", "status": status}
    ]
    assert store.selection_snapshot() == original_selection
    log = AuditLogger(log_dir=tmp_path / "audit" / "owner-a" / "logs")
    (entry,) = log.read()
    assert entry.tool_result == {"operation": "review_text", "outcome": status}
    assert "Exact fixture text" not in log.log_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "scenario", ["unverified", "complete", "unsupported-claim", "credit-revoked", "wrong-reply"]
)
def test_desktop_plan_submission_requires_separate_policy_and_delivers_only_a_current_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path / "audit"))
    vault = InMemoryCredentialVault(scope="user", user_id="owner-a")
    store = SubscriptionRegistrationStore(
        owner_user_id="owner-a",
        owner_data_dir=lambda name: tmp_path / name,
        vault_factory=lambda **_: vault,
    )
    store.save_verified(
        client_id="oaiapp_fixture",
        subject="synthetic-subject",
        tokens=SubscriptionTokens(
            "fake-access", "fake-refresh", "fake-id", SCOPES, int(time.time()) + 100
        ),
        expected=None,
        visit_is_current=lambda: True,
    )
    selected, generation = store.selection_snapshot()
    assert selected is not None and selected[1] is not None
    registration, tokens = selected
    model = "fixture-model"
    text = "Write a fictional greeting."
    answer = "Hello there!"
    store.save_model(
        model,
        registration=registration,
        tokens=tokens,
        generation=generation,
        visit_is_current=lambda: True,
    )
    assert store.owner_user_id == "owner-a"
    reached_provider: list[str] = []
    evidence = True
    submitted_turns: set[str] = set()

    def credits_excluded(request: connection.ChatGPTPlanSubmission) -> bool:
        assert (request.owner_user_id, request.account_id, request.model, request.text) == (
            "owner-a",
            registration.selection_id,
            model,
            text,
        )
        submitted_turns.add(request.turn_id)
        return evidence

    def fetch_catalog(sent_tokens, *, check_current):
        check_current()
        assert sent_tokens == tokens
        reached_provider.append("catalog")
        return (SubscriptionModel(model, "Fixture"),)

    def infer(sent_tokens, *, model, text, check_current):
        nonlocal evidence
        check_current()
        assert (sent_tokens, model, text) == (
            tokens,
            "fixture-model",
            "Write a fictional greeting.",
        )
        reached_provider.append("inference")
        if scenario == "credit-revoked":
            evidence = False
        if scenario == "unsupported-claim":
            return "I sent the message."
        return answer

    if scenario != "unverified":
        monkeypatch.setattr(bridge, "_verified_credit_exclusion", credits_excluded)
    monkeypatch.setattr(bridge, "SubscriptionRegistrationStore", lambda *, owner_user_id: store)
    monkeypatch.setattr(
        "rex.config.load_config",
        lambda **_: SimpleNamespace(llm_routing_mode="local_preferred"),
    )
    monkeypatch.setattr(connection, "fetch_subscription_models", fetch_catalog)
    monkeypatch.setattr(connection, "request_subscription_text", infer)
    visit = _VISIT | {
        "action": "submit_text",
        "account_id": registration.selection_id,
        "model_slug": model,
        "text": text,
        "turn_id": _TURN_ID,
    }
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb", buffering=0) as stream,
        os.fdopen(write_fd, "wb", buffering=0) as parent,
    ):
        parent.write(json.dumps(visit).encode() + b"\n")
        parent.write(b"reviewed\n" if scenario == "wrong-reply" else b"send\n")
        monkeypatch.setattr(bridge.sys, "stdin", stream)
        bridge.main()

    messages = list(map(json.loads, capsys.readouterr().out.splitlines()))
    if scenario == "unverified":
        assert not submitted_turns and not reached_provider
        assert messages == [{"kind": "result", "status": "submission_unavailable"}]
        return
    assert len(submitted_turns) == 1
    assert messages[0] == {"kind": "confirm_send", "request_id": _TURN_ID}
    if scenario == "wrong-reply":
        assert not reached_provider
        assert messages[1:] == [{"kind": "result", "status": "review_incomplete"}]
    else:
        assert reached_provider == ["catalog", "inference"]
        expected = {"kind": "result", "status": "submission_unavailable"}
        if scenario in {"complete", "unsupported-claim"}:
            expected = {
                "kind": "result",
                "status": "completed",
                "request_id": _TURN_ID,
                "reply": answer if scenario == "complete" else UNSUPPORTED_FACTUAL_RESPONSE,
            }
        assert messages[1:] == [expected]


@pytest.mark.anyio
async def test_closing_parent_pipe_invalidates_visit_during_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchanging = asyncio.Event()
    checked = []
    metadata: list[tuple[str, dict[str, object]]] = []

    async def connect(
        owner: str,
        *,
        open_browser: Callable[[str], Awaitable[bool]],
        visit_is_current: Callable[[], bool],
        add: bool,
        account_id: str | None,
    ) -> bool:
        assert owner == "owner-a"
        assert not add
        assert account_id is None
        assert await open_browser("https://auth.openai.com/api/accounts/authorize?state=synthetic")
        try:
            exchanging.set()
            await asyncio.Future()
        finally:
            checked.append(visit_is_current())
        return True

    monkeypatch.setattr(
        bridge, "SubscriptionRegistrationStore", lambda *, owner_user_id: owner_user_id
    )
    monkeypatch.setattr(bridge, "connect_chatgpt_subscription", connect)
    monkeypatch.setattr(bridge, "_send", lambda kind, **fields: metadata.append((kind, fields)))

    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as control:
        with os.fdopen(write_fd, "wb", buffering=0) as parent:
            task = asyncio.create_task(bridge._connect(control, "owner-a", ended=Event()))
            parent.write(b"opened\n")
            await asyncio.wait_for(exchanging.wait(), timeout=5)
        assert await asyncio.wait_for(task, timeout=5) == "cancelled"
    assert checked == [False]
    assert [kind for kind, _ in metadata] == ["open"]


@pytest.mark.parametrize("revoked", [True, False])
def test_desktop_status_and_sign_out_keep_owner_credentials_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revoked: bool
) -> None:
    def owner_store(owner: str) -> SubscriptionRegistrationStore:
        vault = InMemoryCredentialVault(scope="user", user_id=owner)
        store = SubscriptionRegistrationStore(
            owner_user_id=owner,
            owner_data_dir=lambda name: tmp_path / name,
            vault_factory=lambda **_: vault,
        )
        store.save_verified(
            client_id="oaiapp_fixture",
            subject="synthetic-subject",
            tokens=SubscriptionTokens(
                "fake-access", "fake-refresh", "fake-id", SCOPES, int(time.time()) + 100
            ),
            expected=None,
            visit_is_current=lambda: True,
        )
        return store

    first, second = owner_store("owner-a"), owner_store("owner-b")

    def manage(store, action, account_id=None):
        return bridge._manage(store, action, account_id, visit_is_current=lambda: True)

    view = manage(first, "status")
    assert view["status"] == "connected"
    assert len(view["accounts"]) == 1
    account_id = view["selected"]
    assert json.dumps(view).find("synthetic-subject") == -1
    assert json.dumps(view).find("fake-access") == -1
    assert json.dumps(view).find("cred_") == -1

    def revoke(registration, current):
        assert registration.owner_user_id == "owner-a"
        assert current.refresh_token == "fake-refresh"
        return revoked

    monkeypatch.setattr(bridge, "revoke_subscription_session", revoke)
    assert manage(first, "sign_out", account_id)["status"] == (
        "signed_out" if revoked else "revocation_unconfirmed"
    )
    assert manage(first, "status")["status"] == "signed_out"
    assert manage(second, "status")["status"] == "connected"
    retained = first.snapshot()
    assert (
        retained is not None and retained[0].client_id == "oaiapp_fixture" and retained[1] is None
    )


def test_bridge_audits_only_the_authenticated_owners_projected_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    visit = _VISIT | {"action": "select", "account_id": "a" * 64}

    def manage(store, action, account_id, **_):
        assert store == "owner-a" and action == "select" and account_id == "a" * 64
        return {"status": "connected", "accounts": [{"label": "private@example.test"}]}

    monkeypatch.setattr(
        bridge, "SubscriptionRegistrationStore", lambda *, owner_user_id: owner_user_id
    )
    monkeypatch.setattr(bridge, "_manage", manage)
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb", buffering=0) as stream,
        os.fdopen(write_fd, "wb", buffering=0) as parent,
    ):
        parent.write(json.dumps(visit).encode() + b"\n")
        monkeypatch.setattr(bridge.sys, "stdin", stream)
        bridge.main()
    assert json.loads(capsys.readouterr().out)["status"] == "connected"
    log = AuditLogger(log_dir=tmp_path / "owner-a" / "logs")
    (entry,) = log.read()
    assert entry.tool_result == {"operation": "select", "outcome": "connected"}
    assert entry.requested_by is None and entry.tool_call_args == {} and entry.error is None
    content = log.log_path.read_text(encoding="utf-8")
    assert all(
        secret not in content
        for secret in [visit["account_id"], visit["session_id"], "owner-a", "private@example.test"]
    )
    assert not (tmp_path / "owner-b").exists()


def test_status_withholds_account_labels_if_parent_retires_during_audit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ended = Event()
    monkeypatch.setattr(bridge, "Event", lambda: ended)
    monkeypatch.setattr(
        bridge, "SubscriptionRegistrationStore", lambda *, owner_user_id: owner_user_id
    )
    monkeypatch.setattr(
        bridge,
        "_account_view",
        lambda _: {"status": "connected", "accounts": [{"label": "private@example.test"}]},
    )

    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb", buffering=0) as stream,
        os.fdopen(write_fd, "wb", buffering=0) as parent,
    ):

        def audit(owner, action, status):
            assert (owner, action, status) == ("owner-a", "status", "connected")
            parent.close()
            assert ended.wait(timeout=5)

        parent.write(json.dumps(_VISIT | {"action": "status"}).encode() + b"\n")
        monkeypatch.setattr(bridge.sys, "stdin", stream)
        monkeypatch.setattr(bridge, "record_chatgpt_plan_outcome", audit)
        bridge.main()
    assert json.loads(capsys.readouterr().out) == {"kind": "result", "status": "failed"}


@pytest.mark.parametrize("action", ["connect", "add"])
def test_browser_status_withheld_if_parent_retires_during_audit(
    action: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    visit_events: list[Event] = []

    def track_visit_event():
        visit_events.append(Event())
        return visit_events[-1]

    monkeypatch.setattr(bridge, "Event", track_visit_event)
    monkeypatch.setattr(
        bridge, "SubscriptionRegistrationStore", lambda *, owner_user_id: owner_user_id
    )

    async def connected(store, *, open_browser, visit_is_current, add, account_id):
        assert store == "owner-a" and add == (action == "add") and account_id is None
        assert await open_browser("https://auth.openai.com/api/accounts/authorize?state=fixture")
        assert visit_is_current()
        return True

    monkeypatch.setattr(bridge, "connect_chatgpt_subscription", connected)
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb", buffering=0) as stream,
        os.fdopen(write_fd, "wb", buffering=0) as parent,
    ):

        def audit(owner, operation, status):
            assert (owner, operation, status) == ("owner-a", action, "connected")
            parent.close()
            assert visit_events[-1].wait(timeout=5)

        parent.write(json.dumps(_VISIT | {"action": action}).encode() + b"\nopened\n")
        monkeypatch.setattr(bridge.sys, "stdin", stream)
        monkeypatch.setattr(bridge, "record_chatgpt_plan_outcome", audit)
        bridge.main()

    open_reply, status_reply = map(json.loads, capsys.readouterr().out.splitlines())
    assert open_reply["kind"] == "open"
    assert status_reply == {"kind": "result", "status": "failed"}
