"""Bound the Windows handoff probe for inert Forge review inputs."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import sysconfig
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path

from .candidate import ForgeCandidateError
from .review_transfer import _ReviewedInputs, prepare_review_transfer

_WALL_SECONDS = 20.0
_CPU_SECONDS = 10
_PROCESS_MEMORY_BYTES = 384 * 1024 * 1024

# Only this first-party worker may launch. It waits for the private bootstrap
# before importing Rex or inspecting the payload. The frame is never executable.
_PROBE = """
import msvcrt
import os
import sys

handle = msvcrt.open_osfhandle(int(sys.argv[1]), os.O_RDONLY | os.O_BINARY)
with os.fdopen(handle, "rb") as pipe:
    bootstrap = pipe.read(97)
if len(bootstrap) != 96:
    raise SystemExit(1)
from io import BytesIO
sys.path.extend(sys.argv[2:4])
from rex.forge.review_transfer import ReviewedInputReceiver
receiver = ReviewedInputReceiver.from_bootstrap(BytesIO(bootstrap))
sys.stdout.write(receiver.receive(sys.stdin.buffer).digest)
"""


def _new_job() -> int:
    if sys.platform != "win32":
        raise ForgeCandidateError("Forge Windows job controls are unavailable")
    # pywin32's CreateJobObject wrapper requires a string name. Leave the
    # job unnamed and non-inheritable so it cannot be reopened by name.
    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateJobObjectW
    create.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    job: int | None = create(None, None)
    if job is None:
        raise ctypes.WinError(ctypes.get_last_error())
    return job


def verify_windows_review_handoff(
    inputs: _ReviewedInputs, *, expected_digest: str, scratch_directory: Path
) -> None:
    """Verify byte delivery to the fixed Windows probe under a resource job.

    A passing probe supplies handoff evidence only. The worker still has the
    host filesystem, network and credential authority of its process token.
    """
    if sys.platform != "win32":
        raise ForgeCandidateError("Forge Windows handoff is unavailable on this platform")

    try:
        import msvcrt

        import pywintypes
        import win32api
        import win32con
        import win32job
    except ImportError:
        raise ForgeCandidateError("Forge Windows job controls are unavailable") from None

    bootstrap, frame = prepare_review_transfer(inputs, expected_digest=expected_digest)
    cpu_limit = _CPU_SECONDS * 10_000_000
    try:
        job = _new_job()
        try:
            limits = win32job.QueryInformationJobObject(
                job, win32job.JobObjectExtendedLimitInformation
            )
            limits["ProcessMemoryLimit"] = _PROCESS_MEMORY_BYTES
            limits["BasicLimitInformation"].update(
                ActiveProcessLimit=1,
                PerProcessUserTimeLimit=cpu_limit,
                LimitFlags=(
                    win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                    | win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
                    | win32job.JOB_OBJECT_LIMIT_PROCESS_TIME
                    | win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                ),
            )
            win32job.SetInformationJobObject(
                job, win32job.JobObjectExtendedLimitInformation, limits
            )

            read_fd, write_fd = os.pipe()
            with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
                handle = msvcrt.get_osfhandle(reader.fileno())
                os.set_handle_inheritable(handle, True)
                environment = {"SystemRoot": win32api.GetWindowsDirectory()}
                # The base executable avoids the Windows venv redirector, which
                # starts a second process. -S suppresses site and startup hooks.
                base_executable: str = getattr(sys, "_base_executable", sys.executable)
                command = [
                    base_executable,
                    "-I",
                    "-S",
                    "-B",
                    "-c",
                    _PROBE,
                    str(handle),
                    str(Path(__file__).resolve().parents[2]),
                    str(Path(sysconfig.get_path("purelib")).resolve()),
                ]
                deadline = time.monotonic() + _WALL_SECONDS
                with subprocess.Popen(
                    command,
                    executable=command[0],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=scratch_directory,
                    env=environment,
                    startupinfo=subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]}),
                    close_fds=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ) as process:
                    try:
                        reader.close()
                        child = win32api.OpenProcess(
                            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
                            False,
                            process.pid,
                        )
                        try:
                            win32job.AssignProcessToJobObject(job, child)
                        finally:
                            child.Close()
                        writer.write(bootstrap)
                        writer.close()
                        # On Windows communicate can block synchronously writing stdin.
                        # Wait on a separate thread so the deadline covers that write.
                        with ThreadPoolExecutor(max_workers=1) as transfer:
                            result = transfer.submit(process.communicate, frame)
                            try:
                                stdout, _ = result.result(max(0.0, deadline - time.monotonic()))
                            except BaseException:
                                process.kill()
                                raise
                        if (
                            time.monotonic() >= deadline
                            or process.returncode != 0
                            or stdout != expected_digest.encode("ascii")
                        ):
                            raise ForgeCandidateError("Forge Windows handoff verification failed")
                        # Windows checks the process CPU limit periodically. Reject
                        # an over-budget result that exited before the next check.
                        accounting = win32job.QueryInformationJobObject(
                            job, win32job.JobObjectBasicAccountingInformation
                        )
                        if accounting["TotalUserTime"] > cpu_limit:
                            raise ForgeCandidateError("Forge Windows handoff CPU budget exceeded")
                    finally:
                        if process.returncode is None:
                            process.kill()
        finally:
            win32api.CloseHandle(job)
    except TimeoutError:
        raise ForgeCandidateError("Forge Windows handoff deadline expired") from None
    except (OSError, pywintypes.error):
        raise ForgeCandidateError("Forge Windows handoff could not start or transfer") from None
