"""A rebuild of `chunks` fills the twin of its coded copy, `chunk_ivf`, on a real
ClickHouse: one copy row for each chunk vector it writes, which the twin's verification
counts, and the prepared copy that publication swaps in holds the new vectors, so an
exact search of it finds a chunk by its own text. Once every replica stores a chunk's
vector in the copy alone, the twin's chunks of `docs` hold none of their own, their width
kept, and the `chunks` verification accepts them; an access mirror's and a derived
shadow's chunks keep theirs, and the shadow's get no copy row.

A defect this fails on: a copy row missing or written twice, a copy written from the
emptied vectors, a twin that keeps the vectors of `docs` or empties a mirror's, or a
verification that refuses the emptied chunks. It stages a snapshot of the whole of
`loom.chunks`, so it runs only on a disposable database, before a server uses it.
"""

import os
import uuid
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.core.naming import shadow_of
from server.core.repo_base import _default_client
from server.insights.app import provider_rebuild_page as page
from server.insights.app.provider_rebuild_target import rebuild_target
from server.insights.domain.provider_rebuild import REBUILD_TABLES
from server.insights.domain.provider_rebuild_manifest import RebuildManifest, RebuildTablePlan
from server.insights.store.provider_copy_twin import verify_copy_twin
from server.insights.store.provider_prepared import prepare_live_table
from server.insights.store.provider_staging import (
    SourceSchema,
    StagingNames,
    ensure_snapshot,
    source_schema,
)
from server.insights.store.provider_target import ensure_target
from server.insights.store.provider_verify import verify_reembedded_target
from server.settings import settings

MIRROR = "acl-0123456789abcdef01234567"
SHADOW = shadow_of("docs")
# More than one page of `docs`, so a copy written for the first page alone is caught.
_ROWS = {"docs": page.PAGE_SIZE + 3, MIRROR: 2, SHADOW: 2}
_FINGERPRINT = "d" * 64
_TABLE = "SELECT uuid FROM system.tables WHERE database = currentDatabase() AND name = {t:String}"


def _text(ns: str, i: int) -> str:
    # A token of its own, so an exact search tells each chunk from the rest.
    return f"passage {uuid.uuid5(uuid.NAMESPACE_URL, f'{ns}/{i}').hex} of {ns}"


def _plan(table: str, schema: SourceSchema, snapshot: UUID, target: UUID) -> RebuildTablePlan:
    return RebuildTablePlan(
        table, schema.table_uuid, schema.engine, schema.columns, schema.fingerprint,
        snapshot, target,
    )  # fmt: skip


@pytest.mark.asyncio
async def test_a_chunks_rebuild_fills_the_copy_twin_and_its_prepared_copy_finds_each_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("LOOM_PROVIDER_STAGING_LIVE_TEST") != "1":
        pytest.skip("Set LOOM_PROVIDER_STAGING_LIVE_TEST=1 for a disposable migrated database")
    client = _default_client()
    await client.connect()
    held = await client.query_one("SELECT count() AS n FROM loom.chunks")
    if held is not None and int(held["n"]):
        await client.disconnect()
        pytest.fail("loom.chunks holds rows; this test needs a freshly migrated database")
    dim = int(settings.embedding_dim)
    embedder = rebuild_target(("fake", f"fake-ngram-{dim}", dim, "", False), None)
    monkeypatch.setattr(page.chunk_writes, "vectors_dropped", AsyncMock(return_value=True))
    org = f"copy-twin-{uuid.uuid4().hex[:8]}"
    job = uuid.uuid4()
    chunks, copy = StagingNames(job, "chunks"), StagingNames(job, "chunk_ivf")
    owned: dict[str, UUID] = {}
    try:
        await client.insert(
            "loom.chunks",
            [
                {
                    "org": org,
                    "namespace": ns,
                    "source_uri": f"{ns}/doc",
                    "chunk_idx": i,
                    "content": _text(ns, i),
                    "embedding_model": "old-model",
                    "embedding_dim": 2,
                    "embedding": [0.6, 0.8],
                    "doc_version": 1,
                }
                for ns, n in _ROWS.items()
                for i in range(n)
            ],
            settings={"async_insert": 0},
        )
        plans = {}
        for names in (copy, chunks):
            schema = await source_schema(names, ch=client)
            owned[names.snapshot] = snapshot = await ensure_snapshot(names, schema, ch=client)
            owned[names.target] = target = await ensure_target(
                names, schema, snapshot, _FINGERPRINT, ch=client
            )
            plans[names.table] = (names, schema, snapshot, target)
        # Each other table's plan is never read: only these two steps run.
        manifest = RebuildManifest(
            job,
            _FINGERPRINT,
            tuple(
                _plan(t, *plans[t][1:])
                if t in plans
                else RebuildTablePlan(
                    t,
                    uuid.uuid4(),
                    "MergeTree",
                    ("embedding",),
                    "c" * 64,
                    uuid.uuid4(),
                    uuid.uuid4(),
                )  # fmt: skip
                for t in REBUILD_TABLES
            ),
        )
        for table in ("chunk_ivf", "chunks"):
            cursor = 0
            while True:
                checkpoint = await page.rebuild_snapshot_page(
                    *plans[table], _FINGERPRINT, embedder, after=cursor, manifest=manifest,
                    ch=client,
                )  # fmt: skip
                cursor = checkpoint.cursor
                if checkpoint.done:
                    break
        vectors = _ROWS["docs"] + _ROWS[MIRROR]
        assert await verify_copy_twin(*plans["chunk_ivf"], _FINGERPRINT, ch=client) == vectors
        rows = await verify_reembedded_target(
            *plans["chunks"], _FINGERPRINT, model=embedder.model_name, dimensions=dim, ch=client
        )
        assert rows == sum(_ROWS.values())
        staged = await client.query_all(
            f"SELECT namespace, length(embedding) AS width, embedding_dim, embedding_model "
            f"FROM loom.{chunks.target} FINAL WHERE org = {{org:String}}",
            {"org": org},
        )
        assert sorted((r["namespace"], r["width"], r["embedding_dim"]) for r in staged) == sorted(
            (ns, 0 if ns == "docs" else dim, dim) for ns, n in _ROWS.items() for _ in range(n)
        )
        assert {r["embedding_model"] for r in staged} == {embedder.model_name}
        for table, expected in (("chunk_ivf", vectors), ("chunks", rows)):
            names = plans[table][0]
            owned[names.prepared] = await prepare_live_table(
                *plans[table], _FINGERPRINT, expected_rows=expected, dimensions=dim, ch=client
            )
        copied = await client.query_all(
            f"SELECT namespace, chunk_idx, set_id, cid, band, embedding_model, "
            f"length(embedding) AS width FROM loom.{copy.prepared} WHERE org = {{org:String}}",
            {"org": org},
        )
        assert sorted((r["namespace"], r["chunk_idx"]) for r in copied) == sorted(
            (ns, i) for ns in ("docs", MIRROR) for i in range(_ROWS[ns])
        )
        assert {(r["set_id"], r["cid"], r["band"], r["width"]) for r in copied} == {(0, 0, 0, dim)}
        assert {r["embedding_model"] for r in copied} == {embedder.model_name}
        # The search's exact leg once publication swaps the prepared copy in.
        for i in (0, _ROWS["docs"] - 1):
            [query] = await embedder.embed_searches([_text("docs", i)])
            hit = await client.query_one(
                f"SELECT chunk_idx FROM loom.{copy.prepared} "
                "WHERE org = {org:String} AND namespace = 'docs' "
                "ORDER BY cosineDistance(embedding, {q:Array(Float32)}) LIMIT 1",
                {"org": org, "q": query},
            )
            assert hit == {"chunk_idx": i}
    finally:
        try:
            for table in reversed(list(owned)):
                current = await client.query_one(_TABLE, {"t": table})
                if current is not None and UUID(str(current["uuid"])) == owned[table]:
                    await client.execute(f"DROP TABLE loom.{table} SYNC")
            await client.execute(
                "ALTER TABLE loom.chunks DELETE WHERE org = {org:String} "
                "SETTINGS mutations_sync = 2",
                {"org": org},
            )
        finally:
            await client.disconnect()
