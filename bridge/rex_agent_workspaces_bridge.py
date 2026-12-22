"""Manage agent workspace membership from the trusted Electron main process."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import PureWindowsPath
from threading import Event, Thread
from time import monotonic, time
from typing import Any
from unicodedata import category
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from rex.agents.definition import (
    DEFAULT_AGENT_WALL_SECONDS,
    MAX_AGENT_WALL_SECONDS,
    AgentDefinition,
    validate_workspace_scope,
)
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import (
    AGENT_RESOURCE_LIMIT_KEYS,
    AGENT_RETRY_LIMIT_KEYS,
    DEFAULT_AGENT_INPUT_TOKENS,
    DEFAULT_AGENT_OUTPUT_TOKENS,
    DEFAULT_AGENT_READ_RETRIES,
    DEFAULT_AGENT_TOOL_CALLS,
    MAX_AGENT_INPUT_TOKENS,
    MAX_AGENT_OUTPUT_TOKENS,
    MAX_AGENT_READ_RETRIES,
    MAX_AGENT_TOOL_CALLS,
    allows_agent_route,
    configured_agent_route,
    delegation_targets,
    draft_procedure_choice,
    draft_procedure_removal_choice,
    inspect_capability_bindings,
    inspect_model_policy,
    inspect_skill_references,
    obsolete_skill_reference_indexes,
    private_memory_setting,
    resolve_agent_limits,
    resolve_agent_references,
    resolve_skill_references,
    supports_agent_execution_policy,
)
from rex.agents.run import (
    CALENDAR_AGENT_SOURCE,
    FILE_AGENT_SOURCE,
    HOME_LIGHT_AGENT_SOURCE,
    INBOX_AGENT_SOURCE,
    REPOSITORY_AGENT_SOURCE,
    TIMER_AGENT_SOURCE,
    AgentRunStore,
)
from rex.agents.store import (
    AgentDefinitionStore,
    AgentDraftConflictError,
    AgentDraftValidationError,
    AgentStoreCorruptRecordError,
    activation_review_digest,
    approval_review_digest,
    definition_revision,
)
from rex.assistant_errors import IntegrationNotConfiguredError
from rex.audit import AuditLogger, LogEntry
from rex.background.desktop_agent import activate_resident_agent_draft, inspect_resident_agent_model
from rex.background.paths import BackgroundPaths
from rex.calendar_accounts import CalendarAccountResolver
from rex.credential_vault import VaultCorruptedError, VaultUnavailableError
from rex.credentials import CredentialManager
from rex.email_accounts import EmailAccountResolver
from rex.email_service import get_email_service
from rex.github_archive_enrollment import RepositoryArchiveEnrollment
from rex.github_observation import _valid_provider_id
from rex.ha.configured import HAConnection
from rex.identity import validate_user_id
from rex.mcp.definition import McpServerDefinition
from rex.mcp.loopback import review_saved_loopback_catalog
from rex.mcp.stdio import McpError
from rex.mcp.store import (
    McpDraftConflictError,
    McpDraftLimitError,
    McpDraftReadbackDenied,
    McpServerDefinitionStore,
)
from rex.memory import AgentNoteReadbackDenied, AgentNoteReadbackFailed, LongTermMemory
from rex.model_router import ProviderRouteSelection
from rex.permissions import (
    Permission,
    create_first_agent_workspace_grant,
    get_permissions,
    read_agent_workspace_grant_revision,
    read_agent_workspace_grants,
    set_agent_workspace_grant,
)
from rex.proactivity.calendar_monitor import calendar_consent_binding, calendar_consent_source
from rex.proactivity.file_source import FileSourceReview, WorkspaceDirectoryReview
from rex.proactivity.repository_monitor import RepositoryArchiveEnrollmentReview
from rex.proactivity.scheduled_monitor import (
    monitor_registration_binding,
    register_owner_monitor,
    set_owner_monitor_inbox_consent,
)
from rex.proactivity.timer_monitor import committed_timer_occurrence
from rex.proactivity.unattended import (
    AgentConsentTarget,
    CalendarAgentTarget,
    HomeLightAgentTarget,
    ScheduledMonitoringStatus,
    TimerAgentTarget,
    UnattendedAuthority,
    UnattendedKind,
)
from rex.proactivity.webhook_binding import WEBHOOK_ID, WEBHOOK_INTEGRATION, WebhookSender
from rex.proactivity.webhook_source import WebhookSenderConsent
from rex.procedural_memory import ProcedureRecord
from rex.runtime_paths import runtime_root, user_data_dir
from rex.scheduler import DailyMonitorSchedule, Scheduler, SchedulerStorageError, get_scheduler
from rex.timekeeping.models import TimerRecord
from rex.timekeeping.runtime import get_timekeeping_service

logger = logging.getLogger(__name__)
MONITOR_INTERVAL_SECONDS = 3600
REPOSITORY_REVIEW_MILLISECONDS = 60_000
TIMER_REVIEW_MILLISECONDS = 60_000
FILE_REVIEW_MILLISECONDS = 60_000
WEBHOOK_REVIEW_MILLISECONDS = 60_000
TOKEN_LIMIT_FIELDS = {
    "inputTokens": ("max_input_tokens", DEFAULT_AGENT_INPUT_TOKENS, MAX_AGENT_INPUT_TOKENS),
    "outputTokens": ("max_tokens", DEFAULT_AGENT_OUTPUT_TOKENS, MAX_AGENT_OUTPUT_TOKENS),
}
INBOX_AGENT_CONSENT_ACTIONS = (
    "get_inbox_agent_consent",
    "review_inbox_agent",
    "save_inbox_agent_consent",
    "clear_inbox_agent_consent",
)
HOME_LIGHT_AGENT_CONSENT_ACTIONS = (
    "get_home_light_agent_consent",
    "review_home_light_agent",
    "save_home_light_agent_consent",
    "clear_home_light_agent_consent",
)
TIMER_AGENT_CONSENT_ACTIONS = (
    "list_timer_agent_candidates",
    "get_timer_agent_consent",
    "review_timer_agent",
    "save_timer_agent_consent",
    "clear_timer_agent_consent",
)
FILE_AGENT_REVIEW_MODES = {
    "--review-file-agent-folder": "review_file_agent_folder",
    "--review-file-agent": "review_file_agent",
    "--save-file-agent-consent": "save_file_agent_consent",
}
FILE_AGENT_CONTROL_MODES = {
    "--get-file-agent-consent": "get_file_agent_consent",
    "--clear-file-agent-consent": "clear_file_agent_consent",
}
WEBHOOK_AGENT_MODES = {
    "--review-webhook-agent": "review_webhook_agent",
    "--save-webhook-agent-consent": "save_webhook_agent_consent",
    "--review-webhook-agent-retirement": "review_webhook_agent_retirement",
    "--retire-webhook-agent": "retire_webhook_agent",
}
REPOSITORY_AGENT_CONSENT_ACTIONS = (
    "get_repository_agent_consent",
    "review_repository_agent",
    "save_repository_agent_consent",
    "clear_repository_agent_consent",
)
PROCEDURE_REVIEWS = ("get_agent_draft_procedure", "get_agent_draft_procedure_removal")
PROCEDURE_EDITS = ("add_agent_draft_procedure", "remove_agent_draft_procedure")
REMOVABLE_DRAFT_POLICIES = {
    "verification": "verification_policy",
    "escalation": "escalation_policy",
    "audit": "audit_policy",
    "resourceLimits": "resource_policy",
    "readRetries": "retry_policy",
    "privateMemory": "memory_policy",
    "delegation": "delegation_policy",
}
RETAINED_DRAFT_POLICY_KEYS = {
    "resourceLimits": AGENT_RESOURCE_LIMIT_KEYS,
    "readRetries": AGENT_RETRY_LIMIT_KEYS,
}
REVIEWED_DRAFT_WRITES = {
    "create_agent_draft",
    "approve_agent_draft",
    "reapprove_agent",
    "rename_agent_draft",
    "archive_agent_draft",
    "clone_agent_draft",
    "restrict_agent",
    "set_agent_draft_text",
    "set_agent_draft_wall_limit",
    "set_agent_draft_tool_limit",
    "set_agent_draft_token_limit",
    "set_agent_draft_read_retry_limit",
    "set_agent_draft_private_memory",
    "set_agent_draft_clock",
    "set_agent_draft_motion",
    "set_agent_draft_automation",
    "set_agent_draft_model",
    "clear_agent_draft_automation",
    "clear_agent_draft_policy",
    "remove_agent_draft_capability",
    "remove_unknown_agent_draft_allowances",
    "remove_obsolete_agent_draft_procedures",
    *PROCEDURE_EDITS,
}
DRAFT_ACTIONS = (
    "rename_agent_draft",
    "get_agent_draft_text",
    "set_agent_draft_text",
    "set_agent_draft_wall_limit",
    "set_agent_draft_tool_limit",
    "set_agent_draft_token_limit",
    "set_agent_draft_read_retry_limit",
    "set_agent_draft_private_memory",
    "set_agent_draft_clock",
    "set_agent_draft_motion",
    "remove_agent_draft_capability",
    "remove_unknown_agent_draft_allowances",
    "remove_obsolete_agent_draft_procedures",
    *PROCEDURE_REVIEWS,
    *PROCEDURE_EDITS,
    "archive_agent_draft",
    "get_agent_draft_model",
    "set_agent_draft_model",
    "inspect_agent_draft_references",
    "clear_agent_draft_policy",
    "review_agent_draft_automation",
    "clear_agent_draft_automation",
    "set_agent_draft_automation",
    "validate_agent_draft",
    "get_validated_agent_draft",
    "approve_agent_draft",
    "get_revoked_agent_draft",
    "reapprove_agent",
    "get_agent_revision",
    "get_approved_agent_draft",
    "get_paused_agent_draft",
    "activate_agent_draft",
    "resume_agent",
    "restrict_agent",
)
VISIT_ACTIONS = {
    "list_settings_workspaces",
    "set_settings_workspace_access",
    "register_monitor",
    "resume_monitor",
    "set_monitor_inbox_consent",
    "get_scheduled_monitoring",
    "set_scheduled_monitoring",
    "get_agent_note",
    "set_agent_note",
    "list_agent_runs",
    "list_mcp_drafts",
    "get_calendar_consent",
    "review_calendar_consent",
    "set_calendar_consent",
    "get_calendar_agent_consent",
    "review_calendar_agent",
    "save_calendar_agent_consent",
    "clear_calendar_agent_consent",
    *INBOX_AGENT_CONSENT_ACTIONS,
    *HOME_LIGHT_AGENT_CONSENT_ACTIONS,
    *TIMER_AGENT_CONSENT_ACTIONS,
    *FILE_AGENT_REVIEW_MODES.values(),
    *FILE_AGENT_CONTROL_MODES.values(),
    *WEBHOOK_AGENT_MODES.values(),
    *REPOSITORY_AGENT_CONSENT_ACTIONS,
    "create_first_workspace",
    "review_mcp_catalog",
    "replace_mcp_endpoint",
    "create_mcp_draft",
    "create_agent_draft",
    "clone_agent_draft",
    "rename_agent_draft",
    "get_agent_draft_text",
    "set_agent_draft_text",
    "set_agent_draft_wall_limit",
    "set_agent_draft_tool_limit",
    "set_agent_draft_token_limit",
    "set_agent_draft_read_retry_limit",
    "set_agent_draft_private_memory",
    "set_agent_draft_clock",
    "set_agent_draft_motion",
    "remove_agent_draft_capability",
    "remove_unknown_agent_draft_allowances",
    "remove_obsolete_agent_draft_procedures",
    *PROCEDURE_REVIEWS,
    *PROCEDURE_EDITS,
    "archive_agent_draft",
    "get_agent_draft_model",
    "set_agent_draft_model",
    "inspect_agent_draft_references",
    "clear_agent_draft_policy",
    "review_agent_draft_automation",
    "clear_agent_draft_automation",
    "set_agent_draft_automation",
    "validate_agent_draft",
    "get_validated_agent_draft",
    "approve_agent_draft",
    "get_revoked_agent_draft",
    "reapprove_agent",
    "get_agent_revision",
    "get_approved_agent_draft",
    "get_paused_agent_draft",
    "activate_agent_draft",
    "resume_agent",
    "restrict_agent",
}


def _audit_change(owner: str, action: str, outcome: str) -> None:
    try:
        AuditLogger(log_dir=user_data_dir(owner) / "logs").log(
            LogEntry(
                action_id=uuid4().hex,
                tool=action,
                policy_decision="allowed",
                tool_result={"outcome": outcome},
            )
        )
    except (OSError, ValueError):
        logger.warning("Could not record agent settings change")


def _monitoring_projection(status: ScheduledMonitoringStatus) -> dict[str, object]:
    return {
        "expiresAt": status.expires_at.isoformat() if status.expires_at is not None else None,
        "paused": status.paused,
    }


def _http_draft_revision(draft: McpServerDefinition, grant_revision: str) -> str:
    return hashlib.sha256(
        json.dumps(
            [
                draft.owner_user_id,
                draft.workspace_scope,
                draft.server_id,
                draft.endpoint,
                draft.request_timeout_seconds,
                draft.max_message_bytes,
                draft.saved_revision,
                grant_revision,
            ]
        ).encode()
    ).hexdigest()


def _valid_draft_text(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and all(category(ch)[0] != "C" and category(ch) not in ("Zl", "Zp") for ch in value)
        and len(value.encode("utf-16-le")) <= 2 * limit
    )


def _valid_draft_name(name: object) -> bool:
    return _valid_draft_text(name, 120)


def _draft_summary(definition: AgentDefinition) -> dict[str, str]:
    return {
        "agentId": definition.agent_id,
        "scope": definition.workspace_scope,
        "name": definition.name,
        "revision": definition_revision(definition),
    }


def _capability_setting(draft: AgentDefinition, capability_id: str) -> bool | None:
    rules = tuple(
        rule for rule in draft.capability_bindings if rule.get("capability_id") == capability_id
    )
    if not rules:
        return False
    if rules == ({"capability_id": capability_id, "effect": "allow"},):
        return True
    return None


def _review_draft_capabilities(draft: AgentDefinition) -> tuple[str, list[str], list[int]]:
    from rex.tools.registry import get_default_registry

    registry = get_default_registry().capability_registry
    status = inspect_capability_bindings(draft, registry)
    if status not in {"resolved", "unknown_capability"} or not _valid_draft_name(draft.name):
        return status, [], []
    removable = set()
    unknown = []
    for index, rule in enumerate(draft.capability_bindings):
        if rule["effect"] != "allow":
            continue
        capability_id = rule["capability_id"]
        if registry.get(capability_id) is None:
            unknown.append(index)
        elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", capability_id):
            removable.add(capability_id)
    return status, sorted(removable)[:32], unknown


def _reference_indexes_digest(indexes: list[int]) -> str:
    # The exact draft revision binds the ordered references. No identifiers cross the bridge.
    return hashlib.sha256(json.dumps(indexes).encode("ascii")).hexdigest()


def _draft_procedure_review(
    draft: AgentDefinition, name: str, *, removing: bool, can_read: Callable[[], bool]
) -> tuple[str, str, str] | None:
    if removing:
        removal = draft_procedure_removal_choice(draft, name, can_read=can_read)
        if removal is None:
            return None
        reference, version = removal
        reviewed = [name, reference]
    else:
        choice = draft_procedure_choice(draft, name, can_read=can_read)
        if choice is None:
            return None
        reference, record = choice
        version = record.version
        reviewed = [record.model_dump_json()]
    if not _valid_draft_text(version, 80):
        return None
    evidence = json.dumps([removing, definition_revision(draft), reviewed]).encode()
    return reference, version, hashlib.sha256(evidence).hexdigest()


def _configured_model_status(draft: AgentDefinition, route: ProviderRouteSelection) -> str:
    if not route.provider:
        return "route_unavailable"
    return "matches_configuration" if allows_agent_route(draft, route) else "outside_allowlist"


def _draft_model_choice(revision: str) -> dict[str, str] | None:
    route = configured_agent_route(fresh=True)
    if (
        not _valid_draft_text(route.provider, 48)
        or not _valid_draft_text(route.model, 300)
        or not route.model.isprintable()
    ):
        return None
    binding = json.dumps([revision, route.provider, route.model], separators=(",", ":")).encode()
    return {
        "provider": route.provider,
        "model": route.model,
        "digest": hashlib.sha256(binding).hexdigest(),
    }


def _resolve_draft_references(
    draft: AgentDefinition, *, can_read: Callable[[], bool]
) -> tuple[ProcedureRecord, ...] | None:
    from rex.tools.registry import get_default_registry

    if not can_read():
        return None
    return resolve_agent_references(
        draft,
        get_default_registry().capability_registry,
        load_route=configured_agent_route,
        can_read=can_read,
    )


def _supported_draft_policy_entries(draft: AgentDefinition, category: str) -> dict[str, object]:
    entries = getattr(draft, REMOVABLE_DRAFT_POLICIES[category])
    if category == "privateMemory":
        # A malformed policy never authorized memory. Repair it without granting access.
        return entries if private_memory_setting(draft) is not None else {}
    if category == "delegation":
        return entries if delegation_targets(draft) is not None else {}
    supported = RETAINED_DRAFT_POLICY_KEYS.get(category, frozenset())
    return {key: entries[key] for key in entries if key in supported}


def _stored_automation(draft: AgentDefinition) -> dict[str, str]:
    """Report inert definition settings without exposing their contents."""
    if draft.trigger_definitions:
        return {"storedAutomation": "both" if draft.notification_policy else "triggers"}
    return {"storedAutomation": "notifications"} if draft.notification_policy else {}


def _draft_automation_settings(draft: AgentDefinition) -> dict[str, bool | None]:
    return {
        "manualTrigger": (
            draft.trigger_definitions != ()
            if draft.trigger_definitions in ((), ({"type": "manual"},))
            else None
        ),
        "inboxNotice": (
            draft.notification_policy != {}
            if draft.notification_policy in ({}, {"channels": ["inbox"]})
            else None
        ),
    }


def _inspect_resident_model(
    draft: AgentDefinition, revision: str, visit_open: Callable[[], bool]
) -> str:
    async def observe() -> str:
        if not visit_open():
            return "unavailable"
        async with asyncio.timeout(3.0):
            work = asyncio.create_task(
                inspect_resident_agent_model(
                    BackgroundPaths.from_runtime_root(runtime_root()).state_dir,
                    owner=draft.owner_user_id,
                    agent=draft.agent_id,
                    workspace=draft.workspace_scope,
                    revision=revision,
                )
            )
            try:
                while visit_open():
                    done, _ = await asyncio.wait({work}, timeout=0.05)
                    if done and visit_open():
                        return work.result()
                return "unavailable"
            finally:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)

    try:
        return asyncio.run(observe())
    except (OSError, ValueError):
        return "unavailable"


def _activate_resident(
    draft: AgentDefinition, review_digest: str, visit_open: Callable[[], bool]
) -> str:
    async def activate() -> str:
        if not visit_open():
            raise PermissionError("Agent draft activation visit ended")
        state_dir = BackgroundPaths.from_runtime_root(runtime_root()).state_dir

        async def watch_visit() -> None:
            while visit_open():
                await asyncio.sleep(0.05)

        watch = asyncio.create_task(watch_visit())
        work = asyncio.create_task(
            activate_resident_agent_draft(
                state_dir,
                owner=draft.owner_user_id,
                agent=draft.agent_id,
                workspace=draft.workspace_scope,
                confirmed_activation=review_digest,
            )
        )
        try:
            await asyncio.wait({watch, work}, return_when=asyncio.FIRST_COMPLETED)
            if watch.done() or not visit_open():
                raise PermissionError("Agent draft activation visit ended")
            return work.result()
        finally:
            watch.cancel()
            work.cancel()
            await asyncio.gather(watch, work, return_exceptions=True)

    return asyncio.run(activate())


def _read_calendar_agent_consent(
    owner: str, authority: UnattendedAuthority, visit_open: Callable[[], bool]
) -> dict[str, object]:
    def require_visit() -> None:
        if not visit_open():
            raise PermissionError("calendar agent consent visit ended")

    empty: dict[str, object] = {"status": "calendar_agent_consent_ready", "approval": None}
    require_visit()
    definition = CalendarAccountResolver.load().resolve_account(owner)
    binding = calendar_consent_binding(owner, definition)
    require_visit()
    if binding is None:
        return empty
    gate, monitor = authority.admit_calendar(owner, UnattendedKind.MONITOR, binding)
    require_visit()
    if gate.reason in {"grants_busy", "grants_unreadable"}:
        raise OSError("calendar grants are unavailable")
    if monitor is None:
        return empty
    approval = authority.admit_calendar_agent(monitor)
    require_visit()
    if approval is None or approval.calendar_agent_target is None:
        return empty
    target = approval.calendar_agent_target

    def current_workspace() -> bool:
        require_visit()
        allowed = target.workspace_scope in read_agent_workspace_grants(owner)
        require_visit()
        return allowed

    def require_access() -> None:
        if not current_workspace():
            raise PermissionError("calendar agent workspace is unavailable")
        if (
            CalendarAccountResolver.load().resolve_account(owner) != definition
            or not visit_open()
            or authority.admit_calendar_agent(monitor) != approval
        ):
            raise PermissionError("calendar agent approval changed")
        require_visit()
        if CalendarAccountResolver.load().resolve_account(owner) != definition:
            raise PermissionError("calendar feed changed")
        if not current_workspace():
            raise PermissionError("calendar agent workspace is unavailable")

    if not current_workspace():
        return empty
    require_access()
    definitions = AgentDefinitionStore()
    agent = definitions.get(
        owner, target.agent_id, actor_user_id=owner, require_current_access=require_access
    )
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != target.workspace_scope
        or definition_revision(agent) != target.definition_digest
    ):
        require_visit()
        return empty

    def remains_current() -> bool:
        require_access()
        return True

    definitions.require_current_definition(agent, actor_user_id=owner, authorize=remains_current)
    require_access()
    return {
        "status": "calendar_agent_consent_ready",
        "approval": {
            "name": agent.name,
            "scope": target.workspace_scope,
            "expiresAt": approval.expires_at.isoformat(),
        },
    }


def _manage_calendar_agent_consent(
    action: str,
    owner: str,
    payload: dict[str, str],
    authority: UnattendedAuthority,
    visit_open: Callable[[], bool],
) -> dict[str, object]:
    def require_live_visit() -> None:
        if not visit_open():
            raise PermissionError("calendar agent review visit ended")

    require_live_visit()
    if action == "clear_calendar_agent_consent":
        authority.clear_calendar_agent_consent(
            owner_user_id=owner, actor_user_id=owner, require_current_review=require_live_visit
        )
        require_live_visit()
        _audit_change(owner, "calendar_agent_consent", "revoked")
        return {"status": "calendar_agent_consent_cleared"}

    workspace = validate_workspace_scope(payload["workspace"])

    def current_workspace() -> bool:
        return visit_open() and workspace in read_agent_workspace_grants(owner) and visit_open()

    def require_current_workspace() -> None:
        if not current_workspace():
            raise PermissionError("current calendar agent workspace required")

    require_current_workspace()
    definitions = AgentDefinitionStore()
    agent = definitions.get(
        owner,
        payload["agent_id"],
        actor_user_id=owner,
        require_current_access=require_current_workspace,
    )
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != workspace
    ):
        raise PermissionError("current active calendar agent required")
    if not supports_agent_execution_policy(agent):
        raise PermissionError("calendar agent execution policy is unsupported")

    require_current_workspace()
    definition = CalendarAccountResolver.load().resolve_account(owner)
    binding = calendar_consent_binding(owner, definition)
    require_live_visit()
    if definition is None or binding is None:
        raise PermissionError("named calendar feed required")
    _, monitor = authority.admit_calendar(owner, UnattendedKind.MONITOR, binding)
    if monitor is None:
        raise PermissionError("current feed read grant required")

    def require_current_feed() -> None:
        require_live_visit()
        if CalendarAccountResolver.load().resolve_account(owner) != definition:
            raise PermissionError("calendar feed changed after review")
        require_live_visit()

    revision = definition_revision(agent)
    target = (
        CalendarAgentTarget(agent.agent_id, workspace, revision)
        if payload.get("calendar_agent_mode") == "event_start"
        else None
    )
    review_digest = authority.calendar_agent_review_digest(revision, monitor, target=target)

    def require_current_review() -> None:
        require_current_feed()
        definitions.require_current_definition(
            agent, actor_user_id=owner, authorize=current_workspace
        )
        require_current_feed()
        require_current_workspace()

    if action == "review_calendar_agent":
        source_kind, source = calendar_consent_source(definition.ics_source)
        require_current_review()
        if not authority.recheck(monitor).allowed:
            raise PermissionError("current feed read grant required")
        require_live_visit()
        return {
            "status": "calendar_agent_review_ready",
            "digest": review_digest,
            "name": agent.name,
            "feedId": definition.id,
            "feedReference": binding,
            "sourceKind": source_kind,
            "source": source,
            **({"calendarAgentMode": "event_start"} if target is not None else {}),
        }

    saved = authority.set_calendar_agent_consent(
        owner_user_id=owner,
        actor_user_id=owner,
        definition_digest=revision,
        monitor=monitor,
        confirmed_digest=payload["confirmed_digest"],
        require_current_review=require_current_review,
        target=target,
    )
    _audit_change(owner, "calendar_agent_consent", "allowed")
    require_current_review()
    _, current_monitor = authority.admit_calendar(owner, UnattendedKind.MONITOR, binding)
    if (
        current_monitor is None
        or current_monitor.grant_id != monitor.grant_id
        or (target is not None and authority.admit_calendar_agent(current_monitor) != saved)
    ):
        raise PermissionError("current feed read grant required")
    require_live_visit()
    return {"status": "calendar_agent_consent_saved", "expiresAt": saved.expires_at.isoformat()}


def _manage_inbox_agent_consent(
    action: str,
    owner: str,
    payload: dict[str, str],
    authority: UnattendedAuthority,
    visit_open: Callable[[], bool],
) -> dict[str, object]:
    def require_visit() -> None:
        if not visit_open():
            raise PermissionError("Inbox agent review visit ended")

    require_visit()
    if action == "clear_inbox_agent_consent":
        authority.clear_inbox_agent_consent(
            owner_user_id=owner, actor_user_id=owner, require_current_review=require_visit
        )
        _audit_change(owner, "email_inbox_agent_consent", "revoked")
        require_visit()
        return {"status": "inbox_agent_consent_cleared"}

    def current_mailbox() -> tuple[str, str] | None:
        require_visit()
        account = EmailAccountResolver.load().resolve_account_id(owner)
        require_visit()
        if account is None:
            return None
        try:
            email = get_email_service()
        except IntegrationNotConfiguredError:
            return None
        require_visit()
        key = email.inbox_arrival_account_key(user_id=owner, account_id=account)
        require_visit()
        if key is None or EmailAccountResolver.load().resolve_account_id(owner) != account:
            return None
        require_visit()
        return account, key

    reading_status = action == "get_inbox_agent_consent"
    empty: dict[str, object] = {"status": "inbox_agent_consent_ready", "approval": None}
    mailbox = current_mailbox() if reading_status else None
    approval = authority.admit_inbox_agent(owner, mailbox[1]) if mailbox is not None else None
    if reading_status:
        require_visit()
        if approval is None or approval.inbox_agent_target is None:
            return empty
        workspace = approval.inbox_agent_target.workspace_scope
        agent_id = approval.inbox_agent_target.agent_id
    else:
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = payload["agent_id"]

    def current_workspace() -> bool:
        return visit_open() and workspace in read_agent_workspace_grants(owner) and visit_open()

    def require_access() -> None:
        if not current_workspace() or (
            mailbox is not None and (current_mailbox() != mailbox or not current_workspace())
        ):
            raise PermissionError("Inbox agent review is no longer current")

    if not current_workspace() and reading_status:
        require_visit()
        return empty
    require_access()
    definitions = AgentDefinitionStore()
    agent = definitions.get(
        owner, agent_id, actor_user_id=owner, require_current_access=require_access
    )
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != workspace
    ):
        if reading_status:
            require_visit()
            return empty
        raise PermissionError("a current active Inbox agent is required")
    if not reading_status and not supports_agent_execution_policy(agent):
        raise PermissionError("Inbox agent execution policy is unsupported")

    if mailbox is None:
        require_access()
        mailbox = current_mailbox()
        if mailbox is None:
            raise PermissionError("an assigned IMAP Inbox is required")
    account, key = mailbox
    target = AgentConsentTarget(agent.agent_id, workspace, definition_revision(agent))

    def require_review() -> None:
        require_access()
        definitions.require_current_definition(
            agent, actor_user_id=owner, authorize=current_workspace
        )
        require_access()

    if reading_status:
        assert approval is not None
        require_review()
        current = authority.admit_inbox_agent(owner, key)
        require_access()
        if approval != current or approval.inbox_agent_target != target:
            return empty
        return {
            "status": "inbox_agent_consent_ready",
            "approval": {
                "name": agent.name,
                "scope": workspace,
                "expiresAt": approval.expires_at.isoformat(),
            },
        }

    if action == "review_inbox_agent":
        review_digest = authority.review_inbox_agent_consent(
            owner_user_id=owner, actor_user_id=owner, target=target, mailbox_key=key
        )
        require_review()
        return {
            "status": "inbox_agent_review_ready",
            "digest": review_digest,
            "name": agent.name,
            "accountId": account,
        }

    saved = authority.set_inbox_agent_consent(
        owner_user_id=owner,
        actor_user_id=owner,
        target=target,
        mailbox_key=key,
        confirmed_digest=payload["confirmed_digest"],
        require_current_review=require_review,
    )
    _audit_change(owner, "email_inbox_agent_consent", "allowed")
    require_review()
    if authority.admit_inbox_agent(owner, key) != saved:
        raise PermissionError("Inbox agent approval changed")
    require_visit()
    return {"status": "inbox_agent_consent_saved", "expiresAt": saved.expires_at.isoformat()}


def _manage_home_light_agent_consent(
    action: str,
    owner: str,
    payload: dict[str, str],
    authority: UnattendedAuthority,
    visit_open: Callable[[], bool],
) -> dict[str, object]:
    def require_visit() -> None:
        if not visit_open():
            raise PermissionError("Home Assistant light review visit ended")

    require_visit()
    if action == "clear_home_light_agent_consent":
        authority.clear_home_light_agent_consent(
            owner_user_id=owner, actor_user_id=owner, require_current_review=require_visit
        )
        _audit_change(owner, "home_light_agent_consent", "revoked")
        require_visit()
        return {"status": "home_light_agent_consent_cleared"}

    reading_status = action == "get_home_light_agent_consent"
    empty: dict[str, object] = {"status": "home_light_agent_consent_ready", "approval": None}
    approval = authority.home_light_agent_approval(owner) if reading_status else None
    saved_target = approval.grant.home_light_agent_target if approval is not None else None
    require_visit()
    if reading_status:
        if saved_target is None:
            return empty
        workspace = saved_target.agent.workspace_scope
        agent_id = saved_target.agent.agent_id
        entity_id = saved_target.entity_id
    else:
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = payload["agent_id"]
        entity_id = payload["entity_id"]

    # Check the exact entity syntax before loading any Home Assistant configuration.
    if not isinstance(entity_id, str) or not re.fullmatch(r"light\.[a-z0-9_]{1,64}", entity_id):
        raise ValueError("an exact Home Assistant light is required")

    def has_access() -> bool:
        return (
            visit_open()
            and not set(get_permissions(owner)).isdisjoint(
                {Permission.ha_control, Permission.admin}
            )
            and visit_open()
            and workspace in read_agent_workspace_grants(owner)
            and visit_open()
        )

    if not has_access():
        require_visit()
        if reading_status:
            return empty
        raise PermissionError("current Home and workspace access are required")

    def require_access() -> None:
        if not has_access():
            raise PermissionError("Home Assistant light access changed")

    definitions = AgentDefinitionStore()
    require_access()
    agent = definitions.get(
        owner, agent_id, actor_user_id=owner, require_current_access=require_access
    )
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != workspace
    ):
        require_visit()
        if reading_status:
            return empty
        raise PermissionError("a current active light agent is required")
    if not reading_status and not supports_agent_execution_policy(agent):
        raise PermissionError("Home Assistant light agent execution policy is unsupported")

    require_access()
    connection = HAConnection.read_current()
    require_visit()
    if connection is None:
        if reading_status:
            return empty
        raise PermissionError("a configured Home Assistant connection is required")
    connection_digest = connection.digest()
    if saved_target is not None and saved_target.connection_digest != connection_digest:
        return empty
    target = HomeLightAgentTarget(
        AgentConsentTarget(agent.agent_id, workspace, definition_revision(agent)),
        entity_id,
        connection_digest,
    )

    def require_review() -> None:
        require_access()
        definitions.require_current_definition(agent, actor_user_id=owner, authorize=has_access)
        require_access()
        current = HAConnection.read_current()
        if current is None or current.digest() != connection_digest:
            raise PermissionError("Home Assistant connection changed")
        require_access()

    if reading_status:
        require_review()
        if (
            approval is None
            or approval.grant.home_light_agent_target != target
            or authority.home_light_agent_approval(owner) != approval
        ):
            return empty
        require_visit()
        return {
            "status": "home_light_agent_consent_ready",
            "approval": {
                "name": agent.name,
                "scope": workspace,
                "entityId": entity_id,
                "expiresAt": approval.grant.expires_at.isoformat(),
            },
        }

    if action == "review_home_light_agent":
        endpoint = urlsplit(connection.base_url)
        if (
            endpoint.scheme not in ("http", "https")
            or not endpoint.hostname
            or endpoint.username is not None
        ):
            raise ValueError("invalid configured Home Assistant endpoint")
        digest = authority.review_home_light_agent_consent(
            owner_user_id=owner, actor_user_id=owner, target=target
        )
        require_review()
        return {
            "status": "home_light_agent_review_ready",
            "digest": digest,
            "name": agent.name,
            "entityId": entity_id,
            "server": f"{endpoint.scheme}://{endpoint.netloc}",
            "connectionReference": connection_digest[:12],
        }

    saved = authority.set_home_light_agent_consent(
        owner_user_id=owner,
        actor_user_id=owner,
        target=target,
        confirmed_digest=payload["confirmed_digest"],
        require_current_review=require_review,
    )
    _audit_change(owner, "home_light_agent_consent", "allowed")
    require_review()
    if authority.home_light_agent_approval(owner) != saved:
        raise PermissionError("Home Assistant light approval changed")
    require_visit()
    return {
        "status": "home_light_agent_consent_saved",
        "expiresAt": saved.grant.expires_at.isoformat(),
    }


def _manage_timer_agent_consent(
    action: str,
    owner: str,
    payload: dict[str, str],
    authority: UnattendedAuthority,
    visit_open: Callable[[], bool],
) -> dict[str, object]:
    review_expires_at: int | None = None
    if action == "save_timer_agent_consent":
        expiration = payload["review_expires_at"]
        if not isinstance(expiration, str) or not re.fullmatch(r"[1-9][0-9]{12}", expiration):
            raise ValueError("an exact timer agent review is required")
        review_expires_at = int(expiration)

    def require_visit() -> None:
        if not visit_open() or (
            review_expires_at is not None
            and not 0 < review_expires_at - int(time() * 1000) <= TIMER_REVIEW_MILLISECONDS
        ):
            raise PermissionError("timer agent review visit ended")

    require_visit()
    if action == "clear_timer_agent_consent":
        authority.clear_timer_agent_consent(
            owner_user_id=owner, actor_user_id=owner, require_current_review=require_visit
        )
        _audit_change(owner, "timer_agent_consent", "revoked")
        require_visit()
        return {"status": "timer_agent_consent_cleared"}

    if action == "list_timer_agent_candidates":
        timers = get_timekeeping_service()
        require_visit()
        now = timers.now_utc()
        require_visit()
        candidates = [
            {
                "timerId": timer.timer_id,
                "name": timer.name if _valid_draft_name(timer.name) else None,
                "deadlineAt": timer.deadline_at.isoformat(),
            }
            for timer in timers.list_timers(owner)
            if timer.status == "active"
            and re.fullmatch(r"tmr_[0-9a-f]{12}", timer.timer_id)
            and timer.deadline_at is not None
            and timedelta(0) < timer.deadline_at - now <= timedelta(hours=24)
        ][:40]
        require_visit()
        return {"status": "timer_agent_candidates_ready", "timers": candidates}

    reading_status = action == "get_timer_agent_consent"
    empty: dict[str, object] = {"status": "timer_agent_consent_ready", "approval": None}
    approval = authority.timer_agent_approval(owner) if reading_status else None
    saved_target = approval.grant.timer_agent_target if approval else None
    require_visit()
    if reading_status:
        if saved_target is None:
            return empty
        workspace = saved_target.agent.workspace_scope
        agent_id = saved_target.agent.agent_id
        timer_id = saved_target.timer_id
    else:
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = validate_workspace_scope(payload["agent_id"])
        timer_id = payload["timer_id"]
        if not isinstance(timer_id, str) or not re.fullmatch(r"tmr_[0-9a-f]{12}", timer_id):
            raise ValueError("an exact timer ID is required")

    def has_workspace() -> bool:
        require_visit()
        allowed = workspace in read_agent_workspace_grants(owner)
        require_visit()
        return allowed

    def require_workspace() -> None:
        if not has_workspace():
            raise PermissionError("current timer agent workspace access is required")

    if not has_workspace():
        if reading_status:
            return empty
        raise PermissionError("current timer agent workspace access is required")
    definitions = AgentDefinitionStore()
    agent = definitions.get(
        owner, agent_id, actor_user_id=owner, require_current_access=require_workspace
    )
    require_workspace()
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != workspace
    ):
        if reading_status:
            return empty
        raise PermissionError("a current active timer agent is required")
    if not reading_status and not supports_agent_execution_policy(agent):
        raise PermissionError("timer agent execution policy is unsupported")

    timers = get_timekeeping_service()
    require_visit()

    def require_current_agent() -> None:
        definitions.require_current_definition(agent, actor_user_id=owner, authorize=has_workspace)

    def read_timer() -> TimerRecord | None:
        require_current_agent()
        current = timers.get_timer(timer_id, owner)
        require_current_agent()
        return current

    timer = read_timer()
    if reading_status and timer is not None and timer.status == "fired":
        if (
            approval is None
            or committed_timer_occurrence(approval, timer, timers.now_utc()) is None
        ):
            return empty
        deadline = timer.fired_deadline_at
    else:
        deadline = timer.deadline_at if timer is not None and timer.status == "active" else None
    if timer is None or deadline is None or (not reading_status and deadline <= timers.now_utc()):
        if reading_status:
            return empty
        raise PermissionError("a future timer owned by this profile is required")
    target = TimerAgentTarget(
        AgentConsentTarget(agent.agent_id, workspace, definition_revision(agent)),
        timer_id,
        deadline,
        timer.schedule_revision,
    )

    def require_review() -> None:
        current = read_timer()
        if (
            current is None
            or current.status != "active"
            or current.deadline_at != deadline
            or current.schedule_revision != target.schedule_revision
        ):
            raise PermissionError("the reviewed timer changed")

    if reading_status:
        if (
            approval is None
            or saved_target != target
            or authority.timer_agent_approval(owner) != approval
        ):
            return empty
        current = read_timer()
        now = timers.now_utc()
        if current is None or not (
            (
                current.status == "active"
                and current.deadline_at == deadline
                and current.schedule_revision == target.schedule_revision
                and deadline > now
            )
            or committed_timer_occurrence(approval, current, now) is not None
        ):
            return empty
        if authority.timer_agent_approval(owner) != approval:
            return empty
        require_current_agent()
        return {
            "status": "timer_agent_consent_ready",
            "approval": {
                "name": agent.name,
                "scope": workspace,
                "expiresAt": approval.grant.expires_at.isoformat(),
            },
        }
    if action == "review_timer_agent":
        digest = authority.review_timer_agent_consent(
            owner_user_id=owner, actor_user_id=owner, target=target
        )
        require_review()
        return {
            "status": "timer_agent_review_ready",
            "digest": digest,
            "name": agent.name,
            "timerId": timer_id,
            "timerName": timer.name if _valid_draft_name(timer.name) else None,
            "deadlineAt": deadline.isoformat(),
        }
    saved = authority.set_timer_agent_consent(
        owner_user_id=owner,
        actor_user_id=owner,
        target=target,
        confirmed_digest=payload["confirmed_digest"],
        require_current_review=require_review,
    )
    _audit_change(owner, "timer_agent_consent", "allowed")
    require_current_agent()
    if authority.timer_agent_approval(owner) != saved:
        raise PermissionError("timer agent approval changed")
    require_current_agent()
    return {"status": "timer_agent_consent_saved", "expiresAt": saved.grant.expires_at.isoformat()}


def _manage_repository_agent_consent(
    action: str,
    owner: str,
    payload: dict[str, str],
    authority: UnattendedAuthority,
    visit_open: Callable[[], bool],
) -> dict[str, object]:
    review_expires_at: int | None = None
    if action == "save_repository_agent_consent":
        expiration = payload["review_expires_at"]
        digest = payload["confirmed_digest"]
        if (
            not isinstance(expiration, str)
            or not re.fullmatch(r"[1-9][0-9]{12}", expiration)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError("an exact repository enrollment review is required")
        review_expires_at = int(expiration)

    def review_is_live() -> bool:
        return visit_open() and (
            review_expires_at is None
            or 0 < review_expires_at - int(time() * 1000) <= REPOSITORY_REVIEW_MILLISECONDS
        )

    def require_visit() -> None:
        if not review_is_live():
            raise PermissionError("repository agent review visit ended")

    require_visit()
    if action == "clear_repository_agent_consent":
        authority.clear_repository_agent_consent(
            owner_user_id=owner, actor_user_id=owner, require_current_review=require_visit
        )
        _audit_change(owner, "repository_agent_consent", "revoked")
        require_visit()
        return {"status": "repository_agent_consent_cleared"}

    reading_status = action == "get_repository_agent_consent"
    empty: dict[str, object] = {"status": "repository_agent_consent_ready", "approval": None}
    approval = authority.repository_agent_approval(owner) if reading_status else None
    saved = approval.grant.repository_agent_target if approval else None
    require_visit()
    if reading_status:
        if saved is None or saved.installation_id is None:
            return empty
        workspace, agent_id = saved.agent.workspace_scope, saved.agent.agent_id
    else:
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = validate_workspace_scope(payload["agent_id"])
        if any(
            not isinstance(payload[field], str)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", payload[field])
            for field in ("repository_id", "app_id", "installation_id")
        ):
            raise ValueError("exact GitHub provider IDs are required")
        repository_id = int(payload["repository_id"])
        app_id = int(payload["app_id"])
        installation_id = int(payload["installation_id"])
        if not _valid_provider_id(app_id):
            raise ValueError("an exact GitHub App ID is required")
        enrollment = RepositoryArchiveEnrollment(
            owner, payload["repository"], repository_id, installation_id, None
        )

    def require_access() -> None:
        require_visit()
        if workspace not in read_agent_workspace_grants(owner):
            raise PermissionError("repository agent workspace access changed")
        require_visit()

    definitions = AgentDefinitionStore()
    require_access()
    agent = definitions.get(
        owner, agent_id, actor_user_id=owner, require_current_access=require_access
    )
    require_access()
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != workspace
    ):
        if reading_status:
            return empty
        raise PermissionError("a current active agent is required")
    target = AgentConsentTarget(agent.agent_id, workspace, definition_revision(agent))
    if reading_status:
        if approval is None or saved is None or saved.agent != target:
            return empty
        if saved.repository.current_vault_reference(owner) != saved.repository.credential_ref:
            return empty
        require_access()
        if authority.repository_agent_approval(owner) != approval:
            return empty
        require_visit()
        return {
            "status": "repository_agent_consent_ready",
            "approval": {
                "name": agent.name,
                "scope": workspace,
                "repository": saved.repository.repository,
                "expiresAt": approval.grant.expires_at.isoformat(),
            },
        }

    review = RepositoryArchiveEnrollmentReview(
        authority=authority,
        definitions=definitions,
        read_workspaces=read_agent_workspace_grants,
        visit_is_current=lambda current_owner: current_owner == owner and review_is_live(),
    )
    selection = {
        "repository_id": enrollment.repository_id,
        "app_id": app_id,
        "installation_id": enrollment.installation_id,
    }
    if action == "review_repository_agent":
        digest = review.prepare(owner, target, repository=enrollment.repository, **selection)
        require_visit()
        return {
            "status": "repository_agent_review_ready",
            "digest": digest,
            "name": agent.name,
            "repository": enrollment.repository,
        }

    issued = review.enroll_after_native_confirmation(
        owner,
        target,
        repository=enrollment.repository,
        confirmed_digest=payload["confirmed_digest"],
        **selection,
    )
    _audit_change(owner, "repository_agent_consent", "allowed")
    require_visit()
    if authority.repository_agent_approval(owner) != issued:
        raise PermissionError("repository agent approval changed")
    require_visit()
    return {
        "status": "repository_agent_consent_saved",
        "expiresAt": issued.grant.expires_at.isoformat(),
    }


def _review_file_agent(
    action: str,
    owner: str,
    payload: dict[str, object],
    authority: UnattendedAuthority,
    visit_open: Callable[[], bool],
) -> dict[str, object]:
    review_folder = action == "review_file_agent_folder"

    def now_ms() -> int:
        return int(time() * 1000)

    deadline = now_ms() + FILE_REVIEW_MILLISECONDS if review_folder else payload["expires_at"]
    if type(deadline) is not int:
        raise ValueError("an exact file agent review is required")

    def visit_is_current() -> bool:
        return visit_open() and 0 < deadline - now_ms() <= FILE_REVIEW_MILLISECONDS

    if not visit_is_current():
        raise PermissionError("file agent review visit ended")
    visit_id = payload["visit_id"]
    if not isinstance(visit_id, str) or str(UUID(visit_id)) != visit_id:
        raise ValueError("an exact file agent visit is required")
    workspace = validate_workspace_scope(payload["workspace"])
    agent_id = validate_workspace_scope(payload["agent_id"])
    expected_revision = payload["expected_revision"]
    if (
        not isinstance(expected_revision, str)
        or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None
    ):
        raise ValueError("an exact file agent revision is required")
    folder = payload["folder"]
    if not isinstance(folder, str):
        raise ValueError("an exact workspace folder is required")
    root = PureWindowsPath(folder)
    relative_file = None
    if not review_folder:
        file = payload["file"]
        folder_digest = payload["folder_digest"]
        if (
            not isinstance(file, str)
            or not isinstance(folder_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", folder_digest) is None
        ):
            raise ValueError("an exact file agent review is required")
        selected_file = PureWindowsPath(file)
        relative_file = selected_file.relative_to(root)
        # NTFS directories can contain distinct names that differ only in case.
        if not relative_file.parts or selected_file.parts[1 : len(root.parts)] != root.parts[1:]:
            raise ValueError("an exact file agent review is required")

    def has_workspace() -> bool:
        return (
            visit_is_current()
            and workspace in read_agent_workspace_grants(owner)
            and visit_is_current()
        )

    def require_workspace() -> None:
        if not has_workspace():
            raise PermissionError("current file agent workspace access is required")

    require_workspace()
    definitions = AgentDefinitionStore()
    agent = definitions.get(
        owner, agent_id, actor_user_id=owner, require_current_access=require_workspace
    )
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != workspace
        or definition_revision(agent) != expected_revision
    ):
        raise PermissionError("a current active file agent is required")
    if not supports_agent_execution_policy(agent):
        raise PermissionError("file agent execution policy is unsupported")
    target = AgentConsentTarget(agent.agent_id, workspace, expected_revision)

    def selection_is_current() -> bool:
        if not has_workspace():
            return False
        definitions.require_current_definition(agent, actor_user_id=owner, authorize=has_workspace)
        return has_workspace()

    directory = WorkspaceDirectoryReview.prepare(
        owner, target, root, is_current=selection_is_current
    )
    if directory is None:
        raise PermissionError("reviewed workspace folder unavailable")
    folder_binding = directory.consent_binding()
    folder_receipt = (
        f"askrex-file-agent-folder-review/v1:{payload['session_id']}:{visit_id}:"
        f"{deadline}:{folder_binding}"
    )
    folder_digest = hashlib.sha256(folder_receipt.encode("ascii")).hexdigest()
    if not selection_is_current():
        raise PermissionError("file agent review visit ended")
    if relative_file is None:
        return {
            "status": "file_agent_folder_review_ready",
            "digest": folder_digest,
            "expiresAt": deadline,
        }
    if folder_digest != payload["folder_digest"]:
        raise PermissionError("reviewed workspace folder changed")
    source = FileSourceReview.prepare(
        owner, target, directory, relative_file, is_current=selection_is_current
    )
    if source is None:
        raise PermissionError("reviewed file unavailable")
    review = authority.review_file_agent_consent(
        owner_user_id=owner, actor_user_id=owner, source=source, is_current=selection_is_current
    )
    if not selection_is_current():
        raise PermissionError("file agent review visit ended")
    file_receipt = f"askrex-file-agent-review/v1:{folder_digest}:{review.binding}:{review.revision}"
    digest = hashlib.sha256(file_receipt.encode("ascii")).hexdigest()
    if action == "save_file_agent_consent":
        if payload["confirmed_digest"] != digest or not selection_is_current():
            raise PermissionError("exact file agent review changed")
        grant = authority.set_file_agent_consent(
            owner_user_id=owner,
            actor_user_id=owner,
            source=source,
            confirmed_review=review,
            is_current=selection_is_current,
        )
        _audit_change(owner, "file_agent_consent", "allowed")
        saved = authority.file_agent_approval(
            owner, is_current=selection_is_current, respect_quiet_hours=False
        )
        if saved is None or saved.grant != grant or not selection_is_current():
            raise PermissionError("file agent consent unavailable on readback")
        return {"status": "file_agent_consent_saved", "expiresAt": grant.expires_at.isoformat()}
    return {"status": "file_agent_review_ready", "digest": digest, "expiresAt": deadline}


def _manage_webhook_agent_consent(
    action: str,
    owner: str,
    payload: dict[str, object],
    authority: UnattendedAuthority,
    visit_open: Callable[[], bool],
) -> dict[str, object]:
    if sys.platform != "win32" or not visit_open():
        raise PermissionError("private webhook review visit unavailable")
    confirming = action in ("save_webhook_agent_consent", "retire_webhook_agent")
    visit_id = payload["visit_id"]
    if not isinstance(visit_id, str) or str(UUID(visit_id)) != visit_id:
        raise ValueError("an exact private webhook visit is required")
    deadline = (
        payload["expires_at"] if confirming else int(time() * 1000) + WEBHOOK_REVIEW_MILLISECONDS
    )
    if type(deadline) is not int:
        raise ValueError("an exact private webhook deadline is required")

    def visit_current() -> bool:
        return visit_open() and 0 < deadline - int(time() * 1000) <= WEBHOOK_REVIEW_MILLISECONDS

    def require_visit() -> None:
        if not visit_current():
            raise PermissionError("private webhook review visit ended")

    service = WebhookSenderConsent(authority)
    if action in ("review_webhook_agent_retirement", "retire_webhook_agent"):
        saved = authority.read_webhook_agent_registration(
            owner_user_id=owner, actor_user_id=owner, require_current=require_visit
        )
        if saved is None:
            if confirming:
                raise PermissionError("private webhook retirement review changed")
            return {"status": "webhook_agent_not_enrolled"}
        grant_id, registration = saved
        sender = registration.sender
        binding = sender.consent_binding(registration.target)
        receipt = (
            f"askrex-webhook-agent-retirement/v1:{payload['session_id']}:{visit_id}:"
            f"{deadline}:{grant_id}:{binding}"
        )
        digest = hashlib.sha256(receipt.encode("ascii")).hexdigest()
        if not confirming:
            return {
                "status": "webhook_agent_retirement_ready",
                "digest": digest,
                "expiresAt": deadline,
                "recipientId": sender.recipient_id,
                "senderId": sender.sender_id,
                "keyId": sender.key_id,
            }
        if payload["confirmed_digest"] != digest:
            raise PermissionError("private webhook retirement review changed")
        service.retire(
            sender,
            registration.target,
            actor_user_id=owner,
            grant_id=grant_id,
            require_current=require_visit,
        )
        _audit_change(owner, "webhook_agent_consent", "revoked")
        if (
            authority.read_webhook_agent_registration(
                owner_user_id=owner, actor_user_id=owner, require_current=require_visit
            )
            is not None
        ):
            raise PermissionError("private webhook retirement unavailable on readback")
        return {"status": "webhook_agent_retired"}

    workspace = validate_workspace_scope(payload["workspace"])
    agent_id = validate_workspace_scope(payload["agent_id"])
    revision = payload["expected_revision"]
    if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{64}", revision) is None:
        raise ValueError("an exact private webhook agent revision is required")
    recipient, sender_id, key_id = (
        payload[name] for name in ("recipient_id", "sender_id", "key_id")
    )
    for identifier in (recipient, sender_id, key_id):
        if not isinstance(identifier, str) or WEBHOOK_ID.fullmatch(identifier) is None:
            raise ValueError("exact private webhook installation and key IDs are required")
    assert isinstance(recipient, str) and isinstance(sender_id, str) and isinstance(key_id, str)

    def workspace_current() -> bool:
        return (
            visit_current() and workspace in read_agent_workspace_grants(owner) and visit_current()
        )

    def require_workspace() -> None:
        if not workspace_current():
            raise PermissionError("current private webhook workspace access is required")

    require_workspace()
    definitions = AgentDefinitionStore()
    agent = definitions.get(
        owner, agent_id, actor_user_id=owner, require_current_access=require_workspace
    )
    if (
        agent is None
        or agent.lifecycle_status is not AgentLifecycle.ACTIVE
        or agent.workspace_scope != workspace
        or definition_revision(agent) != revision
    ):
        raise PermissionError("a current active private webhook agent is required")
    if not supports_agent_execution_policy(agent):
        raise PermissionError("private webhook agent execution policy is unsupported")

    def require_current() -> None:
        require_workspace()
        definitions.require_current_definition(
            agent, actor_user_id=owner, authorize=workspace_current
        )
        require_workspace()

    require_current()
    credentials = CredentialManager(scope="user", user_id=owner)
    ref = credentials.get_contextual_vault_reference(
        f"{WEBHOOK_INTEGRATION}:{sender_id}:{key_id}",
        integration=WEBHOOK_INTEGRATION,
        account=sender_id,
        slot=key_id,
    )
    if ref is None:
        raise PermissionError("private webhook signing key unavailable")
    sender = WebhookSender(owner, recipient, sender_id, key_id, ref)
    target = AgentConsentTarget(agent_id, workspace, revision)
    review = service.review(sender, target, actor_user_id=owner, require_current=require_current)
    receipt = (
        f"askrex-webhook-agent-review/v1:{payload['session_id']}:{visit_id}:"
        f"{deadline}:{review.binding}:{review.revision}"
    )
    digest = hashlib.sha256(receipt.encode("ascii")).hexdigest()
    if not confirming:
        return {"status": "webhook_agent_review_ready", "digest": digest, "expiresAt": deadline}
    if payload["confirmed_digest"] != digest:
        raise PermissionError("exact private webhook review changed")
    review = replace(
        review, expires_at=min(review.expires_at, datetime.fromtimestamp(deadline / 1000, UTC))
    )
    grant = service.confirm(
        sender, target, review, actor_user_id=owner, require_confirmed_review=require_current
    )
    _audit_change(owner, "webhook_agent_consent", "allowed")
    saved = authority.read_webhook_agent_registration(
        owner_user_id=owner,
        actor_user_id=owner,
        require_current=require_current,
        expected_grant=grant,
    )
    if saved is None:
        raise PermissionError("private webhook consent unavailable on readback")
    return {"status": "webhook_agent_consent_saved", "expiresAt": grant.expires_at.isoformat()}


def _validate_workspace_request(
    payload: object, visit_open: Callable[[], bool] | None
) -> tuple[dict[str, Any], str, str]:
    if not isinstance(payload, dict) or payload.get("data_scope") != "private":
        raise ValueError("Invalid desktop visit")
    session = payload.get("session_id")
    if not isinstance(session, str) or str(UUID(session)) != session:
        raise ValueError("Invalid desktop visit")
    action = payload.get("action")
    fields = {"user", "session_id", "data_scope", "action"}
    if action in ("set", "set_settings_workspace_access"):
        fields.update({"workspace", "allowed"})
    if action == "create_first_workspace":
        fields.add("workspace")
    if action == "set_scheduled_monitoring":
        fields.add("allowed")
    if action == "set_monitor_inbox_consent":
        fields.update({"job_id", "confirmed_digest", "allowed"})
    if action == "set_calendar_consent":
        fields.update({"allowed", "kind", "confirmed_binding"})
    if action in ("review_calendar_agent", "save_calendar_agent_consent"):
        fields.update({"agent_id", "workspace"})
        if payload.get("calendar_agent_mode") == "event_start":
            fields.add("calendar_agent_mode")
    if action in ("review_inbox_agent", "save_inbox_agent_consent"):
        fields.update({"agent_id", "workspace"})
    if action in ("review_home_light_agent", "save_home_light_agent_consent"):
        fields.update({"agent_id", "workspace", "entity_id"})
    if action in ("review_timer_agent", "save_timer_agent_consent"):
        fields.update({"agent_id", "workspace", "timer_id"})
    if action in FILE_AGENT_REVIEW_MODES.values():
        fields.update({"agent_id", "workspace", "expected_revision", "folder", "visit_id"})
    if action in ("review_file_agent", "save_file_agent_consent"):
        fields.update({"file", "expires_at", "folder_digest"})
    if action in WEBHOOK_AGENT_MODES.values():
        fields.add("visit_id")
    if action in ("review_webhook_agent", "save_webhook_agent_consent"):
        fields.update(
            {
                "agent_id",
                "workspace",
                "expected_revision",
                "recipient_id",
                "sender_id",
                "key_id",
            }
        )
    if action in ("save_webhook_agent_consent", "retire_webhook_agent"):
        fields.update({"expires_at", "confirmed_digest"})
    if action in ("review_repository_agent", "save_repository_agent_consent"):
        fields.update(
            {"agent_id", "workspace", "repository", "repository_id", "app_id", "installation_id"}
        )
    if action in ("save_repository_agent_consent", "save_timer_agent_consent"):
        fields.add("review_expires_at")
    if action in (
        "save_calendar_agent_consent",
        "save_inbox_agent_consent",
        "save_home_light_agent_consent",
        "save_repository_agent_consent",
        "save_timer_agent_consent",
        "save_file_agent_consent",
    ):
        fields.add("confirmed_digest")
    if action in ("register_monitor", "resume_monitor"):
        fields.update({"agent_id", "workspace", "confirmed_digest", "interval_seconds"})
        if "daily_schedule" in payload:
            fields.add("daily_schedule")
    if action == "resume_monitor":
        fields.add("confirmed_schedule")
    if action == "list_mcp_drafts":
        fields.add("workspace")
    if action in ("review_mcp_catalog", "replace_mcp_endpoint"):
        fields.update({"workspace", "server_id", "draft_revision"})
    if action == "create_mcp_draft":
        fields.update({"workspace", "server_id", "workspace_revision"})
    if action in ("replace_mcp_endpoint", "create_mcp_draft"):
        fields.add("endpoint")
    if action in ("get_agent_note", "set_agent_note", "list_agent_runs"):
        fields.update({"agent_id", "workspace"})
    if action == "set_agent_note":
        fields.update({"note", "expected_revision"})
    if action in DRAFT_ACTIONS:
        fields.update({"agent_id", "workspace", "expected_revision"})
    if action == "list_settings_workspaces" and "workspace" in payload:
        fields.add("workspace")
    if action in REVIEWED_DRAFT_WRITES:
        fields.add("workspace_grant_revision")
    activating = action in ("activate_agent_draft", "resume_agent")
    if activating:
        fields.add("confirmed_activation")
    approving = action in ("approve_agent_draft", "reapprove_agent")
    if approving:
        fields.add("confirmed_approval")
    if action == "rename_agent_draft":
        fields.add("name")
    if action == "set_agent_draft_text":
        fields.update({"field", "text"})
    if action == "clear_agent_draft_policy":
        fields.add("policy")
    if action == "set_agent_draft_automation":
        fields.update({"field", "selected"})
    if action == "set_agent_draft_wall_limit":
        fields.add("seconds")
    if action == "set_agent_draft_tool_limit":
        fields.add("tool_calls")
    if action == "set_agent_draft_token_limit":
        fields.update({"field", "tokens"})
    if action == "set_agent_draft_read_retry_limit":
        fields.add("read_retries")
    if action in (
        "set_agent_draft_private_memory",
        "set_agent_draft_clock",
        "set_agent_draft_motion",
    ):
        fields.add("allowed")
    if action == "remove_agent_draft_capability":
        fields.add("capability_id")
    if action == "remove_unknown_agent_draft_allowances":
        fields.add("reviewed_allowances")
    if action == "remove_obsolete_agent_draft_procedures":
        fields.add("reviewed_procedures")
    if action in (*PROCEDURE_REVIEWS, *PROCEDURE_EDITS):
        fields.add("procedure_name")
    if action in PROCEDURE_EDITS:
        fields.add("reviewed_procedure")
    if action == "set_agent_draft_model":
        fields.add("confirmed_model")
    if action == "create_agent_draft":
        fields.update({"agent_id", "workspace", "name", "purpose", "instructions"})
    if action == "clone_agent_draft":
        fields.update({"agent_id", "workspace", "expected_revision", "new_agent_id", "name"})
    if action == "restrict_agent":
        fields.add("restriction")
    if (
        action
        not in (
            "list",
            "list_settings_workspaces",
            "set",
            "set_settings_workspace_access",
            "create_first_workspace",
            "register_monitor",
            "resume_monitor",
            "set_monitor_inbox_consent",
            "get_scheduled_monitoring",
            "set_scheduled_monitoring",
            "get_calendar_consent",
            "review_calendar_consent",
            "set_calendar_consent",
            "get_calendar_agent_consent",
            "review_calendar_agent",
            "save_calendar_agent_consent",
            "clear_calendar_agent_consent",
            *INBOX_AGENT_CONSENT_ACTIONS,
            *HOME_LIGHT_AGENT_CONSENT_ACTIONS,
            *TIMER_AGENT_CONSENT_ACTIONS,
            *FILE_AGENT_REVIEW_MODES.values(),
            *FILE_AGENT_CONTROL_MODES.values(),
            *WEBHOOK_AGENT_MODES.values(),
            *REPOSITORY_AGENT_CONSENT_ACTIONS,
            "get_agent_note",
            "set_agent_note",
            "list_agent_runs",
            "create_agent_draft",
            "clone_agent_draft",
            *DRAFT_ACTIONS,
            "list_mcp_drafts",
            "review_mcp_catalog",
            "replace_mcp_endpoint",
            "create_mcp_draft",
        )
        or payload.keys() != fields
        or (action in VISIT_ACTIONS) != (visit_open is not None)
    ):
        raise ValueError("Invalid workspace request")

    owner = validate_user_id(payload["user"])
    return payload, action, owner


def _manage_runs_and_mcp(
    action: str, owner: str, payload: dict[str, Any], visit_open: Callable[[], bool] | None
) -> dict[str, object] | None:
    if action == "list_agent_runs":
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = payload["agent_id"]
        assert visit_open is not None
        definitions = AgentDefinitionStore()
        grant_revision = (
            read_agent_workspace_grant_revision(owner, workspace) if visit_open() else None
        )

        def require_live_workspace() -> None:
            if (
                grant_revision is None
                or not visit_open()
                or read_agent_workspace_grant_revision(owner, workspace) != grant_revision
                or not visit_open()
            ):
                raise PermissionError("agent run history is unavailable")

        require_live_workspace()
        history_agent = definitions.get(
            owner, agent_id, actor_user_id=owner, require_current_access=require_live_workspace
        )
        if history_agent is None or history_agent.workspace_scope != workspace:
            raise PermissionError("agent run history is unavailable")
        require_live_workspace()
        runs = AgentRunStore().recent_for_agent(
            agent_id,
            actor_user_id=owner,
            workspace_scope=workspace,
            is_current_visit=visit_open,
            require_current_access=require_live_workspace,
        )
        require_live_workspace()
        history: dict[str, object] = {
            "status": "agent_runs_ready",
            "runs": [
                {
                    "runId": run.run_id,
                    "status": run.status.value,
                    "durationMs": run.duration_ms,
                    "agentVersion": run.agent_version,
                    "calendarStarted": monitor_source == CALENDAR_AGENT_SOURCE,
                    "inboxStarted": monitor_source == INBOX_AGENT_SOURCE,
                    **(
                        {"homeLightStarted": True}
                        if monitor_source == HOME_LIGHT_AGENT_SOURCE
                        else {}
                    ),
                    **(
                        {"repositoryStarted": True}
                        if monitor_source == REPOSITORY_AGENT_SOURCE
                        else {}
                    ),
                    **({"timerStarted": True} if monitor_source == TIMER_AGENT_SOURCE else {}),
                    **({"fileStarted": True} if monitor_source == FILE_AGENT_SOURCE else {}),
                    "linkedActionCount": linked_action_count,
                    "actionOutcomes": (
                        list(action_outcomes) if action_outcomes is not None else None
                    ),
                }
                for run, linked_action_count, action_outcomes, monitor_source in runs
            ],
        }
        require_live_workspace()
        return history
    if action in (
        "list_mcp_drafts",
        "review_mcp_catalog",
        "replace_mcp_endpoint",
        "create_mcp_draft",
    ):
        workspace = validate_workspace_scope(payload["workspace"])
        assert visit_open is not None
        visit_is_open = visit_open
        deadline = monotonic() + 8.0
        grant_revision = (
            read_agent_workspace_grant_revision(owner, workspace) if visit_is_open() else None
        )

        def current_mcp_workspace() -> bool:
            return (
                visit_is_open()
                and read_agent_workspace_grant_revision(owner, workspace) == grant_revision
                and visit_is_open()
            )

        def require_current_draft_access() -> None:
            if not current_mcp_workspace():
                raise PermissionError("MCP draft workspace access is unavailable")

        if grant_revision is None:
            raise PermissionError("MCP draft workspace access is unavailable")
        require_current_draft_access()
        inventory_revision = hashlib.sha256(
            json.dumps(["mcp-draft-workspace", owner, workspace, grant_revision]).encode()
        ).hexdigest()
        creating = action == "create_mcp_draft"
        if creating and payload["workspace_revision"] != inventory_revision:
            raise PermissionError("MCP draft workspace inventory is no longer current")

        store = McpServerDefinitionStore()
        if action == "list_mcp_drafts":
            drafts = store.list(
                owner,
                actor_user_id=owner,
                workspace_scope=workspace,
                is_current_visit=current_mcp_workspace,
            )
            inventory: dict[str, object] = {
                "status": "mcp_drafts_ready",
                "workspaceRevision": inventory_revision,
                "drafts": [
                    {
                        "serverId": draft.server_id,
                        "transport": "http" if draft.endpoint else "stdio",
                        **(
                            {"revision": _http_draft_revision(draft, grant_revision)}
                            if draft.endpoint
                            else {}
                        ),
                    }
                    for draft in drafts
                ],
            }
            require_current_draft_access()
            return inventory

        reviewed = payload.get("draft_revision")
        if not creating and (
            not isinstance(reviewed, str) or re.fullmatch(r"[0-9a-f]{64}", reviewed) is None
        ):
            raise ValueError("Invalid catalog draft revision")
        reviewed_grant = grant_revision

        def matches_reviewed_draft(draft: McpServerDefinition) -> bool:
            return (
                draft.endpoint is not None
                and _http_draft_revision(draft, reviewed_grant) == reviewed
            )

        if action in ("replace_mcp_endpoint", "create_mcp_draft"):
            endpoint = payload["endpoint"]
            server = payload["server_id"]
            if not isinstance(endpoint, str) or not isinstance(server, str):
                raise ValueError("Invalid MCP draft fields")
            require_current_draft_access()
            previous = None
            if creating:
                updated = McpServerDefinition(
                    server, owner, workspace_scope=workspace, endpoint=endpoint
                )
            else:
                previous = store.get(
                    owner,
                    server,
                    actor_user_id=owner,
                    workspace_scope=workspace,
                    require_current_access=require_current_draft_access,
                )
                require_current_draft_access()
                if previous is None or not matches_reviewed_draft(previous):
                    return {"status": "mcp_draft_conflict"}
                updated = replace(previous, endpoint=endpoint)
            audit_action = "mcp_draft_created" if creating else "mcp_draft_endpoint"
            try:
                saved_mcp_draft = store.save(
                    updated,
                    actor_user_id=owner,
                    workspace_scope=workspace,
                    expected=previous,
                    may_write=current_mcp_workspace,
                    create_only=creating,
                )
            except McpDraftReadbackDenied:
                _audit_change(owner, audit_action, "attempted_unverified")
                raise
            except (McpDraftConflictError, McpDraftLimitError) as error:
                if not current_mcp_workspace():
                    raise PermissionError("MCP draft workspace access is unavailable") from None
                status = (
                    "mcp_draft_limit"
                    if isinstance(error, McpDraftLimitError)
                    else "mcp_draft_conflict"
                )
                return {"status": status}
            _audit_change(owner, audit_action, "saved")
            if not store.confirms_reviewed_draft(
                saved_mcp_draft, actor_user_id=owner, is_current_visit=current_mcp_workspace
            ):
                require_current_draft_access()
                return {"status": "mcp_draft_conflict"}
            return {"status": "mcp_draft_saved"}

        server = payload["server_id"]
        if not isinstance(server, str):
            raise ValueError("Invalid MCP server ID")

        def can_deliver_catalog() -> bool:
            return monotonic() < deadline and current_mcp_workspace() and monotonic() < deadline

        def require_catalog_access() -> None:
            if not can_deliver_catalog():
                raise PermissionError("MCP catalog review is unavailable")

        snapshot = review_saved_loopback_catalog(
            store,
            actor_user_id=owner,
            workspace_scope=workspace,
            server_id=server,
            is_current_visit=can_deliver_catalog,
            matches_reviewed_draft=matches_reviewed_draft,
            max_seconds=deadline - monotonic(),
        )
        if snapshot is None:
            raise PermissionError("MCP catalog review is unavailable")
        catalog: dict[str, object] = {
            "status": "mcp_catalog_ready",
            "workspace": workspace,
            "serverId": server,
            "draftRevision": reviewed,
            "tools": [tool.name for tool in snapshot.tools],
            "resources": (
                None
                if snapshot.resources is None
                else [resource.name for resource in snapshot.resources]
            ),
            "prompts": snapshot.prompts,
            "rejected": snapshot.rejected,
        }
        require_catalog_access()
        saved_catalog_draft = store.get(
            owner,
            server,
            actor_user_id=owner,
            workspace_scope=workspace,
            require_current_access=require_catalog_access,
        )
        if (
            saved_catalog_draft is None
            or not matches_reviewed_draft(saved_catalog_draft)
            or not store.confirms_reviewed_draft(
                saved_catalog_draft, actor_user_id=owner, is_current_visit=can_deliver_catalog
            )
        ):
            raise PermissionError("MCP catalog review is unavailable")
        return catalog
    return None


def _manage_workspace_consents(
    action: str,
    owner: str,
    payload: dict[str, Any],
    visit_open: Callable[[], bool] | None,
    authority: UnattendedAuthority,
) -> dict[str, object] | None:
    if action in WEBHOOK_AGENT_MODES.values():
        assert visit_open is not None
        return _manage_webhook_agent_consent(action, owner, payload, authority, visit_open)

    if action in INBOX_AGENT_CONSENT_ACTIONS:
        assert visit_open is not None
        return _manage_inbox_agent_consent(action, owner, payload, authority, visit_open)

    if action in HOME_LIGHT_AGENT_CONSENT_ACTIONS:
        assert visit_open is not None
        return _manage_home_light_agent_consent(action, owner, payload, authority, visit_open)

    if action in TIMER_AGENT_CONSENT_ACTIONS:
        assert visit_open is not None
        return _manage_timer_agent_consent(action, owner, payload, authority, visit_open)

    if action in FILE_AGENT_REVIEW_MODES.values():
        assert visit_open is not None
        return _review_file_agent(action, owner, payload, authority, visit_open)

    if action in FILE_AGENT_CONTROL_MODES.values():
        assert visit_open is not None
        if action == "get_file_agent_consent":
            expiry = authority.file_agent_consent_expiry(owner, is_current=visit_open)
            if not visit_open():
                raise PermissionError("file agent consent visit ended")
            return {
                "status": "file_agent_consent_ready",
                "expiresAt": expiry.isoformat() if expiry else None,
            }

        def require_file_control_visit() -> None:
            if not visit_open():
                raise PermissionError("file agent consent visit ended")

        authority.clear_file_agent_consent(
            owner_user_id=owner,
            actor_user_id=owner,
            require_current_review=require_file_control_visit,
        )
        _audit_change(owner, "file_agent_consent", "revoked")
        return {"status": "file_agent_consent_cleared"}

    if action in REPOSITORY_AGENT_CONSENT_ACTIONS:
        assert visit_open is not None
        return _manage_repository_agent_consent(action, owner, payload, authority, visit_open)

    if action == "get_calendar_agent_consent":
        assert visit_open is not None
        return _read_calendar_agent_consent(owner, authority, visit_open)
    if action in (
        "review_calendar_agent",
        "save_calendar_agent_consent",
        "clear_calendar_agent_consent",
    ):
        assert visit_open is not None
        return _manage_calendar_agent_consent(action, owner, payload, authority, visit_open)

    if action in ("get_calendar_consent", "review_calendar_consent", "set_calendar_consent"):
        assert visit_open is not None
        if not visit_open():
            raise PermissionError("Calendar consent visit ended")
        definition = CalendarAccountResolver.load().resolve_account(owner)
        binding = calendar_consent_binding(owner, definition)
        if not visit_open():
            raise PermissionError("Calendar consent visit ended")
        if action == "set_calendar_consent":
            allowed = payload["allowed"]
            kind = UnattendedKind(payload["kind"])
            confirmed = payload["confirmed_binding"]
            if type(allowed) is not bool:
                raise ValueError("Invalid calendar consent decision")
            if (allowed and binding is None) or (not allowed and confirmed is not None):
                raise ValueError("Invalid calendar consent")

            def require_current_consent() -> None:
                if not visit_open():
                    raise PermissionError("Calendar consent visit ended")
                if allowed:
                    current = CalendarAccountResolver.load().resolve_account(owner)
                    if confirmed != binding or calendar_consent_binding(owner, current) != binding:
                        raise PermissionError("Calendar consent source changed")
                if not visit_open():
                    raise PermissionError("Calendar consent visit ended")

            expires = authority.set_calendar_consent(
                owner_user_id=owner,
                actor_user_id=owner,
                kind=kind,
                binding_digest=binding,
                allowed=allowed,
                require_current_consent=require_current_consent,
            )
            if (expires is not None) is not allowed:
                raise OSError("Could not confirm calendar consent")
            _audit_change(
                owner, f"calendar_{kind.value}_consent", "allowed" if allowed else "revoked"
            )
        monitor, notify, paused = authority.calendar_consent_status(
            owner, actor_user_id=owner, binding_digest=binding
        )
        response = {
            "status": "calendar_consent_ready",
            "configured": binding is not None,
            "monitorExpiresAt": monitor.isoformat() if monitor else None,
            "notifyExpiresAt": notify.isoformat() if notify else None,
            "paused": paused,
        }
        if action == "review_calendar_consent" and binding is not None and definition is not None:
            source_kind, source = calendar_consent_source(definition.ics_source)
            response.update({"binding": binding, "sourceKind": source_kind, "source": source})
        if not visit_open():
            raise PermissionError("Calendar consent visit ended")
        return response

    if action == "get_scheduled_monitoring":
        assert visit_open is not None
        if not visit_open():
            raise PermissionError("Scheduled monitoring consent visit ended")
        monitoring_status = authority.scheduled_monitoring_status(owner, actor_user_id=owner)
        if not visit_open():
            raise PermissionError("Scheduled monitoring consent visit ended")
        return {
            "status": "monitoring_ready",
            "monitoring": _monitoring_projection(monitoring_status),
        }
    if action == "set_scheduled_monitoring":
        assert visit_open is not None

        def require_monitoring_visit() -> None:
            if not visit_open():
                raise PermissionError("Scheduled monitoring consent visit ended")

        require_monitoring_visit()
        allowed = payload["allowed"]
        monitoring_status = authority.set_scheduled_monitoring(
            owner_user_id=owner,
            actor_user_id=owner,
            allowed=allowed,
            require_current_visit=require_monitoring_visit,
        )
        if not visit_open():
            _audit_change(owner, "scheduled_monitoring_consent", "attempted_unverified")
            require_monitoring_visit()
        if (monitoring_status.expires_at is not None) is not allowed:
            raise OSError("Could not confirm the scheduled monitoring permission")
        _audit_change(owner, "scheduled_monitoring_consent", "allowed" if allowed else "revoked")
        return {
            "status": "monitoring_ready",
            "monitoring": _monitoring_projection(monitoring_status),
        }
    return None


def _manage_agent_notes_and_monitors(
    action: str,
    owner: str,
    payload: dict[str, Any],
    visit_open: Callable[[], bool] | None,
    authority: UnattendedAuthority,
    definitions: AgentDefinitionStore,
) -> dict[str, object] | None:
    if action in ("get_agent_note", "set_agent_note"):
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = payload["agent_id"]
        assert visit_open is not None
        note_workspace_revision = (
            read_agent_workspace_grant_revision(owner, workspace) if visit_open() else None
        )

        def live_note_workspace() -> bool:
            return (
                note_workspace_revision is not None
                and visit_open()
                and read_agent_workspace_grant_revision(owner, workspace) == note_workspace_revision
                and visit_open()
            )

        def require_note_workspace() -> None:
            if not live_note_workspace():
                raise PermissionError("private agent memory is unavailable")

        def can_manage_note() -> bool:
            if not live_note_workspace():
                return False
            try:
                definition = definitions.get(
                    owner,
                    agent_id,
                    actor_user_id=owner,
                    require_current_access=require_note_workspace,
                )
            except PermissionError:
                return False
            return (
                definition is not None
                and definition.workspace_scope == workspace
                and _permits_private_memory(definition)
                and live_note_workspace()
            )

        saving = action == "set_agent_note"
        saved_revision = None
        if saving:
            if not can_manage_note():
                raise PermissionError("private agent memory is unavailable")
            expected = payload["expected_revision"]
            if expected is not None and (
                not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None
            ):
                raise ValueError("Invalid private agent memory revision")
            try:
                saved_revision = LongTermMemory.set_agent_note(
                    owner=owner,
                    actor_user_id=owner,
                    workspace=workspace,
                    agent_id=agent_id,
                    note=payload["note"],
                    expected_revision=expected,
                    authorize=can_manage_note,
                )
            except (AgentNoteReadbackDenied, AgentNoteReadbackFailed):
                _audit_change(owner, "agent_private_note", "attempted_unverified")
                raise

        def read_note() -> tuple[str, str | None]:
            if not can_manage_note():
                raise PermissionError("private agent memory is unavailable")
            note, revision = LongTermMemory.agent_note(
                owner=owner,
                actor_user_id=owner,
                workspace=workspace,
                agent_id=agent_id,
                authorize=can_manage_note,
            )
            if not can_manage_note():
                raise PermissionError("private agent memory is unavailable")
            if saving and (revision != saved_revision or note != payload["note"]):
                raise OSError("could not confirm the saved agent note")
            return note, revision

        try:
            note, revision = read_note()
        except (OSError, ValueError, RuntimeError):
            if saving:
                _audit_change(owner, "agent_private_note", "attempted_unverified")
            raise
        if saving:
            _audit_change(owner, "agent_private_note", "saved" if note else "cleared")
            # Auditing may wait on another writer. Return only the current snapshot.
            note, revision = read_note()
        return {"status": "note_ready", "note": note, "revision": revision}
    if action == "set_monitor_inbox_consent":
        assert visit_open is not None
        job_id = payload["job_id"]
        digest = payload["confirmed_digest"]
        allowed = payload["allowed"]
        if (
            not isinstance(job_id, str)
            or str(UUID(job_id)) != job_id
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or type(allowed) is not bool
        ):
            raise ValueError("Invalid monitor Inbox confirmation")
        expiry = set_owner_monitor_inbox_consent(
            get_scheduler(),
            definitions,
            authority,
            actor_user_id=owner,
            job_id=job_id,
            confirmed_digest=digest,
            allowed=allowed,
            visit_open=visit_open,
        )
        if (expiry is not None) is not allowed:
            raise OSError("Could not confirm monitor Inbox consent")
        outcome = "inbox_allowed" if allowed else "inbox_revoked"
        _audit_change(owner, "agent_monitor_inbox_consent", outcome)
        if not visit_open():
            raise PermissionError("Monitor Inbox confirmation ended")
        return {"status": outcome}

    if action in ("register_monitor", "resume_monitor"):
        assert visit_open is not None
        if not visit_open():
            raise PermissionError("Monitor registration authority ended")
        workspace = validate_workspace_scope(payload["workspace"])
        digest = payload["confirmed_digest"]
        interval = payload["interval_seconds"]
        if (
            not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or type(interval) is not int
            or interval != MONITOR_INTERVAL_SECONDS
        ):
            raise ValueError("Invalid monitor confirmation")
        daily_schedule = payload.get("daily_schedule")
        if "daily_schedule" in payload:
            if not isinstance(daily_schedule, str):
                raise ValueError("Invalid daily monitor confirmation")
            DailyMonitorSchedule.parse(daily_schedule)
        confirmed_pause = None
        if action == "resume_monitor":
            token = payload["confirmed_schedule"]
            if not isinstance(token, str):
                raise ValueError("Invalid paused schedule")
            job_id, _, revision = token.partition(":")
            if str(UUID(job_id)) != job_id or re.fullmatch(r"[0-9a-f]{64}", revision) is None:
                raise ValueError("Invalid paused schedule")
            confirmed_pause = (job_id, revision)
        scheduler = get_scheduler()
        registered = register_owner_monitor(
            scheduler,
            definitions,
            authority,
            actor_user_id=owner,
            agent_id=payload["agent_id"],
            interval_seconds=interval,
            confirmed_digest=digest,
            confirmed_pause=confirmed_pause,
            expected_workspace=workspace,
            visit_open=visit_open,
            daily_schedule=daily_schedule,
        )
        expected_revision = Scheduler.monitor_inbox_revision(registered)
        expected_next_run = registered.next_run

        def require_saved_monitor() -> None:
            if not visit_open():
                raise PermissionError("Monitor registration authority ended")
            saved_job = scheduler.get_job(registered.job_id)
            if (
                not visit_open()
                or saved_job is None
                or expected_revision is None
                or Scheduler.monitor_inbox_revision(saved_job) != expected_revision
                or saved_job.next_run != expected_next_run
            ):
                raise OSError("Could not confirm the saved monitor registration")

        outcome = "resumed" if action == "resume_monitor" else "scheduled"
        try:
            require_saved_monitor()
            _audit_change(owner, "agent_monitor_schedule", outcome)
            require_saved_monitor()
        except OSError:
            _audit_change(owner, "agent_monitor_schedule", "attempted_unverified")
            raise
        return {"status": outcome}
    return None


def _workspace_snapshot(
    action: str,
    owner: str,
    payload: dict[str, Any],
    visit_open: Callable[[], bool] | None,
    authority: UnattendedAuthority,
    definitions: AgentDefinitionStore,
) -> dict[str, object]:
    creation_workspace = None
    creation_grant = None
    if action == "list_settings_workspaces" and "workspace" in payload:
        creation_workspace = validate_workspace_scope(payload["workspace"])
        assert visit_open is not None
        if visit_open():
            creation_grant = read_agent_workspace_grant_revision(owner, creation_workspace)
        if creation_grant is None:
            raise PermissionError("Agent draft workspace access is unavailable")

    def require_listing_visit() -> None:
        if visit_open is not None and not visit_open():
            raise PermissionError("Workspace visit is no longer current")
        if creation_workspace is not None and (
            read_agent_workspace_grant_revision(owner, creation_workspace) != creation_grant
            or visit_open is None
            or not visit_open()
        ):
            raise PermissionError("Agent draft workspace access is unavailable")

    definitions_available = True
    try:
        require_listing_visit()
        owned = definitions.list(
            owner,
            actor_user_id=owner,
            require_current_access=require_listing_visit if visit_open is not None else None,
        )
    except (AgentStoreCorruptRecordError, OSError):
        require_listing_visit()
        # Existing memberships remain removable during a definition-store outage.
        logger.warning("Agent workspace definitions are unavailable")
        owned = []
        definitions_available = False
    known = {definition.workspace_scope for definition in owned}

    if action == "create_first_workspace":
        workspace = validate_workspace_scope(payload["workspace"])
        if not re.fullmatch(r"private_[0-9a-f]{32}", workspace):
            raise ValueError("Invalid private workspace scope")
        if not definitions_available or visit_open is None:
            raise PermissionError("Workspace creation is unavailable")
        if known or not create_first_agent_workspace_grant(
            owner, workspace, actor_user_id=owner, visit_open=visit_open
        ):
            return {"status": "workspace_conflict"}
        try:
            require_listing_visit()
            if workspace not in read_agent_workspace_grants(owner):
                raise OSError("Could not confirm workspace creation")
        except (OSError, sqlite3.Error):
            _audit_change(owner, "agent_workspace_membership", "attempted_unverified")
            raise
        _audit_change(owner, "agent_workspace_membership", "created_private")
        require_listing_visit()
        return {"status": "workspace_created", "scope": workspace}

    if action in ("set", "set_settings_workspace_access"):
        workspace = validate_workspace_scope(payload["workspace"])
        allowed = payload["allowed"]
        if type(allowed) is not bool or (allowed and workspace not in known):
            raise PermissionError("Workspace membership change denied")
        require_listing_visit()
        set_agent_workspace_grant(
            owner, workspace, actor_user_id=owner, allowed=allowed, visit_open=visit_open
        )
        granted = read_agent_workspace_grants(owner)
        if (workspace in granted) is not allowed:
            raise ValueError("Could not confirm workspace membership")
        _audit_change(owner, "agent_workspace_membership", "added" if allowed else "removed")
        if action == "set_settings_workspace_access":
            require_listing_visit()
            return {"status": "workspace_access_saved", "scope": workspace, "allowed": allowed}
    else:
        require_listing_visit()
        granted = read_agent_workspace_grants(owner)

    require_listing_visit()
    try:
        monitoring = authority.scheduled_monitoring_status(owner, actor_user_id=owner)
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Scheduled monitoring permission is unavailable")
        monitoring = None
    require_listing_visit()
    monitor_candidates, monitor_inbox = _monitor_candidates(
        owner,
        owned,
        granted,
        authority,
        require_current=require_listing_visit,
        can_schedule=(
            monitoring is not None and not monitoring.paused and monitoring.expires_at is not None
        ),
    )
    # A scheduler or permission read can outlast the workspace grant used to start it.
    require_listing_visit()
    granted = read_agent_workspace_grants(owner)
    workspace_snapshot: dict[str, object] = {
        "status": "ready",
        "definitionsAvailable": definitions_available,
        "draftAgents": [
            _draft_summary(definition)
            for definition in owned
            if definition.workspace_scope in granted
            and definition.lifecycle_status is AgentLifecycle.DRAFT
            and _valid_draft_name(definition.name)
        ][:64],
        "agentRevisions": [
            {**_draft_summary(definition), "lifecycle": definition.lifecycle_status.value}
            for definition in owned
            if definition.workspace_scope in granted
            and definition.lifecycle_status
            in (
                AgentLifecycle.DRAFT,
                AgentLifecycle.VALIDATED,
                AgentLifecycle.APPROVED,
                AgentLifecycle.ACTIVE,
                AgentLifecycle.PAUSED,
                AgentLifecycle.REVOKED,
            )
            and _valid_draft_name(definition.name)
        ][:64],
        "localAgents": [
            {
                "agentId": definition.agent_id,
                "name": definition.name,
                "scope": definition.workspace_scope,
            }
            for definition in owned
            if definition.workspace_scope in granted
            and definition.lifecycle_status is AgentLifecycle.ACTIVE
        ][:64],
        "memoryAgents": [
            {
                "agentId": definition.agent_id,
                "name": definition.name,
                "scope": definition.workspace_scope,
            }
            for definition in owned
            if definition.workspace_scope in granted and _permits_private_memory(definition)
        ],
        "monitorCandidates": [item for item in monitor_candidates if item["scope"] in granted],
        "workspaces": [
            {"scope": scope, "allowed": scope in granted} for scope in sorted(known | granted)
        ],
    }
    if inbox_rows := [item for item in monitor_inbox if item["scope"] in granted]:
        workspace_snapshot["monitorInbox"] = inbox_rows
    if creation_grant is not None:
        workspace_snapshot["workspaceGrantRevision"] = creation_grant
    require_listing_visit()
    return workspace_snapshot


def _create_or_clone_agent_draft(
    action: str,
    owner: str,
    payload: dict[str, Any],
    definitions: AgentDefinitionStore,
    workspace: str,
    may_edit_draft: Callable[[], bool],
    require_draft_access: Callable[[], None],
) -> dict[str, object] | None:
    if action == "create_agent_draft":
        agent_id = payload["agent_id"]
        name, purpose, instructions = (payload[key] for key in ("name", "purpose", "instructions"))
        if (
            not isinstance(agent_id, str)
            or re.fullmatch(r"agent_[0-9a-f]{32}", agent_id) is None
            or not _valid_draft_name(name)
            or not _valid_draft_text(purpose, 160)
            or not _valid_draft_text(instructions, 600)
        ):
            raise ValueError("Invalid agent draft fields")
        if not may_edit_draft():
            raise PermissionError("Agent draft workspace access is unavailable")
        try:
            saved = definitions.save_draft(
                AgentDefinition(
                    agent_id=agent_id,
                    owner_user_id=owner,
                    workspace_scope=workspace,
                    name=name,
                    description=purpose,
                    purpose=purpose,
                    instructions=instructions,
                ),
                actor_user_id=owner,
                expected_revision=None,
                authorize=may_edit_draft,
            )
        except AgentDraftConflictError:
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable") from None
            return {"status": "draft_conflict"}
        _audit_change(owner, "agent_draft_creation", "saved")
        if not may_edit_draft():
            raise PermissionError("Agent draft workspace access is unavailable")
        try:
            definitions.require_current_draft(saved, actor_user_id=owner, authorize=may_edit_draft)
        except AgentDraftConflictError:
            return {"status": "draft_conflict"}
        return {"status": "draft_ready", "draft": _draft_summary(saved)}

    if action == "clone_agent_draft":
        # A clone starts a new inert draft from the reviewed source text and limits.
        # Model, capabilities, memory, triggers and delegation are never copied, so
        # the copy gains no authority until it is chosen, validated and approved.
        source_id, new_id = payload["agent_id"], payload["new_agent_id"]
        name, source_revision = payload["name"], payload["expected_revision"]
        if (
            not isinstance(source_id, str)
            or not isinstance(new_id, str)
            or re.fullmatch(r"agent_[0-9a-f]{32}", new_id) is None
            or new_id == source_id
            or not _valid_draft_name(name)
            or not isinstance(source_revision, str)
            or re.fullmatch(r"[0-9a-f]{64}", source_revision) is None
        ):
            raise ValueError("Invalid agent draft clone")
        require_draft_access()
        clone_source = definitions.get(
            owner, source_id, actor_user_id=owner, require_current_access=require_draft_access
        )
        require_draft_access()
        if (
            clone_source is None
            or clone_source.workspace_scope != workspace
            or clone_source.lifecycle_status is AgentLifecycle.ARCHIVED
            or definition_revision(clone_source) != source_revision
            or not _valid_draft_text(clone_source.purpose, 160)
            or not _valid_draft_text(clone_source.instructions, 600)
        ):
            return {"status": "draft_conflict"}
        limit_keys = ("max_wall_seconds", "max_tool_calls", "max_tokens", "max_input_tokens")
        source_limits = clone_source.resource_policy
        resource_policy = {k: source_limits[k] for k in limit_keys if k in source_limits}
        retry_policy = (
            {"max_read_retries": clone_source.retry_policy["max_read_retries"]}
            if "max_read_retries" in clone_source.retry_policy
            else {}
        )
        try:
            saved = definitions.save_draft_copy(
                clone_source,
                AgentDefinition(
                    agent_id=new_id,
                    owner_user_id=owner,
                    workspace_scope=workspace,
                    name=name,
                    description=clone_source.purpose,
                    purpose=clone_source.purpose,
                    instructions=clone_source.instructions,
                    resource_policy=resource_policy,
                    retry_policy=retry_policy,
                ),
                actor_user_id=owner,
                authorize=may_edit_draft,
            )
        except AgentDraftConflictError:
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable") from None
            return {"status": "draft_conflict"}
        _audit_change(owner, "agent_draft_clone", "saved")
        if not may_edit_draft():
            raise PermissionError("Agent draft workspace access is unavailable")
        try:
            definitions.require_current_draft(saved, actor_user_id=owner, authorize=may_edit_draft)
        except AgentDraftConflictError:
            return {"status": "draft_conflict"}
        return {"status": "draft_ready", "draft": _draft_summary(saved)}
    return None


def _validate_draft_edit_fields(
    action: str, payload: dict[str, Any]
) -> tuple[str, Any, dict[str, Any]]:
    values: dict[str, Any] = {}
    revision = payload["expected_revision"]
    model_digest = payload.get("confirmed_model")
    if action == "clear_agent_draft_policy":
        policy = payload["policy"]
        if not isinstance(policy, str) or policy not in REMOVABLE_DRAFT_POLICIES:
            raise ValueError("Invalid draft policy")
        policy_field = REMOVABLE_DRAFT_POLICIES[policy]
        values.update(policy=policy, policy_field=policy_field)
    if action == "set_agent_draft_text":
        field, draft_text = payload["field"], payload["text"]
        if field not in ("purpose", "instructions") or not _valid_draft_text(
            draft_text, 160 if field == "purpose" else 600
        ):
            raise ValueError("Invalid agent draft text")
    if action == "set_agent_draft_automation":
        automation_field, selected = payload["field"], payload["selected"]
        if automation_field not in ("manualTrigger", "inboxNotice") or type(selected) is not bool:
            raise ValueError("Invalid agent draft automation setting")
        values.update(automation_field=automation_field, selected=selected)
    if action == "set_agent_draft_wall_limit":
        seconds = payload["seconds"]
        if type(seconds) is not int or not 1 <= seconds <= MAX_AGENT_WALL_SECONDS:
            raise ValueError("Invalid agent draft time limit")
        values.update(seconds=seconds)
    if action == "set_agent_draft_tool_limit":
        tool_calls = payload["tool_calls"]
        if type(tool_calls) is not int or not 0 <= tool_calls <= MAX_AGENT_TOOL_CALLS:
            raise ValueError("Invalid agent draft tool call limit")
        values.update(tool_calls=tool_calls)
    if action == "set_agent_draft_token_limit":
        token_field, tokens = payload["field"], payload["tokens"]
        if not isinstance(token_field, str) or token_field not in TOKEN_LIMIT_FIELDS:
            raise ValueError("Invalid agent draft token limit field")
        token_key, _, token_maximum = TOKEN_LIMIT_FIELDS[token_field]
        if type(tokens) is not int or not 0 <= tokens <= token_maximum:
            raise ValueError("Invalid agent draft token limit")
        values.update(token_field=token_field, token_key=token_key, tokens=tokens)
    if action == "set_agent_draft_read_retry_limit":
        read_retries = payload["read_retries"]
        if type(read_retries) is not int or not 0 <= read_retries <= MAX_AGENT_READ_RETRIES:
            raise ValueError("Invalid agent draft read retry limit")
        values.update(read_retries=read_retries)
    if action == "set_agent_draft_private_memory":
        memory_allowed = payload["allowed"]
        if type(memory_allowed) is not bool:
            raise ValueError("Invalid private agent memory setting")
        values.update(memory_allowed=memory_allowed)
    if action in ("set_agent_draft_clock", "set_agent_draft_motion"):
        capability_allowed = payload["allowed"]
        if type(capability_allowed) is not bool:
            raise ValueError("Invalid agent capability setting")
        capability_id = "time_now" if action == "set_agent_draft_clock" else "device.capabilities"
        values.update(capability_allowed=capability_allowed, capability_id=capability_id)
    if action == "remove_agent_draft_capability":
        capability_id = payload["capability_id"]
        if not isinstance(capability_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", capability_id
        ):
            raise ValueError("Invalid draft capability")
        values.update(capability_id=capability_id)
    if action == "remove_unknown_agent_draft_allowances":
        reviewed_allowances = payload["reviewed_allowances"]
        if not isinstance(reviewed_allowances, str) or not re.fullmatch(
            r"[0-9a-f]{64}", reviewed_allowances
        ):
            raise ValueError("Invalid draft allowance review")
        values.update(reviewed_allowances=reviewed_allowances)
    if action == "remove_obsolete_agent_draft_procedures":
        reviewed_procedures = payload["reviewed_procedures"]
        if not isinstance(reviewed_procedures, str) or not re.fullmatch(
            r"[0-9a-f]{64}", reviewed_procedures
        ):
            raise ValueError("Invalid draft procedure review")
        values.update(reviewed_procedures=reviewed_procedures)
    removing_procedure = action in (
        "get_agent_draft_procedure_removal",
        "remove_agent_draft_procedure",
    )
    values.update(removing_procedure=removing_procedure)
    if action in (*PROCEDURE_REVIEWS, *PROCEDURE_EDITS):
        procedure_name = payload["procedure_name"]
        if not _valid_draft_text(procedure_name, 160):
            raise ValueError("Invalid draft procedure name")
        values.update(procedure_name=procedure_name)
    if action in PROCEDURE_EDITS:
        reviewed_procedure = payload["reviewed_procedure"]
        if not isinstance(reviewed_procedure, str) or not re.fullmatch(
            r"[0-9a-f]{64}", reviewed_procedure
        ):
            raise ValueError("Invalid draft procedure review")
        values.update(reviewed_procedure=reviewed_procedure)
    if (
        not isinstance(revision, str)
        or re.fullmatch(r"[0-9a-f]{64}", revision) is None
        or (action == "rename_agent_draft" and not _valid_draft_name(payload["name"]))
        or (
            action == "set_agent_draft_model"
            and (
                not isinstance(model_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", model_digest) is None
            )
        )
    ):
        raise ValueError("Invalid draft edit")
    return revision, model_digest, values


def _manage_draft_revision_or_restriction(
    action: str,
    owner: str,
    workspace_revision: str,
    payload: dict[str, Any],
    definitions: AgentDefinitionStore,
    workspace: str,
    draft: AgentDefinition | None,
    revision: str,
    may_edit_draft: Callable[[], bool],
    require_draft_access: Callable[[], None],
) -> dict[str, object] | None:
    if action == "get_agent_revision":
        if (
            draft is None
            or draft.workspace_scope != workspace
            or draft.lifecycle_status is AgentLifecycle.ARCHIVED
            or definition_revision(draft) != revision
            or not _valid_draft_name(draft.name)
        ):
            return {"status": "draft_conflict"}
        try:
            definitions.require_current_definition(
                draft, actor_user_id=owner, authorize=may_edit_draft
            )
        except AgentDraftConflictError:
            require_draft_access()
            return {"status": "draft_conflict"}
        require_draft_access()
        return {
            "status": "agent_revision_ready",
            "draft": _draft_summary(draft),
            "lifecycle": draft.lifecycle_status.value,
            "privateMemory": _permits_private_memory(draft),
            "workspaceGrantRevision": workspace_revision,
        }
    if action == "restrict_agent":
        restriction = payload["restriction"]
        if restriction not in ("pause", "revoke", "private_memory"):
            raise ValueError("Invalid agent restriction")
        if draft is None or draft.workspace_scope != workspace:
            return {"status": "draft_conflict"}
        try:
            if restriction == "private_memory":
                # Narrows authority only; the lifecycle state is kept and the
                # changed revision stops any run admitted under the old one.
                saved = definitions.withdraw_private_memory(
                    draft,
                    actor_user_id=owner,
                    confirmed_revision=revision,
                    authorize=may_edit_draft,
                )
                _audit_change(owner, "agent_private_memory_withdrawal", "saved")
                if not may_edit_draft():
                    raise PermissionError("Agent workspace access is unavailable")
                definitions.require_current_definition(
                    saved, actor_user_id=owner, authorize=may_edit_draft
                )
                return {
                    "status": "private_memory_withdrawn",
                    "lifecycle": saved.lifecycle_status.value,
                }
            target = AgentLifecycle.PAUSED if restriction == "pause" else AgentLifecycle.REVOKED
            saved = definitions.restrict_definition(
                draft,
                actor_user_id=owner,
                confirmed_revision=revision,
                target_status=target,
                authorize=may_edit_draft,
            )
            _audit_change(owner, "agent_restriction", saved.lifecycle_status.value)
            if not may_edit_draft():
                raise PermissionError("Agent workspace access is unavailable")
            definitions.require_current_definition(
                saved, actor_user_id=owner, authorize=may_edit_draft
            )
        except AgentDraftConflictError:
            return {"status": "draft_conflict"}
        return {"status": saved.lifecycle_status.value}
    return None


def _read_agent_draft_details(
    action: str,
    owner: str,
    workspace_revision: str,
    definitions: AgentDefinitionStore,
    draft: AgentDefinition,
    revision: str,
    values: dict[str, Any],
    visit_open: Callable[[], bool] | None,
    inspect_resident: Callable[[AgentDefinition, str, Callable[[], bool]], str] | None,
    may_edit_draft: Callable[[], bool],
) -> dict[str, object] | None:
    if action == "get_agent_draft_text":
        if not may_edit_draft():
            raise PermissionError("Agent draft workspace access is unavailable")
        wall_seconds = draft.resource_policy.get("max_wall_seconds", DEFAULT_AGENT_WALL_SECONDS)
        tool_limit = draft.resource_policy.get("max_tool_calls", DEFAULT_AGENT_TOOL_CALLS)
        retry_limit = draft.retry_policy.get("max_read_retries", DEFAULT_AGENT_READ_RETRIES)
        preview: dict[str, object] = {
            "status": "draft_text_ready",
            "draft": _draft_summary(draft),
            "workspaceGrantRevision": workspace_revision,
            "purpose": draft.purpose if _valid_draft_text(draft.purpose, 160) else None,
            "instructions": (
                draft.instructions if _valid_draft_text(draft.instructions, 600) else None
            ),
            "wallSeconds": (
                wall_seconds
                if type(wall_seconds) is int and 0 <= wall_seconds <= MAX_AGENT_WALL_SECONDS
                else None
            ),
            "toolCalls": (
                tool_limit
                if type(tool_limit) is int and 0 <= tool_limit <= MAX_AGENT_TOOL_CALLS
                else None
            ),
            "readRetries": (
                retry_limit
                if type(retry_limit) is int and 0 <= retry_limit <= MAX_AGENT_READ_RETRIES
                else None
            ),
            "privateMemory": private_memory_setting(draft),
            "clockAllowed": _capability_setting(draft, "time_now"),
            "motionAllowed": _capability_setting(draft, "device.capabilities"),
            **_draft_automation_settings(draft),
        }
        for field, (key, default, maximum) in TOKEN_LIMIT_FIELDS.items():
            limit = draft.resource_policy.get(key, default)
            preview[field] = limit if type(limit) is int and 0 <= limit <= maximum else None
        try:
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
        except AgentDraftConflictError:
            return {"status": "draft_conflict"}
        return preview
    if action in PROCEDURE_REVIEWS:
        try:
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
            review = _draft_procedure_review(
                draft,
                values["procedure_name"],
                removing=values["removing_procedure"],
                can_read=may_edit_draft,
            )
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
        except AgentDraftConflictError:
            return {"status": "draft_conflict"}
        if review is None:
            return {"status": "draft_procedure_unavailable"}
        _, procedure_version, digest = review
        return {
            "status": (
                "draft_procedure_removal_ready"
                if values["removing_procedure"]
                else "draft_procedure_ready"
            ),
            "draft": _draft_summary(draft),
            "procedureVersion": procedure_version,
            "reviewDigest": digest,
            "workspaceGrantRevision": workspace_revision,
        }
    if action == "inspect_agent_draft_references":
        assert visit_open is not None
        references, removable, unknown = _review_draft_capabilities(draft)
        unsupported_policies = [
            policy
            for policy, field in REMOVABLE_DRAFT_POLICIES.items()
            if _valid_draft_name(draft.name)
            and getattr(draft, field) != _supported_draft_policy_entries(draft, policy)
        ]
        if references == "resolved":
            if not draft.capability_bindings:
                references = "none"
            elif all(binding["effect"] == "deny" for binding in draft.capability_bindings):
                references = "deny_only"
        try:
            if draft.skill_refs:
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
            elif not may_edit_draft():
                return {"status": "draft_conflict"}
            skills = inspect_skill_references(draft, can_read=may_edit_draft)
            model = inspect_model_policy(draft)
            try:
                resolve_agent_limits(draft)
            except ValueError:
                runtime_policy = "blocked"
            else:
                runtime_policy = "supported"
            configured = "not_applicable"
            route = None
            if model == "local_policy":
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                route = configured_agent_route(fresh=True)
                configured = _configured_model_status(draft, route)
            resident = "not_applicable"
            if configured == "matches_configuration":
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                resident = (
                    inspect_resident(draft, revision, may_edit_draft)
                    if inspect_resident
                    else "unavailable"
                )
                if resident == "draft_conflict":
                    return {"status": "draft_conflict"}
            # A linked procedure can change while configuration or resident Core is read.
            if draft.skill_refs and model == "local_policy":
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                skills = inspect_skill_references(draft, can_read=may_edit_draft)
            obsolete = []
            if skills in {"invalid_reference", "unavailable"} and _valid_draft_name(draft.name):
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                obsolete = obsolete_skill_reference_indexes(draft, can_read=may_edit_draft)
            # A resident observation applies only to the route sampled before these reads.
            if route is not None and (
                draft.skill_refs
                or (configured == "matches_configuration" and inspect_resident is not None)
            ):
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                current_route = configured_agent_route(fresh=True)
                if (current_route.provider, current_route.model) != (
                    route.provider,
                    route.model,
                ):
                    configured = _configured_model_status(draft, current_route)
                    resident = (
                        "unavailable" if configured == "matches_configuration" else "not_applicable"
                    )
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
        except AgentDraftConflictError:
            return {"status": "draft_conflict"}
        return {
            "status": "draft_references_checked",
            "capabilities": references,
            "skills": skills,
            "model": model,
            "configuredModel": configured,
            "residentModel": resident,
            "runtimePolicy": runtime_policy,
            **({"approvalPolicyBlocked": True} if draft.approval_policy else {}),
            **({"delegationPolicyBlocked": True} if delegation_targets(draft) is None else {}),
            **_stored_automation(draft),
            **(
                {"draft": _draft_summary(draft), "workspaceGrantRevision": workspace_revision}
                if removable or unknown or obsolete or unsupported_policies
                else {}
            ),
            **({"unsupportedPolicies": unsupported_policies} if unsupported_policies else {}),
            **({"removableCapabilities": removable} if removable else {}),
            **(
                {
                    "unknownAllowances": {
                        "count": len(unknown),
                        "digest": _reference_indexes_digest(unknown),
                    }
                }
                if unknown
                else {}
            ),
            **(
                {
                    "obsoleteProcedures": {
                        "count": len(obsolete),
                        "digest": _reference_indexes_digest(obsolete),
                    }
                }
                if obsolete
                else {}
            ),
        }
    return None


def _manage_agent_draft_lifecycle(
    action: str,
    owner: str,
    payload: dict[str, Any],
    workspace_revision: str,
    definitions: AgentDefinitionStore,
    draft: AgentDefinition,
    revision: str,
    model_digest: Any,
    visit_open: Callable[[], bool] | None,
    inspect_resident: Callable[[AgentDefinition, str, Callable[[], bool]], str] | None,
    may_edit_draft: Callable[[], bool],
) -> dict[str, object] | None:
    try:
        if action == "review_agent_draft_automation":
            stored = _stored_automation(draft)
            if not stored or not _valid_draft_name(draft.name):
                return {"status": "draft_conflict"}
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
            return {
                "status": "draft_automation_ready",
                "draft": _draft_summary(draft),
                "workspaceGrantRevision": workspace_revision,
                **stored,
            }
        if action in {"get_agent_draft_model", "set_agent_draft_model"}:
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
            choice = _draft_model_choice(revision)
            if action == "get_agent_draft_model":
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                if choice is None:
                    return {"status": "draft_model_unavailable"}
                if not _valid_draft_name(draft.name):
                    return {"status": "draft_conflict"}
                return {
                    "status": "draft_model_ready",
                    "draft": _draft_summary(draft),
                    "workspaceGrantRevision": workspace_revision,
                    **choice,
                }
            if choice is None or choice["digest"] != model_digest:
                return {"status": "draft_conflict"}

            def may_save_model() -> bool:
                return (
                    may_edit_draft()
                    and _draft_model_choice(revision) == choice
                    and may_edit_draft()
                )

            model_policy = {
                "allowed_providers": [choice["provider"]],
                "allowed_models": [choice["model"]],
            }
            if draft.model_policy == model_policy:
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_save_model
                )
                return {"status": "draft_model_saved", "draft": _draft_summary(draft)}
            saved = definitions.save_draft(
                replace(draft, model_policy=model_policy, updated_at=datetime.now(UTC)),
                actor_user_id=owner,
                expected_revision=revision,
                authorize=may_save_model,
            )
            _audit_change(owner, "agent_draft_model", "saved")
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable")
            definitions.require_current_draft(saved, actor_user_id=owner, authorize=may_save_model)
            return {"status": "draft_model_saved", "draft": _draft_summary(saved)}

        def require_current_review() -> bool:
            definitions.require_current_definition(
                draft, actor_user_id=owner, authorize=may_edit_draft
            )
            return True

        if action in {"get_approved_agent_draft", "get_paused_agent_draft"}:
            if not _valid_draft_name(draft.name):
                return {"status": "draft_conflict"}
            assert visit_open is not None
            require_current_review()
            skill_status, procedures = resolve_skill_references(
                draft, None, can_read=require_current_review
            )
            if draft.skill_refs:
                require_current_review()
            if skill_status not in {"none", "resolved"}:
                return {"status": "activation_blocked"}
            state = (
                inspect_resident(draft, revision, may_edit_draft)
                if inspect_resident is not None and may_edit_draft()
                else "unavailable"
            )
            require_current_review()
            if state == "draft_conflict":
                return {"status": "draft_conflict"}
            if state != "ready":
                return {"status": "activation_blocked"}
            if procedures:
                current = resolve_skill_references(draft, None, can_read=require_current_review)
                require_current_review()
                if current != ("resolved", procedures):
                    return {"status": "activation_blocked"}
            digest = activation_review_digest(revision, workspace_revision, procedures)
            if action == "get_paused_agent_draft":
                return {
                    "status": "draft_resume_ready",
                    "draft": _draft_summary(draft),
                    "activationDigest": digest,
                }
            return {
                "status": "draft_activation_ready",
                "draft": _draft_summary(draft),
                "activationDigest": digest,
                **_stored_automation(draft),
            }
        if action in {"get_validated_agent_draft", "get_revoked_agent_draft"}:
            if not _valid_draft_name(draft.name):
                return {"status": "draft_conflict"}

            approval_procedures = _resolve_draft_references(draft, can_read=require_current_review)
            require_current_review()
            if approval_procedures is None:
                return {"status": "draft_validation_blocked"}
            return {
                "status": "draft_approval_ready",
                "draft": _draft_summary(draft),
                "workspaceGrantRevision": workspace_revision,
                "approvalDigest": approval_review_digest(
                    revision, workspace_revision, approval_procedures
                ),
            }
        if action in {"activate_agent_draft", "resume_agent"}:
            assert visit_open is not None
            confirmed_activation = payload["confirmed_activation"]
            require_current_review()
            skill_status, procedures = resolve_skill_references(
                draft, None, can_read=require_current_review
            )
            if draft.skill_refs:
                require_current_review()
            if skill_status not in {"none", "resolved"} or (
                confirmed_activation
                != activation_review_digest(revision, workspace_revision, procedures)
            ):
                return {"status": "draft_conflict"}
            status = _activate_resident(draft, confirmed_activation, may_edit_draft)
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable")
            return {"status": status}
        if action in {"approve_agent_draft", "reapprove_agent"}:

            def matches_approval_review(checked: AgentDefinition) -> bool:
                procedures = _resolve_draft_references(checked, can_read=may_edit_draft)
                if procedures is None:
                    return False
                if payload["confirmed_approval"] != approval_review_digest(
                    revision, workspace_revision, procedures
                ):
                    raise AgentDraftConflictError("agent approval references changed")
                return True

            saved = definitions.approve_reviewed_definition(
                draft,
                actor_user_id=owner,
                confirmed_revision=revision,
                authorize=may_edit_draft,
                references_resolve=matches_approval_review,
            )
            _audit_change(
                owner,
                "agent_draft_approval",
                "renewed" if action == "reapprove_agent" else "saved",
            )
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable")
            definitions.require_current_draft(saved, actor_user_id=owner, authorize=may_edit_draft)
            return {"status": "draft_approved", "draft": _draft_summary(saved)}
        if action == "validate_agent_draft":
            saved = definitions.validate_draft(
                draft,
                actor_user_id=owner,
                authorize=may_edit_draft,
                references_resolve=lambda checked: (
                    _resolve_draft_references(checked, can_read=may_edit_draft) is not None
                ),
            )
            _audit_change(owner, "agent_draft_validation", "saved")
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable")
            definitions.require_current_draft(saved, actor_user_id=owner, authorize=may_edit_draft)
            return {
                "status": "draft_validated",
                "draft": _draft_summary(saved),
                **_stored_automation(saved),
            }
        if action == "archive_agent_draft":
            saved = definitions.archive_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
            _audit_change(owner, "agent_draft_archive", "saved")
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable")
            definitions.require_current_definition(
                saved, actor_user_id=owner, authorize=may_edit_draft
            )
            return {"status": "draft_archived"}
    except AgentDraftConflictError:
        return {"status": "draft_conflict"}
    except AgentDraftValidationError:
        if not may_edit_draft():
            return {"status": "draft_conflict"}
        return {"status": "draft_validation_blocked"}
    return None


def _save_agent_draft_edit(
    action: str,
    owner: str,
    payload: dict[str, Any],
    definitions: AgentDefinitionStore,
    draft: AgentDefinition,
    revision: str,
    values: dict[str, Any],
    may_edit_draft: Callable[[], bool],
) -> dict[str, object]:
    try:
        validate_previous = None
        if action == "set_agent_draft_text":
            changes = {payload["field"]: payload["text"]}
            if payload["field"] == "purpose" and draft.description == draft.purpose:
                changes["description"] = payload["text"]
            audit_action = "agent_draft_text"
        elif action == "set_agent_draft_wall_limit":
            changes = {
                "resource_policy": {**draft.resource_policy, "max_wall_seconds": values["seconds"]}
            }
            audit_action = "agent_draft_wall_limit"
        elif action == "set_agent_draft_tool_limit":
            changes = {
                "resource_policy": {**draft.resource_policy, "max_tool_calls": values["tool_calls"]}
            }
            audit_action = "agent_draft_tool_limit"
        elif action == "set_agent_draft_token_limit":
            changes = {
                "resource_policy": {**draft.resource_policy, values["token_key"]: values["tokens"]}
            }
            audit_action = "agent_draft_token_limit"
        elif action == "set_agent_draft_read_retry_limit":
            changes = {
                "retry_policy": {**draft.retry_policy, "max_read_retries": values["read_retries"]}
            }
            audit_action = "agent_draft_read_retry_limit"
        elif action == "clear_agent_draft_automation":
            if not _stored_automation(draft):
                return {"status": "draft_conflict"}
            changes = {"trigger_definitions": (), "notification_policy": {}}
            audit_action = "agent_draft_automation_clear"
        elif action == "clear_agent_draft_policy":
            supported_entries = _supported_draft_policy_entries(draft, values["policy"])
            if getattr(draft, values["policy_field"]) == supported_entries:
                return {"status": "draft_conflict"}
            changes = {values["policy_field"]: supported_entries}
            audit_action = "agent_draft_policy_clear"
        elif action == "set_agent_draft_automation":
            current_setting = _draft_automation_settings(draft)[values["automation_field"]]
            if current_setting is values["selected"] or (
                current_setting is None and values["selected"]
            ):
                return {"status": "draft_validation_blocked"}
            if values["automation_field"] == "manualTrigger":
                changes = {
                    "trigger_definitions": ({"type": "manual"},) if values["selected"] else ()
                }
            else:
                changes = {
                    "notification_policy": {"channels": ["inbox"]} if values["selected"] else {}
                }
            audit_action = "agent_draft_automation_setting"
        elif action == "set_agent_draft_private_memory":
            if private_memory_setting(draft) is None:
                return {"status": "draft_validation_blocked"}
            changes = {
                "memory_policy": (
                    {"read_private_workspace": True} if values["memory_allowed"] else {}
                )
            }
            audit_action = "agent_draft_private_memory"
        elif action in ("set_agent_draft_clock", "set_agent_draft_motion"):
            from rex.tools.registry import get_default_registry

            current_setting = _capability_setting(draft, values["capability_id"])
            if current_setting is None or current_setting is values["capability_allowed"]:
                return {"status": "draft_validation_blocked"}
            bindings = tuple(
                rule
                for rule in draft.capability_bindings
                if rule.get("capability_id") != values["capability_id"]
            )
            if values["capability_allowed"]:
                bindings += ({"capability_id": values["capability_id"], "effect": "allow"},)
                proposed = replace(draft, capability_bindings=bindings)
                if (
                    inspect_capability_bindings(
                        proposed, get_default_registry().capability_registry
                    )
                    != "resolved"
                ):
                    return {"status": "draft_validation_blocked"}
            changes = {"capability_bindings": bindings}
            audit_action = action.removeprefix("set_")
        elif action == "remove_agent_draft_capability":
            _, removable, _ = _review_draft_capabilities(draft)
            if values["capability_id"] not in removable:
                return {"status": "draft_validation_blocked"}
            changes = {
                "capability_bindings": tuple(
                    rule
                    for rule in draft.capability_bindings
                    if not (
                        rule["capability_id"] == values["capability_id"]
                        and rule["effect"] == "allow"
                    )
                )
            }
            audit_action = "agent_draft_capability_removal"
        elif action == "remove_unknown_agent_draft_allowances":
            _, _, unknown = _review_draft_capabilities(draft)
            if not unknown or _reference_indexes_digest(unknown) != values["reviewed_allowances"]:
                return {"status": "draft_conflict"}
            indexes = set(unknown)
            changes = {
                "capability_bindings": tuple(
                    rule
                    for index, rule in enumerate(draft.capability_bindings)
                    if index not in indexes
                )
            }

            def review_still_matches(previous: AgentDefinition) -> bool:
                return _review_draft_capabilities(previous)[2] == unknown

            validate_previous = review_still_matches
            audit_action = "agent_draft_unknown_allowance_removal"
        elif action == "remove_obsolete_agent_draft_procedures":
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
            obsolete = obsolete_skill_reference_indexes(draft, can_read=may_edit_draft)
            if not obsolete or _reference_indexes_digest(obsolete) != values["reviewed_procedures"]:
                return {"status": "draft_conflict"}
            indexes = set(obsolete)
            changes = {
                "skill_refs": tuple(
                    ref for index, ref in enumerate(draft.skill_refs) if index not in indexes
                )
            }

            def procedure_review_still_matches(previous: AgentDefinition) -> bool:
                return (
                    obsolete_skill_reference_indexes(previous, can_read=may_edit_draft) == obsolete
                )

            validate_previous = procedure_review_still_matches
            audit_action = "agent_draft_obsolete_procedure_removal"
        elif action in PROCEDURE_EDITS:
            definitions.require_current_draft(draft, actor_user_id=owner, authorize=may_edit_draft)
            review = _draft_procedure_review(
                draft,
                values["procedure_name"],
                removing=values["removing_procedure"],
                can_read=may_edit_draft,
            )
            if review is None or review[2] != values["reviewed_procedure"]:
                return {"status": "draft_conflict"}
            procedure_ref, _, _ = review
            if values["removing_procedure"]:
                changes = {
                    "skill_refs": tuple(ref for ref in draft.skill_refs if ref != procedure_ref)
                }
                audit_action = "agent_draft_procedure_unlink"
            else:
                changes = {"skill_refs": (*draft.skill_refs, procedure_ref)}
                audit_action = "agent_draft_procedure_link"

            def procedure_link_still_matches(previous: AgentDefinition) -> bool:
                return (
                    _draft_procedure_review(
                        previous,
                        values["procedure_name"],
                        removing=values["removing_procedure"],
                        can_read=may_edit_draft,
                    )
                    == review
                )

            validate_previous = procedure_link_still_matches
        else:
            changes = {"name": payload["name"]}
            audit_action = "agent_draft_rename"
        saved = definitions.save_draft(
            replace(draft, **changes, updated_at=datetime.now(UTC)),
            actor_user_id=owner,
            expected_revision=revision,
            authorize=may_edit_draft,
            validate_previous=validate_previous,
        )
    except AgentDraftConflictError:
        return {"status": "draft_conflict"}
    except AgentDraftValidationError:
        if not may_edit_draft():
            return {"status": "draft_conflict"}
        return {"status": "draft_validation_blocked"}
    _audit_change(owner, audit_action, "saved")
    if not may_edit_draft():
        raise PermissionError("Agent draft workspace access is unavailable")
    try:
        definitions.require_current_draft(saved, actor_user_id=owner, authorize=may_edit_draft)
    except AgentDraftConflictError:
        return {"status": "draft_conflict"}
    response_values = {}
    if action == "clear_agent_draft_policy":
        response_values["supported_entries"] = supported_entries
    elif action == "remove_unknown_agent_draft_allowances":
        response_values["unknown"] = unknown
    elif action == "remove_obsolete_agent_draft_procedures":
        response_values["obsolete"] = obsolete
    return _saved_draft_response(action, payload, saved, values, response_values)


def _saved_draft_response(
    action: str,
    payload: dict[str, Any],
    saved: AgentDefinition,
    values: dict[str, Any],
    response_values: dict[str, Any],
) -> dict[str, object]:
    if action == "clear_agent_draft_automation":
        if _stored_automation(saved):
            return {"status": "draft_conflict"}
        return {"status": "draft_automation_cleared", "draft": _draft_summary(saved)}
    if action == "clear_agent_draft_policy":
        if getattr(saved, values["policy_field"]) != response_values["supported_entries"]:
            return {"status": "draft_conflict"}
        return {
            "status": "draft_policy_cleared",
            "draft": _draft_summary(saved),
            "policy": values["policy"],
        }
    if action == "set_agent_draft_automation":
        settings = _draft_automation_settings(saved)
        if settings[values["automation_field"]] is not values["selected"]:
            return {"status": "draft_conflict"}
        return {"status": "draft_automation_saved", "draft": _draft_summary(saved), **settings}
    if action == "set_agent_draft_text":
        return {
            "status": "draft_text_saved",
            "draft": _draft_summary(saved),
            "text": saved.purpose if payload["field"] == "purpose" else saved.instructions,
        }
    if action == "set_agent_draft_wall_limit":
        return {
            "status": "draft_wall_limit_saved",
            "draft": _draft_summary(saved),
            "wallSeconds": saved.resource_policy["max_wall_seconds"],
        }
    if action == "set_agent_draft_tool_limit":
        return {
            "status": "draft_tool_limit_saved",
            "draft": _draft_summary(saved),
            "toolCalls": saved.resource_policy["max_tool_calls"],
        }
    if action == "set_agent_draft_token_limit":
        return {
            "status": "draft_token_limit_saved",
            "draft": _draft_summary(saved),
            values["token_field"]: saved.resource_policy[values["token_key"]],
        }
    if action == "set_agent_draft_read_retry_limit":
        return {
            "status": "draft_read_retry_limit_saved",
            "draft": _draft_summary(saved),
            "readRetries": saved.retry_policy["max_read_retries"],
        }
    if action == "set_agent_draft_private_memory":
        return {
            "status": "draft_private_memory_saved",
            "draft": _draft_summary(saved),
            "privateMemory": private_memory_setting(saved),
        }
    if action in ("set_agent_draft_clock", "set_agent_draft_motion"):
        setting = "clock" if action == "set_agent_draft_clock" else "motion"
        return {
            "status": f"draft_{setting}_saved",
            "draft": _draft_summary(saved),
            f"{setting}Allowed": _capability_setting(saved, values["capability_id"]),
        }
    if action == "remove_agent_draft_capability":
        if any(
            rule["capability_id"] == values["capability_id"] and rule["effect"] == "allow"
            for rule in saved.capability_bindings
        ):
            return {"status": "draft_validation_blocked"}
        return {
            "status": "draft_capability_removed",
            "draft": _draft_summary(saved),
            "capabilityId": values["capability_id"],
        }
    if action == "remove_unknown_agent_draft_allowances":
        return {
            "status": "draft_unknown_allowances_removed",
            "draft": _draft_summary(saved),
            "removedCount": len(response_values["unknown"]),
        }
    if action == "remove_obsolete_agent_draft_procedures":
        return {
            "status": "draft_obsolete_procedures_removed",
            "draft": _draft_summary(saved),
            "removedCount": len(response_values["obsolete"]),
        }
    if action in PROCEDURE_EDITS:
        return {
            "status": (
                "draft_procedure_removed"
                if values["removing_procedure"]
                else "draft_procedure_added"
            ),
            "draft": _draft_summary(saved),
            "reviewDigest": values["reviewed_procedure"],
        }
    return {"status": "draft_ready", "draft": _draft_summary(saved)}


def _current_draft_grant(owner: str, workspace: str, visit_open: Callable[[], bool]) -> str:
    if not visit_open():
        raise PermissionError("Agent draft workspace access is unavailable")
    revision = read_agent_workspace_grant_revision(owner, workspace)
    if revision is None or not visit_open():
        raise PermissionError("Agent draft workspace access is unavailable")
    return revision


def _valid_draft_confirmation(action: str, payload: dict[str, Any]) -> bool:
    if action in {"activate_agent_draft", "resume_agent"}:
        digest = payload["confirmed_activation"]
    elif action in {"approve_agent_draft", "reapprove_agent"}:
        digest = payload["confirmed_approval"]
    else:
        return True
    return isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None


def _matches_draft_revision(
    action: str, draft: AgentDefinition, workspace: str, revision: str
) -> bool:
    if action in {"get_validated_agent_draft", "approve_agent_draft"}:
        expected_status = AgentLifecycle.VALIDATED
    elif action in {"get_approved_agent_draft", "activate_agent_draft"}:
        expected_status = AgentLifecycle.APPROVED
    elif action in {"get_paused_agent_draft", "resume_agent"}:
        expected_status = AgentLifecycle.PAUSED
    elif action in {"get_revoked_agent_draft", "reapprove_agent"}:
        expected_status = AgentLifecycle.REVOKED
    else:
        expected_status = AgentLifecycle.DRAFT
    return (
        draft.workspace_scope == workspace
        and draft.lifecycle_status is expected_status
        and definition_revision(draft) == revision
    )


def _manage_agent_draft(
    action: str,
    owner: str,
    payload: dict[str, Any],
    visit_open: Callable[[], bool] | None,
    definitions: AgentDefinitionStore,
    inspect_resident: Callable[[AgentDefinition, str, Callable[[], bool]], str] | None,
) -> dict[str, object]:
    workspace = validate_workspace_scope(payload["workspace"])
    if visit_open is None:
        raise PermissionError("Agent draft workspace access is unavailable")
    workspace_revision = _current_draft_grant(owner, workspace, visit_open)
    if (
        action in REVIEWED_DRAFT_WRITES
        and payload["workspace_grant_revision"] != workspace_revision
    ):
        return {"status": "draft_conflict"}

    def may_edit_draft() -> bool:
        return (
            visit_open()
            and read_agent_workspace_grant_revision(owner, workspace) == workspace_revision
            and visit_open()
        )

    def require_draft_access() -> None:
        if not may_edit_draft():
            raise PermissionError("Agent draft workspace access is unavailable")

    created = _create_or_clone_agent_draft(
        action, owner, payload, definitions, workspace, may_edit_draft, require_draft_access
    )
    if created is not None:
        return created
    revision, model_digest, values = _validate_draft_edit_fields(action, payload)
    if not _valid_draft_confirmation(action, payload):
        return {"status": "draft_conflict"}
    require_draft_access()
    draft = definitions.get(
        owner,
        payload["agent_id"],
        actor_user_id=owner,
        require_current_access=require_draft_access,
    )
    require_draft_access()
    special = _manage_draft_revision_or_restriction(
        action,
        owner,
        workspace_revision,
        payload,
        definitions,
        workspace,
        draft,
        revision,
        may_edit_draft,
        require_draft_access,
    )
    if special is not None:
        return special
    if draft is None or not _matches_draft_revision(action, draft, workspace, revision):
        return {"status": "draft_conflict"}
    details = _read_agent_draft_details(
        action,
        owner,
        workspace_revision,
        definitions,
        draft,
        revision,
        values,
        visit_open,
        inspect_resident,
        may_edit_draft,
    )
    if details is not None:
        return details
    lifecycle = _manage_agent_draft_lifecycle(
        action,
        owner,
        payload,
        workspace_revision,
        definitions,
        draft,
        revision,
        model_digest,
        visit_open,
        inspect_resident,
        may_edit_draft,
    )
    if lifecycle is not None:
        return lifecycle
    return _save_agent_draft_edit(
        action, owner, payload, definitions, draft, revision, values, may_edit_draft
    )


def manage_workspaces(
    payload: object,
    *,
    visit_open: Callable[[], bool] | None = None,
    inspect_resident: Callable[[AgentDefinition, str, Callable[[], bool]], str] | None = None,
) -> dict[str, object]:
    payload, action, owner = _validate_workspace_request(payload, visit_open)
    result = _manage_runs_and_mcp(action, owner, payload, visit_open)
    if result is not None:
        return result

    authority = UnattendedAuthority()
    result = _manage_workspace_consents(action, owner, payload, visit_open, authority)
    if result is not None:
        return result

    definitions = AgentDefinitionStore()
    if action in DRAFT_ACTIONS or action in ("create_agent_draft", "clone_agent_draft"):
        return _manage_agent_draft(
            action, owner, payload, visit_open, definitions, inspect_resident
        )
    result = _manage_agent_notes_and_monitors(
        action, owner, payload, visit_open, authority, definitions
    )
    if result is not None:
        return result
    return _workspace_snapshot(action, owner, payload, visit_open, authority, definitions)


def _permits_private_memory(definition: AgentDefinition) -> bool:
    return private_memory_setting(definition) is True


def _monitor_candidates(
    owner: str,
    definitions: list[AgentDefinition],
    granted: frozenset[str],
    authority: UnattendedAuthority,
    *,
    require_current: Callable[[], None],
    can_schedule: bool,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    eligible = [
        definition
        for definition in definitions
        if definition.lifecycle_status is AgentLifecycle.ACTIVE
        and definition.workspace_scope in granted
    ]
    if not eligible:
        return [], []
    require_current()
    try:
        scheduler = get_scheduler()
        require_current()
        jobs = scheduler.list_jobs()
        require_current()
        scheduled = {}
        for job in jobs:
            if job.agent_monitor is not None and job.agent_monitor.owner_user_id == owner:
                agent_id = job.agent_monitor.agent_id
                if agent_id in scheduled:
                    return [], []
                scheduled[agent_id] = job
    except SchedulerStorageError:
        logger.warning("Agent monitor schedules are unavailable")
        return [], []
    inbox_deadlines = None
    if any(job.enabled for job in scheduled.values()):
        require_current()
        try:
            inbox_deadlines = authority.monitor_inbox_consent_deadlines(owner, actor_user_id=owner)
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("Monitor Inbox permissions are unavailable")
    candidates: list[dict[str, object]] = []
    inbox: list[dict[str, object]] = []
    for definition in eligible:
        binding = monitor_registration_binding(definition)
        candidate = {
            "agentId": definition.agent_id,
            "name": definition.name,
            "scope": definition.workspace_scope,
        }
        current = scheduled.get(definition.agent_id)
        digest = binding.definition_digest
        if current is not None:
            daily = current.daily_monitor_schedule
            if daily is None and current.schedule != f"interval:{MONITOR_INTERVAL_SECONDS}":
                continue
            candidate["fixedSchedule"] = current.schedule
            if current.agent_monitor != binding:
                replacement = Scheduler.monitor_replacement_revision(current, binding)
                if replacement is None:
                    continue
                digest = replacement
            elif (revision := Scheduler.monitor_pause_revision(current)) is not None:
                candidate["resume"] = f"{current.job_id}:{revision}"
            else:
                inbox_revision = Scheduler.monitor_inbox_revision(current)
                if inbox_revision is not None and inbox_deadlines is not None:
                    expiry = inbox_deadlines.get(inbox_revision)
                    if expiry is None and not supports_agent_execution_policy(definition):
                        continue
                    inbox.append(
                        {
                            **candidate,
                            "jobId": current.job_id,
                            "digest": inbox_revision,
                            "expiresAt": expiry.isoformat() if expiry else None,
                        }
                    )
                continue
        if can_schedule and supports_agent_execution_policy(definition):
            candidates.append(
                {
                    **candidate,
                    "digest": digest,
                    "intervalSeconds": MONITOR_INTERVAL_SECONDS,
                }
            )
    return candidates, inbox


def main() -> int:
    try:
        visit_open: Callable[[], bool] | None = None
        visit_modes = {
            "--list-settings-workspaces": "list_settings_workspaces",
            "--set-settings-workspace-access": "set_settings_workspace_access",
            "--register-monitor": "register_monitor",
            "--resume-monitor": "resume_monitor",
            "--set-monitor-inbox-consent": "set_monitor_inbox_consent",
            "--get-scheduled-monitoring": "get_scheduled_monitoring",
            "--set-scheduled-monitoring": "set_scheduled_monitoring",
            "--get-agent-note": "get_agent_note",
            "--set-agent-note": "set_agent_note",
            "--list-agent-runs": "list_agent_runs",
            "--list-mcp-drafts": "list_mcp_drafts",
            "--get-calendar-consent": "get_calendar_consent",
            "--review-calendar-consent": "review_calendar_consent",
            "--set-calendar-consent": "set_calendar_consent",
            "--get-calendar-agent-consent": "get_calendar_agent_consent",
            "--review-calendar-agent": "review_calendar_agent",
            "--save-calendar-agent-consent": "save_calendar_agent_consent",
            "--clear-calendar-agent-consent": "clear_calendar_agent_consent",
            "--get-inbox-agent-consent": "get_inbox_agent_consent",
            "--review-inbox-agent": "review_inbox_agent",
            "--save-inbox-agent-consent": "save_inbox_agent_consent",
            "--clear-inbox-agent-consent": "clear_inbox_agent_consent",
            "--get-home-light-agent-consent": "get_home_light_agent_consent",
            "--review-home-light-agent": "review_home_light_agent",
            "--save-home-light-agent-consent": "save_home_light_agent_consent",
            "--clear-home-light-agent-consent": "clear_home_light_agent_consent",
            "--list-timer-agent-candidates": "list_timer_agent_candidates",
            "--get-timer-agent-consent": "get_timer_agent_consent",
            "--review-timer-agent": "review_timer_agent",
            "--save-timer-agent-consent": "save_timer_agent_consent",
            "--clear-timer-agent-consent": "clear_timer_agent_consent",
            **FILE_AGENT_REVIEW_MODES,
            **FILE_AGENT_CONTROL_MODES,
            **WEBHOOK_AGENT_MODES,
            "--get-repository-agent-consent": "get_repository_agent_consent",
            "--review-repository-agent": "review_repository_agent",
            "--save-repository-agent-consent": "save_repository_agent_consent",
            "--clear-repository-agent-consent": "clear_repository_agent_consent",
            "--create-first-workspace": "create_first_workspace",
            "--review-mcp": "review_mcp_catalog",
            "--replace-mcp-endpoint": "replace_mcp_endpoint",
            "--create-mcp-draft": "create_mcp_draft",
            "--create-agent-draft": "create_agent_draft",
            "--clone-agent-draft": "clone_agent_draft",
            "--rename-agent": "rename_agent_draft",
            "--get-agent-draft-text": "get_agent_draft_text",
            "--set-agent-draft-text": "set_agent_draft_text",
            "--set-agent-draft-wall-limit": "set_agent_draft_wall_limit",
            "--set-agent-draft-tool-limit": "set_agent_draft_tool_limit",
            "--set-agent-draft-token-limit": "set_agent_draft_token_limit",
            "--set-agent-draft-read-retry-limit": "set_agent_draft_read_retry_limit",
            "--set-agent-draft-private-memory": "set_agent_draft_private_memory",
            "--set-agent-draft-clock": "set_agent_draft_clock",
            "--set-agent-draft-motion": "set_agent_draft_motion",
            "--remove-agent-draft-capability": "remove_agent_draft_capability",
            "--remove-unknown-agent-draft-allowances": "remove_unknown_agent_draft_allowances",
            "--remove-obsolete-agent-draft-procedures": "remove_obsolete_agent_draft_procedures",
            "--get-agent-draft-procedure": "get_agent_draft_procedure",
            "--get-agent-draft-procedure-removal": "get_agent_draft_procedure_removal",
            "--add-agent-draft-procedure": "add_agent_draft_procedure",
            "--remove-agent-draft-procedure": "remove_agent_draft_procedure",
            "--archive-agent": "archive_agent_draft",
            "--get-agent-draft-model": "get_agent_draft_model",
            "--set-agent-draft-model": "set_agent_draft_model",
            "--inspect-agent-draft-references": "inspect_agent_draft_references",
            "--clear-agent-draft-policy": "clear_agent_draft_policy",
            "--review-agent-draft-automation": "review_agent_draft_automation",
            "--clear-agent-draft-automation": "clear_agent_draft_automation",
            "--set-agent-draft-automation": "set_agent_draft_automation",
            "--validate-agent": "validate_agent_draft",
            "--get-validated-agent-draft": "get_validated_agent_draft",
            "--approve-agent": "approve_agent_draft",
            "--get-revoked-agent-draft": "get_revoked_agent_draft",
            "--reapprove-agent": "reapprove_agent",
            "--get-agent-revision": "get_agent_revision",
            "--get-approved-agent-draft": "get_approved_agent_draft",
            "--get-paused-agent-draft": "get_paused_agent_draft",
            "--activate-agent": "activate_agent_draft",
            "--resume-agent": "resume_agent",
            "--restrict-agent": "restrict_agent",
        }
        args = sys.argv[1:]
        visit_action = visit_modes.get(args[0]) if len(args) == 1 else None
        if visit_action is not None:
            raw = sys.stdin.buffer.readline(4097)
            if not raw.endswith(b"\n"):
                raise ValueError("Invalid desktop visit request")
            closed = Event()

            def watch_visit() -> None:
                try:
                    os.read(sys.stdin.fileno(), 1)
                except OSError:
                    pass
                finally:
                    closed.set()

            def still_open() -> bool:
                return not closed.is_set()

            Thread(target=watch_visit, daemon=True).start()
            visit_open = still_open
        else:
            raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            raise ValueError("Invalid workspace request")
        payload = json.loads(raw)
        if isinstance(payload, dict) and payload.get("action") == "set":
            raise ValueError("Workspace changes require a live desktop visit")
        if visit_action is not None and (
            not isinstance(payload, dict) or payload.get("action") != visit_action
        ):
            raise ValueError("Invalid desktop visit request")
        result = manage_workspaces(
            payload, visit_open=visit_open, inspect_resident=_inspect_resident_model
        )
        if visit_action in (
            "list_settings_workspaces",
            "set_settings_workspace_access",
            "register_monitor",
            "resume_monitor",
            "set_monitor_inbox_consent",
            "get_scheduled_monitoring",
            "set_scheduled_monitoring",
            "get_calendar_consent",
            "review_calendar_consent",
            "get_calendar_agent_consent",
            *INBOX_AGENT_CONSENT_ACTIONS,
            *HOME_LIGHT_AGENT_CONSENT_ACTIONS,
            *TIMER_AGENT_CONSENT_ACTIONS,
            *FILE_AGENT_REVIEW_MODES.values(),
            *FILE_AGENT_CONTROL_MODES.values(),
            *WEBHOOK_AGENT_MODES.values(),
            *REPOSITORY_AGENT_CONSENT_ACTIONS,
            "review_agent_draft_automation",
            "clear_agent_draft_automation",
            "set_agent_draft_automation",
            "get_validated_agent_draft",
            "get_revoked_agent_draft",
            "get_agent_revision",
            "get_approved_agent_draft",
            "get_paused_agent_draft",
            "review_mcp_catalog",
            "list_agent_runs",
        ) and (visit_open is None or not visit_open()):
            raise PermissionError("Workspace visit is no longer current")
    except (
        AgentStoreCorruptRecordError,
        KeyError,
        McpError,
        OSError,
        sqlite3.Error,
        TypeError,
        ValueError,
        VaultCorruptedError,
        VaultUnavailableError,
    ):
        print('{"status":"unavailable"}')
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
