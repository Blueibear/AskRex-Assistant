"""The explicit desktop pilot for local typed plans."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rex.actions.typed_plan import StepStatus, ToolSpec, TypedPlanResult
from rex.actions.typed_plan_service import (
    MAX_OBJECTIVE_CHARS,
    PlanRunStatus,
    resume_typed_plan,
    run_typed_plan,
)
from rex.agents.invocation import current_agent_invocation
from rex.config import AppConfig
from rex.identity import get_desktop_owner_snapshot
from rex.llm_client import LanguageModel
from rex.model_router import ModelRouter
from rex.permissions import get_permissions
from rex.runtime.events import EventKind, EventObserver, TurnEventStream
from rex.runtime.foreground import foreground_to_thread
from rex.runtime.invocation import current_turn_invocation
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.runtime.turn_engine import TurnEngine
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.execution import ToolOperation
from rex.tools.protocol import ToolResult
from rex.tools.registry import Tool, get_default_registry
from rex.tools.windows_diagnostics import get_cpu_usage, get_memory_usage
from rex.tools.windows_settings import VolumeSuccessContract, set_volume, verify_volume_mutation

_READS = {
    "get_cpu_usage": (get_cpu_usage, "usage_percent", "CPU usage"),
    "get_memory_usage": (get_memory_usage, "percent", "Memory usage"),
}
_VOLUME_TOOL = "set_volume"
_WINDOWS = sys.platform == "win32"
_HISTORY_COMMAND = "history"
_RESUME_COMMAND = "resume"


def _valid_volume_args(args: Mapping[str, object]) -> bool:
    level = args.get("level")
    return set(args) == {"level"} and type(level) is int and 0 <= level <= 100


def _volume_success_contract(name: str, args: Mapping[str, Any]) -> Mapping[str, str | int] | None:
    if name == _VOLUME_TOOL and _valid_volume_args(args):
        return VolumeSuccessContract(args["level"]).preview()
    return None


def desktop_plan_objective(message: str) -> str | None:
    """Recognize only the explicit command token."""
    parts = message.split(maxsplit=1)
    if parts and parts[0] == "/plan":
        return parts[1].strip() if len(parts) == 2 else ""
    return None


def desktop_plan_visit(owner: str, epoch: object) -> Callable[[], bool]:
    """Bind the bridge request to the selection captured by Electron main."""
    expected = (owner, epoch) if isinstance(epoch, str) and epoch else None

    def is_current() -> bool:
        return expected is not None and get_desktop_owner_snapshot() == expected

    return is_current


def _report(result: TypedPlanResult) -> str:
    lines = [f"Plan {result.outcome.value.replace('_', ' ')}."]
    if result.revalidated_reads:
        lines.append("Rechecked the remaining plan using current observations.")
    for step in result.steps:
        if step.tool == _VOLUME_TOOL:
            if step.status is StepStatus.VERIFIED:
                record = result.graph_result.records[
                    result.plan_id + ":" + step.step_id
                ].tool_result
                output = record.output if record is not None else None
                volume = output.get("volume") if isinstance(output, dict) else None
                if type(volume) is int and 0 <= volume <= 100:
                    lines.append(f"System volume verified at {volume}%.")
                    continue
            lines.append(f"System volume: {step.status.value.replace('_', ' ')}.")
            if step.prior_verified_write:
                lines.append("An earlier system volume change was verified.")
            continue
        _, field, label = _READS[step.tool]
        if step.status is not StepStatus.COMPLETED:
            lines.append(f"{label}: {step.status.value.replace('_', ' ')}.")
            continue
        tool_result = result.graph_result.records[result.plan_id + ":" + step.step_id].tool_result
        output = tool_result.output if tool_result is not None else None
        value = output.get(field) if isinstance(output, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
            lines.append(f"{label}: {value:g}%.")
        else:
            lines.append(f"{label}: reading unavailable.")
    return "\n".join(lines)


async def run_desktop_plan(
    objective: str,
    *,
    owner: str,
    settings: AppConfig,
    is_current: Callable[[], bool],
    event_observer: EventObserver | None = None,
) -> str:
    """Admit the explicit command without loading a normal chat session."""
    invocation = current_turn_invocation()
    if invocation.source is not TurnSource.ELECTRON or current_agent_invocation() is not None:
        raise PermissionError("A current desktop session is required")
    context = TurnContext.create(
        user_id=owner,
        scope=TurnScope.USER,
        source=invocation.source,
        device_id=invocation.device_id,
        response_mode=ResponseMode.SCREEN,
        authorization=AuthorizationSnapshotRef("rex-policy:desktop-plan", "rex-permissions:live"),
    )
    return await TurnEngine().execute_async(
        context,
        lambda events: _run(events, objective, settings, is_current),
        on_event=event_observer,
    )


async def _run(
    events: TurnEventStream, objective: str, settings: AppConfig, is_current: Callable[[], bool]
) -> str:
    context = events.context

    def require_current() -> None:
        if is_current() is not True:
            context.cancellation.cancel("desktop_visit_ended")
        context.cancellation.raise_if_cancelled()

    require_current()
    if settings.typed_plans_enabled is not True:
        return "Typed plans are turned off."
    if objective == _HISTORY_COMMAND:
        return "Use /plan history in the Windows desktop app to see recorded plan outcomes."
    if objective.split(maxsplit=1)[:1] == [_RESUME_COMMAND]:
        return "Use /plan resume in the Windows desktop app to continue a recorded plan."
    if not objective or len(objective) > MAX_OBJECTIVE_CHARS:
        return "Describe a CPU or memory check in up to 512 characters after /plan."
    route = ModelRouter.select_typed_plan_local(
        settings.llm_provider, settings.llm_model, routing_mode=settings.llm_routing_mode
    )
    if not route.provider or not Path(route.model).is_dir():
        return "Typed plans require a configured local Transformers model folder."
    events.emit(EventKind.ROUTE_PROGRESS, {"stage": route.evidence[0]})
    plan = await foreground_to_thread(
        _plan, context.user_id, objective, settings, route, require_current
    )
    require_current()
    events.emit(EventKind.ACTION_PROGRESS, {"stage": "typed_plan", "status": plan.status.value})
    return _final_reply(plan, context.user_id, require_current)


def run_core_desktop_plan(
    context: TurnContext,
    *,
    objective: str,
    settings: AppConfig,
    confirm: Callable[[str], object],
    is_current_visit: Callable[[], bool],
) -> str:
    """Run the pilot inside resident Core for one current desktop visit.

    Steps that need confirmation require an exact, single-use approval from the
    owner's ledger, issued only through *confirm* on the current visit. The
    only reviewed mutation is a single Windows master volume adjustment.
    """
    from rex.actions.plan_approvals import (  # noqa: PLC0415
        PlanActionReview,
        PlanApprovalLedger,
        default_plan_approval_path,
        owner_review_resolver,
    )
    from rex.actions.plan_journal import (  # noqa: PLC0415
        PlanJournal,
        PlanJournalPathError,
        default_journal_path,
        resolve_recent_plan_reference,
    )
    from rex.runtime.cancellation import turn_cancellation_scope  # noqa: PLC0415

    if (
        context.source is not TurnSource.ELECTRON
        or context.scope is not TurnScope.USER
        or not callable(is_current_visit)
    ):
        raise PermissionError("A current desktop session is required")

    def require_current() -> None:
        if is_current_visit() is not True:
            context.cancellation.cancel("desktop_visit_ended")
        context.cancellation.raise_if_cancelled()

    with turn_cancellation_scope(context.cancellation):
        require_current()
        if settings.typed_plans_enabled is not True:
            return "Typed plans are turned off."
        if objective == _HISTORY_COMMAND:
            return _plan_history(context.user_id, require_current)
        if not objective or len(objective) > MAX_OBJECTIVE_CHARS:
            return "Describe the desktop task in up to 512 characters."
        owner = context.user_id
        parts = objective.split(maxsplit=1)
        resume_plan_id = None
        route = None
        if parts[:1] == [_RESUME_COMMAND]:
            if not _WINDOWS:
                return "Recorded desktop plans can be resumed on Windows."
            reference = parts[1] if len(parts) == 2 else ""
            try:
                resume_plan_id = resolve_recent_plan_reference(
                    owner, reference, lambda: _require_plan_access(owner, require_current)
                )
                if resume_plan_id is not None:
                    _require_plan_access(owner, require_current)
            except PermissionError:
                return "Plan recovery is no longer authorized."
            except (OSError, sqlite3.Error, PlanJournalPathError):
                return "Recorded plans are temporarily unavailable."
            if resume_plan_id is None:
                return "Use /plan history and copy a current reference into /plan resume."
        else:
            route = ModelRouter.select_typed_plan_local(
                settings.llm_provider, settings.llm_model, routing_mode=settings.llm_routing_mode
            )
            if not route.provider or not Path(route.model).is_dir():
                return "Typed plans require a configured local Transformers model folder."
        ledger = PlanApprovalLedger(default_plan_approval_path(owner), owner_user_id=owner)
        review_owner = owner_review_resolver(
            ledger, owner_user_id=owner, confirm=confirm, is_current=is_current_visit
        )

        def review_volume(review: PlanActionReview) -> str | None:
            if review.binding.tool_name != _VOLUME_TOOL or not _valid_volume_args(review.args):
                return None
            if not {"computer_control", "admin"}.intersection(get_permissions(owner)):
                return None
            return review_owner(review)

        plan = _plan(
            owner,
            objective,
            settings,
            route,
            require_current,
            allow_volume=_WINDOWS,
            resume_plan_id=resume_plan_id,
            approvals=ledger,
            approval_resolver=review_volume,
            success_contract_for=_volume_success_contract,
            journal=(
                PlanJournal(default_journal_path(owner), owner_user_id=owner) if _WINDOWS else None
            ),
        )
        require_current()
        if resume_plan_id is not None and plan.result is None:
            return "Rex could not safely continue this saved plan."
        return _final_reply(plan, owner, require_current)


def _require_plan_access(owner: str, require_current: Callable[[], None]) -> None:
    require_current()
    if not {"computer_control", "admin"}.intersection(get_permissions(owner)):
        raise PermissionError("Computer diagnostics are no longer authorized.")
    require_current()


def _plan_history(owner: str, require_current: Callable[[], None]) -> str:
    from rex.actions.plan_journal import PlanJournalPathError, recent_plan_outcomes

    if not _WINDOWS:
        return "Recorded desktop plan outcomes are available on Windows."

    def require_access() -> None:
        _require_plan_access(owner, require_current)

    try:
        outcomes = recent_plan_outcomes(owner, require_access)
        if not outcomes:
            return "There are no recorded desktop plan steps yet."
        lines = ["Recent recorded plan steps (UTC)"]
        for outcome in outcomes:
            at = datetime.fromtimestamp(outcome.recorded_at, UTC).strftime("%Y-%m-%d %H:%M:%S")
            status = outcome.status.value.replace("_", " ")
            lines.append(f"{at} | Plan {outcome.plan_reference} | {status}")
        if any(outcome.status is StepStatus.UNVERIFIED for outcome in outcomes):
            lines.append("Check the device state before requesting another change.")
        require_access()
        return "\n".join(lines)
    except PermissionError:
        return "Plan history is no longer authorized."
    except (OSError, sqlite3.Error, PlanJournalPathError, OverflowError, ValueError, TypeError):
        return "Recorded plan outcomes are temporarily unavailable."


def _final_reply(plan: Any, owner: str, require_current: Callable[[], None]) -> str:
    if plan.status is PlanRunStatus.MODEL_FAILED:
        return "The local planner could not run."
    if plan.result is None:
        return (
            "The planner could not prepare a supported desktop plan."
            if plan.model_calls
            else plan.report()
        )
    if not {"computer_control", "admin"}.intersection(get_permissions(owner)):
        return "Computer diagnostics are no longer authorized."
    require_current()
    return _report(plan.result)


def _plan(
    owner: str,
    objective: str,
    settings: AppConfig,
    route: Any,
    require_current: Callable[[], None],
    *,
    allow_volume: bool = False,
    resume_plan_id: str | None = None,
    **approvals: Any,
) -> Any:
    registry = get_default_registry()
    names = (*_READS, _VOLUME_TOOL) if allow_volume else tuple(_READS)
    reviewed_registrations = {name: registry.get(name) for name in names}

    def tool_allowed(name: str, spec: ToolSpec) -> bool:
        tool = registry.get(name)
        if tool is None or tool is not reviewed_registrations.get(name) or tool.source != "local":
            return False
        if name == _VOLUME_TOOL:
            return (
                allow_volume
                and tool.handler is set_volume
                and tool.verifier is verify_volume_mutation
                and spec.operation is ToolOperation.MUTATION
                and spec.confirmation_required
            )
        return (
            name in _READS
            and tool.handler is _READS[name][0]
            and spec.operation is ToolOperation.READ
            and not spec.confirmation_required
        )

    class ReviewedDesktopTools(ToolDispatcher):
        def dispatch(
            self,
            name: str,
            args: dict[str, Any],
            context: dict[str, Any] | None = None,
            *,
            read_guard: Callable[[Tool], None] | None = None,
            registration_guard: Callable[[Tool | None], bool] | None = None,
            effect_admission: Callable[[], bool] | None = None,
            agent_plan_step: str | None = None,
        ) -> ToolResult:
            def guard(tool: Tool | None) -> bool:
                require_current()
                permissions = frozenset(get_permissions(owner))
                return (
                    tool is not None
                    and tool is reviewed_registrations.get(name)
                    and registration_guard is not None
                    and registration_guard(tool)
                    and bool(permissions.intersection({"admin", "computer_control"}))
                )

            require_current()
            valid_read = name in _READS and not args
            valid_write = (
                allow_volume
                and name == _VOLUME_TOOL
                and _valid_volume_args(args)
                and effect_admission is not None
            )
            if agent_plan_step is not None or not (valid_read or valid_write):
                return ToolResult(success=False, status="denied", error="Review scope denied")

            def admit_mutation() -> bool:
                return (
                    effect_admission is not None
                    and effect_admission()
                    and guard(registry.get(name))
                )

            return super().dispatch(
                name,
                args,
                context,
                read_guard=read_guard,
                registration_guard=guard,
                effect_admission=admit_mutation if valid_write else None,
            )

    dispatcher = ReviewedDesktopTools(registry, config=settings)
    if resume_plan_id is not None:
        return resume_typed_plan(
            resume_plan_id,
            user_id=owner,
            settings=settings,
            config=settings,
            registry=registry,
            dispatcher=dispatcher,
            tool_allowed=tool_allowed,
            require_current=lambda: _require_plan_access(owner, require_current),
            revalidate_changed_reads=True,
            **approvals,
        )

    model: LanguageModel | None = None

    def generate(prompt: str) -> str:
        nonlocal model
        require_current()
        if model is None:
            model = LanguageModel(
                config=settings, provider=route.provider, model=route.model, local_files_only=True
            )
        require_current()
        config = replace(model.generation, max_new_tokens=min(model.generation.max_new_tokens, 512))
        return model.generate(prompt=prompt, config=config)

    return run_typed_plan(
        objective,
        user_id=owner,
        settings=settings,
        config=settings,
        registry=registry,
        dispatcher=dispatcher,
        generate=generate,
        tool_allowed=tool_allowed,
        require_current=require_current,
        repair_malformed_plan=True,
        **approvals,
    )
