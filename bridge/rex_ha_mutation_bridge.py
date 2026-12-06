"""Electron bridge for policy-controlled Home Assistant mutations."""

from __future__ import annotations

import json
import re
import sys

from rex.bridge_utils import bridge_safe_error_response
from rex.config import settings
from rex.ha.configured import HAConnection
from rex.ha.mutation_service import HAMutation, HAMutationService, HAOutcome
from rex.identity import validate_user_id


def _configured_service() -> HAMutationService:
    return HAConnection.from_settings(settings).mutation_service()


def _run_learned_light() -> None:
    from rex.ha.workflow_activation import ReviewedLightAction, execute_learned_light_step
    from rex.procedural_memory import ProceduralMemory
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource

    declined = False
    try:
        payload = json.loads(sys.stdin.readline(1024))
        user_id = validate_user_id(payload["user"])
        query = payload.get("query")
        if (
            payload.get("data_scope") != "private"
            or not payload.get("session_id")
            or not isinstance(query, str)
            or len(query) > 160
        ):
            raise PermissionError("A current desktop light request is required")
        connection = HAConnection.read_current()
        if connection is None:
            print('{"status":"not_run"}', flush=True)
            return

        context = TurnContext.create(
            user_id=user_id,
            source=TurnSource.ELECTRON,
            scope=TurnScope.USER,
            device_id=None,
            response_mode="screen",
            authorization=AuthorizationSnapshotRef("desktop:learned-light-run", "owner"),
            timeout_seconds=30,
        )

        def is_current_owner() -> bool:
            print("check-owner", flush=True)
            return sys.stdin.readline(16) == "authorized\n"

        def current_connection() -> str | None:
            current = HAConnection.read_current()
            return current.digest() if current is not None else None

        def confirm_execution(action: ReviewedLightAction) -> bool:
            nonlocal declined
            print(json.dumps({"confirm": f"Turn {action.power} {action.entity_id}"}), flush=True)
            declined = sys.stdin.readline(16) != "confirm\n"
            return not declined

        result = execute_learned_light_step(
            context,
            query,
            memory=ProceduralMemory(),
            service=connection.mutation_service(expected_connection=connection.digest()),
            current_connection=current_connection,
            is_current_owner=is_current_owner,
            confirm_execution=confirm_execution,
        )
        status = (
            "not_run"
            if result is None or result.status is HAOutcome.DENIED
            else result.status.value
        )
        reply = {"status": status}
        if result is not None and result.status is HAOutcome.VERIFIED:
            reply["action_id"] = result.request_id
    except Exception:
        reply = {"status": "cancelled" if declined else "unknown"}
    print(json.dumps(reply), flush=True)


def _run_approved_light(*, learn: bool = False) -> None:
    from rex.ha.workflow_activation import (
        ReviewedLightAlreadyScheduled,
        execute_approved_light_step,
        learn_approved_light_step,
    )
    from rex.procedural_memory import ProceduralMemory, ProcedureStatus
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource

    try:
        payload = json.loads(sys.stdin.readline(4096))
        user_id = validate_user_id(payload["user"])
        if payload.get("data_scope") != "private" or not payload.get("session_id"):
            raise PermissionError("A current desktop session is required")
        expected_connection = payload.get("connection_digest")
        if not isinstance(expected_connection, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_connection
        ):
            raise PermissionError("A reviewed Home Assistant connection is required")
        action_id = payload.get("action_id")
        if learn and (
            not isinstance(action_id, str) or not re.fullmatch(r"workflow:[0-9a-f]{32}", action_id)
        ):
            raise PermissionError("The exact verified action is required")
        connection = HAConnection.read_current()
        if connection is None:
            raise PermissionError("The reviewed Home Assistant connection is unavailable")
        context = TurnContext.create(
            user_id=user_id,
            source=TurnSource.ELECTRON,
            scope=TurnScope.USER,
            device_id=None,
            response_mode="screen",
            authorization=AuthorizationSnapshotRef(
                "desktop:workflow-learn" if learn else "desktop:workflow-run", "owner"
            ),
            timeout_seconds=30,
        )

        def is_current_owner() -> bool:
            print("check-owner", flush=True)
            return sys.stdin.readline(16) == "authorized\n"

        def current_connection() -> str | None:
            current = HAConnection.read_current()
            return current.digest() if current is not None else None

        service = connection.mutation_service(expected_connection=expected_connection)
        if learn:
            record = learn_approved_light_step(
                context,
                payload["approval_id"],
                payload["digest"],
                action_id,
                service=service,
                memory=ProceduralMemory(),
                has_current_learning_consent=is_current_owner,
                expected_connection=expected_connection,
                current_connection=current_connection,
            )
            if record.status is not ProcedureStatus.PENDING_APPROVAL:
                raise PermissionError("No new procedure is pending")
            print('{"status":"learning_pending"}', flush=True)
            return

        result = execute_approved_light_step(
            context,
            payload["approval_id"],
            payload["digest"],
            service=service,
            is_current_owner=is_current_owner,
            expected_connection=expected_connection,
            current_connection=current_connection,
        )
        reply = {"status": result.status.value}
        if result.status is HAOutcome.VERIFIED:
            reply["action_id"] = result.request_id
        print(json.dumps(reply), flush=True)
    except ReviewedLightAlreadyScheduled:
        print('{"status":"schedule_conflict"}', flush=True)
    except Exception:
        print('{"status":"unknown"}', flush=True)


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read())
        user_id = validate_user_id(str(payload.get("user") or ""))
        if payload.get("data_scope") != "private":
            raise PermissionError("Home Assistant mutations require private Electron scope")
        entity_id = str(payload.get("entity_id") or "")
        domain = str(payload.get("domain") or "")
        service = str(payload.get("service") or "")
        parameters = payload.get("parameters") or {}
        if not isinstance(parameters, dict):
            raise ValueError("parameters must be an object")
        request_id = str(payload.get("request_id") or "")
        confirmation_token = payload.get("confirmation_token")
        if confirmation_token is not None and not isinstance(confirmation_token, str):
            raise ValueError("confirmation_token must be a string")

        result = _configured_service().execute(
            HAMutation(
                user_id=user_id,
                entity_id=entity_id,
                domain=domain,
                service=service,
                parameters=parameters,
                request_id=request_id,
                confirmation_token=confirmation_token,
            )
        )
        print(json.dumps({"ok": True, **result.to_dict()}), flush=True)
    except Exception as exc:
        print(
            json.dumps(
                bridge_safe_error_response(
                    exc,
                    messages={
                        PermissionError: (
                            "Home Assistant mutations require private Electron scope"
                        ),
                        ValueError: "Home Assistant mutation request is invalid",
                        RuntimeError: "Home Assistant is not configured",
                    },
                    default="Home Assistant mutation failed",
                )
            ),
            flush=True,
        )
        sys.exit(1)


if __name__ == "__main__":
    if sys.argv[1:] == ["--run-approved-light"]:
        _run_approved_light()
    elif sys.argv[1:] == ["--learn-approved-light"]:
        _run_approved_light(learn=True)
    elif sys.argv[1:] == ["--run-learned-light"]:
        _run_learned_light()
    else:
        main()
