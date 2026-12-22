"""Versioned storage for disabled, owner-scoped MCP configuration drafts."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from rex.file_transactions import (
    FileLockTimeoutError,
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.identity import validate_user_id
from rex.runtime_paths import users_data_dir as canonical_users_data_dir

from .definition import SERVER_ID_RE, McpServerDefinition, validate_workspace_scope
from .wire import decode_json

_STDIO_VERSION = 1
_LEGACY_HTTP_VERSION = 2
_HTTP_VERSION = 3
_MAX_RECORD_BYTES = 65_536
_MAX_DRAFTS_PER_LIST = 64


class McpStoreError(ValueError):
    """A configuration draft could not be stored or loaded safely."""


class McpDraftConflictError(McpStoreError):
    """The saved draft differs from the one the owner reviewed."""


class McpDraftLimitError(McpStoreError):
    """A workspace cannot accept another draft within its review limit."""


class McpDraftReadbackDenied(PermissionError):
    """A draft was committed before the caller lost readback access."""


class _McpDraftReviewEnded(Exception):
    """The trusted caller retired the review while the store was checking it."""


class McpServerDefinitionStore:
    """Persist disabled drafts without opening a transport or accepting authority."""

    def __init__(self, *, users_data_dir: Path | None = None) -> None:
        self._root = (
            Path(users_data_dir) if users_data_dir is not None else canonical_users_data_dir()
        ).resolve()

    @staticmethod
    def _require_direct_path(path: Path) -> None:
        try:
            redirected = is_redirected_path(path)
        except OSError:
            raise McpStoreError("MCP configuration draft path is unavailable") from None
        if redirected:
            raise McpStoreError("MCP configuration draft path is redirected")

    def _directory(self, owner: str, workspace: str, actor_user_id: str) -> Path:
        owner = validate_user_id(owner)
        if owner != validate_user_id(actor_user_id):
            raise PermissionError("MCP configuration requires the owner")
        workspace = validate_workspace_scope(workspace)
        # The digest keeps case-distinct identities separate on Windows.
        scope = hashlib.sha256(f"{owner}\0{workspace}".encode()).hexdigest()
        directory = self._root
        self._require_direct_path(directory)
        for component in (owner, "mcp", scope):
            directory = directory / component
            self._require_direct_path(directory)
        return directory

    @staticmethod
    def _path(directory: Path, server_id: str) -> Path:
        if not isinstance(server_id, str) or not SERVER_ID_RE.fullmatch(server_id):
            raise ValueError("invalid MCP server id")
        return directory / f"server-{server_id}.json"

    def save(
        self,
        definition: McpServerDefinition,
        *,
        actor_user_id: str,
        workspace_scope: str,
        expected: McpServerDefinition | None = None,
        may_write: Callable[[], bool] | None = None,
        create_only: bool = False,
    ) -> McpServerDefinition:
        if (expected is not None and create_only) or (expected is not None or create_only) != (
            may_write is not None
        ):
            raise ValueError(
                "MCP draft mutation requires a creation or replacement and current access"
            )
        directory = self._directory(definition.owner_user_id, workspace_scope, actor_user_id)
        if definition.workspace_scope != workspace_scope:
            raise PermissionError("MCP configuration requires the current workspace")
        if definition.enabled or definition.args or definition.env:
            raise McpStoreError("only disabled MCP drafts without arguments or env can be stored")

        payload = {
            "version": _STDIO_VERSION if definition.endpoint is None else _HTTP_VERSION,
            "server_id": definition.server_id,
            "owner_user_id": definition.owner_user_id,
            "workspace_scope": definition.workspace_scope,
            "request_timeout_seconds": definition.request_timeout_seconds,
            "max_message_bytes": definition.max_message_bytes,
        }
        if definition.endpoint is None:
            payload.update(command=definition.command, cwd=definition.cwd)
        else:
            payload["endpoint"] = definition.endpoint
            definition = replace(definition, saved_revision=uuid4().hex)
            payload["saved_revision"] = definition.saved_revision
        encoded = json.dumps(payload, sort_keys=True) + "\n"
        if len(encoded.encode()) > _MAX_RECORD_BYTES:
            raise McpStoreError("MCP configuration draft is too large")
        path = self._path(directory, definition.server_id)
        lock_path = lock_path_for(path)
        inventory = directory / "draft-inventory"
        inventory_lock = lock_path_for(inventory)

        def check_write_paths() -> None:
            self._directory(definition.owner_user_id, workspace_scope, actor_user_id)
            self._require_direct_path(path)
            self._require_direct_path(lock_path)
            self._require_direct_path(inventory_lock)

        def require_write_access() -> None:
            if may_write is not None and may_write() is not True:
                raise PermissionError("MCP draft workspace access is unavailable")

        def check_before_replace() -> None:
            check_write_paths()
            require_write_access()

        check_before_replace()
        try:
            with file_transaction(inventory):
                check_write_paths()
                with file_transaction(path):
                    check_before_replace()
                    present = path.exists()
                    if create_only and present:
                        raise McpDraftConflictError("MCP configuration draft already exists")
                    if expected is not None and not expected.matches_saved_revision(
                        self.get(
                            definition.owner_user_id,
                            definition.server_id,
                            actor_user_id=actor_user_id,
                            workspace_scope=workspace_scope,
                            require_current_access=require_write_access,
                        )
                    ):
                        raise McpDraftConflictError("MCP configuration draft changed")
                    if (
                        not present
                        and len(self._draft_names(directory, require_write_access))
                        >= _MAX_DRAFTS_PER_LIST
                    ):
                        raise McpDraftLimitError("MCP draft list has reached the review limit")
                    check_before_replace()
                    atomic_write_text(path, encoded, before_replace=check_before_replace)
                    try:
                        saved = self.get(
                            definition.owner_user_id,
                            definition.server_id,
                            actor_user_id=actor_user_id,
                            workspace_scope=workspace_scope,
                            require_current_access=(
                                require_write_access if may_write is not None else None
                            ),
                        )
                    except PermissionError:
                        raise McpDraftReadbackDenied(
                            "MCP draft readback access ended after save"
                        ) from None
                    check_write_paths()
                    if saved is None or not definition.matches_saved_revision(saved):
                        raise McpStoreError("MCP configuration draft readback did not match")
                    return saved
        except PermissionError:
            raise
        except OSError:
            raise McpStoreError("MCP configuration draft could not be saved") from None

    def get(
        self,
        owner_user_id: str,
        server_id: str,
        *,
        actor_user_id: str,
        workspace_scope: str,
        require_current_access: Callable[[], None] | None = None,
    ) -> McpServerDefinition | None:
        directory = self._directory(owner_user_id, workspace_scope, actor_user_id)
        path = self._path(directory, server_id)
        self._require_direct_path(path)
        if require_current_access is not None:
            require_current_access()
            self._directory(owner_user_id, workspace_scope, actor_user_id)
            self._require_direct_path(path)
            require_current_access()
        definition: McpServerDefinition | None
        try:
            with path.open("rb") as handle:
                raw = handle.read(_MAX_RECORD_BYTES + 1)
            if len(raw) > _MAX_RECORD_BYTES:
                raise ValueError
            payload = decode_json(raw)
            if not isinstance(payload, dict):
                raise ValueError
            version = payload.pop("version", None)
            if (
                type(version) is not int
                or version not in {_STDIO_VERSION, _LEGACY_HTTP_VERSION, _HTTP_VERSION}
                or (version != _STDIO_VERSION) != ("endpoint" in payload)
                or (version != _STDIO_VERSION and not isinstance(payload["endpoint"], str))
                or (version == _HTTP_VERSION) != ("saved_revision" in payload)
                or (version == _HTTP_VERSION and not isinstance(payload["saved_revision"], str))
            ):
                raise ValueError
            draft = McpServerDefinition(**payload, enabled=False, args=(), env={})
            if (draft.owner_user_id, draft.workspace_scope, draft.server_id) != (
                owner_user_id,
                workspace_scope,
                server_id,
            ):
                raise ValueError
            definition = draft
        except FileNotFoundError:
            definition = None
        except (OSError, TypeError, ValueError, RecursionError):
            raise McpStoreError("MCP configuration draft is invalid or unreadable") from None
        # Withhold the definition if its path was redirected while being read.
        self._directory(owner_user_id, workspace_scope, actor_user_id)
        self._require_direct_path(path)
        if require_current_access is not None:
            require_current_access()
        return definition

    def confirms_reviewed_draft(
        self,
        definition: McpServerDefinition,
        *,
        actor_user_id: str,
        is_current_visit: Callable[[], bool],
    ) -> bool:
        """Check a reviewed record and current access under the draft writer lock."""
        owner, workspace, server = (
            definition.owner_user_id,
            definition.workspace_scope,
            definition.server_id,
        )

        def require_visit() -> None:
            if is_current_visit() is not True:
                raise _McpDraftReviewEnded

        try:
            require_visit()
            path = self._path(self._directory(owner, workspace, actor_user_id), server)
            lock_path = lock_path_for(path)
            self._require_direct_path(path)
            self._require_direct_path(lock_path)
            with file_transaction(path, timeout=0):
                self._require_direct_path(lock_path)
                if (
                    not definition.matches_saved_revision(
                        self.get(
                            owner,
                            server,
                            actor_user_id=actor_user_id,
                            workspace_scope=workspace,
                            require_current_access=require_visit,
                        )
                    )
                    or is_current_visit() is not True
                ):
                    return False
                current = self.get(
                    owner,
                    server,
                    actor_user_id=actor_user_id,
                    workspace_scope=workspace,
                    require_current_access=require_visit,
                )
                self._require_direct_path(lock_path)
                return definition.matches_saved_revision(current) and is_current_visit() is True
        except (_McpDraftReviewEnded, FileLockTimeoutError):
            # A review cannot confirm the draft while another writer owns it.
            return False
        except OSError:
            raise McpStoreError("MCP configuration draft could not be checked") from None

    @staticmethod
    def _draft_names(directory: Path, require_access: Callable[[], None]) -> list[str]:
        require_access()
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            return []
        names = []
        with entries as stream:
            for entry in stream:
                require_access()
                name = entry.name
                if name.startswith("server-") and name.endswith(".json"):
                    names.append(name)
                    if len(names) > _MAX_DRAFTS_PER_LIST:
                        break
        return sorted(names)

    def list(
        self,
        owner_user_id: str,
        *,
        actor_user_id: str,
        workspace_scope: str,
        is_current_visit: Callable[[], bool] | None = None,
    ) -> list[McpServerDefinition]:
        def require_visit() -> None:
            if is_current_visit is not None and is_current_visit() is not True:
                raise PermissionError("MCP draft inventory visit ended")

        require_visit()
        directory = self._directory(owner_user_id, workspace_scope, actor_user_id)
        names = self._draft_names(directory, require_visit)
        require_visit()
        if len(names) > _MAX_DRAFTS_PER_LIST:
            raise McpStoreError("MCP draft list exceeds the review limit")
        drafts = []
        for name in names:
            require_visit()
            draft = self.get(
                owner_user_id,
                name.removeprefix("server-").removesuffix(".json"),
                actor_user_id=actor_user_id,
                workspace_scope=workspace_scope,
                require_current_access=require_visit,
            )
            if draft is not None:
                drafts.append(draft)
        self._directory(owner_user_id, workspace_scope, actor_user_id)
        require_visit()
        return drafts
