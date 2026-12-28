"""A case reader pays for one key read or a scoped search, with no startup reads."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.settings import settings
from server.transport import mcp, mcp_op, mcp_primer, mcp_tools
from tests.unit._mcp_request import handle_request
from tests.unit.principals import principal


def request(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def result(method: str, **params: Any) -> dict[str, Any]:
    response = asyncio.run(handle_request(request(method, **params), toolset="recall"))
    assert response is not None
    return response["result"]


@pytest.mark.parametrize("profile", ["standard", "compact", "full"])
def test_reader_lists_two_reads_even_with_code_tools(monkeypatch, profile):
    monkeypatch.setattr(settings, "mcp_code_tools", True)
    monkeypatch.setattr(settings, "mcp_always_load_tools", "auto")
    tools = asyncio.run(mcp_tools._tools_descriptor(toolset="recall", schema_profile=profile))
    by_name = {tool["name"]: tool for tool in tools}
    assert (
        set(by_name)
        == mcp_tools.listed_tool_names("recall", profile)
        == {"loom_memory_get", "loom_search"}
    )
    upfront = {t["name"] for t in tools if t.get("_meta", {}).get("anthropic/alwaysLoad")}
    assert upfront == {"loom_memory_get"}
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"]
        assert ("outputSchema" in tool) == (profile == "full")
        assert "loom_op" not in json.dumps(tool)
    search = by_name["loom_search"]["inputSchema"]
    assert search["required"] == ["query"]
    assert search["properties"]["top_k"]["default"] == 3
    assert "namespace" not in search["properties"]
    get = by_name["loom_memory_get"]["inputSchema"]
    assert get["required"] == ["memory_key"]
    assert set(get["properties"]) == {"memory_key", "namespace", "agent", "user_id", "session_id"}
    if profile != "full":
        assert len(json.dumps(tools, separators=(",", ":")).encode()) < 1800


@pytest.mark.parametrize("roster", ["recall", "assistant"])
def test_fixed_read_rosters_have_no_operation_router(monkeypatch, roster):
    monkeypatch.setattr(settings, "mcp_toolset", roster)
    read = mcp_op.TOOLS_BY_NAME["loom_memory_get"]
    assert mcp_op.reachable(read, "core")
    assert mcp_op.reachable(read, "readonly")
    for toolset in (None, roster):
        assert not mcp_op.reachable(read, toolset)
        assert not mcp_op.routes_writes(toolset)


def test_reader_starts_without_a_pack_or_profile(monkeypatch):
    monkeypatch.setattr(settings, "mcp_toolset", "recall")

    async def defaults(*_args):
        return {"org": "o", "namespace": "support"}

    monkeypatch.setattr(mcp_primer, "_caller_defaults", defaults)
    caller = principal(org="o", namespaces=("support",))
    text = asyncio.run(mcp_primer._initialize_instructions(caller))
    assert "loom_memory_get" in text and "loom_search" in text
    assert "context.pack" not in text and "loom_context_pack" not in text
    assert len(text) < 550
    assert not mcp_primer.inlines_profile(None, None)
    assert result("initialize")["capabilities"] == {"tools": {}}
    assert result("resources/list")["resources"] == []
    assert result("prompts/list")["prompts"] == []

    async def pack(_request):
        pytest.fail("reading a case must not fetch unrelated workspace memories")

    reply = {"result": {"instructions": text}}
    assert (
        asyncio.run(mcp._with_startup_recall("initialize", reply, caller, None, "reader", pack))
        == reply
    )


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ({"readable": ["team-a", "team-b"]}, "`loom_search` uses `team-a`"),
        ({"names_any": True}, "connect with a default namespace"),
        ({"crosses_orgs": True}, "Connect in the intended org"),
        ({}, "no readable namespace"),
    ],
)
def test_no_default_guides_exact_reads_and_search_separately(monkeypatch, scope, expected):
    async def defaults(*_args):
        return {"org": "o", "namespace": "", **scope}

    monkeypatch.setattr(mcp_primer, "_caller_defaults", defaults)
    caller = principal(org="o", namespaces=("team-a", "team-b"))
    text = asyncio.run(mcp_primer._initialize_instructions(caller, toolset="recall"))
    assert expected in text
    if scope:
        assert "on `loom_memory_get`" in text
    assert "name another on the call" not in text and "on each call" not in text


@pytest.mark.parametrize(
    "name", ["loom_memory_set", "loom_activate", "loom_context_pack", "loom_op"]
)
def test_reader_refuses_other_tools_even_by_name(name):
    params = {"name": name, "arguments": {"op": "memory.set"} if name == "loom_op" else {}}
    routed, early = mcp_op.route(request("tools/call", **params), toolset="recall", auth=None)
    assert early is None and routed["params"] == params
    refused = result("tools/call", **routed["params"])
    assert refused["isError"] and refused["structuredContent"]["code"] == "UNKNOWN_OP"


@pytest.mark.parametrize("trim", [True, False])
def test_exact_miss_never_suggests_retrying_under_another_user(monkeypatch, trim):
    from server.transport.lean_results import mcp_op_result

    monkeypatch.setattr(settings, "mcp_toolset", "recall")
    miss = {"found": False, "next": "It is live under another user. Send that user_id to read it."}
    for toolset in (None, "recall"):
        reply = mcp_op_result("memory.get", miss, {}, None, toolset=toolset, trim=trim)
        assert reply["found"] is False and "next" not in reply
    ordinary = mcp_op_result("memory.get", miss, {}, None, toolset="core", trim=trim)
    assert ordinary["next"] == miss["next"]


def test_related_cases_search_this_namespace_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_loom_search_mcp_render import _make_harness

    monkeypatch.setattr(settings, "mcp_toolset", "recall")
    call, state = _make_harness(monkeypatch)
    reply = call("case-reader", {"query": "replication queue"}, "memory_only")
    assert not reply["isError"], reply
    (asked,) = state["asked"]
    assert (asked["namespace"], asked["namespace_scope"]) == ("team", "this")
    assert asked["sections"] == ["memory"]
    assert asked["top_k"] == 3 and asked["bodies"] == "excerpt"
    second = call("case-reader", {"query": "queue", "top_k": 1, "bodies": "none"}, "memory_only")
    assert state["asked"][-1]["top_k"] == 1
    assert state["asked"][-1]["bodies"] == "none"
    for answer in (reply, second):
        assert "Memory hits" in answer["content"][0]["text"]
        assert "reader_instructions" not in answer["structuredContent"]["memory"]
        assert "How to read the memories below" not in json.dumps(answer)
        assert "Reading rule:" not in json.dumps(answer)

    # Recall must not mark the ordinary reading rule as already shown.
    monkeypatch.setattr(settings, "mcp_toolset", "core")
    ordinary = call("case-reader", {"query": "queue"}, "memory_only")
    assert "How to read the memories below" in ordinary["content"][0]["text"]
    mcp_tools._INSTRUCTED.clear()


def test_project_followups_stay_on_the_selected_tools() -> None:
    from server.transport.lean_results import mcp_op_result

    def grep() -> Any:
        match = {
            "path": "a.py",
            "line": 5,
            "text": "def worker():",
            "scope": "worker",
            "scope_start_line": 5,
            "scope_end_line": 12,
        }
        return mcp_op_result(
            "code.grep",
            {"matches": [match]},
            {"include_body": False, "namespace": "code-demo"},
            None,
            toolset="coding",
        )

    with mcp_tools.guided_tool_names("project"):
        answer = grep()
        assert "edit_context_next" not in answer
        assert "loom_code_read" in answer["next"]
    assert grep()["edit_context_next"]["tool"] == "loom_code_edit_context"
