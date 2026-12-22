"""`?toolset=context`: the typed read tools and a read-only `loom_op`.

The listing is `loom_search`, `loom_fetch` and `loom_op`, in that order, the same bytes
for every caller and whatever sources exist. `loom_op` there routes read ops only, and a
write or `assistant.ask` called by its tool name is refused the same way before anything
of the call runs. `core+context` and `coding+context` keep their other part's tools and
fields and route writes by role.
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
    assert names == ["loom_search", "loom_fetch", "loom_op"]


def test_the_live_query_op_is_routed_but_not_listed() -> None:
    """`live.query` is a read on no roster: `loom_op` reaches it on `context`, and no
    listing of the roster names its tool."""
    live = OPERATIONS_BY_NAME["live.query"]
    assert live.read_only and mcp_op.reachable(live, "context")
    assert live.mcp_tool_name not in {d["name"] for d in _listing("context")}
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
    assert set(names) == set(by_parent) | {"loom_fetch"}
    search = list(by_union["loom_search"]["inputSchema"]["properties"])
    assert len(search) == len(set(search))
    assert set(by_parent["loom_search"]["inputSchema"]["properties"]) <= set(search)
    context = [n for n in CONTEXT_FIXED_SETS["loom_search"] if n in set(search)]
    assert search[: len(context)] == context
    assert {"since", "until", "sections", "fields"} <= set(search), "listed on the context set"
    fetch = by_union["loom_fetch"]["inputSchema"]
    assert fetch == {d["name"]: d for d in _listing("context")}["loom_fetch"]["inputSchema"]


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
    assert names == ["loom_search", "loom_fetch", "loom_op"]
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


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each refused op's handler, and every phase of a call after its tool resolves, is a
    spy: the list names any that ran."""
    ran: list[str] = []
    for name in _REFUSED:
        op = OPERATIONS_BY_NAME[name]

        async def _handler(inp: Any, name: str = name) -> Any:
            ran.append(name)

        replaced = dataclasses.replace(op, handler=_handler)
        monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, replaced)

    async def _phase(*_a: Any, **_k: Any) -> Any:
        ran.append("a later phase")

    for later in ("_session_content_refusal", "_another_cells_org", "_bind_caller_identity"):
        monkeypatch.setattr(mcp_call, later, _phase)
    return ran


@pytest.mark.parametrize("op_name", _REFUSED)
def test_a_direct_write_tool_call_on_context_is_refused(
    op_name: str, ran: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-only rule binds the connection whatever the token's role: a writer's
    call of a write tool by name is refused as `loom_op` refuses it, ledgered, and
    nothing of the call runs."""
    ledgered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mcp_op,
        "emit_token_refusal",
        lambda name, _auth, error_code: ledgered.append((name, error_code)),
    )
    op = OPERATIONS_BY_NAME[op_name]
    writer = principal(Role.ORG_ADMIN, org="acme", namespaces=("team",))
    params = {"name": op.mcp_tool_name, "arguments": {"namespace": "team"}}
    result = asyncio.run(mcp_call._call_tool(1, params, writer, None, "", "context"))["result"]
    assert result["isError"] is True
    body = result["structuredContent"]
    _refusal_text_holds(body)
    assert body == classified(mcp_op.unreachable_body(op.mcp_tool_name, op, False), 0)
    assert f"'{op.mcp_tool_name}'" in body["error"]
    assert ran == [] and ledgered == [(op_name, "UNKNOWN_OP")]


@pytest.mark.parametrize("toolset", ["readonly", "core+context", "coding+context", "core"])
@pytest.mark.parametrize("op_name", _REFUSED)
def test_direct_calls_keep_their_rule_elsewhere(toolset: str, op_name: str) -> None:
    """`readonly` keeps its rule that a tool not hidden is callable by name, and a union
    with a part that writes leaves the call to the role check: the tool resolves."""
    op = OPERATIONS_BY_NAME[op_name]
    resolved = asyncio.run(
        mcp_call._resolve_connection_tool(1, op.mcp_tool_name, {}, None, None, toolset)
    )
    assert resolved is mcp_call.TOOLS_BY_NAME[op.mcp_tool_name]


def test_a_read_called_by_name_on_context_resolves() -> None:
    for op_name in ("knowledge.get", "insights.query", "live.query", "memory.get"):
        op = OPERATIONS_BY_NAME[op_name]
        resolved = asyncio.run(
            mcp_call._resolve_connection_tool(1, op.mcp_tool_name, {}, None, None, "context")
        )
        assert resolved is op, op_name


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
    assert CONTEXT_TOOLSET not in op_toolsets("memory.set")
    assert CONTEXT_TOOLSET not in op_toolsets("live.query")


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
