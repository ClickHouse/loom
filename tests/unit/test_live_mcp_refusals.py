"""A live source's registration changes and a spec's approval are refused over MCP and
sent to the dashboard's Live tab or the `loom live source` command that makes them, which
reads a credential from a file, standard input or a variable; the list and setting a spec
are served through `loom_op`."""

from __future__ import annotations

import re

import pytest

from server.live.api.models_sources import APPROVE_COMMAND, APPROVE_PLACE
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS, CREDENTIAL_INPUT_OPS
from server.transport import mcp_op
from server.transport.mcp_op import PERSON_DECISION, person_decision

_HIDDEN = ("live.source.add", "live.source.rotate", "live.source.remove", "live.source.approve")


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
    verb = op.rpartition(".")[2]
    assert f"`loom live source {verb} --namespace <namespace> --name <name>" in instead
    assert instead.endswith(mcp_op._NO_WORKAROUND)
    assert "needs a namespace admin" not in instead
    assert not [w for w in re.findall(r"[a-z_]+(?:\.[a-z_]+)+", instead) if w in OPERATIONS_BY_NAME]
    assert op in _MCP_HIDDEN_OPS


@pytest.mark.parametrize("op", ["live.source.add", "live.source.rotate"])
def test_a_credential_change_opens_with_the_credential_rule(op: str) -> None:
    assert op in CREDENTIAL_INPUT_OPS
    assert mcp_op._INSTEAD[op].startswith(f"{mcp_op._CREDENTIAL_INPUT}; ")
    # The command reads the credential from a file, standard input or a variable.
    assert (
        "--credential-file (a path, or - for standard input) or --credential-env"
        in (mcp_op._INSTEAD[op])
    )


def test_a_remove_is_a_persons_decision() -> None:
    assert "live.source.remove" not in CREDENTIAL_INPUT_OPS
    assert mcp_op._INSTEAD["live.source.remove"] == person_decision(
        "the dashboard's Live tab under Library → Sources, where a namespace admin removes a "
        "live source and its stored credential",
        "`loom live source remove --namespace <namespace> --name <name> --confirm <name>`",
    )
    assert mcp_op._INSTEAD["live.source.remove"].startswith(f"{PERSON_DECISION}: ")


def test_an_approval_is_a_persons_decision() -> None:
    assert "live.source.approve" not in CREDENTIAL_INPUT_OPS
    assert mcp_op._INSTEAD["live.source.approve"] == person_decision(APPROVE_PLACE, APPROVE_COMMAND)
    assert APPROVE_PLACE.endswith("approves a live source's spec by its digest")


@pytest.mark.parametrize("op", ["live.source.list", "live.source.set_spec"])
def test_served_through_loom_op(op: str) -> None:
    rewritten, resp = _call(op, {"org": "acme", "namespace": "team"})
    assert resp is None
    assert rewritten["params"]["name"] == OPERATIONS_BY_NAME[op].mcp_tool_name
    assert op not in _MCP_HIDDEN_OPS
