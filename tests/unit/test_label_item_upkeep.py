"""The rows that read for nobody (`server.memory.app.items_gone`) and the label item upkeep
that finds them (`server.memory.workers.label_item_upkeep`).

A pass walks each org's item-carrying label sets a page at a time, from the cursor the last
pass left, and leaves its place when its time runs out; an org whose page fails is left for
the next pass while the others are walked. A check stores a set as gone when an item of it
left, as back when each item is there again, and writes nothing for a set whose state held;
the sets stored as gone that are no longer live are stored as back. The worklist lists a
row kept for the caller to the caller and, to an admin, the labelled rows, the rows kept
for a writer identity and those kept for a person who left; a person who left is listed
with the count of the rows kept for them. `memory.delete_unreadable` deletes a row only for
those, only while its items are gone (but a person who left), and answers anyone else as
for a missing row.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core.label_scope import RETIRED_ITEM, ItemRef, kept_entry
from server.memory.api.models_unreadable import MemoryDeleteUnreadableInput
from server.memory.app import items_gone
from server.memory.domain.worklist import Caller
from server.memory.store import label_item_upkeep as store
from server.memory.store.label_item_upkeep import CarriedSet, HeadRow, SetRows
from server.memory.workers import label_item_upkeep as worker
from server.workers import pass_context

pytestmark = pytest.mark.asyncio

SHADOW = "eng~derived"
T0 = datetime(2026, 3, 1, 9, 0)
T1 = datetime(2026, 3, 2, 9, 0)
T2 = datetime(2026, 3, 3, 9, 0)
P = ItemRef("m-1", "gdrive:pricing")
Q = ItemRef("m-1", "gdrive:roadmap")
LABELLED = ("r1#1",)
WRITER_KEPT = ("r1#1", kept_entry("bot:w"))


def _kept(person: str) -> tuple[str, ...]:
    return ("r1#1", kept_entry(person))


def _id(n: int) -> str:
    return f"6b47c9b7-0000-4000-8000-{n:012d}"


# --- The pass -------------------------------------------------------------------------------


class _Sets:
    """Each org's item-carrying label sets in key order, the pages read, the checks made,
    the orgs cleared and the orgs whose page read fails."""

    def __init__(self, sets: dict[str, list[tuple[str, int]]]) -> None:
        self.sets = sets
        self.pages: list[tuple[str, tuple[str, int]]] = []
        self.checked: list[tuple[str, list[int]]] = []
        self.cleared: list[str] = []
        self.failing: set[str] = set()

    async def orgs(self, *, refused: Collection[str]) -> list[str]:
        return sorted(o for o in self.sets if o not in refused)

    async def carried_sets(self, org: str, after: tuple[str, int], limit: int) -> list[CarriedSet]:
        self.pages.append((org, after))
        if org in self.failing:
            raise RuntimeError("the store cannot be read")
        rest = [k for k in self.sets[org] if k > after][:limit]
        return [CarriedSet(shadow, i, 100 + i, 1) for shadow, i in rest]

    async def check_sets(self, org: str, sets: Sequence[CarriedSet]) -> Counter[str]:
        self.checked.append((org, [s.label_set_id for s in sets]))
        return Counter(checked=len(sets), gone=1 if sets else 0)

    async def clear_stale(self, org: str) -> int:
        self.cleared.append(org)
        return 0


@pytest.fixture
def sets(monkeypatch: pytest.MonkeyPatch) -> _Sets:
    """Two orgs: acme with five sets over two shadows, globex with one; pages of two."""
    found = _Sets(
        {
            "acme": [
                ("a~derived", 1),
                ("a~derived", 2),
                ("a~derived", 3),
                ("b~derived", 1),
                ("b~derived", 4),
            ],
            "globex": [("g~derived", 7)],
        }
    )

    async def work_refused() -> list[str]:
        return []

    monkeypatch.setattr(worker.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(worker.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(worker.org_registry, "gate_shut", lambda: False)
    monkeypatch.setattr(store, "PAGE", 2)
    monkeypatch.setattr(store, "orgs", found.orgs)
    monkeypatch.setattr(store, "carried_sets", found.carried_sets)
    monkeypatch.setattr(items_gone, "check_sets", found.check_sets)
    monkeypatch.setattr(items_gone, "clear_stale", found.clear_stale)
    return found


def _bound(cursor: str = "") -> pass_context.PassContext:
    return pass_context.begin(worker.WORKER, resume_cursor=cursor)


async def test_a_pass_walks_each_org_a_page_at_a_time_and_ends_its_walk(sets: _Sets) -> None:
    ctx = _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.checked == [
        ("acme", [1, 2]),
        ("acme", [3, 1]),
        ("acme", [4]),
        ("globex", [7]),
    ]
    assert sets.pages[:3] == [
        ("acme", ("", 0)),
        ("acme", ("a~derived", 2)),
        ("acme", ("b~derived", 1)),
    ]
    assert sets.cleared == ["acme", "globex"]
    assert done == {"orgs": 2, "checked": 6, "gone": 4, "back": 0}
    # The walk reached its end: the next pass starts a new one.
    assert ctx.cursor == ""


async def test_a_pass_out_of_time_leaves_its_place_and_the_next_goes_on_from_it(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    room = iter([3600.0, 3600.0, 1.0])
    monkeypatch.setattr(pass_context, "time_left", lambda: next(room, 1.0))
    ctx = _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.checked == [("acme", [1, 2]), ("acme", [3, 1])]
    assert done["left"] == 1 and sets.cleared == []
    assert json.loads(ctx.cursor) == ["acme", "b~derived", 1]

    monkeypatch.setattr(pass_context, "time_left", lambda: 3600.0)
    sets.checked.clear()
    ctx = _bound(ctx.cursor)
    try:
        await worker._pass()
    finally:
        pass_context.clear()
    # Only what the last pass left is checked: nothing of acme again.
    assert sets.checked == [("acme", [4]), ("globex", [7])]
    assert ctx.cursor == ""


async def test_an_org_whose_page_fails_is_left_and_the_other_orgs_are_walked(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed: list[str] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda exc, what="": failed.append(type(exc).__name__)
    )
    sets.failing.add("acme")
    _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.checked == [("globex", [7])]
    assert sets.cleared == ["globex"]
    assert done["stopped"] == 1 and failed == ["RuntimeError"]


async def test_a_shut_gate_checks_nothing_and_an_org_that_takes_no_work_is_skipped(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gate_shut() -> None:
        return None

    monkeypatch.setattr(worker.org_registry, "work_refused", gate_shut)
    assert await worker._pass() == {"idle": "cell_gate"}
    assert sets.checked == []

    async def none_refused() -> list[str]:
        return []

    monkeypatch.setattr(worker.org_registry, "work_refused", none_refused)
    monkeypatch.setattr(worker.org_registry, "takes_work", lambda org, refused: org != "acme")
    _bound()
    try:
        await worker._pass()
    finally:
        pass_context.clear()
    assert sets.checked == [("globex", [7])]


async def test_a_cursor_of_another_shape_starts_a_new_walk() -> None:
    for cursor in ("", "not json", "[1, 2]", '["acme", "a~derived", "x"]'):
        _bound(cursor)
        try:
            assert worker.resume_place() is None, cursor
        finally:
            pass_context.clear()
    _bound('["acme","a~derived",3]')
    try:
        assert worker.resume_place() == ("acme", ("a~derived", 3))
    finally:
        pass_context.clear()


# --- The check ------------------------------------------------------------------------------


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Item sets 101 ({P}), 102 ({Q}) and 103 ({P, Q}); the items that left; the states
    stored; and the changes written."""
    state: dict[str, Any] = {
        "items": {101: (P,), 102: (Q,), 103: (P, Q)},
        "left": set(),
        "stored": {},
        "written": [],
        "asked": [],
    }

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {i: state["items"][i] for i in ids if i in state["items"]}

    async def gone(org: str, items: Sequence[ItemRef]) -> frozenset[ItemRef]:
        state["asked"].append(set(items))
        return frozenset(i for i in items if i in state["left"] or i == RETIRED_ITEM)

    async def states(org: str, keys: Any) -> dict[tuple[str, int], bool]:
        return {k: state["stored"][k] for k in keys if k in state["stored"]}

    async def write_states(org: str, changes: Sequence[tuple[str, int, bool]]) -> None:
        state["written"].extend(changes)

    monkeypatch.setattr(items_gone.namespace_labels, "item_sets", item_sets)
    monkeypatch.setattr(items_gone.item_check, "gone", gone)
    monkeypatch.setattr(store, "states", states)
    monkeypatch.setattr(store, "write_states", write_states)
    return state


async def test_a_check_stores_what_changed_and_nothing_for_a_set_whose_state_held(
    checked: dict[str, Any],
) -> None:
    checked["left"] = {P}
    checked["stored"] = {(SHADOW, 2): True, (SHADOW, 3): True, (SHADOW, 5): False}
    sets = [
        CarriedSet(SHADOW, 1, 101, 1),  # P left: gone now
        CarriedSet(SHADOW, 2, 102, 1),  # stored gone, Q is there: back
        CarriedSet(SHADOW, 3, 103, 2),  # stored gone, P still gone: nothing
        CarriedSet(SHADOW, 4, 102, 1),  # never stored, Q is there: nothing
        CarriedSet(SHADOW, 5, 102, 2),  # loads short of its count: an item was erased
    ]
    found = await items_gone.check_sets("acme", sets)
    assert checked["written"] == [(SHADOW, 1, True), (SHADOW, 2, False), (SHADOW, 5, True)]
    assert found == Counter(checked=5, gone=2, back=1)
    # The items were asked in one read.
    assert len(checked["asked"]) == 1


async def test_a_check_of_no_set_reads_nothing(checked: dict[str, Any]) -> None:
    assert await items_gone.check_sets("acme", []) == Counter()
    assert checked["asked"] == []


async def test_a_stored_set_no_longer_live_is_stored_as_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[tuple[str, int, bool]] = []

    async def stored_gone(org: str, limit: int = 0) -> list[tuple[str, int]]:
        return [(SHADOW, 1), (SHADOW, 2), (SHADOW, 3)]

    async def items_carried(org: str, keys: Any) -> dict[tuple[str, int], tuple[int, int]]:
        # 1 is live with items; 2 is no longer live; 3 is live and carries none.
        return {(SHADOW, 1): (101, 1), (SHADOW, 3): (0, 0)}

    async def write_states(org: str, changes: Sequence[tuple[str, int, bool]]) -> None:
        written.extend(changes)

    monkeypatch.setattr(store, "stored_gone", stored_gone)
    monkeypatch.setattr(items_gone.label_sets, "items_carried", items_carried)
    monkeypatch.setattr(store, "write_states", write_states)
    assert await items_gone.clear_stale("acme") == 2
    assert written == [(SHADOW, 2, False), (SHADOW, 3, False)]


# --- The worklist ---------------------------------------------------------------------------


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The shadow's gone sets: 1 kept for ana, 2 labelled, 3 kept for a bot's writer
    identity, 4 kept for ben, who left, 5 kept for cy, who did not; one row each, the
    oldest first by set. The caller is ana, unless a test names another."""
    state: dict[str, Any] = {
        "person": "ana",
        "bot": False,
        "departed": {"ben@example.com": T1},
        "ties": {"ben": ("ben@example.com",)},
        "sets": {1: _kept("ana"), 2: LABELLED, 3: WRITER_KEPT, 4: _kept("ben"), 5: _kept("cy")},
        "found": {1: T0, 2: T1, 3: T1, 4: T2, 5: T0},
        "asked_rows": [],
    }

    async def gone_in(org: str, shadow: str, limit: int) -> dict[int, datetime]:
        assert shadow == SHADOW
        return dict(state["found"])

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        return {i: state["sets"][i] for i in ids if i in state["sets"]}

    async def rows_carrying(org: str, shadow: str, ids: Any, limit: int) -> list[HeadRow]:
        state["asked_rows"].append(sorted(ids))
        return [HeadRow(_id(i), i, "a", T0) for i in sorted(ids)]

    async def departed_people(org: str) -> tuple[dict[str, datetime], bool]:
        return dict(state["departed"]), False

    async def verified_ties(org: str, people: Any, **_: Any) -> dict[str, tuple[str, ...]]:
        return {p: state["ties"][p] for p in people if p in state["ties"]}

    monkeypatch.setattr(store, "gone_in", gone_in)
    monkeypatch.setattr(items_gone.namespace_labels, "sets_by_id", sets_by_id)
    monkeypatch.setattr(store, "rows_carrying", rows_carrying)
    monkeypatch.setattr(items_gone.decision_owners, "departed_people", departed_people)
    monkeypatch.setattr(items_gone.aliases, "verified_ties", verified_ties)
    monkeypatch.setattr(items_gone.disclosure, "caller_person", lambda: state["person"])
    monkeypatch.setattr(items_gone, "is_bot", lambda: state["bot"])
    return state


async def test_a_person_is_listed_the_rows_kept_for_them_alone(listed: dict[str, Any]) -> None:
    total, capped, entries = await items_gone.gone_waiting(
        "acme", "eng", 10, Caller("viewer", "ana")
    )
    assert (total, capped) == (1, False)
    (entry,) = entries
    assert (entry.ref, entry.target_key, entry.state, entry.label) == (
        _id(1),
        _id(1),
        "kept",
        items_gone.KEPT_FOR_YOU,
    )
    assert entry.target_kind == "memory" and entry.waiting_since == T0
    listed["person"] = "cy"
    _, _, entries = await items_gone.gone_waiting("acme", "eng", 10, Caller("writer", "cy"))
    assert [e.ref for e in entries] == [_id(5)]


async def test_an_admin_is_listed_every_row_it_may_delete_the_longest_gone_first(
    listed: dict[str, Any],
) -> None:
    total, capped, entries = await items_gone.gone_waiting(
        "acme", "eng", 10, Caller("admin", "ana")
    )
    assert (total, capped) == (4, False)
    assert [(e.ref, e.state, e.label, e.waiting_since) for e in entries] == [
        (_id(1), "kept", items_gone.KEPT_FOR_YOU, T0),
        (_id(2), "labelled", "", T1),
        (_id(3), "kept", items_gone.KEPT_FOR_A_WRITER, T1),
        (_id(4), "kept", "ben", T2),
    ]
    # cy did not leave: cy's kept row is cy's alone to delete, and not read.
    assert listed["asked_rows"] == [[1, 2, 3, 4]]
    total, _, entries = await items_gone.gone_waiting("acme", "eng", 2, Caller("admin", "ana"))
    assert total == 4 and [e.ref for e in entries] == [_id(1), _id(2)]


async def test_an_admin_whose_directory_read_fails_is_listed_a_floor(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str) -> Any:
        raise RuntimeError("the directory cannot be read")

    monkeypatch.setattr(items_gone.decision_owners, "departed_people", unreadable)
    total, capped, entries = await items_gone.gone_waiting(
        "acme", "eng", 10, Caller("admin", "ana")
    )
    assert (total, capped) == (3, True)
    assert _id(4) not in {e.ref for e in entries}


async def test_a_bot_and_a_shadow_with_no_gone_set_are_listed_nothing(
    listed: dict[str, Any],
) -> None:
    listed["bot"] = True
    assert await items_gone.gone_waiting("acme", "eng", 10, Caller("admin", "sa:b")) == (
        0,
        False,
        [],
    )
    listed["bot"], listed["found"] = False, {}
    assert await items_gone.gone_waiting("acme", "eng", 10, Caller("admin", "ana")) == (
        0,
        False,
        [],
    )
    assert listed["asked_rows"] == []


async def test_a_person_who_left_is_listed_once_with_the_count_of_their_kept_rows(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.namespace_labels import ShadowSet, ShadowSets

    loaded: list[str] = []

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        loaded.extend(shadows)
        held = (
            ShadowSet(4, _kept("ben")),
            ShadowSet(6, _kept("ben")),
            ShadowSet(5, _kept("cy")),
            ShadowSet(2, LABELLED),
        )
        return {SHADOW: ShadowSets(held)}

    async def count_carrying(org: str, shadow: str, ids: Any) -> dict[int, SetRows]:
        assert sorted(ids) == [4, 6]
        return {4: SetRows(2, _id(40), T1), 6: SetRows(3, _id(60), T0)}

    monkeypatch.setattr(items_gone.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(store, "count_carrying", count_carrying)
    total, capped, entries = await items_gone.kept_inactive_waiting(
        "acme", "eng", 10, Caller("admin", "ana")
    )
    assert (total, capped) == (1, False)
    (entry,) = entries
    assert (entry.label, entry.open_count, entry.ref, entry.state) == ("ben", 5, _id(60), "kept")
    assert entry.waiting_since == T1
    # Nobody left: the shadow's sets are not read.
    listed["departed"], loaded[:] = {}, []
    assert await items_gone.kept_inactive_waiting("acme", "eng", 10, Caller("admin", "ana")) == (
        0,
        False,
        [],
    )
    assert loaded == []


# --- memory.delete_unreadable ---------------------------------------------------------------


class _Head:
    def __init__(self, label_set_id: int) -> None:
        self.label_set_id = label_set_id


@pytest.fixture
def deleting(listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The rows `_id(n)` of the shadow, each under the label set n of `listed`; the sets
    whose items are gone (all but 5 and 7, a labelled set whose items are there); the
    caller's admin reach; and the rows deleted."""
    listed["sets"][7] = LABELLED
    state: dict[str, Any] = {
        "admin": False,
        "gone": {1, 2, 3, 4},
        "deleted": [],
        "heads": {_id(n): _Head(n) for n in (1, 2, 3, 4, 5, 7)} | {_id(8): _Head(0)},
    }

    async def heads_by_ids_for_write(
        org: str, namespace: str, ids: Any, *, strong: bool = False
    ) -> dict[str, Any]:
        assert namespace == SHADOW and strong
        return {i: state["heads"][i] for i in ids if i in state["heads"]}

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        assert namespace == "eng"
        return bool(state["admin"])

    async def items_of_set(org: str, shadow: str, set_id: int) -> tuple[int, tuple[ItemRef, ...]]:
        return 100 + set_id, (P,) if set_id in state["gone"] else (Q,)

    async def gone(org: str, items: Sequence[ItemRef]) -> frozenset[ItemRef]:
        return frozenset(i for i in items if i == P)

    async def delete_unread_row(row: Any) -> bool:
        state["deleted"].append(row.label_set_id)
        return True

    monkeypatch.setattr(items_gone.memory_repo, "heads_by_ids_for_write", heads_by_ids_for_write)
    monkeypatch.setattr(items_gone.authz, "row_reach", row_reach)
    monkeypatch.setattr(items_gone.labels, "items_of_set", items_of_set)
    monkeypatch.setattr(items_gone.item_check, "gone", gone)
    monkeypatch.setattr(items_gone.handlers, "delete_unread_row", delete_unread_row)
    return state


async def _delete(memory_id: str, namespace: str = "eng") -> bool:
    inp = MemoryDeleteUnreadableInput(org="acme", namespace=namespace, memory_id=memory_id)
    return (await items_gone.handle_delete_unreadable(inp)).deleted


async def test_a_person_deletes_a_gone_row_kept_for_them_and_nothing_else(
    deleting: dict[str, Any],
) -> None:
    assert [await _delete(_id(n)) for n in (2, 3, 4, 5, 7)] == [False] * 5
    assert await _delete(_id(1)) is True
    assert deleting["deleted"] == [1]


async def test_an_admin_deletes_the_gone_rows_it_is_listed_and_a_row_of_a_person_who_left(
    deleting: dict[str, Any],
) -> None:
    deleting["admin"] = True
    # ben left: his kept row goes whether or not its items are there.
    deleting["gone"].discard(4)
    assert [await _delete(_id(n)) for n in (2, 3, 4)] == [True] * 3
    # cy is still here, and 7's items are all there.
    assert [await _delete(_id(n)) for n in (5, 7)] == [False, False]
    assert deleting["deleted"] == [2, 3, 4]


async def test_any_other_caller_or_id_is_answered_as_for_a_missing_row(
    deleting: dict[str, Any], listed: dict[str, Any]
) -> None:
    deleting["admin"] = True
    assert await _delete("not-a-uuid") is False
    assert await _delete(_id(99)) is False
    # A row with no label is no row of a label set.
    assert await _delete(_id(8)) is False
    # The shadow itself is not a namespace the op takes.
    assert await _delete(_id(2), namespace=SHADOW) is False
    listed["bot"] = True
    assert await _delete(_id(2)) is False
    assert deleting["deleted"] == []
