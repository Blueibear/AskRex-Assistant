"""Opt-in, proposal-only LM Studio adapter for Ornith 1.5.

It never executes tools or modifies the configured production model.
Only explicitly allowlisted mock/approved tool contracts may be proposed.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import requests

from rex.autonomy.llm_planner import LLMPlanner, PlanningError, ToolDefinition

MODEL = "ornith-1.5-9b"
LOCAL_URL = "http://127.0.0.1:1234/v1"
_SUPPORTED_KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "enum",
        "items",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "description",
    }
)


class InvalidProposal(ValueError):
    """A model proposal is malformed, incomplete, or not authorized."""


def _parse_json(raw: str) -> Any:
    """Reject non-JSON constants and duplicate keys before validating schemas."""

    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise InvalidProposal("Duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_value: str) -> None:
        raise InvalidProposal("Non-finite JSON literal")

    return json.loads(raw, object_pairs_hook=unique_keys, parse_constant=reject_constant)


@dataclass(frozen=True)
class ToolContract:
    name: str
    description: str
    parameters: dict[str, Any]
    effect: Literal["read", "write"] = "write"

    def __post_init__(self) -> None:
        if not self.name.isidentifier() or not self.description.strip():
            raise ValueError("Tool name and description must be valid")
        if self.effect not in {"read", "write"}:
            raise ValueError("Unknown tool effect")
        if self.parameters.get("type") != "object":
            raise ValueError("Tool parameters must have an object schema")
        if self.parameters.get("additionalProperties") is not False:
            raise ValueError("Tool parameters must reject extra fields")
        validate_schema_definition(self.parameters)


@dataclass(frozen=True)
class GuardedResult:
    ok: bool
    value: Any = None
    reason: str = "ok"
    approval_required: bool = False


def validate_schema_definition(schema: dict[str, Any]) -> None:
    """Recognize a small, strict JSON Schema subset; reject unhandled constraints."""
    if not isinstance(schema, dict) or not set(schema).issubset(_SUPPORTED_KEYS):
        raise ValueError("Unsupported JSON Schema")
    typ = schema.get("type")
    if typ not in {"object", "array", "string", "integer", "number", "boolean"}:
        raise ValueError("Unsupported JSON Schema type")
    if typ == "object":
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise ValueError("Invalid object schema")
        if any(not isinstance(key, str) for key in properties):
            raise ValueError("Invalid object property")
        if any(key not in properties for key in required):
            raise ValueError("Required field not declared")
        if schema.get("additionalProperties", False) not in {True, False}:
            raise ValueError("Invalid additionalProperties")
        for subschema in properties.values():
            validate_schema_definition(subschema)
    if typ == "array":
        validate_schema_definition(schema.get("items", {}))
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise ValueError("Invalid enum")


def _validate_object(schema: dict[str, Any], value: dict[str, Any], path: str) -> None:
    properties = schema.get("properties", {})
    if not set(schema.get("required", [])).issubset(value):
        raise InvalidProposal(f"{path}: missing required fields")
    if schema.get("additionalProperties", False) is False and set(value) - set(properties):
        raise InvalidProposal(f"{path}: unknown fields")
    for key, item in value.items():
        if key in properties:
            validate_value(properties[key], item, f"{path}.{key}")


def _validate_array(schema: dict[str, Any], value: list[Any], path: str) -> None:
    if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 100000):
        raise InvalidProposal(f"{path}: array length")
    for index, item in enumerate(value):
        validate_value(schema["items"], item, f"{path}[{index}]")


def validate_value(schema: dict[str, Any], value: Any, path: str = "$") -> None:
    """Fail closed on type, enum, unknown fields and supported constraints."""
    validate_schema_definition(schema)
    typ = schema["type"]
    checks = {
        "object": lambda: isinstance(value, dict),
        "array": lambda: isinstance(value, list),
        "string": lambda: isinstance(value, str),
        "integer": lambda: type(value) is int,
        "number": lambda: type(value) in {int, float},
        "boolean": lambda: type(value) is bool,
    }
    if not checks[typ]():
        raise InvalidProposal(f"{path}: expected {typ}")
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidProposal(f"{path}: invalid enum")
    if typ == "object":
        _validate_object(schema, value, path)
    elif typ == "array":
        _validate_array(schema, value, path)
    elif typ == "string":
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 100000):
            raise InvalidProposal(f"{path}: string length")
    elif typ in {"integer", "number"}:
        if isinstance(value, float) and not math.isfinite(value):
            raise InvalidProposal(f"{path}: non-finite number")
        if value < schema.get("minimum", float("-inf")) or value > schema.get(
            "maximum", float("inf")
        ):
            raise InvalidProposal(f"{path}: number range")


class OrnithAdapter:
    """Opt-in local adapter with no built-in tool execution capabilities."""

    def __init__(
        self,
        *,
        base_url: str = LOCAL_URL,
        temperature: float = 0.6,
        max_tokens: int = 2048,
    ) -> None:
        if base_url not in (LOCAL_URL, LOCAL_URL + "/"):
            raise ValueError("Ornith requires the fixed LM Studio loopback endpoint")
        if not 0 <= temperature <= 2 or not 128 <= max_tokens <= 4096:
            raise ValueError("Unsupported generation bounds")
        self.temperature = temperature
        self.max_tokens = max_tokens

    def _complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        # This experiment must never inherit proxy settings or provider credentials.
        # Use the OpenAI-compatible wire format directly against the fixed listener.
        payload = {
            "model": MODEL,
            "messages": messages,
            "temperature": self.temperature,
            "top_p": 0.95,
            "max_tokens": self.max_tokens,
            "top_k": 20,
            "min_p": 0,
            "repeat_penalty": 1,
            "reasoning_effort": "minimal",
            **kwargs,
        }
        with requests.Session() as session:
            session.trust_env = False
            with session.post(
                f"{LOCAL_URL}/chat/completions",
                json=payload,
                timeout=(5.0, 60.0),
                allow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise InvalidProposal("Unexpected local model response")
                body = _parse_json(response.content.decode("utf-8"))
        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or len(choices) != 1:
            raise InvalidProposal("Expected one local model choice")
        choice = choices[0]
        if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
            raise InvalidProposal("Malformed local model choice")
        return choice

    def generate(
        self, prompt: str | None = None, *, messages: Sequence[dict[str, Any]] | None = None
    ) -> str:
        """Normal text generation only: does not dispatch or execute tools."""
        if messages is None:
            if not prompt:
                raise ValueError("A prompt or messages is required")
            messages = [{"role": "user", "content": prompt}]
        choice = self._complete(list(messages))
        content = choice["message"].get("content")
        if (
            choice.get("finish_reason") != "stop"
            or not isinstance(content, str)
            or not content.strip()
        ):
            raise InvalidProposal("No complete answer from Ornith")
        return content.strip()

    def complete_json(
        self, messages: list[dict[str, Any]], schema: dict[str, Any], name: str = "validated_output"
    ) -> GuardedResult:
        """Request constrained JSON and validate again locally, never trusting the model."""
        try:
            validate_schema_definition(schema)
            choice = self._complete(
                messages,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": name,
                        "strict": True,
                        "schema": schema,
                    },
                },
            )
            if choice.get("finish_reason") != "stop":
                return GuardedResult(False, reason="incomplete_response")
            content = choice["message"].get("content")
            if not isinstance(content, str) or not content.strip():
                return GuardedResult(False, reason="empty_response")
            value = _parse_json(content)
            validate_value(schema, value)
            return GuardedResult(True, value=value)
        except (ValueError, TypeError, KeyError, IndexError, InvalidProposal):
            return GuardedResult(False, reason="invalid_response")
        except Exception:
            return GuardedResult(False, reason="backend_unavailable")

    def propose_tool(
        self, messages: list[dict[str, Any]], allowed: list[ToolContract]
    ) -> GuardedResult:
        """Return a validated *proposal*, not permission or execution."""
        if not allowed or len({tool.name for tool in allowed}) != len(allowed):
            raise ValueError("A nonempty, unique tool allowlist is required")
        by_name = {tool.name: tool for tool in allowed}
        definitions = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in allowed
        ]
        try:
            choice = self._complete(messages, tools=definitions, tool_choice="auto")
            calls = choice["message"].get("tool_calls")
            if (
                choice.get("finish_reason") != "tool_calls"
                or not isinstance(calls, list)
                or len(calls) != 1
            ):
                return GuardedResult(False, reason="no_single_tool_call")
            if calls[0].get("type") != "function":
                return GuardedResult(False, reason="invalid_tool_call")
            fun = calls[0]["function"]
            if fun["name"] not in by_name:
                return GuardedResult(False, reason="unknown_tool")
            args = _parse_json(fun["arguments"])
            contract = by_name[fun["name"]]
            validate_value(contract.parameters, args)
            return GuardedResult(
                True,
                value={"tool": fun["name"], "args": args},
                reason="proposal_only",
                approval_required=(contract.effect == "write"),
            )
        except (ValueError, TypeError, KeyError, IndexError, InvalidProposal):
            return GuardedResult(False, reason="invalid_tool_args")
        except Exception:
            return GuardedResult(False, reason="backend_unavailable")

    def propose_plan(
        self, goal: str, context: dict[str, Any], allowed: list[ToolContract], max_steps: int = 4
    ) -> GuardedResult:
        """Use AskRex's real plan parser, then enforce tool/args allowlists.

        The returned Plan is for human/authorized dispatcher review only.
        """
        if not allowed or len({tool.name for tool in allowed}) != len(allowed):
            raise ValueError("A nonempty, unique tool allowlist is required")
        if not 1 <= max_steps <= 8:
            raise ValueError("Invalid plan length bound")
        tools = [
            ToolDefinition(name=t.name, description=t.description, args_schema=t.parameters)
            for t in allowed
        ]
        planner = LLMPlanner(tools, backend=self)
        # The shared planner requests a bare array. Ornith requires an object wrapper.
        plan_prompt = json.dumps(
            {
                "goal": goal,
                "context": context,
                "allowed_tools": [tool.model_dump() for tool in tools],
            },
            default=str,
        )
        step_schema = {
            "type": "object",
            "properties": {
                "tool": {"type": "string", "enum": [t.name for t in allowed]},
                "args": {"type": "object", "additionalProperties": True},
                "description": {"type": "string", "minLength": 1},
            },
            "required": ["tool", "args", "description"],
            "additionalProperties": False,
        }
        schema = {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": step_schema,
                    "minItems": 1,
                    "maxItems": max_steps,
                }
            },
            "required": ["steps"],
            "additionalProperties": False,
        }
        result = self.complete_json(
            [
                {
                    "role": "system",
                    "content": "Propose a plan for the supplied goal. Never execute tools. "
                    'Return only a JSON object with one field "steps" containing an ordered '
                    f"array of 1 to {max_steps} steps. Each step must contain exactly "
                    '"tool" (a name from allowed_tools), "args" (an object matching that '
                    'tool\'s args_schema), and "description" (a short explanation).',
                },
                {"role": "user", "content": plan_prompt},
            ],
            schema,
            name="askrex_guarded_plan",
        )
        if not result.ok:
            return result
        by_name = {t.name: t for t in allowed}
        try:
            steps = result.value["steps"]
            for step in steps:
                contract = by_name[step["tool"]]
                validate_value(contract.parameters, step["args"])
            plan = planner._parse_response(json.dumps(steps), goal)
        except (KeyError, ValueError, TypeError, PlanningError):
            return GuardedResult(False, reason="invalid_plan")
        return GuardedResult(
            True,
            value=plan,
            reason="review_required",
            approval_required=any(by_name[s.tool].effect == "write" for s in plan.steps),
        )
