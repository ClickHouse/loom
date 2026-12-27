"""decision.pr_block and the decisions whose label carries items, in this process over HTTP
on a server that requires a token (`disclosure_world`).

Bot w records a team decision into `eng` in run w0, and the test moves its rows to
`eng~derived` under the label set that carries `P`, as a write that read `P` would store
them; a second decision is kept the same way for x, filed under x, a third is filed under x
with no label, and a fourth stays in `eng` unlabelled. The block for the PR that names run
w0 shows the fourth and none of the others, for anyone, also when sent
`include_per_item: true`, which the answer names in `ignored_args`: a pull request
description reaches readers no item's list was checked for. It counts the first two in
`withheld.restricted` for x, whom `P`'s list admits, and none for r, whom the list leaves
out, and bot b, whom the label's entries admit; the third is `private` for all three, and
the footer's "kept private" count names it alone, so the block and its hash are the same
text for all three. Checking `P`'s list for the count reads no item, so no answer is marked
`mirrored`. x then discloses the team decision's row from the dashboard
(`memory.update_by_id`), which stores the row again without its items and leaves its
record versions under the label they were written with (`declassify.NOT_REWRITTEN`): the
block reads the record, so it leaves the decision out still, for every caller, and x's
count keeps it, until the decision is recorded again.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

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
    SHADOW,
    PerItemWorld,
    per_item,
    served,
)

pytestmark = pytest.mark.asyncio

REPO = "github.com/acme/per-item-block"
PR = 7


@pytest.fixture(autouse=True)
def registry_read() -> Iterator[None]:
    """A registry read that lists no repository: the PR's repository is one Loom does not
    index, so the block reads the run the call names."""
    from server.code.domain.index.repos import set_registry_repos

    set_registry_repos([], frozenset())
    yield
    set_registry_repos([], frozenset())


# A copy of a record's rows of `table` in the shadow under the label set that carries `P`,
# a version up, as a write that read `P` would store them; the filter sits in a subquery,
# since beside the REPLACE `label_set_id` names its alias.
_TO_SHADOW = (
    "INSERT INTO {table} SELECT * REPLACE ({{shadow:String}} AS namespace,"
    " version + 1 AS version, {{label:UInt64}} AS label_set_id{entries})"
    " FROM (SELECT * FROM {table} FINAL WHERE org = {{org:String}}"
    " AND namespace = {{eng:String}} AND {match})"
)
# The same rows under `eng`, gone a version up: the record lives on in the shadow alone.
_GONE = (
    "INSERT INTO {table} SELECT * REPLACE (version + 1 AS version, 'tombstoned' AS status,"
    " now() AS tombstoned_at) FROM (SELECT * FROM {table} FINAL WHERE org = {{org:String}}"
    " AND namespace = {{eng:String}} AND memory_key = {{key:String}})"
)
_OF_KEY = "memory_key = {key:String}"
_FIELDS_OF_KEY = (
    "record_id IN (SELECT record_id FROM loom.memory_records FINAL WHERE org = {org:String}"
    " AND namespace = {eng:String} AND memory_key = {key:String})"
)
_ENTRIES = ", {entries:Array(String)} AS input_namespaces"
# The label sets the live rows of one key in the shadow are stored under, of `table`.
_LABELS_OF_KEY = (
    "SELECT DISTINCT label_set_id FROM {table} FINAL WHERE org = {{org:String}}"
    " AND namespace = {{shadow:String}} AND memory_key = {{key:String}}"
    " AND tombstoned_at IS NULL SETTINGS select_sequential_consistency = 1"
)


async def _decide(
    w: PerItemWorld, scenario: str, *, user_id: str = "-", on_items: bool = True
) -> str:
    """Record a decision as bot w in run w0, then, when `on_items`, move its rows to the
    shadow under the label set that carries `P`; answer its key."""
    body = {
        "namespace": ENG,
        "agent": AGENT,
        "user_id": user_id,
        "run_id": "w0",
        "category": "design",
        "scenario": scenario,
        "reasoning": f"Because {scenario.lower()} matters",
        "outcome": f"Settled: {scenario.lower()}",
        "alternatives": ["Do nothing — rejected: the price list goes stale"],
    }
    out = await w.ok("w", "decision.record", body, **{"X-Loom-Run-Id": "w0"})
    key = str(out["memory_key"])
    if not on_items:
        return key
    params = {
        "org": w.org,
        "eng": ENG,
        "shadow": SHADOW,
        "key": key,
        "label": w.label,
        "entries": list(w.entries),
    }
    moves = [
        _TO_SHADOW.format(table="loom.memory_record_fields", entries="", match=_FIELDS_OF_KEY),
        _TO_SHADOW.format(table="loom.memory_records", entries=_ENTRIES, match=_OF_KEY),
        _TO_SHADOW.format(table="loom.memory", entries=_ENTRIES, match=_OF_KEY),
        _GONE.format(table="loom.memory_records"),
        _GONE.format(table="loom.memory"),
    ]
    for sql in moves:
        await w.store.execute(sql, params)
    return key


async def _labels(w: PerItemWorld, table: str, key: str) -> set[int]:
    rows = await w.store.query_all(
        _LABELS_OF_KEY.format(table=table), {"org": w.org, "shadow": SHADOW, "key": key}
    )
    return {int(r["label_set_id"]) for r in rows}


async def _disclose(d: Disclosing, key: str) -> None:
    """x discloses the decision `key`'s row from the dashboard, previewed then confirmed:
    the row is stored again without its items, and its record versions keep their label."""
    w = d.w
    (row,) = await w.store.query_all(
        "SELECT toString(memory_id) AS id FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {shadow:String} AND memory_key = {key:String}"
        " AND tombstoned_at IS NULL SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "shadow": SHADOW, "key": key},
    )
    # x's dashboard token reads `r1` too, which the row's label names.
    d.dashboard("x", ENG, R1)
    await d.disclose(str(row["id"]))
    (disclosed,) = await _labels(w, "loom.memory", key)
    assert disclosed != w.label
    assert await _labels(w, "loom.memory_records", key) == {w.label}


async def _block(w: PerItemWorld, who: str, **sent: Any) -> Any:
    """The block for `who`, which no part failed to read and no mirror read marks."""
    body = {"namespace": ENG, "repo": REPO, "pr_number": PR, "run_id": "w0", **sent}
    out = await w.ok(who, "decision.pr_block", body)
    assert out.get("degraded", []) == [], (who, out["degraded"])
    assert "mirrored" not in out, who
    return out


async def test_decisions_on_items_are_left_out_and_counted_only_for_whom_every_list_admits(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    w = disclosing.w
    public = await _decide(w, "Release train weekly", on_items=False)
    team = await _decide(w, "Price list cadence")
    kept = await _decide(w, "Discount approvals", user_id="x")
    held = await _decide(w, "Holiday rota", user_id="x", on_items=False)
    stored = await w.store.query_all(
        "SELECT DISTINCT namespace, label_set_id FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND memory_key IN {keys:Array(String)}"
        " AND status = 'active' SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "keys": [team, kept]},
    )
    assert [(r["namespace"], int(r["label_set_id"])) for r in stored] == [(SHADOW, w.label)]
    x = await _block(w, "x")
    assert (x["withheld"]["restricted"], x["withheld"]["private"]) == (2, 1)
    assert "include_per_item" not in x.get("ignored_args", [])
    sent = await _block(w, "x", include_per_item=True)
    assert "include_per_item" in sent.get("ignored_args", []), sent
    for out in (x, sent):
        assert [d["key"] for d in out["decisions"]] == [public]
        assert [k["key"] for k in out["withheld"]["private_keys"]] == [held]
        assert "Not shown here: 1 kept private." in out["block"]
        assert public in out["block"]
        assert all(k not in out["block"] for k in (team, kept, held))
    for who in ("r", "b"):
        other = await _block(w, who)
        assert (other["withheld"]["restricted"], other["withheld"]["private"]) == (0, 1), who
        assert [k["key"] for k in other["withheld"]["private_keys"]] == [held], who
        assert (other["block"], other["hash"]) == (x["block"], x["hash"]), who
    assert sent["hash"] == x["hash"]

    await _disclose(disclosing, team)
    for who, restricted in (("x", 2), ("r", 0), ("b", 0)):
        out = await _block(w, who)
        assert [d["key"] for d in out["decisions"]] == [public], who
        assert (out["withheld"]["restricted"], out["withheld"]["private"]) == (restricted, 1)
        assert (out["block"], out["hash"]) == (x["block"], x["hash"]), who
