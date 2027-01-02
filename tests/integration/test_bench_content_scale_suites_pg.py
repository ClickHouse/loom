"""Rung H1's suites on the services a run kept (`bench/content_scale_suites.py`), here the
test's own Postgres and content shards (LOOM_PG_DSN, LOOM_CH_*), run in the order
docs/benchmarks/running.md runs them on one load, each writing the section its gate line
reads with every check measured. The permissions suite: a mirrored Drive source's copies
written into a mirror namespace of the ladder's org, one in ten shared anew upstream and
drained through the server's drain from the stub change list; an expired token and a new
sequence each refusing the newly granted reader until a listing that started after them
completed, and the feed resuming from that listing's cursor. The migration suite, after it
on the same org: the load's documents, as its deal names them past a line with no text, a
document the run's erasure leg deleted and two the load recorded as not landed whole,
written into main's tables with every kind of the fixture and the writer's author kind, on a
Postgres directory of its own, with the vectors the load landed copied inside ClickHouse, a
batch whose publication failed after its commit counted and delivered before the copy, then
the cutover's run: the copy into a content database of its own, its slices trained and every
live vector coded, each step's rows copied, the writer service's backup and step 9; with no
hold, the steps that copy the holds' rows failing as not measured; refused past a hundred
thousandth of the load's documents recorded, and stopped at the batch of a document the load
lost and did not record."""

from __future__ import annotations

import json
from argparse import Namespace
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_loaders as loaders
from bench import content_scale_main as cm
from bench import content_scale_suites as suites
from server.clients import clickhouse_cloud
from server.core import ch, content_directory, pg, shard_replaced_tables
from server.core.vectors.prefix import parse_prefix_label
from server.knowledge.app import access_scope, content_cutover_run
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import documents as documents_repo
from server.settings import settings
from tests.integration._content_shards import Shards, _org_ids_apart, writer_shards
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit._content_scale import generator_batches

pytestmark = pytest.mark.asyncio

# The corpus's documents the migration suite writes: all but one of those the run left.
DOCUMENTS = 4 * len(load.DEAL) - 5
# A line of the corpus whose document has no text: the load skips it.
EMPTY = 9
# A document of the window the run's erasure leg deleted: the fixture writes the next one.
GONE = 16
# Documents of the window the load recorded as not landed whole: one the writer refused,
# with no live version, and one that lost a vector. The fixture writes past them too.
REFUSED, DROPPED = 20, 25
# The fixture's shares on an org this small, so each kind falls on documents apart.
SHARES = {
    "superseded": (10, 1),
    "deleted": (10, 2),
    "guarded": (10, 3),
    "upload": (10, 4),
    "held": (10, 5),
}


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
    """A small load of the ladder's org on its shard, and the corpus file it loaded, with
    the load's deal of it and the run's results beside it (`h1.deal`, `h1.json`), as a run
    whose load did not land `REFUSED` and `DROPPED` whole and whose erasure leg deleted
    `GONE` leaves them."""
    entries = await hosted.placed(shards.pooled[:1])
    spec = corpus.Spec(seed=5, dims=load.width(entries[hosted.FIXED]), topics=4, words=30)
    total = 4 * len(load.DEAL)
    source = hosted.generator_source(spec, 2)
    run_args = Namespace(rung="H1", in_flight=2, neighbour_documents=0)
    h1 = hosted.Run(
        run_args,
        entries,
        hosted.layouts(total),
        source,
        exhaustive_rows=settings.content_exhaustive_rows,
    )
    async with load.writing():
        await hosted.load_corpus(h1, generator_batches(spec, total, total // 2), [], _no_mark)
        for i in (GONE, REFUSED):
            assert await load.end_versions(entries[load.namespace_of(i)], {corpus.uri_of(i)})
    entry = entries[load.namespace_of(DROPPED)]
    shard = await content_directory.writer_client(shards.pooled[0])
    await shard.execute(
        "DELETE FROM vectors WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key = {k:FixedString(16)} AND chunk = 0",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address(corpus.uri_of(DROPPED))},
    )
    texts = tmp_path / "corpus.jsonl"
    lines = [
        {"text": f"document {i} holds these words " * 8, "path": f"d/{i}"} for i in range(total)
    ]
    lines[EMPTY]["text"] = ""
    texts.write_text("".join(json.dumps(line) + "\n" for line in lines))
    folder = tmp_path / "h1.deal"
    folder.mkdir()
    dealt = loaders.deal_texts(texts, -1, total - 1, entries, folder, 0)
    sizes = [[ns, b, n] for (ns, b), n in sorted(dealt.sizes.items())]
    results = {
        "deal": {"corpus": "real", "sizes": sizes},
        "loaded": {
            "left_out": 0,
            "unlanded": {"refused": [REFUSED], "vectors_dropped": [DROPPED]},
        },
        hosted.ERASURE_ENDS: {"superseded": [], "deleted": [GONE]},
    }
    (tmp_path / "h1.json").write_text(json.dumps(results))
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


async def _migration(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, texts: Path, *, held: bool = True
) -> dict[str, Any]:
    """The migration suite's section, on a Postgres directory and a content database of its
    own; with `held` False, its fixture left without holds and erasures."""
    # The suite's Postgres directory of its own; the load's shard stays where it is.
    await pg.close_pool()
    content_directory.clear()
    database = f"{shards.databases[0]}_migration{'' if held else '_unheld'}"
    args = Namespace(documents=DOCUMENTS, texts=str(texts), database=database)
    args.results, args.deal_dir = str(texts.parent / "h1.json"), ""
    args.batch, args.in_flight, args.processes, args.cloud_service = 7, 2, 1, "svc-writer"
    # A migrated directory, whose boot steps passed, so the user erasures' steps run.
    async with own_database(steps_passed=True) as dsn:
        await _org_ids_apart(dsn)
        try:
            with monkeypatch.context() as own:
                own.setattr(settings, "pg_dsn", dsn)
                if not held:
                    own.setattr(suites, "hold_and_erase", _no_holds)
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
    return section


async def _no_holds(org: str, written: Any) -> int:
    return 0


async def _backups(service: str) -> list[clickhouse_cloud.Backup]:
    """The writer service's backups: one done, started now, after the copy ended."""
    assert service == "svc-writer"
    return [clickhouse_cloud.Backup("b-1", "done", datetime.now(UTC))]


async def _migrated(shards: Shards, monkeypatch: pytest.MonkeyPatch, texts: Path) -> None:
    monkeypatch.setattr(clickhouse_cloud, "backups", _backups)
    # Every fixture kind on a small org.
    monkeypatch.setattr(cm, "SHARES", SHARES)
    vectors: dict[str, Any] = {}
    finish = content_cutover_run.finish

    async def read_then_finish() -> None:
        # Main's vector copy as the copy read it, before step 9 deletes it.
        vectors.update(await _main_vectors(shards.databases[0]))
        await finish()

    monkeypatch.setattr(content_cutover_run, "finish", read_then_finish)
    publish = documents_repo.publish
    failed: list[int] = []

    async def fail_once(rows: Any, **kw: Any) -> None:
        # The writer's first publication fails after its commit, as one past its lease does.
        if not failed:
            failed.append(len(rows))
            raise ConnectionError("the lease ended")
        await publish(rows, **kw)

    monkeypatch.setattr(documents_repo, "publish", fail_once)
    truncated: list[str] = []

    async def truncate(table: str) -> None:
        # Step 9 empties main's guarded tables, which other tests share here.
        truncated.append(table)

    monkeypatch.setattr(cutover_store, "truncate", truncate)
    section = await _migration(shards, monkeypatch, texts)

    assert section["documents"] == DOCUMENTS
    # The documents the run left out, counted by cause, are not written; the one past them
    # that ends the window is.
    assert section["skipped"] == {"refused": 1, "vectors_dropped": 1, "deleted": 1}
    assert not {corpus.uri_of(i) for i in (GONE, REFUSED, DROPPED)} & set(vectors["uris"])
    assert corpus.uri_of(4 * len(load.DEAL) - 2) in vectors["uris"]
    assert section["namespaces"] == len(load.NAMESPACES)
    assert section["chunks"] > section["live_chunks"] >= DOCUMENTS - section["shares"]["deleted"]
    assert 0 < section["hours"] < gates.MIGRATION_HOURS
    assert section["backup_s"] >= 0 and section["drop_s"] > 0
    assert section["publication_pending"] == failed[0] > 0
    assert section["delivery_s"] > 0
    assert section["trained"] >= 1
    assert section["codes_written"] == section["live_chunks"]
    shares = section["shares"]
    assert all(shares[kind] > 0 for kind in SHARES), shares
    assert shares["source_held"] > 0
    assert shares["erasures"] > 0 and shares["waiting"] >= shares["erasures"]
    copied = section["copied"]
    assert tuple(copied) == gates.MIGRATION_COPIED
    assert all(n > 0 for n in copied.values()), copied
    assert copied["documents"] == DOCUMENTS
    # Each document's head, a deleted one's included, and each retained superseded version.
    assert copied["versions"] == DOCUMENTS + shares["superseded"]
    assert copied["codes"] == section["live_chunks"]
    assert copied["originals"] == shares["upload"]
    line = gates.migration({"migration": section}, gates.Model())
    assert line.verdict == "pass" and _unmeasured(line) == []
    # Main held each chunk's landed vector once, then noise of the vector's spread to the
    # served width: a draw of its own for each coordinate and each chunk.
    assert vectors["rows"] == vectors["tails"] == section["chunks"]
    assert vectors["width"] == settings.embedding_dim
    assert vectors["head_off"] < 1e-2
    assert vectors["flat_tails"] == 0
    assert 0.9 < vectors["spread_low"] <= vectors["spread_high"] < 1.1
    # Every row of the fixture's documents as a served write stores it: the writer's kind.
    assert vectors["author_kinds"] == ["agent"]
    assert sorted(truncated) == sorted(shard_replaced_tables.GUARDED)

    # With no hold, the steps that copy the holds' rows copy none: not measured.
    section = await _migration(shards, monkeypatch, texts, held=False)
    line = gates.migration({"migration": section}, gates.Model())
    assert line.verdict == "fail"
    assert _unmeasured(line) == ["held_keys copied", "hold_waits copied"]

    # Two of the load's 39 documents recorded are more than a hundred thousandth of them:
    # the suite is refused before it starts.
    results = json.loads((texts.parent / "h1.json").read_text())
    kept = {"writer": shards.writer, "search": shards.search, "database": shards.databases[0]}
    ran = {"kept": {**kept, "services": {"svc-writer": 1.0}, "at": 0.0}, "spend_cap": {"usd": 1e9}}
    refused = texts.parent / "refused.json"
    refused.write_text(json.dumps({**results, **ran}))
    args = Namespace(name="migration", results=str(refused), texts=str(texts), hours=1.0)
    args.spend_file, args.cloud_service = None, "svc-writer"
    assert suites.refusal(args) == (
        "the run's load recorded 2 of its 39 documents as not landed whole (1 refused, 1 "
        "vectors_dropped), more than the 0 its gate allows"
    )
    # A document the load lost and did not record stops the suite at its batch.
    results["loaded"]["unlanded"]["vectors_dropped"] = []
    (texts.parent / "h1.json").write_text(json.dumps(results))
    with pytest.raises(RuntimeError, match=f"did not land line {DROPPED + 1} of --texts whole"):
        await _migration(shards, monkeypatch, texts)


async def _main_vectors(database: str) -> dict[str, Any]:
    """What main's vector copy holds of the migration's org: its rows and distinct tails
    past the leading coordinates, their width, the largest gap between a row's leading
    coordinates and the vector the load landed of its chunk on the ladder's shard
    `database` (its last chunk's for a chunk past them), the rows whose tail holds one
    value, and the lowest and highest ratio of a row's tail's spread to its leading
    coordinates'; the author kinds main's document and chunk rows of the org store, and the
    addresses of its documents."""
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None
    dims = parsed[0]
    params = {"org": f"{load.ORG}-migration-", "dims": dims, "database": database}
    found = await ch.get_client().query_one(
        "SELECT count() AS rows, uniqExact(tail) AS tails, max(length(embedding)) AS width, "
        "countIf(arrayUniq(tail) = 1) AS flat_tails, min(spread) AS spread_low, "
        "max(spread) AS spread_high FROM (SELECT embedding, "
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
        "FROM (SELECT embedding, toFixedString(substring(SHA256(source_uri), 1, 16), 16) "
        "AS doc_key, chunk_idx FROM loom.chunk_ivf WHERE startsWith(org, {org:String})) AS m "
        "INNER JOIN (SELECT doc_key, max(chunk) AS last FROM {database:Identifier}.vectors "
        "GROUP BY doc_key) AS l ON l.doc_key = m.doc_key "
        "INNER JOIN {database:Identifier}.vectors AS v "
        "ON v.doc_key = m.doc_key AND v.chunk = least(m.chunk_idx, l.last)",
        params,
    )
    kinds = await ch.get_client().query_one(
        "SELECT arraySort(groupUniqArray(author_kind)) AS author_kinds FROM ("
        "SELECT author_kind FROM loom.documents WHERE startsWith(org, {org:String}) "
        "UNION ALL SELECT author_kind FROM loom.chunks WHERE startsWith(org, {org:String}))",
        params,
    )
    uris = await ch.get_client().query_one(
        "SELECT groupUniqArray(source_uri) AS uris FROM loom.documents "
        "WHERE startsWith(org, {org:String})",
        params,
    )
    assert found is not None and off is not None and kinds is not None and uris is not None
    return {**found, **off, **kinds, **uris}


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
    await _migrated(shards, monkeypatch, texts)
