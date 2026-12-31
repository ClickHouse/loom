"""Each op that stores content, called by a person after a per-item read, in this process
over HTTP on a server that requires a token (`per_item_writes`): x read the copy `P`, whose
list names x and l, and calls each op of `label_store_cases.STORE_CASES` into `eng`, which
l and r read too.

Sent with no outcome, each op keeps what it stores for x: the head is stored in
`eng~derived` with x's kept entry and `P`'s item set, the answer says where, and x is
served it where l and r are not; a memory row is counted for x and not for r, and a
document is listed for x alone. x's confirm and pin of the kept row after the read keep its
line, and x's delete tombstones it. Every op that stores content has a case here or an
exemption with its reason.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.operations.registry import ALL_OPERATIONS
from tests.integration.label_store_cases import AGENT, STORE_CASES, TEXT, StoreCase
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    SHADOW,
    Writes,
    kept_entries,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

# Ops that store content with no per-item case here, each with its reason; reviewed like code.
PER_ITEM_EXEMPT: dict[str, str] = {}
PER_ITEM_CASES = {op: case for op, case in STORE_CASES.items() if op not in PER_ITEM_EXEMPT}
# The tables whose heads `_served` reads.
READ_TABLES = frozenset({"loom.memory", "loom.working_memory", "loom.documents"})
KEPT = ["user:x#kept"]


async def _heads(world: Writes, case: StoreCase) -> list[dict[str, Any]]:
    """The namespace, label and item set of each stored row `case` writes."""
    rows = await world.w.store.query_all(
        "SELECT h.namespace AS namespace, h.input_namespaces AS entries,"
        " s.item_set_id AS item_set_id"
        f" FROM {case.table} AS h FINAL"
        " LEFT JOIN loom.label_sets AS s FINAL"
        " ON s.org = h.org AND s.namespace = h.namespace AND s.label_set_id = h.label_set_id"
        f" WHERE h.org = {{org:String}} AND h.{case.column} = {{v:String}}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": world.w.org, "v": case.value},
    )
    return [dict(r) for r in rows]


def _sent(case: StoreCase, body: dict[str, Any]) -> dict[str, Any]:
    """`body` as x sends it into `eng`. A block names x as its user: one kept for a person
    is refused 422 `person_entry_user` under any other user."""
    user = {"user_id": "x"} if case.table == "loom.working_memory" else {}
    return {"namespace": ENG, **user, **body}


async def _served(world: Writes, who: str, case: StoreCase) -> bool:
    """Whether `who`'s read of `eng` serves x's row `case` stores."""
    w = world.w
    if case.table == "loom.documents":
        # Asked for every row the caller's check admits: a list that names no client build
        # serves the caller's own per-item rows alone, and a document names no writer.
        listed = await w.ok(who, "knowledge.list", {"namespace": ENG, "include_per_item": True})
        return case.value in {d["source_uri"] for d in listed["rows"]}
    op = "memory.get" if case.table == "loom.memory" else "working_memory.get"
    body = {"namespace": ENG, "agent": AGENT, "user_id": "x", case.column: case.value}
    return bool((await w.ok(who, op, body))["found"])


async def _counted(world: Writes, who: str) -> int:
    """How many of x's memory rows `who`'s count of `eng` holds."""
    body = {"namespace": ENG, "agent": AGENT, "user_id": "x", "count_only": True}
    return int((await world.w.ok(who, "memory.list", body))["total"])


def test_every_op_that_stores_content_has_a_per_item_case() -> None:
    stores = {op.name for op in ALL_OPERATIONS if op.stores_content}
    assert stores - set(PER_ITEM_EXEMPT) == set(PER_ITEM_CASES)
    assert set(PER_ITEM_EXEMPT) <= stores
    assert {case.table for case in PER_ITEM_CASES.values()} <= READ_TABLES


@pytest.mark.parametrize("op", sorted(PER_ITEM_CASES))
async def test_a_persons_write_after_a_per_item_read_is_kept_for_the_person(
    writes: Writes,  # noqa: F811
    op: str,
) -> None:
    w, case = writes.w, PER_ITEM_CASES[op]
    await writes.read(w.item_p)
    for before, body in case.before:
        await w.ok("xw", before, _sent(case, body))
    reply = await w.ok("xw", op, _sent(case, case.body))
    held = case.stored(reply)["withheld"]
    assert held is not None and held["reason"] == "derived_from_mirror", reply
    assert held["kept_in"]["namespace"] == ENG, reply
    (head,) = await _heads(writes, case)
    assert (head["namespace"], kept_entries(head["entries"])) == (SHADOW, KEPT), head
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}
    # l is on `P`'s list and r is not: a kept row is x's alone.
    assert [await _served(writes, who, case) for who in ("xw", "l", "r")] == [True, False, False]
    if case.table == "loom.memory":
        assert [await _counted(writes, who) for who in ("xw", "r")] == [1, 0]


async def test_a_confirm_and_a_pin_keep_the_line_and_a_delete_ends_it(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    wrote = await writes.ok("kept-note", TEXT)

    async def kept() -> None:
        (head,) = await writes.heads("kept-note")
        assert (head["namespace"], head["user_id"]) == (SHADOW, "x"), head
        assert kept_entries(head["entries"]) == KEPT
        assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}
        assert await _counted(writes, "r") == 0

    await kept()
    confirm = {"memory_id": wrote["memory_id"], "if_match_sha256": wrote["content_sha256"]}
    assert (await w.ok("xw", "memory.verify", confirm))["found"]
    await kept()
    key = {"namespace": ENG, "agent": AGENT, "user_id": "x", "memory_key": "kept-note"}
    pinned = await w.ok("xw", "memory.pin", {**key, "value": f"{TEXT} Pinned."})
    assert pinned["pinned"], pinned
    await kept()
    assert (await w.ok("xw", "memory.delete", key))["tombstoned"]
    assert await writes.heads("kept-note") == []
    assert [await _counted(writes, who) for who in ("xw", "r")] == [0, 0]
