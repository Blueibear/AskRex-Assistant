"""Typed, truthful execution lifecycle for local and OpenClaw tools."""

from __future__ import annotations

import concurrent.futures
import hashlib
import inspect
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable
from contextvars import copy_context
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Literal, Protocol

from rex.actions.lifecycle import lifecycle_from_legacy_status, render_action_outcome
from rex.agents.invocation import current_agent_invocation
from rex.audit import LogEntry, get_audit_logger
from rex.identity import validate_user_id
from rex.runtime.cancellation import TurnCancelledError, current_turn_cancellation
from rex.runtime.flight_recorder import record_tool_verification
from rex.tools.protocol import ToolResult
from rex.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

_TRANSIENT_TYPES = (
    TimeoutError,
    ConnectionError,
    ConnectionResetError,
    ConnectionRefusedError,
    ConnectionAbortedError,
    OSError,
)


def _is_transient_error(exc: BaseException) -> bool:
    """Return whether a read-only tool failure is safe to retry once."""
    if isinstance(exc, _TRANSIENT_TYPES):
        return True
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int) and status >= 500:
        return True
    return bool(getattr(exc, "is_transient", False))


def _is_auth_error(exc: BaseException) -> bool:
    """Return whether a failure is authentication or authorization related."""
    if isinstance(exc, PermissionError):
        return True
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int) and status in (401, 403):
        return True
    return bool(getattr(exc, "auth_error", False))


def _is_speculative(context: dict[str, Any]) -> bool:
    """Return whether this execution is a discardable speculative read.

    Speculative callers must explicitly stamp the context.  That marker also
    makes the lifecycle's diagnostic boundary metadata-only: an exception can
    contain the private input or provider response that caused it.
    """
    return bool(context.get("speculative"))


class ToolOperation(StrEnum):
    READ = "read"
    MUTATION = "mutation"


class ToolRisk(StrEnum):
    SAFE = "safe"
    SENSITIVE = "sensitive"
    PROHIBITED = "prohibited"


class ToolOutcome(StrEnum):
    COMPLETED = "completed"
    VERIFIED = "verified"
    ATTEMPTED_UNVERIFIED = "attempted_unverified"
    CONFIRMATION_REQUIRED = "confirmation_required"
    DENIED = "denied"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


class ExecutableTool(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def handler(self) -> Callable[..., Any]: ...

    @property
    def operation(self) -> Literal["read", "mutation"]: ...

    @property
    def risk(self) -> Literal["safe", "sensitive", "prohibited"]: ...

    @property
    def requires_identity(self) -> bool: ...

    @property
    def required_args(self) -> tuple[str, ...]: ...

    @property
    def verifier(self) -> Callable[[dict[str, Any], Any], bool] | None: ...


@dataclass(frozen=True)
class ToolExecutionRequest:
    name: str
    args: dict[str, Any]
    context: dict[str, Any]
    request_id: str


_dedupe_lock = threading.Lock()
_dedupe_results: dict[tuple[str, str, str], tuple[str, ToolResult]] = {}


def _fingerprint(args: dict[str, Any]) -> str:
    encoded = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _verify(
    verifier: Callable[[dict[str, Any], Any], bool], args: dict[str, Any], output: Any
) -> bool:
    record_tool_verification("started")
    try:
        verified = bool(verifier(args, output))
    except Exception:
        record_tool_verification("failed")
        raise
    record_tool_verification("verified" if verified else "unverified")
    return verified


class _AgentToolDenied(PermissionError):
    pass


class _ReviewedToolDenied(PermissionError):
    pass


class ToolExecutionLifecycle:
    """Run the ordered availability-to-audit contract for one registered tool."""

    def execute(
        self,
        tool: ExecutableTool,
        args: dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        timeout_seconds: float = 10.0,
        available: bool = True,
        runtime_config: Any = None,
        agent_registry: ToolRegistry | None = None,
        before_read: Callable[[], None] | None = None,
        registration_is_current: Callable[[], bool] | None = None,
        effect_admission: Callable[[], bool] | None = None,
        agent_plan_step: str | None = None,
    ) -> ToolResult:
        agent = current_agent_invocation()
        ambient = dict(context or {})
        if agent is not None:
            # Execution metadata must come from the trusted run and lifecycle.
            spoofed_metadata = set(ambient) - {"user_id"} or any(
                key.startswith("_") or key in {"user_id", "context", "confirmed"} for key in args
            )
            if spoofed_metadata or ambient.get("user_id") != agent.turn.user_id:
                return ToolResult(
                    success=False, status="denied", error="Invalid agent tool context"
                )
            ambient = {"user_id": agent.turn.user_id}
        operation = ToolOperation(tool.operation)
        risk = ToolRisk(tool.risk)
        if agent_plan_step is not None:
            if (
                agent is None
                or not agent.has_authenticated_desktop_visit
                or operation is not ToolOperation.READ
                or risk is not ToolRisk.SAFE
                or registration_is_current is None
                or not isinstance(agent_plan_step, str)
                or re.fullmatch(r"[a-z][a-z0-9_]{0,31}", agent_plan_step) is None
            ):
                return ToolResult(success=False, status="denied", error="Invalid agent plan step")
            ambient["plan_id"] = agent.run.run_id
            ambient["request_id"] = f"{agent.run.run_id}:{agent_plan_step}"
        request_id = str(
            ambient.get("request_id") or args.get("_request_id") or f"tool_{uuid.uuid4().hex}"
        )
        request = ToolExecutionRequest(tool.name, dict(args), ambient, request_id)
        started = time.monotonic()
        stages: list[str] = ["capability_availability"]
        handler = tool.handler
        verifier = tool.verifier
        if before_read is not None and (operation != ToolOperation.READ or risk != ToolRisk.SAFE):
            return ToolResult(success=False, status="denied", error="Reviewed reads only")
        cancellation = current_turn_cancellation()
        if cancellation is not None:
            cancellation.raise_if_cancelled()

        if tool.name.startswith("mcp:"):
            return self._finish(
                request,
                ToolOutcome.UNAVAILABLE,
                risk,
                stages,
                started,
                error="MCP tool execution requires an isolated, policy-bound adapter.",
            )

        if not available:
            required_config = tuple(getattr(tool, "requires_config", ()) or ())
            missing_config = tuple(
                key
                for key in required_config
                if runtime_config is None
                or not (
                    runtime_config.get(key)
                    if isinstance(runtime_config, dict)
                    else getattr(runtime_config, key, None)
                )
            )
            next_action = (
                f" Required Rex config key(s): {', '.join(missing_config)}. "
                "Configure them through the existing settings/credential source, then retry."
                if missing_config
                else " Enable or configure the tool, then retry."
            )
            return self._finish(
                request,
                ToolOutcome.UNAVAILABLE,
                risk,
                stages,
                started,
                error=f"Tool is not configured.{next_action}",
            )

        stages.append("argument_validation")
        missing = [name for name in tool.required_args if args.get(name) in (None, "")]
        if missing:
            return self._finish(
                request,
                ToolOutcome.DENIED,
                risk,
                stages,
                started,
                error=(
                    f"Missing required arguments: {', '.join(missing)}. "
                    "Provide the missing value(s), then retry."
                ),
            )

        user_id = ""
        stages.append("identity_validation")
        if agent is not None or tool.requires_identity or operation == ToolOperation.MUTATION:
            candidate = ambient.get("user_id") or ambient.get("user") or args.get("_user_id")
            try:
                user_id = validate_user_id(str(candidate or ""))
            except ValueError:
                return self._finish(
                    request,
                    ToolOutcome.DENIED,
                    risk,
                    stages,
                    started,
                    error="A valid user identity is required",
                )

        stages.extend(("permission_evaluation", "risk_classification"))
        permitted_users = ambient.get("permitted_users")
        if permitted_users is not None and user_id not in set(permitted_users):
            return self._finish(
                request,
                ToolOutcome.DENIED,
                risk,
                stages,
                started,
                error=(
                    "User is not permitted to execute this tool. Ask an administrator to grant "
                    "access to this Rex profile, then retry."
                ),
            )

        required_permissions = set(getattr(tool, "required_permissions", ()) or ())
        if required_permissions:
            raw_permissions = ambient.get("granted_permissions")
            if raw_permissions is None:
                try:
                    from rex.mobile_api.action_context import (
                        current_mobile_action_context,
                    )  # noqa: PLC0415

                    mobile_context = current_mobile_action_context()
                except Exception:
                    mobile_context = None
                if mobile_context is not None:
                    raw_permissions = mobile_context.permissions
                elif user_id:
                    try:
                        from rex.permissions import get_permissions  # noqa: PLC0415

                        raw_permissions = get_permissions(user_id)
                    except Exception:
                        if agent is None:
                            logger.exception(
                                "tool_execution: failed to resolve permissions for user %r", user_id
                            )
                        else:
                            logger.warning("tool_execution: agent permission lookup failed")
                        raw_permissions = ()
            granted_permissions = set(raw_permissions or ())
            missing_permissions = required_permissions - granted_permissions
            if "admin" not in granted_permissions and missing_permissions:
                return self._finish(
                    request,
                    ToolOutcome.DENIED,
                    risk,
                    stages,
                    started,
                    error=(
                        "Required user permission is not granted. Ask an administrator to grant "
                        f"{', '.join(sorted(missing_permissions))} to this Rex profile, then retry."
                    ),
                )

        if risk == ToolRisk.PROHIBITED:
            return self._finish(
                request,
                ToolOutcome.DENIED,
                risk,
                stages,
                started,
                error="Tool policy prohibits this operation",
            )

        stages.append("confirmation")
        if risk == ToolRisk.SENSITIVE and not ambient.get("confirmed"):
            return self._finish(request, ToolOutcome.CONFIRMATION_REQUIRED, risk, stages, started)

        dedupe_key = (user_id, tool.name, request_id)
        args_fingerprint = _fingerprint(args)

        def cancelled_mutation_result() -> ToolResult:
            result = self._finish(
                request,
                ToolOutcome.ATTEMPTED_UNVERIFIED,
                risk,
                stages,
                started,
                error="Cancellation observed after a possible write; outcome is unverified",
            )
            with _dedupe_lock:
                _dedupe_results[dedupe_key] = (args_fingerprint, result)
            return result

        if operation == ToolOperation.MUTATION:
            with _dedupe_lock:
                prior = _dedupe_results.get(dedupe_key)
            if prior is not None:
                if prior[0] != args_fingerprint:
                    return self._finish(
                        request,
                        ToolOutcome.DENIED,
                        risk,
                        stages,
                        started,
                        error="request_id was already used with different arguments",
                    )
                return prior[1]

        stages.append("execution")
        handler_args = dict(args)
        handler_context = {**ambient, "request_id": request_id}
        if agent is not None:
            handler_context.pop("plan_id", None)
        if user_id:
            handler_context["user_id"] = user_id
        signature = inspect.signature(handler)
        accepts_kwargs = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        )
        if "context" in signature.parameters or accepts_kwargs:
            handler_args.setdefault("context", handler_context)
        if user_id and ("_user_id" in signature.parameters or accepts_kwargs):
            handler_args.setdefault("_user_id", user_id)
        if ambient.get("confirmed") and ("confirmed" in signature.parameters or accepts_kwargs):
            handler_args.setdefault("confirmed", True)
        if runtime_config is not None and "_runtime_config" in signature.parameters:
            handler_args.setdefault("_runtime_config", runtime_config)

        admitted = False
        # Only the first-party timer handler may see the pending spoken names
        # and exact record IDs. Other worker handlers keep their existing context.
        timer_selection = None
        if tool.name == "timekeeping_manage":
            from rex.timekeeping.tools import timekeeping_manage
            from rex.timekeeping.voice_selection import current_voice_timer_selection

            if handler is timekeeping_manage:
                timer_selection = current_voice_timer_selection.get()

        def check_tool_deadline(deadline: float) -> None:
            if time.monotonic() >= deadline:
                raise concurrent.futures.TimeoutError

        reviewed = before_read is not None or registration_is_current is not None

        def invoke(deadline: float) -> Any:
            nonlocal admitted
            if before_read is not None:
                before_read()
            if registration_is_current is not None and registration_is_current() is not True:
                raise _ReviewedToolDenied("Reviewed tool changed")
            if reviewed:
                if cancellation is not None:
                    cancellation.raise_if_cancelled()
                if time.monotonic() >= deadline:
                    raise _ReviewedToolDenied("Reviewed tool deadline passed")
            if effect_admission is not None and not admitted:
                # A single-use approval is consumed at the effect boundary, once
                # per request; a bounded read retry reuses the same admission.
                # The handler has not run, so any refusal here is a denial.
                if time.monotonic() >= deadline:
                    raise _ReviewedToolDenied("Reviewed tool deadline passed")
                try:
                    allowed = effect_admission() is True
                except Exception:
                    allowed = False
                if not allowed:
                    raise _ReviewedToolDenied("The exact approval is not valid")
                admitted = True
            if agent is not None:
                agent.turn.cancellation.raise_if_cancelled()
                check_tool_deadline(deadline)
                if reviewed or effect_admission is not None:
                    # A review can wait on live policy after the action is journaled.
                    allowed = agent.allows_tool(agent_registry, tool, user_id=user_id)
                    agent.turn.cancellation.raise_if_cancelled()
                    check_tool_deadline(deadline)
                    if not allowed:
                        raise _AgentToolDenied
            if timer_selection is not None:
                from rex.timekeeping.voice_selection import voice_timer_selection

                if cancellation is not None:
                    cancellation.raise_if_cancelled()
                with voice_timer_selection(timer_selection):
                    return handler(**handler_args)
            return handler(**handler_args)

        def run_agent_tool(deadline: float) -> Any:
            assert agent is not None
            allowed = agent.admit_tool_attempt(
                agent_registry,
                tool,
                user_id=user_id,
                action_id=request_id,
                check_tool_deadline=lambda: check_tool_deadline(deadline),
            )
            agent.turn.cancellation.raise_if_cancelled()
            check_tool_deadline(deadline)
            if not allowed:
                raise _AgentToolDenied
            return invoke(deadline)

        max_read_retries = agent.max_read_retries if agent is not None else 1
        attempts = 1 + max_read_retries if operation == ToolOperation.READ else 1
        normalized = None
        for attempt in range(attempts):
            if cancellation is not None:
                cancellation.raise_if_cancelled()
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            if agent is None:
                deadline = time.monotonic() + timeout_seconds
                future = executor.submit(invoke, deadline)
            else:
                deadline = time.monotonic() + min(timeout_seconds, agent.remaining_seconds())
                future = executor.submit(copy_context().run, run_agent_tool, deadline)
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise concurrent.futures.TimeoutError
                    done, _ = concurrent.futures.wait((future,), timeout=min(0.05, remaining))
                    if cancellation is not None and cancellation.cancelled:
                        future.cancel()
                        if operation == ToolOperation.MUTATION:
                            return cancelled_mutation_result()
                        cancellation.raise_if_cancelled()
                    if not done:
                        continue
                    # A completed handler can itself raise TimeoutError. Poll only
                    # for completion so that error follows the execution timeout path.
                    output = future.result()
                    if agent is not None:
                        check_tool_deadline(deadline)
                        agent.turn.cancellation.raise_if_cancelled()
                        normalized = self._normalize_handler_result(output)
                        check_tool_deadline(deadline)
                        agent.check_current()
                        check_tool_deadline(deadline)
                        if not agent.allows_tool(agent_registry, tool, user_id=user_id):
                            raise _AgentToolDenied
                        check_tool_deadline(deadline)
                    if cancellation is not None and cancellation.cancelled:
                        if operation == ToolOperation.MUTATION:
                            return cancelled_mutation_result()
                        cancellation.raise_if_cancelled()
                    break
                break
            except _AgentToolDenied:
                return self._finish(
                    request,
                    ToolOutcome.DENIED,
                    risk,
                    stages,
                    started,
                    error="Agent tool policy or budget denied dispatch",
                )
            except _ReviewedToolDenied as exc:
                stages.remove("execution")
                return self._finish(
                    request, ToolOutcome.DENIED, risk, stages, started, error=str(exc)
                )
            except concurrent.futures.TimeoutError:
                future.cancel()
                if agent is not None and agent.remaining_seconds() <= 0:
                    agent.turn.cancellation.cancel("agent_deadline_exceeded")
                    agent.turn.cancellation.raise_if_cancelled()
                outcome = (
                    ToolOutcome.ATTEMPTED_UNVERIFIED
                    if operation == ToolOperation.MUTATION
                    else ToolOutcome.FAILED
                )
                result = self._finish(
                    request,
                    outcome,
                    risk,
                    stages,
                    started,
                    error=(
                        "Execution timed out after a possible write"
                        if operation == ToolOperation.MUTATION
                        else "Execution timed out"
                    ),
                )
                if operation == ToolOperation.MUTATION:
                    with _dedupe_lock:
                        _dedupe_results[dedupe_key] = (args_fingerprint, result)
                return result
            except TurnCancelledError:
                future.cancel()
                if operation == ToolOperation.MUTATION:
                    return cancelled_mutation_result()
                raise
            except Exception as exc:
                if cancellation is not None and cancellation.cancelled:
                    future.cancel()
                    if operation == ToolOperation.MUTATION:
                        return cancelled_mutation_result()
                    cancellation.raise_if_cancelled()
                if operation == ToolOperation.MUTATION and bool(
                    getattr(exc, "outcome_unknown", False)
                ):
                    stages.extend(("normalized_result", "independent_verification"))
                    verified = False
                    unknown_detail = (
                        "The remote mutation may have been dispatched, but its outcome is "
                        "unknown after a transport failure."
                    )
                    if verifier is not None:
                        try:
                            verified = _verify(verifier, args, None)
                        except Exception as verify_exc:
                            unknown_detail = (
                                "Verification failed after an uncertain remote outcome: "
                                f"{verify_exc}"
                            )
                    outcome = ToolOutcome.VERIFIED if verified else ToolOutcome.ATTEMPTED_UNVERIFIED
                    stages.append("truthful_response")
                    result = self._finish(
                        request,
                        outcome,
                        risk,
                        stages,
                        started,
                        detail=None if verified else unknown_detail,
                    )
                    with _dedupe_lock:
                        _dedupe_results[dedupe_key] = (args_fingerprint, result)
                    return result
                if (
                    operation == ToolOperation.READ
                    and attempt + 1 < attempts
                    and _is_transient_error(exc)
                    and not _is_auth_error(exc)
                ):
                    if agent is not None or _is_speculative(request.context):
                        logger.debug(
                            "tool_execution: %r transient bounded read failure; "
                            "retrying once (%s)",
                            tool.name,
                            type(exc).__name__,
                        )
                    else:
                        logger.debug(
                            "tool_execution: %r transient read failure; retrying once: %s",
                            tool.name,
                            exc,
                        )
                    continue
                if agent is not None or _is_speculative(request.context):
                    return self._finish(
                        request,
                        ToolOutcome.FAILED,
                        risk,
                        stages,
                        started,
                        error=(
                            "Tool read failed" if agent is not None else "Speculative read failed"
                        ),
                        error_type=type(exc).__name__,
                    )
                return self._finish(
                    request, ToolOutcome.FAILED, risk, stages, started, error=str(exc)
                )
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

        stages.append("normalized_result")
        if agent is None:
            normalized = self._normalize_handler_result(output)
        stages.append("independent_verification")
        if operation == ToolOperation.READ and normalized and normalized[0] == ToolOutcome.VERIFIED:
            # A read handler's status is part of its output, without independent evidence.
            normalized = None
        positive_mutation_claim = (
            operation == ToolOperation.MUTATION
            and normalized is not None
            and normalized[0] in {ToolOutcome.COMPLETED, ToolOutcome.VERIFIED}
        )
        if normalized is not None and not positive_mutation_claim:
            outcome, detail = normalized
        elif operation == ToolOperation.READ:
            outcome, detail = ToolOutcome.COMPLETED, None
        elif verifier is None:
            outcome = ToolOutcome.ATTEMPTED_UNVERIFIED
            detail = (
                f"Tool reported: {output}. The mutation was attempted, "
                "but the result was not independently verified."
            )
        else:
            try:
                verified = _verify(verifier, args, output)
            except Exception as exc:
                verified = False
                detail = f"Verification failed: {exc}"
            else:
                detail = None
            outcome = ToolOutcome.VERIFIED if verified else ToolOutcome.ATTEMPTED_UNVERIFIED

        if (
            agent is not None or _is_speculative(request.context)
        ) and outcome == ToolOutcome.FAILED:
            # A tool can report a provider error as structured output.  Treat
            # it exactly like an exception so no private response text crosses
            # the speculative diagnostic/audit boundary.
            detail = "Tool read failed" if agent is not None else "Speculative read failed"

        stages.append("truthful_response")
        result = self._finish(
            request,
            outcome,
            risk,
            stages,
            started,
            output=output,
            detail=detail,
        )
        if agent is not None:
            agent.turn.cancellation.raise_if_cancelled()
            allowed = False
            if time.monotonic() < deadline:
                try:
                    allowed = agent.allows_tool(agent_registry, tool, user_id=user_id)
                except TurnCancelledError:
                    raise
                except Exception:
                    logger.warning("Agent tool result authority could not be checked")
            agent.turn.cancellation.raise_if_cancelled()
            expired = time.monotonic() >= deadline
            if expired or not allowed:
                # Preserve the recorded outcome and withhold the handler's content.
                blocked_status = ToolOutcome.FAILED if expired else ToolOutcome.DENIED
                error = (
                    "Tool result arrived after its deadline"
                    if expired
                    else "Agent tool result is no longer authorized"
                )
                withheld = lifecycle_from_legacy_status(
                    blocked_status.value, action_id=request_id, plan_id=ambient.get("plan_id")
                )
                return replace(
                    result,
                    success=False,
                    output=None,
                    error=error,
                    status=blocked_status.value,
                    detail=render_action_outcome(withheld, request.name, detail=error),
                    lifecycle=withheld,
                )
        if operation == ToolOperation.MUTATION:
            with _dedupe_lock:
                _dedupe_results[dedupe_key] = (args_fingerprint, result)
        return result

    @staticmethod
    def _normalize_handler_result(output: Any) -> tuple[ToolOutcome, str | None] | None:
        if isinstance(output, str) and output.startswith("["):
            if "not configured" in output.lower():
                return ToolOutcome.UNAVAILABLE, output
            if "error" in output.lower():
                return ToolOutcome.FAILED, output
        if not isinstance(output, dict):
            return None
        if output.get("requires_confirmation") is True:
            return ToolOutcome.CONFIRMATION_REQUIRED, str(
                output.get("message") or "Explicit confirmation is required"
            )
        if output.get("ok") is False or output.get("success") is False or output.get("error"):
            return ToolOutcome.FAILED, str(output.get("error") or output.get("message") or "failed")
        raw_status = output.get("status")
        if raw_status not in {item.value for item in ToolOutcome}:
            return None
        return ToolOutcome(str(raw_status)), str(
            output.get("detail") or output.get("message") or ""
        )

    def _finish(
        self,
        request: ToolExecutionRequest,
        outcome: ToolOutcome,
        risk: ToolRisk,
        stages: list[str],
        started: float,
        *,
        output: Any = None,
        detail: str | None = None,
        error: str | None = None,
        error_type: str | None = None,
    ) -> ToolResult:
        stages.append("audit_recording")
        plan_id = request.context.get("plan_id") or request.context.get("task_id")
        lifecycle = lifecycle_from_legacy_status(
            outcome.value,
            action_id=request.request_id,
            plan_id=str(plan_id) if plan_id else None,
        )
        rendered = render_action_outcome(
            lifecycle,
            request.name,
            detail=detail or error,
        )
        result = ToolResult(
            success=lifecycle.success,
            output=output,
            error=error,
            status=outcome.value,
            detail=rendered,
            request_id=request.request_id,
            risk=risk.value,
            stages=tuple(stages),
            lifecycle=lifecycle,
        )
        agent = current_agent_invocation()
        agent_active = agent is not None
        if agent is not None and "execution" in stages:
            try:
                agent.record_action_outcome(lifecycle)
            except Exception:
                logger.warning("Agent action outcome could not be recorded")
        try:
            get_audit_logger().log(
                LogEntry(
                    action_id=request.request_id,
                    task_id=str(plan_id) if plan_id else None,
                    tool=request.name,
                    tool_call_args=(
                        {}
                        if agent_active
                        else {
                            "argument_names": sorted(request.args),
                            "arguments_hash": _fingerprint(request.args),
                        }
                    ),
                    policy_decision=(
                        "denied"
                        if outcome in {ToolOutcome.DENIED, ToolOutcome.UNAVAILABLE}
                        else "allowed"
                    ),
                    tool_result={
                        "status": result.status,
                        "success": result.success,
                        "risk": result.risk,
                        "lifecycle": lifecycle.to_dict(),
                        **({"error_type": error_type} if error_type is not None else {}),
                    },
                    error=error,
                    requested_by=(
                        ""
                        if agent_active
                        else str(
                            request.context.get("user_id") or request.context.get("user") or ""
                        )
                    ),
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            )
        except Exception:
            logger.exception("Tool audit recording failed for %s", request.name)
        return result


__all__ = [
    "ToolExecutionLifecycle",
    "ToolExecutionRequest",
    "ToolOperation",
    "ToolOutcome",
    "ToolRisk",
]
