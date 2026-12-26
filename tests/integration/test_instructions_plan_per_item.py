"""memory.instructions_plan and the rules whose label carries items, in this process over
HTTP on a server that requires a token (`per_item_world`).

The two rows of `eng~derived` carry the copy `P`, whose list names x and l, and are tagged
for one repository. The plan adds neither and counts neither, for anyone: an instruction
file reaches readers no item's list was checked for. It names both in `private`, by key
and id with the namespace they belong to, for x, whom every item's list admits, and for
none of r, whom the list leaves out, and bot b, whom the label's entries admit.

Two more keys go the same way: one bot w keeps for x, named to x only when the plan is for
x, and one whose line the sent file holds, revised in run w0 so its version under `eng` is
deleted (`labels.SUPERSEDED_TRACE`) and the next one stored in the shadow under `P`'s
label. That line stays as the file holds it, for every caller alike.
"""

from __future__ import annotations

import hashlib

import pytest

from server.memory.app.labels import SUPERSEDED_TRACE
from server.memory.domain.instruction_lines import marker_for
from tests.integration.label_world import labelled_reads as labelled_reads
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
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


async def _carry_p(w: PerItemWorld, key: str) -> None:
    """Store the shadow's rows of `key` again, a version up, under the label that carries
    `P`, as a write that read `P` would store them."""
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " {label:UInt64} AS label_set_id) FROM (SELECT * FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String} AND memory_key = {key:String})",
        {"org": w.org, "shadow": SHADOW, "label": w.label, "key": key},
    )


async def _set(w: PerItemWorld, key: str, value: str, *, run: bool, **body: object) -> str:
    """Write `key` into `eng` as bot w, in run w0 when `run`; answer the stored id."""
    sent = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": value, **body}
    headers = {"X-Loom-Run-Id": "w0"} if run else {}
    return str((await w.ok("w", "memory.set", sent, **headers))["memory_id"])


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


async def test_a_kept_rule_is_named_to_its_user_and_a_moved_line_stays(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    rule = "Standups move to Tuesday."
    cited = await _set(w, "standup", rule, run=False, tags=[TAG])
    await _set(w, "standup", "Standups move to Wednesday.", run=True)
    await _set(
        w, "discounts", "Discounts above ten percent need two approvers.", run=True, user_id="x"
    )
    for key in ("standup", "discounts"):
        await _carry_p(w, key)
    await _tag(w)
    head = await w.store.query_all(
        "SELECT source_trace, tombstoned_at IS NULL AS live FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {eng:String} AND memory_id = {id:UUID}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "eng": ENG, "id": cited},
    )
    assert [(r["source_trace"], r["live"]) for r in head] == [(SUPERSEDED_TRACE, 0)]
    marker = marker_for(cited, hashlib.sha256(rule.encode()).hexdigest())
    text = f"# App\n- {rule} <!-- {marker} -->\n"
    body = {
        "repo": TAG,
        "namespaces": [ENG],
        "client": "claude-code",
        "files": [{"path": "AGENTS.md", "text": text}],
    }
    team = {*ROWS, "standup"}
    for who, user_id, private in (
        ("x", "-", team),
        ("x", "x", team | {"discounts"}),
        ("r", "x", set()),
        ("b", "x", set()),
    ):
        out = await w.ok(who, "memory.instructions_plan", body | {"user_id": user_id})
        assert {p["key"] for p in out.get("private", [])} == private, (who, user_id)
        lines = [out.get(k, []) for k in ("added", "updated", "removed", "edits")]
        assert (lines, out.get("new_text")) == ([[], [], [], []], None), (who, out)
