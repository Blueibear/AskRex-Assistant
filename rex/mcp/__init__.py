"""First-class MCP client support (MCP-01).

Stdio transport, untrusted-metadata normalization into canonical capability
cards, digest-bound owner review and an empty default export set.
Canonical tool execution is blocked until the OS isolation, policy adapter
and per-agent bindings are verified.
"""

from .catalog import (
    DEFAULT_EXPORT_ALLOWLIST,
    McpReviewLedger,
    McpSnapshot,
    ToolReview,
    build_snapshot,
    capability_cards,
    diff_snapshots,
)
from .definition import McpServerDefinition
from .stdio import (
    SUPPORTED_PROTOCOL_VERSIONS,
    McpCancelledError,
    McpError,
    McpProtocolError,
    McpServerError,
    McpStdioClient,
    McpTimeoutError,
    McpUnavailableError,
)

__all__ = [
    "DEFAULT_EXPORT_ALLOWLIST",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "McpCancelledError",
    "McpError",
    "McpProtocolError",
    "McpReviewLedger",
    "McpServerDefinition",
    "McpServerError",
    "McpSnapshot",
    "McpStdioClient",
    "McpTimeoutError",
    "McpUnavailableError",
    "ToolReview",
    "build_snapshot",
    "capability_cards",
    "diff_snapshots",
]
