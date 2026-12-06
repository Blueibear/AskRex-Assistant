"""Bounded fail-closed execution for canonical action dependency graphs."""

from __future__ import annotations

import concurrent.futures
import contextvars
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from rex.actions.graph import ActionGraph, ActionNode
from rex.actions.lifecycle import (
    ActionLifecycle,
    ActionLifecycleSnapshot,
    ActionState,
    has_matching_action_evidence,
    lifecycle_from_legacy_status,
)
from rex.runtime.cancellation import TurnCancelledError, current_turn_cancellation
from rex.tools.execution import ToolOperation
from rex.tools.protocol import ToolDispatcherProtocol, ToolResult

DEADLINE_BLOCK_REASON = "Plan deadline passed before dispatch"
PREPARATION_BLOCK_REASON = "Action preparation failed"


@dataclass(frozen=True)
class NodePreparation:
    """Trusted per-node decision made immediately before scheduling.

    Exactly one outcome applies: ``skip_reason`` (branch not taken),
    ``block_reason`` (fail closed) or ``args`` (the dispatch arguments).
    ``args=None`` with no reason dispatches the node's declared arguments.
    """

    args: Mapping[str, Any] | None = None
    skip_reason: str | None = None
    block_reason: str | None = None

    def __post_init__(self) -> None:
        outcomes = sum(
            value is not None for value in (self.args, self.skip_reason, self.block_reason)
        )
        if outcomes > 1:
            raise ValueError("a node preparation has exactly one outcome")


NodePreparer = Callable[[ActionNode, Mapping[str, "ActionExecutionRecord"]], NodePreparation]
MutationReplay = Callable[[str, dict[str, Any], dict[str, Any]], ToolResult | None]


@dataclass(frozen=True)
class ActionExecutionRecord:
    """Truthful scheduler result for one action node."""

    node: ActionNode
    lifecycle: ActionLifecycleSnapshot
    tool_result: ToolResult | None = None
    blocked_reason: str | None = None
    skipped_reason: str | None = None

    @property
    def skipped(self) -> bool:
        """True only when a trusted branch condition chose not to run the node."""
        return self.skipped_reason is not None and self.tool_result is None

    @property
    def success(self) -> bool:
        if self.blocked_reason is not None or self.skipped_reason is not None:
            return False
        if self.node.operation is ToolOperation.MUTATION:
            return self.lifecycle.state is ActionState.VERIFIED
        return self.lifecycle.success


@dataclass(frozen=True)
class ActionGraphResult:
    plan_id: str
    records: dict[str, ActionExecutionRecord]

    @property
    def success(self) -> bool:
        # A skipped branch is neither success nor failure, but a plan in which
        # nothing actually ran has not accomplished anything.
        records = tuple(self.records.values())
        return (
            bool(records)
            and all(record.success or record.skipped for record in records)
            and any(record.success for record in records)
        )


class ActionGraphExecutor:
    """Execute a validated graph without bypassing canonical tool authority."""

    def __init__(
        self,
        dispatcher: ToolDispatcherProtocol,
        *,
        operation_resolver: Callable[[str], ToolOperation | str],
        confirmation_resolver: Callable[[ActionNode, dict[str, Any]], bool] | None = None,
        max_parallel_reads: int = 4,
        node_preparer: NodePreparer | None = None,
        mutation_replay: MutationReplay | None = None,
        require_current: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_parallel_reads < 1:
            raise ValueError("max_parallel_reads must be at least 1")
        self._dispatcher = dispatcher
        self._operation_resolver = operation_resolver
        self._confirmation_resolver = confirmation_resolver
        self._max_parallel_reads = max_parallel_reads
        self._node_preparer = node_preparer
        self._mutation_replay = mutation_replay
        self._require_current = require_current
        self._clock = clock

    def execute(
        self,
        graph: ActionGraph,
        context: dict[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> ActionGraphResult:
        """Run *graph* once.

        ``deadline`` is an absolute value of this executor's monotonic clock.
        No node is dispatched at or after it; work already dispatched keeps its
        truthful outcome.
        """
        ambient = dict(context or {})
        records: dict[str, ActionExecutionRecord] = {}
        pending = list(graph.nodes)

        while pending:
            cancellation = current_turn_cancellation()
            if cancellation is not None and cancellation.cancelled:
                for node in pending:
                    records[node.action_id] = self._cancelled_record(graph, node)
                break

            self._block_failed_descendants(graph, pending, records)
            remaining = [node for node in pending if node.action_id not in records]
            if len(remaining) < len(pending):
                # A descendant can appear before the newly blocked dependency.
                pending = remaining
                continue

            ready = self._ready_nodes(graph, pending, records)
            if not ready:
                raise RuntimeError("validated action graph made no scheduling progress")

            prepared_args: dict[str, dict[str, Any]] = {}
            for node in tuple(ready):
                if self._deadline_passed(deadline):
                    records[node.action_id] = self._blocked_record(
                        graph, node, DEADLINE_BLOCK_REASON
                    )
                    continue
                preparation = self._prepare(node, records)
                if preparation.skip_reason is not None:
                    records[node.action_id] = self._skipped_record(
                        graph, node, preparation.skip_reason
                    )
                    continue
                if preparation.block_reason is not None:
                    records[node.action_id] = self._blocked_record(
                        graph, node, preparation.block_reason
                    )
                    continue
                if preparation.args is not None:
                    prepared_args[node.action_id] = dict(preparation.args)

            pending = [node for node in pending if node.action_id not in records]
            ready = [node for node in ready if node.action_id not in records]
            if not ready:
                continue

            batch = self._next_batch(ready)
            batch_records = self._execute_batch(graph, batch, ambient, prepared_args, deadline)
            records.update(batch_records)
            pending = [node for node in pending if node.action_id not in records]

        return ActionGraphResult(plan_id=graph.plan_id, records=records)

    def _deadline_passed(self, deadline: float | None) -> bool:
        return deadline is not None and self._clock() >= deadline

    def _prepare(
        self,
        node: ActionNode,
        records: dict[str, ActionExecutionRecord],
    ) -> NodePreparation:
        if self._node_preparer is None:
            return NodePreparation()
        try:
            preparation = self._node_preparer(node, MappingProxyType(dict(records)))
        except Exception:
            return NodePreparation(block_reason=PREPARATION_BLOCK_REASON)
        if not isinstance(preparation, NodePreparation):
            return NodePreparation(block_reason=PREPARATION_BLOCK_REASON)
        return preparation

    @staticmethod
    def _ready_nodes(
        graph: ActionGraph,
        pending: list[ActionNode],
        records: dict[str, ActionExecutionRecord],
    ) -> list[ActionNode]:
        del graph
        # A dependency whose branch was not taken is settled, not failed: its
        # dependants may run, but nothing can read an output it never produced.
        return [
            node
            for node in pending
            if all(dependency in records for dependency in node.dependencies)
            and all(
                records[dependency].success or records[dependency].skipped
                for dependency in node.dependencies
            )
        ]

    @classmethod
    def _block_failed_descendants(
        cls,
        graph: ActionGraph,
        pending: list[ActionNode],
        records: dict[str, ActionExecutionRecord],
    ) -> None:
        for node in pending:
            failed_dependencies = [
                dependency
                for dependency in node.dependencies
                if dependency in records
                and not records[dependency].success
                and not records[dependency].skipped
            ]
            if failed_dependencies:
                reason = "Blocked by unsuccessful dependency: " + ", ".join(failed_dependencies)
                records[node.action_id] = cls._blocked_record(graph, node, reason)

    def _is_confirmed(
        self, node: ActionNode, args: dict[str, Any], ambient: dict[str, Any]
    ) -> bool:
        if self._confirmation_resolver is None:
            return False
        try:
            # Review the resolved action without sharing the dispatch inputs.
            reviewed = replace(node, args=deepcopy(args))
            review_context = deepcopy(ambient)
            return (
                self._confirmation_resolver(reviewed, review_context) is True
                and reviewed.args == args
                and review_context == ambient
            )
        except Exception:
            return False

    def _operation_block_reason(self, node: ActionNode) -> str | None:
        try:
            canonical = ToolOperation(self._operation_resolver(node.tool_name))
        except Exception:
            return "Canonical tool operation metadata is unavailable"
        if canonical is not node.operation:
            return "Declared operation does not match canonical tool operation metadata"
        return None

    def _next_batch(self, ready: list[ActionNode]) -> list[ActionNode]:
        first = ready[0]
        if first.confirmation_required or first.operation is ToolOperation.MUTATION:
            return [first]

        batch: list[ActionNode] = []
        claimed: set[str] = set()
        for node in ready:
            if (
                node.confirmation_required
                or node.operation is ToolOperation.MUTATION
                or len(batch) >= self._max_parallel_reads
            ):
                break
            resources = set(node.conflict_keys) or {"*"}
            conflicts = "*" in resources or "*" in claimed or bool(resources & claimed)
            if batch and conflicts:
                break
            batch.append(node)
            claimed.update(resources)
        return batch or [first]

    def _execute_batch(
        self,
        graph: ActionGraph,
        batch: list[ActionNode],
        ambient: dict[str, Any],
        prepared_args: dict[str, dict[str, Any]],
        deadline: float | None,
    ) -> dict[str, ActionExecutionRecord]:
        if len(batch) == 1:
            node = batch[0]
            return {
                node.action_id: self._execute_node(
                    graph,
                    node,
                    ambient,
                    prepared_args.get(node.action_id),
                    deadline,
                )
            }

        records: dict[str, ActionExecutionRecord] = {}
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(self._max_parallel_reads, len(batch))
        ) as pool:
            futures = {
                pool.submit(
                    contextvars.copy_context().run,
                    self._execute_node,
                    graph,
                    node,
                    ambient,
                    prepared_args.get(node.action_id),
                    deadline,
                ): node
                for node in batch
            }
            for future, node in futures.items():
                records[node.action_id] = future.result()
        return records

    def _execute_node(
        self,
        graph: ActionGraph,
        node: ActionNode,
        ambient: dict[str, Any],
        args: dict[str, Any] | None = None,
        deadline: float | None = None,
    ) -> ActionExecutionRecord:
        blocked = self._dispatch_block(graph, node, deadline)
        if blocked is not None:
            return blocked

        dispatch_args = dict(node.args) if args is None else dict(args)
        context = {
            **ambient,
            "request_id": node.action_id,
            "plan_id": graph.plan_id,
            "confirmed": False,
        }
        result = None
        if (
            node.confirmation_required
            and node.operation is ToolOperation.MUTATION
            and self._mutation_replay is not None
        ):
            try:
                result = self._mutation_replay(node.tool_name, dispatch_args, context)
            except TurnCancelledError:
                return self._cancelled_record(graph, node)
            except Exception:
                return self._failed_record(graph, node, "Could not read the recorded action")
            blocked = self._dispatch_block(graph, node, deadline)
            if blocked is not None:
                return blocked
        if result is None and node.confirmation_required:
            confirmed = self._is_confirmed(node, dispatch_args, ambient)
            blocked = self._dispatch_block(graph, node, deadline)
            if blocked is not None:
                return blocked
            if not confirmed:
                return self._blocked_record(
                    graph, node, "Confirmation is required before scheduling this action"
                )
            context["confirmed"] = True
        if result is None:
            try:
                result = self._dispatcher.dispatch(node.tool_name, dispatch_args, context)
            except TurnCancelledError:
                return self._cancelled_record(graph, node)
            except Exception as exc:
                return self._failed_record(graph, node, str(exc))

        lifecycle = result.lifecycle
        if not has_matching_action_evidence(
            lifecycle, result.status, action_id=node.action_id, plan_id=graph.plan_id
        ):
            return ActionExecutionRecord(
                node=node,
                lifecycle=lifecycle_from_legacy_status(
                    "unverified", action_id=node.action_id, plan_id=graph.plan_id
                ),
                blocked_reason="Tool result lacks matching action evidence",
            )
        if lifecycle is None:
            lifecycle = lifecycle_from_legacy_status(
                result.status, action_id=node.action_id, plan_id=graph.plan_id
            )
        if lifecycle.state is ActionState.COMPLETED and (
            node.operation is ToolOperation.MUTATION or node.verification_required
        ):
            lifecycle = lifecycle_from_legacy_status(
                "unverified",
                action_id=node.action_id,
                plan_id=graph.plan_id,
            )
        return ActionExecutionRecord(node=node, lifecycle=lifecycle, tool_result=result)

    def _dispatch_block(
        self, graph: ActionGraph, node: ActionNode, deadline: float | None
    ) -> ActionExecutionRecord | None:
        cancellation = current_turn_cancellation()
        if cancellation is not None and cancellation.cancelled:
            return self._cancelled_record(graph, node)
        if self._deadline_passed(deadline):
            return self._blocked_record(graph, node, DEADLINE_BLOCK_REASON)
        if not node.authorized:
            return self._blocked_record(
                graph, node, "Authorization is required before scheduling this action"
            )
        reason = self._operation_block_reason(node)
        if reason is not None:
            return self._blocked_record(graph, node, reason)
        if self._require_current is not None:
            try:
                self._require_current()
            except TurnCancelledError:
                return self._cancelled_record(graph, node)
            except Exception:
                return self._blocked_record(graph, node, "Current action authority is unavailable")
            if self._deadline_passed(deadline):
                return self._blocked_record(graph, node, DEADLINE_BLOCK_REASON)
        return None

    @staticmethod
    def _blocked_record(
        graph: ActionGraph,
        node: ActionNode,
        reason: str,
    ) -> ActionExecutionRecord:
        lifecycle = ActionLifecycle.create(
            action_id=node.action_id,
            plan_id=graph.plan_id,
        ).snapshot()
        return ActionExecutionRecord(node=node, lifecycle=lifecycle, blocked_reason=reason)

    @staticmethod
    def _skipped_record(
        graph: ActionGraph,
        node: ActionNode,
        reason: str,
    ) -> ActionExecutionRecord:
        lifecycle = ActionLifecycle.create(
            action_id=node.action_id,
            plan_id=graph.plan_id,
        ).snapshot()
        return ActionExecutionRecord(node=node, lifecycle=lifecycle, skipped_reason=reason)

    @staticmethod
    def _cancelled_record(graph: ActionGraph, node: ActionNode) -> ActionExecutionRecord:
        lifecycle = ActionLifecycle.create(
            action_id=node.action_id,
            plan_id=graph.plan_id,
        ).transition(ActionState.CANCELLED, evidence_ref="scheduler:cancelled")
        return ActionExecutionRecord(node=node, lifecycle=lifecycle)

    @staticmethod
    def _failed_record(
        graph: ActionGraph,
        node: ActionNode,
        detail: str,
    ) -> ActionExecutionRecord:
        lifecycle = ActionLifecycle.create(
            action_id=node.action_id,
            plan_id=graph.plan_id,
        ).transition(ActionState.FAILED, evidence_ref="scheduler:dispatch_failed")
        return ActionExecutionRecord(
            node=node,
            lifecycle=lifecycle,
            blocked_reason=detail,
        )


__all__ = [
    "DEADLINE_BLOCK_REASON",
    "PREPARATION_BLOCK_REASON",
    "ActionExecutionRecord",
    "ActionGraphExecutor",
    "ActionGraphResult",
    "NodePreparation",
    "NodePreparer",
]
