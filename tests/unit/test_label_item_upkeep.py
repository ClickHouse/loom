"""The rows that read for nobody (`server.memory.app.items_gone`) and the label item upkeep
that finds them (`server.memory.workers.label_item_upkeep`).

A pass walks each org's item-carrying label sets a page at a time, each page ending before
the set whose items would pass its bound, from the cursor the last pass left, and leaves
its place when its time runs out; a page that fails is read once more while the pass has
room, and an org whose page fails twice is left for the next walk while the others are
walked. No pass checks a set until every live replica runs the table's migration. A check
stores a set as gone when an item of it left, as back when each item is there again, and
writes nothing for a set whose state held, nor for one of a shadow an unfinished erasure
may reach; the sets stored as gone that are no longer live are stored as back, a page at a
time. A stored state carries every column the table does not fill. The worklist lists a
row kept for the caller to the caller and, to an admin, the labelled rows, the rows kept
for a writer identity and those kept for a person who left, the longest gone first and
kept so past its bound; each row kept for a person who left is listed to an admin, the
person's first with the count of the rows kept for them. `memory.delete_unreadable`
deletes a row only for those, only while its items are gone (but a person who left), and
answers anyone else as for a missing row; a lock on the row does not stop it, its audit
row takes the deleted row's label, and its answer carries no `mirrored` mark.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import fail_closed, namespace_labels
from server.auth.namespace_labels import ShadowSet, ShadowSets
from server.core import audit_label, ch, ch_params, label_scope, per_item_scope, request_work
from server.core.label_scope import RETIRED_ITEM, ItemRef, kept_entry
from server.core.paths import MIGRATIONS_DIR
from server.memory.api.models_unreadable import MemoryDeleteUnreadableInput
from server.memory.api.ops_unreadable import memory_delete_unreadable
from server.memory.app import handlers, items_gone
from server.memory.domain import lock
from server.memory.domain.worklist import Caller
from server.memory.store import label_item_upkeep as store
from server.memory.store.label_item_upkeep import CarriedSet, HeadRow
from server.memory.workers import label_item_upkeep as worker
from server.observability import degradations
from server.workers import pass_context
from tests.unit import schema_ddl
from tests.unit.ch_fake import RecordingCH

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
    """Each org's item-carrying label sets in key order, the items a set counts (one unless
    `items` says), the pages read, the checks made, the orgs cleared, how many page reads of
    each org fail before one answers, and each org's pages of stale sets."""

    def __init__(self, sets: dict[str, list[tuple[str, int]]]) -> None:
        self.sets = sets
        self.items: dict[tuple[str, int], int] = {}
        self.pages: list[tuple[str, tuple[str, int]]] = []
        self.checked: list[tuple[str, list[int]]] = []
        self.cleared: list[tuple[str, tuple[str, int]]] = []
        self.failures: Counter[str] = Counter()
        self.stale: dict[str, list[tuple[int, tuple[str, int] | None]]] = {}

    async def orgs(self, *, refused: Collection[str]) -> list[str]:
        return sorted(o for o in self.sets if o not in refused)

    async def carried_sets(self, org: str, after: tuple[str, int], limit: int) -> list[CarriedSet]:
        self.pages.append((org, after))
        if self.failures[org]:
            self.failures[org] -= 1
            raise RuntimeError("the store cannot be read")
        rest = [k for k in self.sets[org] if k > after][:limit]
        return [
            CarriedSet(shadow, i, 100 + i, self.items.get((shadow, i), 1)) for shadow, i in rest
        ]

    async def check_sets(self, org: str, sets: Sequence[CarriedSet], since: int) -> Counter[str]:
        self.checked.append((org, [s.label_set_id for s in sets]))
        return Counter(checked=len(sets), gone=1 if sets else 0)

    async def clear_stale(
        self, org: str, after: tuple[str, int]
    ) -> tuple[int, tuple[str, int] | None]:
        self.cleared.append((org, after))
        pages = self.stale.get(org, [])
        return pages.pop(0) if pages else (0, None)

    def orgs_cleared(self) -> list[str]:
        """The orgs whose stale sets were cleared from the first."""
        return [org for org, after in self.cleared if after == ("", 0)]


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

    async def fleet_at(ch: Any, migration: int) -> bool:
        return migration == store.GONE_MIGRATION

    monkeypatch.setattr(worker.machines, "fleet_at", fleet_at)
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
    assert sets.cleared == [("acme", ("", 0)), ("globex", ("", 0))]
    assert done == {"orgs": 2, "checked": 6, "gone": 4, "back": 0}
    # The walk reached its end: the next pass starts a new one.
    assert ctx.cursor == ""


async def test_a_page_ends_before_the_set_whose_items_pass_its_bound(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one page checks every item its sets carry however many there are, or when
    a page cut short of a read that held the org's last set ends the org's walk: a page
    ends before the set that would take its items past the bound, keeps its first set
    whatever it carries, and the walk goes on from the last set it kept."""
    monkeypatch.setattr(store, "PAGE", 10)
    monkeypatch.setattr(store, "PAGE_ITEMS", 5)
    sets.items = {("a~derived", 1): 3, ("a~derived", 2): 3, ("b~derived", 1): 6}
    _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.checked == [
        ("acme", [1]),
        ("acme", [2, 3]),
        ("acme", [1]),
        ("acme", [4]),
        ("globex", [7]),
    ]
    assert [after for org, after in sets.pages if org == "acme"] == [
        ("", 0),
        ("a~derived", 1),
        ("a~derived", 3),
        ("b~derived", 1),
    ]
    assert done["checked"] == 6 and "left" not in done


async def test_no_set_is_checked_until_every_replica_runs_the_tables_migration(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the upkeep writes `loom.label_items_gone` while an older build serves:
    that build's namespace erasure has no step for the table, so a row written then would
    outlive the namespace it names."""
    asked: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(worker.machines, "fleet_at", fleet_at)
    assert await worker._pass() == {"idle": "rollout"}
    assert asked == [store.GONE_MIGRATION] and sets.pages == [] and sets.checked == []
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if "CREATE TABLE IF NOT EXISTS loom.label_items_gone\n" in path.read_text("utf-8")
    ]
    assert made == [f"{store.GONE_MIGRATION:03d}_label_items_gone.sql"]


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


async def test_an_org_whose_page_fails_twice_is_left_and_the_other_orgs_are_walked(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed: list[str] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda exc, what="": failed.append(type(exc).__name__)
    )
    sets.failures["acme"] = 2
    _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.pages[:2] == [("acme", ("", 0)), ("acme", ("", 0))]
    assert sets.checked == [("globex", [7])]
    assert sets.orgs_cleared() == ["globex"]
    assert done["stopped"] == 1 and failed == ["RuntimeError"]


async def test_a_page_that_fails_once_is_read_again_and_the_walk_goes_on(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a transient failure leaves the org to the next walk: the page is read
    and checked once more within the pass."""
    failed: list[str] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda exc, what="": failed.append(type(exc).__name__)
    )
    sets.failures["acme"] = 1
    _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.pages[:2] == [("acme", ("", 0)), ("acme", ("", 0))]
    assert sets.checked[0] == ("acme", [1, 2])
    assert sets.orgs_cleared() == ["acme", "globex"]
    assert "stopped" not in done and failed == []


async def test_a_failed_page_is_not_tried_again_without_room_for_it(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    room = iter([3600.0, 1.0])
    monkeypatch.setattr(pass_context, "time_left", lambda: next(room, 1.0))
    monkeypatch.setattr(pass_context, "note_failure", lambda exc, what="": None)
    sets.failures["acme"] = 1
    ctx = _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.pages == [("acme", ("", 0))]
    assert done["stopped"] == 1 and done["left"] == 1
    assert json.loads(ctx.cursor) == ["globex", "", 0]


async def test_the_stale_sets_are_cleared_a_page_at_a_time_to_the_records_end(
    sets: _Sets,
) -> None:
    """Fails when the stale sets past the first page are never reached: the pages go on
    from the last set read until one says the record ended."""
    sets.stale["acme"] = [(1, ("a~derived", 9)), (0, ("b~derived", 3)), (2, None)]
    _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert [after for org, after in sets.cleared if org == "acme"] == [
        ("", 0),
        ("a~derived", 9),
        ("b~derived", 3),
    ]
    assert done["back"] == 3


async def test_a_pass_out_of_time_among_the_stale_sets_reads_them_again_next(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Room for acme's three pages and its first page of stale sets, then none.
    room = iter([3600.0] * 4 + [1.0])
    monkeypatch.setattr(pass_context, "time_left", lambda: next(room, 1.0))
    sets.stale["acme"] = [(1, ("a~derived", 9)), (0, None)]
    ctx = _bound()
    try:
        done = await worker._pass()
    finally:
        pass_context.clear()
    assert sets.cleared == [("acme", ("", 0))]
    assert done["left"] == 1 and done["back"] == 1
    # The org's place: its last set, from which the next pass reads the stale sets again.
    assert json.loads(ctx.cursor) == ["acme", "b~derived", 4]

    monkeypatch.setattr(pass_context, "time_left", lambda: 3600.0)
    sets.checked.clear()
    ctx = _bound(ctx.cursor)
    try:
        await worker._pass()
    finally:
        pass_context.clear()
    assert sets.checked == [("acme", []), ("globex", [7])]
    assert sets.cleared[1:] == [("acme", ("", 0)), ("globex", ("", 0))]
    assert ctx.cursor == ""


async def test_a_stop_between_pages_leaves_the_place_the_next_pass_goes_on_from(
    sets: _Sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drain or deploy that stops the pass while it walks an org is honoured before the
    next page is read, not once the org is done, and the cursor names that page."""
    asked = iter([False, False, True])
    monkeypatch.setattr(pass_context, "stop_requested", lambda: next(asked, True))
    ctx = _bound()
    try:
        with pytest.raises(pass_context.PassStopped):
            await worker._pass()
    finally:
        pass_context.clear()
    assert sets.checked == [("acme", [1, 2]), ("acme", [3, 1])]
    assert sets.cleared == []
    assert json.loads(ctx.cursor) == ["acme", "b~derived", 1]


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
def erasures(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The org's erasures unfinished since a check's read (`unfinished`, none unless a test
    names some), and the `since` of each ledger read."""
    state: dict[str, Any] = {"unfinished": [], "read": []}

    async def unfinished_since(
        org: str, since_s: int, margin_s: int, **kw: Any
    ) -> list[dict[str, Any]]:
        assert kw == {"skip_abandoned": True}
        state["read"].append(since_s)
        return state["unfinished"]

    monkeypatch.setattr(items_gone.ledger_reads, "unfinished_since", unfinished_since)
    return state


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch, erasures: dict[str, Any]) -> dict[str, Any]:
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
    found = await items_gone.check_sets("acme", sets, 1_700)
    assert checked["written"] == [(SHADOW, 1, True), (SHADOW, 2, False), (SHADOW, 5, True)]
    assert found == Counter(checked=5, gone=2, back=1)
    # The items were asked in one read.
    assert len(checked["asked"]) == 1


async def test_a_check_of_no_set_reads_nothing(
    checked: dict[str, Any], erasures: dict[str, Any]
) -> None:
    assert await items_gone.check_sets("acme", [], 1_700) == Counter()
    assert checked["asked"] == [] and erasures["read"] == []


async def test_a_check_writes_nothing_of_a_shadow_an_unfinished_erasure_may_reach(
    checked: dict[str, Any], erasures: dict[str, Any]
) -> None:
    """Fails when a page read before a namespace erasure writes its sets after the erasure
    deleted the shadow's rows: those rows would outlive the namespace they name. An
    erasure unfinished since the page was read that may reach the shadow's target (its
    own, or a list naming it) leaves the shadow's changes unwritten; a user erasure, which
    deletes no row of the table, and one of another namespace do not. A page that changes
    nothing reads no ledger."""
    checked["left"] = {P}
    sets = [CarriedSet(SHADOW, 1, 101, 1), CarriedSet("ops~derived", 2, 101, 1)]
    erasures["unfinished"] = [
        {"scope_type": "user_id", "scope_value": "ana"},
        {"scope_type": "namespace", "scope_value": "hr"},
    ]
    found = await items_gone.check_sets("acme", sets, 1_700)
    assert checked["written"] == [(SHADOW, 1, True), ("ops~derived", 2, True)]
    assert erasures["read"] == [1_700] and found["gone"] == 2

    for scope in (
        {"scope_type": "namespace", "scope_value": "eng"},
        {"scope_type": "namespace_list", "scope_value": json.dumps({"namespaces": ["eng"]})},
    ):
        checked["written"].clear()
        erasures["unfinished"] = [scope]
        found = await items_gone.check_sets("acme", sets, 1_700)
        assert checked["written"] == [("ops~derived", 2, True)], scope
        assert found["gone"] == 1

    # Every state already stored: nothing to write, no ledger read.
    erasures["read"].clear()
    checked["stored"] = {(SHADOW, 1): True, ("ops~derived", 2): True}
    await items_gone.check_sets("acme", sets, 1_700)
    assert erasures["read"] == []


async def test_a_stored_set_no_longer_live_is_stored_as_back(
    monkeypatch: pytest.MonkeyPatch, erasures: dict[str, Any]
) -> None:
    """Fails when a stale set is left stored as gone, or when a page that holds fewer sets
    than one read takes is not taken as the record's end."""
    written: list[tuple[str, int, bool]] = []
    read: list[tuple[tuple[str, int], int]] = []

    async def stored_gone(org: str, after: tuple[str, int], limit: int) -> list[tuple[str, int]]:
        read.append((after, limit))
        return [(SHADOW, 1), (SHADOW, 2), (SHADOW, 3)]

    async def items_carried(org: str, keys: Any) -> dict[tuple[str, int], tuple[int, int]]:
        # 1 is live with items; 2 is no longer live; 3 is live and carries none.
        return {(SHADOW, 1): (101, 1), (SHADOW, 3): (0, 0)}

    async def write_states(org: str, changes: Sequence[tuple[str, int, bool]]) -> None:
        written.extend(changes)

    monkeypatch.setattr(store, "stored_gone", stored_gone)
    monkeypatch.setattr(items_gone.label_sets, "items_carried", items_carried)
    monkeypatch.setattr(store, "write_states", write_states)
    assert await items_gone.clear_stale("acme", ("", 0)) == (2, None)
    assert written == [(SHADOW, 2, False), (SHADOW, 3, False)]
    assert read == [(("", 0), store.STORED_MAX)]
    # A full page: more may follow its last set.
    monkeypatch.setattr(store, "STORED_MAX", 3)
    assert await items_gone.clear_stale("acme", (SHADOW, 0)) == (2, (SHADOW, 3))
    assert read[-1] == ((SHADOW, 0), 3)
    # A shadow an unfinished erasure may reach: its rows are the erasure's to delete.
    written.clear()
    erasures["unfinished"] = [{"scope_type": "namespace", "scope_value": "eng"}]
    assert await items_gone.clear_stale("acme", (SHADOW, 0)) == (0, (SHADOW, 3))
    assert written == []


async def test_a_stored_state_carries_every_column_the_table_does_not_fill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a set's row of `loom.label_items_gone` is stored without a column the
    table does not fill: under FINAL the new version would serve that column's DEFAULT.
    The table fills `version`, and `found_at` with the time of the write: a pass stores a
    set again only when its state differs from the one the pass read, so a set stored as
    gone was found then, and the reads of `found_at`, a page of a shadow's gone sets and
    those among a person's kept sets, take the sets stored as gone alone."""
    recorded = RecordingCH().install(monkeypatch)
    await store.write_states("acme", [(SHADOW, 1, True), (SHADOW, 2, False)])
    gone, back = recorded.inserted(store.GONE)
    schema = schema_ddl.columns("label_items_gone", materialized=False)
    assert set(gone) == set(back) == set(schema) - {"found_at", "version"}
    assert (gone["label_set_id"], gone["removed"]) == (1, 0)
    assert (back["label_set_id"], back["removed"]) == (2, 1)
    assert schema["found_at"] == "DateTime64(3) DEFAULT now64(3)"
    assert schema["version"] == "UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))"
    reads = [
        sql for name, sql in vars(store).items() if name.endswith("_SQL") and "found_at" in sql
    ]
    assert reads == [store._GONE_IN_SQL, store._GONE_AMONG_SQL]
    assert all("AND removed = 0" in sql for sql in reads)


# --- The worklist ---------------------------------------------------------------------------


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The shadow's gone sets: 1 kept for ana, 2 labelled, 3 kept for a bot's writer
    identity, 4 kept for ben, who left, 5 kept for cy, who did not; one row each. The
    shadow's loaded sets hold 1 to 3; 4 and 5, removed since or past a capped load, are
    read by id. The caller is ana, unless a test names another."""
    state: dict[str, Any] = {
        "person": "ana",
        "bot": False,
        "departed": {"ben@example.com": T1},
        "ties": {"ben": ("ben@example.com",)},
        "sets": {1: _kept("ana"), 2: LABELLED, 3: WRITER_KEPT, 4: _kept("ben"), 5: _kept("cy")},
        "loaded": (1, 2, 3),
        "found": {1: T0, 2: T1, 3: T1, 4: T2, 5: T0},
        "rows": {},
        "asked_rows": [],
        "asked_by_id": [],
        "asked_among": [],
        "gone_reads": [],
    }

    def longest_gone() -> list[tuple[int, datetime]]:
        # The longest gone first, as the statements order them.
        return sorted(state["found"].items(), key=lambda kv: (kv[1], kv[0]))

    async def gone_in(org: str, shadow: str, limit: int) -> dict[int, datetime]:
        assert shadow == SHADOW
        state["gone_reads"].append(limit)
        return dict(longest_gone()[:limit])

    async def gone_among(org: str, shadow: str, ids: Any) -> dict[int, datetime]:
        assert shadow == SHADOW
        state["asked_among"].append(sorted(ids))
        return {i: at for i, at in longest_gone() if i in set(ids)}

    async def kept_sets(org: str, person: str) -> dict[str, frozenset[int]]:
        entry = label_scope.kept_entry(person)
        return {SHADOW: frozenset(i for i, e in state["sets"].items() if entry in e)}

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        held = tuple(ShadowSet(i, state["sets"][i]) for i in state["loaded"])
        return {SHADOW: ShadowSets(held)}

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        state["asked_by_id"].append(sorted(ids))
        return {i: state["sets"][i] for i in ids if i in state["sets"]}

    async def rows_carrying(org: str, shadow: str, ids: Any, limit: int) -> list[HeadRow]:
        state["asked_rows"].append(list(ids))
        rows = [r for i in ids for r in state["rows"].get(i, [HeadRow(_id(i), i, "a", T0)])]
        return rows[:limit]

    async def departed_people(org: str) -> tuple[dict[str, datetime], bool]:
        return dict(state["departed"]), False

    async def verified_ties(org: str, people: Any, **_: Any) -> dict[str, tuple[str, ...]]:
        return {p: state["ties"][p] for p in people if p in state["ties"]}

    monkeypatch.setattr(store, "gone_in", gone_in)
    monkeypatch.setattr(store, "gone_among", gone_among)
    monkeypatch.setattr(items_gone.namespace_labels, "kept_sets", kept_sets)
    monkeypatch.setattr(items_gone.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(items_gone.namespace_labels, "sets_by_id", sets_by_id)
    monkeypatch.setattr(store, "rows_carrying", rows_carrying)
    monkeypatch.setattr(items_gone.decision_owners, "departed_people", departed_people)
    monkeypatch.setattr(items_gone.aliases, "verified_ties", verified_ties)
    monkeypatch.setattr(items_gone.labels, "request_person", lambda: state["person"])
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
    # cy did not leave: cy's kept row is cy's alone to delete, and not read. The rows are
    # read longest gone first.
    assert listed["asked_rows"] == [[1, 2, 3, 4]]
    # The sets the shadow's loaded copy lacks are read by id, and only those.
    assert listed["asked_by_id"] == [[4, 5]]
    total, _, entries = await items_gone.gone_waiting("acme", "eng", 2, Caller("admin", "ana"))
    assert total == 4 and [e.ref for e in entries] == [_id(1), _id(2)]


async def test_a_capped_listing_keeps_the_longest_gone_sets_and_their_rows(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past either bound the listing keeps the longest gone: the sets past the first three
    by when they were found gone, and the rows past the first two of the sets kept, in that
    order, whatever their ids or ages."""
    monkeypatch.setattr(store, "SETS_LISTED_MAX", 3)
    monkeypatch.setattr(store, "ROWS_LISTED_MAX", 2)
    listed["found"] = {4: T0, 3: T1, 2: T1, 1: T2}
    listed["departed"] = {"ben@example.com": T0}
    listed["rows"] = {4: [HeadRow(_id(40), 4, "a", T2), HeadRow(_id(41), 4, "a", T2)]}
    total, capped, entries = await items_gone.gone_waiting(
        "acme", "eng", 10, Caller("admin", "ana")
    )
    # Set 1, the most recently gone, is past the sets' bound; its row is not read.
    assert listed["asked_rows"] == [[4, 2, 3]]
    assert (total, capped) == (2, True)
    assert [(e.ref, e.waiting_since) for e in entries] == [(_id(40), T0), (_id(41), T0)]


async def test_more_gone_sets_than_one_field_holds_are_read_by_id_in_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the label sets of a large gone shadow are bound in one parameter: past
    one form field ClickHouse refuses the read, and the whole kind reads as unavailable.
    Ids the shadow's loaded copy lacks are read in parts that each fit a field."""
    ids = [2**63 + n for n in range(10_000)]
    assert not ch_params.fits(ids)
    sent: list[list[int]] = []

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            sent.append(params["ids"])
            return [{"label_set_id": i, "input_namespaces": list(LABELLED)} for i in params["ids"]]

    monkeypatch.setattr(namespace_labels.pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "get_client", Client)
    found = await namespace_labels.sets_by_id("acme", SHADOW, ids)
    assert len(sent) > 1 and all(ch_params.fits(part) for part in sent)
    assert [i for part in sent for i in part] == ids
    assert found == dict.fromkeys(ids, LABELLED)


async def test_an_admin_whose_directory_read_fails_is_listed_a_floor(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str) -> Any:
        raise RuntimeError("the directory cannot be read")

    monkeypatch.setattr(items_gone.decision_owners, "departed_people", unreadable)
    with degradations.scoped() as notes:
        total, capped, entries = await items_gone.gone_waiting(
            "acme", "eng", 10, Caller("admin", "ana")
        )
    assert (total, capped) == (3, True)
    assert _id(4) not in {e.ref for e in entries}
    # The rows kept for people who left are left out: the answer says it is smaller.
    assert notes == ["namespace.worklist: departed_unread (label_item_gone)"]


async def test_an_admin_whose_directory_read_fails_on_a_later_part_is_listed_a_floor(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gone sets are judged two at a time, a directory read each part: cy's set and the
    labelled one first, then ben's. With both reads answered the admin is listed the
    labelled row and ben's, not capped; with the second read failing ben's row is left
    out, and the listing says it is capped and why."""
    monkeypatch.setattr(store, "SETS_LISTED_MAX", 2)
    listed["found"] = {5: T0, 2: T1, 4: T2}
    reads: list[str] = []
    failing = {"from": 99}

    async def departed_people(org: str) -> tuple[dict[str, datetime], bool]:
        reads.append(org)
        if len(reads) >= failing["from"]:
            raise RuntimeError("the directory cannot be read")
        return dict(listed["departed"]), False

    monkeypatch.setattr(items_gone.decision_owners, "departed_people", departed_people)
    admin = Caller("admin", "ana")
    total, capped, entries = await items_gone.gone_waiting("acme", "eng", 10, admin)
    assert (total, capped, len(reads)) == (2, False, 2)
    assert [(e.ref, e.state) for e in entries] == [(_id(2), "labelled"), (_id(4), "kept")]
    reads.clear()
    failing["from"] = 2
    with degradations.scoped() as notes:
        total, capped, entries = await items_gone.gone_waiting("acme", "eng", 10, admin)
    assert (total, capped, len(reads)) == (1, True, 2)
    assert [(e.ref, e.state) for e in entries] == [(_id(2), "labelled")]
    assert notes == ["namespace.worklist: departed_unread (label_item_gone)"]


async def test_an_admin_s_read_of_the_gone_sets_is_bounded_alike_for_every_admin(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow's gone sets are read once, as many as one read of the label sets loads
    and one more: past that bound the listing is capped, whatever the admin is listed."""
    monkeypatch.setattr(items_gone.namespace_labels, "SETS_READ_MAX", 4)
    total, capped, _ = await items_gone.gone_waiting("acme", "eng", 10, Caller("admin", "ana"))
    assert listed["gone_reads"] == [5] and capped
    monkeypatch.setattr(items_gone.namespace_labels, "SETS_READ_MAX", 5)
    total, capped, _ = await items_gone.gone_waiting("acme", "eng", 10, Caller("admin", "ana"))
    assert listed["gone_reads"] == [5, 6] and (total, capped) == (4, False)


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


async def test_each_row_kept_for_a_person_who_left_is_listed_the_first_with_the_count(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ben and dee left, ben first, and cy did not: each of their rows kept in the shadow,
    gone or not, is an entry of its own an admin deletes by its id, dee's after ben's, each
    person's oldest first, the person's first entry counting the person's rows."""
    loaded: list[str] = []
    listed["departed"] = {"ben@example.com": T0, "dee@example.com": T1}
    listed["ties"] = {"ben": ("ben@example.com",), "dee": ("dee@example.com",)}
    held = (
        ShadowSet(4, _kept("ben")),
        ShadowSet(6, _kept("ben")),
        ShadowSet(5, _kept("cy")),
        ShadowSet(7, _kept("dee")),
        ShadowSet(2, LABELLED),
    )

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        loaded.extend(shadows)
        return {SHADOW: ShadowSets(held)}

    listed["rows"] = {
        4: [HeadRow(_id(40), 4, "a", T1), HeadRow(_id(41), 4, "b", T2)],
        6: [HeadRow(_id(60), 6, "a", T0)],
        7: [HeadRow(_id(70), 7, "a", T0)],
    }
    monkeypatch.setattr(items_gone.namespace_labels, "shadow_sets", shadow_sets)
    total, capped, entries = await items_gone.kept_inactive_waiting(
        "acme", "eng", 10, Caller("admin", "ana")
    )
    # Only the sets of the people who left are read, the one who left first first.
    assert listed["asked_rows"] == [[4, 6, 7]]
    assert (total, capped) == (4, False)
    assert [(e.ref, e.target_key, e.label, e.open_count, e.agent) for e in entries] == [
        (_id(60), _id(60), "ben", 3, "a"),
        (_id(40), _id(40), "ben", None, "a"),
        (_id(41), _id(41), "ben", None, "b"),
        (_id(70), _id(70), "dee", 1, "a"),
    ]
    assert [e.waiting_since for e in entries] == [T0, T0, T0, T1]
    assert {(e.kind, e.state) for e in entries} == {("kept_person_inactive", "kept")}
    _, _, cut = await items_gone.kept_inactive_waiting("acme", "eng", 2, Caller("admin", "ana"))
    assert [e.ref for e in cut] == [_id(60), _id(40)]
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

    async def row_reach(org: str, namespace: str, role: Any) -> bool | None:
        assert namespace == "eng"
        return None if state["admin"] is None else bool(state["admin"])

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


async def test_an_admin_grant_that_cannot_be_read_refuses_and_marks_the_answer(
    deleting: dict[str, Any],
) -> None:
    """Fails when an unread admin grant deletes, or refuses as a caller's own answer: the
    refusal is the server's, which the request's row then counts."""
    deleting["admin"] = None
    with request_work.bind(request_work.RequestWork()):
        assert await _delete(_id(2)) is False
        assert fail_closed.answered_unverified()
    with request_work.bind(request_work.RequestWork()):
        # The row's person deletes it without the admin check.
        assert await _delete(_id(1)) is True
        assert not fail_closed.answered_unverified()
    assert deleting["deleted"] == [1]


@pytest.fixture
def unread_delete(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """`handlers.delete_unread_row` over faked writes: each tombstone written, by its row's
    id, with whether the request's audit label was still unnoted when it was built."""
    tombstoned: list[tuple[str, bool]] = []

    async def nothing(*a: Any, **kw: Any) -> Any:
        return None

    async def tombstone(head: Any, **kw: Any) -> None:
        # As the row builder notes the tombstone it builds (`audit_label.note`).
        tombstoned.append((head.memory_id, audit_label._unnoted.get()))
        audit_label.note({**vars(head), "tombstoned_at": T2})

    class Removal:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: Any) -> None:
            return None

    async def key_live(head: Any) -> bool:
        return True

    monkeypatch.setattr(handlers.protection_gate, "refuse_early", nothing)
    monkeypatch.setattr(handlers, "version_over", lambda head: head.version + 1)
    monkeypatch.setattr(handlers, "_removal", lambda *a: Removal())
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    monkeypatch.setattr(handlers, "_key_still_live", key_live)
    monkeypatch.setattr(handlers, "_retire_followers", nothing)
    return tombstoned


def _unread_row(**columns: Any) -> SimpleNamespace:
    return SimpleNamespace(
        org="acme", namespace=SHADOW, memory_id=_id(1), label_set_id=7, version=3, **columns
    )


async def test_the_delete_is_audited_and_its_audit_row_takes_the_rows_label(
    unread_delete: list[tuple[str, bool]],
) -> None:
    """Fails when the delete of another person's row leaves no audit row, or when that row,
    which names the deleted row's id, is served to every reader of the namespace: the op is
    audited, and the tombstone, which keeps the row's label, is noted for its audit row."""
    assert memory_delete_unreadable.audit is True
    with request_work.bind(request_work.RequestWork()):
        assert await handlers.delete_unread_row(_unread_row()) is True
        subject = audit_label.stored_subject("acme", "eng", {"memory_id": _id(1)})
    assert unread_delete == [(_id(1), False)]
    assert subject[audit_label.FIELD] == [
        {"namespace": SHADOW, "input_namespaces": [], "label_set_id": 7, "reach_removed": []}
    ]


@pytest.mark.parametrize("mode", ["no_delete", "read_only"])
async def test_a_locked_row_is_deleted_since_no_caller_can_read_it_to_unlock_it(
    unread_delete: list[tuple[str, bool]], mode: str
) -> None:
    """Fails when a lock keeps a row that reads for nobody: `memory.unlock` reads the row by
    its key, which no caller can, so the lock would keep the row, and its entry, forever."""
    row = _unread_row(lock_mode=mode, lock_until=None)
    # The lock is one memory.delete refuses.
    with pytest.raises(HTTPException) as refused:
        lock.assert_unlocked(row, "delete", op="memory.delete")
    assert refused.value.status_code == 423
    with request_work.bind(request_work.RequestWork()):
        assert await handlers.delete_unread_row(row) is True
    assert unread_delete == [(_id(1), False)]


async def test_the_delete_of_a_rows_last_version_carries_no_mirrored_mark(
    unread_delete: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete of a row whose key keeps no live version builds the label
    condition that picks the summaries it leaves as they are as a read that serves rows
    builds it: the delete answers `deleted` alone, and an answer that serves no row carries
    no `mirrored` mark."""
    checked: list[per_item_scope.PerItemScope] = []
    judged: list[dict[str, Any]] = []

    async def key_gone(head: Any) -> bool:
        return False

    async def scope(org: str, targets: Sequence[str]) -> label_scope.LabelScope:
        held = per_item_scope.current()
        checked.append(held)
        # As the item check of a scope that serves the rows it admits marks its request
        # where the target holds a mirrored source (`source_access.prepare`).
        if not held.checks_rows:
            assert request_work.mark_mirrored()
        return label_scope.LabelScope(targets=tuple(targets))

    async def retire_summaries(row: Any, **how: Any) -> tuple[int, int]:
        judged.append(how)
        return 0, 0

    monkeypatch.setattr(handlers, "_key_still_live", key_gone)
    monkeypatch.setattr(handlers.label_scope, "scope", scope)
    monkeypatch.setattr(handlers, "_retire_summaries", retire_summaries)
    asked = per_item_scope.PerItemScope(per_item_scope.Items.ADMITTED, per_item_scope.Rows.ADMITTED)
    with request_work.bind(request_work.RequestWork()), per_item_scope.bound(asked):
        assert await handlers.delete_unread_row(_unread_row()) is True
        assert not request_work.mirror_marked()
        # The request's own scope is the one bound once the check is done.
        assert per_item_scope.current() is asked
    # The check admits what the request's scope admits, and serves none of it.
    assert [(s.items, s.rows, s.checks_rows) for s in checked] == [
        (per_item_scope.Items.ADMITTED, per_item_scope.Rows.ADMITTED, True)
    ]
    assert [(how["op"], how["leave_served"]) for how in judged] == [("memory.delete", True)]
    assert callable(judged[0]["served"])
