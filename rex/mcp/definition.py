"""Owner- and workspace-scoped MCP server definitions (MCP-01).

A definition describes a local stdio server or an inert Streamable HTTP draft.
Credentials must come from the credential vault by reference. A new definition
is disabled and grants nothing; discovery never authorizes its tools.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from rex.identity import validate_user_id

SERVER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_WORKSPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SECRET_NAME_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|CREDENTIAL|PRIVATE)", re.I)
_SAFE_ENV_NAMES = frozenset({"LANG", "LC_ALL", "LC_CTYPE", "TZ"})
_LOOPBACK_ENDPOINT_RE = re.compile(
    r"https?://(?:127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?(/[A-Za-z0-9._~/-]*)"
)
MAX_ARGS = 32
MAX_ARG_LENGTH = 1024
MAX_ENV = 16


def _absolute(path: str | None, label: str) -> str:
    if not isinstance(path, str) or "\x00" in path or not Path(path).is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    return path


def validate_workspace_scope(workspace: str) -> str:
    if not isinstance(workspace, str) or not _WORKSPACE_RE.fullmatch(workspace):
        raise ValueError("invalid MCP server workspace")
    return workspace


@dataclass(frozen=True, slots=True)
class McpServerDefinition:
    server_id: str
    owner_user_id: str
    command: str | None = None
    workspace_scope: str = field(kw_only=True)
    endpoint: str | None = field(default=None, kw_only=True, repr=False)
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    enabled: bool = False
    request_timeout_seconds: float = 30.0
    max_message_bytes: int = 1_048_576
    saved_revision: str | None = field(default=None, kw_only=True, compare=False, repr=False)

    def matches_saved_revision(self, other: McpServerDefinition | None) -> bool:
        """Compare configuration and the revision assigned by the draft store."""
        return other is not None and self == other and self.saved_revision == other.saved_revision

    @property
    def configuration_health(self) -> Literal["disabled", "configured"]:
        """Configuration alone cannot establish a connection's health."""
        return "configured" if self.enabled else "disabled"

    def __post_init__(self) -> None:
        if not SERVER_ID_RE.fullmatch(self.server_id):
            raise ValueError("invalid MCP server id")
        object.__setattr__(self, "owner_user_id", validate_user_id(self.owner_user_id))
        validate_workspace_scope(self.workspace_scope)
        if type(self.enabled) is not bool:
            raise ValueError("invalid MCP enablement value")
        if self.saved_revision is not None and (
            self.endpoint is None
            or not isinstance(self.saved_revision, str)
            or re.fullmatch(r"[0-9a-f]{32}", self.saved_revision) is None
        ):
            raise ValueError("invalid MCP saved revision")
        if self.endpoint is not None:
            if (
                self.enabled
                or self.command is not None
                or self.cwd is not None
                or self.args
                or self.env
            ):
                raise ValueError(
                    "MCP HTTP drafts must be disabled and cannot use stdio configuration"
                )
            match = (
                _LOOPBACK_ENDPOINT_RE.fullmatch(self.endpoint)
                if isinstance(self.endpoint, str) and len(self.endpoint) <= 512
                else None
            )
            if (
                match is None
                or (match[1] is not None and not 1 <= int(match[1]) <= 65_535)
                or "//" in match[2]
                or {".", ".."}.intersection(match[2].split("/"))
            ):
                raise ValueError("MCP HTTP drafts require a numeric loopback URL with a safe path")
        else:
            command = _absolute(self.command, "MCP server command")
            if Path(command).suffix.lower() in {".bat", ".cmd"}:
                raise ValueError("MCP server command must be an executable, not a batch script")
            object.__setattr__(self, "command", command)
        if self.cwd is not None:
            object.__setattr__(self, "cwd", _absolute(self.cwd, "MCP server working directory"))
        if isinstance(self.args, str):
            raise ValueError("invalid MCP server arguments")
        args = tuple(self.args)
        if len(args) > MAX_ARGS or any(
            not isinstance(arg, str) or len(arg) > MAX_ARG_LENGTH or "\x00" in arg for arg in args
        ):
            raise ValueError("invalid MCP server arguments")
        object.__setattr__(self, "args", args)
        env = dict(self.env)
        if len(env) > MAX_ENV:
            raise ValueError("too many MCP server environment values")
        for name, value in env.items():
            if not _ENV_NAME_RE.fullmatch(name) or not isinstance(value, str) or "\x00" in value:
                raise ValueError("invalid MCP server environment value")
            if _SECRET_NAME_RE.search(name):
                raise ValueError("MCP server definitions must not contain credentials")
            if name not in _SAFE_ENV_NAMES or len(value) > 128:
                raise ValueError("MCP server environment value is not allowlisted")
        object.__setattr__(self, "env", MappingProxyType(env))
        if (
            type(self.request_timeout_seconds) not in {float, int}
            or not 0.1 <= self.request_timeout_seconds <= 300
            or not math.isfinite(self.request_timeout_seconds)
        ):
            raise ValueError("invalid MCP request timeout")
        if (
            type(self.max_message_bytes) is not int
            or not 1024 <= self.max_message_bytes <= 16_777_216
        ):
            raise ValueError("invalid MCP message limit")


__all__ = ["SERVER_ID_RE", "McpServerDefinition", "validate_workspace_scope"]
