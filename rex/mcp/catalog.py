"""Normalize untrusted MCP tool declarations into canonical capability cards.

Rules (ADR-AGENT-RUNTIME-MCP-001):

* Every MCP tool becomes ``mcp:<server>:tool:<name>`` with source
  ``integration``, operation ``mutation`` and risk ``sensitive``. Remote
  annotations such as ``readOnlyHint`` are recorded but never lower local
  classification; only a local reviewer may classify a tool.
* A review binds the full declaration to its owner, workspace, launch
  definition and protocol. Cards stay disabled until a canonical executor exists.
* Removed tools stay listed as unavailable; nothing stale remains executable.
* Descriptions are bounded and treated as data; they are never instructions.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from rex.capabilities.registry import Capability

from .definition import McpServerDefinition
from .wire import MODERN_VERSION

TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
RESOURCE_URI_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[!-~]+")
MAX_DESCRIPTION = 2000
MAX_DECLARATION_BYTES = 131_072
MAX_SCHEMA_BYTES = 32_768
MAX_SCHEMA_DEPTH = 12
_SCHEMA_TYPES = frozenset({"string", "number", "integer", "boolean", "object", "array", "null"})


class McpCatalogError(ValueError):
    """A catalog declaration was rejected (content-free message)."""


def _depth(value: Any, level: int = 0) -> int:
    if level > MAX_SCHEMA_DEPTH:
        return level
    if isinstance(value, dict):
        return max([level, *(_depth(item, level + 1) for item in value.values())])
    if isinstance(value, list):
        return max([level, *(_depth(item, level + 1) for item in value)])
    return level


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _validate_property_declarations(schema: dict[str, Any]) -> None:
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if (
        not isinstance(properties, dict)
        or any(
            not isinstance(key, str) or not isinstance(value, (dict, bool))
            for key, value in properties.items()
        )
        or not isinstance(required, list)
        or any(not isinstance(key, str) for key in required)
        or len(set(required)) != len(required)
    ):
        raise McpCatalogError("MCP tool schema property declarations are invalid")


def _server_binding(definition: McpServerDefinition, protocol_version: str) -> tuple[Any, ...]:
    if definition.endpoint is not None:
        return (
            definition.owner_user_id,
            definition.workspace_scope,
            definition.server_id,
            "streamable_http",
            definition.endpoint,
            protocol_version,
        )
    return (
        definition.owner_user_id,
        definition.workspace_scope,
        definition.server_id,
        definition.command,
        definition.args,
        definition.cwd,
        dict(definition.env),
        protocol_version,
    )


@dataclass(frozen=True, slots=True)
class McpTool:
    server_id: str
    name: str
    description: str
    _input_schema_json: str
    _annotations_json: str
    digest: str
    _output_schema_json: str | None = field(default=None, repr=False)

    @property
    def input_schema(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self._input_schema_json))

    @property
    def annotations(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self._annotations_json))

    @property
    def output_schema(self) -> dict[str, Any] | None:
        if self._output_schema_json is None:
            return None
        return cast(dict[str, Any], json.loads(self._output_schema_json))

    @property
    def capability_id(self) -> str:
        return f"mcp:{self.server_id}:tool:{self.name}"


def validate_tool(
    definition: McpServerDefinition, protocol_version: str, raw: Mapping[str, Any]
) -> McpTool:
    if not isinstance(raw, Mapping):
        raise McpCatalogError("MCP tool declaration is invalid")
    try:
        encoded = _canonical(dict(raw))
    except (TypeError, ValueError, RecursionError):
        raise McpCatalogError("MCP tool declaration is not valid JSON") from None
    if len(encoded) > MAX_DECLARATION_BYTES or _depth(dict(raw)) > MAX_SCHEMA_DEPTH + 1:
        raise McpCatalogError("MCP tool declaration is too large")
    name = raw.get("name")
    if not isinstance(name, str) or not TOOL_NAME_RE.fullmatch(name):
        raise McpCatalogError("MCP tool name is invalid")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise McpCatalogError("MCP tool description is invalid")
    description = " ".join(description.split())[:MAX_DESCRIPTION]
    schema = raw.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise McpCatalogError("MCP tool input schema must be an object schema")
    if len(_canonical(schema).encode()) > MAX_SCHEMA_BYTES or _depth(schema) > MAX_SCHEMA_DEPTH:
        raise McpCatalogError("MCP tool input schema is too large")
    _validate_property_declarations(schema)
    if any(key not in schema.get("properties", {}) for key in schema.get("required", [])):
        raise McpCatalogError("MCP tool requires an undeclared argument")
    output_schema_json = None
    if "outputSchema" in raw:
        output = raw["outputSchema"]
        if not isinstance(output, dict) or (
            protocol_version != MODERN_VERSION and output.get("type") != "object"
        ):
            raise McpCatalogError("MCP tool output schema has an invalid root")
        output_schema_json = _canonical(output)
        if len(output_schema_json) > MAX_SCHEMA_BYTES or _depth(output) > MAX_SCHEMA_DEPTH:
            raise McpCatalogError("MCP tool output schema is too large")
        _validate_property_declarations(output)
    annotations = raw.get("annotations", {})
    if not isinstance(annotations, dict):
        raise McpCatalogError("MCP tool annotations are invalid")
    review_scope = ("mcp-tool-v1", _server_binding(definition, protocol_version), encoded)
    digest = hashlib.sha256(_canonical(review_scope).encode()).hexdigest()
    return McpTool(
        definition.server_id,
        name,
        description,
        _canonical(schema),
        _canonical(annotations),
        digest,
        output_schema_json,
    )


def snapshot_digest(tools: Iterable[McpTool]) -> str:
    """Fingerprint the declaration set, independent of listing order."""
    joined = "\n".join(sorted(f"{tool.name}:{tool.digest}" for tool in tools))
    return hashlib.sha256(joined.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class McpResource:
    """An inert catalog identifier and label. The URI is never dereferenced here."""

    uri: str = field(repr=False)
    name: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class McpSnapshot:
    server_id: str
    owner_user_id: str
    workspace_scope: str
    protocol_version: str
    tools: tuple[McpTool, ...]
    rejected: int
    digest: str
    resources: tuple[McpResource, ...] | None = field(default=None, repr=False)
    prompts: tuple[str, ...] | None = field(default=None, repr=False)


def _resource_entries(raw: Iterable[Mapping[str, Any]]) -> tuple[McpResource, ...]:
    entries: dict[str, McpResource] = {}
    for entry in raw:
        uri, name = entry.get("uri"), entry.get("name")
        if (
            not isinstance(uri, str)
            or len(uri) > 2048
            or not RESOURCE_URI_RE.fullmatch(uri)
            or not isinstance(name, str)
            or not 0 < len(name) <= 256
            or not name.isprintable()
            or not name.strip()
        ):
            raise McpCatalogError("MCP resource identifier or name is invalid")
        if uri in entries:
            raise McpCatalogError("MCP server declared a duplicate resource identifier")
        entries[uri] = McpResource(uri, name)
    return tuple(entries[uri] for uri in sorted(entries))


def _prompt_names(raw: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    names: set[str] = set()
    for entry in raw:
        name = entry.get("name")
        if not isinstance(name, str) or not TOOL_NAME_RE.fullmatch(name):
            raise McpCatalogError("MCP prompt name is invalid")
        if name in names:
            raise McpCatalogError("MCP server declared a duplicate prompt name")
        names.add(name)
    return tuple(sorted(names))


def build_snapshot(
    definition: McpServerDefinition,
    protocol_version: str,
    raw_tools: Iterable[Mapping[str, Any]],
    *,
    raw_resources: Iterable[Mapping[str, Any]] | None = None,
    raw_prompts: Iterable[Mapping[str, Any]] | None = None,
) -> McpSnapshot:
    accepted: dict[str, McpTool] = {}
    seen_names: set[str] = set()
    rejected = 0
    for raw in raw_tools:
        # A malformed declaration cannot make a duplicated tool name unambiguous.
        name = raw.get("name") if isinstance(raw, Mapping) else None
        if isinstance(name, str) and TOOL_NAME_RE.fullmatch(name):
            if name in seen_names:
                raise McpCatalogError("MCP server declared a duplicate tool name")
            seen_names.add(name)
        try:
            tool = validate_tool(definition, protocol_version, raw)
        except McpCatalogError:
            rejected += 1
            continue
        accepted[tool.name] = tool
    tools = tuple(accepted[name] for name in sorted(accepted))
    resources = None if raw_resources is None else _resource_entries(raw_resources)
    prompts = None if raw_prompts is None else _prompt_names(raw_prompts)
    binding: tuple[object, ...] = (
        "mcp-catalog-v1",
        _server_binding(definition, protocol_version),
        snapshot_digest(tools),
    )
    if resources is not None or prompts is not None:
        binding += (
            None if resources is None else tuple((r.uri, r.name) for r in resources),
            prompts,
        )
    return McpSnapshot(
        definition.server_id,
        definition.owner_user_id,
        definition.workspace_scope,
        protocol_version,
        tools,
        rejected,
        hashlib.sha256(_canonical(binding).encode()).hexdigest(),
        resources,
        prompts,
    )


@dataclass(frozen=True, slots=True)
class SnapshotDiff:
    added: tuple[str, ...]
    removed: tuple[str, ...]
    changed: tuple[str, ...]


def _check_snapshot_scope(previous: McpSnapshot | None, current: McpSnapshot) -> None:
    if previous and (previous.owner_user_id, previous.workspace_scope, previous.server_id) != (
        current.owner_user_id,
        current.workspace_scope,
        current.server_id,
    ):
        raise McpCatalogError("MCP catalog snapshots belong to different scopes")


def diff_snapshots(previous: McpSnapshot | None, current: McpSnapshot) -> SnapshotDiff:
    _check_snapshot_scope(previous, current)
    before = {tool.name: tool.digest for tool in previous.tools} if previous else {}
    after = {tool.name: tool.digest for tool in current.tools}
    return SnapshotDiff(
        added=tuple(sorted(after.keys() - before.keys())),
        removed=tuple(sorted(before.keys() - after.keys())),
        changed=tuple(sorted(n for n in after.keys() & before.keys() if after[n] != before[n])),
    )


@dataclass(frozen=True, slots=True)
class ToolReview:
    """An owner's local review of one exact tool declaration digest."""

    tool_name: str
    digest: str
    operation: str = "mutation"
    risk: str = "sensitive"

    def __post_init__(self) -> None:
        if self.operation not in {"read", "mutation"} or self.risk not in {
            "safe",
            "sensitive",
            "prohibited",
        }:
            raise ValueError("invalid MCP tool review")


@dataclass(slots=True)
class McpReviewLedger:
    """Owner reviews keyed by tool name; only an exact digest match applies."""

    reviews: dict[str, ToolReview] = field(default_factory=dict)

    def approve(self, review: ToolReview) -> None:
        self.reviews[review.tool_name] = review

    def for_tool(self, tool: McpTool) -> ToolReview | None:
        review = self.reviews.get(tool.name)
        return review if review is not None and review.digest == tool.digest else None


def _preview_type(schema: object) -> str:
    # The card supports a single type. Keep fields governed by richer schemas
    # visible and leave the exact constraints on the original declaration.
    declared = schema.get("type") if isinstance(schema, dict) else None
    return declared if isinstance(declared, str) and declared in _SCHEMA_TYPES else "any"


def capability_cards(
    snapshot: McpSnapshot,
    reviews: McpReviewLedger,
    *,
    previous: McpSnapshot | None = None,
) -> list[Capability]:
    """Return catalog previews with zero registry execution authority."""
    _check_snapshot_scope(previous, snapshot)
    cards: list[Capability] = []
    for tool in snapshot.tools:
        review = reviews.for_tool(tool)
        schema = tool.input_schema
        output = tool.output_schema or {}
        output_properties = output.get("properties") if output.get("type") == "object" else None
        cards.append(
            Capability(
                name=tool.capability_id,
                description=f"MCP tool {tool.name}",
                input_schema={
                    key: _preview_type(spec) for key, spec in schema.get("properties", {}).items()
                },
                output_schema=(
                    {key: _preview_type(spec) for key, spec in output_properties.items()}
                    if isinstance(output_properties, dict)
                    else {}
                ),
                required_args=tuple(schema.get("required", [])),
                category="MCP",
                source="integration",
                enabled=False,
                health="unknown",
                operation=review.operation if review else "mutation",  # type: ignore[arg-type]
                risk=review.risk if review else "sensitive",  # type: ignore[arg-type]
                verification_supported=False,
                requires_identity=True,
                required_permissions=(f"mcp:{snapshot.server_id}",),
            )
        )
    if previous is not None:
        current = {tool.name for tool in snapshot.tools}
        for tool in previous.tools:
            if tool.name in current:
                continue
            cards.append(
                Capability(
                    name=tool.capability_id,
                    description=f"MCP tool {tool.name}",
                    category="MCP",
                    source="integration",
                    enabled=False,
                    health="unavailable",
                    operation="mutation",
                    risk="sensitive",
                    requires_identity=True,
                    required_permissions=(f"mcp:{snapshot.server_id}",),
                )
            )
    return cards


#: Rex exports no capability over MCP unless an owner explicitly allowlists it.
DEFAULT_EXPORT_ALLOWLIST: frozenset[str] = frozenset()


__all__ = [
    "DEFAULT_EXPORT_ALLOWLIST",
    "McpCatalogError",
    "McpResource",
    "McpReviewLedger",
    "McpSnapshot",
    "McpTool",
    "SnapshotDiff",
    "ToolReview",
    "build_snapshot",
    "capability_cards",
    "diff_snapshots",
    "snapshot_digest",
    "validate_tool",
]
