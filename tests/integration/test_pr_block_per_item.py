"""decision.pr_block and the decisions whose label carries items, in this process over HTTP
on a server that requires a token (`per_item_world`).

Bot w records a team decision into `eng` in run w0, and the test moves its rows to
`eng~derived` under the label set that carries `P`, as a write that read `P` would store
them; a second decision is kept the same way for x, filed under x, and a third stays in
`eng` unlabelled. The block for the PR that names run w0 shows the third and neither of the
others, for anyone, also when sent `include_per_item: true`: a pull request description
reaches readers no item's list was checked for. It counts both in `withheld.restricted` for
x, whom `P`'s list admits, apart from `private`, and none for r, whom the list leaves out,
and bot b, whom the label's entries admit; the block and its hash are the same text for all
three. Checking `P`'s list for the count reads no item, so no answer is marked `mirrored`.
Once the team decision is disclosed (its rows stored again under the label of their entries
alone, as a disclosure drops a labelled row's items in place), every caller's block shows it
as any decision, and x's count keeps the one still on `P`.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.core.label_scope import label_identity
from tests.integration.label_world import labelled_reads as labelled_reads
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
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
# A record's rows of `table` in the shadow again, a version up, under the label of their
# entries alone: a disclosure drops a labelled row's items in place.
_DISCLOSE = (
    "INSERT INTO {table} SELECT * REPLACE (version + 1 AS version,"
    " {{plain:UInt64}} AS label_set_id) FROM (SELECT * FROM {table} FINAL"
    " WHERE org = {{org:String}} AND namespace = {{shadow:String}} AND {match})"
)
_SHADOW_FIELDS_OF_KEY = (
    "record_id IN (SELECT record_id FROM loom.memory_records FINAL WHERE org = {org:String}"
    " AND namespace = {shadow:String} AND memory_key = {key:String})"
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


async def _disclose(w: PerItemWorld, key: str) -> None:
    """Disclose the decision `key`: store its rows in the shadow again, a version up, under
    the label set of their entries alone."""
    plain = label_identity(w.entries, 0)
    await w.plain(plain)
    params = {"org": w.org, "shadow": SHADOW, "key": key, "plain": plain}
    for table, match in (
        ("loom.memory_record_fields", _SHADOW_FIELDS_OF_KEY),
        ("loom.memory_records", _OF_KEY),
        ("loom.memory", _OF_KEY),
    ):
        await w.store.execute(_DISCLOSE.format(table=table, match=match), params)


async def _block(w: PerItemWorld, who: str, **sent: Any) -> Any:
    """The block for `who`, which no part failed to read and no mirror read marks."""
    body = {"namespace": ENG, "repo": REPO, "pr_number": PR, "run_id": "w0", **sent}
    out = await w.ok(who, "decision.pr_block", body)
    assert out.get("degraded", []) == [], (who, out["degraded"])
    assert "mirrored" not in out, who
    return out


async def test_decisions_on_items_are_left_out_and_counted_only_for_whom_every_list_admits(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    public = await _decide(w, "Release train weekly", on_items=False)
    team = await _decide(w, "Price list cadence")
    kept = await _decide(w, "Discount approvals", user_id="x")
    stored = await w.store.query_all(
        "SELECT DISTINCT namespace, label_set_id FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND memory_key IN {keys:Array(String)}"
        " AND status = 'active' SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "keys": [team, kept]},
    )
    assert [(r["namespace"], int(r["label_set_id"])) for r in stored] == [(SHADOW, w.label)]
    x = await _block(w, "x")
    assert (x["withheld"]["restricted"], x["withheld"]["private"]) == (2, 0)
    for out in (x, await _block(w, "x", include_per_item=True)):
        assert [d["key"] for d in out["decisions"]] == [public]
        assert out["withheld"].get("private_keys", []) == []
        assert public in out["block"] and team not in out["block"] and kept not in out["block"]
    for who in ("r", "b"):
        other = await _block(w, who)
        assert (other["withheld"]["restricted"], other["withheld"]["private"]) == (0, 0), who
        assert (other["block"], other["hash"]) == (x["block"], x["hash"]), who
    assert (await _block(w, "x", include_per_item=True))["hash"] == x["hash"]

    await _disclose(w, team)
    shown = await _block(w, "x")
    assert {d["key"] for d in shown["decisions"]} == {public, team}
    assert team in shown["block"] and kept not in shown["block"]
    assert shown["withheld"]["restricted"] == 1
    for who in ("r", "b"):
        other = await _block(w, who)
        assert other["withheld"]["restricted"] == 0, who
        assert (other["block"], other["hash"]) == (shown["block"], shown["hash"]), who
