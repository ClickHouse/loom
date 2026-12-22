"""`?toolset=context`: the typed read tools and a read-only `loom_op`.

The listing is `loom_search`, `loom_fetch`, `loom_query` and `loom_op`, in that order, the
same bytes for every caller and whatever sources exist. `loom_op` there routes read ops
only, and a write or `assistant.ask` called by its tool name is refused the same way, at
the same point: before the call's namespace screen, and nothing of the call runs.
`core+context` and `coding+context` keep their other part's tools and fields and route
writes by role.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

import server.transport.mcp_call as mcp_call
from server.auth.context import current_auth_var
from server.core.errors import classified
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import CONTEXT_TOOLSET, op_toolsets
from server.settings import settings
from server.transport import mcp_op
from server.transport import mcp_tools as mt
from server.transport.mcp_context import CONTEXT_FIXED_SETS
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import principal

# Writes of every kind, and the assistant's question, which is not idempotent.
_REFUSED = (
    "memory.set",
    "memory.delete",
    "knowledge.source.exclude",
    "grants.revoke",
    "namespace.register",
    "assistant.ask",
)


def _listing(toolset: str, *, code: bool = False, profile: str | None = None) -> list[dict]:
    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", "core")
    monkey.setattr(settings, "mcp_code_tools", code)
    try:
        return asyncio.run(mt._tools_descriptor(toolset=toolset, schema_profile=profile))
    finally:
        monkey.undo()


def _loom_op(op: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = {"op": op, "arguments": arguments or {}}
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": args},
    }


@pytest.mark.parametrize("code", [False, True])
@pytest.mark.parametrize("profile", [None, "compact", "full"])
def test_context_lists_the_typed_read_tools_in_order(code: bool, profile: str | None) -> None:
    names = [d["name"] for d in _listing("context", code=code, profile=profile)]
    assert names == ["loom_search", "loom_fetch", "loom_query", "loom_op"]


def test_the_live_query_op_is_listed_and_routed() -> None:
    """`live.query` is a read the roster lists as `loom_query`, and `loom_op` still
    reaches it on `context` for a client that calls it there."""
    live = OPERATIONS_BY_NAME["live.query"]
    assert live.read_only and mcp_op.reachable(live, "context")
    assert live.mcp_tool_name == "loom_query"
    assert live.mcp_tool_name in {d["name"] for d in _listing("context")}
    rewritten, early = mcp_op.route(_loom_op("live.query"), toolset="context", auth=None)
    assert early is None and rewritten["params"]["name"] == live.mcp_tool_name


def test_the_listing_is_byte_identical_for_any_caller_and_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two orgs, two namespaces, and a store that answers no row or 50 source and live
    registrations: one listing, and no statement read for it."""
    rows = [{"name": f"src-{i}", "namespace": "ns-a", "kind": "web"} for i in range(50)]
    listings: set[str] = set()
    for answer in ([], rows):
        ch = RecordingCH(strict=False).on("", answer).install(monkeypatch)
        for org in ("acme", "globex"):
            for namespace in ("ns-a", "ns-b"):
                token = current_auth_var.set(
                    principal(Role.WRITER, org=org, namespaces=(namespace,))
                )
                try:
                    for profile in (None, "full"):
                        descriptors = _listing("context", profile=profile)
                        listings.add(json.dumps(descriptors, sort_keys=True) + str(profile))
                finally:
                    current_auth_var.reset(token)
        assert ch.calls == []
    assert len(listings) == 2  # one listing per profile
    assert not any(r["name"] in text for r in rows for text in listings)


@pytest.mark.parametrize(
    ("union", "parent"), [("core+context", "core"), ("coding+context", "coding")]
)
def test_unions_hold_the_parent_fields_plus_the_context_set(union: str, parent: str) -> None:
    by_union = {d["name"]: d for d in _listing(union)}
    by_parent = {d["name"]: d for d in _listing(parent)}
    names = [d["name"] for d in _listing(union)]
    assert len(names) == len(set(names))
    assert set(names) == set(by_parent) | {"loom_fetch", "loom_query"}
    search = list(by_union["loom_search"]["inputSchema"]["properties"])
    assert len(search) == len(set(search))
    assert set(by_parent["loom_search"]["inputSchema"]["properties"]) <= set(search)
    context = [n for n in CONTEXT_FIXED_SETS["loom_search"] if n in set(search)]
    assert search[: len(context)] == context
    assert {"since", "until", "sections", "fields"} <= set(search), "listed on the context set"
    context_tools = {d["name"]: d for d in _listing("context")}
    for tool in ("loom_fetch", "loom_query"):
        assert by_union[tool]["inputSchema"] == context_tools[tool]["inputSchema"], tool


@pytest.mark.parametrize(
    ("toolset", "writes"),
    [
        ("context", False),
        ("readonly", False),
        ("core+context", True),
        ("coding+context", True),
        ("tracker+context", True),
        # `readonly` joins no union: the value is unknown and the default, `core`, writes.
        ("readonly+context", True),
        ("assistant", True),
    ],
)
def test_routes_writes_only_when_a_part_writes(toolset: str, writes: bool) -> None:
    assert mcp_op.routes_writes(toolset) is writes


def test_the_deployment_default_context_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_toolset", "context")
    assert mcp_op.routes_writes(None) is False
    names = [d["name"] for d in asyncio.run(mt._tools_descriptor())]
    assert names == ["loom_search", "loom_fetch", "loom_query", "loom_op"]
    refused = mcp_op.context_write_refusal(1, OPERATIONS_BY_NAME["memory.set"], None, None)
    assert refused is not None and refused["result"]["isError"] is True


def test_a_viewer_runs_insights_query_through_loom_op_on_context() -> None:
    rewritten, early = mcp_op.route(
        _loom_op("insights.query", {"sql": "SELECT 1"}), toolset="context", auth=None
    )
    assert early is None and rewritten["params"]["name"] == "loom_insights_query"
    assert rewritten["params"]["arguments"] == {"sql": "SELECT 1"}


def _refusal_text_holds(body: dict[str, Any]) -> None:
    assert body["code"] == "UNKNOWN_OP"
    assert "read-only connection" in body["error"] and "?toolset=core+context" in body["error"]
    assert {"did_you_mean", "ops", "hint"} <= body.keys()


@pytest.mark.parametrize("op_name", _REFUSED)
def test_writes_and_ask_are_refused_through_loom_op(op_name: str) -> None:
    _, early = mcp_op.route(_loom_op(op_name), toolset="context", auth=None)
    assert early is not None
    result = early["result"]
    assert result["isError"] is True
    _refusal_text_holds(result["structuredContent"])
    op = OPERATIONS_BY_NAME[op_name]
    assert result["structuredContent"] == classified(mcp_op.unreachable_body(op_name, op, False), 0)


@pytest.mark.parametrize("op_name", _REFUSED)
def test_core_context_serves_the_same_writes_by_role(op_name: str) -> None:
    op = OPERATIONS_BY_NAME[op_name]
    rewritten, early = mcp_op.route(_loom_op(op_name), toolset="core+context", auth=None)
    assert early is None and rewritten["params"]["name"] == op.mcp_tool_name


def _direct(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    params = {"name": tool, "arguments": arguments or {}}
    return {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}


@pytest.mark.parametrize("op_name", _REFUSED)
def test_a_direct_write_tool_call_on_context_is_refused_as_loom_op_refuses_it(
    op_name: str,
) -> None:
    op = OPERATIONS_BY_NAME[op_name]
    _, early = mcp_op.route(_direct(op.mcp_tool_name), toolset="context", auth=None)
    assert early is not None and early["result"]["isError"] is True
    body = early["result"]["structuredContent"]
    _refusal_text_holds(body)
    assert body == classified(mcp_op.unreachable_body(op.mcp_tool_name, op, False), 0)
    assert f"'{op.mcp_tool_name}'" in body["error"]


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each refused op's handler is a spy: the list names any that ran."""
    ran: list[str] = []
    for name in _REFUSED:
        op = OPERATIONS_BY_NAME[name]

        async def _handler(inp: Any, name: str = name) -> Any:
            ran.append(name)

        replaced = dataclasses.replace(op, handler=_handler)
        monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, replaced)
    return ran


@pytest.mark.parametrize("op_name", _REFUSED)
def test_a_direct_write_on_context_is_refused_before_the_screen(
    op_name: str, ran: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-only rule binds the connection whatever the token's role: an org admin's
    call of a write tool by name is refused at the point `loom_op` refuses it, before the
    namespace screen, which would answer ORG_MISMATCH for the other org the call names,
    ledgered as `loom_op`'s refusal, and nothing of the call runs. On `core+context` the
    same call meets the screen."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.auth.jwt import mint_token
    from server.transport import mcp

    ledgered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mcp_op,
        "emit_token_refusal",
        lambda name, _auth, error_code: ledgered.append((name, error_code)),
    )
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    app = FastAPI()
    mcp.attach(app)
    client = TestClient(app)
    token = mint_token(
        subject="ann@example.com", org="acme", namespaces=["team"], roles=["org_admin"]
    )
    op = OPERATIONS_BY_NAME[op_name]

    def call(toolset: str) -> dict[str, Any]:
        sent = _direct(op.mcp_tool_name, {"org": "globex", "namespace": "team"})
        headers = {"Authorization": f"Bearer {token}"}
        return client.post(f"/mcp?toolset={toolset}", json=sent, headers=headers).json()["result"]

    result = call("context")
    assert result["isError"] is True
    body = result["structuredContent"]
    assert body == classified(mcp_op.unreachable_body(op.mcp_tool_name, op, False), 0)
    assert ran == [] and ledgered == [(op_name, "UNKNOWN_OP")]
    assert call("core+context")["structuredContent"]["code"] == "ORG_MISMATCH"
    assert ran == []


@pytest.mark.parametrize("toolset", ["readonly", "core+context", "coding+context", "core"])
@pytest.mark.parametrize("op_name", _REFUSED)
def test_direct_calls_keep_their_rule_elsewhere(toolset: str, op_name: str) -> None:
    """`readonly` keeps its rule that a tool not hidden is callable by name, and a union
    with a part that writes leaves the call to the role check: the call goes on."""
    sent = _direct(OPERATIONS_BY_NAME[op_name].mcp_tool_name)
    assert mcp_op.route(sent, toolset=toolset, auth=None) == (sent, None)


def test_a_read_or_a_hidden_op_called_by_name_on_context_goes_on() -> None:
    """A read is served on `context`, and a hidden op keeps the answer every connection
    gives it (OP_NOT_ON_MCP, from the call's tool lookup)."""
    hidden = next(op for op in ALL_OPERATIONS if mcp_op.is_hidden(op.name) and not op.read_only)
    for op_name in ("knowledge.get", "insights.query", "live.query", "memory.get", hidden.name):
        sent = _direct(OPERATIONS_BY_NAME[op_name].mcp_tool_name)
        assert mcp_op.route(sent, toolset="context", auth=None) == (sent, None), op_name


def test_help_on_context_lists_reads_only() -> None:
    rows = mcp_op.catalog("", toolset="context", limit=10_000)["ops"]
    names = {row["op"] for row in rows}
    assert names and all(OPERATIONS_BY_NAME[n].read_only for n in names)
    assert {"insights.query", "live.query", "knowledge.catalog"} <= names
    assert not names & set(_REFUSED)
    reads = {op.name for op in ALL_OPERATIONS if op.read_only and not mcp_op.is_hidden(op.name)}
    assert names == reads


def test_the_catalogue_names_context_for_its_typed_ops() -> None:
    assert CONTEXT_TOOLSET in op_toolsets("search.query")
    assert CONTEXT_TOOLSET in op_toolsets("knowledge.get")
    assert CONTEXT_TOOLSET in op_toolsets("live.query")
    assert CONTEXT_TOOLSET not in op_toolsets("memory.set")


def test_a_hidden_search_option_is_served_on_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `loom_search` on `context` sending options its listing hides runs the search with
    them, and names none of them in `ignored_args`."""
    from tests.unit.test_loom_search_mcp_render import _make_harness, _principal

    _, state = _make_harness(monkeypatch)
    arguments = {"query": "q", "dedupe": False, "literal": "auto", "include_turns": True}
    params = {"name": "loom_search", "arguments": arguments}
    result = asyncio.run(
        mcp_call._call_tool(1, params, _principal(), "claude-code", "s1", "context")
    )["result"]
    assert result["isError"] is False, result
    assert "ignored_args" not in result["structuredContent"]
    assert len(state["asked"]) == 1


def test_a_hidden_fetch_option_is_served_on_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `loom_fetch` on `context` sending an option its listing hides reaches the handler
    with it, and names none of them in `ignored_args`."""
    from tests.unit.mcp_probe import serve_probe

    probe = serve_probe(monkeypatch)
    base = OPERATIONS_BY_NAME["knowledge.get"]
    seen: list[Any] = []

    async def _handler(inp: Any) -> Any:
        seen.append(inp)
        return base.output_model.model_construct()

    served = dataclasses.replace(base, handler=_handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, base.mcp_tool_name, served)
    arguments = {"namespace": "n", "source_uri": "doc://a", "include_superseded": True}
    params = {"name": base.mcp_tool_name, "arguments": {"org": "acme", **arguments}}
    alice = probe["tokens"]["alice"]
    result = asyncio.run(
        mcp_call._call_tool(1, params, alice, mcp_session_id="c", toolset="context")
    )["result"]
    assert result["isError"] is False, result
    assert "ignored_args" not in result["structuredContent"]
    assert [inp.include_superseded for inp in seen] == [True]
