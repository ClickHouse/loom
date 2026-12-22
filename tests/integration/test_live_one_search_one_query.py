# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An agent on the `context` listing gets current rows in two calls, through the real MCP
endpoint in this process, against a registered source on the test's own ClickHouse: one
`loom_search` finds the operation's catalogue hit, and its `next`, sent to `loom_query`
as given, answers the seeded rows. The request ledger holds those two requests of the
connection's agent and nothing else."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._live_targets import LiveTargets, live_targets  # noqa: F401
from tests.integration.fixtures_live import (  # noqa: F401 — fixture reuse
    API_ERRORS,
    live_app,
    mcp,
    registered,
    tool,
)

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

AGENT = "journey"
QUESTION = "error count for service api"


async def test_one_search_and_one_query_answer_the_rows(
    live_app: httpx.AsyncClient, live_targets: LiveTargets, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the search finds no catalogue hit for the operation, when its `next`
    does not run unchanged on `loom_query`, or when the connection made any other
    request."""
    from server.observability import events

    reg = await registered(live_app, mint_test_token, live_targets)
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": AGENT}}
    opened = await mcp(live_app, reg.viewer, "initialize", hello, session=uuid.uuid4().hex)
    session = opened.headers["Mcp-Session-Id"]

    found = await tool(live_app, reg.viewer, "loom_search", {"query": QUESTION}, session=session)
    assert not found.get("isError"), found
    hits = (found["structuredContent"].get("catalog") or {}).get("results") or []
    [hit] = [h for h in hits if h.get("type") == "operation" and h.get("name") == reg.address()]
    assert hit["next"]["tool"] == "loom_query", hit

    arguments = hit["next"]["arguments"]
    answered = await tool(live_app, reg.viewer, "loom_query", arguments, session=session)
    assert not answered.get("isError"), answered
    [call] = answered["structuredContent"]["calls"]
    assert call["status"] == "ok", call
    [row] = call["rows"]
    assert row["service"] == "api" and int(row["n"]) == API_ERRORS, call

    await events.get_emitter().flush_now()

    async def operations() -> list[str]:
        rows = ch_client.query(
            "SELECT operation FROM loom.agent_events WHERE org = {org:String}"
            " AND agent = {agent:String} AND transport = 'mcp' AND kind = 'request'"
            " ORDER BY ts",
            parameters={"org": reg.org, "agent": AGENT},
        ).result_rows
        return [row[0] for row in rows]

    async def both() -> list[str] | None:
        ops = await operations()
        return ops if len(ops) >= 2 else None

    landed = await eventually(both, description="the connection's two request rows land")
    assert landed == ["search.query", "live.query"]
