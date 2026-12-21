"""Owner-scoped storage for quarantined Forge packages."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path

from rex.file_transactions import (
    atomic_write_text,
    file_transaction,
    is_redirected_path,
    lock_path_for,
)
from rex.identity import validate_user_id
from rex.runtime_paths import users_data_dir

from .candidate import (
    _PART,
    _SHA256,
    MAX_FILES,
    MAX_PACKAGE_BYTES,
    ForgeCandidate,
    ForgeCandidateError,
    _document,
    seal_candidate,
)
from .schema_review import (
    ForgeSchemaExampleReview,
    ForgeSchemaReview,
    check_schema_examples,
    review_schemas,
)
from .source_review import (
    ApprovedPublisherArtifact,
    ForgeDependencyReview,
    ForgeSourceReview,
    PinnedPublisherReview,
    check_dependency_artifacts,
    review_source,
)

_RECORD_VERSION = 1
_MAX_RECORD_BYTES = (MAX_PACKAGE_BYTES * 4 // 3) + (MAX_FILES * 256) + 1024


class ForgeCandidateStore:
    """Persist sealed bytes as data for review with no install or execution path."""

    def __init__(self, *, root: Path | None = None) -> None:
        directory = Path(root) if root is not None else users_data_dir()
        # Canonicalize the parent without following the quarantine root itself.
        self._root = directory.parent.resolve() / directory.name

    @staticmethod
    def _require_direct_path(path: Path) -> None:
        try:
            redirected = is_redirected_path(path)
        except OSError:
            raise ForgeCandidateError("Forge quarantine path is unavailable") from None
        if redirected:
            raise ForgeCandidateError("Forge quarantine path is redirected")

    def _path(self, actor: str, workspace: str, digest: str) -> Path:
        owner = validate_user_id(actor)
        if not _PART.fullmatch(workspace) or not _SHA256.fullmatch(digest):
            raise ForgeCandidateError("Forge quarantine identity is invalid")
        scope = hashlib.sha256(f"{owner}\0{workspace}".encode()).hexdigest()
        # Candidate names are data, never path components. Refuse redirected
        # records and directories inside the canonical user data root.
        path = self._root
        self._require_direct_path(path)
        for component in (owner, "forge", scope, f"candidate-{digest}.json"):
            path = path / component
            self._require_direct_path(path)
        return path

    @staticmethod
    def _read(path: Path, *, owner: str, workspace: str, digest: str) -> ForgeCandidate | None:
        try:
            with path.open("rb") as handle:
                raw = handle.read(_MAX_RECORD_BYTES + 1)
            record = _document(raw, limit=_MAX_RECORD_BYTES)
            if (
                record.keys() != {"version", "capability_id", "proposal_digest", "files"}
                or type(record["version"]) is not int
                or record["version"] != _RECORD_VERSION
                or not isinstance(record["capability_id"], str)
                or not isinstance(record["proposal_digest"], str)
                or not isinstance(record["files"], dict)
                or not 1 <= len(record["files"]) <= MAX_FILES
            ):
                raise ValueError
            files = {
                name: base64.b64decode(data, validate=True)
                for name, data in record["files"].items()
            }
            candidate = seal_candidate(
                files,
                owner_user_id=owner,
                workspace_scope=workspace,
                proposal_digest=record["proposal_digest"],
                expected_capability_id=record["capability_id"],
            )
            if candidate.digest != digest:
                raise ValueError
        except FileNotFoundError:
            return None
        except (OSError, TypeError, ValueError, RecursionError):
            raise ForgeCandidateError("Forge quarantine record is invalid or unreadable") from None
        return candidate

    def save(self, candidate: ForgeCandidate, *, actor_user_id: str, workspace_scope: str) -> None:
        if (candidate.owner_user_id, candidate.workspace_scope) != (actor_user_id, workspace_scope):
            raise PermissionError("Forge quarantine requires the original owner and workspace")
        path = self._path(actor_user_id, workspace_scope, candidate.digest)
        sealed = seal_candidate(
            dict(candidate.files),
            owner_user_id=actor_user_id,
            workspace_scope=workspace_scope,
            proposal_digest=candidate.proposal_digest,
            expected_capability_id=candidate.manifest.capability_id,
        )
        if sealed != candidate:
            raise ForgeCandidateError("Forge candidate does not match its sealed package")
        record = {
            "version": _RECORD_VERSION,
            "capability_id": sealed.manifest.capability_id,
            "proposal_digest": sealed.proposal_digest,
            "files": {name: base64.b64encode(data).decode("ascii") for name, data in sealed.files},
        }
        lock_path = lock_path_for(path)

        def check_write_paths() -> None:
            self._path(actor_user_id, workspace_scope, sealed.digest)
            self._require_direct_path(lock_path)

        try:
            check_write_paths()
            with file_transaction(path):
                check_write_paths()
                current = self.get(
                    sealed.digest, actor_user_id=actor_user_id, workspace_scope=workspace_scope
                )
                if current is None:
                    atomic_write_text(
                        path,
                        json.dumps(record, separators=(",", ":")),
                        before_replace=check_write_paths,
                    )
                    current = self.get(
                        sealed.digest, actor_user_id=actor_user_id, workspace_scope=workspace_scope
                    )
                self._require_direct_path(lock_path)
                if current != sealed:
                    raise ForgeCandidateError("Forge quarantine readback did not match")
        except OSError:
            raise ForgeCandidateError("Forge quarantine record could not be saved") from None

    def get(
        self, digest: str, *, actor_user_id: str, workspace_scope: str
    ) -> ForgeCandidate | None:
        path = self._path(actor_user_id, workspace_scope, digest)
        try:
            before = path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise ForgeCandidateError("Forge quarantine record is unreadable") from None
        if not stat.S_ISREG(before.st_mode):
            raise ForgeCandidateError("Forge quarantine requires a regular record file")
        candidate = self._read(path, owner=actor_user_id, workspace=workspace_scope, digest=digest)
        self._path(actor_user_id, workspace_scope, digest)
        try:
            after = path.lstat()
        except OSError:
            raise ForgeCandidateError("Forge quarantine record changed during readback") from None
        if (
            candidate is None
            or not stat.S_ISREG(after.st_mode)
            or not os.path.samestat(before, after)
            or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
        ):
            raise ForgeCandidateError("Forge quarantine record changed during readback")
        return candidate

    def inspect_source(
        self, digest: str, *, actor_user_id: str, workspace_scope: str
    ) -> ForgeSourceReview | None:
        candidate = self.get(digest, actor_user_id=actor_user_id, workspace_scope=workspace_scope)
        return review_source(candidate) if candidate is not None else None

    def inspect_schemas(
        self, digest: str, *, actor_user_id: str, workspace_scope: str
    ) -> ForgeSchemaReview | None:
        candidate = self.get(digest, actor_user_id=actor_user_id, workspace_scope=workspace_scope)
        return review_schemas(candidate) if candidate is not None else None

    def check_dependency_artifacts(
        self,
        digest: str,
        *,
        actor_user_id: str,
        workspace_scope: str,
        artifacts: Mapping[str, bytes],
        filenames: Mapping[str, str] | None = None,
        approved_publishers: Mapping[str, ApprovedPublisherArtifact] | None = None,
        publisher_review: PinnedPublisherReview | None = None,
    ) -> ForgeDependencyReview | None:
        candidate = self.get(digest, actor_user_id=actor_user_id, workspace_scope=workspace_scope)
        if candidate is None:
            return None
        if publisher_review is not None:
            if approved_publishers is not None:
                raise ForgeCandidateError("Forge dependency review requires one publisher source")
            approved_publishers = publisher_review.for_candidate(candidate.digest)
        return check_dependency_artifacts(
            candidate, artifacts, filenames=filenames, approved_publishers=approved_publishers
        )

    def check_schema_examples(
        self,
        digest: str,
        *,
        actor_user_id: str,
        workspace_scope: str,
        input_json: bytes,
        output_json: bytes,
    ) -> ForgeSchemaExampleReview | None:
        candidate = self.get(digest, actor_user_id=actor_user_id, workspace_scope=workspace_scope)
        if candidate is None:
            return None
        return check_schema_examples(candidate, input_json=input_json, output_json=output_json)
