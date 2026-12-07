"""Rex memories bridge for Electron GUI.

Reads a JSON command from stdin and writes a JSON response to stdout.

Every command operates on behalf of a resolved user identity (US-303
per-user isolation):

- An explicit ``"user"`` field in the payload takes precedence (it is
  validated; malformed IDs fail closed).
- Otherwise the active user is resolved through the standard identity
  chain (``rex identify`` session state, then ``runtime.active_user`` /
  ``runtime.user_id`` in ``config/rex_config.json``).
- If no user can be resolved, the command fails closed with an error.
  Single-user setups keep working by explicitly selecting the ``default``
  profile (``rex identify --user default`` or ``"user": "default"``).

Commands:
  {"command": "list", "user"?: "<user_id>"}
    -> {"ok": true, "memories": [...]}    (only the resolved user's memories)

  {"command": "add", "user"?: "<user_id>", "data": {text, category}}
    -> {"ok": true, "memory": {...}}      (owned by the resolved user)

  {"command": "update", "user"?: "<user_id>", "id": "<entry_id>", "data": {text, category}}
    -> {"ok": true, "memory": {...}}      (ownership enforced)

  {"command": "delete", "user"?: "<user_id>", "id": "<entry_id>"}
    -> {"ok": true}                       (ownership enforced)

Memory format (GUI):
  {id, text, category, createdAt (ISO), updatedAt (ISO), creationSource, preview (optional)}
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from rex.bridge_utils import bridge_error_response

if TYPE_CHECKING:
    from rex.procedural_memory import ProcedureRecord

_NO_USER_ERROR = (
    "No active user for memories. Set one with 'rex identify --user <id>' "
    "or include a 'user' field in the request."
)
_MEMORY_PREVIEW_LIMIT = 480


def _utc_now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def _resolve_user(payload: dict[str, Any]) -> str | None:
    """Resolve the requesting user, failing closed on missing/invalid identity.

    Never falls back to ``"default"`` or any other profile implicitly.
    """
    from rex.identity import resolve_active_user

    if payload.get("data_scope") != "private":
        return None
    explicit = str(payload.get("user") or "").strip() or None
    try:
        config: dict[str, Any] | None
        try:
            from rex.config_manager import load_config

            config = load_config()
        except Exception:
            config = None
        return resolve_active_user(explicit, config=config)
    except ValueError:
        # Malformed explicit user ID: fail closed, no fallback.
        return None


def _entry_to_gui(entry: Any) -> dict[str, Any]:
    """Convert a LongTermMemory MemoryEntry to the GUI Memory dict format."""
    content: dict[str, Any] = {} if entry.sensitive else entry.content
    text = content.get("text")
    updated_at = content.get("updated_at") or None

    created_at_str: str
    if hasattr(entry.created_at, "isoformat"):
        created_at_str = entry.created_at.isoformat()
    else:
        created_at_str = str(entry.created_at)

    updated_at_str: str = updated_at if isinstance(updated_at, str) else created_at_str

    row = {
        "id": entry.entry_id,
        "text": text if isinstance(text, str) else "",
        "category": entry.category,
        "creationSource": entry.creation_source,
        "createdAt": created_at_str,
        "updatedAt": updated_at_str,
    }
    if entry.sensitive:
        row["preview"] = "Sensitive memory. Content hidden."
    elif not row["text"].strip():
        fields = {key: value for key, value in content.items() if key != "updated_at"}
        preview = json.dumps(fields, ensure_ascii=False) if fields else "No saved content."
        if len(preview) > _MEMORY_PREVIEW_LIMIT:
            preview = preview[: _MEMORY_PREVIEW_LIMIT - 3] + "..."
        row["preview"] = preview
    return row


def _knowledge_doc_to_gui(doc: Any) -> dict[str, Any]:
    """Return renderer-safe upload policy metadata without content or paths."""
    created_at = (
        doc.created_at.isoformat() if hasattr(doc.created_at, "isoformat") else str(doc.created_at)
    )
    return {
        "id": doc.doc_id,
        "title": doc.title,
        "tags": list(doc.tags),
        "createdAt": created_at,
        "wordCount": doc.word_count,
        "sourceId": doc.source_id,
        "ownerUserId": doc.owner_user_id,
        "audienceScope": doc.audience_scope,
        "contextEnabled": doc.context_enabled,
        "disclosurePolicy": doc.disclosure_policy,
        "policyRevision": doc.policy_revision,
    }


def _procedure_to_gui(record: Any) -> dict[str, Any]:
    """Convert a guarded procedure record to a renderer-safe metadata view."""
    return {
        "id": record.procedure_id,
        "name": record.name,
        "description": record.description,
        "ownerId": record.owner_id,
        "scope": record.scope.value,
        "status": record.status.value,
        "capabilities": list(record.capabilities),
        "requiredPermissions": list(record.required_permissions),
        "operation": record.operation.value,
        "risk": record.risk.value,
        "version": record.version,
        "dependencyFingerprint": record.dependency_fingerprint,
        "successCount": record.success_count,
        "failureCount": record.failure_count,
        "lastValidatedAt": record.last_validated_at.isoformat(),
        "expiresAt": record.expires_at.isoformat() if record.expires_at else None,
        "disabledReason": record.disabled_reason,
        "approvalRequired": record.approval_required,
        "approvedBy": record.approved_by,
        "createdAt": record.created_at.isoformat(),
        "provenance": {
            "actionId": record.provenance.action_id,
            "planId": record.provenance.plan_id,
            "verificationId": record.provenance.verification_id,
            "auditId": record.provenance.audit_id,
        },
        "auditHistory": [
            {
                "timestamp": event.timestamp.isoformat(),
                "event": event.event,
                "actorUserId": event.actor_user_id,
                "reason": event.reason,
                "evidenceRef": event.evidence_ref,
            }
            for event in record.audit_history
        ],
    }


def _handle_list(user_id: str) -> dict[str, Any]:
    from rex.memory import get_long_term_memory  # type: ignore[import]

    ltm = get_long_term_memory(user_id=user_id)
    entries = ltm.search()
    return {"ok": True, "memories": [_entry_to_gui(e) for e in entries]}


def _handle_add(user_id: str, data: dict[str, Any]) -> dict[str, Any]:
    from rex.memory import get_long_term_memory  # type: ignore[import]

    text = str(data.get("text") or "").strip()
    category = str(data.get("category") or "general").strip() or "general"

    if not text:
        return {"ok": False, "error": "Memory text is required"}

    now = _utc_now_iso()
    ltm = get_long_term_memory(user_id=user_id)
    entry = ltm.add_entry(
        category=category,
        content={"text": text, "updated_at": now},
        creation_source="desktop",
    )
    return {"ok": True, "memory": _entry_to_gui(entry)}


def _handle_update(user_id: str, entry_id: str, data: dict[str, Any]) -> dict[str, Any]:
    from rex.memory import get_long_term_memory  # type: ignore[import]

    text = str(data.get("text") or "").strip()
    category = str(data.get("category") or "").strip()

    if not text:
        return {"ok": False, "error": "Memory text is required"}

    ltm = get_long_term_memory(user_id=user_id)
    try:
        entry = ltm.update_entry_text(entry_id, text=text, category=category)
    except OSError:
        return {"ok": False, "error": "Could not confirm the memory edit. Refresh to check."}
    if entry is None:
        return {"ok": False, "error": f"Memory {entry_id!r} not found"}

    return {"ok": True, "memory": _entry_to_gui(entry)}


def _handle_delete(user_id: str, entry_id: str) -> dict[str, Any]:
    from rex.memory import get_long_term_memory  # type: ignore[import]

    ltm = get_long_term_memory(user_id=user_id)
    deleted = ltm.forget(entry_id)
    if not deleted:
        return {"ok": False, "error": f"Memory {entry_id!r} not found"}
    return {"ok": True}


def _handle_documents_list(user_id: str) -> dict[str, Any]:
    from rex.knowledge_base import get_knowledge_base

    docs = get_knowledge_base().list_documents_for_user(user_id)
    return {"ok": True, "documents": [_knowledge_doc_to_gui(doc) for doc in docs]}


def _handle_document_policy(
    user_id: str,
    doc_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    from rex.knowledge_base import get_knowledge_base

    if not doc_id:
        return {"ok": False, "error": "Document id is required"}
    audience_scope = data.get("audience_scope")
    context_enabled = data.get("context_enabled")
    if not isinstance(audience_scope, str) or not isinstance(context_enabled, bool):
        return {
            "ok": False,
            "error": "audience_scope and context_enabled are required",
        }
    disclosure_policy = data.get("disclosure_policy")
    if disclosure_policy is not None and not isinstance(disclosure_policy, str):
        return {"ok": False, "error": "disclosure_policy must be a string"}
    updated = get_knowledge_base().assign_document_policy(
        doc_id,
        owner_user_id=user_id,
        actor_user_id=user_id,
        audience_scope=audience_scope,
        context_enabled=context_enabled,
        disclosure_policy=disclosure_policy,
    )
    return {"ok": True, "document": _knowledge_doc_to_gui(updated)}


def _handle_procedures_list(user_id: str) -> dict[str, Any]:
    from rex.procedural_memory import ProceduralMemory

    memory = ProceduralMemory()
    records = memory.list(requester_user_id=user_id, include_household=True)
    return {"ok": True, "procedures": [_procedure_to_gui(record) for record in records]}


def _reviewed_light_preview(record: ProcedureRecord, user_id: str) -> str:
    from rex.ha.configured import HAConnection
    from rex.ha.workflow_activation import resolve_learned_light_step
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource
    from rex.runtime.turn_engine import TurnEngine

    connection = HAConnection.read_current()
    if connection is None:
        raise PermissionError("The reviewed Home Assistant connection is unavailable")

    def current_connection() -> str | None:
        current = HAConnection.read_current()
        return current.digest() if current is not None else None

    context = TurnContext.create(
        user_id=user_id,
        source=TurnSource.ELECTRON,
        scope=TurnScope.USER,
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("desktop:procedure-review", "owner"),
        timeout_seconds=10,
    )
    service = connection.mutation_service(expected_connection=connection.digest())
    action = TurnEngine().execute(
        context,
        lambda _: resolve_learned_light_step(
            context, record, service=service, current_connection=current_connection
        ),
    )
    return f"Turn {action.power} {action.entity_id}"


def _handle_procedure_action(
    user_id: str,
    procedure_id: str,
    command: str,
    *,
    confirmed: bool = False,
    expected_revision: str | None = None,
    private_session: bool = False,
) -> dict[str, Any]:
    from rex.procedural_memory import ProceduralMemory

    if not procedure_id:
        return {"ok": False, "error": "Procedure id is required"}
    memory = ProceduralMemory()
    if command == "procedures-review":
        record, revision = memory.review_approval(procedure_id, requester_user_id=user_id)
        result = {
            "ok": True,
            "revision": revision,
            "procedure": _procedure_to_gui(record),
            "steps": list(record.steps),
        }
        if record.reviewed_light is not None:
            if not private_session:
                raise PermissionError("A private desktop procedure review is required")
            result["reviewedLight"] = _reviewed_light_preview(record, user_id)
            if memory.review_approval(procedure_id, requester_user_id=user_id)[1] != revision:
                raise PermissionError("The learned light review changed")
        return result
    if command == "procedures-approve":

        def require_current_authority(pending: ProcedureRecord) -> None:
            if pending.reviewed_light is not None:
                if not private_session:
                    raise PermissionError("A private desktop procedure confirmation is required")
                _reviewed_light_preview(pending, user_id)

        record = memory.approve(
            procedure_id,
            requester_user_id=user_id,
            approver_user_id=user_id,
            confirmed=confirmed,
            expected_revision=expected_revision,
            require_current_authority=require_current_authority,
        )
    elif command == "procedures-disable":
        record = memory.disable(
            procedure_id, requester_user_id=user_id, reason="user_disabled_from_gui"
        )
    elif command == "procedures-revoke":
        record = memory.revoke(
            procedure_id, requester_user_id=user_id, reason="user_revoked_from_gui"
        )
    elif command == "procedures-delete":
        memory.delete(procedure_id, requester_user_id=user_id)
        return {"ok": True}
    else:
        return {"ok": False, "error": f"Unknown procedure command: {command!r}"}
    return {"ok": True, "procedure": _procedure_to_gui(record)}


_SUPPORTED_COMMANDS = frozenset(
    {
        "list",
        "add",
        "update",
        "delete",
        "documents-list",
        "document-policy",
        "procedures-list",
        "procedures-review",
        "procedures-approve",
        "procedures-disable",
        "procedures-revoke",
        "procedures-delete",
    }
)


def _dispatch_user_command(
    command: str,
    user_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    data = dict(payload.get("data") or {})
    entry_id = str(payload.get("id") or "")
    no_data_handlers = {
        "list": _handle_list,
        "documents-list": _handle_documents_list,
        "procedures-list": _handle_procedures_list,
    }
    handler = no_data_handlers.get(command)
    if handler is not None:
        return handler(user_id)
    if command == "add":
        return _handle_add(user_id, data)
    if command == "update":
        return _handle_update(user_id, entry_id, data)
    if command == "delete":
        return _handle_delete(user_id, entry_id)
    if command == "document-policy":
        return _handle_document_policy(user_id, entry_id, data)
    revision = payload.get("expected_revision")
    return _handle_procedure_action(
        user_id,
        entry_id,
        command,
        confirmed=payload.get("confirmed") is True,
        expected_revision=revision if isinstance(revision, str) else None,
        private_session=payload.get("data_scope") == "private"
        and isinstance(payload.get("session_id"), str)
        and bool(payload["session_id"]),
    )


def main() -> None:
    try:
        payload: dict[str, Any] = json.loads(sys.stdin.read())
        command = str(payload.get("action") or payload.get("command") or "")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"Bad input: {exc}"}), flush=True)
        sys.exit(1)

    try:
        if command not in _SUPPORTED_COMMANDS:
            result: dict[str, Any] = {"ok": False, "error": f"Unknown command: {command!r}"}
        else:
            user_id = _resolve_user(payload)
            result = (
                {"ok": False, "error": _NO_USER_ERROR}
                if user_id is None
                else _dispatch_user_command(command, user_id, payload)
            )
    except Exception as exc:
        result = bridge_error_response(exc)

    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
