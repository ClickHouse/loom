"""Approving a source worker profile is a person's act: no MCP connection calls
`knowledge.source.worker_approve`, its refusal names the dashboard's view and the command
a person uses, and HTTP still serves it."""

from __future__ import annotations

import asyncio
import inspect
import re

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport import mcp_call, mcp_op
from server.transport.http import build_router

NAME = "knowledge.source.worker_approve"
_ARGUMENTS = {"org": "acme", "namespace": "team", "worker_id": "w", "profile_digest": "a" * 64}


@pytest.mark.parametrize("toolset", [None, "all", "core", "coding", "tracker", "readonly"])
def test_an_approval_is_refused_on_every_connection(toolset: str | None) -> None:
    """Fails when any toolset routes the approval, or its refusal names neither the
    dashboard's view nor the command, names an op hidden from MCP, or offers to add a
    source."""
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": NAME, "arguments": _ARGUMENTS}},
    }
    _, resp = mcp_op.route(req, toolset=toolset, auth=None)
    assert resp is not None
    body = resp["result"]["structuredContent"]
    assert resp["result"]["isError"] is True and body["code"] == "OP_NOT_ON_MCP"
    assert (
        "Worker profiles in the Sources section of the dashboard's Documents page"
        in body["instead"]
    )
    assert "`loom knowledge source worker-approve`" in body["instead"]
    assert "by its digest" in body["instead"] and "Add a source" not in body["instead"]
    assert not any(op in body["instead"] for op in _MCP_HIDDEN_OPS)
    assert mcp_op.hidden_refusal(NAME, toolset)["instead"] == body["instead"]


def test_the_tool_name_is_refused_and_http_serves_it() -> None:
    op = OPERATIONS_BY_NAME[NAME]
    direct = asyncio.run(mcp_call._resolve_tool(9, op.mcp_tool_name, None, None, "all"))
    assert direct["result"]["structuredContent"]["code"] == "OP_NOT_ON_MCP"
    assert op.http_path in {r.path for r in build_router().routes}


def test_the_refusal_is_written_once() -> None:
    """A second key of the same op in the table's source would win silently."""
    source = inspect.getsource(mcp_op)
    table = source[source.index("_INSTEAD: dict[str, str] = {") :]
    assert len(re.findall(rf'^    "{re.escape(NAME)}":', table, re.M)) == 1
