"""A collection's per-item decisions on the reads that fold them in, on the real schema: a
copy of the collection's mirrored source, its list naming x alone, mined into the mirror
in this process with the fake model, then read over HTTP and MCP through the real
operations, gates and handlers in this process (`_per_item_decisions`).

x, a person the list names, reads each decision by key under the collection with
`access: per_item`, its history, and its place in a list that folds per-item decisions in
with `mirror_cursor`, none of them naming the mirror, but cannot update one by id, which
answers as an id nobody holds; r, a viewer of the collection the list does not name, gets
the answer of a key nobody holds over HTTP and MCP, with no mark, statement or byte read
the unknown key's answer lacks (`Server-Timing`), and a list folds none in for r and
answers the same whether its filters match them or not, a list of 1 whose read of four of
them comes back full included, while x pages through all four. A list without
`include_per_item` counts in `applied` the decisions x is admitted to, and none for r, as
for a collection without them. Reading a per-item decision by id, and by key for callers
outside the list, is in tests/integration/test_cross_principal_leakage.py.

Skips without LOOM_CH_HOST, and under the Postgres authority.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration import _per_item_decisions as per_item
from tests.integration._per_item_entry import per_item_entry

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

# Four sections of two sentences each: four decisions, more than the read of the mirror a
# list of 1 makes (twice its limit).
FOUR_SECTIONS = lineage.DOC + (
    "\n## Compaction\n\n"
    "Parts merge once a night. "
    "A merge in working hours would slow the readers down.\n\n"
    "## Backups\n\n"
    "Backups run every hour. "
    "A daily backup would lose a day of writes.\n"
)


def _per_item_keys(listed: dict[str, Any]) -> list[str]:
    """The keys of a list's entries served as per-item decisions."""
    return sorted(e["memory_key"] for e in listed["entries"] if e.get("access") == "per_item")


async def test_a_listed_reader_reads_a_per_item_decision_and_its_history_by_key(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> None:
    """Fails when x is not served a per-item decision or its history by key over HTTP and
    MCP with `access: per_item`, when the answer names the mirror or keeps a label view,
    which would, or when r is answered other than as for a key nobody holds, over HTTP or
    MCP: marked as having read a mirror, or with other store parts in `Server-Timing`
    (statements counted, bytes read) than the unknown key's answer."""
    async with per_item.served(monkeypatch, mint_test_token, "per-item-get") as callers:
        world = callers.world
        key = world.keys[0]
        asked = {"namespace": world.collection, "agent": EXTRACTOR_AGENT, "memory_key": key}
        for answer in (
            await callers.ok("x", "memory.get", asked),
            await callers.tool("x", "memory.get", asked),
        ):
            assert (answer["found"], answer["access"]) == (True, "per_item"), answer
            assert answer.get("label") is None, answer
            assert world.mirror not in json.dumps(answer), answer
        for answer in (
            await callers.ok("x", "memory.history", asked),
            await callers.tool("x", "memory.history", asked),
        ):
            assert answer["access"] == "per_item", answer
            assert world.ids[key] in {r["memory_id"] for r in answer["rows"]}, answer
            assert world.mirror not in json.dumps(answer), answer
        unknown = {**asked, "memory_key": key[:-4] + "ffff"}
        for op in ("memory.get", "memory.history"):
            for call in (callers.post, callers.rpc):
                got, nobody = await call("r", op, asked), await call("r", op, unknown)
                shown = (op, call.__name__)
                assert per_item.masked(got, key) == per_item.masked(
                    nobody, unknown["memory_key"]
                ), shown
                assert per_item.store_parts(got) == per_item.store_parts(nobody), shown


async def test_a_listed_reader_cannot_update_a_per_item_decision_by_id(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> None:
    """Fails when x, a writer of the collection whom the item's list names, updates a
    per-item decision by id, or is answered other than as for an id nobody holds: a
    per-item decision changes only through its review."""
    async with per_item.served(monkeypatch, mint_test_token, "per-item-update") as callers:
        memory_id = callers.world.ids[callers.world.keys[0]]
        change = {"value": "Ship on Monday."}
        got = await callers.post("x", "memory.update_by_id", {"memory_id": memory_id, **change})
        nobody = await callers.post(
            "x", "memory.update_by_id", {"memory_id": per_item.UNKNOWN_ID, **change}
        )
        assert per_item.masked(got, memory_id) == per_item.masked(nobody, per_item.UNKNOWN_ID)
        assert got.json().get("updated") is not True, got.text[:400]
        read = await callers.ok("x", "memory.get_by_id", {"memory_id": memory_id})
        assert read["found"] is True and "Ship on Monday." not in json.dumps(read), read


async def test_a_list_folds_them_in_for_a_listed_reader_and_counts_them_for_no_one_else(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a list with `include_per_item` and `mirror_cursor` does not fold the
    decisions in for x without naming the mirror, or its next page folds them in again; or
    folds one in for r, or answers r otherwise where decisions it is refused match its
    filters than where none do, a count of them, a mark of a mirror read or the statements
    and bytes of `Server-Timing` included; or when a list without the option counts them
    for r, or not for x."""
    async with per_item.served(monkeypatch, mint_test_token, "per-item-list") as callers:
        world = callers.world
        listing = {"namespace": world.collection, "agent": "*", "memory_type": "decision"}
        folding = {**listing, "include_per_item": True, "mirror_cursor": ""}
        for answer in (
            await callers.ok("x", "memory.list", folding),
            await callers.tool("x", "memory.list", folding),
        ):
            assert _per_item_keys(answer) == world.keys, answer
            assert all(e.get("label") is None for e in answer["entries"]), answer
            assert world.mirror not in json.dumps(answer), answer
        cursor = (await callers.ok("x", "memory.list", folding))["next_mirror_cursor"]
        after = await callers.ok("x", "memory.list", {**folding, "mirror_cursor": cursor})
        assert _per_item_keys(after) == [], after
        refused = await callers.ok("r", "memory.list", folding)
        assert _per_item_keys(refused) == [], refused
        for call in (callers.post, callers.rpc):
            matched = await call("r", "memory.list", {**folding, "prefix": "decision:"})
            unmatched = await call("r", "memory.list", {**folding, "prefix": "nothing/"})
            assert per_item.masked(matched) == per_item.masked(unmatched), call.__name__
            assert per_item.store_parts(matched) == per_item.store_parts(unmatched)
        counted = {
            who: per_item_entry(await callers.ok(who, "memory.list", listing)) for who in ("x", "r")
        }
        assert counted["x"] is not None and counted["x"]["left_out"] == 2, counted
        assert counted["r"] is not None and counted["r"]["left_out"] == 0, counted


async def test_a_full_read_of_refused_decisions_leaves_a_list_as_without_them(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a list of 1 that folds answers r, whom the item's list leaves out,
    otherwise where its filters match four decisions it is refused than where they match
    none: a read of them that came back full and cut r's page or set `truncated` would let
    r count them by varying `limit`. Or when x, whom the list names, does not page through
    all four once, each page bounded by its full read."""
    async with per_item.served(
        monkeypatch, mint_test_token, "per-item-full", FOUR_SECTIONS
    ) as callers:
        world = callers.world
        folding = {
            "namespace": world.collection,
            "agent": "*",
            "memory_type": "decision",
            "include_per_item": True,
            "mirror_cursor": "",
            "limit": 1,
        }
        for call in (callers.post, callers.rpc):
            matched = await call("r", "memory.list", {**folding, "prefix": "decision:"})
            unmatched = await call("r", "memory.list", {**folding, "prefix": "nothing/"})
            assert per_item.masked(matched) == per_item.masked(unmatched), call.__name__
            assert per_item.store_parts(matched) == per_item.store_parts(unmatched)
        seen: list[str] = []
        asked: dict[str, Any] = {**folding, "prefix": "decision:", "offset": 0}
        for _ in range(len(world.keys) + 1):
            page = await callers.ok("x", "memory.list", asked)
            seen += _per_item_keys(page)
            if not page["truncated"]:
                break
            asked["offset"] += page["rows_read"]
            asked["mirror_cursor"] = page["next_mirror_cursor"]
        assert len(world.keys) == 4 and sorted(seen) == world.keys, seen
