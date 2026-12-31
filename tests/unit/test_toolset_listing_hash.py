"""The SDK tool helper hashes a listing as the server and the benchmark harness do.

`ToolsetTools.listing_sha256()` is the SHA-256 of `[name, description, inputSchema]`
per tool in canonical JSON: the server's `listing_hash` and the harness's
`tools_sha256` over the same rows, on `core+context` too, whose numbers include floats
such as `1.0` that a JavaScript number prints differently. The TypeScript helper hashes
the same text, keeping each number of the answer as the server printed it, so
`canonical_json` and `canonicalJson` print each shared vector alike, and both helpers hash
each shared listing to the digest the server's `listing_hash` gives it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent
from loom._canonical_json import canonical_json
from loom._mcp_client import PROTOCOL_VERSION

from bench import agent_arms
from server.transport import mcp_tools
from server.transport.mcp_schemas import listing_hash

TESTDATA = Path(__file__).resolve().parents[2] / "sdk" / "testdata"
VECTORS = TESTDATA / "canonical_json_vectors.json"
# `tools/list` answers as a server prints them, each with its `listing_hash`; the
# TypeScript helper's tests hash the same text.
LISTINGS = TESTDATA / "listing_hash_vectors.json"


def _listing(toolset: str) -> list[dict[str, Any]]:
    return asyncio.run(mcp_tools._tools_descriptor(toolset=toolset))


def _served(tools: list[dict[str, Any]]) -> httpx.MockTransport:
    """An MCP server that lists `tools` on one page."""

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        result: dict[str, Any] = {"tools": tools}
        if body["method"] == "initialize":
            toolset = request.url.params["toolset"]
            result = {"protocolVersion": PROTOCOL_VERSION, "_meta": {"loom": {"toolset": toolset}}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    return httpx.MockTransport(handle)


def _helper_hash(toolset: str, listing: list[dict[str, Any]]) -> str:
    """`listing_sha256()` of the helper on `toolset`, served `listing`."""

    async def hashed() -> str:
        agent = Agent("acme", "support", "bot", api_key="k", mentor_brief=False)
        agent.transport._client = httpx.AsyncClient(
            base_url="http://example.invalid", transport=_served(listing)
        )
        try:
            return (await agent.tools(toolset=toolset).load()).listing_sha256()
        finally:
            await agent.close()

    return asyncio.run(hashed())


@pytest.mark.parametrize("toolset", ["context", "core+context"])
def test_the_helper_hash_is_the_server_and_harness_hash(toolset: str) -> None:
    listing = _listing(toolset)
    rows = [[t["name"], t["description"], t["inputSchema"]] for t in listing]
    digest = _helper_hash(toolset, listing)
    assert digest == listing_hash(listing) == agent_arms.tools_sha256(rows)


@pytest.mark.parametrize(
    "vector", json.loads(LISTINGS.read_text(encoding="utf-8")), ids=lambda v: v["name"]
)
def test_each_shared_listing_hashes_to_the_servers_digest(vector: dict[str, Any]) -> None:
    tools = json.loads(vector["text"])["tools"]
    assert listing_hash(tools) == vector["sha256"]
    assert _helper_hash("core+context", tools) == vector["sha256"]


@pytest.mark.parametrize(
    "vector", json.loads(VECTORS.read_text(encoding="utf-8")), ids=lambda v: v["name"]
)
def test_canonical_json_prints_each_shared_vector(vector: dict[str, Any]) -> None:
    """A vector holds a `value`, or the `text` of an answer as the server prints it."""
    value = vector["value"] if "value" in vector else json.loads(vector["text"])
    assert canonical_json(value) == vector["json"]
    assert agent_arms.canonical_json(value) == vector["json"]
