"""Owner-scoped, atomic persistence for AgentDefinition records."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from fnmatch import fnmatch
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from rex.file_transactions import (
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.identity import validate_user_id
from rex.runtime_paths import users_data_dir as canonical_users_data_dir

from .definition import AgentDefinition, AgentDefinitionValidationError, _require_identifier
from .lifecycle import AgentLifecycle, transition

if TYPE_CHECKING:
    from rex.procedural_memory import ProcedureRecord


ACTIVE_PROCEDURE_REVIEW = "active_procedure_review"


def _encode_definition(definition: AgentDefinition) -> str:
    return definition.to_json() + "\n"


def definition_revision(definition: AgentDefinition) -> str:
    """Return a digest of the complete canonical record for an owner editor."""
    return sha256(_encode_definition(definition).encode("utf-8")).hexdigest()


def activation_review_digest(
    revision: str, workspace_revision: str, procedures: tuple[ProcedureRecord, ...] = ()
) -> str:
    """Bind confirmation to the definition, workspace grant and exact linked records."""
    if not procedures:
        evidence = f"rex.agent.activation/1:{revision}:{workspace_revision}"
        return sha256(evidence.encode("utf-8")).hexdigest()
    return _procedure_review_digest(
        "rex.agent.activation/2", revision, workspace_revision, procedures
    )


def approval_review_digest(
    revision: str, workspace_revision: str, procedures: tuple[ProcedureRecord, ...]
) -> str:
    """Bind Approve or Reapprove to the exact reviewed private records."""
    return _procedure_review_digest(
        "rex.agent.approval/1", revision, workspace_revision, procedures
    )


def _procedure_review_digest(
    domain: str, revision: str, workspace_revision: str, procedures: tuple[ProcedureRecord, ...]
) -> str:
    evidence = json.dumps(
        [domain, revision, workspace_revision, [record.model_dump_json() for record in procedures]],
        separators=(",", ":"),
    )
    return sha256(evidence.encode("utf-8")).hexdigest()


def procedure_context_revision(procedures: tuple[ProcedureRecord, ...]) -> str:
    """Identify the exact linked context records reviewed for an active definition."""
    evidence = json.dumps(
        ["rex.agent.procedure-context/1", [record.model_dump_json() for record in procedures]],
        separators=(",", ":"),
    )
    return sha256(evidence.encode("utf-8")).hexdigest()


def _file_revision(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat(follow_symlinks=False)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class AgentStoreCorruptRecordError(ValueError):
    """Raised when a persisted AgentDefinition cannot be trusted."""


class AgentDraftConflictError(ValueError):
    """Raised when a draft no longer matches the editor's snapshot."""


class AgentDraftValidationError(ValueError):
    """Raised when the exact draft cannot pass current reference checks."""


class AgentDefinitionStore:
    """Persist independent agent records under each owner's private data root."""

    def __init__(self, *, users_data_dir: Path | None = None) -> None:
        self._users_data_dir = (
            Path(users_data_dir) if users_data_dir is not None else canonical_users_data_dir()
        )

    @staticmethod
    def _require_owner(owner_user_id: str, actor_user_id: str) -> str:
        owner = validate_user_id(owner_user_id)
        actor = validate_user_id(actor_user_id)
        if owner != actor:
            raise PermissionError("owner authorization required")
        return owner

    def path_for(self, owner_user_id: str, agent_id: str) -> Path:
        owner = validate_user_id(owner_user_id)
        identifier = _require_identifier(agent_id, "agent_id")
        return self._users_data_dir / owner / "agents" / f"{identifier}.json"

    def _check_path(self, path: Path) -> None:
        current = self._users_data_dir
        paths = [current]
        for part in path.relative_to(current).parts:
            current = current / part
            paths.append(current)
        try:
            redirected = any(is_redirected_path(entry) for entry in paths)
        except OSError:
            raise AgentStoreCorruptRecordError("agent definition storage is unavailable") from None
        if redirected:
            raise AgentStoreCorruptRecordError("agent definition storage is redirected")

    def save(self, definition: AgentDefinition, *, actor_user_id: str) -> AgentDefinition:
        return self._save(definition, actor_user_id=actor_user_id)

    def save_draft(
        self,
        definition: AgentDefinition,
        *,
        actor_user_id: str,
        expected_revision: str | None,
        authorize: Callable[[], bool] | None = None,
        validate_previous: Callable[[AgentDefinition], bool] | None = None,
    ) -> AgentDefinition:
        """Create with no revision, or edit the matching draft in its original workspace."""
        if not isinstance(definition, AgentDefinition):
            raise TypeError("definition must be an AgentDefinition")
        if definition.lifecycle_status is not AgentLifecycle.DRAFT:
            raise AgentDraftConflictError("only agent drafts can be saved by the editor")
        return self._save(
            definition,
            actor_user_id=actor_user_id,
            expected_status=AgentLifecycle.DRAFT,
            expected_revision=expected_revision,
            authorize=authorize,
            validate_previous=validate_previous,
        )

    def save_draft_copy(
        self,
        source: AgentDefinition,
        draft: AgentDefinition,
        *,
        actor_user_id: str,
        authorize: Callable[[], bool],
    ) -> AgentDefinition:
        """Create an inert copy only while its reviewed source is still current."""
        owner = self._require_owner(source.owner_user_id, actor_user_id)
        self._require_owner(draft.owner_user_id, actor_user_id)
        source_path = self.path_for(owner, source.agent_id)
        draft_path = self.path_for(owner, draft.agent_id)
        if (
            source_path == draft_path
            or source.workspace_scope != draft.workspace_scope
            or source.lifecycle_status is AgentLifecycle.ARCHIVED
        ):
            raise AgentDraftConflictError("agent draft copy or access changed")

        # Follow the same lock order for concurrent copies with overlapping paths.
        try:
            with ExitStack() as locks:
                for path in sorted((source_path, draft_path)):
                    if not authorize():
                        raise AgentDraftConflictError("agent draft copy access changed")
                    self._check_path(path)
                    self._check_path(lock_path_for(path))
                    locks.enter_context(file_transaction(path))
                self.require_current_definition(
                    source, actor_user_id=actor_user_id, authorize=authorize
                )
                return self.save_draft(
                    draft, actor_user_id=actor_user_id, expected_revision=None, authorize=authorize
                )
        except OSError:
            raise AgentStoreCorruptRecordError("agent draft copy could not be saved") from None

    def archive_draft(
        self,
        draft: AgentDefinition,
        *,
        actor_user_id: str,
        authorize: Callable[[], bool],
    ) -> AgentDefinition:
        """Archive an exact saved draft while retaining its private definition."""
        if draft.lifecycle_status is not AgentLifecycle.DRAFT:
            raise AgentDraftConflictError("only agent drafts can be archived by the editor")
        return self._save(
            replace(
                draft,
                lifecycle_status=transition(draft.lifecycle_status, AgentLifecycle.ARCHIVED),
                updated_at=datetime.now(UTC),
            ),
            actor_user_id=actor_user_id,
            expected_status=AgentLifecycle.DRAFT,
            expected_revision=definition_revision(draft),
            authorize=authorize,
        )

    def validate_draft(
        self,
        draft: AgentDefinition,
        *,
        actor_user_id: str,
        authorize: Callable[[], bool],
        references_resolve: Callable[[AgentDefinition], bool],
    ) -> AgentDefinition:
        """Persist validation of this exact draft without granting execution authority."""
        return self._advance_review(
            draft,
            actor_user_id=actor_user_id,
            authorize=authorize,
            references_resolve=references_resolve,
            expected_status=AgentLifecycle.DRAFT,
            target_status=AgentLifecycle.VALIDATED,
        )

    def approve_reviewed_definition(
        self,
        draft: AgentDefinition,
        *,
        actor_user_id: str,
        confirmed_revision: str,
        authorize: Callable[[], bool],
        references_resolve: Callable[[AgentDefinition], bool],
    ) -> AgentDefinition:
        """Record a fresh owner decision for an exact validated or revoked revision."""
        source = draft.lifecycle_status
        if source not in {AgentLifecycle.VALIDATED, AgentLifecycle.REVOKED} or (
            definition_revision(draft) != confirmed_revision
        ):
            raise AgentDraftConflictError("agent approval revision or lifecycle changed")
        return self._advance_review(
            draft,
            actor_user_id=actor_user_id,
            authorize=authorize,
            references_resolve=references_resolve,
            expected_status=source,
            target_status=AgentLifecycle.APPROVED,
            new_approval=source is AgentLifecycle.REVOKED,
        )

    def _advance_review(
        self,
        draft: AgentDefinition,
        *,
        actor_user_id: str,
        authorize: Callable[[], bool],
        references_resolve: Callable[[AgentDefinition], bool],
        expected_status: AgentLifecycle,
        target_status: AgentLifecycle,
        new_approval: bool = False,
        reviewed_procedure_revision: str | None = None,
    ) -> AgentDefinition:
        if draft.lifecycle_status is not expected_status:
            raise AgentDraftConflictError("agent draft lifecycle changed")
        provenance = draft.provenance
        if reviewed_procedure_revision is not None:
            provenance = {**provenance, ACTIVE_PROCEDURE_REVIEW: reviewed_procedure_revision}
        return self._save(
            replace(
                draft,
                provenance=provenance,
                lifecycle_status=transition(
                    draft.lifecycle_status, target_status, new_approval=new_approval
                ),
                updated_at=datetime.now(UTC),
            ),
            actor_user_id=actor_user_id,
            expected_status=expected_status,
            expected_revision=definition_revision(draft),
            authorize=authorize,
            validate_previous=references_resolve,
        )

    def activate_confirmed_definition(
        self,
        draft: AgentDefinition,
        *,
        actor_user_id: str,
        confirmed_revision: str,
        authorize: Callable[[], bool],
        ready_to_activate: Callable[[AgentDefinition], bool],
        reviewed_procedures: tuple[ProcedureRecord, ...] = (),
    ) -> AgentDefinition:
        """Activate or resume the exact revision confirmed by trusted Core ingress."""
        source = draft.lifecycle_status
        if source not in {AgentLifecycle.APPROVED, AgentLifecycle.PAUSED} or (
            definition_revision(draft) != confirmed_revision
        ):
            raise AgentDraftConflictError("agent activation revision or lifecycle changed")
        return self._advance_review(
            draft,
            actor_user_id=actor_user_id,
            authorize=authorize,
            references_resolve=ready_to_activate,
            expected_status=source,
            target_status=AgentLifecycle.ACTIVE,
            reviewed_procedure_revision=(
                procedure_context_revision(reviewed_procedures) if reviewed_procedures else None
            ),
        )

    def restrict_definition(
        self,
        definition: AgentDefinition,
        *,
        actor_user_id: str,
        confirmed_revision: str,
        target_status: AgentLifecycle,
        authorize: Callable[[], bool],
    ) -> AgentDefinition:
        """Reduce authority on the exact owner-confirmed revision."""
        source = definition.lifecycle_status
        if definition_revision(definition) != confirmed_revision or not (
            (target_status is AgentLifecycle.PAUSED and source is AgentLifecycle.ACTIVE)
            or (
                target_status is AgentLifecycle.REVOKED
                and source
                in (AgentLifecycle.APPROVED, AgentLifecycle.ACTIVE, AgentLifecycle.PAUSED)
            )
        ):
            raise AgentDraftConflictError("agent restriction revision or lifecycle changed")
        return self._save(
            replace(
                definition,
                lifecycle_status=transition(source, target_status),
                updated_at=datetime.now(UTC),
            ),
            actor_user_id=actor_user_id,
            expected_status=source,
            expected_revision=confirmed_revision,
            authorize=authorize,
        )

    def withdraw_private_memory(
        self,
        definition: AgentDefinition,
        *,
        actor_user_id: str,
        confirmed_revision: str,
        authorize: Callable[[], bool],
    ) -> AgentDefinition:
        """Remove private memory access from an exact approved-or-later revision.

        Withdrawal only narrows authority, so the lifecycle state is preserved. The
        new revision no longer matches running turns, which therefore stop, and a
        later resume or reapproval confirms the narrowed revision.
        """
        source = definition.lifecycle_status
        if (
            definition_revision(definition) != confirmed_revision
            or source
            not in (
                AgentLifecycle.APPROVED,
                AgentLifecycle.ACTIVE,
                AgentLifecycle.PAUSED,
                AgentLifecycle.REVOKED,
            )
            or definition.memory_policy != {"read_private_workspace": True}
            or definition.memory_policy["read_private_workspace"] is not True
        ):
            raise AgentDraftConflictError("agent private memory revision or setting changed")
        return self._save(
            replace(definition, memory_policy={}, updated_at=datetime.now(UTC)),
            actor_user_id=actor_user_id,
            expected_status=source,
            expected_revision=confirmed_revision,
            authorize=authorize,
        )

    def require_current_draft(
        self,
        draft: AgentDefinition,
        *,
        actor_user_id: str,
        authorize: Callable[[], bool],
    ) -> None:
        """Check an exact draft revision under the writer's lock."""
        if draft.lifecycle_status not in {
            AgentLifecycle.DRAFT,
            AgentLifecycle.VALIDATED,
            AgentLifecycle.APPROVED,
        }:
            raise AgentDraftConflictError("agent draft lifecycle changed")
        self.require_current_definition(draft, actor_user_id=actor_user_id, authorize=authorize)

    def require_current_definition(
        self,
        definition: AgentDefinition,
        *,
        actor_user_id: str,
        authorize: Callable[[], bool],
    ) -> None:
        """Check the exact owner-scoped definition under the writer's lock."""
        owner = self._require_owner(definition.owner_user_id, actor_user_id)
        path = self.path_for(owner, definition.agent_id)
        lock_path = lock_path_for(path)

        def require_access() -> None:
            if not authorize():
                raise AgentDraftConflictError("agent draft access changed")

        require_access()
        self._check_path(path)
        self._check_path(lock_path)
        try:
            with file_transaction(path):
                self._check_path(lock_path)
                require_access()
                current = self.get(
                    owner,
                    definition.agent_id,
                    actor_user_id=actor_user_id,
                    require_current_access=require_access,
                )
                if (
                    current is None
                    or _encode_definition(current) != _encode_definition(definition)
                    or not authorize()
                ):
                    raise AgentDraftConflictError("agent draft or access changed")
                self._check_path(path)
                self._check_path(lock_path)
        except OSError:
            raise AgentStoreCorruptRecordError("agent draft could not be checked") from None

    def require_active_revision(
        self,
        agent_id: str,
        *,
        actor_user_id: str,
        workspace_scope: str,
        expected_revision: str,
        authorize: Callable[[], bool],
        revision_of: Callable[[AgentDefinition], str] = definition_revision,
    ) -> AgentDefinition:
        """Return the active definition after checking the exact monitor binding."""
        owner = validate_user_id(actor_user_id)
        path = self.path_for(owner, agent_id)

        def require_access() -> None:
            if not authorize():
                raise AgentDraftConflictError("agent monitor access changed")

        require_access()
        self._check_path(path)
        # Consent writes can check the definition while holding their own lock.
        # Recheck the atomic file identity after authorization without nesting locks.
        try:
            before = _file_revision(path)
            current = self.get(
                owner,
                agent_id,
                actor_user_id=owner,
                require_current_access=require_access,
            )
            if (
                current is None
                or current.lifecycle_status is not AgentLifecycle.ACTIVE
                or current.workspace_scope != workspace_scope
                or revision_of(current) != expected_revision
                or _file_revision(path) != before
            ):
                raise AgentDraftConflictError("agent monitor definition changed")
            self._check_path(path)
        except FileNotFoundError:
            raise AgentDraftConflictError("agent monitor definition changed") from None
        except OSError:
            raise AgentStoreCorruptRecordError(
                "agent monitor definition could not be checked"
            ) from None
        return current

    def _save(
        self,
        definition: AgentDefinition,
        *,
        actor_user_id: str,
        expected_status: AgentLifecycle | None = None,
        expected_revision: str | None = None,
        authorize: Callable[[], bool] | None = None,
        validate_previous: Callable[[AgentDefinition], bool] | None = None,
    ) -> AgentDefinition:
        if not isinstance(definition, AgentDefinition):
            raise TypeError("definition must be an AgentDefinition")
        owner = self._require_owner(definition.owner_user_id, actor_user_id)
        agent_id = definition.agent_id
        path = self.path_for(owner, agent_id)
        lock_path = lock_path_for(path)

        def require_write_access() -> None:
            if authorize is not None and not authorize():
                raise AgentDraftConflictError("agent draft access changed")

        def require_readback_access() -> None:
            if authorize is not None and not authorize():
                raise AgentStoreCorruptRecordError("agent definition readback access changed")

        def check_write_paths() -> None:
            require_write_access()
            self._check_path(path)
            self._check_path(lock_path)

        encoded = _encode_definition(definition)
        check_write_paths()
        try:
            with file_transaction(path):
                check_write_paths()
                previous = None
                if expected_status is not None:
                    previous = self.get(
                        owner,
                        agent_id,
                        actor_user_id=actor_user_id,
                        require_current_access=require_write_access,
                    )
                    require_write_access()
                    current_revision = (
                        definition_revision(previous) if previous is not None else None
                    )
                    if current_revision != expected_revision:
                        raise AgentDraftConflictError("agent draft revision changed")
                    if previous is not None and (
                        previous.lifecycle_status is not expected_status
                        or previous.workspace_scope != definition.workspace_scope
                    ):
                        raise AgentDraftConflictError(
                            "agent draft is no longer editable in this workspace"
                        )

                def before_replace() -> None:
                    if validate_previous is not None:
                        check_write_paths()
                        if previous is None or not validate_previous(previous):
                            raise AgentDraftValidationError(
                                "agent draft references are unavailable"
                            )
                    check_write_paths()
                    require_write_access()

                atomic_write_text(path, encoded, before_replace=before_replace)
                saved = self.get(
                    owner,
                    agent_id,
                    actor_user_id=actor_user_id,
                    require_current_access=require_readback_access,
                )
                self._check_path(lock_path)
                require_readback_access()
                if saved is None or _encode_definition(saved) != encoded:
                    raise AgentStoreCorruptRecordError("agent definition readback did not match")
        except OSError:
            raise AgentStoreCorruptRecordError("agent definition could not be saved") from None
        return definition

    def get(
        self,
        owner_user_id: str,
        agent_id: str,
        *,
        actor_user_id: str,
        require_current_access: Callable[[], None] | None = None,
    ) -> AgentDefinition | None:
        owner = self._require_owner(owner_user_id, actor_user_id)
        path = self.path_for(owner, agent_id)
        self._check_path(path)
        if require_current_access is not None:
            require_current_access()
        try:
            text = path.read_text(encoding="utf-8")
            self._check_path(path)
            payload = json.loads(text)
            definition = AgentDefinition.from_dict(payload)
        except FileNotFoundError:
            self._check_path(path)
            if require_current_access is not None:
                require_current_access()
            return None
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            AgentDefinitionValidationError,
            TypeError,
        ) as exc:
            if require_current_access is not None:
                require_current_access()
            raise AgentStoreCorruptRecordError("agent definition record is unreadable") from exc
        if require_current_access is not None:
            require_current_access()
        if definition.owner_user_id != owner or definition.agent_id != agent_id:
            raise AgentStoreCorruptRecordError("agent definition record has invalid ownership")
        return definition

    def list(
        self,
        owner_user_id: str,
        *,
        actor_user_id: str,
        require_current_access: Callable[[], None] | None = None,
    ) -> list[AgentDefinition]:
        owner = self._require_owner(owner_user_id, actor_user_id)
        directory = self._users_data_dir / owner / "agents"
        self._check_path(directory)
        if require_current_access is not None:
            require_current_access()
        paths: list[Path] = []
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            pass
        else:
            with entries as stream:
                if require_current_access is not None:
                    require_current_access()
                for entry in stream:
                    if require_current_access is not None:
                        require_current_access()
                    if fnmatch(entry.name, "*.json"):
                        paths.append(directory / entry.name)
        self._check_path(directory)
        if require_current_access is not None:
            require_current_access()
        paths.sort()
        definitions: list[AgentDefinition] = []
        for path in paths:
            try:
                definition = self.get(
                    owner,
                    path.stem,
                    actor_user_id=owner,
                    require_current_access=require_current_access,
                )
            except AgentDefinitionValidationError as exc:
                raise AgentStoreCorruptRecordError(
                    "agent definition record has an invalid path"
                ) from exc
            if definition is not None:
                definitions.append(definition)
        self._check_path(directory)
        if require_current_access is not None:
            require_current_access()
        return definitions
