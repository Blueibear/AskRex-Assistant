"""Typed bounded plans compiled from one model answer (PERF-02 slice).

A model proposes a whole multi-step plan once, as strict JSON.  This module
treats that document as untrusted data:

* Only tools resolved through a trusted ``tool_spec`` callback may appear.  The
  operation, confirmation and verification requirements always come from that
  canonical metadata; the document can only ask for *more* verification.
* Arguments are bounded JSON values.  The only special form is
  ``{"$ref": "<step>.output[.<key or index>...]"}``, resolved at dispatch time
  from a dependency's recorded tool output.  Nothing in a plan is evaluated or
  executed as code.
* ``when`` conditions select branches (a false condition skips the step);
  ``requires`` conditions are preconditions (a false condition blocks the step
  and nothing is replanned automatically).
* Every step is dispatched through the canonical :class:`ActionGraphExecutor`
  and tool lifecycle under the action ID ``<plan_id>:<step_id>``.  The tool
  lifecycle deduplicates mutations by that request ID and argument digest, so
  re-running the same compiled plan in the same Core process replays a recorded
  mutation result instead of repeating the write.  This is process-local
  idempotency only; durable exactly-once execution needs a persisted journal.

The caller supplies a unique trusted ``plan_id``; the model never chooses it.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from rex.actions.graph import ActionGraph, ActionNode, InvalidActionGraph
from rex.actions.graph_executor import (
    ActionExecutionRecord,
    ActionGraphExecutor,
    ActionGraphResult,
    NodePreparation,
)
from rex.actions.lifecycle import ActionState
from rex.tools.execution import ToolOperation
from rex.tools.protocol import ToolDispatcherProtocol

TYPED_PLAN_SCHEMA = "rex.typed_plan/1"

BRANCH_NOT_TAKEN = "Branch condition not met"
PRECONDITION_NOT_MET = "Precondition not met"
REFERENCE_UNAVAILABLE = "A referenced step output is unavailable"
REFERENCE_OUT_OF_BOUNDS = "A referenced step output exceeds plan limits"
READ_REVALIDATED_STAGE = "journal_read_revalidated"

_PLAN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_STEP_ID = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")
_PATH_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_RESOURCE = re.compile(r"[A-Za-z0-9_.:/-]{1,128}\Z")

_TOP_KEYS = frozenset({"schema", "objective", "steps", "deadline_seconds"})
_TOP_REQUIRED = frozenset({"schema", "objective", "steps"})
_STEP_KEYS = frozenset(
    {"id", "tool", "args", "after", "when", "requires", "effect", "resources", "verify"}
)
_STEP_REQUIRED = frozenset({"id", "tool"})
_CONDITION_KEYS = frozenset({"ref", "op", "value"})
_VALUE_OPS = frozenset({"equals", "not_equals", "in", "contains"})
_PRESENCE_OPS = frozenset({"exists", "absent"})
_RESERVED_ARGUMENTS = frozenset(
    {"context", "confirmed", "user", "user_id", "request_id", "plan_id", "task_id"}
)


class InvalidTypedPlan(ValueError):
    """Raised when a proposed plan is malformed, unbounded or not permitted."""


@dataclass(frozen=True)
class PlanLimits:
    max_document_bytes: int = 32_768
    max_steps: int = 16
    max_depth: int = 6
    max_string_chars: int = 4_096
    max_collection_items: int = 64
    max_conditions: int = 8
    max_dependencies: int = 16
    max_resources: int = 8
    max_path_segments: int = 8
    max_objective_chars: int = 512
    # Total values plus characters copied for one step's arguments, including
    # every referenced output resolved at dispatch.
    max_argument_units: int = 65_536
    default_deadline_seconds: int = 120
    max_deadline_seconds: int = 600


DEFAULT_LIMITS = PlanLimits()


@dataclass(frozen=True)
class ToolSpec:
    """Canonical tool facts a plan may not override."""

    operation: ToolOperation
    confirmation_required: bool = False
    verification_required: bool = False


ToolSpecResolver = Callable[[str], "ToolSpec | None"]


@dataclass(frozen=True)
class Reference:
    step_id: str
    path: tuple[str | int, ...]


@dataclass(frozen=True)
class Condition:
    ref: Reference
    op: str
    value: Any = None


@dataclass(frozen=True)
class TypedStep:
    step_id: str
    tool: str
    args: Mapping[str, Any]
    dependencies: tuple[str, ...]
    when: tuple[Condition, ...] = ()
    requires: tuple[Condition, ...] = ()


@dataclass(frozen=True)
class TypedPlan:
    plan_id: str
    objective: str
    steps: tuple[TypedStep, ...]
    deadline_seconds: int
    limits: PlanLimits = field(default=DEFAULT_LIMITS, repr=False)
    # Set only by compile_typed_plan; a hand-built TypedPlan cannot be executed.
    graph: ActionGraph | None = field(default=None, init=False, repr=False, compare=False)

    def action_id(self, step_id: str) -> str:
        return f"{self.plan_id}:{step_id}"

    def step(self, step_id: str) -> TypedStep:
        for step in self.steps:
            if step.step_id == step_id:
                return step
        raise KeyError(step_id)


# ---------------------------------------------------------------------------
# Parsing


def parse_plan_text(text: str, *, limits: PlanLimits = DEFAULT_LIMITS) -> dict[str, Any]:
    """Strictly parse one model answer into a plan document.

    Accepts a bare JSON object, optionally wrapped in one Markdown code fence.
    Duplicate keys, NaN/Infinity and anything over the byte limit are refused.
    """
    if not isinstance(text, str):
        raise InvalidTypedPlan("plan text must be a string")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise InvalidTypedPlan("plan text is not valid Unicode") from exc
    if size > limits.max_document_bytes:
        raise InvalidTypedPlan("plan exceeds the size limit")
    body = text.strip()
    if body.startswith("```"):
        first_newline = body.find("\n")
        if first_newline < 0 or not body.endswith("```") or body.count("```") != 2:
            raise InvalidTypedPlan("plan must be one JSON object")
        if body[3:first_newline].strip() not in {"", "json"}:
            raise InvalidTypedPlan("plan must be one JSON object")
        body = body[first_newline + 1 : -3].strip()

    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise InvalidTypedPlan("plan contains a duplicate key")
            result[key] = value
        return result

    def reject_constant(_name: str) -> Any:
        raise InvalidTypedPlan("plan contains a non-finite number")

    def finite_float(literal: str) -> float:
        value = float(literal)
        if not math.isfinite(value):
            raise InvalidTypedPlan("plan contains a non-finite number")
        return value

    try:
        document = json.loads(
            body,
            object_pairs_hook=unique_pairs,
            parse_constant=reject_constant,
            parse_float=finite_float,
        )
    except InvalidTypedPlan:
        raise
    except RecursionError as exc:
        raise InvalidTypedPlan("plan is nested too deeply") from exc
    except ValueError as exc:
        # JSONDecodeError and the interpreter's integer digit limit.
        raise InvalidTypedPlan("plan is not valid JSON") from exc
    if not isinstance(document, dict):
        raise InvalidTypedPlan("plan must be a JSON object")
    return document


# ---------------------------------------------------------------------------
# Compilation


def compile_typed_plan(
    document: Mapping[str, Any],
    *,
    plan_id: str,
    tool_spec: ToolSpecResolver,
    limits: PlanLimits = DEFAULT_LIMITS,
) -> TypedPlan:
    """Validate an untrusted plan document and bind it to canonical tools."""
    if not isinstance(plan_id, str) or not _PLAN_ID.match(plan_id):
        raise InvalidTypedPlan("plan_id is invalid")
    if not isinstance(document, Mapping):
        raise InvalidTypedPlan("plan must be an object")
    _check_keys(document, _TOP_KEYS, _TOP_REQUIRED, "plan")
    if document["schema"] != TYPED_PLAN_SCHEMA:
        raise InvalidTypedPlan("unsupported plan schema")
    objective = document["objective"]
    if (
        not isinstance(objective, str)
        or not objective.strip()
        or len(objective) > limits.max_objective_chars
    ):
        raise InvalidTypedPlan("objective must be a short non-empty string")
    deadline = document.get("deadline_seconds", limits.default_deadline_seconds)
    if not _is_int(deadline) or deadline < 1 or deadline > limits.max_deadline_seconds:
        raise InvalidTypedPlan("deadline_seconds is out of range")

    raw_steps = document["steps"]
    if not isinstance(raw_steps, list) or not raw_steps:
        raise InvalidTypedPlan("steps must be a non-empty list")
    if len(raw_steps) > limits.max_steps:
        raise InvalidTypedPlan("plan has too many steps")

    step_ids: list[str] = []
    for raw in raw_steps:
        if not isinstance(raw, Mapping):
            raise InvalidTypedPlan("each step must be an object")
        step_id = raw.get("id")
        if not isinstance(step_id, str) or not _STEP_ID.match(step_id):
            raise InvalidTypedPlan("step id is invalid")
        if step_id in step_ids:
            raise InvalidTypedPlan("step ids must be unique")
        step_ids.append(step_id)
    known = frozenset(step_ids)

    steps: list[TypedStep] = []
    nodes: list[ActionNode] = []
    for raw in raw_steps:
        step, node = _compile_step(raw, known, plan_id, tool_spec, limits)
        steps.append(step)
        nodes.append(node)

    try:
        graph = ActionGraph(plan_id=plan_id, nodes=tuple(nodes))
    except InvalidActionGraph as exc:
        raise InvalidTypedPlan(f"plan dependencies are invalid: {exc}") from exc

    plan = TypedPlan(
        plan_id=plan_id,
        objective=objective.strip(),
        steps=tuple(steps),
        deadline_seconds=int(deadline),
        limits=limits,
    )
    object.__setattr__(plan, "graph", graph)
    return plan


def _compile_step(
    raw: Mapping[str, Any],
    known: frozenset[str],
    plan_id: str,
    tool_spec: ToolSpecResolver,
    limits: PlanLimits,
) -> tuple[TypedStep, ActionNode]:
    _check_keys(raw, _STEP_KEYS, _STEP_REQUIRED, "step")
    step_id: str = raw["id"]
    tool = raw["tool"]
    if not isinstance(tool, str) or not tool.strip() or len(tool) > 128:
        raise InvalidTypedPlan(f"step {step_id}: tool is invalid")
    if tool.startswith("mcp:"):
        raise InvalidTypedPlan(f"step {step_id}: external MCP tools are not available to plans")
    try:
        spec = tool_spec(tool)
    except Exception:
        spec = None
    if not isinstance(spec, ToolSpec):
        raise InvalidTypedPlan(f"step {step_id}: tool is not available to plans")

    effect = raw.get("effect")
    if effect is not None and effect != spec.operation.value:
        raise InvalidTypedPlan(f"step {step_id}: declared effect does not match the tool")
    verify = raw.get("verify", False)
    if not isinstance(verify, bool):
        raise InvalidTypedPlan(f"step {step_id}: verify must be a boolean")
    if verify and spec.operation is ToolOperation.READ:
        # The lifecycle has no independent verifier for reads, so the request
        # could never be met and would misreport a read as an unverified write.
        raise InvalidTypedPlan(f"step {step_id}: reads cannot request independent verification")

    references: list[Reference] = []
    raw_args = raw.get("args", {})
    if not isinstance(raw_args, Mapping):
        raise InvalidTypedPlan(f"step {step_id}: args must be an object")
    # Execution metadata comes from the trusted caller and lifecycle, never the
    # plan: the tool lifecycle fills these handler keywords with setdefault.
    if any(
        isinstance(name, str) and (name.startswith("_") or name in _RESERVED_ARGUMENTS)
        for name in raw_args
    ):
        raise InvalidTypedPlan(f"step {step_id}: args use a reserved name")
    compiled_args = _compile_value(raw_args, step_id, known, limits, references, depth=0)
    if not isinstance(compiled_args, dict):
        raise InvalidTypedPlan(f"step {step_id}: args must be an object")
    args = MappingProxyType(compiled_args)

    after = raw.get("after", [])
    if not isinstance(after, list) or len(after) > limits.max_dependencies:
        raise InvalidTypedPlan(f"step {step_id}: after must be a short list")
    for dependency in after:
        if not isinstance(dependency, str) or dependency not in known:
            raise InvalidTypedPlan(f"step {step_id}: unknown dependency")
        if dependency == step_id:
            raise InvalidTypedPlan(f"step {step_id}: a step cannot depend on itself")

    when = _compile_conditions(raw.get("when", []), step_id, known, limits, references, "when")
    requires = _compile_conditions(
        raw.get("requires", []), step_id, known, limits, references, "requires"
    )

    dependencies = tuple(dict.fromkeys([*after, *(ref.step_id for ref in references)]))
    if len(dependencies) > limits.max_dependencies:
        raise InvalidTypedPlan(f"step {step_id}: too many dependencies")

    resources = raw.get("resources", [])
    if (
        not isinstance(resources, list)
        or len(resources) > limits.max_resources
        or not all(isinstance(item, str) and _RESOURCE.match(item) for item in resources)
    ):
        raise InvalidTypedPlan(f"step {step_id}: resources are invalid")
    # Missing resource information serializes; mutations always serialize.
    conflict_keys = (
        tuple(f"resource:{item}" for item in resources)
        if spec.operation is ToolOperation.READ
        else ()
    )

    step = TypedStep(
        step_id=step_id,
        tool=tool,
        args=args,
        dependencies=dependencies,
        when=when,
        requires=requires,
    )
    verification_required = (
        spec.verification_required or spec.operation is ToolOperation.MUTATION or verify
    )
    try:
        node = ActionNode(
            action_id=f"{plan_id}:{step_id}",
            tool_name=tool,
            args={},
            dependencies=tuple(f"{plan_id}:{item}" for item in dependencies),
            operation=spec.operation,
            confirmation_required=spec.confirmation_required,
            verification_required=verification_required,
            conflict_keys=conflict_keys,
        )
    except InvalidActionGraph as exc:
        raise InvalidTypedPlan(f"step {step_id}: {exc}") from exc
    return step, node


def _compile_conditions(
    raw: Any,
    step_id: str,
    known: frozenset[str],
    limits: PlanLimits,
    references: list[Reference],
    label: str,
) -> tuple[Condition, ...]:
    if not isinstance(raw, list) or len(raw) > limits.max_conditions:
        raise InvalidTypedPlan(f"step {step_id}: {label} must be a short list")
    conditions: list[Condition] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise InvalidTypedPlan(f"step {step_id}: {label} condition must be an object")
        _check_keys(item, _CONDITION_KEYS, frozenset({"ref", "op"}), f"step {step_id} {label}")
        op = item["op"]
        if op not in _VALUE_OPS and op not in _PRESENCE_OPS:
            raise InvalidTypedPlan(f"step {step_id}: unsupported condition")
        if op in _PRESENCE_OPS and "value" in item:
            raise InvalidTypedPlan(f"step {step_id}: {op} takes no value")
        if op in _VALUE_OPS and "value" not in item:
            raise InvalidTypedPlan(f"step {step_id}: {op} requires a value")
        reference = _parse_reference(item["ref"], step_id, known, limits)
        value = item.get("value")
        if op in _VALUE_OPS:
            value = _compile_value(value, step_id, known, limits, None, depth=1)
            if op == "in" and not isinstance(value, list):
                raise InvalidTypedPlan(f"step {step_id}: in requires a list value")
        references.append(reference)
        conditions.append(Condition(ref=reference, op=op, value=value))
    return tuple(conditions)


def _parse_reference(
    raw: Any, step_id: str, known: frozenset[str], limits: PlanLimits
) -> Reference:
    if not isinstance(raw, str) or len(raw) > 256:
        raise InvalidTypedPlan(f"step {step_id}: reference is invalid")
    parts = raw.split(".")
    if len(parts) < 2 or parts[1] != "output":
        raise InvalidTypedPlan(f"step {step_id}: reference must name <step>.output")
    target = parts[0]
    if target not in known:
        raise InvalidTypedPlan(f"step {step_id}: reference names an unknown step")
    if target == step_id:
        raise InvalidTypedPlan(f"step {step_id}: a step cannot reference itself")
    segments = parts[2:]
    if len(segments) > limits.max_path_segments:
        raise InvalidTypedPlan(f"step {step_id}: reference path is too long")
    path: list[str | int] = []
    for segment in segments:
        if not _PATH_KEY.match(segment):
            raise InvalidTypedPlan(f"step {step_id}: reference path is invalid")
        path.append(int(segment) if segment.isdigit() and len(segment) <= 6 else segment)
    return Reference(step_id=target, path=tuple(path))


class _Budget:
    """Running size allowance shared by every value copied for one step."""

    def __init__(self, units: int) -> None:
        self.remaining = units

    def charge(self, units: int, step_id: str) -> None:
        self.remaining -= units
        if self.remaining < 0:
            raise InvalidTypedPlan(f"step {step_id}: arguments exceed the total size limit")


_INT_LIMIT = 2**63


def _compile_value(
    value: Any,
    step_id: str,
    known: frozenset[str],
    limits: PlanLimits,
    references: list[Reference] | None,
    *,
    depth: int,
    budget: _Budget | None = None,
) -> Any:
    """Copy a bounded JSON value, turning permitted ``$ref`` forms into references."""
    if budget is None:
        budget = _Budget(limits.max_argument_units)
    if depth > limits.max_depth:
        raise InvalidTypedPlan(f"step {step_id}: argument nesting is too deep")
    budget.charge(1, step_id)
    if value is None or isinstance(value, bool):
        return value
    if _is_int(value):
        if not -_INT_LIMIT <= value < _INT_LIMIT:
            raise InvalidTypedPlan(f"step {step_id}: an integer is out of range")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidTypedPlan(f"step {step_id}: numbers must be finite")
        return value
    if isinstance(value, str):
        if len(value) > limits.max_string_chars:
            raise InvalidTypedPlan(f"step {step_id}: a string argument is too long")
        budget.charge(len(value), step_id)
        return value
    if isinstance(value, list | tuple):
        if len(value) > limits.max_collection_items:
            raise InvalidTypedPlan(f"step {step_id}: a list argument is too long")
        return [
            _compile_value(item, step_id, known, limits, references, depth=depth + 1, budget=budget)
            for item in value
        ]
    if isinstance(value, Mapping):
        if len(value) > limits.max_collection_items:
            raise InvalidTypedPlan(f"step {step_id}: an object argument is too large")
        keys = list(value)
        if any(isinstance(key, str) and key.startswith("$") for key in keys):
            if keys != ["$ref"] or references is None:
                raise InvalidTypedPlan(f"step {step_id}: unsupported special argument")
            reference = _parse_reference(value["$ref"], step_id, known, limits)
            references.append(reference)
            return reference
        compiled: dict[str, Any] = {}
        for key in keys:
            if not isinstance(key, str) or not key or len(key) > 64:
                raise InvalidTypedPlan(f"step {step_id}: argument names must be short strings")
            budget.charge(len(key), step_id)
            compiled[key] = _compile_value(
                value[key], step_id, known, limits, references, depth=depth + 1, budget=budget
            )
        return compiled
    raise InvalidTypedPlan(f"step {step_id}: arguments must be JSON values")


def _check_keys(
    mapping: Mapping[str, Any], allowed: frozenset[str], required: frozenset[str], label: str
) -> None:
    keys = set(mapping)
    if not all(isinstance(key, str) for key in keys):
        raise InvalidTypedPlan(f"{label} keys must be strings")
    unknown = keys - allowed
    if unknown:
        raise InvalidTypedPlan(f"{label} has unsupported fields: {', '.join(sorted(unknown))}")
    missing = required - keys
    if missing:
        raise InvalidTypedPlan(f"{label} is missing: {', '.join(sorted(missing))}")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---------------------------------------------------------------------------
# Canonical registry binding


def tool_specs_from_registry(
    registry: Any, *, config: Any = None, confirm_mutations: bool = False
) -> ToolSpecResolver:
    """Resolve plan tools from the canonical registry.

    Disabled, unavailable, prohibited and external MCP tools are not plannable.
    Sensitive tools always need confirmation. Trusted callers can require it
    for every mutation as well.
    """

    def resolve(name: str) -> ToolSpec | None:
        if name.startswith("mcp:"):
            return None
        tool = registry.get(name)
        if tool is None or not getattr(tool, "enabled", True):
            return None
        if config is not None and tool not in registry.available_tools(config):
            return None
        risk = getattr(tool, "risk", "safe")
        if risk == "prohibited":
            return None
        operation = ToolOperation(getattr(tool, "operation", "read"))
        return ToolSpec(
            operation=operation,
            confirmation_required=risk == "sensitive"
            or (confirm_mutations and operation is ToolOperation.MUTATION),
            verification_required=operation is ToolOperation.MUTATION,
        )

    return resolve


# ---------------------------------------------------------------------------
# Execution


class StepStatus(StrEnum):
    VERIFIED = "verified"
    COMPLETED = "completed"
    UNVERIFIED = "attempted_unverified"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


class PlanOutcome(StrEnum):
    COMPLETED = "completed"
    ATTEMPTED_UNVERIFIED = "attempted_unverified"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class StepOutcome:
    step_id: str
    tool: str
    status: StepStatus
    reason: str | None = None
    prior_verified_write: bool = False


@dataclass(frozen=True)
class TypedPlanResult:
    plan_id: str
    objective: str
    outcome: PlanOutcome
    steps: tuple[StepOutcome, ...]
    graph_result: ActionGraphResult = field(repr=False, compare=False)
    revalidated_reads: bool = False

    def report(self) -> str:
        """Deterministic account of what happened, without a model call."""
        lines = [f"Plan {self.outcome.value}: {self.objective}"]
        if self.revalidated_reads:
            lines.append("Rechecked the remaining plan using current observations.")
        for step in self.steps:
            suffix = f" ({step.reason})" if step.reason else ""
            if step.prior_verified_write:
                suffix += " (An earlier attempt was verified.)"
            lines.append(f"- {step.step_id} [{step.tool}]: {step.status.value}{suffix}")
        return "\n".join(lines)


class TypedPlanExecutor:
    """Run a compiled typed plan through the canonical action graph executor."""

    def __init__(
        self,
        dispatcher: ToolDispatcherProtocol,
        *,
        operation_resolver: Callable[[str], ToolOperation | str],
        confirmation_resolver: Callable[[ActionNode, dict[str, Any]], bool] | None = None,
        max_parallel_reads: int = 4,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dispatcher = dispatcher
        self._operation_resolver = operation_resolver
        self._confirmation_resolver = confirmation_resolver
        self._max_parallel_reads = max_parallel_reads
        self._clock = clock

    def execute(
        self,
        plan: TypedPlan,
        context: dict[str, Any] | None = None,
        *,
        deadline: float | None = None,
        journal: Any = None,
        document: Mapping[str, Any] | None = None,
        require_current: Callable[[], None] | None = None,
        revalidate_changed_reads: bool = False,
    ) -> TypedPlanResult:
        """Run *plan* once; with a ``PlanJournal`` every step is claimed and settled durably."""
        if not isinstance(plan, TypedPlan) or not isinstance(plan.graph, ActionGraph):
            raise TypeError("execute requires a compiled TypedPlan")
        if require_current is not None:
            require_current()
        dispatcher = self._dispatcher
        replay_mutation = None
        if journal is not None:
            from rex.actions.plan_journal import JournaledDispatcher  # noqa: PLC0415

            # Raises PlanJournalConflict for another owner's or another plan's ID.
            journal.begin(plan, document)
            journaled = JournaledDispatcher(
                self._dispatcher,
                journal,
                operation_resolver=self._operation_resolver,
                revalidate_changed_reads=revalidate_changed_reads,
            )
            dispatcher = journaled
            replay_mutation = journaled.replay_mutation
        plan_deadline = self._clock() + plan.deadline_seconds
        if deadline is not None:
            plan_deadline = min(plan_deadline, deadline)
        steps_by_action = {plan.action_id(step.step_id): step for step in plan.steps}

        def prepare(
            node: ActionNode, records: Mapping[str, ActionExecutionRecord]
        ) -> NodePreparation:
            return _prepare_step(plan, steps_by_action[node.action_id], records)

        executor = ActionGraphExecutor(
            dispatcher,
            operation_resolver=self._operation_resolver,
            confirmation_resolver=self._confirmation_resolver,
            max_parallel_reads=self._max_parallel_reads,
            node_preparer=prepare,
            mutation_replay=replay_mutation,
            require_current=require_current,
            clock=self._clock,
        )
        graph_result = executor.execute(plan.graph, context, deadline=plan_deadline)
        verified_steps, uncertain_steps = (
            journal.write_progress(plan) if journal is not None else (frozenset(), frozenset())
        )
        revalidated_reads = revalidate_changed_reads and any(
            record.success
            and record.tool_result is not None
            and READ_REVALIDATED_STAGE in record.tool_result.stages
            for record in graph_result.records.values()
        )
        return _summarize(
            plan,
            graph_result,
            uncertain_steps=uncertain_steps,
            revalidated_reads=revalidated_reads,
            previously_verified_steps=verified_steps if revalidate_changed_reads else frozenset(),
        )


_MISSING = object()


def _prepare_step(
    plan: TypedPlan, step: TypedStep, records: Mapping[str, ActionExecutionRecord]
) -> NodePreparation:
    def lookup(reference: Reference) -> Any:
        record = records.get(plan.action_id(reference.step_id))
        if record is None or not record.success or record.tool_result is None:
            return _MISSING
        if "journal_replay" in record.tool_result.stages:
            raise _UnavailableReference
        value: Any = record.tool_result.output
        for segment in reference.path:
            if isinstance(segment, int) and isinstance(value, list | tuple):
                if segment >= len(value):
                    return _MISSING
                value = value[segment]
            elif isinstance(value, Mapping) and str(segment) in value:
                value = value[str(segment)]
            else:
                return _MISSING
        return value

    try:
        for condition in step.when:
            if not _condition_holds(condition, lookup(condition.ref)):
                return NodePreparation(skip_reason=BRANCH_NOT_TAKEN)
        for condition in step.requires:
            if not _condition_holds(condition, lookup(condition.ref)):
                return NodePreparation(block_reason=PRECONDITION_NOT_MET)
        budget = _Budget(plan.limits.max_argument_units)
        resolved = _resolve(step.args, lookup, plan.limits, depth=0, budget=budget)
    except _UnavailableReference:
        return NodePreparation(block_reason=REFERENCE_UNAVAILABLE)
    except InvalidTypedPlan:
        return NodePreparation(block_reason=REFERENCE_OUT_OF_BOUNDS)
    return NodePreparation(args=resolved)


class _UnavailableReference(Exception):
    pass


def _resolve(
    value: Any,
    lookup: Callable[[Reference], Any],
    limits: PlanLimits,
    *,
    depth: int,
    budget: _Budget,
) -> Any:
    if isinstance(value, Reference):
        resolved = lookup(value)
        if resolved is _MISSING:
            raise _UnavailableReference
        # Treat tool output as untrusted data: bound it, charge it against the
        # step's shared budget so repeated references cannot amplify it, and
        # refuse any reference forms it contains.
        return _compile_value(
            resolved, "reference", frozenset(), limits, None, depth=depth, budget=budget
        )
    if isinstance(value, Mapping):
        return {
            key: _resolve(item, lookup, limits, depth=depth + 1, budget=budget)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_resolve(item, lookup, limits, depth=depth + 1, budget=budget) for item in value]
    budget.charge(1 + (len(value) if isinstance(value, str) else 0), "reference")
    return value


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, int | float) and isinstance(right, int | float):
        return left == right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list | tuple) and isinstance(right, list | tuple):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right


def _condition_holds(condition: Condition, observed: Any) -> bool:
    if condition.op == "exists":
        return observed is not _MISSING
    if condition.op == "absent":
        return observed is _MISSING
    if observed is _MISSING:
        return False
    if condition.op == "equals":
        return _json_equal(observed, condition.value)
    if condition.op == "not_equals":
        return not _json_equal(observed, condition.value)
    if condition.op == "in":
        return any(_json_equal(observed, item) for item in condition.value)
    if condition.op == "contains":
        if isinstance(observed, str):
            return isinstance(condition.value, str) and condition.value in observed
        if isinstance(observed, list | tuple):
            return any(_json_equal(item, condition.value) for item in observed)
        return False
    return False


_STATE_STATUS = {
    ActionState.VERIFIED: StepStatus.VERIFIED,
    ActionState.COMPLETED: StepStatus.COMPLETED,
    ActionState.UNVERIFIED: StepStatus.UNVERIFIED,
    ActionState.FAILED: StepStatus.FAILED,
    ActionState.CANCELLED: StepStatus.CANCELLED,
}
_PRE_DISPATCH = frozenset({ActionState.PLANNED})
_RAN_UNSETTLED = "The tool ran without a final outcome"


def _summarize(
    plan: TypedPlan,
    graph_result: ActionGraphResult,
    *,
    uncertain_steps: frozenset[str] = frozenset(),
    revalidated_reads: bool = False,
    previously_verified_steps: frozenset[str] = frozenset(),
) -> TypedPlanResult:
    outcomes: list[StepOutcome] = []
    for step in plan.steps:
        record = graph_result.records.get(plan.action_id(step.step_id))
        if step.step_id in uncertain_steps and (
            record is None or record.lifecycle.state is not ActionState.UNVERIFIED
        ):
            outcomes.append(
                StepOutcome(
                    step.step_id,
                    step.tool,
                    StepStatus.UNVERIFIED,
                    "A recorded attempt still has an unknown outcome",
                )
            )
            continue
        if record is None:
            outcomes.append(
                StepOutcome(step.step_id, step.tool, StepStatus.BLOCKED, "Not scheduled")
            )
            continue
        if record.skipped:
            outcomes.append(
                StepOutcome(step.step_id, step.tool, StepStatus.SKIPPED, record.skipped_reason)
            )
            continue
        result = record.tool_result
        handler_ran = result is not None and "execution" in tuple(result.stages or ())
        is_mutation = record.node.operation is ToolOperation.MUTATION
        status = _STATE_STATUS.get(record.lifecycle.state)
        if status is None:
            if result is not None and (handler_ran or record.lifecycle.state not in _PRE_DISPATCH):
                # The tool was reached but produced no terminal outcome (for
                # example it ran and then asked for confirmation). Never present
                # a possibly effective call as a step that was stopped beforehand.
                if is_mutation:
                    outcomes.append(
                        StepOutcome(step.step_id, step.tool, StepStatus.UNVERIFIED, _RAN_UNSETTLED)
                    )
                else:
                    outcomes.append(
                        StepOutcome(step.step_id, step.tool, StepStatus.FAILED, _RAN_UNSETTLED)
                    )
                continue
            reason = record.blocked_reason
            if result is not None and result.status == "confirmation_required":
                reason = "Confirmation is required before this action"
            outcomes.append(StepOutcome(step.step_id, step.tool, StepStatus.BLOCKED, reason))
            continue
        if status is StepStatus.COMPLETED and is_mutation:
            status = StepStatus.UNVERIFIED
        reason = None
        if status is StepStatus.UNVERIFIED:
            reason = (
                record.blocked_reason
                or (
                    result.detail
                    if result is not None and "journal_replay" in result.stages
                    else None
                )
                or "The tool did not independently verify the result"
            )
        elif result is not None and "journal_recheck" in result.stages:
            reason = result.detail
        outcomes.append(StepOutcome(step.step_id, step.tool, status, reason))

    outcomes = [
        (
            replace(item, prior_verified_write=True)
            if item.step_id in previously_verified_steps and item.status is not StepStatus.VERIFIED
            else item
        )
        for item in outcomes
    ]
    statuses = {item.status for item in outcomes}
    executed = statuses - {StepStatus.SKIPPED}
    if StepStatus.UNVERIFIED in statuses:
        outcome = PlanOutcome.ATTEMPTED_UNVERIFIED
    elif StepStatus.CANCELLED in statuses:
        outcome = PlanOutcome.CANCELLED
    elif executed and executed <= {StepStatus.VERIFIED, StepStatus.COMPLETED}:
        outcome = PlanOutcome.COMPLETED
    else:
        outcome = PlanOutcome.FAILED
    return TypedPlanResult(
        plan_id=plan.plan_id,
        objective=plan.objective,
        outcome=outcome,
        steps=tuple(outcomes),
        graph_result=graph_result,
        revalidated_reads=revalidated_reads,
    )


__all__ = [
    "BRANCH_NOT_TAKEN",
    "DEFAULT_LIMITS",
    "PRECONDITION_NOT_MET",
    "REFERENCE_OUT_OF_BOUNDS",
    "REFERENCE_UNAVAILABLE",
    "TYPED_PLAN_SCHEMA",
    "Condition",
    "InvalidTypedPlan",
    "PlanLimits",
    "PlanOutcome",
    "Reference",
    "StepOutcome",
    "StepStatus",
    "ToolSpec",
    "TypedPlan",
    "TypedPlanExecutor",
    "TypedPlanResult",
    "TypedStep",
    "compile_typed_plan",
    "parse_plan_text",
    "tool_specs_from_registry",
]
