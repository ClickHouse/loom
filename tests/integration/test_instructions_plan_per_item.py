"""memory.instructions_plan and the rules whose label carries items, in this process over
HTTP on a server that requires a token (`per_item_world`).

The two rows of `eng~derived` carry the copy `P`, whose list names x and l, and are tagged
for one repository as rules a person stated. The plan adds neither and counts neither, for
anyone: an instruction file reaches readers no item's list was checked for. It names both
in `restricted`, by key and id with the namespace they belong to, for x, whom every item's
list admits, and for none of r, whom the list leaves out, and bot b, whom the label's entries
admit. Checking `P`'s list reads no item, so no answer is marked `mirrored`. Once one row is
disclosed (stored again under the label of its entries alone, as a disclosure drops a
labelled row's items in place), every caller's plan proposes it as any team rule, and only
the other is named restricted to x.

Two more keys go the same way: one bot w keeps for x, named to x only when the plan is for
x, and one whose line the sent file holds, revised in run w0 so its version under `eng` is
deleted (`labels.SUPERSEDED_TRACE`) and the next one stored in the shadow under `P`'s
label. That line stays as the file holds it, for every caller alike, until x discloses the
shadow version from the dashboard (`memory.update_by_id`, `disclosure_world`), which stores
it again without its items: every caller's plan then rewrites the line from it, as for any
team rule, and names the key restricted no more.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from server.core.label_scope import label_identity
from server.memory.app.labels import SUPERSEDED_TRACE
from server.memory.domain.instruction_lines import marker_for
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    Disclosing,
    disclosing,
    writes,
)
from tests.integration.label_world import labelled_reads as labelled_reads
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    R1,
    ROWS,
    SHADOW,
    PerItemWorld,
    per_item,
    served,
)

pytestmark = pytest.mark.asyncio

TAG = "repo:0a1b2c3d4e"
# The tags of a rule a person stated in a coding session.
STATED = ["source:claude-code", "source_role:user"]


async def _tag(w: PerItemWorld) -> None:
    """Store the shadow's rows again, a version up, tagged for the repository as rules a
    person stated."""
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " arrayConcat(tags, {tags:Array(String)}) AS tags) FROM (SELECT * FROM loom.memory"
        " FINAL WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND label_set_id = {label:UInt64})",
        {"org": w.org, "shadow": SHADOW, "tags": [TAG, *STATED], "label": w.label},
    )


async def _relabel(w: PerItemWorld, key: str, label: int) -> None:
    """Store the shadow's rows of `key` again, a version up, under the label set `label`."""
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " {label:UInt64} AS label_set_id) FROM (SELECT * FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String} AND memory_key = {key:String})",
        {"org": w.org, "shadow": SHADOW, "label": label, "key": key},
    )


async def _shadow_id(w: PerItemWorld, key: str) -> str:
    """The memory id of `key`'s live version in the shadow."""
    (row,) = await w.store.query_all(
        "SELECT toString(memory_id) AS id FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {shadow:String} AND memory_key = {key:String}"
        " AND tombstoned_at IS NULL SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "shadow": SHADOW, "key": key},
    )
    return str(row["id"])


async def _plan(w: PerItemWorld, who: str, body: dict[str, Any]) -> Any:
    """The plan for `who`, which no mirror read marks."""
    out = await w.ok(who, "memory.instructions_plan", body)
    assert "mirrored" not in out, who
    assert not any("mirror" in note for note in out.get("degraded", [])), (who, out)
    return out


async def _set(w: PerItemWorld, key: str, value: str, *, run: bool, **body: object) -> str:
    """Write `key` into `eng` as bot w, in run w0 when `run`; answer the stored id."""
    sent = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": value, **body}
    headers = {"X-Loom-Run-Id": "w0"} if run else {}
    return str((await w.ok("w", "memory.set", sent, **headers))["memory_id"])


async def test_rules_on_items_are_named_restricted_only_to_whom_every_list_admits(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    await _tag(w)
    body = {"repo": TAG, "namespaces": [ENG], "client": "claude-code", "files": []}
    named = await _plan(w, "x", body)
    assert sorted(r["key"] for r in named["restricted"]) == sorted(ROWS)
    assert {r["namespace"] for r in named["restricted"]} == {ENG}
    assert (named["added"], named["scanned"]["repo_tagged"]) == ([], 0)
    for who in ("r", "b"):
        out = await _plan(w, who, body)
        assert (out["restricted"], out["added"], out["scanned"]["repo_tagged"]) == ([], [], 0), who
        assert out["reason"] == named["reason"]
    assert not any(text in str(named) for text in ROWS.values())

    plain = label_identity(w.entries, 0)
    await w.plain(plain)
    await _relabel(w, "pricing", plain)
    for who, restricted in (("x", ["roadmap"]), ("r", []), ("b", [])):
        out = await _plan(w, who, body)
        assert [r["key"] for r in out["restricted"]] == restricted, who
        assert [a["key"] for a in out["added"]] == ["pricing"], (who, out)
        assert out["scanned"]["repo_tagged"] == 1, who


async def test_a_kept_rule_is_named_to_its_user_and_a_moved_line_stays_until_disclosed(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    w = disclosing.w
    rule = "Standups move to Tuesday."
    cited = await _set(w, "standup", rule, run=False, tags=[TAG])
    await _set(w, "standup", "Standups move to Wednesday.", run=True)
    await _set(
        w, "discounts", "Discounts above ten percent need two approvers.", run=True, user_id="x"
    )
    for key in ("standup", "discounts"):
        await _relabel(w, key, w.label)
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
    for who, user_id, restricted in (
        ("x", "-", team),
        ("x", "x", team | {"discounts"}),
        ("r", "x", set()),
        ("b", "x", set()),
    ):
        out = await _plan(w, who, body | {"user_id": user_id})
        assert {r["key"] for r in out.get("restricted", [])} == restricted, (who, user_id)
        lines = [out.get(k, []) for k in ("added", "updated", "removed", "edits")]
        assert (lines, out.get("new_text")) == ([[], [], [], []], None), (who, out)

    # x's dashboard token reads `r1` too, which the version's label names.
    disclosing.dashboard("x", ENG, R1)
    await disclosing.disclose(await _shadow_id(w, "standup"))
    revised = "Standups move to Wednesday."
    for who, user_id, restricted in (
        ("x", "-", set(ROWS)),
        ("x", "x", {*ROWS, "discounts"}),
        ("r", "x", set()),
        ("b", "x", set()),
    ):
        out = await _plan(w, who, body | {"user_id": user_id})
        assert {r["key"] for r in out.get("restricted", [])} == restricted, (who, user_id)
        updated = [(u["key"], u["memory_id"], u["text"]) for u in out.get("updated", [])]
        assert updated == [("standup", cited, revised)], (who, out)
        assert (out.get("added", []), out.get("removed", [])) == ([], []), (who, out)
        assert revised in out["new_text"] and rule not in out["new_text"], (who, out)
