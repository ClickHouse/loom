"""A read's continuation rendered for the connection that asked: the op on HTTP, the
listed tool or `loom_op` on MCP, and nothing for a call the connection cannot reach."""

from __future__ import annotations

from server.core.read_envelope import NextCall
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport.mcp_op import LOOM_OP_TOOL_NAME
from server.transport.mcp_tools import listed_tool_names
from server.transport.next_render import Listing, render_next

SEARCH = NextCall(op="search.query", arguments={"page": "page/abc@20"})
HTTP = Listing(transport="http", tools=frozenset(), writes=True)
CORE = Listing(transport="mcp", tools=frozenset(listed_tool_names("core")), writes=True)


def test_http_names_the_op() -> None:
    assert render_next(SEARCH, HTTP) == {"op": "search.query", "arguments": {"page": "page/abc@20"}}


def test_a_listed_tool_is_named_from_the_registry() -> None:
    """The tool comes from the op, never from the call: a call naming another tool
    still renders the op's own."""
    assert "loom_search" in CORE.tools
    forged = SEARCH.model_copy(update={"tool": "loom_memory_delete"})
    expected = {"tool": "loom_search", "arguments": {"page": "page/abc@20"}}
    assert render_next(SEARCH, CORE) == render_next(forged, CORE) == expected


def test_an_unlisted_op_routes_through_loom_op() -> None:
    call = NextCall(op="memory.related", arguments={"memory_key": "deploy_day"})
    assert "loom_memory_related" not in CORE.tools
    assert render_next(call, CORE) == {
        "tool": LOOM_OP_TOOL_NAME,
        "arguments": {"op": "memory.related", "arguments": {"memory_key": "deploy_day"}},
    }


def test_a_write_on_a_read_only_listing_renders_nothing() -> None:
    read_only = Listing(transport="mcp", tools=frozenset({LOOM_OP_TOOL_NAME}), writes=False)
    assert render_next(NextCall(op="memory.pin", arguments={}), read_only) is None
    assert render_next(NextCall(op="memory.related"), read_only) is not None


def test_a_listing_without_the_tool_or_loom_op_renders_nothing() -> None:
    bare = Listing(transport="mcp", tools=frozenset({"loom_memory_get"}), writes=True)
    assert render_next(SEARCH, bare) is None


def test_a_hidden_op_renders_nothing_on_mcp() -> None:
    hidden = sorted(_MCP_HIDDEN_OPS)[0]
    tool = OPERATIONS_BY_NAME[hidden].mcp_tool_name
    everything = Listing(transport="mcp", tools=frozenset({LOOM_OP_TOOL_NAME, tool}), writes=True)
    assert render_next(NextCall(op=hidden), everything) is None
    assert render_next(NextCall(op=hidden), HTTP) == {"op": hidden, "arguments": {}}


def test_an_unknown_op_renders_nothing() -> None:
    assert render_next(NextCall(op="memory.nonexistent"), HTTP) is None
    assert render_next(NextCall(op="memory.nonexistent"), CORE) is None
