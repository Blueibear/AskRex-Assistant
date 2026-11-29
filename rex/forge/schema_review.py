"""Inspect Forge's self-contained object schemas without resolving references."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from .candidate import (
    MAX_MANIFEST_BYTES,
    ForgeCandidate,
    ForgeCandidateError,
    _document,
    _json_value,
)

SchemaStatus = Literal["supported", "invalid", "unsupported", "depth_limit"]
ExampleStatus = Literal["matches", "mismatch", "invalid_document", "unreviewable_schema"]
_MAX_DEPTH = 12
_COMMON_KEYS = frozenset({"type", "title", "description"})
_OBJECT_KEYS = frozenset({"properties", "required", "additionalProperties"})
_ARRAY_KEYS = frozenset({"items"})
_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})


@dataclass(frozen=True, slots=True)
class ForgeSchemaReview:
    candidate_digest: str
    input_status: SchemaStatus
    output_status: SchemaStatus


@dataclass(frozen=True, slots=True)
class ForgeSchemaExampleReview:
    candidate_digest: str
    input_status: ExampleStatus
    output_status: ExampleStatus


def _check_schema(schema: object, depth: int = 0) -> SchemaStatus:
    if depth > _MAX_DEPTH:
        return "depth_limit"
    if isinstance(schema, bool):
        return "unsupported"
    if not isinstance(schema, dict):
        return "invalid"
    if schema.keys() - _COMMON_KEYS - _OBJECT_KEYS - _ARRAY_KEYS:
        return "unsupported"
    if any(key in schema and not isinstance(schema[key], str) for key in ("title", "description")):
        return "invalid"
    kind = schema.get("type")
    if "type" not in schema or isinstance(kind, list):
        return "unsupported"
    if not isinstance(kind, str) or kind not in _TYPES:
        return "invalid"
    if (kind != "object" and schema.keys() & _OBJECT_KEYS) or (
        kind != "array" and "items" in schema
    ):
        return "invalid"
    if depth == 0 and kind != "object":
        return "unsupported"
    if kind == "object":
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if (
            not isinstance(properties, dict)
            or not isinstance(required, list)
            or any(not isinstance(key, str) or key not in properties for key in required)
            or len(required) != len(set(required))
        ):
            return "invalid"
        additional = schema.get("additionalProperties", True)
        if not isinstance(additional, bool):
            return "unsupported" if isinstance(additional, dict) else "invalid"
        for child in properties.values():
            status = _check_schema(child, depth + 1)
            if status != "supported":
                return status
    elif kind == "array" and "items" in schema:
        return _check_schema(schema["items"], depth + 1)
    return "supported"


def review_schemas(candidate: ForgeCandidate) -> ForgeSchemaReview:
    """Classify the two sealed documents against a bounded subset of object schemas."""
    files = dict(candidate.files)
    manifest = candidate.manifest
    return ForgeSchemaReview(
        candidate.digest,
        _check_schema(_document(files[manifest.input_schema_file])),
        _check_schema(_document(files[manifest.output_schema_file])),
    )


def _matches(schema: dict[str, Any], value: object) -> bool:
    # The schema was classified before entering this recursion.
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict) or not value.keys() >= set(schema.get("required", ())):
            return False
        properties = schema.get("properties", {})
        return all(
            (
                _matches(properties[key], field)
                if key in properties
                else schema.get("additionalProperties", True)
            )
            for key, field in value.items()
        )
    if kind == "array":
        return isinstance(value, list) and (
            "items" not in schema or all(_matches(schema["items"], item) for item in value)
        )
    if kind in {"integer", "number"}:
        if type(value) is int:
            return True
        return isinstance(value, Decimal) and (
            kind == "number" or value == value.to_integral_value()
        )
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    return kind == "null" and value is None


def _check_example(schema: dict[str, Any], data: bytes) -> ExampleStatus:
    if _check_schema(schema) != "supported":
        return "unreviewable_schema"
    try:
        value = _json_value(data, limit=MAX_MANIFEST_BYTES, exact_numbers=True)
    except ForgeCandidateError:
        return "invalid_document"
    return "matches" if _matches(schema, value) else "mismatch"


def check_schema_examples(
    candidate: ForgeCandidate, *, input_json: bytes, output_json: bytes
) -> ForgeSchemaExampleReview:
    """Check bounded JSON examples without importing candidate code or resolving references."""
    files = dict(candidate.files)
    manifest = candidate.manifest
    return ForgeSchemaExampleReview(
        candidate.digest,
        _check_example(_document(files[manifest.input_schema_file]), input_json),
        _check_example(_document(files[manifest.output_schema_file]), output_json),
    )
