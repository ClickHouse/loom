"""A fresh read answers alike on MCP and the Python SDK, through the server in this
process against the stores: `loom_fetch` with `fresh` on the `context` listing and
`agent.knowledge.get(uri, fresh=True)` give a synced page the same state, change flag and
status, each read at the time of its own call. Once the page changes upstream, both say
it changed and serve the same live text."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration import _catalog
from tests.integration._cli_in_process import answer_here, served_by
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import STORED, STORED_REVISION, fresh_item, in_thread

pytestmark = pytest.mark.usefixtures("ch_target_required")

MOVED = "The plan moved: the west wing opens first."
# The fields of a fresh answer both surfaces carry alike; `read_at` is checked apart.
COMPARED = ("state", "changed", "status", "revision", "text")


def _compared(fresh: dict[str, Any]) -> dict[str, Any]:
    """`fresh` by the compared fields, without those MCP's lean answer leaves out: a
    null or an empty text."""
    return {name: fresh[name] for name in COMPARED if fresh.get(name) not in (None, "")}


def _read_at(fresh: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(str(fresh["read_at"]).replace("Z", "+00:00"))


async def _both(
    client: httpx.AsyncClient,
    bearer: str,
    org: str,
    ns: str,
    uri: str,
) -> dict[str, dict[str, Any]]:
    """The `fresh` answer of each surface, after checking each was read during its call."""
    from loom import Agent

    out: dict[str, dict[str, Any]] = {}
    began = datetime.now(UTC)
    arguments = {"source_uri": uri, "namespace": ns, "fresh": True}
    shown = await _catalog.mcp(client, bearer, "loom_fetch", arguments, "?toolset=context")
    ended = datetime.now(UTC)
    out["mcp"] = shown["fresh"]
    assert began <= _read_at(out["mcp"]) <= ended

    async def read() -> dict[str, Any]:
        async with Agent(
            org=org, namespace=ns, agent="reader", api_key=bearer, base_url="http://test"
        ) as agent:
            got = await agent.knowledge.get(uri, fresh=True)
            assert got is not None and got["content"] == STORED, got
            fresh: dict[str, Any] = got["fresh"]
            return fresh

    began = datetime.now(UTC)
    out["python"] = await in_thread(read)
    ended = datetime.now(UTC)
    assert began <= _read_at(out["python"]) <= ended
    return out


async def test_a_fresh_read_answers_alike_on_mcp_and_the_sdk(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the two surfaces answer a fresh read of the same page with another
    state, change flag, status or live text, or a `read_at` outside the call."""
    from server.clients import notion

    org, ns = unique_org("fresh-parity"), "fresh-parity"
    upstream = {"edited": STORED_REVISION, "text": STORED}

    async def page(token: Any, asked: str) -> dict[str, Any]:
        return {"last_edited_time": upstream["edited"], "properties": {}}

    async def page_blocks(token: Any, asked: str, **_: Any) -> list[dict[str, Any]]:
        text = upstream["text"]
        return [{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": text}]}}]

    monkeypatch.setattr(notion, "page", page)
    monkeypatch.setattr(notion, "page_blocks", page_blocks)
    async with fresh_item(mint_test_token, monkeypatch, org, ns) as (client, headers, uri):
        bearer = headers["Authorization"].removeprefix("Bearer ")
        answer_here(served_by(client), monkeypatch, tmp_path, token=bearer)

        same = await _both(client, bearer, org, ns, uri)
        assert _compared(same["mcp"]) == _compared(same["python"])
        assert (same["mcp"]["state"], same["mcp"]["changed"]) == ("present", False)

        upstream.update(edited="2026-03-01T09:00:00.000Z", text=MOVED)
        moved = await _both(client, bearer, org, ns, uri)
        assert _compared(moved["mcp"]) == _compared(moved["python"])
        assert (moved["mcp"]["state"], moved["mcp"]["changed"]) == ("present", True)
        assert MOVED in moved["mcp"]["text"]
