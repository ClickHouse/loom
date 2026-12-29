"""What a reader no item's list admits is served of the per-item decisions of `eng`, over
HTTP and MCP in this process (`_item_decisions`): its `search.query` answer, every section,
and its `decision.precedents` answer read the same before the mirror's decisions are mined
and after, timings and request ids aside. r is a person neither copy's list names, b a bot
that reads `eng`, and x searching for l's audience a reader whose copy the audience leaves
out.

A defect these fail on: an unadmitted decision's key, citation, quote, title or address in
either answer, or a count, total, coverage entry or calibration that moves when one is
mined. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    CA,
    QUERY,
    TRANSPORTS,
    ItemDecisions,
    served,
    settled,
    unmined,
)
from tests.integration.per_item_world import ENG

pytestmark = pytest.mark.asyncio

# Each reader the items' lists do not admit, with what its search sends beside the query.
READERS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("r", {}),
    ("b", {}),
    ("x", {"audience": "user:l"}),
)


async def _answers(items: ItemDecisions, mcp: bool) -> dict[str, Any]:
    """Each reader's `search.query` answer and, for one that sends no audience (the op
    takes none), its `decision.precedents` answer, settled."""
    read: dict[str, Any] = {}
    for who, sent in READERS:
        body = {"namespace": ENG, "query": QUERY, **sent}
        read[f"{who} search"] = await items.call(who, "search.query", body, mcp=mcp)
        if not sent:
            read[f"{who} precedents"] = await items.precedents(who, mcp=mcp)
    return settled(read)


@pytest.mark.parametrize("mcp", TRANSPORTS)
async def test_an_unadmitted_decision_leaves_no_trace_on_either_read(
    unmined: ItemDecisions,  # noqa: F811
    mcp: bool,
) -> None:
    before = await _answers(unmined, mcp)
    await unmined.mine()
    held = await unmined.decisions()
    assert len(held) == 2, held
    # The decision `A`'s list admits is served to x, so the reads below could serve it.
    x_reads = [h["memory_key"] for h in (await unmined.memory("x", mcp=mcp))["results"]]
    assert x_reads == [k for k, r in held.items() if r["scope"] == CA]
    after = await _answers(unmined, mcp)
    assert after == before
    dumped = json.dumps(after)
    served_at = (unmined.a.uri, str(unmined.b["source_uri"]))
    named = [*held, unmined.mirror, *(uri.rpartition("#")[0] for uri in served_at)]
    assert [n for n in [*named, "Restated", "Mirrored copy"] if n in dumped] == []
