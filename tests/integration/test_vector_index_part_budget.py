"""The part budget of the document graph tables on a real ClickHouse: each table's budget
is at most half the max_parts_in_total ClickHouse holds it to, a namespace's index
is placed in the table with room while the first is at vector_index_part_budget, a build
that finds every table offered at the budget is held before it is placed while the
namespace's writes go on and its searches scan, a graph read of a table at the budget's
default plans within `budget.PLANNING_MS_ESTIMATE`, and such a table loads within
`budget.LOAD_SECONDS_ESTIMATE`, as a replica loads it after a restart.

A defect these fail on: a part limit read from another table or setting than the one
ClickHouse applies, a placement that ignores a table's parts or its slot row, index
rows in a table other than the one the slot names, a held build that leaves a partition
in any graph table or refuses a write, a held namespace a search reads through a graph,
a build that does not begin once a table has room, and a planning or load time past the
estimate the budget's default rests on.

Each test drives its own namespaces' turns in this process, against the test's stores.
The parts that put a table at the budget are a filler org's, one partition a part, which
no merge folds together, and are dropped when the test ends, as are the rows the
planning test writes itself. The load test fills a table of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.ch import get_client, query_tag
from server.core.vectors.index import budget
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.staging import checked_ids
from server.knowledge.app import chunk_writes, search, vector_index_read
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.settings import VECTOR_PART_BUDGET_SETTING, settings
from tests.integration import _copy_vectors, _in_process, _vector_index
from tests.integration._resources import unique_org

pytestmark = pytest.mark.slow

MODEL = "parts-model"
NS = "docs"
FIRST, SECOND = DOCUMENT_INDEX.tables[:2]
LAST = DOCUMENT_INDEX.tables[-1]

# `{n}` filler partitions of one row each in `<table>`: one namespace a partition, so
# each is one part that no merge folds into another. A part is written with its graph
# when `<graphs>` is 1.
_FILLER = (
    "INSERT INTO <table> (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, embedding) SELECT {org:String}, concat({prefix:String}, toString(number)), "
    "'filler', 'doc://filler', 0, 1, "
    "arrayMap(i -> toFloat32((i + number) % 7) / 7, range({dim:UInt16})) "
    "FROM numbers({n:UInt32}) SETTINGS materialize_skip_indexes_on_insert = <graphs>"
)
_ORG_PARTITIONS = "SELECT DISTINCT _partition_id AS pid FROM <table> WHERE org = {org:String}"
# The server's max_parts_in_total for a table of `loom`, by its engine: a Replicated
# one's from `<replicated_merge_tree>` over `<merge_tree>`.
_SERVER_MAX_PARTS = (
    "SELECT toUInt64(if(engine LIKE 'Replicated%', "
    "(SELECT value FROM system.replicated_merge_tree_settings WHERE name = 'max_parts_in_total'), "
    "(SELECT value FROM system.merge_tree_settings WHERE name = 'max_parts_in_total'))) AS n "
    "FROM system.tables WHERE database = 'loom' AND name = {table:String}"
)
_ACTIVE_PARTS = (
    "SELECT count() AS n FROM system.parts WHERE database = 'loom' AND table = {table:String} "
    "AND active"
)
# `docs` documents of ten chunks each, as a write that read no index left them.
_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
    "embedding_model, embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    "SELECT {org:String}, {ns:String}, "
    "concat('doc://p/', leftPad(toString(intDiv(number, 10)), 5, '0')), "
    "number % 10, concat('chunk ', toString(number)), {model:String}, {dim:UInt16}, "
    "arrayMap(i -> toFloat32(cityHash64(number, i, {ns:String}) % 2000) / 1000 - 1, "
    "range({dim:UInt16})), 1, 'writer', 'u-1', 's-1' FROM numbers({docs:UInt32} * 10)"
)
_ROWS_IN = "SELECT count() AS n FROM <table> WHERE org = {org:String} AND namespace = {ns:String}"
_PLANNED = (
    "SELECT ProfileEvents['QueryPlanOptimizeMicroseconds'] AS us FROM system.query_log "
    "WHERE type = 'QueryFinish' AND startsWith(log_comment, {tag:String}) "
    "ORDER BY event_time_microseconds"
)
# A partition per part, at most this many in one insert (max_partitions_per_insert_block).
_PER_INSERT = 100
# The candidate reads whose planning is timed.
_READS = 5


@pytest.fixture(autouse=True)
async def _stores_connected():
    async with _in_process.stores():
        yield


@pytest.fixture(autouse=True)
def _builds_do_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test is its namespaces' only writer and no search holds an older state."""
    monkeypatch.setattr(engine, "whole_after_ms", lambda: 0)
    monkeypatch.setattr(engine, "unread_after_ms", lambda: 0)
    monkeypatch.setattr(vi, "MERGE_SETTLE_SECONDS", 0)


class _Embedder:
    """The serving document model, at the width the graph tables declare."""

    def __init__(self, dim: int) -> None:
        self.model_name, self.dim = MODEL, dim


async def _width() -> int:
    width = await index_state.declared_width(DOCUMENT_INDEX)
    assert width, "the graph tables declare no vector index"
    return width


async def _parts(table: str) -> int:
    return await budget.table_parts(DOCUMENT_INDEX, table)


async def _fill(table: str, org: str, n: int, *, graphs: bool = False, first: int = 0) -> None:
    """`n` one-part partitions of `org` in `table`, numbered from `first`."""
    ch, width = get_client(), await _width()
    sql = _FILLER.replace("<table>", table).replace("<graphs>", str(int(graphs)))
    for start in range(0, n, _PER_INSERT):
        prefix = f"filler-{first + start}-"
        batch = {"org": org, "prefix": prefix, "dim": width, "n": min(_PER_INSERT, n - start)}
        await ch.execute(sql, batch)


async def _drop_org(table: str, org: str) -> None:
    """Drop every partition of `org` in the graph table `table`."""
    ch, table = get_client(), DOCUMENT_INDEX.checked_table(table)
    rows = await ch.query_all(_ORG_PARTITIONS.replace("<table>", table), {"org": org})
    ids = checked_ids(table, [str(r["pid"]) for r in rows])
    for start in range(0, len(ids), _PER_INSERT):
        drops = ", ".join(f"DROP PARTITION ID '{pid}'" for pid in ids[start : start + _PER_INSERT])
        await ch.execute(f"ALTER TABLE {table} {drops}")


@contextlib.asynccontextmanager
async def _filler(*tables: str) -> AsyncIterator[Any]:
    """`fill(table, n)` adds `n` one-part partitions of a filler org to `table`; every
    filler partition is dropped on leaving."""
    org = unique_org("parts-filler")
    added = {"n": 0}

    async def fill(table: str, n: int) -> None:
        await _fill(DOCUMENT_INDEX.checked_table(table), org, n, first=added["n"])
        added["n"] += n

    try:
        yield fill
    finally:
        for table in tables:
            await _drop_org(table, org)


async def _rows_in(table: str, org: str) -> int:
    sql = _ROWS_IN.replace("<table>", DOCUMENT_INDEX.checked_table(table))
    row = await get_client().query_one(sql, {"org": org, "ns": NS})
    return int((row or {}).get("n") or 0)


async def _indexed_namespace(org: str, docs: int) -> None:
    """`docs` documents in the org's namespace, with the copy rows a build's fill reads, its
    method `hnsw`."""
    params = {"org": org, "ns": NS, "model": MODEL, "dim": await _width(), "docs": docs}
    await get_client().execute(_CHUNKS, params)
    await _copy_vectors.copy_written(org, NS)
    await _vector_index.set_method(org, NS, vi.HNSW)


async def _turn(org: str) -> str:
    """One build turn of the org's namespace, in a pass of its own."""
    env = engine.Pass(
        plane=build.DOCUMENTS,
        model=MODEL,
        width=await _width(),
        quantization=(await index_state.declared_index(DOCUMENT_INDEX))[1],
        fleet=await engine.read_fleet(DOCUMENT_INDEX),
        limit=await budget.limit_bytes(),
        tables=await index_state.graph_slots(DOCUMENT_INDEX),
    )
    return await engine.advance(await index_state.build_state(DOCUMENT_INDEX, org, NS), env)


async def test_a_tables_part_budget_is_at_most_half_the_part_limit_it_is_held_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each graph table's part limit is this ClickHouse's default for the table's engine,
    the Replicated MergeTree one on a Replicated layout, which no graph table's own
    settings override, and half of it binds the setting above it."""
    budget.reset_levels()
    try:
        limits: dict[str, int] = {}
        for table in DOCUMENT_INDEX.tables:
            name = table.removeprefix("loom.")
            row = await get_client().query_one(_SERVER_MAX_PARTS, {"table": name})
            limits[table] = int((row or {}).get("n") or 0)
            assert await budget.max_parts(name) == limits[table], table
        monkeypatch.setattr(settings, "vector_index_part_budget", 10_000)
        limit = limits[LAST]
        expected = min(10_000, limit // 2) if limit else 10_000
        assert await budget.table_budget(DOCUMENT_INDEX, LAST) == expected
    finally:
        budget.reset_levels()


async def test_an_index_is_placed_in_the_table_with_room_while_the_first_is_at_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `loom.chunk_vectors` at the part budget and the second table under it, a
    build that begins from nothing places the namespace's index in the second: its slot
    row names that table, and the build's rows are there and in no other."""
    org = unique_org("parts-placed")
    await _indexed_namespace(org, 20)
    async with _filler(FIRST) as fill:
        # The first table holds 50 parts more than the second, whatever this ClickHouse
        # holds besides: a merge elsewhere or a write to the second leaves it the fuller.
        await fill(FIRST, max(0, await _parts(SECOND) + 50 - await _parts(FIRST)))
        monkeypatch.setattr(settings, "vector_index_part_budget", await _parts(FIRST))
        ready = await _vector_index.build_until_ready(org, NS, model=MODEL, tables_per_class=2)

    assert ready.build == vi.READY
    assert (await index_state.graph_slots(DOCUMENT_INDEX))[(org, NS)] == SECOND
    assert await _rows_in(SECOND, org) == 200
    for table in DOCUMENT_INDEX.tables:
        if table != SECOND:
            assert await _rows_in(table, org) == 0, table


async def test_a_build_every_table_holds_takes_no_row_until_a_table_has_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With both tables offered at the part budget, the build is held before it is placed,
    naming the setting and each table's parts. The namespace's writes go on, 200 of them,
    and no graph table takes a row of it; a search of it plans the scan. Once a table has
    room the next turn places the index and begins the build, and a write then copies its
    rows into that table."""
    org = unique_org("parts-held")
    width = await _width()
    monkeypatch.setattr(chunk_writes, "get_embedder", lambda: _Embedder(width))
    monkeypatch.setattr(settings, "vector_index_tables_per_class", 2)
    await _indexed_namespace(org, 2)
    async with _filler(FIRST, SECOND) as fill:
        for table in (FIRST, SECOND):
            await fill(table, 10)  # neither table is empty, whatever this ClickHouse holds
        # Five parts under the emptier table: a merge elsewhere in it leaves it at the budget.
        at = min([await _parts(FIRST), await _parts(SECOND)]) - 5
        monkeypatch.setattr(settings, "vector_index_part_budget", at)

        assert await _turn(org) == vi.HELD
        held = await index_state.build_state(DOCUMENT_INDEX, org, NS)
        assert held.unplaced() and not held.holds_partitions()
        assert (held.detail["reason"], held.detail[vi.LIMIT]) == (
            vi.REASON_PARTS,
            VECTOR_PART_BUDGET_SETTING,
        )
        assert set(held.detail[vi.PARTS]) == {FIRST, SECOND}
        assert all(parts >= at for parts in held.detail[vi.PARTS].values()), held.detail

        index_state.forget(DOCUMENT_INDEX, org)
        for n in range(200):
            assert await chunk_writes.insert_chunks(_chunk_rows(org, n, width)) == 1
        for table in DOCUMENT_INDEX.tables:
            assert await _rows_in(table, org) == 0, table
        query = search.HybridSearchQuery(
            org=org, namespaces=(NS,), embedding_model=MODEL, query_vec=[0.5] * width, top_k=10
        )
        leg = (await vector_index_read.plan(query, get_client(), removals=False)).leg(NS)
        assert (leg.method != vi.HNSW, leg.skipped) == (True, vi.SKIP_BUILDING), leg

        monkeypatch.setattr(settings, "vector_index_part_budget", at + 1_000)
        assert await _turn(org) == vi.BUILDING
        placed = (await index_state.graph_slots(DOCUMENT_INDEX))[(org, NS)]
        assert placed in (FIRST, SECOND)
        index_state.forget(DOCUMENT_INDEX, org)
        assert await chunk_writes.insert_chunks(_chunk_rows(org, 200, width)) == 1
        assert await _rows_in(placed, org) == 1


def _chunk_rows(org: str, n: int, width: int) -> list[Any]:
    """One chunk of a new document of the org's namespace, of the serving model."""
    from datetime import UTC, datetime

    from server.knowledge.domain.chunking import Chunk
    from server.knowledge.store import chunks as chunks_repo

    return chunks_repo.build_chunk_rows(
        org=org,
        namespace=NS,
        source_uri=f"doc://written/{n:05d}",
        title="Notes",
        chunks=[Chunk(idx=0, text=f"note {n}")],
        contexts=["Notes"],
        embeddings=[[((i + n) % 11) / 11 for i in range(width)]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="text",
        embedding_model=MODEL,
        embedding_dim=width,
        now=datetime.now(UTC).replace(microsecond=0, tzinfo=None),
        author={"agent": "writer", "user_id": "u-1", "session_id": "s-1", "source_class": ""},
    )


async def test_a_graph_read_of_a_table_at_the_default_budget_plans_within_the_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A one-namespace candidate read of a graph table that holds the part budget's
    default in active parts spends at most `budget.PLANNING_MS_ESTIMATE` optimizing its
    plan, as ClickHouse counts it (`QueryPlanOptimizeMicroseconds`), once the table's
    parts are loaded."""
    default = type(settings).model_fields["vector_index_part_budget"].default
    org, width = unique_org("parts-plan"), await _width()
    rows = (
        "INSERT INTO <table> (org, namespace, embedding_model, source_uri, chunk_idx, "
        "doc_version, embedding) SELECT {org:String}, {ns:String}, {model:String}, "
        "concat('doc://', toString(number)), 0, 1, "
        "arrayMap(i -> toFloat32((i + number) % 5) / 5, range({dim:UInt16})) "
        "FROM numbers(20) SETTINGS materialize_skip_indexes_on_insert = 0"
    ).replace("<table>", LAST)
    tag = f"test.part_budget_planning.{org}"
    try:
        await get_client().execute(rows, {"org": org, "ns": NS, "model": MODEL, "dim": width})
        async with _filler(LAST) as fill:
            await fill(LAST, max(0, default - await _parts(LAST)))
            assert await _parts(LAST) >= default
            with query_tag(tag):
                for _ in range(_READS):
                    await repo.candidates(
                        org,
                        [NS],
                        vector=[0.5] * width,
                        model=MODEL,
                        count=10,
                        candidate_list=64,
                        seconds=30,
                        table=LAST,
                    )
    finally:
        await _drop_org(LAST, org)
    await get_client().execute("SYSTEM FLUSH LOGS query_log")
    planned: list[int] = []
    for _ in range(20):
        planned = [int(r["us"]) for r in await get_client().query_all(_PLANNED, {"tag": tag})]
        if len(planned) == _READS:
            break
        await asyncio.sleep(0.5)
    assert len(planned) == _READS, planned
    # The first read loads the parts' metadata; the fastest of the others is the plan's
    # own cost, without what else the host ran meanwhile.
    assert min(planned[1:]) <= budget.PLANNING_MS_ESTIMATE * 1000, planned


async def test_a_table_at_the_default_budget_loads_within_the_estimate() -> None:
    """A graph table that holds the part budget's default in active parts, each part with
    its graph, loads within `budget.LOAD_SECONDS_ESTIMATE`: an `ATTACH` of the table reads
    every active part from disk again, as a replica does for each table after a restart.
    The table takes a graph table's definition under a name of its own, so no other read
    finds it detached, and is dropped at the end."""
    default = type(settings).model_fields["vector_index_part_budget"].default
    ch, table = get_client(), f"loom.part_budget_load_{uuid.uuid4().hex[:12]}"
    await ch.execute(f"CREATE TABLE {table} AS {LAST}")
    try:
        await _fill(table, unique_org("parts-load"), default, graphs=True)
        await ch.execute(f"DETACH TABLE {table} SYNC")
        started = time.monotonic()
        await ch.execute(f"ATTACH TABLE {table}")
        loaded = time.monotonic() - started
        name = table.removeprefix("loom.")
        assert (await ch.query_one(_ACTIVE_PARTS, {"table": name}) or {}).get("n") == default
        assert loaded <= budget.LOAD_SECONDS_ESTIMATE, loaded
    finally:
        await ch.execute(f"DROP TABLE IF EXISTS {table} SYNC")
