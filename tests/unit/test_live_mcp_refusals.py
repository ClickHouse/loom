"""A live source's registration changes are refused over MCP and sent to the API, an SDK
or the CLI's `loom call`, which reads a credential from standard input; the list is served
through `loom_op`."""

from __future__ import annotations

import re

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS, CREDENTIAL_INPUT_OPS
from server.transport import mcp_op
from server.transport.mcp_op import PERSON_DECISION, person_decision

_HIDDEN = ("live.source.add", "live.source.rotate", "live.source.remove")


def _call(op: str, arguments: dict) -> tuple[dict, dict | None]:
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}},
    }
    return mcp_op.route(req, toolset=None, auth=None)


@pytest.mark.parametrize("op", _HIDDEN)
def test_a_registration_change_is_refused_over_mcp(op: str) -> None:
    _, resp = _call(op, {"org": "acme", "namespace": "team", "name": "events"})
    assert resp is not None
    body = resp["result"]["structuredContent"]
    assert resp["result"]["isError"] is True and body["code"] == "OP_NOT_ON_MCP"
    instead = body["instead"]
    assert "the CLI's `loom call` with this operation" in instead
    assert instead.endswith(mcp_op._NO_WORKAROUND)
    assert "needs a namespace admin" not in instead
    assert not [w for w in re.findall(r"[a-z_]+(?:\.[a-z_]+)+", instead) if w in OPERATIONS_BY_NAME]
    assert op in _MCP_HIDDEN_OPS


@pytest.mark.parametrize("op", ["live.source.add", "live.source.rotate"])
def test_a_credential_change_opens_with_the_credential_rule(op: str) -> None:
    assert op in CREDENTIAL_INPUT_OPS
    assert mcp_op._INSTEAD[op].startswith(f"{mcp_op._CREDENTIAL_INPUT}; ")
    # The credential travels in the body read from standard input, never as an argument.
    assert "`--data -`, which reads the body from standard input" in mcp_op._INSTEAD[op]


def test_a_remove_is_a_persons_decision() -> None:
    assert "live.source.remove" not in CREDENTIAL_INPUT_OPS
    assert mcp_op._INSTEAD["live.source.remove"] == person_decision(
        "over HTTP or an SDK, where a namespace admin removes a live source and its stored "
        "credential",
        "the CLI's `loom call` with this operation",
    )
    assert mcp_op._INSTEAD["live.source.remove"].startswith(f"{PERSON_DECISION}: ")


def test_the_list_is_served_through_loom_op() -> None:
    rewritten, resp = _call("live.source.list", {"org": "acme", "namespace": "team"})
    assert resp is None
    assert rewritten["params"]["name"] == OPERATIONS_BY_NAME["live.source.list"].mcp_tool_name
    assert "live.source.list" not in _MCP_HIDDEN_OPS
