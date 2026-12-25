"""`automatic_read` over a fake Loom agent, for the adapter tests: the read a recall
callback sends is answered by the fake's own typed search, called with the body's fields
and the identity given as keyword arguments under the names the wire gives them, and its
result is sent back as the server sends it. A fake agent class takes it as
`automatic_read = automatic_read` (or `automatic_read_sync` for a `SyncAgent`), and as
`call = automatic_read` for a search sent as a plain `call`."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import Any

import httpx
from loom.memory import MemorySearchResult


def memory_answer(result: MemorySearchResult) -> dict[str, Any]:
    """A `memory.search` answer as the server sends it."""
    return {"results": [dataclasses.asdict(hit) for hit in result], "abstain": result.abstain}


def knowledge_answer(hits: list[Any], **more: Any) -> dict[str, Any]:
    """A `knowledge.search` answer as the server sends it."""
    return {"results": [dataclasses.asdict(hit) for hit in hits], **more}


def _split(body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    return body["query"], {name: value for name, value in body.items() if name != "query"}


async def automatic_read(
    agent: Any, op: str, body: Mapping[str, Any], **identity: Any
) -> dict[str, Any]:
    """`Agent.automatic_read` of a search, answered by `agent`'s fake client."""
    query, fields = _split(body)
    if op == "memory.search":
        return memory_answer(await agent.memory.search(query, **fields, **identity))
    if op == "knowledge.search":
        return knowledge_answer(await agent.knowledge.search(query, **fields, **identity))
    raise AssertionError(f"no fake read for {op}")


def automatic_read_sync(
    agent: Any, op: str, body: Mapping[str, Any], **identity: Any
) -> dict[str, Any]:
    """`SyncAgent.automatic_read` of a search, answered by `agent`'s fake client."""
    query, fields = _split(body)
    if op == "memory.search":
        return memory_answer(agent.memory.search(query, **fields, **identity))
    if op == "knowledge.search":
        return knowledge_answer(agent.knowledge.search(query, **fields, **identity))
    raise AssertionError(f"no fake read for {op}")


def recorded(
    transport: Any,
    answer: dict[str, Any] | None = None,
    sent: list[tuple[str, dict[str, Any], httpx.Headers]] | None = None,
) -> list[tuple[str, dict[str, Any], httpx.Headers]]:
    """Answer every request a real client's `transport` sends with `answer` (no results by
    default), keeping its path, body and headers in `sent` (a new list by default)."""
    sent = [] if sent is None else sent

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content), request.headers))
        return httpx.Response(200, json=answer if answer is not None else {"results": []})

    transport._client = httpx.AsyncClient(
        base_url="http://x", transport=httpx.MockTransport(respond)
    )
    return sent


#: The fields every recall body pins beside its own (`loom.memory._recall_body`): the typed
#: client's wire defaults and the stored clip with no ranking terms.
RECALL_PINS: dict[str, Any] = {
    "scope": "private",
    "search_mode": "rrf",
    "alpha": 0.5,
    "auto_touch": True,
    "bodies": "full",
    "explain": False,
}
