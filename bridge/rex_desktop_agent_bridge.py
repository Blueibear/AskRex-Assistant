"""Carry one authenticated Electron main-process visit to the resident Core."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import suppress
from threading import Thread
from typing import BinaryIO
from uuid import UUID

from rex.background.desktop_agent import (
    DESKTOP_FRAME_LIMIT,
    MAX_DESKTOP_MOTION_PHONES,
    invoke_resident_desktop_agent,
    preview_resident_flight_recorder,
    request_resident_desktop_motion,
    review_resident_suggestions,
    run_resident_typed_plan,
    schedule_resident_light,
)
from rex.background.paths import BackgroundPaths
from rex.runtime_paths import runtime_root


async def _invoke(
    control: BinaryIO, payload: dict[str, str], *, command: str
) -> str | list[str] | dict[str, object]:
    loop = asyncio.get_running_loop()
    state_dir = BackgroundPaths.from_runtime_root(runtime_root()).state_dir
    decision: asyncio.Future[bytes] = loop.create_future()

    async def confirm(preview: str) -> bool:
        detail = preview if command == "--typed-plan" else json.loads(preview)
        write_response({"status": "preview", "preview": detail})
        return await decision == b"confirm\n"

    async def choose(preview: str) -> int | None:
        write_response({"status": "preview", "preview": json.loads(preview)})
        answer = await decision
        if len(answer) != 2 or answer[-1:] != b"\n" or not answer[:1].isdigit():
            return None
        index = int(answer)
        return index if index < MAX_DESKTOP_MOTION_PHONES else None

    work: asyncio.Task[str] | asyncio.Task[list[str]] | asyncio.Task[dict[str, object]]
    if command == "--review-suggestions":
        work = loop.create_task(review_resident_suggestions(state_dir, owner=payload["user"]))
    elif command == "--preview-flight-recorder":
        work = loop.create_task(preview_resident_flight_recorder(state_dir, owner=payload["user"]))
    elif command == "--request-motion":
        work = loop.create_task(
            request_resident_desktop_motion(
                state_dir,
                owner=payload["user"],
                agent=payload["agent_id"],
                workspace=payload["workspace"],
                choose=choose,
            )
        )
    elif command == "--schedule-light":
        work = loop.create_task(
            schedule_resident_light(
                state_dir,
                owner=payload["user"],
                approval=payload["approval_id"],
                digest=payload["digest"],
                confirm=confirm,
            )
        )
    elif command == "--typed-plan":
        work = loop.create_task(
            run_resident_typed_plan(
                state_dir,
                owner=payload["user"],
                objective=payload["objective"],
                selection_epoch=payload["selection_epoch"],
                confirm=confirm,
            )
        )
    else:
        work = loop.create_task(
            invoke_resident_desktop_agent(
                state_dir,
                owner=payload["user"],
                agent=payload["agent_id"],
                workspace=payload["workspace"],
                transcript=payload["transcript"],
            )
        )

    def resolve_decision(answer: bytes) -> None:
        if not decision.done():
            decision.set_result(answer)

    def watch_visit() -> None:
        try:
            with suppress(OSError):
                if command in ("--schedule-light", "--request-motion", "--typed-plan"):
                    answer = control.readline(9)
                    loop.call_soon_threadsafe(resolve_decision, answer)
                    if not answer:
                        return
                control.read(1)
        finally:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(work.cancel)

    Thread(target=watch_visit, daemon=True).start()
    return await work


def write_response(payload: dict[str, object]) -> None:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def main() -> int:
    try:
        commands = sys.argv[1:]
        fields_by_command: dict[str, set[str]] = {
            "--schedule-light": {"approval_id", "digest"},
            "--request-motion": {"agent_id", "workspace"},
            "--typed-plan": {"objective", "selection_epoch"},
            "--review-suggestions": set(),
            "--preview-flight-recorder": set(),
            "": {"agent_id", "workspace", "transcript"},
        }
        if len(commands) > 1 or (
            commands and (not commands[0] or commands[0] not in fields_by_command)
        ):
            raise ValueError("Invalid desktop bridge command")
        command = commands[0] if commands else ""
        control = open(sys.stdin.fileno(), "rb", buffering=0, closefd=False)
        frame = control.readline(DESKTOP_FRAME_LIMIT + 1)
        if len(frame) > DESKTOP_FRAME_LIMIT or not frame.endswith(b"\n"):
            raise ValueError("Invalid desktop bridge frame")
        payload = json.loads(frame)
        fields = fields_by_command[command]
        if (
            not isinstance(payload, dict)
            or set(payload) != {"user", "session_id", "data_scope"} | fields
            or not all(isinstance(value, str) for value in payload.values())
            or payload["data_scope"] != "private"
            or str(UUID(payload["session_id"])) != payload["session_id"]
        ):
            raise ValueError("Invalid desktop bridge request")
        reply = asyncio.run(_invoke(control, payload, command=command))
    except (Exception, asyncio.CancelledError):
        print('{"status":"unavailable"}', flush=True)
        return 1
    field = {"--review-suggestions": "items", "--preview-flight-recorder": "preview"}.get(
        command, "reply"
    )
    write_response({"status": "ready", field: reply})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
