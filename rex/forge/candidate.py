"""Validate and seal Forge build output as inert, byte-bound review material."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_FILES = 32
MAX_FILE_BYTES = 1_048_576
MAX_PACKAGE_BYTES = 4_194_304
MAX_MANIFEST_BYTES = 32_768
_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}")
_ID = r"^[a-z][a-z0-9_.-]{0,63}$"
_SHA256 = re.compile(r"[0-9a-f]{64}")
ScopeItem = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[ -~]+$")]


class ForgeCandidateError(ValueError):
    """Candidate intake failed before any code was run."""


class RequestedAuthority(BaseModel):
    """Proposed scope for human review. These fields grant no authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capabilities: tuple[ScopeItem, ...] = Field(max_length=32)
    permissions: tuple[ScopeItem, ...] = Field(max_length=32)
    filesystem_scope: tuple[ScopeItem, ...] = Field(max_length=16)
    network_scope: tuple[ScopeItem, ...] = Field(max_length=16)


class CandidateManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    capability_id: str = Field(pattern=_ID)
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$", max_length=32)
    risk: Literal["safe", "sensitive", "prohibited"]
    operation: Literal["read", "mutation"]
    requested_authority: RequestedAuthority
    entrypoint: str = Field(max_length=192)
    input_schema_file: str = Field(max_length=192)
    output_schema_file: str = Field(max_length=192)


@dataclass(frozen=True, slots=True)
class ForgeCandidate:
    owner_user_id: str = field(repr=False)
    workspace_scope: str = field(repr=False)
    proposal_digest: str
    digest: str
    manifest: CandidateManifest = field(repr=False)
    files: tuple[tuple[str, bytes], ...] = field(repr=False)
    status: Literal["quarantined"] = field(default="quarantined", init=False)


def is_portable_package_path(name: str) -> bool:
    """Check a bounded relative package path for Windows and POSIX."""
    if not isinstance(name, str) or len(name) > 192:
        return False
    return all(
        _PART.fullmatch(part) and not part.endswith(".") and not PureWindowsPath(part).is_reserved()
        for part in name.split("/")
    )


def _json_value(data: bytes, *, limit: int, exact_numbers: bool = False) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def reject_constant(_: str) -> None:
        raise ValueError

    if type(data) is not bytes or len(data) > limit:
        raise ForgeCandidateError("Forge manifest or schema exceeds the document limit")
    try:
        doc = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=unique,
            parse_float=Decimal if exact_numbers else float,
            parse_constant=reject_constant,
        )
        if not exact_numbers:
            json.dumps(doc, allow_nan=False)
    except (ValueError, InvalidOperation, RecursionError):
        raise ForgeCandidateError("Forge manifest or schema is invalid JSON") from None
    return doc


def _document(data: bytes, *, limit: int = MAX_MANIFEST_BYTES) -> dict[str, object]:
    doc = _json_value(data, limit=limit)
    if not isinstance(doc, dict):
        raise ForgeCandidateError("Forge manifest or schema must be an object")
    return doc


def seal_candidate(
    files: Mapping[str, bytes],
    *,
    owner_user_id: str,
    workspace_scope: str,
    proposal_digest: str,
    expected_capability_id: str,
) -> ForgeCandidate:
    """Bind a bounded package to a trusted proposal without extracting or importing it."""
    from rex.identity import validate_user_id

    owner = validate_user_id(owner_user_id)
    if not _PART.fullmatch(workspace_scope) or not _SHA256.fullmatch(proposal_digest):
        raise ForgeCandidateError("Forge proposal identity is invalid")
    if not 1 <= len(files) <= MAX_FILES:
        raise ForgeCandidateError("Forge package has an invalid number of files")
    snapshots = tuple(files.items())
    if not 1 <= len(snapshots) <= MAX_FILES:
        raise ForgeCandidateError("Forge package has an invalid number of files")
    total = 0
    seen: set[str] = set()
    directories: dict[str, str] = {}
    for name, data in snapshots:
        if not is_portable_package_path(name):
            raise ForgeCandidateError("Forge package contains an unsafe path")
        normalized = name.casefold()
        if normalized in seen:
            raise ForgeCandidateError("Forge package has colliding paths")
        seen.add(normalized)
        for parent in PurePosixPath(name).parents:
            spelling = parent.as_posix()
            if directories.setdefault(spelling.casefold(), spelling) != spelling:
                raise ForgeCandidateError("Forge package has conflicting directory spelling")
        if type(data) is not bytes or not 0 < len(data) <= MAX_FILE_BYTES:
            raise ForgeCandidateError("Forge package file is empty or exceeds its limit")
        total += len(data)
    if total > MAX_PACKAGE_BYTES:
        raise ForgeCandidateError("Forge package exceeds the total size limit")
    if seen.intersection(directories):
        raise ForgeCandidateError("Forge package has colliding file and directory paths")

    snapshot = tuple(sorted(snapshots))
    content = dict(snapshot)
    try:
        declaration = _document(content["manifest.json"])
        if type(declaration.get("schema_version")) is not int:
            raise ForgeCandidateError("Forge manifest version is invalid")
        manifest = CandidateManifest.model_validate(declaration)
        if manifest.capability_id != expected_capability_id:
            raise ForgeCandidateError("Forge package does not match the requested capability")
        if not manifest.entrypoint.endswith(".py") or manifest.entrypoint not in content:
            raise ForgeCandidateError("Forge package is missing its declared Python entrypoint")
        for schema in (manifest.input_schema_file, manifest.output_schema_file):
            if not schema.endswith(".json") or not _document(content[schema]):
                raise ForgeCandidateError("Forge package schema is missing or empty")
        if not any(name.startswith("tests/test_") and name.endswith(".py") for name in content):
            raise ForgeCandidateError("Forge package has no test source")
        if "README.md" not in content:
            raise ForgeCandidateError("Forge package has no README")
    except (KeyError, ValidationError):
        raise ForgeCandidateError("Forge package manifest or referenced file is invalid") from None

    file_hashes = [(name, hashlib.sha256(data).hexdigest()) for name, data in snapshot]
    binding = json.dumps(
        ["askrex-forge-candidate-v1", owner, workspace_scope, proposal_digest, file_hashes],
        separators=(",", ":"),
    ).encode()
    return ForgeCandidate(
        owner,
        workspace_scope,
        proposal_digest,
        hashlib.sha256(binding).hexdigest(),
        manifest,
        snapshot,
    )
