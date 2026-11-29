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
from datetime import UTC, datetime
from threading import Event, Thread
from unicodedata import category
from uuid import UUID, uuid4

from rex.agents.definition import (
    DEFAULT_AGENT_WALL_SECONDS,
    MAX_AGENT_WALL_SECONDS,
    AgentDefinition,
    validate_workspace_scope,
)
from rex.agents.lifecycle import AgentLifecycle
from rex.agents.policy import (
    DEFAULT_AGENT_INPUT_TOKENS,
    DEFAULT_AGENT_OUTPUT_TOKENS,
    DEFAULT_AGENT_READ_RETRIES,
    DEFAULT_AGENT_TOOL_CALLS,
    MAX_AGENT_INPUT_TOKENS,
    MAX_AGENT_OUTPUT_TOKENS,
    MAX_AGENT_READ_RETRIES,
    MAX_AGENT_TOOL_CALLS,
    agent_references_resolve,
    allows_agent_route,
    configured_agent_route,
    inspect_capability_bindings,
    inspect_model_policy,
    inspect_skill_references,
    resolve_agent_limits,
)
from rex.agents.run import AgentRunStore
from rex.agents.store import (
    AgentDefinitionStore,
    AgentDraftConflictError,
    AgentDraftValidationError,
    AgentStoreCorruptRecordError,
    definition_revision,
)
from rex.audit import AuditLogger, LogEntry
from rex.background.desktop_agent import activate_resident_agent_draft, inspect_resident_agent_model
from rex.background.paths import BackgroundPaths
from rex.calendar_accounts import CalendarAccountResolver
from rex.identity import validate_user_id
from rex.mcp.definition import McpServerDefinition
from rex.mcp.loopback import review_saved_loopback_catalog
from rex.mcp.stdio import McpError
from rex.mcp.store import McpDraftConflictError, McpDraftLimitError, McpServerDefinitionStore
from rex.memory import AgentNoteReadbackDenied, LongTermMemory
from rex.permissions import (
    create_first_agent_workspace_grant,
    read_agent_workspace_grants,
    set_agent_workspace_grant,
)
from rex.proactivity.calendar_monitor import calendar_consent_binding, calendar_consent_source
from rex.proactivity.scheduled_monitor import monitor_registration_binding, register_owner_monitor
from rex.proactivity.unattended import (
    ScheduledMonitoringStatus,
    UnattendedAuthority,
    UnattendedKind,
)
from rex.runtime_paths import runtime_root, user_data_dir
from rex.scheduler import Scheduler, SchedulerStorageError, get_scheduler

logger = logging.getLogger(__name__)
MONITOR_INTERVAL_SECONDS = 3600
TOKEN_LIMIT_FIELDS = {
    "inputTokens": ("max_input_tokens", DEFAULT_AGENT_INPUT_TOKENS, MAX_AGENT_INPUT_TOKENS),
    "outputTokens": ("max_tokens", DEFAULT_AGENT_OUTPUT_TOKENS, MAX_AGENT_OUTPUT_TOKENS),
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
    "remove_agent_draft_capability",
    "archive_agent_draft",
    "get_agent_draft_model",
    "set_agent_draft_model",
    "inspect_agent_draft_references",
    "validate_agent_draft",
    "get_validated_agent_draft",
    "approve_agent_draft",
    "reapprove_agent",
    "get_approved_agent_draft",
    "activate_agent_draft",
    "resume_agent",
    "restrict_agent",
)
VISIT_ACTIONS = {
    "get_agent_note",
    "set_agent_note",
    "list_agent_runs",
    "list_mcp_drafts",
    "set_calendar_consent",
    "create_first_workspace",
    "review_mcp_catalog",
    "replace_mcp_endpoint",
    "create_mcp_draft",
    "create_agent_draft",
    "rename_agent_draft",
    "get_agent_draft_text",
    "set_agent_draft_text",
    "set_agent_draft_wall_limit",
    "set_agent_draft_tool_limit",
    "set_agent_draft_token_limit",
    "set_agent_draft_read_retry_limit",
    "set_agent_draft_private_memory",
    "set_agent_draft_clock",
    "remove_agent_draft_capability",
    "archive_agent_draft",
    "get_agent_draft_model",
    "set_agent_draft_model",
    "inspect_agent_draft_references",
    "validate_agent_draft",
    "approve_agent_draft",
    "reapprove_agent",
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


def _http_draft_revision(draft: McpServerDefinition) -> str:
    return hashlib.sha256(
        json.dumps(
            [draft.endpoint, draft.request_timeout_seconds, draft.max_message_bytes]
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


def _clock_setting(draft: AgentDefinition) -> bool | None:
    rules = tuple(
        rule for rule in draft.capability_bindings if rule.get("capability_id") == "time_now"
    )
    if not rules:
        return False
    if rules == ({"capability_id": "time_now", "effect": "allow"},):
        return True
    return None


def _review_draft_capabilities(draft: AgentDefinition) -> tuple[str, list[str]]:
    from rex.tools.registry import get_default_registry

    registry = get_default_registry().capability_registry
    status = inspect_capability_bindings(draft, registry)
    if status != "resolved" or not _valid_draft_name(draft.name):
        return status, []
    return (
        status,
        sorted(
            {
                rule["capability_id"]
                for rule in draft.capability_bindings
                if rule["effect"] == "allow"
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", rule["capability_id"])
            }
        )[:32],
    )


def _inspect_configured_model(draft: AgentDefinition) -> str:
    route = configured_agent_route()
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


def _draft_references_resolve(draft: AgentDefinition) -> bool:
    from rex.tools.registry import get_default_registry

    return agent_references_resolve(
        draft, get_default_registry().capability_registry
    ) and allows_agent_route(draft, configured_agent_route())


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
    draft: AgentDefinition, revision: str, visit_open: Callable[[], bool]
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
                confirmed_revision=revision,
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


def manage_workspaces(
    payload: object,
    *,
    visit_open: Callable[[], bool] | None = None,
    inspect_resident: Callable[[AgentDefinition, str, Callable[[], bool]], str] | None = None,
) -> dict[str, object]:
    if not isinstance(payload, dict) or payload.get("data_scope") != "private":
        raise ValueError("Invalid desktop visit")
    session = payload.get("session_id")
    if not isinstance(session, str) or str(UUID(session)) != session:
        raise ValueError("Invalid desktop visit")
    action = payload.get("action")
    fields = {"user", "session_id", "data_scope", "action"}
    if action == "set":
        fields.update({"workspace", "allowed"})
    if action == "create_first_workspace":
        fields.add("workspace")
    if action == "set_scheduled_monitoring":
        fields.add("allowed")
    if action == "set_calendar_consent":
        fields.update({"allowed", "kind", "confirmed_binding"})
    if action in ("register_monitor", "resume_monitor"):
        fields.update({"agent_id", "confirmed_digest", "interval_seconds"})
    if action == "resume_monitor":
        fields.add("confirmed_schedule")
    if action == "list_mcp_drafts":
        fields.add("workspace")
    if action in ("review_mcp_catalog", "replace_mcp_endpoint"):
        fields.update({"workspace", "server_id", "draft_revision"})
    if action == "create_mcp_draft":
        fields.update({"workspace", "server_id"})
    if action in ("replace_mcp_endpoint", "create_mcp_draft"):
        fields.add("endpoint")
    if action in ("get_agent_note", "set_agent_note", "list_agent_runs"):
        fields.update({"agent_id", "workspace"})
    if action == "set_agent_note":
        fields.update({"note", "expected_revision"})
    if action in DRAFT_ACTIONS:
        fields.update({"agent_id", "workspace", "expected_revision"})
    if action == "rename_agent_draft":
        fields.add("name")
    if action == "set_agent_draft_text":
        fields.update({"field", "text"})
    if action == "set_agent_draft_wall_limit":
        fields.add("seconds")
    if action == "set_agent_draft_tool_limit":
        fields.add("tool_calls")
    if action == "set_agent_draft_token_limit":
        fields.update({"field", "tokens"})
    if action == "set_agent_draft_read_retry_limit":
        fields.add("read_retries")
    if action in ("set_agent_draft_private_memory", "set_agent_draft_clock"):
        fields.add("allowed")
    if action == "remove_agent_draft_capability":
        fields.add("capability_id")
    if action == "set_agent_draft_model":
        fields.add("confirmed_model")
    if action == "create_agent_draft":
        fields.update({"agent_id", "workspace", "name", "purpose", "instructions"})
    if action == "restrict_agent":
        fields.add("restriction")
    if (
        action
        not in (
            "list",
            "set",
            "create_first_workspace",
            "register_monitor",
            "resume_monitor",
            "get_scheduled_monitoring",
            "set_scheduled_monitoring",
            "get_calendar_consent",
            "set_calendar_consent",
            "get_agent_note",
            "set_agent_note",
            "list_agent_runs",
            "create_agent_draft",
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
    if action == "list_agent_runs":
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = payload["agent_id"]
        assert visit_open is not None
        definitions = AgentDefinitionStore()

        def require_live_workspace() -> None:
            if (
                not visit_open()
                or workspace not in read_agent_workspace_grants(owner)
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
        return {
            "status": "agent_runs_ready",
            "runs": [
                {
                    "runId": run.run_id,
                    "status": run.status.value,
                    "durationMs": run.duration_ms,
                    "agentVersion": run.agent_version,
                    "linkedActionCount": linked_action_count,
                    "actionOutcomes": (
                        list(action_outcomes) if action_outcomes is not None else None
                    ),
                }
                for run, linked_action_count, action_outcomes in runs
            ],
        }
    if action == "list_mcp_drafts":
        workspace = validate_workspace_scope(payload["workspace"])
        assert visit_open is not None

        def require_mcp_workspace() -> None:
            if (
                not visit_open()
                or workspace not in read_agent_workspace_grants(owner)
                or not visit_open()
            ):
                raise PermissionError("MCP draft workspace access is unavailable")

        require_mcp_workspace()
        drafts = McpServerDefinitionStore().list(
            owner, actor_user_id=owner, workspace_scope=workspace, is_current_visit=visit_open
        )
        require_mcp_workspace()
        return {
            "status": "mcp_drafts_ready",
            "drafts": [
                {
                    "serverId": draft.server_id,
                    "transport": "http" if draft.endpoint else "stdio",
                    **({"revision": _http_draft_revision(draft)} if draft.endpoint else {}),
                }
                for draft in drafts
            ],
        }
    if action in ("review_mcp_catalog", "replace_mcp_endpoint", "create_mcp_draft"):
        workspace = validate_workspace_scope(payload["workspace"])
        creating = action == "create_mcp_draft"
        reviewed = payload.get("draft_revision")
        if not creating and (
            not isinstance(reviewed, str) or re.fullmatch(r"[0-9a-f]{64}", reviewed) is None
        ):
            raise ValueError("Invalid catalog draft revision")
        assert visit_open is not None

        def current() -> bool:
            return visit_open() and workspace in read_agent_workspace_grants(owner) and visit_open()

        store = McpServerDefinitionStore()
        if action in ("replace_mcp_endpoint", "create_mcp_draft"):
            endpoint = payload["endpoint"]
            server = payload["server_id"]
            if not isinstance(endpoint, str) or not isinstance(server, str):
                raise ValueError("Invalid MCP draft fields")
            if not current():
                raise PermissionError("MCP draft workspace access is unavailable")
            previous = None
            if creating:
                updated = McpServerDefinition(
                    server, owner, workspace_scope=workspace, endpoint=endpoint
                )
            else:
                previous = store.get(owner, server, actor_user_id=owner, workspace_scope=workspace)
                if not current():
                    raise PermissionError("MCP draft workspace access is unavailable")
                if (
                    previous is None
                    or previous.endpoint is None
                    or _http_draft_revision(previous) != reviewed
                ):
                    return {"status": "mcp_draft_conflict"}
                updated = replace(previous, endpoint=endpoint)
            try:
                store.save(
                    updated,
                    actor_user_id=owner,
                    workspace_scope=workspace,
                    expected=previous,
                    may_write=current,
                    create_only=creating,
                )
            except (McpDraftConflictError, McpDraftLimitError) as error:
                if not current():
                    raise PermissionError("MCP draft workspace access is unavailable") from None
                status = (
                    "mcp_draft_limit"
                    if isinstance(error, McpDraftLimitError)
                    else "mcp_draft_conflict"
                )
                return {"status": status}
            _audit_change(owner, "mcp_draft_created" if creating else "mcp_draft_endpoint", "saved")
            if not current():
                raise PermissionError("MCP draft workspace access is unavailable")
            return {"status": "mcp_draft_saved"}

        snapshot = review_saved_loopback_catalog(
            store,
            actor_user_id=owner,
            workspace_scope=workspace,
            server_id=payload["server_id"],
            is_current_visit=current,
            matches_reviewed_draft=lambda draft: (
                draft.endpoint is not None and _http_draft_revision(draft) == reviewed
            ),
            max_seconds=8.0,
        )
        if snapshot is None or not visit_open():
            raise PermissionError("MCP catalog review is unavailable")
        return {
            "status": "mcp_catalog_ready",
            "tools": [tool.name for tool in snapshot.tools],
            "rejected": snapshot.rejected,
        }

    authority = UnattendedAuthority()
    if action in ("get_calendar_consent", "set_calendar_consent"):
        definition = CalendarAccountResolver.load().resolve_account(owner)
        binding = calendar_consent_binding(owner, definition)
        if action == "set_calendar_consent":
            assert visit_open is not None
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
        if action == "get_calendar_consent" and binding is not None and definition is not None:
            source_kind, source = calendar_consent_source(definition.ics_source)
            response.update({"binding": binding, "sourceKind": source_kind, "source": source})
        return response

    if action == "get_scheduled_monitoring":
        return {
            "status": "monitoring_ready",
            "monitoring": _monitoring_projection(
                authority.scheduled_monitoring_status(owner, actor_user_id=owner)
            ),
        }
    if action == "set_scheduled_monitoring":
        allowed = payload["allowed"]
        monitoring_status = authority.set_scheduled_monitoring(
            owner_user_id=owner, actor_user_id=owner, allowed=allowed
        )
        if (monitoring_status.expires_at is not None) is not allowed:
            raise OSError("Could not confirm the scheduled monitoring permission")
        _audit_change(owner, "scheduled_monitoring_consent", "allowed" if allowed else "revoked")
        return {
            "status": "monitoring_ready",
            "monitoring": _monitoring_projection(monitoring_status),
        }

    definitions = AgentDefinitionStore()
    if action in DRAFT_ACTIONS or action == "create_agent_draft":
        workspace = validate_workspace_scope(payload["workspace"])

        def may_edit_draft() -> bool:
            return (
                (visit_open is None or visit_open())
                and workspace in read_agent_workspace_grants(owner)
                and (visit_open is None or visit_open())
            )

        def require_draft_access() -> None:
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable")

        if action == "create_agent_draft":
            agent_id = payload["agent_id"]
            name, purpose, instructions = (
                payload[key] for key in ("name", "purpose", "instructions")
            )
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
                definitions.require_current_draft(
                    saved, actor_user_id=owner, authorize=may_edit_draft
                )
            except AgentDraftConflictError:
                return {"status": "draft_conflict"}
            return {"status": "draft_ready", "draft": _draft_summary(saved)}

        revision = payload["expected_revision"]
        model_digest = payload.get("confirmed_model")
        if action == "set_agent_draft_text":
            field, draft_text = payload["field"], payload["text"]
            if field not in ("purpose", "instructions") or not _valid_draft_text(
                draft_text, 160 if field == "purpose" else 600
            ):
                raise ValueError("Invalid agent draft text")
        if action == "set_agent_draft_wall_limit":
            seconds = payload["seconds"]
            if type(seconds) is not int or not 1 <= seconds <= MAX_AGENT_WALL_SECONDS:
                raise ValueError("Invalid agent draft time limit")
        if action == "set_agent_draft_tool_limit":
            tool_calls = payload["tool_calls"]
            if type(tool_calls) is not int or not 0 <= tool_calls <= MAX_AGENT_TOOL_CALLS:
                raise ValueError("Invalid agent draft tool call limit")
        if action == "set_agent_draft_token_limit":
            token_field, tokens = payload["field"], payload["tokens"]
            if not isinstance(token_field, str) or token_field not in TOKEN_LIMIT_FIELDS:
                raise ValueError("Invalid agent draft token limit field")
            token_key, _, token_maximum = TOKEN_LIMIT_FIELDS[token_field]
            if type(tokens) is not int or not 0 <= tokens <= token_maximum:
                raise ValueError("Invalid agent draft token limit")
        if action == "set_agent_draft_read_retry_limit":
            read_retries = payload["read_retries"]
            if type(read_retries) is not int or not 0 <= read_retries <= MAX_AGENT_READ_RETRIES:
                raise ValueError("Invalid agent draft read retry limit")
        if action == "set_agent_draft_private_memory":
            memory_allowed = payload["allowed"]
            if type(memory_allowed) is not bool:
                raise ValueError("Invalid private agent memory setting")
        if action == "set_agent_draft_clock":
            clock_allowed = payload["allowed"]
            if type(clock_allowed) is not bool:
                raise ValueError("Invalid agent clock setting")
        if action == "remove_agent_draft_capability":
            capability_id = payload["capability_id"]
            if not isinstance(capability_id, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", capability_id
            ):
                raise ValueError("Invalid draft capability")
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
        require_draft_access()
        draft = definitions.get(
            owner,
            payload["agent_id"],
            actor_user_id=owner,
            require_current_access=require_draft_access,
        )
        require_draft_access()
        if action == "restrict_agent":
            restriction = payload["restriction"]
            if restriction not in ("pause", "revoke"):
                raise ValueError("Invalid agent restriction")
            if draft is None or draft.workspace_scope != workspace:
                return {"status": "draft_conflict"}
            target = AgentLifecycle.PAUSED if restriction == "pause" else AgentLifecycle.REVOKED
            try:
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
        if action in {"get_validated_agent_draft", "approve_agent_draft"}:
            expected_status = AgentLifecycle.VALIDATED
        elif action in {"get_approved_agent_draft", "activate_agent_draft"}:
            expected_status = AgentLifecycle.APPROVED
        elif action == "resume_agent":
            expected_status = AgentLifecycle.PAUSED
        elif action == "reapprove_agent":
            expected_status = AgentLifecycle.REVOKED
        else:
            expected_status = AgentLifecycle.DRAFT
        if (
            draft is None
            or draft.workspace_scope != workspace
            or draft.lifecycle_status is not expected_status
            or definition_revision(draft) != revision
        ):
            return {"status": "draft_conflict"}
        if action == "get_agent_draft_text":
            if not may_edit_draft():
                raise PermissionError("Agent draft workspace access is unavailable")
            wall_seconds = draft.resource_policy.get("max_wall_seconds", DEFAULT_AGENT_WALL_SECONDS)
            tool_limit = draft.resource_policy.get("max_tool_calls", DEFAULT_AGENT_TOOL_CALLS)
            retry_limit = draft.retry_policy.get("max_read_retries", DEFAULT_AGENT_READ_RETRIES)
            preview: dict[str, object] = {
                "status": "draft_text_ready",
                "draft": _draft_summary(draft),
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
                "privateMemory": _private_memory_setting(draft),
                "clockAllowed": _clock_setting(draft),
            }
            for field, (key, default, maximum) in TOKEN_LIMIT_FIELDS.items():
                limit = draft.resource_policy.get(key, default)
                preview[field] = limit if type(limit) is int and 0 <= limit <= maximum else None
            try:
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
            except AgentDraftConflictError:
                return {"status": "draft_conflict"}
            return preview
        if action == "inspect_agent_draft_references":
            assert visit_open is not None
            references, removable = _review_draft_capabilities(draft)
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
                skills = inspect_skill_references(draft)
                model = inspect_model_policy(draft)
                try:
                    resolve_agent_limits(draft)
                except ValueError:
                    runtime_policy = "blocked"
                else:
                    runtime_policy = "supported"
                if draft.skill_refs and model == "local_policy":
                    definitions.require_current_draft(
                        draft, actor_user_id=owner, authorize=may_edit_draft
                    )
                configured = (
                    _inspect_configured_model(draft)
                    if model == "local_policy"
                    else "not_applicable"
                )
                resident = "not_applicable"
                if configured == "matches_configuration":
                    if not may_edit_draft():
                        return {"status": "draft_conflict"}
                    resident = (
                        inspect_resident(draft, revision, visit_open)
                        if inspect_resident
                        else "unavailable"
                    )
                    if resident == "draft_conflict":
                        return {"status": "draft_conflict"}
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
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
                **(
                    {"draft": _draft_summary(draft), "removableCapabilities": removable}
                    if removable
                    else {}
                ),
            }
        try:
            if action in {"get_agent_draft_model", "set_agent_draft_model"}:
                if not may_edit_draft():
                    raise PermissionError("Agent draft workspace access is unavailable")
                choice = _draft_model_choice(revision)
                if action == "get_agent_draft_model":
                    definitions.require_current_draft(
                        draft, actor_user_id=owner, authorize=may_edit_draft
                    )
                    if choice is None:
                        return {"status": "draft_model_unavailable"}
                    if not _valid_draft_name(draft.name):
                        return {"status": "draft_conflict"}
                    return {"status": "draft_model_ready", "draft": _draft_summary(draft), **choice}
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
                definitions.require_current_draft(
                    saved, actor_user_id=owner, authorize=may_save_model
                )
                return {"status": "draft_model_saved", "draft": _draft_summary(saved)}
            if action in {"get_validated_agent_draft", "get_approved_agent_draft"}:
                if not _valid_draft_name(draft.name):
                    return {"status": "draft_conflict"}
                definitions.require_current_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                status = (
                    "draft_approval_ready"
                    if action == "get_validated_agent_draft"
                    else "draft_activation_ready"
                )
                return {"status": status, "draft": _draft_summary(draft)}
            if action in {"activate_agent_draft", "resume_agent"}:
                assert visit_open is not None
                status = _activate_resident(draft, revision, visit_open)
                if not may_edit_draft():
                    raise PermissionError("Agent draft workspace access is unavailable")
                return {"status": status}
            if action in {"approve_agent_draft", "reapprove_agent"}:
                saved = definitions.approve_reviewed_definition(
                    draft,
                    actor_user_id=owner,
                    confirmed_revision=revision,
                    authorize=may_edit_draft,
                    references_resolve=_draft_references_resolve,
                )
                _audit_change(
                    owner,
                    "agent_draft_approval",
                    "renewed" if action == "reapprove_agent" else "saved",
                )
                if not may_edit_draft():
                    raise PermissionError("Agent draft workspace access is unavailable")
                definitions.require_current_draft(
                    saved, actor_user_id=owner, authorize=may_edit_draft
                )
                return {"status": "draft_approved", "draft": _draft_summary(saved)}
            if action == "validate_agent_draft":
                saved = definitions.validate_draft(
                    draft,
                    actor_user_id=owner,
                    authorize=may_edit_draft,
                    references_resolve=_draft_references_resolve,
                )
                _audit_change(owner, "agent_draft_validation", "saved")
                if not may_edit_draft():
                    raise PermissionError("Agent draft workspace access is unavailable")
                definitions.require_current_draft(
                    saved, actor_user_id=owner, authorize=may_edit_draft
                )
                return {"status": "draft_validated", "draft": _draft_summary(saved)}
            if action == "archive_agent_draft":
                saved = definitions.archive_draft(
                    draft, actor_user_id=owner, authorize=may_edit_draft
                )
                _audit_change(owner, "agent_draft_archive", "saved")
                if not may_edit_draft():
                    raise PermissionError("Agent draft workspace access is unavailable")
                definitions.require_current_definition(
                    saved, actor_user_id=owner, authorize=may_edit_draft
                )
                return {"status": "draft_archived"}
            if action == "set_agent_draft_text":
                changes = {payload["field"]: payload["text"]}
                if payload["field"] == "purpose" and draft.description == draft.purpose:
                    changes["description"] = payload["text"]
                audit_action = "agent_draft_text"
            elif action == "set_agent_draft_wall_limit":
                changes = {
                    "resource_policy": {**draft.resource_policy, "max_wall_seconds": seconds}
                }
                audit_action = "agent_draft_wall_limit"
            elif action == "set_agent_draft_tool_limit":
                changes = {
                    "resource_policy": {**draft.resource_policy, "max_tool_calls": tool_calls}
                }
                audit_action = "agent_draft_tool_limit"
            elif action == "set_agent_draft_token_limit":
                changes = {"resource_policy": {**draft.resource_policy, token_key: tokens}}
                audit_action = "agent_draft_token_limit"
            elif action == "set_agent_draft_read_retry_limit":
                changes = {"retry_policy": {**draft.retry_policy, "max_read_retries": read_retries}}
                audit_action = "agent_draft_read_retry_limit"
            elif action == "set_agent_draft_private_memory":
                if _private_memory_setting(draft) is None:
                    return {"status": "draft_validation_blocked"}
                changes = {
                    "memory_policy": {"read_private_workspace": True} if memory_allowed else {}
                }
                audit_action = "agent_draft_private_memory"
            elif action == "set_agent_draft_clock":
                from rex.tools.registry import get_default_registry

                clock_setting = _clock_setting(draft)
                if clock_setting is None or clock_setting is clock_allowed:
                    return {"status": "draft_validation_blocked"}
                bindings = tuple(
                    rule
                    for rule in draft.capability_bindings
                    if rule.get("capability_id") != "time_now"
                )
                if clock_allowed:
                    bindings += ({"capability_id": "time_now", "effect": "allow"},)
                    proposed = replace(draft, capability_bindings=bindings)
                    if (
                        inspect_capability_bindings(
                            proposed, get_default_registry().capability_registry
                        )
                        != "resolved"
                    ):
                        return {"status": "draft_validation_blocked"}
                changes = {"capability_bindings": bindings}
                audit_action = "agent_draft_clock"
            elif action == "remove_agent_draft_capability":
                _, removable = _review_draft_capabilities(draft)
                if capability_id not in removable:
                    return {"status": "draft_validation_blocked"}
                changes = {
                    "capability_bindings": tuple(
                        rule
                        for rule in draft.capability_bindings
                        if not (
                            rule["capability_id"] == capability_id and rule["effect"] == "allow"
                        )
                    )
                }
                audit_action = "agent_draft_capability_removal"
            else:
                changes = {"name": payload["name"]}
                audit_action = "agent_draft_rename"
            saved = definitions.save_draft(
                replace(draft, **changes, updated_at=datetime.now(UTC)),
                actor_user_id=owner,
                expected_revision=revision,
                authorize=may_edit_draft,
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
                token_field: saved.resource_policy[token_key],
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
                "privateMemory": _private_memory_setting(saved),
            }
        if action == "set_agent_draft_clock":
            return {
                "status": "draft_clock_saved",
                "draft": _draft_summary(saved),
                "clockAllowed": _clock_setting(saved),
            }
        if action == "remove_agent_draft_capability":
            if any(
                rule["capability_id"] == capability_id and rule["effect"] == "allow"
                for rule in saved.capability_bindings
            ):
                return {"status": "draft_validation_blocked"}
            return {
                "status": "draft_capability_removed",
                "draft": _draft_summary(saved),
                "capabilityId": capability_id,
            }
        return {"status": "draft_ready", "draft": _draft_summary(saved)}
    if action in ("get_agent_note", "set_agent_note"):
        workspace = validate_workspace_scope(payload["workspace"])
        agent_id = payload["agent_id"]
        assert visit_open is not None

        def live_note_workspace() -> bool:
            return visit_open() and workspace in read_agent_workspace_grants(owner) and visit_open()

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

        if not can_manage_note():
            raise PermissionError("private agent memory is unavailable")
        saved_revision = None
        if action == "set_agent_note":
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
            except AgentNoteReadbackDenied:
                _audit_change(owner, "agent_private_note", "attempted_unverified")
                raise
            if not can_manage_note():
                _audit_change(owner, "agent_private_note", "attempted_unverified")
                raise PermissionError("private agent memory is unavailable")
            _audit_change(owner, "agent_private_note", "saved" if payload["note"] else "cleared")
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
        if action == "set_agent_note" and (revision != saved_revision or note != payload["note"]):
            raise OSError("could not confirm the saved agent note")
        return {"status": "note_ready", "note": note, "revision": revision}
    if action in ("register_monitor", "resume_monitor"):
        digest = payload["confirmed_digest"]
        interval = payload["interval_seconds"]
        if (
            not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or type(interval) is not int
            or interval != MONITOR_INTERVAL_SECONDS
        ):
            raise ValueError("Invalid monitor confirmation")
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
        )
        expected_schedule = registered.schedule
        expected_next_run = registered.next_run
        saved_job = scheduler.get_job(registered.job_id)
        if (
            saved_job is None
            or not saved_job.enabled
            or saved_job.agent_monitor != registered.agent_monitor
            or saved_job.schedule != expected_schedule
            or saved_job.next_run != expected_next_run
        ):
            raise OSError("Could not confirm the saved monitor registration")
        outcome = "resumed" if action == "resume_monitor" else "scheduled"
        _audit_change(owner, "agent_monitor_schedule", outcome)
        return {"status": outcome}

    definitions_available = True
    try:
        owned = definitions.list(owner, actor_user_id=owner)
    except (AgentStoreCorruptRecordError, OSError):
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
        if workspace not in read_agent_workspace_grants(owner):
            raise OSError("Could not confirm workspace creation")
        _audit_change(owner, "agent_workspace_membership", "created_private")
        return {"status": "workspace_created", "scope": workspace}

    if action == "set":
        workspace = validate_workspace_scope(payload["workspace"])
        allowed = payload["allowed"]
        if type(allowed) is not bool or (allowed and workspace not in known):
            raise PermissionError("Workspace membership change denied")
        set_agent_workspace_grant(owner, workspace, actor_user_id=owner, allowed=allowed)
        granted = read_agent_workspace_grants(owner)
        if (workspace in granted) is not allowed:
            raise ValueError("Could not confirm workspace membership")
        _audit_change(owner, "agent_workspace_membership", "added" if allowed else "removed")
    else:
        granted = read_agent_workspace_grants(owner)

    try:
        monitoring = authority.scheduled_monitoring_status(owner, actor_user_id=owner)
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Scheduled monitoring permission is unavailable")
        monitoring = None
    return {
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
        "monitorCandidates": (
            _monitor_candidates(owner, owned, granted)
            if monitoring is not None
            and not monitoring.paused
            and monitoring.expires_at is not None
            else []
        ),
        "workspaces": [
            {"scope": scope, "allowed": scope in granted} for scope in sorted(known | granted)
        ],
    }


def _private_memory_setting(definition: AgentDefinition) -> bool | None:
    policy = definition.memory_policy
    value = policy.get("read_private_workspace", False)
    if policy.keys() - {"read_private_workspace"} or type(value) is not bool:
        return None
    return value


def _permits_private_memory(definition: AgentDefinition) -> bool:
    return _private_memory_setting(definition) is True


def _monitor_candidates(
    owner: str, definitions: list[AgentDefinition], granted: frozenset[str]
) -> list[dict[str, object]]:
    eligible = [
        definition
        for definition in definitions
        if definition.lifecycle_status is AgentLifecycle.ACTIVE
        and definition.workspace_scope in granted
    ]
    if not eligible:
        return []
    try:
        scheduled = {}
        for job in get_scheduler().list_jobs():
            if job.agent_monitor is not None and job.agent_monitor.owner_user_id == owner:
                agent_id = job.agent_monitor.agent_id
                if agent_id in scheduled:
                    return []
                scheduled[agent_id] = job
    except SchedulerStorageError:
        logger.warning("Agent monitor schedules are unavailable")
        return []
    candidates: list[dict[str, object]] = []
    for definition in eligible:
        binding = monitor_registration_binding(definition)
        candidate = {
            "agentId": definition.agent_id,
            "name": definition.name,
            "scope": definition.workspace_scope,
            "digest": binding.definition_digest,
            "intervalSeconds": MONITOR_INTERVAL_SECONDS,
        }
        current = scheduled.get(definition.agent_id)
        if current is not None:
            if (
                current.agent_monitor != binding
                or current.schedule != f"interval:{MONITOR_INTERVAL_SECONDS}"
                or (revision := Scheduler.monitor_pause_revision(current)) is None
            ):
                continue
            candidate["resume"] = f"{current.job_id}:{revision}"
        candidates.append(candidate)
    return candidates


def main() -> int:
    try:
        visit_open: Callable[[], bool] | None = None
        visit_modes = {
            "--get-agent-note": "get_agent_note",
            "--set-agent-note": "set_agent_note",
            "--list-agent-runs": "list_agent_runs",
            "--list-mcp-drafts": "list_mcp_drafts",
            "--set-calendar-consent": "set_calendar_consent",
            "--create-first-workspace": "create_first_workspace",
            "--review-mcp": "review_mcp_catalog",
            "--replace-mcp-endpoint": "replace_mcp_endpoint",
            "--create-mcp-draft": "create_mcp_draft",
            "--create-agent-draft": "create_agent_draft",
            "--rename-agent": "rename_agent_draft",
            "--get-agent-draft-text": "get_agent_draft_text",
            "--set-agent-draft-text": "set_agent_draft_text",
            "--set-agent-draft-wall-limit": "set_agent_draft_wall_limit",
            "--set-agent-draft-tool-limit": "set_agent_draft_tool_limit",
            "--set-agent-draft-token-limit": "set_agent_draft_token_limit",
            "--set-agent-draft-read-retry-limit": "set_agent_draft_read_retry_limit",
            "--set-agent-draft-private-memory": "set_agent_draft_private_memory",
            "--set-agent-draft-clock": "set_agent_draft_clock",
            "--remove-agent-draft-capability": "remove_agent_draft_capability",
            "--archive-agent": "archive_agent_draft",
            "--get-agent-draft-model": "get_agent_draft_model",
            "--set-agent-draft-model": "set_agent_draft_model",
            "--inspect-agent-draft-references": "inspect_agent_draft_references",
            "--validate-agent": "validate_agent_draft",
            "--approve-agent": "approve_agent_draft",
            "--reapprove-agent": "reapprove_agent",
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
        if visit_action is not None and (
            not isinstance(payload, dict) or payload.get("action") != visit_action
        ):
            raise ValueError("Invalid desktop visit request")
        result = manage_workspaces(
            payload, visit_open=visit_open, inspect_resident=_inspect_resident_model
        )
    except (
        AgentStoreCorruptRecordError,
        KeyError,
        McpError,
        OSError,
        sqlite3.Error,
        TypeError,
        ValueError,
    ):
        print('{"status":"unavailable"}')
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
