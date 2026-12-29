"""A relink sweep's pages on clickhouse-local against the production tables: a first sweep's
page of key links (`store.unlinked_page`) or of row ids (`store.link_page`) reads about one
page of its table, not the rest of the namespace. A later sweep's page of key links reads
its key-link table once, in the granules the index on `seen_at` keeps, and finds the rows of
those key links that lack a link with the key links bound. A full page of long names binds
its key links, or its rows' sort keys, in parameters that each fit one form field
(`FieldBoundCH`)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.memory.app.graph_relink import PAGE
from server.memory.store import graph_relink as store
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, ddl, rows_read, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

GRANULE = 64
# Pair key links seen before the window, in the window's month, one a row.
OLD = 5000
SINCE = datetime(2031, 5, 10)
_ID = "reinterpretAsUUID(MD5(toString(number)))"
_SEED = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_id, memory_type, value, version, created_at, updated_at)"
    " SELECT 'acme', 'team', 'bot', 'u', '-', concat('k', toString(number)),"
    f" {_ID}, 'fact', 'v', 1, '2031-04-02 00:00:00', '2031-04-02 00:00:00'"
    f" FROM numbers({OLD})",
    "INSERT INTO loom.entity_edge_memories (org, namespace, entity_a, entity_b, memory_key,"
    " seen_at) SELECT 'acme', 'team', concat('a', toString(number)), 'b',"
    f" concat('k', toString(number)), '2031-05-02 00:00:00' FROM numbers({OLD})",
    "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id, content_sha256,"
    " entity_a, entity_b, agent, session_id, memory_key)"
    f" SELECT 'acme', 'team', {_ID}, 'u', '', concat('a', toString(number)), 'b', 'bot', '-',"
    f" concat('k', toString(number)) FROM numbers({OLD})",
    # Seen since: two key links written again, linked, and one no link of its row names.
    "INSERT INTO loom.entity_edge_memories (org, namespace, entity_a, entity_b, memory_key,"
    " seen_at) VALUES ('acme', 'team', 'a1000', 'b', 'k1000', '2031-05-20 00:00:00'),"
    " ('acme', 'team', 'a4000', 'b', 'k4000', '2031-05-20 00:00:00'),"
    " ('acme', 'team', 'a7', 'c', 'k7', '2031-05-20 00:00:00')",
)
_TABLES = ("memory", "entity_edge_memories", "entity_edge_rows")


class Measured:
    """A client over the database kept under `path` that keeps each statement and the
    rows it read, in one-granule blocks."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read: list[tuple[str, int]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows, read = rows_read(sql, params, path=self.path, settings={"max_block_size": GRANULE})
        self.read.append((sql, read))
        return rows


@pytest.fixture(scope="module")
def kept(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("relink-key-page")
    setup = [
        ddl(table).replace("index_granularity = 8192", f"index_granularity = {GRANULE}")
        for table in _TABLES
    ]
    setup += [*_SEED, *(f"OPTIMIZE TABLE loom.{table} FINAL" for table in _TABLES)]
    run(setup, "SELECT 1", path=path)
    return path


async def test_a_later_page_reads_the_key_links_seen_since_once_and_finds_the_unlinked_row(
    kept: Path,
) -> None:
    # Fails when the page reads its key-link table more than once, as a CTE each step
    # inlines does, or when the read of the key links seen since passes over no
    # granule: every one of the namespace's 5,001 links would be read.
    ch = Measured(kept)

    page = await store.unlinked_page(
        ch, store.PAIRS, org="acme", namespace="team", after=(), limit=1000, since=SINCE
    )

    assert not page.more
    assert [(c.memory_id, c.fact) for c in page.candidates] == [(_id_of(7), ("a7", "c"))]
    links = [read for sql, read in ch.read if "loom.entity_edge_memories" in sql]
    assert len(ch.read) == 2 and len(links) == 1
    # The three granules that hold a link seen since, of about GRANULE rows each.
    assert links[0] < 4 * GRANULE, links


# Parts each table of `parted` keeps, each holding every PARTS-th key, as inserts over
# time leave them before a merge.
PARTS = 8


@pytest.fixture(scope="module")
def parted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The namespace's key links and row links in `PARTS` parts no merge folds: a
    setting, not `SYSTEM STOP MERGES`, which ends with its local process."""
    path = tmp_path_factory.mktemp("relink-parted")
    setup = [
        ddl(table).replace("index_granularity = 8192", f"index_granularity = {GRANULE}")
        for table in _TABLES
    ]
    setup += [
        f"ALTER TABLE loom.{table} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
        for table in _TABLES
    ]
    for part in range(PARTS):
        of_part = f"FROM numbers({OLD}) WHERE number % {PARTS} = {part}"
        setup += [
            "INSERT INTO loom.entity_edge_memories (org, namespace, entity_a, entity_b,"
            " memory_key) SELECT 'acme', 'team', concat('a', toString(number)), 'b',"
            f" concat('k', toString(number)) {of_part}",
            "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id,"
            " content_sha256, entity_a, entity_b) SELECT 'acme', 'team', "
            f"{_ID}, 'u', '', concat('a', toString(number)), 'b' {of_part}",
        ]
    run(setup, "SELECT 1", path=path)
    parts = run(
        [],
        "SELECT table, toUInt32(count()) AS n FROM system.parts WHERE database = 'loom'"
        " AND active GROUP BY table",
        path=path,
    )
    held = {str(r["table"]): int(r["n"]) for r in parts}
    assert held == {"entity_edge_memories": PARTS, "entity_edge_rows": PARTS}, held
    return path


async def test_a_first_sweeps_page_of_key_links_reads_the_page_not_the_rest_of_the_namespace(
    parted: Path,
) -> None:
    # Fails when the page is cut with `LIMIT BY` before its `LIMIT`: ClickHouse then reads
    # on past the page in every part, and a sweep reads its namespace once a page.
    ch = Measured(parted)

    page = await store.unlinked_page(
        ch, store.PAIRS, org="acme", namespace="team", after=(), limit=100, since=None
    )

    first = sorted((f"a{n}", "b", f"k{n}") for n in range(OLD))[99]
    assert (page.more, page.after) == (True, (*first, ""))
    links = [read for sql, read in ch.read if "loom.entity_edge_memories" in sql]
    # Each part reads at most the page and the rest of a granule.
    assert len(links) == 1 and links[0] <= PARTS * (100 + GRANULE), links


async def test_a_first_sweeps_page_of_row_ids_reads_the_page_not_the_rest_of_the_namespace(
    parted: Path,
) -> None:
    # Fails when the page is cut with `LIMIT BY` before its `LIMIT`: ClickHouse then reads
    # on past the page in every part, and a sweep reads its namespace once a page.
    ch = Measured(parted)

    ids, more = await store.link_page(
        ch, store.PAIRS, org="acme", namespace="team", after="", limit=100, links=200
    )

    first = run(
        [],
        "SELECT toString(memory_id) AS id FROM loom.entity_edge_rows ORDER BY memory_id LIMIT 100",
        path=parted,
    )
    assert (ids, more) == ([str(r["id"]) for r in first], True)
    ((_, read),) = ch.read
    assert read <= PARTS * (200 + GRANULE), read


# A full page of long names: its key links, or its rows' sort keys, render to more than the
# 128 KiB ClickHouse takes in one form field.
FIELD_LIMIT = 2 * ch_params.FIELD_BYTES


def _long(letter: str, width: int) -> str:
    """SQL for `width` of `letter` and the row's number."""
    return f"concat(repeat('{letter}', {width}), toString(number))"


async def test_a_full_page_of_long_key_links_is_judged_in_fields_clickhouse_takes(
    tmp_path: Path,
) -> None:
    # Fails when the judgement binds the page's key links as one parameter: ClickHouse
    # refuses it, and every later pass stops at the same page.
    tables = ("memory", "entity_triple_memories", "entity_triple_rows", "entity_triples")
    ch = FieldBoundCH(tmp_path, *(ddl(table) for table in tables))
    await ch.execute(
        "INSERT INTO loom.entity_triple_memories (org, namespace, subject, relation, object,"
        f" memory_key) SELECT 'acme', 'team', {_long('s', 100)}, repeat('r', 60),"
        f" {_long('o', 100)}, {_long('k', 60)} FROM numbers({PAGE})"
    )
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, memory_type, value, version) SELECT 'acme', 'team', 'bot', 'u', '-',"
        f" {_long('k', 60)}, {_ID}, 'fact', 'v', 1 FROM numbers({PAGE})"
    )

    page = await store.unlinked_page(
        ch, store.TRIPLES, org="acme", namespace="team", after=(), limit=PAGE, since=None
    )

    links = [(*c.fact, c.key.memory_key) for c in page.candidates]
    assert len(links) == PAGE and not ch_params.fits(links, limit=FIELD_LIMIT)
    n = max(map(str, range(PAGE)))  # the page's last row number, in string order
    last = ("s" * 100 + n, "r" * 60, "o" * 100 + n, "k" * 60 + n)
    assert (page.more, page.after) == (True, (*last, ""))


async def test_a_full_page_of_long_sort_keys_is_read_in_fields_clickhouse_takes(
    tmp_path: Path,
) -> None:
    # Fails when the rows of a later sweep's page, or the rows retired behind another, are
    # read with their sort keys bound as one parameter: ClickHouse refuses it.
    ch = FieldBoundCH(tmp_path, ddl("memory"), ddl("entity_edge_rows"))
    for namespace, status in (("team", "active"), ("old", "superseded")):
        await ch.execute(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id,"
            " memory_key, memory_id, memory_type, value, version, status, superseded_by,"
            f" content_sha256, updated_at) SELECT 'acme', '{namespace}', 'bot',"
            f" {_long('u', 40)}, {_long('x', 36)}, {_long('k', 60)}, {_ID}, 'fact', 'v',"
            f" 1, '{status}', 'winner', repeat('a', 64), '2031-05-20 00:00:00'"
            f" FROM numbers({PAGE})"
        )
    # The last row links a pair at a value it no longer holds.
    await ch.execute(
        "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id,"
        " content_sha256, entity_a, entity_b) SELECT 'acme', 'team', "
        f"{_ID}, {_long('u', 40)}, repeat('b', 64), 'a', 'b' FROM numbers({PAGE - 1}, 1)"
    )

    keys, more = await store.written_keys(
        ch, org="acme", namespace="team", after=(), limit=PAGE, since=SINCE
    )
    found = await store.written_rows_linking_another_value(
        ch, store.PAIRS, org="acme", namespace="team", keys=keys, since=SINCE
    )
    retired = await store.retired_page(
        ch, org="acme", namespace="old", after=(), limit=PAGE, since=None
    )

    assert more and len(keys) == PAGE and not ch_params.fits(keys, limit=FIELD_LIMIT)
    assert [(c.memory_id, c.fact) for c in found] == [(_id_of(PAGE - 1), ("a", "b"))]
    assert (retired.more, len(retired.pairs)) == (True, PAGE)


def _id_of(n: int) -> str:
    """The id the seed gives the row of key `k<n>`."""
    (row,) = run([], f"SELECT toString(reinterpretAsUUID(MD5('{n}'))) AS id")
    return str(row["id"])
