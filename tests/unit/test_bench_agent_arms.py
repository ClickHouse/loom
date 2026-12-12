"""bench/agent_arms.py: the isolated arms' tools, their HTTP dispatcher and the text probes.

The Loom server is an httpx.MockTransport that answers each op with a scripted reply and
keeps every body, so a test reads exactly what the harness sent for a model's call.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from bench import agent_arms
from bench.agent_arms import (
    HARNESS_FIELDS,
    ISOLATED_OPS,
    HttpDispatcher,
    chunk_sessions_in,
    forced_args,
    hit_kinds,
    listed_descriptor,
    memory_keys_in,
    op_tool,
    refs_in,
    tool_ops,
)
from bench.agent_loop import ToolOutcome
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.lean_results import keep_coverage, mcp_op_result

OPS = sorted({op for ops in ISOLATED_OPS.values() for op in ops})


class _Loom:
    def __init__(self, replies: dict[str, httpx.Response | dict[str, Any]]) -> None:
        self.replies = replies
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.sent.append((op, json.loads(request.content)))
        reply = self.replies[op]
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)


def _call(
    loom: _Loom, arm: str, name: str, args: dict[str, Any], date: str = "2023-05-30"
) -> ToolOutcome:
    async def go() -> ToolOutcome:
        async with httpx.AsyncClient(transport=httpx.MockTransport(loom.handle)) as client:
            d = HttpDispatcher(
                client,
                "http://loom.test/",
                "token",
                org="dev",
                namespace="lme-1",
                allowed=tool_ops(arm),
                observation_date=date,
                ingest_inflight=lambda: 3,
            )
            return await d.call(name, args)

    return asyncio.run(go())


@pytest.mark.parametrize("op", OPS)
def test_op_tool_hides_harness_fields(op: str) -> None:
    schema = op_tool(op)["input_schema"]
    assert not set(schema["properties"]) & HARNESS_FIELDS
    assert not set(schema["required"]) & HARNESS_FIELDS


@pytest.mark.parametrize("op", OPS)
def test_op_tool_hides_mcp_hidden_fields(op: str) -> None:
    listed = listed_descriptor(op)["inputSchema"]["properties"]
    assert "org" not in listed  # the MCP listing never shows it
    props = op_tool(op)["input_schema"]["properties"]
    assert set(props) == set(listed) - HARNESS_FIELDS - set(forced_args(op, ""))


@pytest.mark.parametrize("arm", sorted(ISOLATED_OPS))
def test_arm_tools_offer_no_forced_field(arm: str) -> None:
    # A forced value overrides the model's, so offering the field offers a control
    # that does nothing.
    for tool in agent_arms.arm_tools(arm):
        op = tool_ops(arm)[tool["name"]]
        assert not set(forced_args(op, "2023-05-30")) & set(tool["input_schema"]["properties"])


@pytest.mark.parametrize("op", OPS)
def test_op_tool_uses_mcp_name_and_description(op: str) -> None:
    tool = op_tool(op)
    assert tool["name"] == OPERATIONS_BY_NAME[op].mcp_tool_name
    assert tool["description"] == listed_descriptor(op)["description"] != ""
    assert [t["name"] for t in agent_arms.arm_tools("both")] == [
        OPERATIONS_BY_NAME[o].mcp_tool_name for o in ISOLATED_OPS["both"]
    ]


def test_http_dispatcher_refuses_other_tools() -> None:
    loom = _Loom({})
    name = OPERATIONS_BY_NAME["conversation.search"].mcp_tool_name
    out = _call(loom, "extracted", name, {"query": "tea"})
    assert out.is_error and out.text == f"Unknown tool: {name}" and out.op == ""
    assert loom.sent == []


def test_http_dispatcher_forces_search_arguments() -> None:
    loom = _Loom({"memory.search": {"results": []}})
    model_args = {
        "query": "tea",
        "org": "other",
        "namespace": "elsewhere",
        "namespace_scope": "all",
        "rerank": "llm",
        "observation_date": "yesterday",
        "top_k": 5,
    }
    out = _call(loom, "extracted", "loom_memory_search", model_args)
    assert not out.is_error and out.op == "memory.search"
    op, body = loom.sent[0]
    assert op == "memory.search"
    assert body["org"] == "dev" and body["namespace"] == "lme-1"
    assert body["agent"] == "*" and body["user_id"] == "-"
    assert body["namespace_scope"] == "this" and body["rerank"] == "none"
    assert body["legs"] == ["memory", "sessions"] and body["chunk_max_share"] == 1.0
    assert body["observation_date"] == "2023-05-30"
    assert body["query"] == "tea" and body["top_k"] == 5
    assert out.trace == {"ingest_inflight": 3}


def test_forced_observation_date_is_iso() -> None:
    assert forced_args("memory.search", "2023-05-30")["observation_date"] == "2023-05-30"
    assert "observation_date" not in forced_args("memory.search", "")
    assert forced_args("conversation.search", "2023-05-30") == {"namespace_scope": "this"}
    assert forced_args("conversation.get", "2023-05-30") == {}


@pytest.mark.parametrize(
    ("detail", "fields", "forced"),
    [
        ({"errors": [{"loc": ["body", "rerank"], "msg": "bad"}]}, ["rerank"], True),
        ([{"loc": ["body", "top_k"], "msg": "too big"}], ["top_k"], False),
    ],
)
def test_http_dispatcher_4xx_is_error_result(detail: Any, fields: list[str], forced: bool) -> None:
    loom = _Loom({"memory.search": httpx.Response(422, json={"detail": detail})})
    out = _call(loom, "extracted", "loom_memory_search", {"query": "tea"})
    assert out.is_error and out.op == "memory.search"
    assert str(out.text).startswith("memory.search failed (422): ")
    assert out.trace["error_code"] == "422" and out.trace["refused_fields"] == fields
    assert out.trace["forced_field_refused"] is forced


def test_tool_errors_counted_with_codes() -> None:
    loom = _Loom({"conversation.get": httpx.Response(404, text="no such ref")})
    out = _call(loom, "raw_sessions", "loom_conversation_get", {"ref": "session:x#1"})
    assert out.is_error and out.trace["error_code"] == "404"
    assert out.trace["excerpt"] == "no such ref" and "refused_fields" not in out.trace

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def go() -> ToolOutcome:
        async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
            d = HttpDispatcher(
                client,
                "http://loom.test",
                "t",
                org="dev",
                namespace="n",
                allowed=tool_ops("raw_sessions"),
                observation_date="",
            )
            return await d.call("loom_conversation_search", {"query": "x"})

    out = asyncio.run(go())
    assert out.is_error and out.trace["error_code"] == "transport"
    assert out.trace["search_mode"] == "default"


def test_isolated_results_are_lean() -> None:
    reply = {
        "hits": [
            {"ref": "session:s1#2", "content": "I like tea", "match": "lexical", "score": 1.0}
        ],
        "trace_id": "t1",
    }
    loom = _Loom({"conversation.search": reply})
    args = {"query": "tea"}
    out = _call(loom, "raw_sessions", "loom_conversation_search", args)
    model = OPERATIONS_BY_NAME["conversation.search"].output_model
    rendered = keep_coverage(
        model, reply, mcp_op_result("conversation.search", reply, args, None, toolset="coding")
    )
    assert out.text == json.dumps(rendered, separators=(",", ":"), ensure_ascii=False)
    assert out.matches == {"session:s1#2": "lexical"}


def test_refs_and_memory_keys_extracted() -> None:
    text = (
        'see session:abc-1#3 and "session:def#12", [memory:lme-1/fact-7] and '
        '{"memory_key": "summary:abc-1"}'
    )
    assert refs_in(text) == {"session:abc-1#3", "session:def#12"}
    assert memory_keys_in(text) == {"fact-7", "summary:abc-1"}


def test_chunk_ids_map_to_sessions() -> None:
    assert chunk_sessions_in('{"memory_key":"chunk:s1:0"} chunk:s2:14') == {"s1", "s2"}
    result = {
        "results": [
            {"memory_key": "chunk:s1:0", "source": "chunk"},
            {"memory_key": "summary:s1"},
            {"memory_key": "fact-1"},
            {"memory_key": "fact-2"},
        ]
    }
    assert hit_kinds("memory.search", result) == {"chunk": 1, "summary": 1, "fact": 2}
    assert hit_kinds("conversation.search", result) == {}
