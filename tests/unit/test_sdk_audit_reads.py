"""The Python SDK's read receipt iterator: it follows each page's `next` as the server
named it, across pages, and stops at a page that names none; it sends no namespace unless
one is given (the caller's org-level view), and the reader filter as a list."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from loom import Agent


def _served(pages: list[dict[str, Any]], call: Callable[[Agent], Any]) -> list[dict[str, Any]]:
    """The bodies `call` posts to `/v1/audit.reads`, each answered by the next of `pages`."""
    sent: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audit.reads"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=pages[len(sent) - 1])

    async def run() -> None:
        agent = Agent(org="acme", namespace="team", agent="a", api_key="k", base_url="http://t")
        agent.transport._client = httpx.AsyncClient(
            transport=httpx.MockTransport(reply), base_url="http://t"
        )
        try:
            await call(agent)
        finally:
            await agent.close()

    asyncio.run(run())
    return sent


def _page(ids: list[str], arguments: dict[str, Any] | None) -> dict[str, Any]:
    page: dict[str, Any] = {"rows": [{"receipt_id": i} for i in ids], "since": "", "until": ""}
    page["next"] = {"op": "audit.reads", "arguments": arguments} if arguments else None
    return page


def test_the_iterator_follows_next_across_pages_and_stops_without_it() -> None:
    second = {"org": "acme", "bot": "desk", "limit": 2, "cursor": "c2", "since": "s", "until": "u"}
    third = {**second, "cursor": "c3"}
    pages = [_page(["r1", "r2"], second), _page(["r3", "r4"], third), _page(["r5"], None)]
    seen: list[str] = []

    async def walk(agent: Agent) -> None:
        async for row in agent.audit.reads(bot="desk", limit=2):
            seen.append(row["receipt_id"])

    sent = _served(pages, walk)
    assert seen == ["r1", "r2", "r3", "r4", "r5"]
    assert sent == [{"org": "acme", "limit": 2, "bot": "desk"}, second, third]


def test_a_call_sends_no_namespace_unless_given_and_the_actors_as_a_list() -> None:
    async def first(agent: Agent) -> None:
        await agent.audit.reads_page(actor=["a", "b"])

    (body,) = _served([_page([], None)], first)
    assert "namespace" not in body and body["actor"] == ["a", "b"]

    at = datetime(2026, 12, 1, tzinfo=UTC)

    async def named(agent: Agent) -> None:
        await agent.audit.reads_page(
            namespace="team", since=at, item={"kind": "document", "key": "doc-1"}
        )

    (body,) = _served([_page([], None)], named)
    assert body["namespace"] == "team" and body["since"] == at.isoformat()
    assert body["item"] == {"kind": "document", "key": "doc-1"}
    assert not {"until", "cursor", "person", "bot"} & set(body)


def test_the_run_filter_is_sent_on_the_first_page_and_never_as_the_identity_key() -> None:
    """`run` lists one run's receipts; `run_id` is the identity key, which no filter
    names."""

    async def walk(agent: Agent) -> None:
        async for _ in agent.audit.reads(run="run-1"):
            pass

    (body,) = _served([_page([], None)], walk)
    assert body["run"] == "run-1" and "run_id" not in body
