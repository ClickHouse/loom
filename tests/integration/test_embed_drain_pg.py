"""The embedding drain on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#the-embedding-drain): a
written document's queued chunks are rebuilt from its sealed segments, embedded and landed
under the digest the write computed, so the next write of the same text reuses them; the
namespace's count of chunks without a vector goes up with the write and back to 0 with the
drain, and the tokens sent are metered; a version deleted after it was queued is neither
opened nor sent, and its rows and count are taken back; the queue's reads take each org's
newest chunks, from the org after the one served last, with every model a chunk is queued
under, leaving out the orgs and models they are told to."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, embed_controls
from server.core.vectors.prefix import parse_prefix_label
from server.embedding.content import content_embedder
from server.knowledge.app import content_writer as cw
from server.knowledge.app import embed_drain, model_switch
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import embed_queue as store
from server.knowledge.store import shard_writes
from server.knowledge.store.content_vectors import unembedded_metric
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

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
        "ins_time": at.replace(tzinfo=None),
    }


async def test_the_queue_reads_take_each_orgs_newest_chunks_with_every_model_they_wait_for(
    shards: Shards,
) -> None:
    client = await content_directory.writer_client(shards.pooled[1])
    acme, globex, initech = (unique_org(n) for n in ("q-acme", "q-globex", "q-initech"))
    base = 1 << 40
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    await client.insert(
        "embed_queue",
        [
            # Acme: document 1 queued under two models at different times, document 2
            # between them, document 3 oldest.
            _queued(base + 1, acme, 1, "a", t0 + timedelta(minutes=1)),
            _queued(base + 1, acme, 1, "b", t0 + timedelta(minutes=5)),
            _queued(base + 1, acme, 2, "a", t0 + timedelta(minutes=3)),
            _queued(base + 1, acme, 3, "a", t0),
            _queued(base + 2, globex, 4, "a", t0),
            _queued(base + 3, initech, 5, "skipped", t0),
        ],
    )
    orgs = await store.queued_orgs(
        client, refused=[], skip_models=["skipped"], after=base + 1, limit=5
    )
    # From the org after acme, then from the first; initech's only model is skipped.
    assert orgs == [base + 2, base + 1]
    assert await store.queued_orgs(
        client, refused=[globex], skip_models=["skipped"], after=base + 1, limit=5
    ) == [base + 1]
    assert await store.queued_orgs(client, refused=[], skip_models=[], after=0, limit=2) == [
        base + 1,
        base + 2,
    ]
    newest = await store.queued(client, base + 1, skip_models=["skipped"], limit=2)
    assert [(int.from_bytes(q.key[2], "big"), q.models) for q in newest] == [
        (1, ("a", "b")),
        (2, ("a",)),
    ]
    assert [q.org for q in newest] == [acme, acme]
    assert newest[0].queued_at.replace(tzinfo=None) == datetime(2026, 1, 1, 0, 5)
    # A skipped model is left out of the chunk's models.
    [first] = await store.queued(client, base + 1, skip_models=["b"], limit=1)
    assert int.from_bytes(first.key[2], "big") == 2 and first.models == ("a",)
