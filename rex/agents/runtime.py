"""Internal agent invocation through the canonical turn engine."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime
from time import monotonic_ns
from typing import Generic, TypeVar

from rex.capabilities.registry import CapabilityRegistry
from rex.permissions import read_agent_workspace_grants
from rex.policy import PolicyDecision
from rex.proactivity.unattended import UnattendedAuthority, UnattendedKind, UnattendedTicket
from rex.runtime.cancellation import TurnCancelledError, await_with_cancellation
from rex.runtime.events import TurnEvent, TurnEventStream
from rex.runtime.turn import IdentityResolution, ResponseMode, TurnContext, TurnSource
from rex.runtime.turn_engine import TurnEngine
from rex.tools.registry import ToolRegistry

from .definition import AgentDefinition
from .invocation import (
    AgentAuthorizer,
    AgentInvocation,
    agent_invocation_scope,
    current_agent_invocation,
)
from .lifecycle import AgentLifecycle
from .policy import intersect_agent_policy, resolve_agent_limits
from .run import (
    AgentRun,
    AgentRunStatus,
    AgentRunStore,
    MonitorOccurrence,
    require_agent_turn_owner,
)
from .store import AgentDefinitionStore, AgentStoreCorruptRecordError

logger = logging.getLogger(__name__)
T = TypeVar("T")
GrantReader = Callable[[str], frozenset[str]]


class AgentAdmissionDenied(PermissionError):
    """The agent or workspace is unavailable before a run has been claimed."""


class AgentMonitorGrantDenied(PermissionError):
    """A current monitoring grant is missing before an occurrence is claimed."""


class AgentMonitorAdmissionCancelled(TurnCancelledError):
    """The monitor turn was cancelled before claiming its occurrence."""


class AgentResultWithheld(TurnCancelledError):
    """A finished run's result could not be returned under live authority."""


def _read_grants(reader: GrantReader, owner: str) -> frozenset[str]:
    grants = reader(owner)
    if not isinstance(grants, frozenset) or any(
        not isinstance(grant, str) or not grant for grant in grants
    ):
        raise ValueError("agent authority returned an invalid grant set")
    return grants


def _check_admission_cancelled(
    context: TurnContext, *, monitoring: bool = False, deadline_ns: int | None = None
) -> None:
    deadline = context.deadline_monotonic_ns if deadline_ns is None else deadline_ns
    if deadline is not None and monotonic_ns() >= deadline:
        context.cancellation.cancel("agent_deadline_exceeded")
    try:
        context.cancellation.raise_if_cancelled()
    except TurnCancelledError as exc:
        if monitoring:
            raise AgentMonitorAdmissionCancelled(exc.reason) from None
        raise


class AgentRuntime(Generic[T]):
    """Internal adapter for one trusted, scope-aware core pipeline.

    Canonical tool attempts enforce the live run scope. The supplied pipeline
    runs as trusted Core code and needs its own enforcement for model and memory
    access before any public interface can enable agent invocations.
    """

    def __init__(
        self,
        *,
        definitions: AgentDefinitionStore,
        runs: AgentRunStore,
        engine: TurnEngine,
        registry: CapabilityRegistry,
        read_permissions: GrantReader,
        pipeline: Callable[
            [
                TurnEventStream,
                AgentDefinition,
                AgentAuthorizer,
            ],
            Awaitable[T],
        ],
        read_workspaces: GrantReader = read_agent_workspace_grants,
        tools: ToolRegistry | None = None,
        unattended_authority: UnattendedAuthority | None = None,
    ) -> None:
        self._definitions = definitions
        self._runs = runs
        self._engine = engine
        if tools is not None and tools.capability_registry is not registry:
            raise ValueError("agent tool registry must use the configured capability registry")
        self._registry = registry
        self._tools = tools
        self._unattended_authority = unattended_authority
        self._read_workspaces = read_workspaces
        self._read_permissions = read_permissions
        self._pipeline = pipeline
        self._runtime_key = object()

    async def invoke(
        self,
        agent_id: str,
        context: TurnContext,
        *,
        workspace_scope: str,
        is_current_desktop_visit: Callable[[], bool] | None = None,
    ) -> tuple[AgentRun, T]:
        """Run a validated owner turn using current authority and ordered events."""
        started_ns = monotonic_ns()
        if current_agent_invocation() is not None:
            raise PermissionError("nested runs require authorized delegation")
        if context.response_mode is ResponseMode.AUTOMATION:
            raise PermissionError("unattended runs require explicit owner authorization")
        _check_admission_cancelled(context)
        if is_current_desktop_visit is not None and (
            context.source is not TurnSource.ELECTRON
            or context.response_mode is not ResponseMode.SCREEN
            or context.identity_resolution is not IdentityResolution.EXPLICIT
            or is_current_desktop_visit() is not True
        ):
            raise AgentAdmissionDenied("a current authenticated desktop visit is required")
        return await self._invoke(
            agent_id,
            context,
            workspace_scope=workspace_scope,
            started_ns=started_ns,
            is_current_desktop_visit=is_current_desktop_visit,
        )

    async def invoke_unattended_monitor(
        self,
        agent_id: str,
        context: TurnContext,
        *,
        workspace_scope: str,
        source: str,
        trigger_id: str,
        due_at: datetime,
        check_schedule: Callable[[AgentDefinition], bool] | None = None,
    ) -> tuple[AgentRun, T]:
        """Trusted trigger adapter for monitoring under a live PRX-02 owner grant."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.response_mode is not ResponseMode.AUTOMATION
        ):
            raise PermissionError("unattended monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        _check_admission_cancelled(context, monitoring=True)
        decision, ticket = authority.admit(owner, UnattendedKind.MONITOR, source)
        _check_admission_cancelled(context, monitoring=True)
        if not decision.allowed or ticket is None:
            raise AgentMonitorGrantDenied("unattended monitoring grant denied")
        return await self._invoke(
            agent_id,
            context,
            workspace_scope=workspace_scope,
            started_ns=started_ns,
            monitor_ticket=ticket,
            monitor_occurrence=MonitorOccurrence(ticket.source, trigger_id, due_at),
            check_schedule=check_schedule,
        )

    async def delegate(self, target_agent_id: str) -> tuple[AgentRun, T]:
        """Run an explicitly allowed child task without transferring private context."""
        started_ns = monotonic_ns()
        parent = current_agent_invocation()
        if parent is None:
            raise PermissionError("a live parent agent run is required")
        parent.reserve_delegation(target_agent_id, self._runtime_key)
        context = TurnContext.create(
            user_id=parent.turn.user_id,
            scope=parent.turn.scope,
            source=parent.turn.source,
            device_id=parent.turn.device_id,
            response_mode=parent.turn.response_mode,
            authorization=parent.turn.authorization,
            identity_resolution=parent.turn.identity_resolution,
            timeout_seconds=parent.remaining_seconds(),
        )
        result = await self._invoke(
            target_agent_id,
            context,
            workspace_scope=parent.run.workspace_scope,
            started_ns=started_ns,
            parent=parent,
        )
        parent.check_current()
        return result

    async def _invoke(
        self,
        agent_id: str,
        context: TurnContext,
        *,
        workspace_scope: str,
        started_ns: int,
        parent: AgentInvocation | None = None,
        monitor_ticket: UnattendedTicket | None = None,
        monitor_occurrence: MonitorOccurrence | None = None,
        check_schedule: Callable[[AgentDefinition], bool] | None = None,
        is_current_desktop_visit: Callable[[], bool] | None = None,
    ) -> tuple[AgentRun, T]:
        owner = require_agent_turn_owner(context)
        monitoring = monitor_occurrence is not None
        admission_deadline_ns = context.deadline_monotonic_ns
        if parent is not None and (
            admission_deadline_ns is None or parent.deadline_ns < admission_deadline_ns
        ):
            admission_deadline_ns = parent.deadline_ns

        def check_deadline(*, during_admission: bool = False) -> None:
            if parent is not None and parent.turn.cancellation.cancelled:
                context.cancellation.cancel(
                    parent.turn.cancellation.reason or "agent_authority_changed"
                )
            _check_admission_cancelled(
                context,
                monitoring=during_admission and monitoring,
                deadline_ns=admission_deadline_ns,
            )

        def check_admission_after_read() -> None:
            check_deadline(during_admission=True)
            if parent is not None:
                # A child authority read may finish after its parent was revoked.
                parent.check_current()
                check_deadline(during_admission=True)
            if is_current_desktop_visit is not None:
                current = is_current_desktop_visit() is True
                check_deadline(during_admission=True)
                if not current:
                    context.cancellation.cancel("agent_authority_changed")
                    context.cancellation.raise_if_cancelled()

        def require_desktop_definition_access() -> None:
            check_admission_after_read()
            try:
                allowed = workspace_scope in _read_grants(self._read_workspaces, owner)
            except Exception:
                check_admission_after_read()
                logger.warning(
                    "Agent workspace authority could not be rechecked for definition access"
                )
                raise AgentAdmissionDenied("trusted owner workspace is unavailable") from None
            check_admission_after_read()
            if not allowed:
                context.cancellation.cancel("agent_authority_changed")
                context.cancellation.raise_if_cancelled()

        check_deadline(during_admission=True)
        try:
            workspace_allowed = workspace_scope in _read_grants(self._read_workspaces, owner)
        except Exception:
            check_deadline(during_admission=True)
            logger.warning("Agent workspace authority could not be read for admission")
            raise AgentAdmissionDenied("trusted owner workspace is unavailable") from None
        check_admission_after_read()
        if not workspace_allowed:
            raise AgentAdmissionDenied("active agent and trusted owner workspace required")
        try:
            definition = self._definitions.get(
                owner,
                agent_id,
                actor_user_id=owner,
                require_current_access=(
                    require_desktop_definition_access
                    if is_current_desktop_visit is not None
                    else None
                ),
            )
        except AgentStoreCorruptRecordError:
            check_deadline(during_admission=True)
            logger.warning("Agent definition could not be read for admission")
            raise AgentAdmissionDenied("trusted owner agent definition is unavailable") from None
        check_deadline(during_admission=True)
        if (
            definition is None
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
            or definition.workspace_scope != workspace_scope
        ):
            raise AgentAdmissionDenied("active agent and trusted owner workspace required")
        try:
            limits = resolve_agent_limits(definition)
        except ValueError as exc:
            raise AgentAdmissionDenied(str(exc)) from None
        deadline_ns = started_ns + limits.wall_seconds * 1_000_000_000
        if admission_deadline_ns is not None:
            deadline_ns = min(deadline_ns, admission_deadline_ns)
        admission_deadline_ns = deadline_ns

        check_admission_after_read()
        try:
            admitted_permissions = _read_grants(self._read_permissions, owner)
        except Exception:
            check_deadline(during_admission=True)
            logger.warning("Agent permissions could not be read for admission")
            raise AgentAdmissionDenied("trusted owner permissions are unavailable") from None
        check_admission_after_read()

        run: AgentRun | None = None
        invocation: AgentInvocation | None = None
        terminal: TurnEvent | None = None

        def observe(event: TurnEvent) -> None:
            nonlocal terminal
            if event.is_terminal:
                terminal = event

        def within_read_window() -> bool:
            return (
                not context.cancellation.cancelled
                and (parent is None or not parent.turn.cancellation.cancelled)
                and monotonic_ns() < deadline_ns
            )

        def can_read_authority() -> bool:
            if not within_read_window():
                return False
            if is_current_desktop_visit is None:
                return True
            return is_current_desktop_visit() is True and within_read_window()

        def can_continue_authority_reads() -> bool:
            if not can_read_authority():
                return False
            # A child lookup can return after the parent's live scope was revoked.
            return parent is None or (parent.still_authorized() and can_read_authority())

        def authorize(
            capability_id: str, canonical: PolicyDecision, source_trusted: bool
        ) -> PolicyDecision:
            denied = PolicyDecision(allowed=False, denied=True, reason="agent_authority_changed")
            if not can_read_authority():
                return denied
            if parent is not None:
                canonical = parent.authorize_tool(capability_id, canonical, source_trusted)
                if not can_read_authority():
                    return denied
                if canonical.denied or not canonical.allowed:
                    return PolicyDecision(
                        allowed=False, denied=True, reason="canonical_policy_denied"
                    )
            workspaces = _read_grants(self._read_workspaces, owner)
            if workspace_scope not in workspaces or not can_continue_authority_reads():
                return denied
            current = self._definitions.get(owner, agent_id, actor_user_id=owner)
            if not can_continue_authority_reads():
                return denied
            if current is None or current != definition:
                return PolicyDecision(allowed=False, denied=True, reason="agent_definition_changed")
            permissions = _read_grants(self._read_permissions, owner)
            if not can_read_authority():
                return denied
            return intersect_agent_policy(
                current,
                principal_user_id=owner,
                workspace_scope=workspace_scope,
                authorized_workspaces=workspaces,
                principal_permissions=admitted_permissions & permissions,
                registry=self._registry,
                capability_id=capability_id,
                dispatch_policy=canonical,
                source_trusted=source_trusted,
            )

        def has_live_authority() -> bool:
            if not can_continue_authority_reads():
                return False
            if workspace_scope not in _read_grants(self._read_workspaces, owner):
                return False
            if not can_continue_authority_reads():
                return False
            current = self._definitions.get(owner, agent_id, actor_user_id=owner)
            if current != definition or not can_read_authority():
                return False
            if monitor_ticket is None:
                return True
            return (
                self._unattended_authority is not None
                and can_read_authority()
                and self._unattended_authority.recheck(monitor_ticket).allowed
                and can_read_authority()
                and (check_schedule is None or check_schedule(definition))
            )

        async def watch_authority(active_invocation: AgentInvocation) -> None:
            while True:
                await asyncio.sleep(0.2)
                try:
                    check_deadline()
                    authorized = active_invocation.still_authorized()
                    check_deadline()
                    if authorized:
                        continue
                except TurnCancelledError:
                    return
                except Exception:
                    logger.warning("Agent authorization could not be refreshed")
                context.cancellation.cancel("agent_authority_changed")
                return

        def check_live_authority(*, before_claim: bool = True) -> None:
            def scope_still_authorized() -> bool:
                return (
                    has_live_authority()
                    and can_read_authority()
                    and (parent is None or parent.still_authorized())
                    and can_read_authority()
                )

            check_deadline()
            try:
                authorized = (
                    invocation is None
                    or invocation.memory_still_authorized(before_read=scope_still_authorized)
                ) and scope_still_authorized()
            except Exception:
                if not before_claim:
                    raise
                check_deadline()
                logger.warning("Agent authority could not be rechecked before admission")
                raise AgentAdmissionDenied("agent admission authority is unavailable") from None
            # A synchronous grant read can outlast the deadline even under an async timeout.
            check_deadline()
            if not authorized:
                context.cancellation.cancel("agent_authority_changed")
            context.cancellation.raise_if_cancelled()

        async def execute(events: TurnEventStream) -> T:
            nonlocal run, invocation
            # TurnEngine rejects turn collisions and pre-cancellation before
            # calling this operation. Claim durable work only after admission.
            check_live_authority()
            admitted_run = self._runs.start(
                definition,
                context,
                workspace_scope=workspace_scope,
                parent_run_id=parent.run.run_id if parent else None,
                monitor_occurrence=monitor_occurrence,
                check_admission=check_live_authority,
            )
            run = admitted_run
            invocation = AgentInvocation(
                context,
                definition,
                admitted_run,
                self._tools,
                authorize,
                has_live_authority,
                lambda action_id: self._runs.record_action(admitted_run, action_id),
                record_action_outcome=lambda outcome: self._runs.record_action_outcome(
                    admitted_run, outcome
                ),
                deadline_ns=deadline_ns,
                max_tool_calls=limits.max_tool_calls,
                max_tokens=limits.max_tokens,
                max_input_tokens=limits.max_input_tokens,
                max_read_retries=limits.max_read_retries,
                runtime_key=self._runtime_key,
                parent=parent,
            )
            with agent_invocation_scope(invocation):
                invocation.check_current()
                timeout = asyncio.timeout(invocation.remaining_seconds())
                watchdog = asyncio.create_task(watch_authority(invocation))
                try:
                    async with timeout:
                        result = await await_with_cancellation(
                            self._pipeline(events, deepcopy(definition), invocation.authorize_tool)
                        )
                        invocation.check_current()
                        return result
                except TimeoutError:
                    if timeout.expired():
                        context.cancellation.cancel("agent_deadline_exceeded")
                        context.cancellation.raise_if_cancelled()
                    raise
                finally:
                    watchdog.cancel()
                    await asyncio.gather(watchdog, return_exceptions=True)

        try:
            result = await self._engine.execute_async(context, execute, on_event=observe)
        except BaseException as exc:
            if (
                run is None
                and monitor_occurrence is not None
                and isinstance(exc, TurnCancelledError)
            ):
                # The journal checks cancellation before inserting the occurrence.
                raise AgentMonitorAdmissionCancelled(exc.reason) from None
            if terminal is not None and run is not None:
                try:
                    self._runs.finish(run.run_id, terminal, workspace_scope=workspace_scope)
                except Exception:
                    # Keep the original execution or cancellation outcome.
                    logger.error("Could not persist the agent's terminal turn")
            raise
        if terminal is None or run is None:
            raise RuntimeError("agent turn ended without a run and terminal event")
        finished = self._runs.finish(run.run_id, terminal, workspace_scope=workspace_scope)
        # The terminal write can wait on another process. Recheck before
        # disclosing the result while preserving the persisted execution outcome.
        try:
            check_live_authority(before_claim=False)
        except TurnCancelledError as exc:
            raise AgentResultWithheld(exc.reason) from None
        except Exception:
            logger.warning("Agent result authority could not be refreshed")
            reason = "agent_authority_unavailable"
            context.cancellation.cancel(reason)
            raise AgentResultWithheld(context.cancellation.reason or reason) from None
        return finished, result

    def reconcile_interrupted(self, owner_user_id: str) -> tuple[AgentRun, ...]:
        """Close runs whose holding process ended without a terminal event.

        Interrupted runs keep their action links and are reported as outcome
        unknown. Nothing is retried or rolled back here.
        """
        runs = self._runs.reconcile_interrupted(actor_user_id=owner_user_id)
        if runs:
            logger.warning(
                "Agent runs interrupted before a terminal event", extra={"count": len(runs)}
            )
        return runs

    def monitor_was_claimed(
        self, occurrence: MonitorOccurrence, *, owner_user_id: str, workspace_scope: str
    ) -> bool:
        """Settle a trusted trigger's earlier claim without starting a new turn."""
        return self._runs.has_monitor_occurrence(
            occurrence, actor_user_id=owner_user_id, workspace_scope=workspace_scope
        )

    def cancel(self, run_id: str, *, actor_user_id: str, workspace_scope: str) -> bool:
        """Delegate cancellation of an owner-scoped live run to TurnEngine."""
        run = self._runs.get(run_id, actor_user_id=actor_user_id, workspace_scope=workspace_scope)
        if run is None or run.status is not AgentRunStatus.RUNNING:
            return False
        return self._engine.cancel_turn(run.turn_id, user_id=actor_user_id)
