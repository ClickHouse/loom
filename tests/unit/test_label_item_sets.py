"""A label's per-item entries as an interned item set: the set's id and the label's id
(`label_scope.item_set_id`, `label_identity`), the kept person entry, the stores that keep
a set once and never store a retired set's items under its id again (`label_item_sets`,
its Postgres twin, `labels.record_item_set`), the label set stores, which store a set
that carries items only under its label's id, and the reverse read from an item to the
label sets that carry it (`labels.sets_carrying`)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import ShadowSet
from server.core import ch, ch_params, pg, set_ids
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.errors import DerivationPendingError, ValidationError
from server.core.label_scope import (
    RETIRED_ITEM,
    AdmitContext,
    ItemRef,
    entry_admitted,
    is_kept_entry,
    item_key,
    item_set_id,
    kept_entry,
    label_identity,
    person_of,
)
from server.memory.app import labels
from server.memory.store import label_item_sets, label_item_sets_pg, label_sets, label_sets_pg
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG = "acme"
A = ItemRef("acl-" + "a" * 24, "https://docs.example.com/a")
B = ItemRef("acl-" + "a" * 24, "https://docs.example.com/b")
C = ItemRef("acl-" + "c" * 24, "https://docs.example.com/a")
WAITED = sequential_quorum_insert_settings()


# --- identity -------------------------------------------------------------------------


def test_an_item_set_id_ignores_order_and_repetition() -> None:
    assert item_set_id([A, B, C]) == item_set_id([C, A, B, A]) != 0
    assert item_set_id([]) == 0
    assert item_set_id([A]) != item_set_id([B]) != item_set_id([C])
    assert item_key(A) == f"{A.mirror}\x1f{A.source_uri}"


def test_each_generation_of_a_set_has_its_own_id() -> None:
    ids = {item_set_id([A, B], g) for g in range(4)}
    assert len(ids) == 4 and item_set_id([A, B], 0) == item_set_id([B, A])
    assert item_set_id([B, A, A], 2) == item_set_id([A, B], 2)
    assert item_set_id([], 3) == 0


@pytest.mark.parametrize("item", [RETIRED_ITEM, ItemRef("", A.source_uri), ItemRef(A.mirror, "")])
def test_an_item_missing_a_part_has_no_key(item: ItemRef) -> None:
    """The retired marker is never an item, so no stored set holds it but a retired one."""
    with pytest.raises(ValueError, match="names a mirror and a source URI"):
        item_key(item)


@pytest.mark.parametrize(
    "item",
    [
        ItemRef(A.mirror, "https://docs.example.com/a\nacl-x\x1fb"),
        ItemRef(A.mirror, "https://docs.example.com/a\x1fb"),
        ItemRef(A.mirror + "\n", A.source_uri),
    ],
)
def test_an_item_whose_parts_hold_a_separator_has_no_key(item: ItemRef) -> None:
    """Two sets {(m, "a"), (m, "b\\nm\\x1fc")} and {(m, "a\\nm\\x1fb"), (m, "c")} would
    join to the same text, so an item holding what the id joins on is refused."""
    with pytest.raises(ValueError, match="newline or unit separator"):
        item_key(item)
    with pytest.raises(ValueError):
        item_set_id([A, item])


def test_a_label_without_items_keeps_its_entries_id() -> None:
    entries = ("r1#0", "user:p1")
    assert label_identity(entries, 0) == set_ids.set_id(entries)
    items = item_set_id([A, B])
    assert label_identity(entries, items) not in (0, set_ids.set_id(entries))
    assert label_identity(entries, items) != label_identity(entries, item_set_id([A]))
    # A label of items alone has an id, so it is stored in a shadow as any other label.
    assert label_identity((), items) != 0


_CONTEXTS = [
    AdmitContext(frozenset({"r1#0"})),
    AdmitContext(reader="p1"),
    AdmitContext(reader="p1", audience="user:p1"),
    AdmitContext(reader="p1", audience="group:g"),
    AdmitContext(reader="p1", bot="sa:x"),
    AdmitContext(bot="sa:x", audience="user:p1"),
    AdmitContext(bot="sa:x"),
    AdmitContext(reader="p2"),
]


@pytest.mark.parametrize("ctx", _CONTEXTS)
@pytest.mark.parametrize("entry", ["user:p1", "user:p1/sa:x", "user:p1/sa:y", "user:p10"])
def test_a_kept_entry_is_held_as_the_entry_it_extends(entry: str, ctx: AdmitContext) -> None:
    kept = entry + "#kept"
    assert is_kept_entry(kept) and not is_kept_entry(entry)
    assert entry_admitted(kept, ctx) == entry_admitted(entry, ctx)
    assert person_of(kept) == person_of(entry)


def test_the_kept_entry_of_a_person_is_lower_cased() -> None:
    assert kept_entry("P1") == "user:p1#kept"
    assert person_of(kept_entry("P1")) == "p1"


# --- the ClickHouse store -------------------------------------------------------------


class _CH:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.reads: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.answer: list[dict[str, Any]] = []
        self.queue: list[list[dict[str, Any]]] = []  # answers in turn, before `answer`
        self.retired: set[int] = set()
        self.fail = False

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        if self.fail:
            raise RuntimeError("quorum lost")
        self.inserts.append((table, rows, dict(settings or {})))

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None, **_: Any
    ) -> list[dict[str, Any]]:
        sequential = {"sequential": ch.sequential_reads_active()}
        self.reads.append((sql, dict(params or {}), {**(settings or {}), **sequential}))
        if "count() AS n" in sql:
            return [{"n": int(params["id"] in self.retired)}]
        return self.queue.pop(0) if self.queue else self.answer


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    fake = _CH()
    monkeypatch.setattr(ch, "get_client", lambda: fake)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    yield fake


async def test_a_set_is_one_waited_insert_of_its_sorted_items(client: _CH) -> None:
    await label_item_sets.insert_set(ORG, 7, [C, A, B, A])
    ((table, rows, settings),) = client.inserts
    assert table == "loom.label_item_sets" and settings == WAITED
    assert [(r["mirror"], r["source_uri"]) for r in rows] == [
        (A.mirror, A.source_uri),
        (B.mirror, B.source_uri),
        (C.mirror, C.source_uri),
    ]
    assert {r["item_set_id"] for r in rows} == {7} and {r["org"] for r in rows} == {ORG}


def _held(set_id: int, item: ItemRef) -> dict[str, Any]:
    return {"item_set_id": set_id, "mirror": item.mirror, "source_uri": item.source_uri}


async def test_the_sets_holding_an_item_are_read_consistently(client: _CH) -> None:
    client.answer = [_held(9, B), _held(3, A), _held(9, A)]
    assert await label_item_sets.sets_holding(ORG, [B, A, A]) == [3, 9]
    ((sql, params, settings),) = client.reads
    assert "(mirror, source_uri) IN {items:Array(Tuple(String, String))}" in sql
    assert params["items"] == [(A.mirror, A.source_uri), (B.mirror, B.source_uri)]
    assert settings == {"use_query_condition_cache": 0, "sequential": True}
    assert await label_item_sets.sets_holding(ORG, []) == []
    assert len(client.reads) == 1


async def test_the_sets_holding_many_items_are_read_in_parts_that_each_fit_a_field(
    client: _CH,
) -> None:
    """Items whose pairs render past one form field are read in parts that each fit, and
    a set two parts find is answered once, in order."""
    items = [ItemRef(A.mirror, f"https://docs.example.com/{n:05}") for n in range(2_000)]
    assert not ch_params.fits([(i.mirror, i.source_uri) for i in items])
    client.answer = [_held(9, items[0]), _held(3, items[1])]
    assert await label_item_sets.sets_holding(ORG, items) == [3, 9]
    parts = [params["items"] for _, params, _ in client.reads]
    assert len(parts) > 1 and all(ch_params.fits(p) for p in parts)
    assert [pair for p in parts for pair in p] == sorted((i.mirror, i.source_uri) for i in items)


async def test_the_items_each_set_holds_are_read_consistently(client: _CH) -> None:
    client.answer = [_held(9, B), _held(3, A), _held(9, A)]
    assert await label_item_sets.items_held(ORG, [B, A, A]) == {
        3: frozenset({A}),
        9: frozenset({A, B}),
    }
    ((sql, params, settings),) = client.reads
    assert "SELECT DISTINCT item_set_id, mirror, source_uri" in sql
    assert params["items"] == [(A.mirror, A.source_uri), (B.mirror, B.source_uri)]
    assert settings == {"use_query_condition_cache": 0, "sequential": True}
    assert await label_item_sets.items_held(ORG, []) == {}
    assert len(client.reads) == 1


async def test_the_label_sets_carrying_an_item_answer_the_items_they_carry(
    client: _CH,
) -> None:
    """The sets that hold one of the items, then each live label set of any shadow that
    carries one of them: the label set answers the items its set holds of those asked."""
    client.queue = [
        [_held(7, A), _held(7, B), _held(8, C)],
        [
            {"namespace": "ops~derived", "label_set_id": 42, "item_set_id": 8},
            {"namespace": "eng~derived", "label_set_id": 41, "item_set_id": 7},
        ],
    ]
    assert await labels.sets_carrying(ORG, [A, B, C]) == {
        ("eng~derived", 41): frozenset({A, B}),
        ("ops~derived", 42): frozenset({C}),
    }
    _, (sql, params, settings) = client.reads
    assert "FROM loom.label_sets FINAL" in sql and "removed = 0" in sql
    assert params == {"org": ORG, "ids": [7, 8]}
    assert settings == {"use_query_condition_cache": 0, "sequential": True}
    # No set holds an item: no label set is read.
    assert await labels.sets_carrying(ORG, [ItemRef(A.mirror, "x")]) == {}
    assert len(client.reads) == 3


async def test_record_item_set_stores_a_set_and_answers_its_id(client: _CH) -> None:
    """Each call reads, with sequential consistency, whether a purge retired the set, then
    writes it: no process remembers a set as stored, since a purge in another can retire
    it. A set written again stores nothing new."""
    set_id = await labels.record_item_set(ORG, [B, A])
    assert set_id == item_set_id([A, B])
    assert await labels.record_item_set(ORG, {A, B}) == set_id
    assert [rows[0]["item_set_id"] for _, rows, _ in client.inserts] == [set_id, set_id]
    (sql, params, settings), _ = client.reads
    assert "item_set_id = {id:UInt64} AND mirror = '' AND source_uri = ''" in sql
    assert params == {"org": ORG, "id": set_id}
    assert settings == {"use_query_condition_cache": 0, "sequential": True}
    assert await labels.record_item_set(ORG, []) == 0
    assert len(client.inserts) == 2 and len(client.reads) == 2


async def test_a_retired_set_is_stored_under_its_first_generation_not_retired(
    client: _CH,
) -> None:
    """A whole purge retired the set of these items, and later its first generation: a
    write that cites them again stores them under the next id, so a label that carried a
    retired set never reads whole again."""
    client.retired = {item_set_id([A, B]), item_set_id([A, B], 1)}
    set_id = await labels.record_item_set(ORG, [A, B])
    assert set_id == item_set_id([A, B], 2)
    ((_, rows, _),) = client.inserts
    assert {r["item_set_id"] for r in rows} == {set_id} and len(rows) == 2
    assert [params["id"] for _, params, _ in client.reads] == [
        item_set_id([A, B], g) for g in range(3)
    ]


async def test_an_item_with_no_key_is_refused_before_any_write(client: _CH) -> None:
    with pytest.raises(ValueError):
        await labels.record_item_set(ORG, [A, ItemRef(A.mirror, "a\nb")])
    assert client.inserts == []


async def test_a_set_not_stored_is_refused(client: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    client.fail = True
    with pytest.raises(DerivationPendingError):
        await labels.record_item_set(ORG, [A])
    client.fail = False
    await labels.record_item_set(ORG, [A])
    assert len(client.inserts) == 1

    async def unread(org: str, set_id: int) -> bool:
        raise ConnectionError("replica down")

    monkeypatch.setattr(label_item_sets, "retired", unread)
    with pytest.raises(DerivationPendingError):
        await labels.record_item_set(ORG, [B])
    assert len(client.inserts) == 1


async def test_a_label_set_that_carries_items_is_stored_only_under_its_labels_id(
    client: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the id of its entries alone, a set that carries items would read as one that
    carries none where a row is judged by its entries: both stores refuse it before any
    write, and store it under `label_identity`."""
    entries = ("r1#0",)
    plain = set_ids.set_id(entries)
    stored = {"actor": "sa:x", "item_set_id": 7, "item_count": 1}

    async def no_write(*_: Any) -> None:
        raise AssertionError("written")

    monkeypatch.setattr(label_sets_pg.pg, "fetch", no_write)
    with pytest.raises(ValueError, match="item set 7"):
        await label_sets.insert_set(ORG, "c~derived", plain, entries, held=None, **stored)
    with pytest.raises(ValueError, match="item set 7"):
        await label_sets_pg.insert_set(ORG, "c~derived", plain, entries, **stored)
    assert client.inserts == []
    label = label_identity(entries, 7)
    await label_sets.insert_set(ORG, "c~derived", label, entries, held=None, **stored)
    ((_, (row,), _),) = client.inserts
    assert (row["label_set_id"], row["item_set_id"], row["item_count"]) == (label, 7, 1)
    # A set that carries no items keeps the id its caller gives it.
    await label_sets.insert_set(ORG, "c~derived", 5, entries, actor="sa:x", held=None)
    assert len(client.inserts) == 2


# --- the Postgres twin ----------------------------------------------------------------


async def test_an_item_postgres_cannot_store_is_refused_for_good(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an item holding a NUL is answered 503 `derivation_pending` under the
    Postgres authority: no retry can store it, so it is refused 422 and nothing is
    written."""
    written: list[tuple[Any, ...]] = []

    async def execute(sql: str, *args: Any) -> None:
        written.append(args)

    async def fetchval(sql: str, *args: Any) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_item_sets_pg.pg, "execute", execute)
    monkeypatch.setattr(label_item_sets_pg.pg, "fetchval", fetchval)
    with pytest.raises(ValidationError, match="source_uri holds a NUL") as refused:
        await labels.record_item_set(ORG, [A, ItemRef(A.mirror, "https://docs.example.com/\x00")])
    assert not isinstance(refused.value, DerivationPendingError)
    assert written == []


async def test_the_postgres_twin_binds_the_id_as_a_bigint(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(sql: str, *args: Any) -> None:
        sent.append((sql, args))

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [_held(set_ids.pg_int64(2**63 + 5), A)]

    async def fetchval(sql: str, *args: Any) -> bool:
        sent.append((sql, args))
        return True

    monkeypatch.setattr(label_item_sets_pg.pg, "execute", execute)
    monkeypatch.setattr(label_item_sets_pg.pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(label_item_sets_pg.pg, "fetchval", fetchval)
    await label_item_sets_pg.insert_set(ORG, 2**63 + 5, [B, A])
    sql, args = sent[0]
    assert "ON CONFLICT (org, item_set_id, mirror, source_uri) DO NOTHING" in sql
    mirrors, uris = [A.mirror, B.mirror], [A.source_uri, B.source_uri]
    assert args == (ORG, set_ids.pg_int64(2**63 + 5), mirrors, uris)
    assert await label_item_sets_pg.sets_holding(ORG, [A]) == [2**63 + 5]
    # An item Postgres cannot store is held by no set, and reads nothing.
    assert await label_item_sets_pg.sets_holding(ORG, [ItemRef("m", "a\x00b")]) == []
    assert len(sent) == 2
    assert await label_item_sets_pg.retired(ORG, 2**63 + 5)
    sql, args = sent[2]
    assert "item_set_id = $2 AND mirror = '' AND source_uri = ''" in sql
    assert args == (ORG, set_ids.pg_int64(2**63 + 5))


async def test_the_boot_copy_of_item_rows_keeps_each_as_clickhouse_holds_it() -> None:
    """Each row goes in one statement, its id as a bigint and its `first_at` in UTC; a key
    already stored keeps its row."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class Conn:
        async def execute(self, sql: str, *args: Any) -> str:
            sent.append((sql, args))
            return f"INSERT 0 {len(args[0])}"

    at = datetime(2026, 1, 2, 3, 4, 5)
    rows = [
        {"org": ORG, "item_set_id": 2**63 + 5, "mirror": A.mirror, "source_uri": A.source_uri},
        {"org": ORG, "item_set_id": 9, "mirror": "", "source_uri": ""},
    ]
    assert await label_item_sets_pg.copy_rows(Conn(), [{**r, "first_at": at} for r in rows]) == 2
    assert await label_item_sets_pg.copy_rows(Conn(), []) == 0
    ((sql, args),) = sent
    assert sql.rstrip().endswith("ON CONFLICT DO NOTHING")
    assert args == (
        [ORG, ORG],
        [set_ids.pg_int64(2**63 + 5), 9],
        [A.mirror, ""],
        [A.source_uri, ""],
        [at.replace(tzinfo=UTC)] * 2,
    )


async def test_the_postgres_twins_read_from_an_item_to_its_label_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both bind and answer the unsigned ids as bigints of the same bits; an item Postgres
    cannot store is held by no set, and an empty ask reads nothing."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    big = 2**63 + 5

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        if "FROM loom.label_sets" in sql:
            return [{"namespace": "eng~derived", "label_set_id": -1, "item_set_id": args[1][0]}]
        return [_held(set_ids.pg_int64(big), A), _held(set_ids.pg_int64(big), B)]

    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    assert await label_item_sets_pg.items_held(ORG, [B, A, ItemRef("m", "a\x00b")]) == {
        big: frozenset({A, B})
    }
    sql, args = sent[0]
    assert "JOIN unnest($2::text[], $3::text[])" in sql
    assert args == (ORG, [A.mirror, B.mirror], [A.source_uri, B.source_uri])
    assert await label_item_sets_pg.items_held(ORG, [ItemRef("m", "a\x00b")]) == {}
    assert await label_sets_pg.carrying(ORG, [big, 0]) == [("eng~derived", 2**64 - 1, big)]
    sql, args = sent[1]
    assert "item_set_id = ANY($2::bigint[]) AND NOT removed" in sql
    assert args == (ORG, [set_ids.pg_int64(big)])
    assert await label_sets_pg.carrying(ORG, [0]) == []
    assert len(sent) == 2


async def test_the_items_a_label_set_carries_are_read_by_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A set the shadow loader left out is read on its primary key, live only, its ids
    bound and answered as bigints of the same bits; an empty ask reads nothing."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    big = 2**63 + 5

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        row = {"namespace": "eng~derived", "label_set_id": args[2][0], "item_count": 2}
        return [{**row, "item_set_id": set_ids.pg_int64(big)}]

    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    got = await label_sets_pg.items_carried(ORG, [("eng~derived", 2**64 - 1)])
    assert got == {("eng~derived", 2**64 - 1): (big, 2)}
    ((sql, args),) = sent
    assert "JOIN unnest($2::text[], $3::bigint[])" in sql and "NOT s.removed" in sql
    assert args == (ORG, ["eng~derived"], [-1])
    assert await label_sets_pg.items_carried(ORG, []) == {}
    assert len(sent) == 1


# --- the statements on clickhouse-local ------------------------------------------------


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_statements_store_load_and_find_a_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run on clickhouse-local over the table's definition: a set written twice loads each
    item once, a set holds only its org's items, an id no row holds loads none, the sets
    that hold an item are found by it, a set holding the retired marker is retired, and the
    boot's copy reads every row of the sets it asks, by org, the marker too."""
    kept = KeptCH(tmp_path, ddl("label_item_sets"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await label_item_sets.insert_set(ORG, 7, [B, A, A])
    await label_item_sets.insert_set(ORG, 7, [A, B])
    await label_item_sets.insert_set(ORG, 8, [C])
    await label_item_sets.insert_set("globex", 9, [A])
    namespace_labels.items_memo.set(None)
    assert await namespace_labels.item_sets(ORG, [9, 8, 7]) == {7: (A, B), 8: (C,), 9: ()}
    assert await label_item_sets.sets_holding(ORG, [A, C]) == [7, 8]
    assert await label_item_sets.sets_holding(ORG, [ItemRef(A.mirror, "x")]) == []
    assert await label_item_sets.items_held(ORG, [A, C, ItemRef(A.mirror, "x")]) == {
        7: frozenset({A}),
        8: frozenset({C}),
    }
    marker = {"mirror": RETIRED_ITEM.mirror, "source_uri": RETIRED_ITEM.source_uri}
    await kept.insert(label_item_sets.TABLE, [{"org": ORG, "item_set_id": 8, **marker}])
    assert await label_item_sets.retired(ORG, 8)
    assert not await label_item_sets.retired(ORG, 7)
    assert not await label_item_sets.retired("globex", 8)
    rows = await label_item_sets.rows_of(kept, [(ORG, 8), ("globex", 9), ("globex", 7)])
    assert [(r["org"], int(r["item_set_id"]), r["mirror"], r["source_uri"]) for r in rows] == [
        (ORG, 8, "", ""),
        (ORG, 8, C.mirror, C.source_uri),
        ("globex", 9, A.mirror, A.source_uri),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_live_label_sets_carrying_a_set_are_found_in_any_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run on clickhouse-local over the table's definition: a label set of any shadow of
    the org that carries an asked set is found, a removed one, another org's and one with
    no item set are not."""
    kept = KeptCH(tmp_path, ddl("label_sets"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    big = 2**63 + 5

    async def put(org: str, ns: str, label: int, items: int, *, removed: int = 0) -> None:
        row = {"org": org, "namespace": ns, "label_set_id": label, "item_set_id": items}
        await kept.insert(label_sets.SETS, [row | {"removed": removed}])

    await put(ORG, "eng~derived", 41, 7)
    await put(ORG, "ops~derived", 42, big)
    await put(ORG, "ops~derived", 43, 7, removed=1)
    await put(ORG, "ops~derived", 44, 0)
    await put("globex", "eng~derived", 45, 7)
    assert sorted(await label_sets.carrying(ORG, [big, 7, 0])) == [
        ("eng~derived", 41, 7),
        ("ops~derived", 42, big),
    ]
    assert await label_sets.carrying(ORG, [9]) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_live_label_sets_of_ids_are_read_with_their_item_sets_in_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run on clickhouse-local over the table's definition, the ids sent in parts that each
    fit a field as wide as `[10,11]` (`namespace_labels.live_sets_by_id`): each live set of
    an asked id in the shadow is read with its entries, its item set and its item count,
    an id past the signed range included; a set removed, or removed by a later version, a
    set of another shadow or org and an id no set holds are not."""
    kept = KeptCH(tmp_path, ddl("label_sets"))
    sent: list[list[int]] = []
    query_all = kept.query_all

    async def counted(sql: str, params: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
        sent.append(list(params["ids"]))
        return await query_all(sql, params, **kw)

    chunks = ch_params.chunks
    monkeypatch.setattr(kept, "query_all", counted)
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(
        ch_params,
        "chunks",
        lambda ids: chunks(ids, limit=ch_params.rendered_width([10, 11])),
    )
    big, shadow = 2**63 + 5, "c~derived"

    async def put(label: int, *, ns: str = shadow, org: str = ORG, **row: Any) -> None:
        entries = {"input_namespaces": [f"r{label % 100}#0"]}
        await kept.insert(
            label_sets.SETS,
            [{"org": org, "namespace": ns, "label_set_id": label, **entries, **row}],
        )

    await put(7, item_set_id=big, item_count=3)
    await put(big)
    await put(8, removed=1)
    await put(9, version=1)
    await put(9, removed=1, version=2)
    await put(10, ns="d~derived")
    await put(11, org="globex")
    found = await namespace_labels.live_sets_by_id(ORG, shadow, [big, 12, 11, 10, 9, 8, 7, 0])
    assert found == (ShadowSet(7, ("r7#0",), big, 3), ShadowSet(big, (f"r{big % 100}#0",)))
    assert sent == [[7, 8], [9, 10], [11, 12], [big]]


async def test_the_live_label_sets_of_ids_are_read_from_postgres_as_bigints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the ids go in one statement as the bigints of the same
    64 bits, the live sets alone, and a set's id and item set id come back unsigned."""
    big = 2**63 + 5
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [
            {
                "label_set_id": set_ids.pg_int64(big),
                "input_namespaces": ["r1#0"],
                "item_set_id": set_ids.pg_int64(big + 1),
                "item_count": 2,
            }
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    found = await namespace_labels.live_sets_by_id(ORG, "c~derived", [big, 7, 0])
    assert found == (ShadowSet(big, ("r1#0",), big + 1, 2),)
    [(sql, args)] = sent
    assert "label_set_id = ANY($3::bigint[]) AND NOT removed" in sql
    assert args == (ORG, "c~derived", [7, set_ids.pg_int64(big)])
