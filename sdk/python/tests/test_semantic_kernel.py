"""loom_plugin: ClickHouse Loom as a Semantic Kernel plugin over a fake agent.
Names and schemas match the tool specs, a recall and a document search post the
scope, and a code namespace adds the code index tool."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from typing import Any

import pytest
from _toolset_fake import LISTING, REPLY, loaded_toolset
from loom import Agent, SyncAgent
from loom.code_tools import CODE_TOOL_SPEC
from loom.errors import LoomError
from loom.integrations.semantic_kernel import DOCUMENT_SPEC, loom_plugin
from loom.tools import LOOM_TOOL_SPECS
from loom.transport import CallResult
from semantic_kernel import Kernel
from semantic_kernel.agents import ChatCompletionAgent
from semantic_kernel.connectors.ai.function_calling_utils import (
    kernel_function_metadata_to_function_call_format,
)
from semantic_kernel.exceptions import FunctionExecutionException, KernelInvokeException

_HIT = {
    "source_uri": "docs/seats.md",
    "chunk_idx": 2,
    "content": "Window seats are preferred.",
    "tags": ["seats"],
    "distance": 0.1,
    "similarity": 0.9,
    "section": "Preferences",
    "code_state": "changed",
    "stale_note": "the section names a function that moved",
}


class _FakeAgent:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self._reply = reply
        self.namespace = "support"
        self.org = "acme"

    async def call(self, op: str, body: dict[str, Any], **scope: Any) -> dict[str, Any]:
        self.calls.append((op, dict(body), scope))
        return self._reply


def _schema(plugin: Any, name: str) -> dict[str, Any]:
    shaped = kernel_function_metadata_to_function_call_format(plugin[name].metadata)
    return shaped["function"]


def _invoke(plugin: Any, name: str, **arguments: Any) -> Any:
    kernel = Kernel()
    kernel.add_plugin(plugin)

    async def run() -> Any:
        result = await kernel.invoke(plugin[name], **arguments)
        assert result is not None
        return result.value

    return asyncio.run(run())


def test_schemas_match_the_specs() -> None:
    plugin = loom_plugin(_FakeAgent({}), code_namespace="repo")  # type: ignore[arg-type]
    expected = [CODE_TOOL_SPEC, *LOOM_TOOL_SPECS, DOCUMENT_SPEC]
    assert plugin.name == "Loom"
    assert set(plugin.functions) == {spec["name"] for spec in expected}
    assert plugin.description == "ClickHouse Loom memory, document search and the code index."
    for spec in expected:
        shaped = _schema(plugin, spec["name"])
        assert shaped["name"] == f"Loom-{spec['name']}"
        assert shaped["description"] == spec["description"]
        parameters = shaped["parameters"]
        assert parameters["properties"] == spec["parameters"]["properties"]
        assert parameters["required"] == spec["parameters"]["required"]


def test_only_keeps_a_subset() -> None:
    plugin = loom_plugin(  # type: ignore[arg-type]
        _FakeAgent({}), only=["loom_recall", "loom_search_documents"]
    )
    assert list(plugin.functions) == ["loom_recall", "loom_search_documents"]
    assert plugin.description == "ClickHouse Loom memory and document search."


def test_recall_posts_memory_search_in_scope() -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    async def post(path: str, payload: dict[str, Any], *a: Any, **kw: Any) -> dict[str, Any]:
        posts.append((path, dict(payload)))
        return {"results": []}

    agent = Agent(org="acme", namespace="support", agent="bot", base_url="http://x", api_key="k")
    agent.transport.post = post  # type: ignore[method-assign]
    plugin = loom_plugin(agent, user_id="alice", only=["loom_recall"])
    assert _invoke(plugin, "loom_recall", query="seat", top_k=2) == '{"memories":[]}'
    ((path, body),) = posts
    assert path == "/v1/memory.search"
    assert (body["query"], body["top_k"], body["user_id"]) == ("seat", 2, "alice")


def test_document_search_posts_knowledge_search() -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    async def post(path: str, payload: dict[str, Any], *a: Any, **kw: Any) -> dict[str, Any]:
        posts.append((path, dict(payload)))
        return {"results": [_HIT]}

    agent = Agent(org="acme", namespace="support", agent="bot", base_url="http://x", api_key="k")
    agent.transport.post = post  # type: ignore[method-assign]
    plugin = loom_plugin(agent, user_id="alice", only=["loom_search_documents"])
    document = json.loads(_invoke(plugin, "loom_search_documents", query="seat", top_k=2))
    assert document["documents"] == [
        {
            "source": "support/docs/seats.md#2",
            "content": "Window seats are preferred.",
            "similarity": 0.9,
            "section": "Preferences",
            "tags": ["seats"],
            "code_state": "changed",
            "stale_note": "the section names a function that moved",
        }
    ]
    ((path, body),) = posts
    assert path == "/v1/knowledge.search"
    assert (body["query"], body["top_k"], body["user_id"]) == ("seat", 2, "alice")


def test_code_namespace_adds_the_code_index_tool() -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    async def post_with_meta(path: str, payload: dict[str, Any], *a: Any, **kw: Any) -> CallResult:
        posts.append((path, dict(payload)))
        return CallResult(
            data={"results": []},
            status=200,
            request_id="req-1",
            schema_version="1",
            server_timing_ms=None,
            rate_limit=None,
            attempts=1,
        )

    agent = Agent(org="acme", namespace="support", agent="bot", base_url="http://x", api_key="k")
    agent.transport.post_with_meta = post_with_meta  # type: ignore[method-assign]
    plugin = loom_plugin(agent, code_namespace="repo", only=["loom_code_lookup"])
    result = json.loads(_invoke(plugin, "loom_code_lookup", kind="search", target="seat map"))
    assert result["op"] == "code.search"
    assert result["request_id"] == "req-1"
    assert result["scope"] == {"org": "acme", "namespace": "repo"}
    ((path, body),) = posts
    assert path == "/v1/code.search"
    assert body["query"] == "seat map"
    assert body["namespace"] == "repo"


def test_a_loom_error_is_a_failed_result() -> None:
    plugin = loom_plugin(_FakeAgent({}), only=["loom_search_documents"])  # type: ignore[arg-type]
    assert _invoke(plugin, "loom_search_documents", query="").startswith(
        "loom_search_documents failed:"
    )


def test_a_non_integer_top_k_is_refused_before_the_call() -> None:
    fake = _FakeAgent({})
    plugin = loom_plugin(fake, only=["loom_search_documents"])  # type: ignore[arg-type]
    kernel = Kernel()
    kernel.add_plugin(plugin)
    with pytest.raises((FunctionExecutionException, KernelInvokeException)):
        asyncio.run(kernel.invoke(plugin["loom_search_documents"], query="seat", top_k="five"))
    assert fake.calls == []


def test_max_result_chars_drops_the_lowest_ranked_passages() -> None:
    long = {**_HIT, "content": "x" * 500, "code_state": "", "stale_note": ""}
    plugin = loom_plugin(  # type: ignore[arg-type]
        _FakeAgent({"results": [long, long]}),
        only=["loom_search_documents"],
        max_result_chars=200,
    )
    out = _invoke(plugin, "loom_search_documents", query="seat")
    parsed = json.loads(out)
    assert parsed["documents"] == []
    assert parsed["omitted"] == 2
    assert len(out) <= 200


def test_a_loaded_toolset_replaces_the_verbs() -> None:
    agent, _helper, calls = loaded_toolset()
    plugin = loom_plugin(agent, tools=_helper)
    assert list(plugin.functions) == [item["name"] for item in LISTING]
    assert (
        _schema(plugin, "loom_search")["parameters"]["properties"]
        == LISTING[0]["inputSchema"]["properties"]
    )
    assert _invoke(plugin, "loom_search", query="runbook") == REPLY
    assert [call["name"] for call in calls] == ["loom_search"]
    with pytest.raises(LoomError, match="code_namespace"):
        loom_plugin(agent, tools=_helper, code_namespace="repo")


def test_a_sync_agent_is_refused() -> None:
    with pytest.raises(TypeError, match="loom.Agent"):
        loom_plugin(object.__new__(SyncAgent))


def test_without_semantic_kernel_the_import_names_the_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in list(sys.modules):
        if name == "semantic_kernel" or name.startswith("semantic_kernel."):
            monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "loom.integrations.semantic_kernel", raising=False)
    with pytest.raises(ImportError, match=r"clickhouse-loom\[semantic-kernel\]"):
        importlib.import_module("loom.integrations.semantic_kernel")


def test_the_plugin_is_a_kernel_plugin_and_an_agent_plugin() -> None:
    plugin = loom_plugin(_FakeAgent({}), only=["loom_recall"])  # type: ignore[arg-type]
    kernel = Kernel()
    kernel.add_plugin(plugin)
    assert kernel.plugins["Loom"] is plugin
    assistant = ChatCompletionAgent(name="helper", plugins=[plugin])
    assert assistant.kernel.plugins["Loom"] is plugin
