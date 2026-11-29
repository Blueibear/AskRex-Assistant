"""Shared JSON-RPC framing for the MCP client transports."""

from __future__ import annotations

import json
import math
from typing import Any

MODERN_VERSION = "2026-07-28"
CLIENT_INFO = {"name": "askrex", "version": "1"}


def modern_params(params: dict[str, Any]) -> dict[str, Any]:
    return {
        **params,
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": {},
        },
    }


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite_json(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON value")
    return number


def decode_json(data: bytes) -> Any:
    """Decode canonical MCP JSON without duplicate keys or non-finite numbers."""
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_float=_finite_json,
        parse_constant=_finite_json,
    )


def decode_message(data: bytes) -> dict[str, Any]:
    try:
        message = decode_json(data)
    except (ValueError, RecursionError):
        raise ValueError("MCP server sent malformed JSON") from None
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise ValueError("MCP server sent a non JSON-RPC message")
    return message
