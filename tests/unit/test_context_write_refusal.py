"""On `?toolset=context` no op that is not a read runs, whoever calls it.

`loom_op` refuses every such op with the read-only answer, and a direct `tools/call` of
the op's own tool gets the same answer where the transport routes the call
(`mcp_op.route`), before any phase of the call runs; an op kept off MCP answers its own
refusal on both paths. The rule binds the connection, so it is the same for a viewer, a
writer, an admin, a bot's own token, a trusted bot acting for a person and a bot holding
a person's delegation. Each op's handler and every phase after the tool resolves are
spies here, so a refusal that came after dispatch fails."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

import server.transport.mcp_call as mcp_call
from server.auth.jwt import AuthInfo
from server.core.errors import classified
from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS
from server.transport import mcp_op
from tests.unit.bot_auth_shapes import ORG, auth_shapes
from tests.unit.principals import principal

NOT_READS = tuple(op for op in ALL_OPERATIONS if not op.read_only)


PRINCIPALS: dict[str, AuthInfo] = {
    "viewer": principal(Role.VIEWER, org=ORG, namespaces=("team",)),
    "writer": principal(Role.WRITER, org=ORG, namespaces=("team",)),
    "admin": principal(Role.ORG_ADMIN, org=ORG, namespaces=("team",)),
    "bot": auth_shapes("helper")["own"],
    "acting_for": auth_shapes("helper")["acting_for"],
    "delegated": auth_shapes("helper")["delegation"],
}


def _expected(op: Operation, name: str) -> tuple[dict[str, Any], str]:
    """The body a refusal of `op` called as `name` holds, and the code it is ledgered
    under: an op kept off MCP says so, any other the read-only answer."""
    if mcp_op.is_hidden(op.name):
        hidden = mcp_op.hidden_refusal(op.name, "context")
        assert hidden is not None
        return hidden, "OP_NOT_ON_MCP"
    return mcp_op.unreachable_body(name, op, writes=False), "UNKNOWN_OP"


def _direct_call(params: dict[str, Any], auth: AuthInfo) -> dict[str, Any]:
    """The result of a direct `tools/call` on `context`, as the transport serves it: the
    answer `mcp_op.route` gives before the call runs, else `_call_tool`'s."""
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    kept, early = mcp_op.route(req, toolset="context", auth=auth)
    if early is not None:
        return dict(early["result"])
    return asyncio.run(mcp_call._call_tool(1, kept["params"], auth, None, "", "context"))["result"]


@pytest.fixture
def ledgered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Each refusal the connection ledgers, as `(op, error_code)`."""
    seen: list[tuple[str, str]] = []

    def _emit(name: str, _auth: Any, error_code: str, **_kw: Any) -> None:
        seen.append((name, error_code))

    monkeypatch.setattr(mcp_op, "emit_token_refusal", _emit)
    monkeypatch.setattr(mcp_call, "emit_token_refusal", _emit)
    return seen


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every op's handler, and each phase of a call after its tool resolves, is a spy:
    the list names any that ran."""
    ran: list[str] = []
    for op in NOT_READS:

        async def _handler(_input: Any, name: str = op.name) -> Any:
            ran.append(name)

        replaced = dataclasses.replace(op, handler=_handler)
        monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, replaced)

    async def _phase(*_a: Any, **_k: Any) -> Any:
        ran.append("a later phase")

    for later in ("_session_content_refusal", "_another_cells_org", "_bind_caller_identity"):
        monkeypatch.setattr(mcp_call, later, _phase)
    return ran


def test_every_op_that_is_not_a_read_is_checked() -> None:
    """Fails when the registry offers no write to check, which would make the cases
    below vacuous; `assistant.ask` is not idempotent, so it is one of them."""
    names = {op.name for op in NOT_READS}
    assert {"memory.set", "memory.delete", "grants.revoke", "assistant.ask"} <= names


@pytest.mark.parametrize("who", sorted(PRINCIPALS))
def test_loom_op_refuses_every_op_that_is_not_a_read(
    who: str, ledgered: list[tuple[str, str]]
) -> None:
    auth = PRINCIPALS[who]
    for op in NOT_READS:
        req = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": {"op": op.name, "arguments": {}}},
        }
        kept, early = mcp_op.route(req, toolset="context", auth=auth)
        # Not rewritten into the op's own call: the transport answers `early` and
        # dispatches nothing.
        assert kept is req and early is not None, op.name
        result = early["result"]
        body, code = _expected(op, op.name)
        assert result["isError"] is True, op.name
        assert result["structuredContent"] == classified(body, 0), op.name
        assert ledgered[-1] == (op.name, code), op.name
    assert len(ledgered) == len(NOT_READS)


@pytest.mark.parametrize("who", sorted(PRINCIPALS))
def test_a_direct_call_of_every_op_that_is_not_a_read_is_refused_before_it_runs(
    who: str, ran: list[str], ledgered: list[tuple[str, str]]
) -> None:
    auth = PRINCIPALS[who]
    for op in NOT_READS:
        params = {"name": op.mcp_tool_name, "arguments": {"namespace": "team"}}
        result = _direct_call(params, auth)
        body, code = _expected(op, op.mcp_tool_name)
        assert result["isError"] is True, op.name
        if code == "OP_NOT_ON_MCP":
            assert result["structuredContent"] == {**body, "tool": op.mcp_tool_name}, op.name
        else:
            assert result["structuredContent"] == classified(body, 0), op.name
            assert "?toolset=core+context" in body["error"], op.name
        assert ledgered[-1] == (op.name, code), op.name
    assert ran == []
    assert len(ledgered) == len(NOT_READS)
