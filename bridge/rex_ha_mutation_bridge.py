"""Electron bridge for policy-controlled Home Assistant mutations."""

from __future__ import annotations

import json
import re
import sys

from rex.bridge_utils import bridge_safe_error_response
from rex.config import settings
from rex.ha.configured import HAConnection
from rex.ha.mutation_service import HAMutation, HAMutationService
from rex.identity import validate_user_id


def _configured_service() -> HAMutationService:
    return HAConnection.from_settings(settings).mutation_service()


def _run_approved_light() -> None:
    from rex.ha.workflow_activation import (
        ReviewedLightAlreadyScheduled,
        execute_approved_light_step,
    )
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
        connection = HAConnection.read_current()
        if connection is None:
            raise PermissionError("The reviewed Home Assistant connection is unavailable")
        context = TurnContext.create(
            user_id=user_id,
            source=TurnSource.ELECTRON,
            scope=TurnScope.USER,
            device_id=None,
            response_mode="screen",
            authorization=AuthorizationSnapshotRef("desktop:workflow-run", "owner"),
            timeout_seconds=30,
        )

        def is_current_owner() -> bool:
            print("check-owner", flush=True)
            return sys.stdin.readline(16) == "authorized\n"

        def current_connection() -> str | None:
            current = HAConnection.read_current()
            return current.digest() if current is not None else None

        result = execute_approved_light_step(
            context,
            payload["approval_id"],
            payload["digest"],
            service=connection.mutation_service(expected_connection=expected_connection),
            is_current_owner=is_current_owner,
            expected_connection=expected_connection,
            current_connection=current_connection,
        )
        print(json.dumps({"status": result.status.value}), flush=True)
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
    else:
        main()
