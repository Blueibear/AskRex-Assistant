"""Windows Task Scheduler registration for the persistent AskRex runtime.

Each runtime root owns exactly one startup task whose name is derived from the
normalized root (``AskRex Background Runtime <12 hex>``). A review build, test
profile or artifact smoke therefore cannot overwrite or delete the startup task
of another installation. The pre-scoping shared task name is only retired when
its registered action provably belongs to the same runtime root or the same
installed interpreter; anything unparseable is left untouched.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path, PureWindowsPath
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

SCHTASKS_TIMEOUT_SECONDS = 15.0
SCHTASKS_TASK_ACTION_MAX_CHARS = 262
DEFAULT_TASK_NAME = "AskRex Background Runtime"
#: The shared name used before runtime-root scoping. Kept only for ownership
#: verified migration and uninstall cleanup.
LEGACY_TASK_NAME = DEFAULT_TASK_NAME
_SCOPED_SUFFIX_RE = re.compile(r"^[0-9a-f]{12}$")
_SUPERVISOR_ARGS_PREFIX = ("-m", "rex.background.cli", "supervisor")


class StartupTaskError(RuntimeError):
    """Raised when Windows Task Scheduler cannot apply a requested operation."""


def _is_windows() -> bool:
    return os.name == "nt"


def _require_absolute(path: Path, label: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute() and not PureWindowsPath(str(candidate)).is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    return candidate


def _run_as_user(value: str | None) -> str:
    principal = (value or "").strip()
    if not principal:
        raise ValueError("Windows run-as user is required")
    return principal


def build_schtasks_create_command(
    task_name: str,
    pythonw_path: Path,
    runtime_root: Path,
    user_id: str,
    *,
    run_as_user: str | None = None,
) -> list[str]:
    """Build one deterministic current-user ONLOGON task-creation command."""

    if not task_name.strip():
        raise ValueError("Task name is required")
    from rex.identity import validate_user_id

    pythonw = _require_absolute(pythonw_path, "pythonw.exe path")
    root = _require_absolute(runtime_root, "Runtime root")
    user = validate_user_id(user_id)
    principal = _run_as_user(run_as_user)
    action = subprocess.list2cmdline(
        [
            str(pythonw),
            "-m",
            "rex.background.cli",
            "supervisor",
            "-r",
            str(root),
            "-u",
            user,
            "-p",
        ]
    )
    if len(action) > SCHTASKS_TASK_ACTION_MAX_CHARS:
        raise ValueError(
            f"Windows Task Scheduler action exceeds {SCHTASKS_TASK_ACTION_MAX_CHARS} characters"
        )
    return [
        "schtasks.exe",
        "/Create",
        "/TN",
        task_name,
        "/SC",
        "ONLOGON",
        "/RU",
        principal,
        "/IT",
        "/RL",
        "LIMITED",
        "/TR",
        action,
        "/F",
    ]


def _run_schtasks(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    if not _is_windows():
        raise OSError("Windows Task Scheduler operations require Windows")
    try:
        return subprocess.run(
            list(command),
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=SCHTASKS_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StartupTaskError("Windows Task Scheduler command failed") from exc


def install_startup(
    task_name: str,
    pythonw_path: Path,
    runtime_root: Path,
    user_id: str,
    *,
    run_as_user: str | None = None,
) -> None:
    """Create or repair the per-user interactive startup task idempotently."""

    # Fail before constructing a scheduler action on unsupported hosts.  This
    # keeps the mutation boundary platform-gated even when caller paths would
    # otherwise fail independent command validation first.
    if not _is_windows():
        raise OSError("Windows Task Scheduler operations require Windows")

    command = build_schtasks_create_command(
        task_name,
        pythonw_path,
        runtime_root,
        user_id,
        run_as_user=run_as_user,
    )
    result = _run_schtasks(command)
    if result.returncode != 0:
        raise StartupTaskError("Failed to create AskRex startup task")


def query_startup(task_name: str = DEFAULT_TASK_NAME) -> bool:
    """Return whether the named Task Scheduler entry can be queried."""

    if not task_name.strip():
        raise ValueError("Task name is required")
    result = _run_schtasks(["schtasks.exe", "/Query", "/TN", task_name])
    return result.returncode == 0


def remove_startup(task_name: str = DEFAULT_TASK_NAME) -> None:
    """Remove the named Task Scheduler entry if present."""

    if not task_name.strip():
        raise ValueError("Task name is required")
    result = _run_schtasks(["schtasks.exe", "/Delete", "/TN", task_name, "/F"])
    if result.returncode != 0:
        raise StartupTaskError("Failed to remove AskRex startup task")


# ---------------------------------------------------------------------------
# Runtime-root scoped identity and ownership-verified cleanup
# ---------------------------------------------------------------------------


def _normalize_path(path: Path | str) -> str:
    """Return a comparison key for a Windows path (case and junction folded)."""

    text = str(path).strip().strip('"')
    if not text:
        raise ValueError("Path is required")
    candidate = Path(text)
    if not candidate.is_absolute() and not PureWindowsPath(text).is_absolute():
        raise ValueError("Path must be absolute")
    try:
        resolved = str(candidate.resolve(strict=False))
    except (OSError, RuntimeError):
        resolved = os.path.abspath(text)
    normalized = os.path.normcase(os.path.normpath(resolved))
    return normalized.rstrip("\\/") or normalized


def startup_task_name(runtime_root: Path | str) -> str:
    """Return the startup task name owned by exactly this runtime root."""

    root = _require_absolute(Path(str(runtime_root)), "Runtime root")
    digest = hashlib.sha256(_normalize_path(root).encode("utf-8")).hexdigest()[:12]
    return f"{DEFAULT_TASK_NAME} {digest}"


def is_scoped_task_name(name: str) -> bool:
    prefix = DEFAULT_TASK_NAME + " "
    return name.startswith(prefix) and bool(_SCOPED_SUFFIX_RE.match(name[len(prefix) :]))


def split_windows_command_line(text: str) -> list[str]:
    """Split a command line using the CommandLineToArgvW quoting rules."""

    args: list[str] = []
    current: list[str] = []
    in_quotes = False
    have_arg = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            run = 0
            while index < length and text[index] == "\\":
                run += 1
                index += 1
            if index < length and text[index] == '"':
                current.append("\\" * (run // 2))
                if run % 2:
                    current.append('"')
                    index += 1
                have_arg = True
                continue
            current.append("\\" * run)
            have_arg = True
            continue
        if char == '"':
            if in_quotes and index + 1 < length and text[index + 1] == '"':
                current.append('"')
                index += 2
                have_arg = True
                continue
            in_quotes = not in_quotes
            have_arg = True
            index += 1
            continue
        if char in (" ", "\t") and not in_quotes:
            if have_arg:
                args.append("".join(current))
                current = []
                have_arg = False
            index += 1
            continue
        current.append(char)
        have_arg = True
        index += 1
    if in_quotes:
        raise ValueError("Unterminated quote in command line")
    if have_arg:
        args.append("".join(current))
    return args


def _decode_schtasks_output(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\x00" in data:
        return data.decode("utf-16-le", errors="strict")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _run_schtasks_bytes(command: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    if not _is_windows():
        raise OSError("Windows Task Scheduler operations require Windows")
    try:
        return subprocess.run(
            list(command),
            shell=False,
            check=False,
            capture_output=True,
            timeout=SCHTASKS_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StartupTaskError("Windows Task Scheduler command failed") from exc


_TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def parse_task_action(task_xml: str) -> tuple[str, list[str]] | None:
    """Accept only one Exec action with the startup arguments AskRex owns."""

    if len(task_xml) > 262_144 or "<!DOCTYPE" in task_xml:
        return None
    try:
        task = fromstring(task_xml, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ParseError, DefusedXmlException):
        return None
    prefix = f"{{{_TASK_NAMESPACE}}}" if task.tag == f"{{{_TASK_NAMESPACE}}}Task" else ""
    if task.tag != f"{prefix}Task":
        return None
    groups = task.findall(f"{prefix}Actions")
    if len(groups) != 1 or len(groups[0]) != 1 or groups[0][0].tag != f"{prefix}Exec":
        return None
    action = groups[0][0]
    commands = action.findall(f"{prefix}Command")
    arguments = action.findall(f"{prefix}Arguments")
    if len(commands) != 1 or len(commands[0]) or len(arguments) != 1 or len(arguments[0]):
        return None
    command = (commands[0].text or "").strip().strip('"')
    try:
        argv = split_windows_command_line(arguments[0].text or "")
    except ValueError:
        return None
    if not command or _runtime_root_from_argv(argv) is None:
        return None
    return command, argv


def _runtime_root_from_argv(argv: Sequence[str]) -> str | None:
    # Match the installed supervisor shape. Extra flags, duplicate root options
    # and argparse abbreviations cannot override the root we checked.
    if (
        len(argv) != 8
        or tuple(argv[:3]) != _SUPERVISOR_ARGS_PREFIX
        or argv[3] not in ("-r", "--runtime-root")
        or argv[5] not in ("-u", "--user")
        or argv[7] not in ("-p", "--packaged")
    ):
        return None
    return argv[4]


def _task_action(task_name: str) -> tuple[str, list[str]] | None:
    result = _run_schtasks_bytes(["schtasks.exe", "/Query", "/TN", task_name, "/XML"])
    if result.returncode != 0:
        return None
    try:
        return parse_task_action(_decode_schtasks_output(result.stdout))
    except UnicodeDecodeError:
        return None


def _same_path(left: str, right: Path | str) -> bool:
    try:
        return _normalize_path(left) == _normalize_path(right)
    except ValueError:
        return False


def task_targets_runtime_root(task_name: str, runtime_root: Path | str) -> bool:
    action = _task_action(task_name)
    if action is None:
        return False
    root = _runtime_root_from_argv(action[1])
    return root is not None and _same_path(root, runtime_root)


def task_uses_interpreter(task_name: str, pythonw_path: Path | str) -> bool:
    action = _task_action(task_name)
    return action is not None and _same_path(action[0], pythonw_path)


def _remove_verified(task_name: str) -> None:
    """Remove a task and confirm it can no longer be queried.

    schtasks exit codes cannot distinguish an absent task from a failed query,
    so "removed" here means the name is no longer queryable by this user.
    """

    if not query_startup(task_name):
        return
    result = _run_schtasks(["schtasks.exe", "/Delete", "/TN", task_name, "/F"])
    if result.returncode != 0 or query_startup(task_name):
        raise StartupTaskError("Failed to remove AskRex startup task")


def _retire_legacy_task_for_root(runtime_root: Path) -> bool:
    if query_startup(LEGACY_TASK_NAME) and task_targets_runtime_root(
        LEGACY_TASK_NAME, runtime_root
    ):
        _remove_verified(LEGACY_TASK_NAME)
        return True
    return False


def install_scoped_startup(
    pythonw_path: Path,
    runtime_root: Path,
    user_id: str,
    *,
    run_as_user: str | None = None,
) -> str:
    """Create or repair this runtime root's own startup task.

    Returns the scoped task name. A legacy shared task is retired only after
    the scoped task exists and only when it targets this same runtime root.
    """

    if not _is_windows():
        raise OSError("Windows Task Scheduler operations require Windows")
    root = _require_absolute(runtime_root, "Runtime root")
    name = startup_task_name(root)
    if query_startup(name) and not task_targets_runtime_root(name, root):
        raise StartupTaskError("The startup task name is already in use")
    install_startup(name, pythonw_path, root, user_id, run_as_user=run_as_user)
    action = _task_action(name)
    if (
        action is None
        or not _same_path(action[0], pythonw_path)
        or not _same_path(action[1][4], root)
    ):
        raise StartupTaskError("The startup task could not be verified")
    _retire_legacy_task_for_root(root)
    return name


def remove_scoped_startup(runtime_root: Path) -> str:
    """Remove this runtime root's startup task and an owned legacy task."""

    if not _is_windows():
        raise OSError("Windows Task Scheduler operations require Windows")
    root = _require_absolute(runtime_root, "Runtime root")
    name = startup_task_name(root)
    if query_startup(name) and not task_targets_runtime_root(name, root):
        raise StartupTaskError("The startup task has an unexpected target")
    _remove_verified(name)
    _retire_legacy_task_for_root(root)
    return name


def list_askrex_task_names() -> list[str]:
    """Return root-folder task names that look like AskRex startup tasks."""

    result = _run_schtasks_bytes(["schtasks.exe", "/Query", "/FO", "CSV", "/NH"])
    if result.returncode != 0:
        raise StartupTaskError("Windows Task Scheduler query failed")
    names: set[str] = set()
    for row in csv.reader(io.StringIO(_decode_schtasks_output(result.stdout))):
        if not row:
            continue
        raw = row[0].strip()
        if not raw.startswith("\\") or "\\" in raw[1:]:
            continue
        name = raw[1:]
        if name == LEGACY_TASK_NAME or is_scoped_task_name(name):
            names.add(name)
    return sorted(names)


def remove_installation_startup_tasks(pythonw_path: Path) -> list[str]:
    """Remove every AskRex startup task launching this installation's interpreter.

    Used by the uninstaller. Tasks of other installations or runtime roots,
    and tasks whose action cannot be parsed, are never touched.
    """

    if not _is_windows():
        raise OSError("Windows Task Scheduler operations require Windows")
    pythonw = _require_absolute(pythonw_path, "pythonw.exe path")
    removed: list[str] = []
    for name in list_askrex_task_names():
        if task_uses_interpreter(name, pythonw):
            _remove_verified(name)
            removed.append(name)
    return removed


__all__ = [
    "DEFAULT_TASK_NAME",
    "LEGACY_TASK_NAME",
    "SCHTASKS_TASK_ACTION_MAX_CHARS",
    "SCHTASKS_TIMEOUT_SECONDS",
    "StartupTaskError",
    "build_schtasks_create_command",
    "install_scoped_startup",
    "install_startup",
    "is_scoped_task_name",
    "list_askrex_task_names",
    "parse_task_action",
    "query_startup",
    "remove_installation_startup_tasks",
    "remove_scoped_startup",
    "remove_startup",
    "split_windows_command_line",
    "startup_task_name",
    "task_targets_runtime_root",
    "task_uses_interpreter",
]
