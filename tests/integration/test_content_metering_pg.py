"""Content namespaces' `metering` rows and the writer's quotas on a Postgres database and
content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*), two orgs on one pooled shard
(docs/architecture/content-shards.md#metering, #quotas): the writers' batches meter each
namespace's live documents and written bytes, which a recount brings back to the live heads
after a delta counted twice, and write no `loom.org_usage_counts` row; the recount brings a
count of chunks without a vector whose documents were deleted back to the live chunks; the
metering worker's stored bytes add up to the shard's parts and its search CPU to the query
log by quota key, split over the namespaces a statement names by their chunks; and an org at
its documents limit is refused before any insert, by what its batches committed since the
last read and by the next read, while a deletion is admitted."""

from __future__ import annotations

import asyncio
import hashlib
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, embed_controls, org_quota, pg
from server.knowledge.app import (
    content_capacity,
    content_metering,
    content_quotas,
    content_recount,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_metering as store
from server.knowledge.store import content_postings as postings_store
from server.knowledge.store import shard_writes
from server.knowledge.store.content_vectors import unembedded_metric
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

_SETTLE_S = 0.5


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", _SETTLE_S)
        content_quotas._orgs.clear()
        org_quota.reset()
        try:
            yield found
        finally:
            content_quotas._orgs.clear()
            org_quota.reset()


def _write(entry: content_directory.Entry, uri: str, text: str, **extra: Any) -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        **extra,
    )


async def _delete(entry: content_directory.Entry, uri: str) -> Entry:
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    [head] = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, [doc_address(uri)])
    return Entry(
        uri,
        Op.DELETE,
        over=Read(head.content_version, head.head_version),
        content_version=head.content_version,
    )


async def _sums(entry: content_directory.Entry) -> dict[str, int]:
    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await c.query_all(
        "SELECT metric, sum(value) AS n FROM metering WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} GROUP BY metric",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return {str(r["metric"]): int(r["n"]) for r in rows}


async def _live(entry: content_directory.Entry) -> int:
    c = await content_directory.writer_client(entry.shard_of_bucket(0))
    return (await postings_store.documents(c, entry.org_id, entry.ns_id)).found


async def _place(shards: Shards, label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", shards.pooled[0])


async def test_batches_meter_documents_and_bytes_and_the_recount_corrects_a_double_count(
    shards: Shards,
) -> None:
    a, b = await _place(shards, "cm-docs-a"), await _place(shards, "cm-docs-b")
    texts = ["quarterly numbers went up", "naïve forecast", "third"]
    for i, text in enumerate(texts):
        assert await cw.write(a.org, a.namespace, 0, [_write(a, f"doc://{i}", text)]) == [None]
    assert await cw.write(b.org, b.namespace, 0, [_write(b, "doc://b", "other org")]) == [None]
    assert await cw.write(a.org, a.namespace, 0, [await _delete(a, "doc://1")]) == [None]
    found = await _sums(a)
    written = sum(len(t.encode()) for t in texts)
    assert (
        (found[cm.DOCUMENTS], found[cm.WRITTEN_BYTES]) == (2, written) == (await _live(a), written)
    )
    assert (await _sums(b))[cm.DOCUMENTS] == 1
    # The quota read of each org sums its own namespaces alone.
    hour = store.this_hour()
    assert (await content_quotas.read(a.org, hour)).documents == 2
    assert (await content_quotas.read(b.org, hour)).documents == 1
    # Content namespaces count nothing in Postgres.
    counted = await pg.fetch(
        "SELECT org FROM loom.org_usage_counts WHERE org = ANY($1::text[])", [a.org, b.org]
    )
    assert counted == []
    # A delta inserted twice, as a retry past the deduplication window, is corrected by the
    # recount of the namespace the delete marked.
    c = await content_directory.writer_client(a.shard_of_bucket(0))
    row = store.count_row(a.org_id, a.ns_id, a.org, a.namespace, cm.DOCUMENTS, 1)
    await store.insert(c, [row], "it-retried-past-the-window")
    assert (await _sums(a))[cm.DOCUMENTS] == 3
    await asyncio.sleep(2 * _SETTLE_S)
    result = await content_recount.recount([shards.pooled[0]])
    assert result.counted >= 1 and result.recounted >= 1
    assert (await _sums(a))[cm.DOCUMENTS] == 2 == await _live(a)
    assert (await _sums(b))[cm.DOCUMENTS] == 1


async def test_the_recount_drops_the_count_of_unembedded_chunks_whose_documents_ended(
    shards: Shards,
) -> None:
    """A document outside its org's embedding cap queues nothing and counts its chunk; once
    deleted, no drain takes it off, and the recount brings the count to the live chunks."""
    a = await _place(shards, "cm-unembedded")
    model = a.models[0]
    old = datetime(2020, 1, 1, tzinfo=UTC)
    embed_controls.set_controls(a.org, embed_controls.Controls(window_days=30))
    try:
        for uri in ("doc://old-1", "doc://old-2"):
            entry = _write(a, uri, "an old document", changed_at=old)
            assert await cw.write(a.org, a.namespace, 0, [entry]) == [None]
        assert (await _sums(a))[unembedded_metric(model)] == 2
        assert await cw.write(a.org, a.namespace, 0, [await _delete(a, "doc://old-1")]) == [None]
        assert (await _sums(a))[unembedded_metric(model)] == 2
        await asyncio.sleep(2 * _SETTLE_S)
        result = await content_recount.recount([shards.pooled[0]])
        assert result.counted >= 1
        assert (await _sums(a))[unembedded_metric(model)] == 1
    finally:
        embed_controls.clear_controls(a.org)


async def _parts_bytes(c: ch.ContentShardClient, tables: list[str]) -> int:
    """The bytes on disk of `tables`' active parts but `metering`'s newest, the insert of
    the stored bytes after their read: with merges stopped, what that read found."""
    [row] = await c.query_all(
        "SELECT sum(bytes_on_disk) - (SELECT argMax(bytes_on_disk, max_block_number) "
        "FROM system.parts WHERE database = currentDatabase() AND table = 'metering' "
        "AND active) AS b FROM system.parts WHERE database = currentDatabase() "
        "AND active AND table IN {tables:Array(String)}",
        {"tables": tables},
    )
    return int(row["b"])


async def test_the_worker_meters_stored_bytes_and_search_cpu_per_org_and_namespace(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = shards.pooled[0]
    a, b = await _place(shards, "cm-meter-a"), await _place(shards, "cm-meter-b")
    a2 = await directory_cases.place(a.org, "notes", shard)
    for entry, n in ((a, 6), (a2, 2), (b, 3)):
        docs = [_write(entry, f"doc://{i}", f"text number {i} " * 20) for i in range(n)]
        assert await cw.write(entry.org, entry.namespace, 0, docs) == [None] * n
    c = await content_directory.writer_client(shard)
    await c.execute("SYSTEM STOP MERGES")
    try:
        # Statements of each org on the search service, tagged with the namespaces read.
        search = await content_directory.search_client(shard)
        sql = "SELECT count() AS n FROM segments WHERE org_id = {org_id:UInt64}"
        for entry, ns_ids in ((a, [a.ns_id, a2.ns_id]), (a, [a2.ns_id]), (b, [b.ns_id]), (a, [])):
            ch.set_quota_key(f"{entry.org}:it-subject")
            with ch.query_tag("knowledge.search it_req"), ch.namespaces_tag(ns_ids):
                await search.query_all(sql, {"org_id": entry.org_id})
        ch.set_quota_key("")
        await c.execute("SYSTEM FLUSH LOGS query_log")
        monkeypatch.setattr(settings, "content_metering_log_lag_seconds", 0)
        monkeypatch.setattr(settings, "content_metering_backfill_hours", 1)
        later = datetime.now(UTC) + timedelta(hours=1)
        monkeypatch.setattr(content_metering, "utc_now", lambda: later)
        result = await content_metering.meter([shard])
        assert (result.stored_hours, result.search_hours) == (1, 1)
        parts = await _parts_bytes(c, await store.tables(c))
    finally:
        await c.execute("SYSTEM START MERGES")
    rows = await c.query_all(
        "SELECT org_id, ns_id, metric, sum(value) AS n FROM metering "
        "WHERE org_id IN {orgs:Array(UInt64)} GROUP BY org_id, ns_id, metric",
        {"orgs": [a.org_id, b.org_id]},
    )
    # One row a namespace, its bytes in every table summed; the hour's marker rows, in no
    # namespace, are the rest.
    stored = {
        (int(r["org_id"]), int(r["ns_id"])): int(r["n"])
        for r in rows
        if r["metric"] == cm.STORED_BYTES
    }
    assert set(stored) == {(a.org_id, a.ns_id), (a.org_id, a2.ns_id), (b.org_id, b.ns_id)}
    assert 0.95 * parts <= sum(stored.values()) <= parts
    cpu = {
        (int(r["org_id"]), int(r["ns_id"])): int(r["n"])
        for r in rows
        if r["metric"] == cm.SEARCH_CPU
    }
    # The hour the worker metered, as the query log holds it.
    hour = later.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    db = (await content_directory.get_shard(shard)).database
    logged = await search.query_all(
        "SELECT splitByChar(':', quota_key)[1] AS org, "
        "extract(log_comment, '(?:^| )ns=([0-9,]+)') AS ns, "
        "toInt64(sum(ProfileEvents['UserTimeMicroseconds'] "
        "+ ProfileEvents['SystemTimeMicroseconds'])) AS cpu FROM system.query_log "
        "WHERE event_time >= toDateTime({lo:UInt32}) AND event_time < toDateTime({hi:UInt32}) "
        "AND type != 'QueryStart' AND query_kind = 'Select' "
        "AND has(databases, {db:String}) AND quota_key != '' GROUP BY org, ns",
        {"db": db, "lo": int(hour.timestamp()), "hi": int(hour.timestamp()) + 3600},
    )
    # Each statement's CPU to the namespaces of its org it names, all of it to one and by
    # chunks over several (6 to 2), or by chunks over every one of them when it names none.
    chunks = {a.ns_id: 6, a2.ns_id: 2, b.ns_id: 3}
    org_ids = {a.org: a.org_id, b.org: b.org_id}
    mine = {a.org_id: [a.ns_id, a2.ns_id], b.org_id: [b.ns_id]}
    want: dict[tuple[int, int], int] = defaultdict(int)
    for r in logged:
        org_id = org_ids[str(r["org"])]
        named = [n for n in cm.named_namespaces(str(r["ns"])) if n in mine[org_id]]
        weights = {n: chunks[n] for n in named or mine[org_id]}
        for ns_id, part in cm.split(int(r["cpu"]), weights).items():
            want[(org_id, ns_id)] += part
    assert {str(r["ns"]) for r in logged} == {
        f"{a.ns_id},{a2.ns_id}",
        f"{a2.ns_id}",
        f"{b.ns_id}",
        "",
    }
    assert cpu == {k: n for k, n in want.items() if n > 0}
    # Each namespace's chunks, one a document here, and the org's sum of them.
    assert {
        (int(r["org_id"]), int(r["ns_id"])): int(r["n"]) for r in rows if r["metric"] == cm.CHUNKS
    } == {(a.org_id, a.ns_id): 6, (a.org_id, a2.ns_id): 2, (b.org_id, b.ns_id): 3}
    assert await store.namespace_chunks(c) == {
        (a.org, a.namespace): 6,
        (a.org, a2.namespace): 2,
        (b.org, b.namespace): 3,
    }
    # The shard's totals on its row: every table's bytes, the namespaces' among them, each
    # rounded; the text written in the hour before; the hour's search CPU.
    load = (await content_directory.loads())[shard]
    assert sum(stored.values()) <= load.stored_bytes <= 1.01 * parts
    written = sum(len(f"text number {i} ".encode()) * 20 for n in (6, 2, 3) for i in range(n))
    assert (load.written_bytes, load.search_cpu_us) == (written, sum(cpu.values()))
    # An org past a tenth of a shard's chunks on a pooled shard is due dedicated shards;
    # every shard is far under its target.
    monkeypatch.setattr(settings, "content_shard_chunks", 50)
    found = await content_capacity.status()
    assert (
        found.dedicated_chunks,
        found.due,
        found.spread,
        found.pooled_full,
        found.full,
        found.stale,
        found.unread,
    ) == (5, [content_capacity.OrgChunks(a.org, 8, 8)], [], False, [], [], [])
    assert {s.shard: s.load for s in found.shards}[shard] == load
    # A namespace with more chunks on one shard than a shard holds spreads over shards.
    monkeypatch.setattr(settings, "content_shard_chunks", 5)
    found = await content_capacity.status()
    assert found.spread == [content_capacity.NamespaceChunks(a.org, a.namespace, shard, 6)]
    # A second pass in the same hour meters nothing again.
    again = await content_metering.meter([shard])
    assert (again.stored_hours, again.search_hours) == (0, 0)


async def test_an_org_at_its_documents_limit_is_refused_before_any_insert(
    shards: Shards,
) -> None:
    """The writer checks the usage its bucket's start read plus what its batches committed
    since: a write past the limit is refused before any insert, a deletion gives its
    document back, and the next read, once due, counts the shard's rows."""
    a = await _place(shards, "cm-quota")
    org_quota.set_limit(a.org, org_quota.DOCUMENTS, 2)
    for i in range(2):
        assert await cw.write(a.org, a.namespace, 0, [_write(a, f"doc://{i}", "text")]) == [None]
    before = await _sums(a)
    third = _write(a, "doc://2", "text")
    assert await cw.write(a.org, a.namespace, 0, [third]) == [Refusal.QUOTA_DOCUMENTS]
    assert await _sums(a) == before and await _live(a) == 2
    assert await cw.write(a.org, a.namespace, 0, [await _delete(a, "doc://0")]) == [None]
    assert await cw.write(a.org, a.namespace, 0, [third]) == [None]
    # The batch that finds the next read due starts it and checks what it holds.
    state = content_quotas._of(a.org)
    state.due = 0.0
    fourth = _write(a, "doc://3", "text")
    assert await cw.write(a.org, a.namespace, 0, [fourth]) == [Refusal.QUOTA_DOCUMENTS]
    assert state.reading is not None
    await state.reading
    assert state.usage is not None and state.usage.documents == 2 == await _live(a)
