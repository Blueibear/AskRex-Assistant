"""Request-local authority carried from AgentRuntime to canonical execution."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic_ns
from typing import TYPE_CHECKING

from rex.actions.lifecycle import ActionLifecycleSnapshot
from rex.context.budget import conservative_token_count
from rex.policy import PolicyDecision
from rex.runtime.cancellation import current_turn_cancellation
from rex.runtime.turn import ResponseMode, TurnContext
from rex.tools.registry import Tool, ToolRegistry

from .definition import AgentDefinition
from .run import AgentRun

if TYPE_CHECKING:
    from rex.memory import MemoryEntry

AgentAuthorizer = Callable[[str, PolicyDecision, bool], PolicyDecision]


class AgentInvocation:
    """The live scope shared by a run's async tasks and tool workers."""

    def __init__(
        self,
        turn: TurnContext,
        definition: AgentDefinition,
        run: AgentRun,
        registry: ToolRegistry | None,
        authorize: AgentAuthorizer,
        has_live_authority: Callable[[], bool],
        record_action: Callable[[str], None],
        *,
        record_action_outcome: Callable[[ActionLifecycleSnapshot], None],
        deadline_ns: int,
        max_tool_calls: int,
        max_tokens: int,
        max_input_tokens: int,
        max_read_retries: int,
        runtime_key: object,
        parent: AgentInvocation | None = None,
    ) -> None:
        self.turn = turn
        self.run = run
        self._runtime_key = runtime_key
        self._parent = parent
        self._delegation_used = False
        self._definition = definition
        self._registry = registry
        self._authorize = authorize
        self._has_live_authority = has_live_authority
        self._record_action = record_action
        self.record_action_outcome = record_action_outcome
        self.deadline_ns = deadline_ns
        self._remaining_tool_calls = max_tool_calls
        self._remaining_tokens = max_tokens
        self._max_input_tokens = max_input_tokens
        self.max_read_retries: int = (
            min(max_read_retries, parent.max_read_retries) if parent else max_read_retries
        )
        self._closed = False
        self._lock = Lock()
        self._memory_snapshot: tuple[bytes, tuple[str, ...]] | None = None

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def remaining_seconds(self) -> float:
        return max(0.0, (self.deadline_ns - monotonic_ns()) / 1_000_000_000)

    def _available(self) -> bool:
        with self._lock:
            return (
                not self._closed
                and not self.turn.cancellation.cancelled
                and self.remaining_seconds() > 0
            )

    def _scope_still_authorized(self) -> bool:
        return (
            self._available()
            and self._has_live_authority()
            and self._available()
            and (self._parent is None or self._parent.still_authorized())
            and self._available()
        )

    def still_authorized(self) -> bool:
        return (
            self.memory_still_authorized(before_read=self._scope_still_authorized)
            and self._scope_still_authorized()
        )

    def reserve_delegation(self, target: str, runtime_key: object) -> None:
        """Allow one child from a root run with an explicit target."""
        self.check_current()
        policy = self._definition.delegation_policy
        targets = policy.get("allowed_targets", [])
        if (
            self._runtime_key is not runtime_key
            or self._parent is not None
            or target == self.run.agent_id
            or not isinstance(targets, list)
            or target not in targets
            or policy.keys() - {"allowed_targets"}
        ):
            raise PermissionError("agent delegation is not authorized")
        with self._lock:
            if self._delegation_used or self._closed:
                raise PermissionError("agent delegation budget exhausted or closed")
            self._delegation_used = True

    def check_current(self) -> None:
        """Reject stale scope and recheck authority before using or returning data."""
        with self._lock:
            if self._closed or current_turn_cancellation() is not self.turn.cancellation:
                raise PermissionError("agent turn scope is unavailable")
        if self.remaining_seconds() <= 0:
            self.turn.cancellation.cancel("agent_deadline_exceeded")
        self.turn.cancellation.raise_if_cancelled()
        if not self.still_authorized():
            reason = (
                "agent_deadline_exceeded"
                if self.remaining_seconds() <= 0
                else "agent_authority_changed"
            )
            self.turn.cancellation.cancel(reason)
            self.turn.cancellation.raise_if_cancelled()

    def isolated_instructions(self, user_id: str | None) -> str:
        self.check_current()
        policy = self._definition.memory_policy
        if (
            user_id not in (None, self.turn.user_id)
            or policy.keys() - {"read_private_workspace"}
            or type(policy.get("read_private_workspace", False)) is not bool
        ):
            raise PermissionError("agent private memory access is unavailable")
        return self._definition.instructions

    def _read_memory(
        self, authorize: Callable[[], bool] | None
    ) -> tuple[tuple[MemoryEntry, ...], bytes | None]:
        from rex.memory import LongTermMemory

        return LongTermMemory.read_agent_context_entries(
            owner=self.run.owner_user_id,
            workspace=self.run.workspace_scope,
            agent_id=self.run.agent_id,
            authorize=authorize,
        )

    def private_memory_entries(self) -> tuple[MemoryEntry, ...]:
        self.check_current()
        if (
            self._parent is not None
            or self.turn.response_mode is ResponseMode.AUTOMATION
            or self._definition.memory_policy != {"read_private_workspace": True}
            or self._definition.memory_policy["read_private_workspace"] is not True
        ):
            return ()
        entries, revision = self._read_memory(self._scope_still_authorized)
        self.check_current()
        if revision is not None and entries:
            snapshot = (revision, tuple(entry.entry_id for entry in entries))
            with self._lock:
                if self._memory_snapshot is None:
                    self._memory_snapshot = snapshot
                if self._memory_snapshot != snapshot:
                    self.turn.cancellation.cancel("agent_authority_changed")
            self.check_current()
        return entries

    def memory_still_authorized(self, *, before_read: Callable[[], bool] | None = None) -> bool:
        snapshot = self._memory_snapshot
        if snapshot is None:
            return True
        if before_read is not None and not before_read():
            return False
        entries, current = self._read_memory(before_read)
        return snapshot == (current, tuple(entry.entry_id for entry in entries))

    def require_model(self, provider: str, model: str) -> None:
        self.check_current()
        if not self._allows_model(provider, model):
            raise PermissionError("model is outside the agent's local model policy")

    def _allows_model(self, provider: str, model: str) -> bool:
        policy = self._definition.model_policy
        providers = policy.get("allowed_providers", [])
        models = policy.get("allowed_models", [])
        return (
            provider == "transformers"
            and isinstance(providers, list)
            and provider in providers
            and isinstance(models, list)
            and model in models
            and not policy.keys() - {"allowed_providers", "allowed_models"}
            and (self._parent is None or self._parent._allows_model(provider, model))
        )

    def check_model_input(self, prompt: str) -> None:
        if self._parent is not None:
            self._parent.check_model_input(prompt)
        if (
            len(prompt) > self._max_input_tokens * 4
            or conservative_token_count(prompt) > self._max_input_tokens
        ):
            raise PermissionError("agent model input budget exceeded")

    def reserve_model_tokens(self, input_tokens: int, requested: int) -> int:
        self.check_current()
        return self._charge_model_tokens(input_tokens, requested)

    def _charge_model_tokens(self, input_tokens: int, requested: int) -> int:
        if input_tokens > self._max_input_tokens:
            raise PermissionError("agent model input budget exceeded")
        with self._lock:
            reserved = min(self._remaining_tokens, requested)
            if self._closed or reserved <= 0:
                raise PermissionError("agent model output budget exceeded")
            if self._parent is not None:
                reserved = self._parent._charge_model_tokens(input_tokens, reserved)
            self._remaining_tokens -= reserved
            return reserved

    def allows_tool(
        self,
        registry: ToolRegistry | None,
        tool: object,
        *,
        user_id: str,
    ) -> bool:
        # Start with explicitly bound safe local reads. Mutations and remote
        # providers require additional approval and trust integration first.
        if (
            registry is None
            or registry is not self._registry
            or not isinstance(tool, Tool)
            or user_id != self.turn.user_id
            or current_turn_cancellation() is not self.turn.cancellation
            or tool.source != "local"
            or tool.operation != "read"
            or tool.risk != "safe"
            or registry.get(tool.name) is not tool
        ):
            return False
        card = registry.capability_registry.get(tool.name)
        if card is None or card.static_signature() != tool.to_capability().static_signature():
            return False
        # Live policy reads can outlast the handler selected by the dispatcher.
        return self._allows_capability(tool.name) and registry.get(tool.name) is tool

    def authorize_tool(
        self, capability_id: str, canonical: PolicyDecision, source_trusted: bool
    ) -> PolicyDecision:
        if self.still_authorized():
            decision = self._authorize(capability_id, canonical, source_trusted)
            # Reading permissions can outlast the workspace, definition or monitor grant.
            if self.still_authorized():
                return decision
        return PolicyDecision(allowed=False, denied=True, reason="agent_authority_changed")

    def _allows_capability(self, capability_id: str) -> bool:
        canonical = PolicyDecision(allowed=True, reason="tool_policy")
        decision = self.authorize_tool(capability_id, canonical, True)
        return decision.allowed and not decision.denied and not decision.requires_approval

    def admit_tool_attempt(
        self, registry: ToolRegistry | None, tool: object, *, user_id: str, action_id: str
    ) -> bool:
        if not self.allows_tool(registry, tool, user_id=user_id) or not self._charge_tool():
            return False
        self._record_action(action_id)
        self.check_current()
        # Writing the journal may wait on another process. Recheck capability
        # grants after that wait, at the worker's dispatch boundary.
        return self.allows_tool(registry, tool, user_id=user_id)

    def _charge_tool(self) -> bool:
        with self._lock:
            if (
                self._closed
                or self.turn.cancellation.cancelled
                or self.remaining_seconds() <= 0
                or self._remaining_tool_calls == 0
            ):
                return False
            if self._parent is not None and not self._parent._charge_tool():
                return False
            self._remaining_tool_calls -= 1
            return True


_INVOCATION: ContextVar[AgentInvocation | None] = ContextVar("rex_agent_invocation", default=None)


def current_agent_invocation() -> AgentInvocation | None:
    return _INVOCATION.get()


@contextmanager
def agent_invocation_scope(invocation: AgentInvocation) -> Iterator[None]:
    token = _INVOCATION.set(invocation)
    try:
        yield
    finally:
        invocation.close()
        _INVOCATION.reset(token)
