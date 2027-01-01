"""The derived-row reads of a person erasure page by their sort key until a page comes
back short: every edge naming the person's items and every version of a derived row is
read, however many there are, each page starting past the last row of the one before.
The stored versions and revisions of many rows are read in one statement a page, and a
row its caller has decided is read no further. The census counts what a page of keys
left in one statement, each key bound to the version that ended its judged head.

A defect these fail on: a read capped at one page (the rows past it never judged or
scrubbed), a page that restarts from the first row (a loop or a duplicate), a cursor
taken from a column out of the sort order (a row skipped), a statement per row, a
decided row read to its end, a census statement per key or one that loses the pairing
of a key and its bound, a read of the documents built from the items, of their links into
a mirror, of the memory edges into the items or of the labelled rows whose cursor the
primary index cannot prune, a documents read or a memory edges read after a slice's first
that runs on past its limit, or a slice's first memory edges read on one thread."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from server.erasure.store import derived_rows
from server.knowledge.domain.document_links import REVERSE_IN_ORDER, target_key
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import ddl

ORG = "acme"
OTHER = ("meetings", "meeting://acme/b")


class PagedCH:
    """Serves a keyset read from `rows`: those whose sort key is past its cursor, in
    order, `lim` at most; records each statement and the cursor it was asked from, bound
    as one tuple (`after`) or column by column (`a0`, `a1`, ...)."""

    def __init__(self, rows: Sequence[dict[str, Any]], sort: Callable[[dict[str, Any]], Any]):
        self.rows = sorted(rows, key=sort)
        self.sort = sort
        self.afters: list[Any] = []
        self.sqls: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        columns = [params[f"a{i}"] for i in range(len(params)) if f"a{i}" in params]
        after = params["after"] if "after" in params else tuple(columns)
        self.afters.append(after)
        self.sqls.append(sql)
        past = [r for r in self.rows if self.sort(r) > after and self._wanted(r, params)]
        return past[: params["lim"]]

    @staticmethod
    def _wanted(row: dict[str, Any], params: dict[str, Any]) -> bool:
        if "memory_key" in row:
            return _memory_key(row) in set(map(tuple, params.get("keys") or [_memory_key(row)]))
        if "keys" in params:
            return (row["target_namespace"], row["target_key"]) in set(map(tuple, params["keys"]))
        if "below" in params:
            bound = dict(zip(params["uris"], params["below"], strict=True))
            return int(row["revision"]) < bound.get(row["source_uri"], 0)
        if "uris" in params:
            return row["to_key"] in params["uris"]
        return True


_KEY_COLUMNS = ("namespace", "agent", "user_id", "session_id", "memory_key")


def _memory_key(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(row[c] for c in _KEY_COLUMNS)


async def test_every_document_built_from_an_item_is_read_past_the_first_page() -> None:
    item = ("meetings", "zoom://acme/meetings/planning")
    tk = target_key(ORG, *item)
    rows = [
        {
            "target_namespace": item[0],
            "target_key": tk,
            "namespace": "wiki",
            "source_uri": f"wiki://acme/notes/{i:02d}",
        }
        for i in range(5)
    ]
    ch = PagedCH(
        rows, lambda r: (r["target_namespace"], r["target_key"], r["namespace"], r["source_uri"])
    )
    found = await derived_rows.documents_from(ORG, [item], limit=2, ch=ch)  # type: ignore[arg-type]
    assert [d.source_uri for d in found] == [r["source_uri"] for r in rows]
    assert ch.afters == [
        ("", 0, "", ""),
        (item[0], tk, "wiki", "wiki://acme/notes/01"),
        (item[0], tk, "wiki", "wiki://acme/notes/03"),
    ]


async def test_a_documents_read_starts_past_its_cursor_in_key_order_on_one_thread() -> None:
    """Fails when a read of the documents built from the items compares its cursor as a
    tuple, which the primary index does not prune, so each read reads every edge of its
    items before the cursor, or runs without `REVERSE_IN_ORDER`, so it reads every edge
    past it: either way the reads of E edges, 5,000 a read, read on the order of
    E² / 10,000 rows together. Its rows come in the reverse table's key order (its kind
    fixed) across every key it binds, so a read of several items takes the settings as a
    read of one does."""
    ch = RecordingCH(strict=False)
    for items in ([("meetings", "meeting://acme/a")], [("meetings", "meeting://acme/a"), OTHER]):
        await derived_rows.documents_from(ORG, items, ch=ch)  # type: ignore[arg-type]
    assert [len(s.params["keys"]) for s in ch.calls] == [1, 2]
    for s in ch.calls:
        sql = " ".join(s.sql.split())
        assert sql.endswith(
            "ORDER BY target_namespace, target_key, namespace, source_uri LIMIT {lim:UInt32}"
            + REVERSE_IN_ORDER
        )
        assert (
            "(target_namespace > {a0:String} OR (target_namespace = {a0:String}"
            " AND (target_key > {a1:UInt64} OR (target_key = {a1:UInt64}"
            " AND (namespace > {a2:String} OR (namespace = {a2:String}"
            " AND source_uri > {a3:String}))))))"
        ) in sql
        assert not re.search(r"\(target_namespace, target_key, namespace, source_uri\)\s*>", sql)
        assert [s.params[f"a{i}"] for i in range(4)] == ["", 0, "", ""]


async def test_every_other_paged_read_starts_past_its_cursor_column_by_column() -> None:
    """Fails when the links, memory edges or labelled rows read compares its cursor as a
    tuple, which the primary index does not prune, so each read reads every row of its
    range before the cursor. The memory edges read orders by `loom.operator_edges`' sort
    key past the org, and a slice's first read, whose cursor bounds nothing, keeps its
    threads; the links read (an order past its table's sort key) and the labelled read
    (two tables' rows merged under DISTINCT) sort what they read and keep their threads."""
    ch = RecordingCH(strict=False)
    await derived_rows.links_into(ORG, [("wiki", "wiki://acme/notes")], ["mirror"], ch=ch)  # type: ignore[arg-type]
    await derived_rows.memory_edges(ORG, ["meeting://acme/planning"], ch=ch)  # type: ignore[arg-type]
    await derived_rows.labelled_keys(ORG, [("wiki~derived", 41)], ch=ch)  # type: ignore[arg-type]
    links, edges, labelled = (" ".join(s.sql.split()) for s in ch.calls)
    assert (
        "(namespace > {a0:String} OR (namespace = {a0:String} AND (source_uri > {a1:String}"
        " OR (source_uri = {a1:String} AND (target_namespace > {a2:String}"
        " OR (target_namespace = {a2:String} AND target_uri > {a3:String}))))))"
    ) in links
    assert (
        "(namespace > {a0:String} OR (namespace = {a0:String} AND (from_key > {a1:String}"
        " OR (from_key = {a1:String} AND to_key > {a2:String}))))"
    ) in edges
    assert labelled.count("(memory_key = {a4:String} AND label_set_id > {a5:UInt64})") == 2
    for sql in (links, edges, labelled):
        assert not re.search(r"\)\s*>\s*\{after:", sql)
    assert edges.endswith("ORDER BY namespace, from_key, to_key LIMIT {lim:UInt32}")
    assert all("SETTINGS" not in sql for sql in (links, edges, labelled))
    starts = [[s.params.get(f"a{i}") for i in range(6)] for s in ch.calls]
    assert starts == [
        ["", "", "", "", None, None],
        ["", "", "", None, None, None],
        ["", "", "", "", "", 0],
    ]


async def test_a_memory_edges_read_runs_on_one_thread_once_its_cursor_bounds_it() -> None:
    """Fails when a slice's first memory edges read, whose cursor bounds nothing, runs on
    one thread: a read finding fewer edges than its limit then reads every granule of the
    org that the `to_key` index keeps on one thread, two to five times as long as on its
    threads in an org of tens of millions of edges. Fails too when a later read keeps its
    threads, which read every granule past its cursor whatever its limit: from the second
    read on, it runs on one thread in blocks smaller than a granule of
    `loom.operator_edges`."""
    a, b = (f"meeting://acme/{c * 40_000}" for c in "ab")  # too long to share a slice
    rows = [{"namespace": "wiki", "from_key": f"notes/{i}", "to_key": a} for i in range(3)]
    rows.append({"namespace": "wiki", "from_key": "notes/9", "to_key": b})
    ch = PagedCH(rows, lambda r: (r["namespace"], r["from_key"], r["to_key"]))
    edges = await derived_rows.memory_edges(ORG, [a, b], limit=2, ch=ch)  # type: ignore[arg-type]
    assert [e.memory_key for e in edges] == ["notes/0", "notes/1", "notes/2", "notes/9"]
    # Slice a in two reads, the second on from its first page; then slice b in one.
    assert ch.afters == [("", "", ""), ("wiki", "notes/1", a), ("", "", "")]
    assert ["SETTINGS" in sql for sql in ch.sqls] == [False, True, False]
    first, later = derived_rows._MEMORY_EDGES, derived_rows._MEMORY_EDGES_IN_ORDER
    assert ch.sqls == [first, later, first]
    assert " ".join(later.split()) == " ".join(first.split()) + derived_rows._EDGES_IN_ORDER


def test_the_in_order_settings_run_a_read_on_one_thread() -> None:
    """Fails when the settings of the documents read or of the later memory edges reads
    lose `max_threads = 1`: on its threads, a FINAL read in key order reads ahead through
    every granule past its cursor that its key range or skip index keeps, whatever its
    LIMIT."""
    for settings in (REVERSE_IN_ORDER, derived_rows._EDGES_IN_ORDER):
        assert dict(re.findall(r"(\w+) = (\w+)", settings)).get("max_threads") == "1", settings


def test_the_memory_edges_read_merges_in_blocks_smaller_than_a_granule_of_its_table() -> None:
    """Fails when the read's block reaches a granule of `loom.operator_edges`: in blocks of
    a whole granule, a read whose `to_key` filter keeps few rows of each granule reads on
    through several more granules of each part past its limit."""
    block = re.search(r"max_block_size = (\d+)", derived_rows._EDGES_IN_ORDER)
    granule = re.findall(r"index_granularity = (\d+)", ddl("operator_edges"))
    assert block is not None and len(granule) == 1
    assert int(block[1]) < int(granule[0])


async def test_every_memory_edge_into_an_item_is_read_past_the_first_page() -> None:
    uri = "zoom://acme/meetings/planning"
    rows = [{"namespace": "wiki", "from_key": f"notes/{i}", "to_key": uri} for i in range(4)]
    ch = PagedCH(rows, lambda r: (r["namespace"], r["from_key"], r["to_key"]))
    edges = await derived_rows.memory_edges(ORG, [uri], limit=2, ch=ch)  # type: ignore[arg-type]
    assert [e.memory_key for e in edges] == [f"notes/{i}" for i in range(4)]
    # Four rows in pages of two: the third read comes back empty and ends it.
    assert ch.afters[1:] == [("wiki", "notes/1", uri), ("wiki", "notes/3", uri)]


async def test_every_version_of_a_memory_is_read_oldest_first_a_page_at_a_time() -> None:
    key = ("wiki", "bot", "-", "-", "notes/ship")
    rows = [
        {
            **dict(zip(_KEY_COLUMNS, key, strict=True)),
            "memory_id": "id-a",
            "version": v,
            "value": f"text {v}",
            "redacted": v == 200,
            "tombstoned": v == 300,
        }
        for v in (100, 200, 300)
    ]
    ch = PagedCH(rows, lambda r: (r["version"], r["memory_id"]))
    pages = [p async for p in derived_rows.memory_versions(ORG, key, limit=2, ch=ch)]  # type: ignore[arg-type]
    assert [[v.version for v in p] for p in pages] == [[100, 200], [300]]
    assert pages[0][1].redacted
    assert ch.afters == [(0, ""), (200, "id-a")]
    # What superseded a judged head: the oldest version above it.
    above = await derived_rows.version_above(ORG, key, 200, ch=ch)  # type: ignore[arg-type]
    assert above is not None and (above.version, above.tombstoned) == (300, True)
    assert ch.afters[-1] == (201, "")
    assert await derived_rows.version_above(ORG, key, 300, ch=ch) is None  # type: ignore[arg-type]


def _memo_rows(key: tuple[str, ...], versions: Sequence[int]) -> list[dict[str, Any]]:
    return [
        {
            **dict(zip(_KEY_COLUMNS, key, strict=True)),
            "memory_id": f"id-{key[4]}",
            "version": v,
            "value": f"text {v}",
            "redacted": False,
            "tombstoned": False,
        }
        for v in versions
    ]


async def test_the_versions_of_many_memories_are_read_together_until_each_is_decided() -> None:
    a, b = ("wiki", "bot", "-", "-", "notes/a"), ("wiki", "bot", "-", "-", "notes/b")
    ch = PagedCH(
        _memo_rows(a, (100, 200, 300, 400)) + _memo_rows(b, (100, 200, 300)),
        lambda r: (*_memory_key(r), r["version"], r["memory_id"]),
    )
    keys = {a, b}
    read: list[tuple[str, int]] = []
    async for page in derived_rows.stored_versions(ORG, keys, limit=2, ch=ch):  # type: ignore[arg-type]
        read += [(k[4], v.version) for k, v in page]
        keys.discard(a)  # its first page decides it
    assert read == [
        ("notes/a", 100),
        ("notes/a", 200),
        ("notes/b", 100),
        ("notes/b", 200),
        ("notes/b", 300),
    ]
    # One statement a page for both keys; once `a` is decided, only `b` is bound.
    assert ch.afters == [
        ("", "", "", "", "", 0, ""),
        (*a, 200, "id-notes/a"),
        (*b, 200, "id-notes/b"),
    ]


async def test_the_revisions_of_many_documents_are_read_together_below_each_bound() -> None:
    rows = [
        {"source_uri": u, "revision": r, "title": "Notes", "content": f"{u} {r}"}
        for u in ("wiki://acme/a", "wiki://acme/b")
        for r in range(1, 5)
    ]
    ch = PagedCH(rows, lambda r: (r["source_uri"], r["revision"]))
    below = {"wiki://acme/a": 4, "wiki://acme/b": 3}
    read: list[tuple[str, int]] = []
    async for page in derived_rows.revisions_below(ORG, "wiki", below, limit=2, ch=ch):  # type: ignore[arg-type]
        read += [(u, v.revision) for u, v in page]
        if ("wiki://acme/b", 1) in read:
            below.pop("wiki://acme/b", None)  # one quoting revision decides it
    assert read == [
        ("wiki://acme/a", 1),
        ("wiki://acme/a", 2),
        ("wiki://acme/a", 3),
        ("wiki://acme/b", 1),
    ]
    assert ch.afters == [("", 0), ("wiki://acme/a", 2), ("wiki://acme/b", 1)]


class CountingCH:
    """Answers each statement the number of keys it bound, and records it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        return [{"n": len(params["keys"])}]


async def test_the_census_counts_a_page_of_keys_in_one_statement() -> None:
    keys = [("wiki", "bot", "-", "-", f"notes/{i}") for i in range(3)]
    ch = CountingCH()
    ends = [(keys[2], 300), (keys[0], 200), (keys[1], 100), (keys[0], 200)]
    assert await derived_rows.erased_left(ORG, ends, ch=ch) == 3  # type: ignore[arg-type]
    named = [(keys[0], "id-0", 100), (keys[1], "id-1", 200)]
    assert await derived_rows.versions_left(ORG, named, ch=ch) == 2  # type: ignore[arg-type]
    (whole, erased), (scrub, scrubbed) = ch.calls
    # Each key bound to the version that ended its judged head, in the same order.
    assert erased["keys"] == keys and erased["ends"] == [200, 100, 300]
    assert "(namespace, agent, user_id, session_id, memory_key)" in whole
    assert "version <= bound" in whole
    assert scrubbed["keys"] == [(*keys[0], "id-0", 100), (*keys[1], "id-1", 200)]
    assert "toString(memory_id), version)" in scrub
    assert await derived_rows.erased_left(ORG, [], ch=ch) == 0  # type: ignore[arg-type]
    assert len(ch.calls) == 2
