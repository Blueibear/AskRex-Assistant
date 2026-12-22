"""Run an approved resident light read with a wall-clock transport deadline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Timer
from time import monotonic

from rex.ha.configured import HAConnection, RequestsHAClient

_READ_WORKER = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from rex.ha.light_read import _worker; _worker()"
)


def read_home_light_state(
    connection: HAConnection,
    entity_id: str,
    *,
    deadline: float,
    may_dispatch: Callable[[], bool],
    is_stopping: Callable[[], bool] | None,
) -> dict[str, str] | None:
    """Wait on one reapable child so a blocking HTTP read cannot keep the slot."""
    # Resolve the same trusted package as the parent in source and installed runs.
    package_root = str(Path(__file__).resolve().parents[2])
    with subprocess.Popen(
        (sys.executable, "-I", "-B", "-c", _READ_WORKER, package_root),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            if not may_dispatch():
                return None
            remaining = deadline - monotonic()
            if remaining <= 0:
                return None
            # Keep the connection and credential out of the command line and disk.
            request: bytes | None = json.dumps(
                (connection.base_url, connection.token, remaining, connection.verify_ssl, entity_id)
            ).encode("ascii")
            while is_stopping is None or not is_stopping():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return None
                wait_seconds = remaining if is_stopping is None else min(remaining, 0.25)
                try:
                    output, _ = process.communicate(input=request, timeout=wait_seconds)
                except subprocess.TimeoutExpired:
                    request = None
                    continue
                if process.returncode != 0 or monotonic() >= deadline:
                    return None
                sample = json.loads(output)
                return sample if isinstance(sample, dict) else None
            return None
        finally:
            if process.poll() is None:
                process.kill()


def _worker() -> None:
    """Read only the supplied entity and return only its transition fields."""
    url, token, timeout, verify_ssl, entity_id = json.load(sys.stdin)
    # Also retire the child if Core exits without reaping it.
    watchdog = Timer(timeout, os._exit, args=(1,))
    watchdog.daemon = True
    watchdog.start()
    try:
        value = RequestsHAClient(url, token, timeout=timeout, verify_ssl=verify_ssl).get_state(
            entity_id
        )
        if value is not None:
            state = value.get("state")
            changed = value.get("last_changed")
            if state in ("on", "off") and isinstance(changed, str) and len(changed) <= 40:
                json.dump({"state": state, "last_changed": changed}, sys.stdout)
                return
        json.dump(None, sys.stdout)
    finally:
        watchdog.cancel()
