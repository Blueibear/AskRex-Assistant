"""Coordinate ChatGPT sign-in from a trusted Rex desktop owner visit."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from threading import Lock
from uuid import uuid4

from rex.audit import AuditLogger, LogEntry
from rex.chatgpt_subscription import SubscriptionSignInError, has_plan_permission
from rex.chatgpt_subscription_callback import capture_subscription_code
from rex.chatgpt_subscription_exchange import (
    SubscriptionModel,
    exchange_subscription_code,
    fetch_subscription_models,
    refresh_subscription_tokens,
)
from rex.chatgpt_subscription_inference import (
    SubscriptionInferenceError,
    encode_subscription_text_request,
    request_subscription_text,
)
from rex.chatgpt_subscription_vault import (
    MAX_REGISTRATIONS,
    MODEL_SLUG_PATTERN,
    SubscriptionRegistration,
    SubscriptionRegistrationStore,
    SubscriptionTokens,
)
from rex.model_router import CHATGPT_PLAN_PROVIDER, ModelRouter, ProviderRouteSelection
from rex.runtime.cancellation import (
    TurnCancelledError,
    await_with_cancellation,
    current_turn_cancellation,
)
from rex.runtime.events import EventKind, TurnEventStream
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    IdentityResolution,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.runtime.turn_engine import TurnEngine
from rex.runtime_paths import user_data_dir

logger = logging.getLogger(__name__)

_REVIEW_ADMISSION_WINDOW_NS = 60_000_000_000

_AUDIT_OUTCOMES = {
    "connect": {"cancelled", "connected", "declined", "failed", "permission_required", "timed_out"},
    "add": {"cancelled", "connected", "declined", "failed", "permission_required", "timed_out"},
    "select": {"connected", "expired", "failed", "permission_required", "signed_out"},
    "sign_out": {"failed", "revocation_unconfirmed", "signed_out"},
    "choose_model": {"failed", "model_saved", "model_unavailable"},
    "review_text": {"failed", "cancelled", "reviewed_locally", "review_incomplete"},
    "text_turn": {
        "cancelled",
        "completed",
        "delivery_withheld",
        "denied",
        "evidence_unavailable",
        "failed",
    },
}


def record_chatgpt_plan_outcome(owner: str, action: str, outcome: str) -> None:
    """Write only fixed lifecycle metadata to the current owner's canonical audit log."""
    if outcome not in _AUDIT_OUTCOMES.get(action, ()):
        return
    try:
        AuditLogger(log_dir=user_data_dir(owner) / "logs").log(
            LogEntry(
                action_id=uuid4().hex,
                tool="chatgpt_plan",
                policy_decision=(
                    "denied" if outcome in {"denied", "delivery_withheld"} else "allowed"
                ),
                tool_result={"operation": action, "outcome": outcome},
            )
        )
    except (OSError, ValueError):
        logger.warning("Could not record ChatGPT plan audit outcome")


class SubscriptionModelUnavailable(SubscriptionSignInError):
    """The selected registration's current catalog lacks the requested model."""


@dataclass(frozen=True, slots=True)
class SubscriptionCatalog:
    models: tuple[SubscriptionModel, ...]
    saved_model: str | None


@dataclass(frozen=True, slots=True, repr=False)
class ChatGPTPlanSubmission:
    owner_user_id: str
    turn_id: str
    account_id: str
    model: str
    text: str

    @property
    def disclosure_digest(self) -> str:
        """Bind a disclosure approval to this exact owner turn and text."""
        body = encode_subscription_text_request(model=self.model, text=self.text)
        fields = (
            "askrex-chatgpt-plan-disclosure-v1",
            self.owner_user_id,
            self.turn_id,
            self.account_id,
            hashlib.sha256(body).hexdigest(),
        )
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class ChatGPTPlanApproval:
    """An in-process receipt from a trusted desktop disclosure review."""

    disclosure_digest: str = field(repr=False)
    registration: SubscriptionRegistration = field(repr=False)
    selection_generation: str | None = field(repr=False)
    token_generation: str = field(repr=False)
    expires_at_ns: int = field(repr=False)
    _used: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def claim(self) -> bool:
        # Claim the one attempt before checking the monotonic admission deadline.
        return self._used.acquire(blocking=False) and time.monotonic_ns() < self.expires_at_ns


@dataclass(frozen=True, slots=True)
class ChatGPTPlanDecision:
    approval: ChatGPTPlanApproval | None = field(repr=False)
    credits_excluded: bool
    routing_mode: str


async def review_chatgpt_plan_submission(
    store: SubscriptionRegistrationStore,
    submission: ChatGPTPlanSubmission,
    *,
    confirm: Callable[[ChatGPTPlanSubmission], Awaitable[bool]],
    visit_is_current: Callable[[], bool],
) -> ChatGPTPlanApproval | None:
    """Bind trusted desktop confirmation to the exact text and vault selection.

    The caller supplies the native confirmation and live desktop visit check.
    This operation reads local state only and grants no permission to use credits.
    """
    if submission.owner_user_id != store.owner_user_id or not visit_is_current():
        return None
    digest = submission.disclosure_digest
    snapshot = await asyncio.to_thread(store.selection_snapshot)
    selected, generation = snapshot
    if selected is None or not visit_is_current():
        return None
    registration, tokens = selected
    if (
        registration.selection_id != submission.account_id
        or registration.model_slug != submission.model
        or tokens is None
        or not has_plan_permission(tokens.scopes)
    ):
        return None
    if await confirm(submission) is not True or not visit_is_current():
        return None
    expires_at_ns = time.monotonic_ns() + _REVIEW_ADMISSION_WINDOW_NS
    if await asyncio.to_thread(store.selection_snapshot) != snapshot or not visit_is_current():
        return None
    return ChatGPTPlanApproval(
        digest, registration, generation, tokens.generation_digest, expires_at_ns
    )


async def connect_chatgpt_subscription(
    store: SubscriptionRegistrationStore,
    *,
    open_browser: Callable[[str], Awaitable[bool]],
    visit_is_current: Callable[[], bool],
    add: bool = False,
    account_id: str | None = None,
) -> bool:
    """Return whether plan use was granted. Only trusted desktop code may call this.

    The caller must cancel this task when the original authenticated visit ends.
    The visit check must identify that exact visit, even across a return to the
    same owner. The issuer exchange can finish after cancellation, but its worker
    cannot write the vault or activate a provider.
    """
    if not visit_is_current():
        raise SubscriptionSignInError("The Rex desktop visit ended before sign-in")

    previous, generation = store.selection_snapshot()
    registration = previous[0] if previous is not None and not add else None
    if (registration.selection_id if registration is not None else None) != account_id:
        raise SubscriptionSignInError("The selected ChatGPT registration changed before sign-in")
    if add and len(store.account_snapshot()[0]) >= MAX_REGISTRATIONS:
        raise SubscriptionSignInError("Too many saved ChatGPT registrations")
    retained = previous[1] if previous is not None and not add else None

    def check_exchange_authority() -> None:
        # Reading the protected selection can block behind another writer.
        # Check the owner visit again before returning to the dispatch caller.
        if not visit_is_current():
            raise SubscriptionSignInError("The Rex desktop visit ended during sign-in")
        if store.selection_snapshot() != (previous, generation):
            raise SubscriptionSignInError("The ChatGPT connection changed during sign-in")
        if not visit_is_current():
            raise SubscriptionSignInError("The Rex desktop visit ended during sign-in")

    async def open_for_visit(url: str) -> bool:
        try:
            check_exchange_authority()
        except SubscriptionSignInError:
            return False
        return await open_browser(url)

    code = await capture_subscription_code(
        owner_user_id=store.owner_user_id,
        open_browser=open_for_visit,
        client_id=registration.client_id if registration else None,
        expected_subject=registration.subject if registration else None,
        id_token_hint=retained.id_token if retained is not None else None,
    )
    if not visit_is_current() or code.owner_user_id != store.owner_user_id:
        raise SubscriptionSignInError("The Rex desktop visit ended during sign-in")
    verified = await asyncio.to_thread(
        exchange_subscription_code, code, check_before_send=check_exchange_authority
    )
    if verified.owner_user_id != store.owner_user_id or verified.client_id != code.client_id:
        raise SubscriptionSignInError("ChatGPT identity did not match the sign-in attempt")
    store.save_verified(
        client_id=verified.client_id,
        subject=verified.subject,
        tokens=verified.tokens,
        expected=previous,
        visit_is_current=visit_is_current,
        expected_generation=generation,
        email=verified.email,
        add=add,
    )
    return has_plan_permission(verified.tokens.scopes)


def discover_chatgpt_subscription_models(
    store: SubscriptionRegistrationStore,
    *,
    visit_is_current: Callable[[], bool],
    account_id: str | None = None,
    choose_model: str | None = None,
) -> SubscriptionCatalog:
    """Read fresh choices and optionally save an explicit verified model choice."""
    if not visit_is_current():
        raise SubscriptionSignInError("The Rex desktop visit ended before model discovery")
    if choose_model is not None and (
        account_id is None or not MODEL_SLUG_PATTERN.fullmatch(choose_model)
    ):
        raise SubscriptionModelUnavailable("The ChatGPT model selection is invalid")

    def check_visit() -> None:
        if not visit_is_current():
            raise SubscriptionSignInError("The ChatGPT connection changed during model discovery")

    registration, tokens, selection_generation, check_current = _selected_session(
        store, account_id=account_id, check_visit=check_visit
    )
    try:
        models = fetch_subscription_models(tokens, check_current=check_current)
    finally:
        check_current()
    if choose_model is None:
        return SubscriptionCatalog(models, registration.model_slug)
    if all(model.slug != choose_model for model in models):
        raise SubscriptionModelUnavailable("The ChatGPT model is no longer available")
    store.save_model(
        choose_model,
        registration=registration,
        tokens=tokens,
        generation=selection_generation,
        visit_is_current=visit_is_current,
    )
    # The save released the vault lock. A different process can change the
    # saved model or session before this visit reports success.
    check_visit()
    saved = replace(registration, model_slug=choose_model)
    if store.selection_snapshot() != ((saved, tokens), selection_generation):
        raise SubscriptionSignInError("The ChatGPT connection changed after saving the model")
    check_visit()
    return SubscriptionCatalog(models, choose_model)


def _selected_session(
    store: SubscriptionRegistrationStore,
    *,
    account_id: str | None,
    check_visit: Callable[[], None],
    expected_model: str | None = None,
    approval: ChatGPTPlanApproval | None = None,
) -> tuple[SubscriptionRegistration, SubscriptionTokens, str | None, Callable[[], None]]:
    check_visit()
    selected, selection_generation = store.selection_snapshot()
    if selected is None:
        raise SubscriptionSignInError("ChatGPT plan use requires sign-in")
    registration, _ = selected
    if account_id is not None and account_id != registration.selection_id:
        raise SubscriptionSignInError("The selected ChatGPT registration changed")
    if expected_model is not None and registration.model_slug != expected_model:
        raise SubscriptionInferenceError("model_unavailable")
    if approval is not None and (
        registration != approval.registration
        or selection_generation != approval.selection_generation
    ):
        raise SubscriptionSignInError("The reviewed ChatGPT selection changed")

    def refresh(current: SubscriptionTokens) -> SubscriptionTokens:
        # If a rotation has already been sent, the vault still needs to store
        # the returned replacement before the owning visit can be withheld.
        return refresh_subscription_tokens(registration, current, check_before_send=check_visit)

    tokens = store.selected_tokens(
        registration,
        selection_generation,
        refresh,
        reviewed_token_generation=approval.token_generation if approval is not None else None,
    )
    generation = (registration, tokens), selection_generation

    def require_current_generation() -> None:
        check_visit()
        if store.selection_snapshot() != generation:
            raise SubscriptionSignInError("The ChatGPT connection changed during the request")
        check_visit()

    require_current_generation()
    return registration, tokens, selection_generation, require_current_generation


async def execute_desktop_chatgpt_plan_turn(
    store: SubscriptionRegistrationStore,
    *,
    account_id: str,
    model: str,
    text: str,
    confirm_send: Callable[[ChatGPTPlanSubmission], Awaitable[bool]],
    visit_is_current: Callable[[], bool],
    verify_credit_exclusion: Callable[[ChatGPTPlanSubmission], bool],
    read_routing_mode: Callable[[], str],
    deliver: Callable[[ChatGPTPlanSubmission, str], None],
) -> bool:
    """Run one reviewed Plan turn and deliver it through a trusted desktop visit.

    Only a trusted adapter can supply these callbacks. A local-only review is
    insufficient: confirmation must authorize disclosure and the policy must
    independently verify credit exclusion for the current account.
    """
    context = TurnContext.create(
        user_id=store.owner_user_id,
        scope=TurnScope.USER,
        source=TurnSource.ELECTRON,
        device_id=None,
        response_mode=ResponseMode.SCREEN,
        authorization=AuthorizationSnapshotRef("desktop:chatgpt-plan", "owner:exact-text"),
        identity_resolution=IdentityResolution.EXPLICIT,
        timeout_seconds=90,
    )
    submission = ChatGPTPlanSubmission(context.user_id, context.turn_id, account_id, model, text)
    if not visit_is_current():
        raise TurnCancelledError("chatgpt_plan_authority_changed")
    if verify_credit_exclusion(submission) is not True:
        raise TurnCancelledError("chatgpt_plan_credit_policy_unverified")
    approval = await review_chatgpt_plan_submission(
        store, submission, confirm=confirm_send, visit_is_current=visit_is_current
    )
    if approval is None:
        return False

    def read_policy(request: ChatGPTPlanSubmission) -> ChatGPTPlanDecision:
        if request != submission or not visit_is_current():
            return ChatGPTPlanDecision(None, False, "local_only")
        credits_excluded = verify_credit_exclusion(request)
        routing_mode = read_routing_mode() if credits_excluded is True else "local_only"
        return ChatGPTPlanDecision(
            approval if visit_is_current() else None, credits_excluded, routing_mode
        )

    async def execute(events: TurnEventStream) -> None:
        await request_chatgpt_plan_turn(
            store,
            events=events,
            account_id=account_id,
            model=model,
            text=text,
            read_policy=read_policy,
            deliver=lambda reply: deliver(submission, reply),
        )

    await TurnEngine().execute_async(context, execute)
    return True


async def request_chatgpt_plan_turn(
    store: SubscriptionRegistrationStore,
    *,
    events: TurnEventStream,
    account_id: str,
    model: str,
    text: str,
    read_policy: Callable[[ChatGPTPlanSubmission], ChatGPTPlanDecision],
    deliver: Callable[[str], None] | None = None,
) -> str:
    """Serve an explicit desktop text turn under one live policy decision.

    Trusted Core code must return the receipt from the exact approved review,
    verify that credits are excluded for its account, and read canonical
    routing in the same policy check. This path accepts only the submitted text.
    """
    from rex.actions.dispatcher import ActionResult
    from rex.agents.invocation import current_agent_invocation
    from rex.response.builder import ResponseBuilder
    from rex.response.conversational import classify_non_factual_request
    from rex.response.validation import validate_model_output

    turn = events.context
    if (
        turn.source is not TurnSource.ELECTRON
        or turn.response_mode is not ResponseMode.SCREEN
        or turn.scope is not TurnScope.USER
        or turn.identity_resolution is not IdentityResolution.EXPLICIT
        or turn.user_id != store.owner_user_id
        or current_turn_cancellation() is not turn.cancellation
        or current_agent_invocation() is not None
        or not account_id
    ):
        raise PermissionError("ChatGPT plan use requires an explicit desktop owner turn")

    submission = ChatGPTPlanSubmission(turn.user_id, turn.turn_id, account_id, model, text)
    expected_disclosure: str | None = None
    expected_approval: ChatGPTPlanApproval | None = None

    def check_deadline() -> None:
        turn.cancellation.raise_if_cancelled()
        if (
            turn.deadline_monotonic_ns is not None
            and time.monotonic_ns() >= turn.deadline_monotonic_ns
        ):
            turn.cancellation.cancel("chatgpt_plan_deadline")
        turn.cancellation.raise_if_cancelled()

    def check_visit() -> ChatGPTPlanDecision:
        check_deadline()
        try:
            decision = read_policy(submission)
        except Exception:
            logger.warning("ChatGPT plan send policy could not be read")
            decision = None
        check_deadline()
        if not isinstance(decision, ChatGPTPlanDecision):
            reason = "chatgpt_plan_policy_unavailable"
        elif (
            expected_disclosure is None
            or not isinstance(decision.approval, ChatGPTPlanApproval)
            or decision.approval.disclosure_digest != expected_disclosure
            or (expected_approval is not None and decision.approval is not expected_approval)
        ):
            reason = "chatgpt_plan_authority_changed"
        elif decision.credits_excluded is not True:
            reason = "chatgpt_plan_credit_policy_unverified"
        else:
            return decision
        turn.cancellation.cancel(reason)
        raise TurnCancelledError(turn.cancellation.reason or reason)

    def select_route(decision: ChatGPTPlanDecision) -> ProviderRouteSelection:
        route = ModelRouter.select_chatgpt_plan(model, routing_mode=decision.routing_mode)
        check_deadline()
        if not route.provider:
            raise SubscriptionInferenceError("cloud_route_denied")
        return route

    def check_route() -> None:
        select_route(check_visit())

    def request(model: str, approval: ChatGPTPlanApproval) -> tuple[str, Callable[[], None]]:
        _, tokens, _, check_current = _selected_session(
            store,
            account_id=account_id,
            check_visit=check_route,
            expected_model=model,
            approval=approval,
        )
        try:
            available = fetch_subscription_models(tokens, check_current=check_current)
        finally:
            check_current()
        if all(item.slug != model for item in available):
            raise SubscriptionInferenceError("model_unavailable")
        answer = request_subscription_text(
            tokens, model=model, text=text, check_current=check_current
        )
        check_current()
        return answer, check_current

    outcome = "failed"
    try:
        try:
            check_deadline()
            expected_disclosure = submission.disclosure_digest
            decision = check_visit()
            expected_approval = decision.approval
            assert expected_approval is not None
            route = select_route(decision)
            if not expected_approval.claim():
                turn.cancellation.cancel("chatgpt_plan_authority_changed")
                turn.cancellation.raise_if_cancelled()
            events.emit(
                EventKind.ROUTE_PROGRESS, {"stage": route.evidence[0], "provider": route.provider}
            )
            answer, check_current = await await_with_cancellation(
                asyncio.to_thread(request, route.model, expected_approval)
            )
            check_current()
        except SubscriptionSignInError as exc:
            if expected_disclosure is None:
                check_deadline()
            else:
                check_visit()
            code = (
                exc.code
                if isinstance(exc, SubscriptionInferenceError)
                else "connection_unavailable"
            )
            if code == "cloud_route_denied":
                outcome = "denied"
            events.emit(
                EventKind.MODEL_PROGRESS, {"provider": CHATGPT_PLAN_PROVIDER, "outcome": code}
            )
            raise
        check_visit()
        events.emit(
            EventKind.MODEL_PROGRESS, {"provider": CHATGPT_PLAN_PROVIDER, "outcome": "completed"}
        )
        validation = validate_model_output(answer)
        if not validation.valid:
            events.emit(
                EventKind.RESPONSE_PROGRESS,
                {
                    "stage": "output_validation",
                    "status": "model_failure",
                    "reason": validation.reason,
                },
            )
            raise SubscriptionInferenceError("invalid_response")
        response = ResponseBuilder().build(
            ActionResult(
                success=True,
                response=answer,
                model_generated=True,
                model_response_kind=classify_non_factual_request(text),
            ),
            None,
            user_id=turn.user_id,
        )
        check_current()
        outcome = "evidence_unavailable" if response.evidence_errors else "completed"
        events.emit(EventKind.RESPONSE_PROGRESS, {"stage": "response_builder", "status": outcome})
    except (TurnCancelledError, asyncio.CancelledError):
        outcome = "cancelled"
        raise
    finally:
        record_chatgpt_plan_outcome(turn.user_id, "text_turn", outcome)

    # The audit write can block while consent or the selected account changes.
    try:
        check_current()
        if deliver is not None:
            deliver(response.text)
    except Exception:
        record_chatgpt_plan_outcome(turn.user_id, "text_turn", "delivery_withheld")
        raise
    return response.text
