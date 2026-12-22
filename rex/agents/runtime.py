"""Internal agent invocation through the canonical turn engine."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from time import monotonic_ns
from typing import Generic, TypeVar

from rex.capabilities.registry import CapabilityRegistry
from rex.permissions import read_agent_workspace_grant_revision
from rex.policy import PolicyDecision
from rex.proactivity.file_observation import FILE_CHANGE_MAX_AGE, FileObservation
from rex.proactivity.unattended import (
    CALENDAR_AGENT_START_WINDOW,
    AgentConsentTarget,
    FileAgentApproval,
    HomeLightAgentApproval,
    InboxAgentApproval,
    RepositoryAgentApproval,
    TimerAgentApproval,
    UnattendedAuthority,
    UnattendedGrant,
    UnattendedKind,
    UnattendedTicket,
)
from rex.proactivity.webhook_source import WebhookSender
from rex.runtime.cancellation import TurnCancelledError, await_with_cancellation
from rex.runtime.events import EventKind, TurnEvent, TurnEventStream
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
from .policy import (
    AgentLimits,
    intersect_agent_policy,
    resolve_agent_limits,
    supports_agent_execution_policy,
)
from .run import (
    FILE_AGENT_SOURCE,
    HOME_LIGHT_AGENT_SOURCE,
    HOME_LIGHT_OCCURRENCE_MAX_AGE,
    INBOX_AGENT_SOURCE,
    REPOSITORY_AGENT_SOURCE,
    TIMER_AGENT_SOURCE,
    WEBHOOK_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRun,
    AgentRunStatus,
    AgentRunStore,
    MonitorOccurrence,
    require_agent_turn_owner,
)
from .store import AgentDefinitionStore, AgentStoreCorruptRecordError, definition_revision

logger = logging.getLogger(__name__)
T = TypeVar("T")
GrantReader = Callable[[str], frozenset[str]]


class AgentAdmissionDenied(PermissionError):
    """The agent or workspace is unavailable before a run has been claimed."""


class AgentMonitorGrantDenied(PermissionError):
    """A current monitoring grant is missing before an occurrence is claimed."""


class AgentMonitorJournalUnavailable(AgentAdmissionDenied):
    """The journal could not settle an unattended occurrence."""


class AgentMonitorAdmissionCancelled(TurnCancelledError):
    """The monitor turn was cancelled before claiming its occurrence."""


class AgentResultWithheld(TurnCancelledError):
    """The terminal journal or live authority could not support result delivery."""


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
        read_workspaces: GrantReader | None = None,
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
        expected_workspace_revision: str | None = None,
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
            expected_workspace_revision=expected_workspace_revision,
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
        monitoring_ticket: UnattendedTicket | None = None,
        expected_workspace_revision: str | None = None,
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
        if isinstance(source, str) and source.strip().lower() in {"calendar", "calendar_agent"}:
            # Feed read consent cannot authorize running an agent on a calendar event.
            raise AgentMonitorGrantDenied("calendar agent monitoring requires exact review")
        if isinstance(source, str) and source.strip().lower() == INBOX_AGENT_SOURCE:
            raise AgentMonitorGrantDenied("Inbox agent monitoring requires exact review")
        if isinstance(source, str) and source.strip().lower() == HOME_LIGHT_AGENT_SOURCE:
            raise AgentMonitorGrantDenied("Home Assistant light monitoring requires exact review")
        if isinstance(source, str) and source.strip().lower() == REPOSITORY_AGENT_SOURCE:
            raise AgentMonitorGrantDenied("Repository monitoring requires exact review")
        if isinstance(source, str) and source.strip().lower() == TIMER_AGENT_SOURCE:
            raise AgentMonitorGrantDenied("Timer monitoring requires exact review")
        if isinstance(source, str) and source.strip().lower() == FILE_AGENT_SOURCE:
            raise AgentMonitorGrantDenied("File monitoring requires exact review")
        if isinstance(source, str) and source.strip().lower() == WEBHOOK_AGENT_SOURCE:
            raise AgentMonitorGrantDenied("Webhook monitoring requires exact review")
        if monitoring_ticket is None:
            _, ticket = authority.admit(owner, UnattendedKind.MONITOR, source)
        else:
            ticket = monitoring_ticket
            if (
                source != "schedule"
                or ticket.owner_user_id != owner
                or ticket.kind is not UnattendedKind.MONITOR
                or ticket.source != source
                or ticket.channel is not None
                or ticket.action_class is not None
                or ticket.binding_digest is not None
            ):
                raise AgentMonitorGrantDenied("scheduled monitoring grant no longer applies")
            if not authority.recheck(ticket).allowed:
                ticket = None
        _check_admission_cancelled(context, monitoring=True)
        if ticket is None:
            raise AgentMonitorGrantDenied("unattended monitoring grant denied")
        return await self._invoke(
            agent_id,
            context,
            workspace_scope=workspace_scope,
            started_ns=started_ns,
            check_monitor=lambda _before_claim: authority.recheck(ticket).allowed,
            monitor_occurrence=MonitorOccurrence(ticket.source, trigger_id, due_at),
            check_schedule=check_schedule,
            expected_workspace_revision=expected_workspace_revision,
        )

    async def invoke_calendar_monitor(
        self,
        context: TurnContext,
        *,
        monitor: UnattendedTicket,
        approval: UnattendedGrant,
        occurrence: MonitorOccurrence,
        source_is_current: Callable[[], bool],
        expected_workspace_revision: str | None = None,
    ) -> tuple[AgentRun, T]:
        """Admit an opaque event from the resident calendar poll."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        target = approval.calendar_agent_target
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.source is not TurnSource.ASSISTANT
            or context.response_mode is not ResponseMode.AUTOMATION
            or occurrence.source != "calendar_agent"
            or target is None
        ):
            raise AgentMonitorGrantDenied("calendar agent monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        _check_admission_cancelled(context, monitoring=True)
        if (
            monitor.owner_user_id != owner
            or approval.owner_user_id != owner
            or not approval.created_at <= occurrence.due_at <= monitor.admitted_at
            or monitor.admitted_at - occurrence.due_at > CALENDAR_AGENT_START_WINDOW
        ):
            raise AgentMonitorGrantDenied("calendar occurrence is outside its approved window")

        def check_monitor(before_claim: bool) -> bool:
            return (
                source_is_current() is True
                and authority.admit_calendar_agent(
                    monitor, occurrence_due_at=occurrence.due_at if before_claim else None
                )
                == approval
                and source_is_current() is True
            )

        if not check_monitor(True):
            raise AgentMonitorGrantDenied(
                "calendar agent approval or occurrence is no longer current"
            )
        _check_admission_cancelled(context, monitoring=True)
        return await self._invoke(
            target.agent_id,
            context,
            workspace_scope=target.workspace_scope,
            started_ns=started_ns,
            check_monitor=check_monitor,
            monitor_occurrence=occurrence,
            check_schedule=lambda definition: definition_revision(definition)
            == target.definition_digest,
            expected_workspace_revision=expected_workspace_revision,
        )

    async def invoke_inbox_monitor(
        self,
        context: TurnContext,
        *,
        approval: InboxAgentApproval,
        mailbox_key: str,
        occurrence: MonitorOccurrence,
        source_is_current: Callable[[], bool],
        expected_workspace_revision: str | None = None,
    ) -> tuple[AgentRun, T]:
        """Admit a fresh opaque Inbox observation from trusted Core code."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        target = approval.grant.inbox_agent_target
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.source is not TurnSource.ASSISTANT
            or context.response_mode is not ResponseMode.AUTOMATION
            or occurrence.source != INBOX_AGENT_SOURCE
            or target is None
        ):
            raise AgentMonitorGrantDenied("Inbox agent monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        _check_admission_cancelled(context, monitoring=True)
        if approval.grant.owner_user_id != owner:
            raise AgentMonitorGrantDenied("Inbox approval owner changed")

        def check_monitor(before_claim: bool) -> bool:
            return (
                source_is_current() is True
                and authority.inbox_agent_approval(
                    owner,
                    mailbox_key,
                    observation_since=occurrence.due_at if before_claim else None,
                )
                == approval
                and source_is_current() is True
            )

        if not check_monitor(True):
            raise AgentMonitorGrantDenied("Inbox approval or observation is no longer current")
        _check_admission_cancelled(context, monitoring=True)
        return await self._invoke(
            target.agent_id,
            context,
            workspace_scope=target.workspace_scope,
            started_ns=started_ns,
            check_monitor=check_monitor,
            monitor_occurrence=occurrence,
            check_schedule=lambda definition: definition_revision(definition)
            == target.definition_digest,
            expected_workspace_revision=expected_workspace_revision,
        )

    async def invoke_home_light_monitor(
        self,
        context: TurnContext,
        *,
        approval: HomeLightAgentApproval,
        occurrence: MonitorOccurrence,
        source_is_current: Callable[[], bool],
        expected_workspace_revision: str | None = None,
    ) -> tuple[AgentRun, T]:
        """Admit a fresh transition from the trusted resident Home Assistant poll."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        target = approval.grant.home_light_agent_target
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.source is not TurnSource.ASSISTANT
            or context.response_mode is not ResponseMode.AUTOMATION
            or occurrence.source != HOME_LIGHT_AGENT_SOURCE
            or target is None
        ):
            raise AgentMonitorGrantDenied("Home Assistant light monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        _check_admission_cancelled(context, monitoring=True)
        if approval.grant.owner_user_id != owner or occurrence.due_at <= approval.grant.created_at:
            raise AgentMonitorGrantDenied(
                "Home Assistant light observation is outside its approval"
            )

        def fresh() -> bool:
            elapsed = datetime.now(UTC) - occurrence.due_at
            return timedelta(0) <= elapsed <= HOME_LIGHT_OCCURRENCE_MAX_AGE

        def check_monitor(before_claim: bool) -> bool:
            return (
                (not before_claim or fresh())
                and source_is_current() is True
                and authority.home_light_agent_approval(owner) == approval
                and source_is_current() is True
                and (not before_claim or fresh())
            )

        if not check_monitor(True):
            raise AgentMonitorGrantDenied("Home Assistant light approval or transition is stale")
        _check_admission_cancelled(context, monitoring=True)
        return await self._invoke(
            target.agent.agent_id,
            context,
            workspace_scope=target.agent.workspace_scope,
            started_ns=started_ns,
            check_monitor=check_monitor,
            monitor_occurrence=occurrence,
            check_schedule=lambda definition: definition_revision(definition)
            == target.agent.definition_digest,
            expected_workspace_revision=expected_workspace_revision,
        )

    async def invoke_repository_monitor(
        self,
        context: TurnContext,
        *,
        approval: RepositoryAgentApproval,
        occurrence: MonitorOccurrence,
        source_is_current: Callable[[], bool],
        expected_workspace_revision: str | None = None,
    ) -> tuple[AgentRun, T]:
        """Admit one fresh archive-state transition from a trusted repository poll."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        target = approval.grant.repository_agent_target
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.source is not TurnSource.ASSISTANT
            or context.response_mode is not ResponseMode.AUTOMATION
            or occurrence.source != REPOSITORY_AGENT_SOURCE
            or target is None
        ):
            raise AgentMonitorGrantDenied("Repository monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        _check_admission_cancelled(context, monitoring=True)
        if (
            approval.grant.owner_user_id != owner
            or not approval.grant.created_at < occurrence.due_at < approval.grant.expires_at
        ):
            raise AgentMonitorGrantDenied("Repository observation is outside its approval")

        def fresh() -> bool:
            return timedelta(0) <= datetime.now(UTC) - occurrence.due_at <= timedelta(seconds=150)

        def check_monitor(before_claim: bool) -> bool:
            return (
                (not before_claim or fresh())
                and source_is_current() is True
                and authority.repository_agent_approval(owner) == approval
                and source_is_current() is True
                and (not before_claim or fresh())
            )

        if not check_monitor(True):
            raise AgentMonitorGrantDenied("Repository approval or observation is stale")
        _check_admission_cancelled(context, monitoring=True)
        return await self._invoke(
            target.agent.agent_id,
            context,
            workspace_scope=target.agent.workspace_scope,
            started_ns=started_ns,
            check_monitor=check_monitor,
            monitor_occurrence=occurrence,
            check_schedule=lambda definition: definition_revision(definition)
            == target.agent.definition_digest,
            expected_workspace_revision=expected_workspace_revision,
        )

    async def invoke_timer_monitor(
        self,
        context: TurnContext,
        *,
        approval: TimerAgentApproval,
        occurrence: MonitorOccurrence,
        source_is_current: Callable[[], bool],
        expected_workspace_revision: str | None = None,
    ) -> tuple[AgentRun, T]:
        """Enter the canonical runtime for one reviewed, persisted timer expiry."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        target = approval.grant.timer_agent_target
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.source is not TurnSource.ASSISTANT
            or context.response_mode is not ResponseMode.AUTOMATION
            or occurrence.source != TIMER_AGENT_SOURCE
            or target is None
        ):
            raise AgentMonitorGrantDenied("Timer monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        _check_admission_cancelled(context, monitoring=True)
        if (
            approval.grant.owner_user_id != owner
            or occurrence.due_at != target.deadline
            or occurrence.trigger_id != target.occurrence_key(owner)
        ):
            raise AgentMonitorGrantDenied("Timer expiry does not match its review")

        def check_monitor(_before_claim: bool) -> bool:
            return (
                authority.timer_agent_approval(owner) == approval
                and source_is_current() is True
                and authority.timer_agent_approval(owner) == approval
            )

        if not check_monitor(True):
            raise AgentMonitorGrantDenied("Timer approval or expiry is stale")
        _check_admission_cancelled(context, monitoring=True)
        return await self._invoke(
            target.agent.agent_id,
            context,
            workspace_scope=target.agent.workspace_scope,
            started_ns=started_ns,
            check_monitor=check_monitor,
            monitor_occurrence=occurrence,
            check_schedule=lambda definition: definition_revision(definition)
            == target.agent.definition_digest,
            expected_workspace_revision=expected_workspace_revision,
        )

    async def invoke_file_monitor(
        self,
        context: TurnContext,
        *,
        approval: FileAgentApproval,
        observation: FileObservation,
        source_is_current: Callable[[], bool],
        expected_workspace_revision: str | None = None,
    ) -> tuple[AgentRun, T]:
        """Admit a fresh metadata change from the exact reviewed private file."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.source is not TurnSource.ASSISTANT
            or context.response_mode is not ResponseMode.AUTOMATION
        ):
            raise AgentMonitorGrantDenied("File monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        _check_admission_cancelled(context, monitoring=True)
        grant = approval.grant
        if (
            grant.owner_user_id != owner
            or grant.source != FILE_AGENT_SOURCE
            or (observation.grant_id, observation.revision) != (grant.grant_id, approval.revision)
            or not grant.created_at < observation.captured_at < grant.expires_at
        ):
            raise AgentMonitorGrantDenied("File observation does not match its approval")
        target = approval.source.target
        occurrence = MonitorOccurrence(
            FILE_AGENT_SOURCE,
            approval.source.change_key(observation.metadata),
            observation.captured_at,
        )

        def fresh() -> bool:
            return timedelta(0) <= datetime.now(UTC) - occurrence.due_at <= FILE_CHANGE_MAX_AGE

        def check_monitor(before_claim: bool) -> bool:
            return (
                (not before_claim or fresh())
                and source_is_current() is True
                and authority.file_agent_approval_is_current(owner, approval)
                and source_is_current() is True
                and (not before_claim or fresh())
            )

        if not check_monitor(True):
            raise AgentMonitorGrantDenied("File approval or observation is stale")
        _check_admission_cancelled(context, monitoring=True)
        return await self._invoke(
            target.agent_id,
            context,
            workspace_scope=target.workspace_scope,
            started_ns=started_ns,
            check_monitor=check_monitor,
            monitor_occurrence=occurrence,
            check_schedule=lambda definition: definition_revision(definition)
            == target.definition_digest,
            expected_workspace_revision=expected_workspace_revision,
        )

    async def invoke_webhook_monitor(
        self,
        context: TurnContext,
        *,
        sender: WebhookSender,
        target: AgentConsentTarget,
        authenticate: Callable[[bool], MonitorOccurrence],
        acknowledge: Callable[[], None],
    ) -> tuple[AgentRun, T]:
        """Admit the private webhook through the current unattended owner grant."""
        started_ns = monotonic_ns()
        authority = self._unattended_authority
        if (
            authority is None
            or current_agent_invocation() is not None
            or context.source is not TurnSource.ASSISTANT
            or context.response_mode is not ResponseMode.AUTOMATION
        ):
            raise AgentMonitorGrantDenied("Webhook monitoring is unavailable")
        owner = require_agent_turn_owner(context)
        if sender.owner_user_id != owner:
            raise AgentMonitorGrantDenied("Webhook owner does not match")
        _check_admission_cancelled(context, monitoring=True)
        ticket = authority.admit_webhook_agent(owner, sender.consent_binding(target))
        if ticket is None or not authority.recheck(ticket).allowed:
            raise AgentMonitorGrantDenied("Webhook consent is not current")

        def read_workspace() -> str | None:
            try:
                return self._workspace_grant_revision(owner, target.workspace_scope)
            except Exception:
                logger.warning("Private webhook workspace authority could not be read")
                return None

        workspace_revision = read_workspace()
        if workspace_revision is None or not authority.recheck(ticket).allowed:
            raise AgentMonitorGrantDenied("Webhook workspace or consent is not current")

        def require_current_scope() -> None:
            _check_admission_cancelled(context, monitoring=True)
            if read_workspace() != workspace_revision or not authority.recheck(ticket).allowed:
                raise AgentMonitorGrantDenied("Webhook workspace or consent changed")
            _check_admission_cancelled(context, monitoring=True)

        try:
            definition = self._definitions.get(
                owner,
                target.agent_id,
                actor_user_id=owner,
                require_current_access=require_current_scope,
            )
        except AgentStoreCorruptRecordError:
            raise AgentMonitorGrantDenied("Webhook agent definition is unavailable") from None
        if (
            definition is None
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
            or definition.workspace_scope != target.workspace_scope
            or definition_revision(definition) != target.definition_digest
            or not supports_agent_execution_policy(definition)
        ):
            raise AgentMonitorGrantDenied("Webhook agent definition is no longer eligible")

        require_current_scope()
        occurrence = authenticate(True)
        if occurrence.source != WEBHOOK_AGENT_SOURCE:
            raise AgentMonitorGrantDenied("Webhook occurrence source does not match")
        require_current_scope()

        def check_monitor(before_claim: bool) -> bool:
            return (
                authority.recheck(ticket).allowed
                and authenticate(before_claim) == occurrence
                and authority.recheck(ticket).allowed
            )

        return await self._invoke(
            target.agent_id,
            context,
            workspace_scope=target.workspace_scope,
            started_ns=started_ns,
            check_monitor=check_monitor,
            monitor_occurrence=occurrence,
            check_schedule=lambda definition: definition_revision(definition)
            == target.definition_digest,
            expected_workspace_revision=workspace_revision,
            acknowledge_webhook=acknowledge,
        )

    def _workspace_grant_revision(self, owner: str, scope: str) -> str | None:
        if self._read_workspaces is None:
            return read_agent_workspace_grant_revision(owner, scope)
        # Injected membership-only readers provide live membership for isolated callers.
        return "membership" if scope in _read_grants(self._read_workspaces, owner) else None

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

    def _admit_invocation(
        self,
        agent_id: str,
        context: TurnContext,
        *,
        workspace_scope: str,
        started_ns: int,
        parent: AgentInvocation | None,
        check_monitor: Callable[[bool], bool] | None,
        monitor_occurrence: MonitorOccurrence | None,
        check_schedule: Callable[[AgentDefinition], bool] | None,
        is_current_desktop_visit: Callable[[], bool] | None,
        expected_workspace_revision: str | None,
    ) -> tuple[
        str,
        AgentDefinition,
        AgentLimits,
        int,
        frozenset[str],
        Callable[..., None],
        Callable[[], bool],
    ]:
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
            if check_monitor is not None:
                allowed = check_monitor(True)
                check_deadline(during_admission=True)
                if not allowed:
                    context.cancellation.cancel("agent_authority_changed")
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

        def workspace_is_current() -> bool:
            current = self._workspace_grant_revision(owner, workspace_scope)
            return current is not None and current == admitted_workspace_revision

        def require_definition_access() -> None:
            check_admission_after_read()
            try:
                allowed = workspace_is_current()
            except Exception:
                check_admission_after_read()
                logger.warning(
                    "Agent workspace authority could not be rechecked for definition access"
                )
                raise AgentAdmissionDenied("trusted owner workspace is unavailable") from None
            check_admission_after_read()
            if not allowed:
                context.cancellation.cancel("agent_authority_changed")
                check_deadline(during_admission=True)

        check_deadline(during_admission=True)
        try:
            admitted_workspace_revision = self._workspace_grant_revision(owner, workspace_scope)
        except Exception:
            check_deadline(during_admission=True)
            logger.warning("Agent workspace authority could not be read for admission")
            raise AgentAdmissionDenied("trusted owner workspace is unavailable") from None
        check_admission_after_read()
        if admitted_workspace_revision is None:
            raise AgentAdmissionDenied("active agent and trusted owner workspace required")
        if (
            expected_workspace_revision is not None
            and admitted_workspace_revision != expected_workspace_revision
        ):
            raise AgentAdmissionDenied("the reviewed workspace grant changed")
        try:
            definition = self._definitions.get(
                owner,
                agent_id,
                actor_user_id=owner,
                require_current_access=require_definition_access,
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

        require_definition_access()
        if check_schedule is not None:
            try:
                current = check_schedule(definition) is True
            except Exception:
                check_admission_after_read()
                logger.warning("Agent monitor registration could not be read for admission")
                raise AgentAdmissionDenied("agent monitor registration is unavailable") from None
            require_definition_access()
            if not current:
                raise AgentAdmissionDenied("agent monitor registration is no longer current")
        try:
            admitted_permissions = _read_grants(self._read_permissions, owner)
        except Exception:
            check_deadline(during_admission=True)
            logger.warning("Agent permissions could not be read for admission")
            raise AgentAdmissionDenied("trusted owner permissions are unavailable") from None
        check_admission_after_read()

        return (
            owner,
            definition,
            limits,
            deadline_ns,
            admitted_permissions,
            check_deadline,
            workspace_is_current,
        )

    def _make_tool_authorizer(
        self,
        *,
        owner: str,
        workspace_scope: str,
        definition: AgentDefinition,
        admitted_permissions: frozenset[str],
        workspace_is_current: Callable[[], bool],
        parent: AgentInvocation | None,
        monitor_occurrence: MonitorOccurrence | None,
        can_read_authority: Callable[[], bool],
        can_continue_authority_reads: Callable[[], bool],
        registration_is_current: Callable[[], bool],
        read_live_definition: Callable[[], AgentDefinition | None],
    ) -> AgentAuthorizer:
        def authorize(
            capability_id: str, canonical: PolicyDecision, source_trusted: bool
        ) -> PolicyDecision:
            denied = PolicyDecision(allowed=False, denied=True, reason="agent_authority_changed")
            if not can_read_authority():
                return denied
            if monitor_occurrence is not None and monitor_occurrence.source in {
                "calendar_agent",
                INBOX_AGENT_SOURCE,
                HOME_LIGHT_AGENT_SOURCE,
                REPOSITORY_AGENT_SOURCE,
                TIMER_AGENT_SOURCE,
                FILE_AGENT_SOURCE,
                WEBHOOK_AGENT_SOURCE,
            }:
                capability = self._registry.get(capability_id)
                if capability is None or capability.operation != "read":
                    return PolicyDecision(
                        allowed=False,
                        denied=True,
                        reason={
                            "calendar_agent": "calendar_monitor_read_only",
                            INBOX_AGENT_SOURCE: "inbox_monitor_read_only",
                            HOME_LIGHT_AGENT_SOURCE: "home_light_monitor_read_only",
                            REPOSITORY_AGENT_SOURCE: "repository_monitor_read_only",
                            TIMER_AGENT_SOURCE: "timer_monitor_read_only",
                            FILE_AGENT_SOURCE: "file_monitor_read_only",
                            WEBHOOK_AGENT_SOURCE: "webhook_monitor_read_only",
                        }[monitor_occurrence.source],
                    )
            if parent is not None:
                canonical = parent.authorize_tool(capability_id, canonical, source_trusted)
                if not can_read_authority():
                    return denied
                if canonical.denied or not canonical.allowed:
                    return PolicyDecision(
                        allowed=False, denied=True, reason="canonical_policy_denied"
                    )
            if not workspace_is_current() or not can_continue_authority_reads():
                return denied
            current = read_live_definition()
            if not registration_is_current() or not can_continue_authority_reads():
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
                authorized_workspaces=frozenset({workspace_scope}),
                principal_permissions=admitted_permissions & permissions,
                registry=self._registry,
                capability_id=capability_id,
                dispatch_policy=canonical,
                source_trusted=source_trusted,
            )

        return authorize

    def _make_authority_reads(
        self,
        *,
        context: TurnContext,
        owner: str,
        agent_id: str,
        workspace_scope: str,
        definition: AgentDefinition,
        deadline_ns: int,
        admitted_permissions: frozenset[str],
        workspace_is_current: Callable[[], bool],
        parent: AgentInvocation | None,
        check_monitor: Callable[[bool], bool] | None,
        check_schedule: Callable[[AgentDefinition], bool] | None,
        is_current_desktop_visit: Callable[[], bool] | None,
        run_is_unclaimed: Callable[[], bool],
    ) -> tuple[
        Callable[[], bool],
        Callable[[], bool],
        Callable[[], bool],
        Callable[[], AgentDefinition | None],
        Callable[[], bool],
        Callable[[set[str], set[str]], bool],
    ]:
        def within_read_window() -> bool:
            return (
                not context.cancellation.cancelled
                and (parent is None or not parent.turn.cancellation.cancelled)
                and monotonic_ns() < deadline_ns
            )

        def can_read_authority() -> bool:
            if not within_read_window():
                return False
            if is_current_desktop_visit is not None and not (
                is_current_desktop_visit() is True and within_read_window()
            ):
                return False
            return check_monitor is None or (
                check_monitor(run_is_unclaimed()) and within_read_window()
            )

        def can_continue_authority_reads() -> bool:
            if not can_read_authority():
                return False
            # A child lookup can return after the parent's live scope was revoked.
            return parent is None or (parent.still_authorized() and can_read_authority())

        def registration_is_current() -> bool:
            if check_schedule is None:
                return True
            # A registration read may finish after workspace access was withdrawn.
            return (
                within_read_window()
                and check_schedule(definition) is True
                and can_read_authority()
                and workspace_is_current()
            )

        def require_live_definition_access() -> None:
            allowed = (
                can_continue_authority_reads()
                and workspace_is_current()
                and registration_is_current()
                and can_continue_authority_reads()
            )
            if not allowed:
                raise AgentAdmissionDenied("agent definition access changed")

        def read_live_definition() -> AgentDefinition | None:
            try:
                return self._definitions.get(
                    owner,
                    agent_id,
                    actor_user_id=owner,
                    require_current_access=require_live_definition_access,
                )
            except AgentAdmissionDenied:
                return None

        def has_live_authority() -> bool:
            if not can_continue_authority_reads():
                return False
            if not workspace_is_current():
                return False
            if not can_continue_authority_reads():
                return False
            current = read_live_definition()
            if current != definition or not can_read_authority():
                return False
            return check_schedule is None or (registration_is_current() and can_read_authority())

        def authorize_procedures(required: set[str], capabilities: set[str]) -> bool:
            permissions = admitted_permissions & _read_grants(self._read_permissions, owner)
            if not can_read_authority() or not permissions.issuperset(required):
                return False
            for capability_id in capabilities:
                decision = intersect_agent_policy(
                    definition,
                    principal_user_id=owner,
                    workspace_scope=workspace_scope,
                    authorized_workspaces=frozenset({workspace_scope}),
                    principal_permissions=permissions,
                    registry=self._registry,
                    capability_id=capability_id,
                    dispatch_policy=PolicyDecision(allowed=True, reason="procedure_context"),
                    source_trusted=True,
                )
                if not decision.allowed or decision.denied or decision.requires_approval:
                    return False
            return True

        return (
            can_read_authority,
            can_continue_authority_reads,
            registration_is_current,
            read_live_definition,
            has_live_authority,
            authorize_procedures,
        )

    async def _invoke(
        self,
        agent_id: str,
        context: TurnContext,
        *,
        workspace_scope: str,
        started_ns: int,
        parent: AgentInvocation | None = None,
        check_monitor: Callable[[bool], bool] | None = None,
        monitor_occurrence: MonitorOccurrence | None = None,
        check_schedule: Callable[[AgentDefinition], bool] | None = None,
        is_current_desktop_visit: Callable[[], bool] | None = None,
        expected_workspace_revision: str | None = None,
        acknowledge_webhook: Callable[[], None] | None = None,
    ) -> tuple[AgentRun, T]:
        (
            owner,
            definition,
            limits,
            deadline_ns,
            admitted_permissions,
            check_deadline,
            workspace_is_current,
        ) = self._admit_invocation(
            agent_id,
            context,
            workspace_scope=workspace_scope,
            started_ns=started_ns,
            parent=parent,
            check_monitor=check_monitor,
            monitor_occurrence=monitor_occurrence,
            check_schedule=check_schedule,
            is_current_desktop_visit=is_current_desktop_visit,
            expected_workspace_revision=expected_workspace_revision,
        )

        run: AgentRun | None = None
        invocation: AgentInvocation | None = None
        terminal: TurnEvent | None = None

        def observe(event: TurnEvent) -> None:
            nonlocal terminal
            if event.is_terminal:
                terminal = event

        (
            can_read_authority,
            can_continue_authority_reads,
            registration_is_current,
            read_live_definition,
            has_live_authority,
            authorize_procedures,
        ) = self._make_authority_reads(
            context=context,
            owner=owner,
            agent_id=agent_id,
            workspace_scope=workspace_scope,
            definition=definition,
            deadline_ns=deadline_ns,
            admitted_permissions=admitted_permissions,
            workspace_is_current=workspace_is_current,
            parent=parent,
            check_monitor=check_monitor,
            check_schedule=check_schedule,
            is_current_desktop_visit=is_current_desktop_visit,
            run_is_unclaimed=lambda: run is None,
        )

        authorize = self._make_tool_authorizer(
            owner=owner,
            workspace_scope=workspace_scope,
            definition=definition,
            admitted_permissions=admitted_permissions,
            workspace_is_current=workspace_is_current,
            parent=parent,
            monitor_occurrence=monitor_occurrence,
            can_read_authority=can_read_authority,
            can_continue_authority_reads=can_continue_authority_reads,
            registration_is_current=registration_is_current,
            read_live_definition=read_live_definition,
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
                    or invocation.context_still_authorized(before_read=scope_still_authorized)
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
            try:
                admitted_run = self._runs.start(
                    definition,
                    context,
                    workspace_scope=workspace_scope,
                    parent_run_id=parent.run.run_id if parent else None,
                    monitor_occurrence=monitor_occurrence,
                    check_admission=check_live_authority,
                    check_deadline=check_deadline,
                )
            except AgentOccurrenceClaimed:
                if acknowledge_webhook is not None and monitor_occurrence is not None:
                    check_live_authority()
                    try:
                        original_time = self._runs.webhook_occurrence_time(
                            monitor_occurrence,
                            actor_user_id=owner,
                            require_current_access=check_live_authority,
                        )
                    except AgentAdmissionDenied:
                        raise
                    except (OSError, sqlite3.Error, ValueError):
                        raise AgentMonitorJournalUnavailable(
                            "monitor journal is unavailable"
                        ) from None
                    check_live_authority()
                    if original_time is None:
                        raise AgentMonitorJournalUnavailable(
                            "monitor claim is unavailable"
                        ) from None
                    if original_time != monitor_occurrence.due_at:
                        raise AgentMonitorGrantDenied(
                            "Webhook occurrence time does not match"
                        ) from None
                    acknowledge_webhook()
                raise
            except (OSError, sqlite3.Error) as exc:
                if monitor_occurrence is None or isinstance(exc, AgentAdmissionDenied):
                    raise
                # No agent pipeline started. A retry still checks the durable
                # occurrence claim before doing any work.
                logger.warning("Monitor admission journal unavailable (%s)", type(exc).__name__)
                raise AgentMonitorJournalUnavailable(
                    "monitor admission journal is unavailable"
                ) from None
            run = admitted_run
            if acknowledge_webhook is not None:
                # The commit may have blocked after the final in-transaction check.
                # Keep the claim, but require current authority before acknowledging.
                check_live_authority(before_claim=False)
                acknowledge_webhook()
            invocation = AgentInvocation(
                context,
                definition,
                admitted_run,
                self._tools,
                authorize,
                has_live_authority,
                lambda action_id: self._runs.record_action(admitted_run, action_id),
                capability_registry=self._registry,
                authorize_procedures=authorize_procedures,
                record_action_outcome=lambda outcome: self._runs.record_action_outcome(
                    admitted_run, outcome
                ),
                deadline_ns=deadline_ns,
                max_tool_calls=limits.max_tool_calls,
                max_tokens=limits.max_tokens,
                max_input_tokens=limits.max_input_tokens,
                max_read_retries=limits.max_read_retries,
                runtime_key=self._runtime_key,
                has_authenticated_desktop_visit=is_current_desktop_visit is not None,
                parent=parent,
            )

            async def run_pipeline(active: AgentInvocation) -> T:
                # The cancellation helper schedules a separate task. Check inside it.
                active.check_current()
                return await self._pipeline(events, deepcopy(definition), active.authorize_tool)

            with agent_invocation_scope(invocation):
                timeout = asyncio.timeout(invocation.remaining_seconds())
                watchdog = asyncio.create_task(watch_authority(invocation))
                try:
                    async with timeout:
                        result = await await_with_cancellation(run_pipeline(invocation))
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
                except Exception as journal_error:
                    logger.error("Could not persist the agent's terminal turn")
                    if (
                        monitor_occurrence is not None
                        and terminal.kind is EventKind.FAILED
                        and isinstance(journal_error, (OSError, sqlite3.Error))
                    ):
                        # The durable claim prevents replay, but the monitor
                        # cannot report a settled failure without confirmation.
                        raise AgentResultWithheld("agent_terminal_journal_unavailable") from None
            raise
        if terminal is None or run is None:
            raise RuntimeError("agent turn ended without a run and terminal event")
        try:
            finished = self._runs.finish(run.run_id, terminal, workspace_scope=workspace_scope)
        except (OSError, sqlite3.Error):
            # The run already owns its occurrence. A failed terminal write or
            # readback cannot establish a failed run or make it safe to repeat.
            logger.error("Agent terminal journal is unavailable")
            raise AgentResultWithheld("agent_terminal_journal_unavailable") from None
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

    def reconcile_interrupted(
        self,
        owner_user_id: str,
        *,
        workspace_scope: str | None = None,
        require_current: Callable[[], None] | None = None,
    ) -> tuple[AgentRun, ...]:
        """Close runs whose holding process ended without a terminal event.

        Interrupted runs keep their action links and are reported as outcome
        unknown. Nothing is retried or rolled back here.
        """
        runs = self._runs.reconcile_interrupted(
            actor_user_id=owner_user_id,
            workspace_scope=workspace_scope,
            require_current=require_current,
        )
        if runs:
            logger.warning(
                "Agent runs interrupted before a terminal event", extra={"count": len(runs)}
            )
        return runs

    def monitor_was_claimed(
        self,
        occurrence: MonitorOccurrence,
        *,
        owner_user_id: str,
        workspace_scope: str,
        require_current: Callable[[], None] | None = None,
    ) -> bool:
        """Settle a trusted trigger's earlier claim without starting a new turn."""
        return self._runs.has_monitor_occurrence(
            occurrence,
            actor_user_id=owner_user_id,
            workspace_scope=workspace_scope,
            require_current=require_current,
        )

    def cancel(self, run_id: str, *, actor_user_id: str, workspace_scope: str) -> bool:
        """Delegate cancellation of an owner-scoped live run to TurnEngine."""
        run = self._runs.get(run_id, actor_user_id=actor_user_id, workspace_scope=workspace_scope)
        if run is None or run.status is not AgentRunStatus.RUNNING:
            return False
        return self._engine.cancel_turn(run.turn_id, user_id=actor_user_id)
