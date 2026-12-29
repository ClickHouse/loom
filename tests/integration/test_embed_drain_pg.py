"""The embedding drain on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#the-embedding-drain): a
written document's queued chunks are rebuilt from its sealed segments, embedded and landed
under the digest the write computed, so the next write of the same text reuses them; the
namespace's count of chunks without a vector goes up with the write and back to 0 with the
drain, and the tokens sent are metered; a version deleted after it was queued is neither
opened nor sent, and its rows and count are taken back; the queue's reads are ranges of its
key, each org's newest chunks from below its last pick down to above a row, with every
model a chunk is queued under, leaving out the models they are told to and the parked rows,
and cost the rows they return; the queue file's refusal counts the rows a settle left; an
org's spend is its namespaces' tokens since the day began."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, embed_controls
from server.core.schema import content_migrate
from server.core.schema.journal import split_statements
from server.core.vectors.prefix import parse_prefix_label
from server.embedding.content import content_embedder
from server.knowledge.app import content_writer as cw
from server.knowledge.app import embed_drain, model_switch
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_metering, shard_writes
from server.knowledge.store import embed_queue as store
from server.knowledge.store.content_vectors import unembedded_metric
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = pytest.mark.asyncio

URI = "doc://handbook"
TEXTS = ("Leave is booked a week ahead. ", "Expenses are filed within a month.")


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        embed_drain._fair.clear()
        embed_drain._cannot.clear()
        embed_drain._spend.clear()
        yield found


def _write(
    entry: content_directory.Entry,
    over: Read | None = None,
    *,
    uri: str = URI,
    texts: tuple[str, ...] = TEXTS,
) -> Entry:
    """A document of a chunk each of `texts`, under one heading's context."""
    segments, at = [], 0
    for i, text in enumerate(texts):
        segments.append(Segment(i, len(texts), at, at + len(text), text))
        at += len(text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        over=over,
        segments=tuple(segments),
        contexts=("Handbook > Policies",) * len(texts),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256("".join(texts).encode()).hexdigest(),
    )


async def _namespace(label: str, shard: int) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", shard)


async def _count(entry: content_directory.Entry, table: str, version: int) -> int:
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await client.query_all(
        f"SELECT count() AS n FROM {table} WHERE org_id = {{org_id:UInt64}} "
        "AND ns_id = {ns_id:UInt64} AND content_version = {version:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "version": version},
    )
    return int(rows[0]["n"])


async def _metered(entry: content_directory.Entry, metric: str) -> int:
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await client.query_all(
        "SELECT sum(value) AS n FROM metering WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND metric = {metric:String}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "metric": metric},
    )
    return int(rows[0]["n"] or 0)


async def _live(entry: content_directory.Entry, uri: str = URI) -> tuple[int, int]:
    """The document's live version and its head's version."""
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    heads = await shard_writes.heads_of(client, entry.org_id, entry.ns_id, [doc_address(uri)])
    [head] = [h for h in heads if h.state == "live"]
    return head.content_version, head.head_version


async def _written(
    entry: content_directory.Entry,
    over: Read | None = None,
    *,
    uri: str = URI,
    texts: tuple[str, ...] = TEXTS,
) -> int:
    write = _write(entry, over, uri=uri, texts=texts)
    assert await cw.write(entry.org, entry.namespace, 0, [write]) == [None]
    return (await _live(entry, uri))[0]


async def test_a_written_chunk_lands_under_its_writes_digest_and_its_count_returns_to_0(
    shards: Shards,
) -> None:
    entry = await _namespace("drain-lands", shards.pooled[0])
    [model] = entry.models
    version = await _written(entry)
    assert await _count(entry, "embed_queue", version) == len(TEXTS)
    assert await _metered(entry, unembedded_metric(model)) == len(TEXTS)

    result = await embed_drain.drain([entry.shard_of_bucket(0)])
    assert (result.embedded, result.landed, result.dropped, result.ended) == (2, 2, 0, 0)
    assert await _count(entry, "embed_queue", version) == 0
    assert await _count(entry, "vectors", version) == len(TEXTS)
    assert await _count(entry, "vector_codes", version) == len(TEXTS)
    assert await _metered(entry, unembedded_metric(model)) == 0
    served = embed_drain._base(content_embedder(model)).model_name
    assert await _metered(entry, store.tokens_metric(served)) == result.tokens > 0

    # The same text written again reuses both vectors by their digest: the drain rebuilt
    # each chunk's input, context and all, as the write embedded it.
    head = await _live(entry)
    again = await _written(entry, Read(*head))
    assert again != version
    assert await _count(entry, "embed_queue", again) == 0
    assert await _count(entry, "vectors", again) == len(TEXTS)
    assert await _metered(entry, unembedded_metric(model)) == 0


async def test_a_version_deleted_after_it_was_queued_is_neither_opened_nor_sent(
    shards: Shards,
) -> None:
    entry = await _namespace("drain-ended", shards.pooled[0])
    [model] = entry.models
    version = await _written(entry)
    _, head_version = await _live(entry)
    delete = Entry(URI, Op.DELETE, over=Read(version, head_version), content_version=version)
    assert await cw.write(entry.org, entry.namespace, 0, [delete]) == [None]

    result = await embed_drain.drain([entry.shard_of_bucket(0)])
    assert (result.embedded, result.tokens, result.ended) == (0, 0, len(TEXTS))
    assert await _count(entry, "embed_queue", version) == 0
    assert await _count(entry, "vectors", version) == 0
    assert await _metered(entry, unembedded_metric(model)) == 0


async def _vectors(entry: content_directory.Entry, model: str) -> int:
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await client.query_all(
        "SELECT count() AS n FROM vectors WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND model = {model:String}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "model": model},
    )
    return int(rows[0]["n"])


async def test_a_namespace_with_no_writes_switches_model_through_the_drains_passes(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each pass steps the switching namespaces before it drains: the first queues the
    chunks the new space lacks, the drain embeds them, and the next flips the namespace and
    deletes the old space."""
    entry = await _namespace("drain-switch", shards.pooled[0])
    [old] = entry.models
    parsed = parse_prefix_label(old)
    assert parsed is not None
    new = f"prefix:{parsed[0] // 2}:{parsed[1]}"
    await _written(entry)
    shard = entry.shard_of_bucket(0)
    assert (await embed_drain.drain([shard])).landed == len(TEXTS)

    monkeypatch.setattr(settings, "content_embedding_model", new)
    assert [e.models for e in await model_switch.start_at_boot() if e.org == entry.org] == [
        (old, new)
    ]
    assert await model_switch.step_all() >= 1
    result = await embed_drain.drain([shard])
    assert (result.embedded, result.landed) == (len(TEXTS), len(TEXTS))
    assert await _vectors(entry, new) == len(TEXTS)
    assert await model_switch.step_all() >= 1
    [row] = await shards.fetch(
        "SELECT models, retired FROM loom.content_namespaces WHERE org = $1 AND namespace = $2",
        entry.org,
        entry.namespace,
    )
    assert (list(row["models"]), list(row["retired"])) == ([new], [])
    assert await _vectors(entry, old) == 0
    assert await _metered(entry, unembedded_metric(new)) == 0


async def test_an_org_past_its_daily_budget_waits_for_the_next_day(shards: Shards) -> None:
    entry = await _namespace("drain-budget", shards.pooled[0])
    embed_controls.set_controls(entry.org, embed_controls.Controls(daily_tokens=1))
    try:
        await _written(entry)
        shard = entry.shard_of_bucket(0)
        # Nothing spent at the first read: the batch passes the budget.
        assert (await embed_drain.drain([shard])).landed == len(TEXTS)
        # Its spend read from the org's shards again: it waits.
        embed_drain._spend.clear()
        texts = ("Travel is booked through the desk.",)
        version = await _written(entry, uri="doc://travel", texts=texts)
        assert (await embed_drain.drain([shard])).embedded == 0
        assert await _count(entry, "embed_queue", version) == 1
    finally:
        embed_controls.clear_controls(entry.org)


def _queued(org_id: int, org: str, doc: int, model: str, at: datetime) -> dict[str, Any]:
    return {
        "org_id": org_id,
        "ns_id": 1,
        "doc_key": doc.to_bytes(16, "big"),
        "content_version": 100 + doc,
        "chunk": 0,
        "model": model,
        "org": org,
        "namespace": "docs",
        "ins_time": at,
    }


def _docs(found: list[store.Queued]) -> list[tuple[int, tuple[str, ...]]]:
    return [(int.from_bytes(q.key[2], "big"), q.models) for q in found]


async def test_the_queue_reads_are_ranges_of_its_key_however_long_it_is(
    shards: Shards,
) -> None:
    """The next org with a queued chunk is the first row past the org before; an org's
    chunks are read newest first from below its last pick, a chunk's rows under every model
    it waits for together; a read below a pick deep in the queue reads a granule's rows, not
    the org's; a settle deletes the rows it names alone."""
    shard = shards.pooled[1]
    client = await content_directory.writer_client(shard)
    acme, globex = unique_org("q-acme"), unique_org("q-globex")
    base = 1 << 40
    t0 = datetime(2026, 1, 1)
    n = 100_000
    rows = [_queued(base + 1, acme, d, "a", t0 + timedelta(seconds=d)) for d in range(n)]
    # The newest document waits under a second model too, queued at the same time.
    rows.append(_queued(base + 1, acme, n - 1, "b", t0 + timedelta(seconds=n - 1)))
    rows.append(_queued(base + 2, globex, 0, "skipped", t0))
    await client.insert("embed_queue", rows)

    assert await store.next_org(client, base) == (base + 1, acme)
    assert await store.next_org(client, base + 1) == (base + 2, globex)
    assert await store.next_org(client, base + 2) is None
    newest, whole = await store.queued(client, base + 1, below=None, skip_models=[], rows=3)
    assert _docs(newest) == [(n - 1, ("a", "b")), (n - 2, ("a",))] and not whole
    assert [q.org for q in newest] == [acme, acme]
    below = newest[-1].cursor
    more, _ = await store.queued(client, base + 1, below=below, skip_models=[], rows=2)
    assert _docs(more) == [(n - 3, ("a",)), (n - 4, ("a",))]
    # A skipped model is left out; an org with nothing else queued reads as whole.
    [first], _ = await store.queued(client, base + 1, below=None, skip_models=["a"], rows=1)
    assert _docs([first]) == [(n - 1, ("b",))]
    assert await store.queued(client, base + 2, below=None, skip_models=["skipped"], rows=5) == (
        [],
        True,
    )

    # The read below a pick halfway down the org's rows reads the granule holding the pick
    # and the one before it (8,192 rows each, the table's granularity), not the org's.
    middle, _ = await store.queued(client, base + 1, below=None, skip_models=[], rows=n // 2)
    raw = ch_client_from_env(database=shards.databases[1])
    at, ns_id, doc_key, content_version, chunk, model = middle[-1].cursor
    params = {
        "org_id": base + 1,
        "skip_models": [],
        "rows": 2,
        "at": at,
        "ns_id": ns_id,
        "doc_key": doc_key,
        "content_version": content_version,
        "chunk": chunk,
        "model": model,
    }
    read = raw.query(store._QUEUED.format(below=store._BELOW, above=""), parameters=params)
    assert len(read.result_rows) == 2
    assert int(read.summary["read_rows"]) <= 2 * 8192
    # So does the probe for the next org.
    probe = raw.query(store._NEXT_ORG, parameters={"after": base})
    assert probe.result_rows[0][0] == base + 1
    assert int(probe.summary["read_rows"]) <= 2 * 8192

    # A read down to above a row stops there, whole once it reaches it, between two rows
    # too: a turn reads an org it drained again for the chunks queued since.
    floor = more[-1].newest
    above, whole = await store.queued(
        client, base + 1, below=None, above=floor, skip_models=[], rows=9
    )
    assert _docs(above) == [(n - 1, ("a", "b")), (n - 2, ("a",)), (n - 3, ("a",))] and whole
    between, whole = await store.queued(
        client, base + 1, below=newest[-1].cursor, above=floor, skip_models=[], rows=9
    )
    assert _docs(between) == [(n - 3, ("a",))] and whole

    # A settle deletes the rows it names, both of the newest chunk's, and no other.
    settled = [(t, *newest[0].key[2:], m) for t, m in newest[0].rows]
    await store.settle(client, base + 1, 1, settled)
    after, _ = await store.queued(client, base + 1, below=None, skip_models=[], rows=1)
    assert _docs(after) == [(n - 2, ("a",))]

    # A parked row is the same row again at queued time zero, every column kept, and no
    # read finds it: globex, whose only row it is, has no queued chunk.
    [lone], _ = await store.queued(client, base + 2, below=None, skip_models=[], rows=1)
    await store.park(client, base + 2, 1, [(t, *lone.key[2:], m) for t, m in lone.rows])
    assert await store.next_org(client, base + 1) is None
    assert await store.queued(client, base + 2, below=None, skip_models=[], rows=5) == ([], True)
    parked = raw.query(
        "SELECT org, namespace, model, toUnixTimestamp64Milli(ins_time) FROM embed_queue "
        "WHERE org_id = {org_id:UInt64}",
        parameters={"org_id": base + 2},
    )
    assert parked.result_rows == [(globex, "docs", "skipped", 0)]


async def test_the_queue_files_refusal_counts_rows_a_drained_queue_still_holds(
    shards: Shards,
) -> None:
    """`015_embed_queue_by_time.sql` refuses a shard whose queue holds a row, and not one
    whose rows the drain's settles deleted, which `system.tables.total_rows` still counts
    until a merge drops them."""
    client = await content_directory.writer_client(shards.pooled[1])
    [file] = [f for f in content_migrate.migration_files() if f.name.endswith("_by_time.sql")]
    [refusal] = [s for s in split_statements(file.read_text()) if s.startswith("SELECT throwIf")]
    org_id = (1 << 40) + 9
    row = _queued(org_id, unique_org("q-refuse"), 1, "m", datetime(2026, 1, 1))
    await client.insert("embed_queue", [row])
    with pytest.raises(Exception, match="embed_queue holds rows"):
        await client.query_all(refusal, {})
    [queued], _ = await store.queued(client, org_id, below=None, skip_models=[], rows=1)
    await store.settle(client, org_id, 1, [(t, *queued.key[2:], m) for t, m in queued.rows])
    [counted] = await client.query_all(
        "SELECT total_rows FROM system.tables "
        "WHERE database = currentDatabase() AND name = 'embed_queue'",
        {},
    )
    assert int(counted["total_rows"]) == 1
    await client.query_all(refusal, {})


async def test_an_orgs_spend_is_its_namespaces_tokens_since_the_day_began(
    shards: Shards,
) -> None:
    client = await content_directory.writer_client(shards.pooled[1])
    org = unique_org("q-spend")
    org_id = (1 << 40) + 7
    today = datetime(2026, 3, 2)

    def tokens(ns_id: int, hour: datetime, value: int) -> dict[str, Any]:
        return content_metering.row(
            org_id, ns_id, org, "docs", store.tokens_metric("m"), value, hour=hour
        )

    await store.meter(
        client,
        [
            tokens(1, today + timedelta(hours=3), 5),
            tokens(1, today - timedelta(hours=1), 100),
            tokens(2, today + timedelta(hours=4), 7),
            tokens(3, today + timedelta(hours=4), 1000),
            content_metering.count_row(org_id, 1, org, "docs", unembedded_metric("m"), 9),
        ],
    )
    assert await store.spent(client, org_id, [1, 2], today.replace(tzinfo=UTC)) == 12
