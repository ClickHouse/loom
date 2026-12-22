# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An agent on the `context` listing gets current rows in two calls, through the real MCP
endpoint in this process, against a registered source on the test's own ClickHouse: one
`loom_search` finds the operation's catalogue hit beside the schema card of the table it
reads, and its `next`, sent to `loom_query` as given, answers the seeded rows. The request
ledger holds the connection's handshake and those two requests of its agent, and nothing
else."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.live.domain.cards import card_address
from server.transport.mcp_primer import INITIALIZE_OP
from tests.integration import _catalog
from tests.integration._eventually import eventually
from tests.integration._live_targets import LiveTargets, live_targets, token  # noqa: F401
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import (  # noqa: F401 — fixture reuse
    API_ERRORS,
    NAME,
    NAMESPACE,
    admin_token,
    live_app,
    registered,
)

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

AGENT = "journey"
QUESTION = "error count for service api"
CONTEXT = "?toolset=context"


async def test_one_search_and_one_query_answer_the_rows(
    live_app: httpx.AsyncClient, live_targets: LiveTargets, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the search finds no catalogue hit for the operation or no schema card of
    its table, when its `next` does not run unchanged on `loom_query`, or when the
    connection made any other request."""
    from server.observability import events

    org = unique_org("live-journey")
    admin = admin_token(mint_test_token, org)
    source = await registered(
        live_app,
        admin,
        org,
        NAMESPACE,
        name=NAME,
        spec="spec_parity.json",
        targets=live_targets,
    )
    [address] = [op["address"] for op in source["operations"]]
    viewer = token(mint_test_token, org, NAMESPACE, "viewer")
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": AGENT}}
    opened = await _catalog.mcp_request(live_app, viewer, "initialize", hello, CONTEXT)
    session = opened.headers["Mcp-Session-Id"]

    found = await _catalog.mcp(
        live_app, viewer, "loom_search", {"query": QUESTION}, CONTEXT, session=session
    )
    hits = (found.get("catalog") or {}).get("results") or []
    [hit] = [h for h in hits if h.get("type") == "operation" and h.get("name") == address]
    assert hit["next"]["tool"] == "loom_query", hit
    # The schema card of the table the operation reads is a document of the namespace.
    card = card_address(NAME, f"{live_targets.database}.errors")
    documents = [h["source_uri"] for h in (found.get("knowledge") or {}).get("results") or []]
    assert card in documents, documents

    arguments = hit["next"]["arguments"]
    answered = await _catalog.mcp(
        live_app, viewer, "loom_query", arguments, CONTEXT, session=session
    )
    [call] = answered["calls"]
    assert call["status"] == "ok", call
    [row] = call["rows"]
    assert row["service"] == "api" and int(row["n"]) == API_ERRORS, call

    await events.get_emitter().flush_now()

    async def operations() -> list[str]:
        rows = ch_client.query(
            "SELECT operation FROM loom.agent_events WHERE org = {org:String}"
            " AND agent = {agent:String} AND transport = 'mcp' AND kind = 'request'"
            " ORDER BY ts",
            parameters={"org": org, "agent": AGENT},
        ).result_rows
        return [row[0] for row in rows]

    async def three() -> list[str] | None:
        ops = await operations()
        return ops if len(ops) >= 3 else None

    # The handshake files a row too: its instructions inline the viewer's profile.
    landed = await eventually(three, description="the connection's three request rows land")
    assert landed == [INITIALIZE_OP, "search.query", "live.query"]
