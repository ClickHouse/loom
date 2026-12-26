"""A loaded `agent.tools(toolset=...)` helper over a fake MCP server, for the adapter
tests: the server lists `LISTING` and answers each `tools/call` with `REPLY`."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from loom import Agent, ToolsetTools
from loom._mcp_client import PROTOCOL_VERSION

REPLY = "listed result"
LISTING: list[dict[str, Any]] = [
    {
        "name": "loom_search",
        "description": "Search the namespace's documents and memories.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "loom_fetch",
        "description": "Read documents by source URI.",
        "inputSchema": {
            "type": "object",
            "properties": {"source_uri": {"type": "string"}},
            "required": ["source_uri"],
        },
    },
]


def _answer(request: httpx.Request, calls: list[dict[str, Any]]) -> httpx.Response:
    if request.method == "DELETE":
        return httpx.Response(200, json={})
    body = json.loads(request.content)
    method = body.get("method")
    if method == "notifications/initialized":
        return httpx.Response(202)
    if method == "initialize":
        meta = {"loom": {"toolset": request.url.params["toolset"], "reply_chars": None}}
        result: dict[str, Any] = {"protocolVersion": PROTOCOL_VERSION, "_meta": meta}
        headers = {"Mcp-Session-Id": "s1"}
    elif method == "tools/list":
        result, headers = {"tools": LISTING}, {}
    else:
        calls.append(body["params"])
        result, headers = {"content": [{"type": "text", "text": REPLY}]}, {}
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}, headers=headers
    )


def loaded_toolset() -> tuple[Agent, ToolsetTools, list[dict[str, Any]]]:
    """An Agent, its loaded `context` helper, and the `tools/call` params it sends."""
    calls: list[dict[str, Any]] = []
    agent = Agent("acme", "support", "bot", api_key="k", mentor_brief=False)
    agent.transport._client = httpx.AsyncClient(
        base_url="http://example.invalid",
        transport=httpx.MockTransport(lambda request: _answer(request, calls)),
    )
    tools = asyncio.run(agent.tools(toolset="context").load())
    return agent, tools, calls
