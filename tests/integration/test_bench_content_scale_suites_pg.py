"""Rung H1's suites on the services a run kept (`bench/content_scale_suites.py`), here the
test's own Postgres and content shards (LOOM_PG_DSN, LOOM_CH_*), run in the order
docs/benchmarks/running.md runs them on one load, each writing the section its gate line
reads with every check measured. The permissions suite: a mirrored Drive source's copies
written into a mirror namespace of the ladder's org, one in ten shared anew upstream and
drained through the server's drain from the stub change list; an expired token and a new
sequence each refusing the newly granted reader until a listing that started after them
completed, and the feed resuming from that listing's cursor. The migration suite, after it on
the same org: the load's documents written into main's tables, on a Postgres directory of its
own, with the vectors the load landed copied inside ClickHouse, then copied by the cutover
into a content database of its own, its slices trained and every vector coded."""

from __future__ import annotations

import json
from argparse import Namespace
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_suites as suites
from server.core import ch, content_directory, pg
from server.core.vectors.prefix import parse_prefix_label
from server.knowledge.app import access_scope
from server.settings import settings
from tests.integration._content_shards import Shards, _org_ids_apart, writer_shards
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.test_bench_content_scale_hosted import generator_batches

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        # The ladder's shard is the fixture's first pooled one.
        prefix = found.databases[0].removesuffix("_a")
        monkeypatch.setattr(load, "WAREHOUSE", f"{prefix}-pooled")
        access_scope.reset()
        try:
            yield found
        finally:
            access_scope.reset()


def _kept(shards: Shards) -> suites.Kept:
    return suites.Kept(shards.writer, shards.search, shards.databases[0])


def _unmeasured(line: gates.GateResult) -> list[str]:
    return [c.name for c in line.checks if c.detail == "not measured"]


async def _no_mark(n: int) -> None:
    raise AssertionError("the load has no mark")


async def _load(shards: Shards, tmp_path: Path) -> Path:
    """A small load of the ladder's org on its shard, and the corpus file it loaded."""
    entries = await hosted.placed(shards.pooled[:1])
    spec = corpus.Spec(seed=5, dims=load.width(entries[hosted.FIXED]), topics=4, words=30)
    total = 4 * len(load.DEAL)
    source = hosted.generator_source(spec, 2)
    run_args = Namespace(rung="H1", in_flight=2, neighbour_documents=0, batch=8)
    h1 = hosted.Run(
        run_args,
        entries,
        hosted.layouts(total),
        source,
        exhaustive_rows=settings.content_exhaustive_rows,
    )
    async with load.writing():
        await hosted.load_corpus(h1, generator_batches(spec, total, total // 2), [], _no_mark)
    texts = tmp_path / "corpus.jsonl"
    lines = [
        {"text": f"document {i} holds these words " * 8, "path": f"d/{i}"} for i in range(total)
    ]
    texts.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return texts


async def _permissions(shards: Shards, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suites, "LISTING_PAGE", 7)
    args = Namespace(documents=40, batch=8, in_flight=2)
    async with load.writing():
        section = await suites.permissions(_kept(shards), args)

    assert (section["documents"], section["changes"]) == (40, 4)
    assert section["gap_fails_closed"] is True
    assert section["reset_fails_closed"] is True
    assert 0 < section["drained_s"] < gates.FEED_DRAIN_S
    assert section["listing_rate"] > 0 and len(section["listing_s"]) == 2
    line = gates.permissions({"permissions": section}, gates.Model(listing_rate=1.0))
    assert _unmeasured(line) == []


async def _migration(shards: Shards, monkeypatch: pytest.MonkeyPatch, texts: Path) -> None:
    # The suite's Postgres directory of its own; the load's shard stays where it is.
    await pg.close_pool()
    content_directory.clear()
    database = f"{shards.databases[0]}_migration"
    documents = 4 * len(load.DEAL) - 3
    args = Namespace(documents=documents, texts=str(texts), database=database)
    args.batch, args.in_flight = 7, 2
    async with own_database() as dsn:
        await _org_ids_apart(dsn)
        try:
            with monkeypatch.context() as own:
                own.setattr(settings, "pg_dsn", dsn)
                async with load.writing():
                    section = await suites.migration(_kept(shards), args)
        finally:
            await pg.close_pool()
            content_directory.clear()
            host, _, port = shards.writer.rpartition(":")
            admin = ch.ContentShardClient(host, int(port), "default")
            await admin.connect_once()
            try:
                await admin.execute(f"DROP DATABASE IF EXISTS {database} SYNC")
            finally:
                await admin.disconnect()

    assert section["documents"] == documents
    assert section["namespaces"] == len(load.NAMESPACES)
    assert section["chunks"] >= documents
    assert 0 < section["hours"] < gates.MIGRATION_HOURS
    assert section["trained"] >= 1
    assert section["codes_written"] == section["chunks"]
    line = gates.migration({"migration": section}, gates.Model())
    assert line.verdict == "pass" and _unmeasured(line) == []
    # Main holds each chunk's landed vector once, then noise of the vector's spread to the
    # served width: a draw of its own for each coordinate and each chunk.
    vectors = await _main_vectors(shards.databases[0])
    assert vectors["rows"] == vectors["chunks"] == vectors["tails"] == section["chunks"]
    assert vectors["width"] == settings.embedding_dim
    assert vectors["head_off"] < 1e-2
    assert vectors["flat_tails"] == 0
    assert 0.9 < vectors["spread_low"] <= vectors["spread_high"] < 1.1


async def _main_vectors(database: str) -> dict[str, Any]:
    """What main's vector copy holds of the migration's org: its rows, distinct chunks and
    distinct tails past the leading coordinates, their width, the largest gap between a
    row's leading coordinates and the vector the load landed of its chunk on the ladder's
    shard `database`, the rows whose tail holds one value, and the lowest and highest ratio
    of a row's tail's spread to its leading coordinates'."""
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None
    dims = parsed[0]
    params = {"org": f"{load.ORG}-migration-", "dims": dims, "database": database}
    found = await ch.get_client().query_one(
        "SELECT count() AS rows, uniqExact(source_uri, chunk_idx) AS chunks, "
        "uniqExact(tail) AS tails, max(length(embedding)) AS width, "
        "countIf(arrayUniq(tail) = 1) AS flat_tails, min(spread) AS spread_low, "
        "max(spread) AS spread_high FROM (SELECT source_uri, chunk_idx, embedding, "
        "arrayMap(x -> toFloat32(x), arraySlice(embedding, {dims:UInt32} + 1)) AS tail, "
        "arrayReduce('stddevPop', tail) / arrayReduce('stddevPop', "
        "arrayMap(x -> toFloat32(x), arraySlice(embedding, 1, {dims:UInt32}))) AS spread "
        "FROM loom.chunk_ivf WHERE startsWith(org, {org:String}))",
        params,
    )
    off = await ch.get_client().query_one(
        "SELECT max(arrayMax(arrayMap((a, b) -> abs(toFloat32(a) - b), "
        "arraySlice(m.embedding, 1, {dims:UInt32}), "
        "arrayMap(x -> toFloat32(x) * v.scale, v.vector)))) AS head_off "
        "FROM loom.chunk_ivf AS m INNER JOIN {database:Identifier}.vectors AS v "
        "ON v.doc_key = toFixedString(substring(SHA256(m.source_uri), 1, 16), 16) "
        "AND v.chunk = m.chunk_idx WHERE startsWith(m.org, {org:String})",
        params,
    )
    assert found is not None and off is not None
    return {**found, **off}


async def test_the_suites_run_in_their_documented_order_on_one_load(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(load, "ORG", unique_org("ladder-suites"))
    # Slices trained from a few rows.
    monkeypatch.setattr(settings, "content_exhaustive_rows", 4)
    texts = await _load(shards, tmp_path)
    # The permissions suite places its mirror namespace in the ladder's org, beside the load
    # the migration suite reads next.
    await _permissions(shards, monkeypatch)
    await _migration(shards, monkeypatch, texts)
