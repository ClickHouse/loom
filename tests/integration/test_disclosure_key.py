"""Publishing x's kept version of a key replaces the key's shared row for every reader of
the target, in this process over HTTP (`disclosure_world`).

x writes the key into `eng` under its own user before any restricted read, which every
reader of `eng` reads; after reading `P`, x's revision is kept for x in `eng`'s shadow.
The disclosure's copy is written where the shared row is, as its next version: l and r
read the kept text, and the kept row stays x's, as it was.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SHADOW,
    TEXT,
    Disclosing,
    disclosing,
    kept_entries,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

KEY = "launch-plan"
SHARED = "The launch moves to spring."


async def _value(d: Disclosing, who: str) -> Any:
    body = {"namespace": ENG, "agent": AGENT, "memory_key": KEY, "user_id": "x"}
    got = await d.w.ok(who, "memory.get", body)
    assert got["found"], (who, got)
    return got["value"]


async def test_publishing_a_kept_version_replaces_the_shared_row(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    first = await d.writes.ok(KEY, SHARED, user_id="x")
    assert first["withheld"] is None, first
    for who in ("l", "r"):
        assert await _value(d, who) == SHARED, who
    memory_id = await d.kept(KEY, w.item_p)
    await d.disclose(memory_id)
    for who in ("x", "l", "r"):
        assert await _value(d, who) == TEXT, who
    heads = await d.writes.heads(KEY)
    kept = [h for h in heads if kept_entries(h["entries"])]
    shared = [h for h in heads if not kept_entries(h["entries"])]
    assert [(h["namespace"], h["user_id"]) for h in kept] == [(SHADOW, "x")], heads
    assert [(h["namespace"], h["user_id"]) for h in shared] == [(ENG, "x")], heads
    assert int(shared[0]["item_set_id"] or 0) == 0
