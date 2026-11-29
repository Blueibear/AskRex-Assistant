"""Connect a ChatGPT plan through an authenticated Electron visit."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections.abc import Callable
from threading import Event, Thread
from typing import BinaryIO
from uuid import UUID

from rex.chatgpt_subscription import (
    SubscriptionAuthorizationDeclined,
    SubscriptionAuthorizationTimedOut,
    decode_subscription_json,
    has_plan_permission,
)
from rex.chatgpt_subscription_connection import (
    ChatGPTPlanSubmission,
    SubscriptionModelUnavailable,
    connect_chatgpt_subscription,
    discover_chatgpt_subscription_models,
    execute_desktop_chatgpt_plan_turn,
    record_chatgpt_plan_outcome,
    review_chatgpt_plan_submission,
)
from rex.chatgpt_subscription_exchange import revoke_subscription_session
from rex.chatgpt_subscription_vault import (
    MODEL_SLUG_PATTERN,
    SubscriptionRegistrationStore,
    SubscriptionTokens,
)
from rex.identity import validate_user_id
from rex.runtime.cancellation import TurnCancelledError

_TEXT_ACTIONS = {"review_text", "submit_text"}
_ACCOUNT_ACTIONS = {"select", "sign_out", "catalog", "choose_model", *_TEXT_ACTIONS}
_ACCOUNT_ID = re.compile(r"[a-f0-9]{64}")
_REVIEW_TEXT_LIMIT = 480


def _visit_request(
    line: bytes,
) -> tuple[str, str, str | None, str | None, ChatGPTPlanSubmission | None]:
    try:
        payload = decode_subscription_json(line)
    except ValueError as exc:
        raise ValueError("Invalid desktop visit") from exc
    if not isinstance(payload, dict):
        raise ValueError("Invalid desktop visit")
    action = payload.get("action")
    if not isinstance(action, str):
        raise ValueError("Invalid desktop visit")
    fields = {"user", "session_id", "data_scope", "action"}
    if action in _ACCOUNT_ACTIONS or (action == "connect" and "account_id" in payload):
        fields.add("account_id")
    if action in {"choose_model", *_TEXT_ACTIONS}:
        fields.add("model_slug")
    if action in _TEXT_ACTIONS:
        fields.update({"text", "turn_id"})
    if payload.keys() != fields:
        raise ValueError("Invalid desktop visit")
    raw_session = payload["session_id"]
    try:
        session = UUID(raw_session) if isinstance(raw_session, str) else None
    except ValueError:
        session = None
    account_id = payload.get("account_id")
    model_slug = payload.get("model_slug")
    if (
        payload["data_scope"] != "private"
        or session is None
        or str(session) != raw_session
        or action not in {"connect", "add", "status", *_ACCOUNT_ACTIONS}
        or (
            "account_id" in fields
            and (not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id))
        )
        or (
            "model_slug" in fields
            and (not isinstance(model_slug, str) or not MODEL_SLUG_PATTERN.fullmatch(model_slug))
        )
    ):
        raise ValueError("Invalid desktop visit")
    owner = validate_user_id(payload["user"])
    submission = None
    if action in _TEXT_ACTIONS:
        assert account_id is not None and model_slug is not None
        text, turn_id = payload["text"], payload["turn_id"]
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode("utf-16-le")) > 2 * _REVIEW_TEXT_LIMIT
            or not isinstance(turn_id, str)
            or str(UUID(turn_id)) != turn_id
        ):
            raise ValueError("Invalid desktop visit")
        submission = ChatGPTPlanSubmission(owner, turn_id, account_id, model_slug, text)
    elif len(line) > 1024:
        raise ValueError("Invalid desktop visit")
    return owner, action, account_id, model_slug, submission


def _send(kind: str, **fields: object) -> None:
    print(json.dumps({"kind": kind, **fields}), flush=True)


def _watch_visit(control: BinaryIO, ended: Event) -> None:
    try:
        control.read(1)
    except OSError:
        pass
    finally:
        ended.set()


async def _review_text(control: BinaryIO, submission: ChatGPTPlanSubmission, ended: Event) -> str:
    declined = False

    async def confirm(_: ChatGPTPlanSubmission) -> bool:
        nonlocal declined
        _send("review")
        reply = await asyncio.to_thread(control.readline, 16)
        declined = reply == b"declined\n"
        if reply != b"reviewed\n":
            return False
        Thread(target=_watch_visit, args=(control, ended), daemon=True).start()
        return not ended.is_set()

    approval = await review_chatgpt_plan_submission(
        SubscriptionRegistrationStore(owner_user_id=submission.owner_user_id),
        submission,
        confirm=confirm,
        visit_is_current=lambda: not ended.is_set(),
    )
    # Local review never transfers an approval to the renderer or calls a provider.
    if declined:
        return "cancelled"
    return "reviewed_locally" if approval is not None else "review_incomplete"


def _verified_credit_exclusion(_: ChatGPTPlanSubmission) -> bool:
    # The provider preview exposes no supported included-usage-only check.
    return False


async def _submit_text(
    control: BinaryIO, draft: ChatGPTPlanSubmission, ended: Event
) -> dict[str, object]:
    reply: str | None = None

    def read_routing_mode() -> str:
        from rex.config import load_config

        return load_config(reload=True).llm_routing_mode

    async def confirm_send(_: ChatGPTPlanSubmission) -> bool:
        _send("confirm_send", request_id=draft.turn_id)
        if await asyncio.to_thread(control.readline, 16) != b"send\n":
            return False
        Thread(target=_watch_visit, args=(control, ended), daemon=True).start()
        return not ended.is_set()

    def deliver(_: ChatGPTPlanSubmission, text: str) -> None:
        nonlocal reply
        if ended.is_set():
            raise TurnCancelledError("chatgpt_plan_authority_changed")
        reply = text

    try:
        completed = await execute_desktop_chatgpt_plan_turn(
            SubscriptionRegistrationStore(owner_user_id=draft.owner_user_id),
            account_id=draft.account_id,
            model=draft.model,
            text=draft.text,
            confirm_send=confirm_send,
            visit_is_current=lambda: not ended.is_set(),
            verify_credit_exclusion=_verified_credit_exclusion,
            read_routing_mode=read_routing_mode,
            deliver=deliver,
        )
    except TurnCancelledError as exc:
        if exc.reason == "chatgpt_plan_credit_policy_unverified":
            return {"status": "submission_unavailable"}
        return {"status": "cancelled"}
    if completed and reply is not None and not ended.is_set():
        return {"status": "completed", "request_id": draft.turn_id, "reply": reply}
    return {"status": "review_incomplete"}


async def _connect(
    control: BinaryIO,
    owner: str,
    *,
    ended: Event,
    add: bool = False,
    account_id: str | None = None,
) -> str:
    loop = asyncio.get_running_loop()
    opened: asyncio.Future[bool] = loop.create_future()

    async def open_browser(url: str) -> bool:
        _send("open", url=url)
        return await opened

    task = loop.create_task(
        connect_chatgpt_subscription(
            SubscriptionRegistrationStore(owner_user_id=owner),
            open_browser=open_browser,
            visit_is_current=lambda: not ended.is_set(),
            add=add,
            account_id=account_id,
        )
    )

    def resolve_browser(open_ok: bool) -> None:
        if not opened.done():
            opened.set_result(open_ok)

    def watch_visit() -> None:
        try:
            reply = control.readline(16)
            if reply in {b"opened\n", b"failed\n"}:
                loop.call_soon_threadsafe(resolve_browser, reply == b"opened\n")
                if reply == b"failed\n":
                    return
                # The parent holds its private write end until the visit ends.
                control.read(1)
        except (OSError, RuntimeError):
            pass
        ended.set()
        try:
            loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            pass  # The result may already have been sent when the pipe closes.

    Thread(target=watch_visit, daemon=True).start()
    try:
        granted = await task
        return "connected" if granted else "permission_required"
    except asyncio.CancelledError:
        return "cancelled"
    except SubscriptionAuthorizationDeclined:
        return "declined"
    except SubscriptionAuthorizationTimedOut:
        return "timed_out"


def _connection_status(tokens: SubscriptionTokens | None) -> str:
    if tokens is None:
        return "signed_out"
    if not has_plan_permission(tokens.scopes):
        return "permission_required"
    return "connected" if tokens.expires_at > time.time() else "expired"


def _account_view(store: SubscriptionRegistrationStore) -> dict[str, object]:
    accounts, selected = store.account_snapshot()
    return {
        "status": _connection_status(selected[1] if selected else None),
        "selected": selected[0].selection_id if selected else None,
        "accounts": [
            {"id": account.selection_id, "label": account.email or "ChatGPT account"}
            for account in accounts
        ],
    }


def _manage(
    store: SubscriptionRegistrationStore,
    action: str,
    account_id: str | None,
    *,
    visit_is_current: Callable[[], bool],
    model_slug: str | None = None,
) -> dict[str, object]:
    if action == "sign_out":
        revoked = store.sign_out_selected(account_id, revoke_subscription_session)
        return {"status": "revocation_unconfirmed" if revoked is False else "signed_out"}
    if not visit_is_current():
        return {"status": "failed"}
    if action in {"catalog", "choose_model"}:
        try:
            catalog = discover_chatgpt_subscription_models(
                store,
                visit_is_current=visit_is_current,
                account_id=account_id,
                choose_model=model_slug,
            )
        except SubscriptionModelUnavailable:
            return {"status": "model_unavailable"}
        return {
            "status": "model_saved" if action == "choose_model" else "catalog_ready",
            "models": [
                {"slug": model.slug, "name": model.display_name} for model in catalog.models
            ],
            "saved_model": catalog.saved_model,
        }
    if action == "select" and account_id is not None:
        store.select(account_id, visit_is_current=visit_is_current)
    result = _account_view(store)
    return result if visit_is_current() else {"status": "failed"}


def main() -> None:
    result: dict[str, object]
    owner = None
    action = ""
    ended = Event()
    try:
        # Use the raw pipe so a blocked daemon reader cannot hold a buffered
        # I/O lock during interpreter shutdown.
        control = open(sys.stdin.fileno(), "rb", buffering=0, closefd=False)
        line = control.readline(4097)
        if len(line) > 4096 or not line.endswith(b"\n"):
            raise ValueError("Invalid desktop visit")
        owner, action, account_id, model_slug, submission = _visit_request(line)
        if action in {"connect", "add"}:
            result = {
                "status": asyncio.run(
                    _connect(
                        control,
                        owner,
                        ended=ended,
                        add=action == "add",
                        account_id=account_id,
                    )
                )
            }
        elif submission is not None and action == "submit_text":
            result = asyncio.run(_submit_text(control, submission, ended))
        elif submission is not None:
            result = {"status": asyncio.run(_review_text(control, submission, ended))}
        else:
            if action != "sign_out":
                Thread(target=_watch_visit, args=(control, ended), daemon=True).start()
            result = _manage(
                SubscriptionRegistrationStore(owner_user_id=owner),
                action,
                account_id,
                visit_is_current=lambda: not ended.is_set(),
                model_slug=model_slug,
            )
    except Exception:
        result = {"status": "failed"}
    if owner is not None:
        record_chatgpt_plan_outcome(owner, action, str(result["status"]))
    if ended.is_set():
        result = {"status": "failed"}
    _send("result", **result)


if __name__ == "__main__":
    main()
