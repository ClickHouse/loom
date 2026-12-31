"""What a listing of memories counts of the per-item rows its scope leaves out
(`rows_left_out`): a row of a set that carries items is left out under `none`, and under
`own` unless the request wrote it; a listing's total under its own scope is taken from the
total under a scope that serves every row the caller's check admits, read with its items
checked, on a namespace whose label scope there reads a set that carries items, as
today's list counts it by recency and by score, a decision filter over the names that
scope reads; each page of a list at another time counts the rows of the keys it covers,
and its coverage counts no key of a row it leaves out; a count that fails names no number
and fails no list; a scope that serves every such row counts nothing."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope, naming, per_item_scope, request_work
from server.core.label_scope import LabelScope
from server.core.past_time import Instants
from server.core.per_item_scope import CensusClass, Items, RequestFacts, Rows, resolve
from server.memory.app import per_item_marks, rows_left_out

SHADOW = "eng~derived"
PLAIN, ITEMS = 11, 12
# A scope loaded under no collection limit holds no set read on the reader's rows alone.
LABEL = LabelScope(
    targets=("eng",),
    shadows={SHADOW: (PLAIN, ITEMS)},
    per_item={SHADOW: frozenset({ITEMS})},
    own_actor="human:x",
)
FACTS = RequestFacts(op="memory.list", transport="http", own_actor="human:x")


@pytest.fixture(autouse=True)
def unbound() -> Iterator[None]:
    per_item_scope.bind(per_item_scope.UNBOUND)
    yield
    per_item_scope.bind(per_item_scope.UNBOUND)


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> list[LabelScope]:
    """The label scope a load under the listing's every-row scope answers, `LABEL` unless
    a case replaces it, and the scopes it was loaded under."""
    answers = [LABEL]

    async def scope(org: str, targets: list[str]) -> LabelScope:
        assert (org, targets) == ("acme", ["eng"])
        every = per_item_scope.current()
        assert (every.items, every.rows) == (Items.ADMITTED, Rows.ADMITTED)
        # Its check marks no mirror read: the request serves no document.
        assert every.checks_rows
        return answers[0]

    monkeypatch.setattr(label_scope, "scope", scope)
    return answers


def _row(label_set_id: int, actor: str, namespace: str = SHADOW) -> dict[str, Any]:
    return {"namespace": namespace, "label_set_id": label_set_id, "actor": actor}


@pytest.mark.parametrize(
    ("sent", "left"),
    [
        pytest.param("own", {(ITEMS, "human:y")}, id="own"),
        pytest.param(False, {(ITEMS, "human:y"), (ITEMS, "human:x")}, id="none"),
        pytest.param(True, set(), id="admitted"),
    ],
)
def test_a_row_is_left_out_by_the_rows_its_scope_serves(sent: Any, left: set[Any]) -> None:
    scope = resolve(CensusClass.BULK, sent, FACTS)
    rows = [
        _row(PLAIN, "human:y"),
        _row(0, "human:y", namespace="eng"),
        _row(ITEMS, "human:y"),
        _row(ITEMS, "human:x"),
    ]
    found = {
        (r["label_set_id"], r["actor"]) for r in rows if rows_left_out.left_out(r, LABEL, scope)
    }
    assert found == left


async def test_a_total_counts_what_its_scope_leaves_out_of_every_admitted_row(
    loaded: list[LabelScope],
) -> None:
    """Fails when the count is not read under a scope that checks the caller's items and
    serves every row they admit, or when the difference is not the answer's count."""
    per_item_scope.bind(resolve(CensusClass.BULK, "own", FACTS))
    read: list[tuple[Items, Rows]] = []

    async def every() -> int:
        scope = per_item_scope.current()
        read.append((scope.items, scope.rows))
        return 5

    await rows_left_out.note_total_left_out("acme", "eng", 3, every)
    assert read == [(Items.ADMITTED, Rows.ADMITTED)]
    entry = per_item_scope.applied_entry()
    assert entry is not None and (entry.served, entry.left_out) == (
        {"items": "none", "rows": "own"},
        2,
    )


async def test_a_namespace_with_no_admitted_per_item_set_reads_no_other_total(
    loaded: list[LabelScope],
) -> None:
    loaded[0] = LabelScope(targets=("eng",), shadows={SHADOW: (PLAIN,)})
    per_item_scope.bind(resolve(CensusClass.BULK, "own", FACTS))

    async def every() -> int:
        raise AssertionError("no other total is read")

    await rows_left_out.note_total_left_out("acme", "eng", 3, every)
    # Decided by the sets the caller may read: the answer names no count.
    assert per_item_scope.applied_entry() is None


async def test_a_failed_total_names_no_number_and_fails_no_list(
    loaded: list[LabelScope],
) -> None:
    """Fails when a count beside the list's own reads fails the list, or names a number."""
    per_item_scope.bind(resolve(CensusClass.BULK, False, FACTS))

    async def every() -> int:
        raise RuntimeError("the count timed out")

    await rows_left_out.note_total_left_out("acme", "eng", 3, every)
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None


async def test_a_failed_load_of_the_every_row_scope_names_no_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scope(org: str, targets: list[str]) -> LabelScope:
        raise RuntimeError("the grants are unreadable")

    async def every() -> int:
        raise AssertionError("no total is read")

    monkeypatch.setattr(label_scope, "scope", scope)
    per_item_scope.bind(resolve(CensusClass.BULK, "own", FACTS))
    await rows_left_out.note_total_left_out("acme", "eng", 3, every)
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None


async def test_a_scope_that_serves_every_admitted_row_counts_nothing() -> None:
    per_item_scope.bind(resolve(CensusClass.BULK, True, FACTS))

    async def every() -> int:
        raise AssertionError("no count is read")

    assert await rows_left_out.every_label("acme", "eng") is None
    await rows_left_out.note_total_left_out("acme", "eng", 3, every)
    assert per_item_scope.applied_entry() is None


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Items, Rows, bool]]:
    """Today's list by recency over a namespace of 5 rows its caller's check admits, 3 of
    which its rows serve: each count's per-item scope, and whether it counted today's."""
    from server.memory import store as memory_repo
    from server.memory.app.query import reset_list_counts_cache

    reset_list_counts_cache()
    seen: list[tuple[Items, Rows, bool]] = []

    async def scope(org: str, targets: list[str]) -> LabelScope:
        return LABEL

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        return 4200

    async def readable_shadow_version(org: str, label: LabelScope, **kw: Any) -> int:
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        return []

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        scope = per_item_scope.current()
        seen.append((scope.items, scope.rows, "created_since" in kw))
        return 5 if scope.rows is Rows.ADMITTED else 3

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "readable_shadow_version", readable_shadow_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    return seen


async def test_todays_list_by_recency_counts_its_total_again_under_every_row(
    counted: list[tuple[Items, Rows, bool]],
) -> None:
    """Fails when today's list does not count what its rows leave out of its total, or
    counts today's rows again under the every-row scope."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    per_item_scope.bind(resolve(CensusClass.BULK, "own", FACTS))
    out = await _handle_memory_list(MemoryListInput(org="acme", namespace="eng", agent="*"), None)
    assert out.total == 3
    assert counted == [
        (Items.NONE, Rows.OWN, False),
        (Items.NONE, Rows.OWN, True),
        (Items.ADMITTED, Rows.ADMITTED, False),
    ]
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 2


class _ScoreCH:
    """The score list's statements: no row on its page, and each count of `loom.memory`
    the rows its namespace term reads, 5 under the every-row term (`le_`), else 3."""

    def __init__(self) -> None:
        self.counts: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.counts.append(sql)
        self.params.append(dict(params or {}))
        return {"n": 5 if "{le_" in sql else 3}


async def test_todays_list_by_score_counts_its_total_again_under_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the score list does not count what its rows leave out, or counts it
    with other terms than its own total's."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    loads: list[Rows] = []

    async def scope(org: str, targets: list[str]) -> LabelScope:
        loads.append(per_item_scope.current().rows)
        return LABEL

    ch = _ScoreCH()
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(query, "get_client", lambda: ch)
    per_item_scope.bind(resolve(CensusClass.BULK, False, FACTS))
    body = MemoryListInput(org="acme", namespace="eng", agent="*", sort_by="score", prefix="p_")
    out = await query._handle_memory_list(body, None)
    assert out.total == 3 and Rows.ADMITTED in loads
    total, every = ch.counts
    assert "{le_" not in total and "{ls_" not in every
    # The same statement but for the namespace term, which comes before every other.
    rest = "AND tombstoned_at IS NULL AND status != 'rejected'"
    assert rest in total and total.split(rest, 1)[1] == every.split(rest, 1)[1]
    assert "startsWith(memory_key" in every
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 2


async def test_a_decision_filter_is_counted_over_the_names_the_every_row_scope_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count of what a list by score leaves out filters decisions by the
    sources of the names its request's own scope reads: under `own` those leave out a
    shadow whose sets all carry items, so a mined origin counts none of that shadow's rows
    and `recorded` counts every one."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query
    from server.memory.domain.decision_filters import filter_of

    async def scope(org: str, targets: list[str]) -> LabelScope:
        # The request's own scope reads none of the shadow's sets, which all carry items.
        if per_item_scope.current().rows is Rows.ADMITTED:
            return LabelScope(
                targets=("eng",), shadows={SHADOW: (ITEMS,)}, per_item={SHADOW: frozenset({ITEMS})}
            )
        return LabelScope(targets=("eng",))

    ch = _ScoreCH()
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(query, "get_client", lambda: ch)
    per_item_scope.bind(resolve(CensusClass.BULK, "own", FACTS))
    body = MemoryListInput(org="acme", namespace="eng", agent="*", sort_by="score")
    await query._handle_memory_list(body, filter_of((), "meeting", None))
    total, every = ch.params
    assert "loom.decision_sources" in ch.counts[1]
    assert (total["dfk_n"], every["dfk_n"]) == (["eng"], ["eng", SHADOW])
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 2


# A list at another time of the namespace `ns`, whose shadow holds a plain set and a set
# that carries items (`_at`): rows of the caller's (`human:x`) and of another writer's.
PAST_SHADOW = naming.shadow_of("ns")
PAST_LABEL = LabelScope(
    targets=("ns",),
    shadows={PAST_SHADOW: (PLAIN, ITEMS)},
    per_item={PAST_SHADOW: frozenset({ITEMS})},
    own_actor="human:x",
)
# The record time the list reads.
KNOWN = datetime(2020, 1, 1, tzinfo=UTC)
_PLAIN = {"namespace": "ns", "label_set_id": 0, "actor": "human:y"}
_MINE = {"namespace": PAST_SHADOW, "label_set_id": ITEMS, "actor": "human:x"}
_THEIRS = {"namespace": PAST_SHADOW, "label_set_id": ITEMS, "actor": "human:y"}


def _at(
    monkeypatch: pytest.MonkeyPatch,
    held: dict[str, dict[str, Any]],
    *,
    pending: tuple[str, ...] = (),
    headless: dict[str, dict[str, Any]] | None = None,
) -> None:
    """The scope of `ns` at `KNOWN`: each key of `held` with one version of those
    columns, its head above its history for a key of `pending`, and the heads of
    `headless` with no history row, each with its row's columns, as the read of those
    heads returns them to its filter."""
    from server.memory.app import past_time
    from tests.unit.test_past_time_read import _bounds, _head, _row, _stub

    _stub(monkeypatch, "none")
    version = _instants().record_ns - 1
    rows = {("a", "-", "-", name): cols for name, cols in held.items()}

    def _version(key: Any) -> Any:
        memory_id = str(uuid.uuid5(uuid.NAMESPACE_URL, key[3]))
        return _row(version, memory_key=key[3], memory_id=memory_id, **rows[key])

    async def _keys(*_a: Any, after: Any, limit: int, **_k: Any) -> Any:
        later = [key for key in sorted(rows) if after is None or key > after]
        return [past_time.store.ReducedKey(key, version, False) for key in later[:limit]]

    async def _versions(_o: str, _n: str, ids: Any, *_a: Any, **_k: Any) -> Any:
        return {key: [_version(key)] for key in ids}

    async def _whole(_o: str, _n: str, served: Any, **_k: Any) -> Any:
        return {(key, v): _version(key) for key, v in served}

    async def _bounds_and_heads(_o: str, _n: str, ids: Any, *_a: Any, **_k: Any) -> Any:
        # Each key under the name its version is stored under (`store.ByName`).
        heads = {
            key: {rows[key]["namespace"]: _head(version + (5 if key[3] in pending else 0))}
            for key in ids
        }
        return {key: {rows[key]["namespace"]: _bounds(version)} for key in ids}, heads, None

    async def _behind(_q: Any, _ns: int, *, after: Any, up_to: Any, keeps: Any, **_k: Any) -> Any:
        found = {("a", "-", "-", name): cols for name, cols in (headless or {}).items()}
        return {
            key: _head(version)
            for key, cols in found.items()
            if (after is None or key > after) and (up_to is None or key <= up_to)
            if keeps is None or keeps(cols)
        }

    async def scope(org: str, targets: list[str]) -> LabelScope:
        return PAST_LABEL

    async def _fence(*_a: Any, **_k: Any) -> Any:
        return past_time.Fence()

    monkeypatch.setattr(past_time, "_fence", _fence)
    monkeypatch.setattr(past_time.store, "keys_at", _keys)
    monkeypatch.setattr(past_time.store, "versions_at", _versions)
    monkeypatch.setattr(past_time.store, "version_rows", _whole)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_and_heads)
    monkeypatch.setattr(past_time.store, "heads_behind", _behind)
    monkeypatch.setattr(label_scope, "scope", scope)
    # The page's rows mark the answer when another writer's per-item row is served
    # (`per_item_marks.serves`), judged by the caller's writer.
    monkeypatch.setattr(per_item_marks, "writer_actor", lambda: "human:x")


def _instants() -> Any:
    from tests.unit.test_past_time_read import _ns

    return Instants(clock="record", record_ns=_ns(KNOWN))


async def _list_page(limit: int, after: Any = None) -> tuple[list[str], Any, int | None, Any]:
    """A page of the list at `KNOWN` under `own`: its keys, its cursor's position, the
    count its answer names of what it left out, and its coverage's gaps."""
    from server.memory.app import past_time_list
    from tests.unit.test_past_time_read import _list_input

    per_item_scope.bind(resolve(CensusClass.BULK, "own", FACTS))
    out = await past_time_list.list_at(
        _list_input(known_as_of=KNOWN, limit=limit), _instants(), after
    )
    entry = per_item_scope.applied_entry()
    assert out.coverage is not None
    gaps = [(g.reason, g.count) for g in out.coverage.gaps]
    position = None
    if out.next_cursor is not None:
        held = past_time_list.asked(_list_input(known_as_of=KNOWN, cursor=out.next_cursor))
        assert held is not None
        position = held[1]
    return [e.memory_key for e in out.entries], position, entry and entry.left_out, gaps


async def test_each_page_of_a_list_at_another_time_counts_the_rows_of_its_own_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page at another time counts a row it left out past its position,
    which the next page judges and counts again, or lists another writer's per-item row:
    the first page of two judges `a3` past the last key it lists, `a2`."""
    _at(
        monkeypatch,
        {"a1": _PLAIN, "a2": _MINE, "a3": _THEIRS, "a4": _PLAIN, "a5": _THEIRS},
    )
    first = await _list_page(2)
    assert first[:3] == (["a1", "a2"], ("a", "-", "-", "a2"), 0)
    second = await _list_page(2, first[1])
    assert second[:3] == (["a4"], None, 2)


async def test_a_page_at_another_time_covers_no_key_of_a_row_it_leaves_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the coverage of a list under `own` counts a gap of a key whose row is
    another writer's per-item row, which the page neither lists nor counts as left out:
    a head above its history, or a head the history holds no row of. The caller's own
    such keys are counted."""
    _at(
        monkeypatch,
        {"a1": _PLAIN, "a2": _MINE, "a3": _THEIRS},
        pending=("a2", "a3"),
        headless={"b1": _MINE, "b2": _THEIRS},
    )
    keys, position, left_out, gaps = await _list_page(10)
    assert (keys, position, left_out) == (["a1"], None, 0)
    assert gaps == [("pending", 2)]


async def test_a_page_read_under_every_row_notes_each_row_it_serves_with_its_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a list at another time, read under a scope that notes none of its sets
    that carry items on the run's read record, leaves the record without the set of a row
    it served: a write after the list would draw on none of that row's items. A row it
    left out is not noted."""
    _at(monkeypatch, {"a1": _PLAIN, "a2": _MINE, "a3": _THEIRS})
    with request_work.collect_served() as served:
        keys, *_ = await _list_page(10)
    assert keys == ["a1", "a2"]
    assert served.label_sets == {(PAST_SHADOW, ITEMS)}
    assert served.admitted.get(PAST_SHADOW, set()) <= {PLAIN}
