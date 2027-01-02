"""The content cutover's key-paged reads of main's tables
(docs/architecture/content-shards.md#the-cutover-copy): each FINAL page reads under the
settings that keep its cost to its own rows. On clickhouse-local over the real tables, with
merges stopped so a namespace's rows stay in parts whose key ranges interleave, each of more
than a block and many granules, step 0's pages and the copy's pages read each key once, its
newest row, in key order, as they do without those settings, whose plan splits the parts
into layers; step 0's rows carry the text's size and no text."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.knowledge.app import content_cutover
from server.knowledge.domain.document_heads import TEXT_FIELDS, slim_head
from server.knowledge.domain.sealed_documents import CONTENT_BYTES
from server.knowledge.store import content_cutover as store
from server.knowledge.store import pg_documents
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run, summarized

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "n"
ENTRY = SimpleNamespace(org=ORG, namespace=NS)
# Namespaces beside NS in key order, and another org's NS.
AROUND = ((ORG, "m"), (ORG, "o"), ("p", NS))
# NS's rows go in PARTS inserts, number `n`'s in insert `n % PARTS`, so the parts' key
# ranges interleave. Each part holds more rows than a block of `store.PAGED_FINAL` and many
# granules, so without the settings FINAL splits the parts into layers; parts of a granule
# each it splits into none, and the pages would read one plan either way (`_layered`).
PARTS = 3


def _insert(table: str, columns: str, rows: Sequence[str]) -> str:
    """One insert, so one part while merges are stopped."""
    return f"INSERT INTO loom.{table} ({columns}) VALUES " + ", ".join(rows)


def _numbered(table: str, columns: str, values: str, count: int, part: int | None) -> str:
    """One insert, so one part while merges are stopped, of a row of `values` for each
    `number` below `count`, or for those in `part` alone (`PARTS`)."""
    where = "" if part is None else f" WHERE number % {PARTS} = {part}"
    return f"INSERT INTO loom.{table} ({columns}) SELECT {values} FROM numbers({count}){where}"


def _documents(rows: Sequence[tuple[str, str, str, int, bool]]) -> str:
    """Rows of loom.documents: (org, namespace, address, version, deleted)."""
    values = [
        f"('{o}', '{n}', '{u}', 'x', {v}, {'now()' if gone else 'NULL'})"
        for o, n, u, v, gone in rows
    ]
    columns = "org, namespace, source_uri, content, version, superseded_at"
    return _insert("documents", columns, values)


ADDRESSES = [f"d{i:05d}" for i in range(4501)]


def _numbered_documents(o: str, n: str, part: int | None = None) -> str:
    """A document at each address of `ADDRESSES` in `o`'s namespace `n`, d00007 deleted,
    those in `part` alone when given (`_numbered`)."""
    values = (
        f"'{o}', '{n}', concat('d', leftPad(toString(number), 5, '0')), 'x', 1, "
        "if(number = 7, now(), NULL)"
    )
    columns = "org, namespace, source_uri, content, version, superseded_at"
    return _numbered("documents", columns, values, len(ADDRESSES), part)


# The documents of NS in three parts whose addresses interleave, beside the same addresses
# in the namespaces around it; then a part with a newer live version of d00001, a newer
# deleted version of d00005, and a live version of d00007 over its deleted one.
DOCUMENTS = (
    "USE loom",
    ddl("documents"),
    "SYSTEM STOP MERGES loom.documents",
    *(_numbered_documents(ORG, NS, k) for k in range(PARTS)),
    *(_numbered_documents(o, n) for o, n in AROUND),
    _documents(
        [(ORG, NS, "d00001", 2, False), (ORG, NS, "d00005", 2, True), (ORG, NS, "d00007", 2, False)]
    ),
)
LIVE = [u for u in ADDRESSES if u != "d00005"]
# d00999 ends step 0's first page of 999.
HEADED = {"d00002", "d00999"}


def _turns(rows: Sequence[tuple[str, str, str, int, int, str]]) -> str:
    """Rows of loom.discussion_turns: (org, namespace, address, revision, version, topic)."""
    values = [f"('{o}', '{n}', '{u}', {r}, {v}, '{t}')" for o, n, u, r, v, t in rows]
    return _insert(
        "discussion_turns", "org, namespace, source_uri, revision, version, topic", values
    )


TURN_ADDRESSES = [f"t{i:05d}" for i in range(4500)]


def _numbered_turns(o: str, n: str, part: int | None = None) -> str:
    """A turn at revision 1 at each address of `TURN_ADDRESSES` in `o`'s namespace `n`,
    those in `part` alone when given (`_numbered`)."""
    values = f"'{o}', '{n}', concat('t', leftPad(toString(number), 5, '0')), 1, 1, 'first'"
    columns = "org, namespace, source_uri, revision, version, topic"
    return _numbered("discussion_turns", columns, values, len(TURN_ADDRESSES), part)


# The turns of NS in three parts whose addresses interleave, beside the same keys around
# it; then a part with a newer version of t00001's and a second revision of t00004.
TURNS = (
    "USE loom",
    ddl("discussion_turns"),
    "SYSTEM STOP MERGES loom.discussion_turns",
    *(_numbered_turns(ORG, NS, k) for k in range(PARTS)),
    *(_numbered_turns(o, n) for o, n in AROUND),
    _turns([(ORG, NS, "t00001", 1, 2, "newer"), (ORG, NS, "t00004", 2, 1, "second")]),
)


def _rows(o: str, n: str, keys: Sequence[tuple[str, int, int]], s1: str) -> str:
    """Rows of loom.dataset_rows: (dataset_id, snapshot_id, row_id) each, holding `s1`."""
    values = [f"('{o}', '{n}', '{d}', {s}, {r}, '{s1}')" for d, s, r in keys]
    columns = "org, namespace, dataset_id, snapshot_id, row_id, s1"
    return _insert("dataset_rows", columns, values)


# A dataset's four rows of NS in two parts, rows 2 and 3 twice under one key (a plain
# MergeTree keeps both), beside the same rows around it.
DATASET_KEYS = [("ds", 1, r) for r in (1, 2, 3, 4)]
DATASET_ROWS = (
    "USE loom",
    ddl("dataset_rows"),
    "SYSTEM STOP MERGES loom.dataset_rows",
    _rows(ORG, NS, DATASET_KEYS, "first"),
    _rows(ORG, NS, DATASET_KEYS[1:3], "again"),
    *(_rows(o, n, DATASET_KEYS, "around") for o, n in AROUND),
)


def _parts(setup: Sequence[str], table: str) -> int:
    """The parts that hold NS's rows of `table`."""
    sql = (
        f"SELECT uniqExact(_part) AS n FROM loom.{table} WHERE org = '{ORG}' AND namespace = '{NS}'"
    )
    return int(run(list(setup), sql)[0]["n"])


def _layered(setup: Sequence[str], sql: str, params: dict[str, Any]) -> bool:
    """Whether ClickHouse's plan of the FINAL read `sql` splits the parts into layers, each
    filtered to its key range (`FilterSortedStreamByRange`): what the page settings turn
    off."""
    plan = run(list(setup), f"EXPLAIN PIPELINE {sql}", params)
    return any("FilterSortedStreamByRange" in r["explain"] for r in plan)


class _Sent:
    """A ClickHouse client that keeps each statement and answers no row."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sql.append(sql)
        return []


def test_step_0s_page_reads_under_the_page_settings() -> None:
    for setting in (
        "split_intersecting_parts_ranges_into_layers_final = 0",
        "use_skip_indexes = 0",
        "max_block_size = 1024",
    ):
        assert setting in store.PAGED_FINAL
    assert store._LIVE_ADDRESSES.endswith(store.PAGED_FINAL)


async def test_a_page_of_a_replacing_table_reads_under_the_page_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A FINAL page, the first or one past a key, takes the settings; a page of a plain
    MergeTree, which reads in key order without FINAL, is sent as it was."""
    sent = _Sent()
    monkeypatch.setattr(store.ch, "get_client", lambda: sent)
    replacing = store.CellTable("document_parses", True, (("namespace", "String"),))
    plain = store.CellTable("dataset_rows", False, (("namespace", "String"),))
    await store.rows_page(ORG, NS, replacing, None, 10)
    await store.rows_page(ORG, NS, replacing, {"namespace": NS}, 10)
    await store.rows_page(ORG, NS, plain, None, 10)
    first, past, merge_tree = sent.sql
    assert first.endswith(f"WITH TIES{store.PAGED_FINAL}")
    assert past.endswith(f"WITH TIES{store.PAGED_FINAL}")
    assert merge_tree.endswith("WITH TIES")


def _headed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Postgres holds a head of each address of `HEADED`."""

    async def fetch(_sql: str, org: str, namespace: str, uris: list[str]) -> list[dict[str, str]]:
        assert (org, namespace) == (ORG, NS)
        return [{"source_uri": u} for u in uris if u in HEADED]

    monkeypatch.setattr(pg, "fetch", fetch)


async def _step_0_pages(namespace: str, limit: int) -> list[tuple[list[str], str]]:
    """Each page `headless_page` reads of `namespace` until it names no next address."""
    pages, after = [], ""
    while True:
        page = await store.headless_page(ORG, namespace, after, limit)
        pages.append(page)
        after = page[1]
        if not after:
            return pages


@needs_clickhouse
async def test_without_the_page_settings_final_splits_the_parts_into_layers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over `DOCUMENTS` and `TURNS` the plans of step 0's page and the copy's page differ
    with the page settings and without them, so the tests that compare their pages
    compare two plans."""
    local = LocalCH(*TURNS)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    turns = (await store.cell_tables(["discussion_turns"]))["discussion_turns"]
    sent = _Sent()
    monkeypatch.setattr(store.ch, "get_client", lambda: sent)
    await store.rows_page(ORG, NS, turns, None, 999)
    [copy] = sent.sql
    reads = (
        (DOCUMENTS, store._LIVE_ADDRESSES, {"org": ORG, "ns": NS, "after": "", "limit": 999}),
        (TURNS, copy, {"org": ORG, "ns": NS, "limit": 999}),
    )
    for setup, sql, params in reads:
        assert _layered(setup, sql.removesuffix(store.PAGED_FINAL), params)
        assert not _layered(setup, sql, params)


@needs_clickhouse
@pytest.mark.parametrize(
    ("limit", "lasts"),
    [
        (999, ["d00999", "d01998", "d02997", "d03996", ""]),
        # A namespace smaller than a page.
        (10_000, [""]),
        # A namespace of whole pages: the last full page names its last address.
        (2250, ["d02250", "d04500", ""]),
    ],
)
async def test_step_0_pages_a_namespace_over_interleaved_parts_as_one_read_would(
    monkeypatch: pytest.MonkeyPatch, limit: int, lasts: list[str]
) -> None:
    """Each live address once, a key's newest version deciding, in address order, less
    those with a head; each page the addresses the statement reads without the page
    settings."""
    local = LocalCH(*DOCUMENTS)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    _headed(monkeypatch)
    assert _parts(DOCUMENTS, "documents") == 4
    pages = await _step_0_pages(NS, limit)
    assert [after for _, after in pages] == lasts
    assert [u for uris, _ in pages for u in uris] == [u for u in LIVE if u not in HEADED]
    unsettled = store._LIVE_ADDRESSES.removesuffix(store.PAGED_FINAL)
    after = ""
    for uris, last in pages:
        params = {"org": ORG, "ns": NS, "after": after, "limit": limit}
        read = [r["source_uri"] for r in await local.query_all(unsettled, params)]
        assert [u for u in read if u not in HEADED] == uris
        after = last


@needs_clickhouse
async def test_step_0_reads_no_address_of_an_empty_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = LocalCH(*DOCUMENTS)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    _headed(monkeypatch)
    assert await store.headless_page(ORG, "empty", "") == ([], "")


async def _copied(
    monkeypatch: pytest.MonkeyPatch, setup: Sequence[str], name: str, limit: int
) -> list[list[dict[str, Any]]]:
    """The copy's pages of NS's rows of the table `name` (`content_cutover._pages`)."""
    local = LocalCH(*setup)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    table = (await store.cell_tables([name]))[name]
    return [list(p) async for p in content_cutover._pages(ENTRY, table, limit)]


@needs_clickhouse
@pytest.mark.parametrize("limit", [999, 4096])
async def test_the_copy_pages_a_replacing_table_over_interleaved_parts_as_one_read_would(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Each key once with its newest row, in key order, the same pages as without the page
    settings."""
    assert _parts(TURNS, "discussion_turns") == 4
    pages = await _copied(monkeypatch, TURNS, "discussion_turns", limit)
    rows = [r for page in pages for r in page]
    keys = [(r["source_uri"], r["revision"]) for r in rows]
    assert keys == sorted([(u, 1) for u in TURN_ADDRESSES] + [("t00004", 2)])
    topics = {(r["source_uri"], r["revision"]): r["topic"] for r in rows}
    assert topics[("t00001", 1)] == "newer" and topics[("t00004", 2)] == "second"
    assert {r["namespace"] for r in rows} == {NS}
    monkeypatch.setattr(store, "PAGED_FINAL", "")
    assert await _copied(monkeypatch, TURNS, "discussion_turns", limit) == pages


@needs_clickhouse
async def test_the_copy_keeps_every_row_that_ties_a_pages_last_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of a plain MergeTree ends after every row that ties its last key, so the
    next page, which starts past that key, skips none."""
    assert _parts(DATASET_ROWS, "dataset_rows") == 2
    pages = await _copied(monkeypatch, DATASET_ROWS, "dataset_rows", 2)
    assert [sorted((r["row_id"], r["s1"]) for r in page) for page in pages] == [
        [(1, "first"), (2, "again"), (2, "first")],
        [(3, "again"), (3, "first")],
        [(4, "first")],
    ]


@needs_clickhouse
async def test_step_0s_rows_carry_the_texts_size_and_not_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first head keeps the text's UTF-8 bytes and no text column, and step 0 reads the
    size from the size stream and reads no text column."""
    setup = (
        "USE loom",
        ddl("documents"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, description, version) "
        f"VALUES ('{ORG}', '{NS}', 'big', repeat('é', 100000), repeat('d', 100000), 1), "
        f"('{ORG}', '{NS}', 'small', 'plain', '', 1)",
    )
    local = LocalCH(*setup)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    rows = {r["source_uri"]: r for r in await store.headless_rows(ORG, NS, ["big", "small"])}
    assert {u: r[CONTENT_BYTES] for u, r in rows.items()} == {"big": 200_000, "small": 5}
    assert not any(set(r) & set(TEXT_FIELDS) for r in rows.values())
    head = slim_head(pg_documents.encode_row(rows["big"]))
    assert head[CONTENT_BYTES] == 200_000
    params = {"org": ORG, "ns": NS, "uris": ["big"]}
    _, read = summarized(list(setup), store._DOCUMENT_ROWS, params)
    assert read["read_bytes"] < 20_000, read
