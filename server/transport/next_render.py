"""A read's continuation (`read_envelope.NextCall`) as the connection that asked can
call it.

HTTP names the op: `{op, arguments}`. MCP names a tool, resolved from the registry and
never taken from the call: the op's own tool when the listing carries it, else
`loom_op` with the op inside when `loom_op` routes it there. A continuation the
connection cannot reach (an unknown op, an op hidden from MCP, a write on a read-only
connection, a tool the listing neither carries nor routes) renders as nothing: the reply
drops its `next` and the cut keeps its counts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from server.core.read_envelope import NextCall
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_op
from server.transport.mcp_op import LOOM_OP_TOOL_NAME


@dataclass(frozen=True)
class Listing:
    """What a connection can call."""

    transport: Literal["http", "mcp"]
    # The tool names this connection lists; empty on HTTP.
    tools: frozenset[str]
    # Whether `loom_op` routes write ops here (`mcp_op.routes_writes`).
    writes: bool


def render_next(call: NextCall, listing: Listing) -> dict[str, Any] | None:
    """`call` as `listing` calls it, or None when the connection cannot reach it."""
    op = OPERATIONS_BY_NAME.get(call.op)
    if op is None or (listing.transport == "mcp" and mcp_op.is_hidden(op.name)):
        return None
    if listing.transport == "http":
        return {"op": call.op, "arguments": call.arguments}
    if op.mcp_tool_name in listing.tools:
        return {"tool": op.mcp_tool_name, "arguments": call.arguments}
    if mcp_op.callable_on_listing(op, listing.tools, writes=listing.writes):
        return {
            "tool": LOOM_OP_TOOL_NAME,
            "arguments": {"op": call.op, "arguments": call.arguments},
        }
    return None
