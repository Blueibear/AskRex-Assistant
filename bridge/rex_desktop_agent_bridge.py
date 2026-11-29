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
    invoke_resident_desktop_agent,
    review_resident_suggestions,
    schedule_resident_light,
)
from rex.background.paths import BackgroundPaths
from rex.runtime_paths import runtime_root


async def _invoke(control: BinaryIO, payload: dict[str, str], *, command: str) -> str | list[str]:
    loop = asyncio.get_running_loop()
    state_dir = BackgroundPaths.from_runtime_root(runtime_root()).state_dir
    decision: asyncio.Future[bool] = loop.create_future()

    async def confirm(preview: str) -> bool:
        write_response({"status": "preview", "preview": json.loads(preview)})
        return await decision

    work: asyncio.Task[str] | asyncio.Task[list[str]]
    if command == "--review-suggestions":
        work = loop.create_task(review_resident_suggestions(state_dir, owner=payload["user"]))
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

    def resolve_decision(allowed: bool) -> None:
        if not decision.done():
            decision.set_result(allowed)

    def watch_visit() -> None:
        try:
            with suppress(OSError):
                if command == "--schedule-light":
                    allowed = control.readline(9) == b"confirm\n"
                    loop.call_soon_threadsafe(resolve_decision, allowed)
                    if not allowed:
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
        if len(commands) > 1 or (
            commands and commands[0] not in ("--schedule-light", "--review-suggestions")
        ):
            raise ValueError("Invalid desktop bridge command")
        command = commands[0] if commands else ""
        control = open(sys.stdin.fileno(), "rb", buffering=0, closefd=False)
        frame = control.readline(DESKTOP_FRAME_LIMIT + 1)
        if len(frame) > DESKTOP_FRAME_LIMIT or not frame.endswith(b"\n"):
            raise ValueError("Invalid desktop bridge frame")
        payload = json.loads(frame)
        fields = {
            "--schedule-light": {"approval_id", "digest"},
            "--review-suggestions": set(),
            "": {"agent_id", "workspace", "transcript"},
        }[command]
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
    field = "items" if command == "--review-suggestions" else "reply"
    write_response({"status": "ready", field: reply})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
