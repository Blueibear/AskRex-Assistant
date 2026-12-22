"""Poll owner-approved Inbox additions through the resident Agent Runtime."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import CancelledError
from functools import partial
from typing import TypeVar

from rex.agents.policy import supports_agent_execution_policy
from rex.agents.run import (
    INBOX_AGENT_SOURCE,
    AgentOccurrenceClaimed,
    AgentRunStore,
    MonitorOccurrence,
)
from rex.agents.runtime import AgentRuntime
from rex.agents.store import AgentDefinitionStore, AgentDraftConflictError
from rex.email_accounts import DEFAULT_PROFILE, EmailAccountResolver
from rex.email_service import EmailService, get_email_service
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.scheduler import INBOX_AGENT_JOB_ID, ScheduledJob, ScheduledJobInterrupted, Scheduler

from .unattended import InboxAgentApproval, UnattendedAuthority

logger = logging.getLogger(__name__)
_POLL_INTERVAL_SECONDS = 60
T = TypeVar("T")
InboxAgentRun = Callable[
    [str, InboxAgentApproval, str, MonitorOccurrence, Callable[[], bool], str], bool
]


def install_resident_inbox_monitor(
    scheduler: Scheduler,
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    runs: AgentRunStore,
    definitions: AgentDefinitionStore,
    authority: UnattendedAuthority,
    *,
    read_workspace_revision: Callable[[str, str], str | None],
    is_stopping: Callable[[], bool],
) -> None:
    """Register one resident callback while preserving persisted pause and progress."""
    with scheduler.store_transaction():
        if scheduler.get_job(INBOX_AGENT_JOB_ID) is None:
            scheduler.add_job(
                job_id=INBOX_AGENT_JOB_ID,
                name="Resident Inbox agent checks",
                schedule=f"interval:{_POLL_INTERVAL_SECONDS}",
                callback_name=INBOX_AGENT_JOB_ID,
            )

    def poll(occurrence: ScheduledJob) -> None:
        generation = scheduler.inbox_poll_generation(occurrence)

        def current() -> bool:
            return (
                not is_stopping()
                and generation is not None
                and scheduler.inbox_poll_generation(occurrence) == generation
            )

        if generation is None or not core_loop.is_running() or not current():
            raise ScheduledJobInterrupted()
        resolver = EmailAccountResolver.load()
        for owner in resolver.configured_user_ids():
            if not current():
                raise ScheduledJobInterrupted()
            if owner == DEFAULT_PROFILE:
                continue
            try:
                account = resolver.resolve_account_id(owner)
                if account is not None:
                    poll_owner_inbox(
                        owner,
                        account,
                        get_email_service(),
                        authority,
                        definitions,
                        runs,
                        read_workspace_revision=read_workspace_revision,
                        registration_generation=generation,
                        registration_is_current=current,
                        run_agent=partial(_run_agent, core_loop, runtime),
                    )
            except Exception as exc:
                logger.warning("Resident Inbox agent check failed (%s)", type(exc).__name__)
        if not current():
            raise ScheduledJobInterrupted()

    scheduler.register_callback(INBOX_AGENT_JOB_ID, poll)


def poll_owner_inbox(
    owner: str,
    account: str,
    email: EmailService,
    authority: UnattendedAuthority,
    definitions: AgentDefinitionStore,
    runs: AgentRunStore,
    *,
    read_workspace_revision: Callable[[str, str], str | None],
    registration_generation: str,
    registration_is_current: Callable[[], bool],
    run_agent: InboxAgentRun,
) -> None:
    """Take a baseline after review and settle at most one new run on each poll."""
    if not registration_is_current():
        return
    mailbox_key = email.inbox_arrival_account_key(user_id=owner, account_id=account)
    if mailbox_key is None or not registration_is_current():
        return
    approval = authority.inbox_agent_approval(owner, mailbox_key)
    if approval is None or (target := approval.grant.inbox_agent_target) is None:
        return
    cursor_binding = f"{approval.cursor_binding}-{registration_generation}"

    def approval_is_current() -> bool:
        return (
            registration_is_current()
            and authority.inbox_agent_approval(owner, mailbox_key) == approval
            and registration_is_current()
        )

    if not approval_is_current():
        return
    workspace_revision = read_workspace_revision(owner, target.workspace_scope)
    if workspace_revision is None:
        return

    def source_is_current() -> bool:
        return (
            approval_is_current()
            and EmailAccountResolver.load().resolve_account_id(owner) == account
            and email.inbox_arrival_account_key(user_id=owner, account_id=account) == mailbox_key
            and approval_is_current()
        )

    def access_current() -> bool:
        return (
            source_is_current()
            and read_workspace_revision(owner, target.workspace_scope) == workspace_revision
            and source_is_current()
        )

    def require_target() -> None:
        definition = definitions.require_active_revision(
            target.agent_id,
            actor_user_id=owner,
            workspace_scope=target.workspace_scope,
            expected_revision=target.definition_digest,
            authorize=access_current,
        )
        if not supports_agent_execution_policy(definition):
            raise PermissionError("Inbox agent execution policy is unsupported")

    def may_read(user: str, account_id: str) -> bool:
        if (user, account_id) != (owner, account):
            return False
        require_target()
        return True

    try:
        previous = runs.read_inbox_position(
            actor_user_id=owner,
            grant_id=cursor_binding,
            account_key=mailbox_key,
            require_current=require_target,
        )
        poll = email.poll_inbox_arrivals(
            user_id=owner,
            account_id=account,
            expected_account_key=mailbox_key,
            after=previous,
            authorized=may_read,
        )
        if (
            poll is None
            or poll.position.account_key != mailbox_key
            or poll.position.observed_from < approval.grant.created_at
        ):
            return
        require_target()
        if poll.notice_keys:
            if (
                previous is None
                or poll.arrival_not_before != previous.observed_from
                or poll.position.mailbox.generation_key != previous.mailbox.generation_key
            ):
                return
            runs.reconcile_interrupted(
                actor_user_id=owner,
                workspace_scope=target.workspace_scope,
                require_current=require_target,
            )
            started = False
            for key in poll.notice_keys:
                require_target()
                occurrence = MonitorOccurrence(INBOX_AGENT_SOURCE, key, previous.observed_from)
                if runs.has_monitor_occurrence(
                    occurrence,
                    actor_user_id=owner,
                    workspace_scope=target.workspace_scope,
                    require_current=require_target,
                ):
                    continue
                if started or not run_agent(
                    owner, approval, mailbox_key, occurrence, source_is_current, workspace_revision
                ):
                    # Keep the cursor until remaining observations have been settled.
                    return
                started = True
        runs.save_inbox_position(
            poll.position,
            actor_user_id=owner,
            grant_id=cursor_binding,
            expected=previous,
            require_current=require_target,
        )
    except (AgentDraftConflictError, PermissionError):
        return


def _run_agent(
    core_loop: asyncio.AbstractEventLoop,
    runtime: AgentRuntime[T],
    owner: str,
    approval: InboxAgentApproval,
    mailbox_key: str,
    occurrence: MonitorOccurrence,
    source_is_current: Callable[[], bool],
    workspace_revision: str,
) -> bool:
    context = TurnContext.create(
        user_id=owner,
        scope=TurnScope.USER,
        source=TurnSource.ASSISTANT,
        device_id=None,
        response_mode=ResponseMode.AUTOMATION,
        authorization=AuthorizationSnapshotRef("inbox-agent-monitor", "live-owner-grant"),
        timeout_seconds=30,
    )
    work = runtime.invoke_inbox_monitor(
        context,
        approval=approval,
        mailbox_key=mailbox_key,
        occurrence=occurrence,
        source_is_current=source_is_current,
        expected_workspace_revision=workspace_revision,
    )
    try:
        future = asyncio.run_coroutine_threadsafe(work, core_loop)
    except RuntimeError:
        work.close()
        return False
    try:
        # Observe completion without raising a timeout reported by the worker.
        future.exception(timeout=35)
    except TimeoutError:
        context.cancellation.cancel("inbox_monitor_timeout")
        future.cancel()
        return False
    except CancelledError:
        return False

    try:
        future.result()
    except AgentOccurrenceClaimed:
        return True
    except (PermissionError, TurnCancelledError, CancelledError):
        return False
    return True
