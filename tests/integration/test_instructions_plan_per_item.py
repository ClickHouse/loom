"""memory.instructions_plan and the rules whose label carries items, in this process over
HTTP on a server that requires a token (`per_item_world`).

The two rows of `eng~derived` carry the copy `P`, whose list names x and l, and are tagged
for one repository. The plan adds neither and counts neither, for anyone: an instruction
file reaches readers no item's list was checked for. It names both in `private`, by key
and id with the namespace they belong to, for x, whom every item's list admits, and for
none of r, whom the list leaves out, and bot b, whom the label's entries admit.
"""

from __future__ import annotations

import pytest

from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    ENG,
    ROWS,
    SHADOW,
    PerItemWorld,
    per_item,
    served,
)

pytestmark = pytest.mark.asyncio

TAG = "repo:0a1b2c3d4e"


async def _tag(w: PerItemWorld) -> None:
    """Store the shadow's rows again, a version up, tagged for the repository."""
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " arrayConcat(tags, [{tag:String}]) AS tags) FROM (SELECT * FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND label_set_id = {label:UInt64})",
        {"org": w.org, "shadow": SHADOW, "tag": TAG, "label": w.label},
    )


async def test_rules_on_items_are_named_private_only_to_whom_every_list_admits(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    await _tag(w)
    body = {"repo": TAG, "namespaces": [ENG], "client": "claude-code", "files": []}
    named = await w.ok("x", "memory.instructions_plan", body)
    assert sorted(p["key"] for p in named["private"]) == sorted(ROWS)
    assert {p["namespace"] for p in named["private"]} == {ENG}
    assert (named["added"], named["scanned"]["repo_tagged"]) == ([], 0)
    for who in ("r", "b"):
        out = await w.ok(who, "memory.instructions_plan", body)
        assert (out["private"], out["added"], out["scanned"]["repo_tagged"]) == ([], [], 0), who
        assert out["reason"] == named["reason"]
    assert not any(text in str(named) for text in ROWS.values())
