"""Document chunk vectors once the coded copy holds them, on a real ClickHouse: the clear
pass on a plain `chunks.embedding`, and the migration's fill under the Postgres authority.

The clear runs on a copy of `loom.chunks` in a database of the test's own, since its
mutation names no org and would empty the vectors of every test's chunks: each partition
that still holds a vector of a namespace whose copy holds it is emptied by a mutation of
its own, oldest first, an access mirror's and a derived shadow's vectors and every width
kept, and a second pass sends nothing. A cleared partition stores under 1% of the bytes
of one full-precision copy of the vectors it held; the bound on every vector column
together is the `stored-bytes` leg of `bench/documents_scale.py`, at a corpus's size,
where a part's fixed overhead does not weigh on the coded copy's bytes as it does at a
few hundred rows.

The fill reads the `ready` copies from a Postgres database of the test's own (skips
without LOOM_PG_DSN), called while this thread's event loop runs, as boot calls the
runner: it copies the chunk vectors of the test's namespace that has none, once, and
leaves a namespace with a `ready` copy and one of stub rows alone. Its listing is cut to
the test's org, since the integration ClickHouse holds every test's chunks.

A defect these fail on: a clear of a mirror's or a shadow's vector, of a width, of a
partition twice or of two at once, a mutation sent with nothing left, a cleared column
that still stores the vectors' bytes, a fill that reads ClickHouse's state under the
Postgres authority, that cannot run beside a running loop, that leaves a pool of its
short-lived loop behind, that copies a row twice, or that copies a `ready` namespace. In-process; skips
without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any

import pytest

from server.auth import machines
from server.core import ch_names, pg
from server.core.ch import get_client
from server.core.naming import shadow_of
from server.core.schema import prechecks
from server.core.vectors.index import pg_state
from server.core.vectors.index.domain import COPY_NAMESPACES, READY
from server.knowledge.store import chunk_vector_clear as store
from server.knowledge.workers import chunk_vector_clear as worker
from server.settings import settings
from tests.integration._eventually import wait_until
from tests.integration._pg_database import own_database
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("LOOM_CH_HOST"),
        reason="LOOM_CH_HOST not set — integration tests require a live CH",
    ),
]

MIRROR = "acl-0123456789abcdef01234567"
SHADOW = shadow_of("docs")
# The scratch column is plain, so of any width.
DIM = 256
# The rows of each partition: the namespace whose vector is in the copy holds most.
EARLY, LATE = datetime(2025, 1, 15), datetime(2025, 2, 15)
_ROWS = {EARLY: {"docs": 40, MIRROR: 5, SHADOW: 5}, LATE: {"docs": 400}}
_CODEC = r"( CODEC\((?:[^()]|\([^()]*\))*\))?"


class _Client:
    """The clear's calls, on a synchronous client of the test's database, each
    statement's `loom.` naming it as the server's client names the configured one."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        found = self.client.query(ch_names.qualify(sql), parameters=params or {})
        return [dict(zip(found.column_names, row, strict=True)) for row in found.result_rows]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.client.command(ch_names.qualify(sql), parameters=params or {})


def _plain_chunks(live: Any, database: str) -> str:
    """The live statement of loom.chunks in `database`, its vector column plain whatever
    the store's."""
    stmt = live.query(
        "SELECT create_table_query FROM system.tables "
        "WHERE database = currentDatabase() AND name = 'chunks'"
    ).result_rows[0][0]
    stmt = str(stmt).replace(f"{live.database}.", f"{database}.")
    return re.sub(rf"(`embedding` Array\(BFloat16\)){_CODEC}", r"\1 CODEC(NONE)", stmt, count=1)


@pytest.fixture
def scratch(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A database of the test's own holding a plain copy of loom.chunks, which the clear
    pass reaches as `loom`: every vector it holds is the test's."""
    database = f"loomitest_clear_{uuid.uuid4().hex[:8]}"
    ch_client.command(f"CREATE DATABASE {database}")
    try:
        ch_client.command(_plain_chunks(ch_client, database))
        monkeypatch.setattr(settings, "ch_database", database)
        client = ch_client_from_env(database=database)
        try:
            yield client
        finally:
            client.close()
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")


def _seed(client: Any) -> None:
    """The rows of `_ROWS`, each with a vector of its own, and a stub of `docs` with none."""
    columns = [
        "org", "namespace", "embedding_model", "source_uri", "chunk_idx", "doc_version",
        "embedding_dim", "embedding", "created_at",
    ]  # fmt: skip
    rows = [["acme", "docs", "m", "stub", 0, 1, 0, [], EARLY]]
    for at, held in _ROWS.items():
        for ns, n in held.items():
            for i in range(n):
                vector = [float((i * 31 + j * 17) % 97 + 1) for j in range(DIM)]
                rows.append(["acme", ns, "m", f"{ns}/{at:%m}", i, 1, DIM, vector, at])
    client.insert("chunks", rows, column_names=columns)


def _vectors(client: Any) -> dict[tuple[str, str, int], tuple[list[float], int]]:
    """Each row's vector and width, by its key."""
    rows = client.query(
        "SELECT namespace, source_uri, chunk_idx, embedding, embedding_dim FROM chunks"
    ).result_rows
    return {(ns, uri, i): (list(v), dim) for ns, uri, i, v, dim in rows}


def _unfinished(client: Any) -> int:
    return int(
        client.query(
            "SELECT count() FROM system.mutations "
            "WHERE database = currentDatabase() AND table = 'chunks' AND NOT is_done"
        ).result_rows[0][0]
    )


async def test_the_clear_empties_each_partition_once_and_keeps_every_vector_left(
    scratch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fleet_at(_ch: Any, migration: int) -> bool:
        return True

    client = _Client(scratch)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(worker, "get_client", lambda: client)
    monkeypatch.setattr(store, "_default_client", lambda: client)
    monkeypatch.setattr(worker, "yield_seconds", lambda: 0.0)
    worker.reset()
    _seed(scratch)
    before = _vectors(scratch)
    try:
        cleared = []
        for _ in range(len(_ROWS)):
            cleared.append(await worker._pass())
            wait_until(lambda: _unfinished(scratch) == 0, max_wait=60)
        assert cleared == [
            {"partition": "202501", "rows": 40, "partitions_left": 2},
            {"partition": "202502", "rows": 400, "partitions_left": 1},
        ]
        assert await worker._pass() == {"idle": "done"}
        worker.reset()
        assert await worker._pass() == {"idle": "done"}
    finally:
        worker.reset()
    mutations = scratch.query(
        "SELECT command FROM system.mutations "
        "WHERE database = currentDatabase() AND table = 'chunks' ORDER BY create_time"
    ).result_rows
    assert [re.findall(r"IN PARTITION ID '(\d+)'", c)[0] for (c,) in mutations] == [
        "202501",
        "202502",
    ]
    after = _vectors(scratch)
    assert after.keys() == before.keys()
    for key, (vector, dim) in after.items():
        kept = key[0] in (MIRROR, SHADOW) or key[1] == "stub"
        assert dim == before[key][1], key
        assert vector == (before[key][0] if kept else []), key
    # The cleared partition stores the offsets of empty arrays alone.
    scratch.command("OPTIMIZE TABLE chunks PARTITION ID '202502' FINAL")
    stored = scratch.query(
        "SELECT sum(column_data_compressed_bytes) FROM system.parts_columns "
        "WHERE database = currentDatabase() AND table = 'chunks' AND active "
        "AND partition_id = '202502' AND column = 'embedding'"
    ).result_rows[0][0]
    assert int(stored) <= 0.01 * _ROWS[LATE]["docs"] * DIM * 2


@pytest.fixture
async def postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


async def test_under_the_postgres_authority_the_fill_reads_the_ready_copies_there(
    postgres: str,
    ch: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The fill before migration 441 copies the chunk vectors of a namespace Postgres holds
    no `ready` copy of, once, and leaves one it holds `ready` and a stub alone, saying how
    many rows the server wrote; a dry run copies nothing."""
    org = unique_org("cvw")
    model = f"it-model-{uuid.uuid4().hex[:6]}"
    width = int(settings.embedding_dim)

    def chunk(ns: str, i: int, dim: int) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": ns,
            "embedding_model": model,
            "source_uri": f"{ns}/doc",
            "chunk_idx": i,
            "doc_version": 1,
            "embedding_dim": dim,
            "embedding": [0.25] * dim,
        }

    await ch.insert(
        "loom.chunks",
        [chunk("docs", 0, width), chunk("docs", 1, width), chunk("held", 0, width)]
        + [chunk("stubs", 0, 0)],
    )
    await pg_state.write_slot(
        org, "held", "copy/documents", READY, detail=json.dumps({"model": model}), actor="test"
    )
    monkeypatch.setattr(
        prechecks, "COPY_NAMESPACES", f"SELECT * FROM ({COPY_NAMESPACES}) WHERE org = '{org}'"
    )
    runner: Any = ch_names.NamedClient(ch_client)  # as the migration runner names its database

    def copied() -> list[tuple[Any, ...]]:
        return [
            tuple(r)
            for r in runner.query(
                "SELECT namespace, source_uri, chunk_idx, length(embedding) FROM loom.chunk_ivf "
                "WHERE org = {org:String} ORDER BY namespace, chunk_idx",
                parameters={"org": org},
            ).result_rows
        ]

    prechecks.copy_backfill_complete(runner, True, None)
    assert copied() == [] and "of their 2 chunk vectors" in capsys.readouterr().out
    prechecks.copy_backfill_complete(runner, False, None)
    assert copied() == [("docs", "docs/doc", 0, width), ("docs", "docs/doc", 1, width)]
    assert "copied 2 copy rows into loom.chunk_ivf" in capsys.readouterr().out
    prechecks.copy_backfill_complete(runner, False, None)
    assert len(copied()) == 2
    assert "copied 0 copy rows into loom.chunk_ivf" in capsys.readouterr().out
    # The read's own loop leaves no pool behind, and this loop's closes as it always does.
    assert set(pg._pools) <= {asyncio.get_running_loop()}
    await pg.close_pool()
