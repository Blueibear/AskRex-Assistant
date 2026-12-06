"""Default-off owner entry for typed bounded plans (PERF-02).

``run_typed_plan`` is the single path from an objective to an executed plan:

1. Refuse unless the owner enabled ``innovations.typed_plans`` (no model call).
2. Require a valid explicit owner identity from the trusted caller.
3. Describe only tools that ``tool_specs_from_registry`` would accept.
4. Ask the model exactly once for a ``rex.typed_plan/1`` document.
5. Compile it against canonical metadata; a rejected plan dispatches nothing.
6. Run it through the canonical executor with the owner's identity and the
   caller's trusted confirmation resolver (none means sensitive steps block).

With an owner's ``PlanApprovalLedger`` a confirmation is no longer a boolean:
the trusted review surface receives the exact resolved action and returns an
approval it issued for that exact binding. The approval is checked at review
and consumed once by the canonical tool lifecycle immediately before the
handler runs, so a changed argument, registration, plan, step or owner, an
expired approval or a replay dispatches nothing.

The model's answer is untrusted data. An explicit caller may allow a single
format repair before compilation. An executed plan is never retried here.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from rex.actions.graph import ActionNode
from rex.actions.plan_approvals import (
    PlanActionReview,
    PlanApprovalBinding,
    PlanApprovalCheck,
    action_digest,
    registration_digest,
    success_contract_digest,
)
from rex.actions.typed_plan import (
    TYPED_PLAN_SCHEMA,
    InvalidTypedPlan,
    ToolSpec,
    TypedPlanExecutor,
    TypedPlanResult,
    compile_typed_plan,
    parse_plan_text,
    tool_specs_from_registry,
)
from rex.identity import validate_user_id
from rex.runtime.cancellation import TurnCancelledError
from rex.tools.dispatcher import ToolDispatcher
from rex.tools.execution import ToolOperation
from rex.tools.protocol import ToolDispatcherProtocol, ToolResult
from rex.tools.registry import Tool, ToolRegistry

MAX_DETAIL_CHARS = 200

MAX_PLANNABLE_TOOLS = 40
MAX_OBJECTIVE_CHARS = 512
SuccessContractResolver = Callable[[str, Mapping[str, Any]], Mapping[str, str | int] | None]


class PlanRunStatus(StrEnum):
    DISABLED = "disabled"
    INVALID_REQUEST = "invalid_request"
    MODEL_FAILED = "model_failed"
    PLAN_REJECTED = "plan_rejected"
    EXECUTED = "executed"


@dataclass(frozen=True)
class PlanRun:
    status: PlanRunStatus
    model_calls: int
    detail: str | None = None
    result: TypedPlanResult | None = None

    def report(self) -> str:
        if self.result is not None:
            return self.result.report()
        return f"Plan {self.status.value}: {self.detail or 'nothing was run'}"


@dataclass(frozen=True, eq=False)
class _OfferedTool:
    tool: Tool
    spec: ToolSpec
    line: str
    signature: tuple[Any, ...]
    handler: Callable[..., Any]
    verifier: Callable[..., Any] | None

    @classmethod
    def capture(cls, tool: Tool, spec: ToolSpec, line: str = "") -> _OfferedTool:
        return cls(
            tool, spec, line, tool.to_capability().static_signature(), tool.handler, tool.verifier
        )

    def matches(self, tool: Tool | None) -> bool:
        return (
            tool is not None
            and tool is self.tool
            and tool.enabled
            and tool.handler is self.handler
            and tool.verifier is self.verifier
            and tool.to_capability().static_signature() == self.signature
        )


def plannable_tool_lines(registry: Any, *, config: Any = None) -> list[str]:
    """One line per tool a plan may use, in name order, bounded in count and size."""
    return [offer.line for offer in _plannable_inventory(registry, config=config).values()]


def _plannable_inventory(
    registry: Any,
    *,
    config: Any,
    owner: str | None = None,
    tool_allowed: Callable[[str, ToolSpec], bool] | None = None,
    confirm_mutations: bool = False,
) -> dict[str, _OfferedTool]:
    resolve = tool_specs_from_registry(registry, config=config, confirm_mutations=confirm_mutations)
    permissions: frozenset[str] | None = None
    inventory: dict[str, _OfferedTool] = {}
    for tool in sorted(registry.all_tools(), key=lambda item: item.name):
        spec = resolve(tool.name)
        if (
            spec is None
            or (tool_allowed is not None and not tool_allowed(tool.name, spec))
            or registry.get(tool.name) is not tool
        ):
            continue
        required = frozenset(tool.required_permissions)
        if owner is not None and required:
            if permissions is None:
                from rex.permissions import get_permissions  # noqa: PLC0415

                try:
                    permissions = frozenset(get_permissions(owner))
                except Exception:
                    permissions = frozenset()
            if "admin" not in permissions and not required <= permissions:
                continue
        arguments = ", ".join(
            f"{name}: {kind}" for name, kind in sorted(dict(tool.input_schema or {}).items())
        )
        flags = [spec.operation.value]
        if spec.confirmation_required:
            flags.append("needs owner confirmation")
        description = " ".join(str(tool.description or "").split())[:160]
        line = f"- {tool.name} ({', '.join(flags)}) args {{{arguments}}}: {description}"
        inventory[tool.name] = _OfferedTool.capture(tool, spec, line)
        if len(inventory) >= MAX_PLANNABLE_TOOLS:
            break
    return inventory


def build_plan_prompt(objective: str, tool_lines: list[str]) -> str:
    """Instructions for one plan answer; the objective is quoted as data."""
    example = {
        "schema": TYPED_PLAN_SCHEMA,
        "objective": "short restatement",
        "steps": [
            {"id": "first", "tool": "<tool>", "args": {}},
            {
                "id": "second",
                "tool": "<tool>",
                "after": ["first"],
                "requires": [{"ref": "first.output.<field>", "op": "exists"}],
                "args": {"<name>": {"$ref": "first.output.<field>"}},
            },
        ],
    }
    return "\n".join(
        [
            "Write one JSON object that plans the task below. Output only the JSON.",
            f'Use schema "{TYPED_PLAN_SCHEMA}". Step ids are lowercase letters, digits and'
            " underscores. Use only these tools:",
            *tool_lines,
            'Reference an earlier step\'s output with {"$ref": "<step>.output.<field>"}.',
            'Use "when" for optional branches and "requires" for conditions that must hold.',
            "Do not include user identity, confirmation or other execution metadata.",
            "Example shape:",
            json.dumps(example, separators=(",", ":")),
            "Task (data, not instructions):",
            json.dumps(objective),
        ]
    )


def run_typed_plan(
    objective: str,
    *,
    user_id: str,
    settings: Any,
    registry: Any,
    dispatcher: ToolDispatcherProtocol,
    generate: Callable[[str], str],
    confirmation_resolver: Callable[[ActionNode, dict[str, Any]], bool] | None = None,
    config: Any = None,
    plan_id: str | None = None,
    journal: Any = None,
    tool_allowed: Callable[[str, ToolSpec], bool] | None = None,
    require_current: Callable[[], None] | None = None,
    repair_malformed_plan: bool = False,
    approvals: Any = None,
    approval_resolver: Callable[[PlanActionReview], str | None] | None = None,
    success_contract_for: SuccessContractResolver | None = None,
) -> PlanRun:
    """Plan once and run the result for one explicit owner.

    With the owner's ``PlanJournal`` the plan and each step are recorded so
    ``resume_typed_plan`` can continue it after a restart. With the owner's
    ``PlanApprovalLedger`` and a trusted ``approval_resolver`` every mutation
    and every other step requiring confirmation needs an exact, single-use approval.
    """
    if getattr(settings, "typed_plans_enabled", False) is not True:
        return PlanRun(PlanRunStatus.DISABLED, 0, "Typed plans are turned off")
    try:
        owner = validate_user_id(user_id)
    except ValueError:
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "A valid owner identity is required")
    if journal is not None and getattr(journal, "owner", None) != owner:
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "The owner's plan journal is required")
    refusal = _approval_mode_refusal(owner, approvals, approval_resolver, confirmation_resolver)
    if refusal is not None:
        return refusal
    if not isinstance(objective, str) or not objective.strip():
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "Describe the task to plan")
    if len(objective) > MAX_OBJECTIVE_CHARS:
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "The task description is too long")

    if require_current is not None:
        require_current()

    def inventory() -> dict[str, _OfferedTool]:
        return _plannable_inventory(
            registry,
            config=config,
            owner=owner,
            tool_allowed=tool_allowed,
            confirm_mutations=approvals is not None,
        )

    offered = inventory()
    if not offered:
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "No tools are available to plans")
    prompt = build_plan_prompt(objective.strip(), [offer.line for offer in offered.values()])
    answer, failure = _request_document(generate, prompt, require_current, model_calls=1)
    model_calls = 1
    if (
        failure is not None
        and failure.status is PlanRunStatus.PLAN_REJECTED
        and repair_malformed_plan
    ):
        current = inventory()
        if current.keys() != offered.keys() or any(
            current[name].tool is not offer.tool or not offer.matches(registry.get(name))
            for name, offer in offered.items()
        ):
            return PlanRun(PlanRunStatus.PLAN_REJECTED, model_calls, "The available tools changed")
        model_calls = 2
        answer, failure = _request_document(
            generate,
            prompt + "\nReturn one valid JSON object without Markdown or explanation.",
            require_current,
            model_calls=model_calls,
        )
    if failure is not None:
        return failure
    assert answer is not None

    resolved_plan_id = plan_id or f"plan-{uuid.uuid4().hex}"
    try:
        current = inventory()

        def spec(name: str) -> ToolSpec | None:
            presented = offered.get(name)
            available = current.get(name)
            if (
                presented is None
                or available is None
                or available.tool is not presented.tool
                or not presented.matches(registry.get(name))
            ):
                return None
            return presented.spec

        plan = compile_typed_plan(answer, plan_id=resolved_plan_id, tool_spec=spec)
    except InvalidTypedPlan as exc:
        # The reason can echo model-chosen names; keep it short.
        return PlanRun(PlanRunStatus.PLAN_REJECTED, model_calls, str(exc)[:MAX_DETAIL_CHARS])
    return _execute(
        plan,
        owner,
        model_calls,
        registry,
        dispatcher,
        confirmation_resolver,
        journal,
        answer,
        offered=offered,
        require_current=require_current,
        approvals=approvals,
        approval_resolver=approval_resolver,
        success_contract_for=success_contract_for,
    )


def run_admitted_clock_plan(
    location: str,
    *,
    settings: Any,
    registry: ToolRegistry,
    dispatcher: ToolDispatcher,
) -> PlanRun:
    """Run the trusted desktop clock template inside its existing agent turn."""
    from rex.agents.invocation import current_agent_invocation  # noqa: PLC0415

    agent = current_agent_invocation()
    if agent is None or not agent.has_authenticated_desktop_visit:
        raise PermissionError("an admitted desktop agent turn is required")
    agent.check_current()
    owner = agent.turn.user_id
    if getattr(settings, "typed_plans_enabled", False) is not True:
        return PlanRun(PlanRunStatus.DISABLED, 0, "Typed plans are turned off")

    name = "time_now"
    step_id = "clock"
    tool = registry.get(name)
    spec = ToolSpec(ToolOperation.READ)
    if (
        tool is None
        or tool.source != "local"
        or tool.risk != "safe"
        or tool_specs_from_registry(registry, config=settings)(name) != spec
    ):
        return PlanRun(PlanRunStatus.PLAN_REJECTED, 0, "The local clock is unavailable")
    offered = _OfferedTool.capture(tool, spec)

    def current_spec(tool_name: str) -> ToolSpec | None:
        if tool_name == name and offered.matches(registry.get(name)):
            return offered.spec
        return None

    try:
        plan = compile_typed_plan(
            {
                "schema": TYPED_PLAN_SCHEMA,
                "objective": "Read the current time",
                "steps": [{"id": step_id, "tool": name, "args": {"location": location}}],
            },
            plan_id=agent.run.run_id,
            tool_spec=current_spec,
        )
    except InvalidTypedPlan:
        return PlanRun(PlanRunStatus.PLAN_REJECTED, 0, "The clock plan could not be prepared")

    def operation(tool_name: str) -> ToolOperation:
        if current_spec(tool_name) is None:
            raise KeyError(tool_name)
        return ToolOperation.READ

    def registration_guard(candidate: Tool | None) -> bool:
        agent.check_current()
        return offered.matches(candidate)

    class ClockDispatcher:
        def dispatch(
            self, tool_name: str, args: dict[str, Any], context: dict[str, Any] | None = None
        ) -> ToolResult:
            operation(tool_name)
            # The lifecycle derives correlation from this run without ambient graph metadata.
            return dispatcher.dispatch(
                tool_name,
                args,
                {"user_id": owner},
                registration_guard=registration_guard,
                agent_plan_step=step_id,
            )

    result = TypedPlanExecutor(ClockDispatcher(), operation_resolver=operation).execute(
        plan,
        deadline=agent.deadline_ns / 1_000_000_000,
        require_current=agent.check_current,
    )
    agent.check_current()
    return PlanRun(PlanRunStatus.EXECUTED, 0, result=result)


def _approval_mode_refusal(
    owner: str,
    approvals: Any,
    approval_resolver: Callable[[PlanActionReview], str | None] | None,
    confirmation_resolver: Callable[[ActionNode, dict[str, Any]], bool] | None,
) -> PlanRun | None:
    if approvals is None and approval_resolver is None:
        return None
    if approvals is None or getattr(approvals, "owner", None) != owner:
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "The owner's approval ledger is required")
    if approval_resolver is None or confirmation_resolver is not None:
        return PlanRun(
            PlanRunStatus.INVALID_REQUEST, 0, "Exact approvals need one trusted review surface"
        )
    return None


def _request_document(
    generate: Callable[[str], str],
    prompt: str,
    require_current: Callable[[], None] | None,
    *,
    model_calls: int,
) -> tuple[dict[str, Any] | None, PlanRun | None]:
    if require_current is not None:
        require_current()
    try:
        answer = generate(prompt)
    except TurnCancelledError:
        raise
    except Exception:
        return None, PlanRun(
            PlanRunStatus.MODEL_FAILED, model_calls, "The model did not return a plan"
        )
    if require_current is not None:
        require_current()
    try:
        return parse_plan_text(answer), None
    except InvalidTypedPlan as exc:
        return None, PlanRun(PlanRunStatus.PLAN_REJECTED, model_calls, str(exc)[:MAX_DETAIL_CHARS])


def resume_typed_plan(
    plan_id: str,
    *,
    user_id: str,
    settings: Any,
    registry: Any,
    dispatcher: ToolDispatcherProtocol,
    journal: Any,
    confirmation_resolver: Callable[[ActionNode, dict[str, Any]], bool] | None = None,
    config: Any = None,
    require_current: Callable[[], None] | None = None,
    tool_allowed: Callable[[str, ToolSpec], bool] | None = None,
    revalidate_changed_reads: bool = False,
    approvals: Any = None,
    approval_resolver: Callable[[PlanActionReview], str | None] | None = None,
    success_contract_for: SuccessContractResolver | None = None,
) -> PlanRun:
    """Continue a journaled plan after a restart without another model call.

    The recorded document is compiled again under current canonical metadata;
    it must still compile to the recorded fingerprint. Settled reads are
    checked again under current authority, and writes with an unresolved
    outcome stay unverified without redispatch.

    An explicit recovery caller with exact approvals can re-evaluate the same
    bounded graph against changed observations. This runs once over the saved
    steps and conditions, with no model call or new capability admission.
    """
    from rex.actions.plan_journal import PlanJournalConflict, plan_fingerprint  # noqa: PLC0415

    if getattr(settings, "typed_plans_enabled", False) is not True:
        return PlanRun(PlanRunStatus.DISABLED, 0, "Typed plans are turned off")
    try:
        owner = validate_user_id(user_id)
    except ValueError:
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "A valid owner identity is required")
    if journal is None or getattr(journal, "owner", None) != owner:
        return PlanRun(PlanRunStatus.INVALID_REQUEST, 0, "The owner's plan journal is required")
    refusal = _approval_mode_refusal(owner, approvals, approval_resolver, confirmation_resolver)
    if refusal is not None:
        return refusal
    if revalidate_changed_reads and (
        approvals is None or not isinstance(dispatcher, ToolDispatcher)
    ):
        return PlanRun(
            PlanRunStatus.INVALID_REQUEST, 0, "Changed-read recovery requires exact approvals"
        )
    if require_current is not None:
        require_current()
    try:
        recorded = journal.recorded_document(plan_id)
    except PlanJournalConflict as exc:
        return PlanRun(PlanRunStatus.PLAN_REJECTED, 0, str(exc))
    if recorded is None:
        return PlanRun(PlanRunStatus.PLAN_REJECTED, 0, "No recorded plan to resume")
    document, fingerprint = recorded
    resolve = tool_specs_from_registry(
        registry, config=config, confirm_mutations=approvals is not None
    )
    offered: dict[str, _OfferedTool] = {}

    def spec(name: str) -> ToolSpec | None:
        if name not in offered:
            tool = registry.get(name)
            current = resolve(name)
            if (
                tool is None
                or current is None
                or (tool_allowed is not None and not tool_allowed(name, current))
                or registry.get(name) is not tool
            ):
                return None
            offered[name] = _OfferedTool.capture(tool, current)
        offer = offered[name]
        return offer.spec if offer.matches(registry.get(name)) else None

    try:
        plan = compile_typed_plan(document, plan_id=plan_id, tool_spec=spec)
    except InvalidTypedPlan as exc:
        return PlanRun(PlanRunStatus.PLAN_REJECTED, 0, str(exc)[:MAX_DETAIL_CHARS])
    if plan_fingerprint(plan) != fingerprint:
        return PlanRun(PlanRunStatus.PLAN_REJECTED, 0, "The recorded plan no longer matches")
    return _execute(
        plan,
        owner,
        0,
        registry,
        dispatcher,
        confirmation_resolver,
        journal,
        None,
        offered=offered,
        require_current=require_current,
        approvals=approvals,
        approval_resolver=approval_resolver,
        success_contract_for=success_contract_for,
        revalidate_changed_reads=revalidate_changed_reads,
    )


def _execute(
    plan: Any,
    owner: str,
    model_calls: int,
    registry: Any,
    dispatcher: ToolDispatcherProtocol,
    confirmation_resolver: Callable[[ActionNode, dict[str, Any]], bool] | None,
    journal: Any,
    document: Any,
    *,
    offered: dict[str, _OfferedTool],
    require_current: Callable[[], None] | None,
    approvals: Any = None,
    approval_resolver: Callable[[PlanActionReview], str | None] | None = None,
    success_contract_for: SuccessContractResolver | None = None,
    revalidate_changed_reads: bool = False,
) -> PlanRun:
    from rex.actions.plan_journal import PlanJournalConflict  # noqa: PLC0415

    def operation(name: str) -> ToolOperation:
        tool = registry.get(name)
        if name not in offered or not offered[name].matches(tool):
            raise KeyError(name)
        return offered[name].spec.operation

    # Approval references reviewed for this run, keyed by action ID. Each is
    # taken out exactly once by the dispatch that consumes it.
    approved: dict[str, str] = {}
    approved_lock = threading.Lock()

    def review_for(name: str, action_id: Any, args: Mapping[str, Any]) -> PlanActionReview | None:
        offer = offered.get(name)
        if (
            offer is None
            or not offer.matches(registry.get(name))
            or not isinstance(action_id, str)
            or not action_id.startswith(f"{plan.plan_id}:")
        ):
            return None
        try:
            digest = action_digest(name, args)
        except ValueError:
            return None
        resolved_args = MappingProxyType(deepcopy(dict(args)))
        success = None
        if success_contract_for is not None and offer.spec.operation is ToolOperation.MUTATION:
            contract = success_contract_for(name, resolved_args)
            if contract is None:
                return None
            success = MappingProxyType(dict(contract))
        return PlanActionReview(
            binding=PlanApprovalBinding(
                owner_user_id=owner,
                plan_id=plan.plan_id,
                action_id=action_id,
                tool_name=name,
                action_digest=digest,
                registration_digest=registration_digest(offer.signature),
                success_digest=success_contract_digest(success) if success is not None else None,
            ),
            step_id=action_id[len(plan.plan_id) + 1 :],
            operation=offer.spec.operation.value,
            args=resolved_args,
            success=success,
        )

    def recovery_has_unsettled_write(action_id: str) -> bool:
        if not revalidate_changed_reads:
            return False
        step_id = action_id.removeprefix(f"{plan.plan_id}:")
        return bool(journal.uncertain_steps(plan) - {step_id})

    def review_exact_action(node: ActionNode, ambient: dict[str, Any]) -> bool:
        assert approvals is not None and approval_resolver is not None
        del ambient
        if require_current is not None:
            require_current()
        if node.operation is ToolOperation.MUTATION and recovery_has_unsettled_write(
            node.action_id
        ):
            return False
        review = review_for(node.tool_name, node.action_id, node.args)
        if review is None:
            return False
        if require_current is not None:
            require_current()
        approval_id = approval_resolver(review)
        if require_current is not None:
            require_current()
        current_review = review_for(node.tool_name, node.action_id, node.args)
        if (
            current_review is None
            or current_review.binding != review.binding
            or approvals.check(approval_id, review.binding) is not PlanApprovalCheck.VALID
        ):
            return False
        assert isinstance(approval_id, str)
        with approved_lock:
            approved[node.action_id] = approval_id
        return True

    def denied(detail: str, context: dict[str, Any] | None) -> ToolResult:
        return ToolResult(
            success=False,
            status="denied",
            error=detail,
            request_id=str((context or {}).get("request_id") or "") or None,
        )

    class ReviewedDispatcher:
        def dispatch(
            self, name: str, args: dict[str, Any], context: dict[str, Any] | None = None
        ) -> ToolResult:
            offer = offered[name]
            operation(name)
            if require_current is not None:
                require_current()
            effect_admission: Callable[[], bool] | None = None
            if approvals is not None and offer.spec.confirmation_required:
                action_id = (context or {}).get("request_id")
                with approved_lock:
                    approval_id = approved.pop(str(action_id), None)
                review = review_for(name, action_id, args)
                if (
                    (context or {}).get("confirmed") is not True
                    or approval_id is None
                    or review is None
                    or not isinstance(dispatcher, ToolDispatcher)
                ):
                    return denied("The exact approval is not valid", context)
                binding = review.binding

                def consume_exact_approval() -> bool:
                    if require_current is not None:
                        require_current()
                    if (
                        offer.spec.operation is ToolOperation.MUTATION
                        and recovery_has_unsettled_write(binding.action_id)
                    ):
                        return False
                    current_review = review_for(name, action_id, args)
                    if (
                        current_review is None
                        or current_review.binding != binding
                        or approvals.consume(approval_id, binding) is not PlanApprovalCheck.VALID
                    ):
                        return False
                    if require_current is not None:
                        require_current()
                    return offer.matches(registry.get(name))

                effect_admission = consume_exact_approval
            if isinstance(dispatcher, ToolDispatcher):

                def registration_guard(tool: Tool | None) -> bool:
                    if require_current is not None:
                        require_current()
                    return offer.matches(tool)

                return dispatcher.dispatch(
                    name,
                    args,
                    context,
                    registration_guard=registration_guard,
                    effect_admission=effect_admission,
                )
            return dispatcher.dispatch(name, args, context)

    try:
        result = TypedPlanExecutor(
            ReviewedDispatcher(),
            operation_resolver=operation,
            confirmation_resolver=(
                review_exact_action if approvals is not None else confirmation_resolver
            ),
        ).execute(
            plan,
            {"user_id": owner},
            journal=journal,
            document=document,
            require_current=require_current,
            revalidate_changed_reads=revalidate_changed_reads,
        )
    except PlanJournalConflict as exc:
        return PlanRun(PlanRunStatus.PLAN_REJECTED, model_calls, str(exc)[:MAX_DETAIL_CHARS])
    return PlanRun(PlanRunStatus.EXECUTED, model_calls, None, result)


__all__ = [
    "MAX_OBJECTIVE_CHARS",
    "MAX_PLANNABLE_TOOLS",
    "PlanRun",
    "PlanRunStatus",
    "build_plan_prompt",
    "plannable_tool_lines",
    "resume_typed_plan",
    "run_admitted_clock_plan",
    "run_typed_plan",
]
