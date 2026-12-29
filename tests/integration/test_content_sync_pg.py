"""The sync of sources in content namespaces on a Postgres database and content shards of
the test's own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#backpressure):
which namespaces are content namespaces; the backlog read sums the rows the drain settled
from the minute after its oldest queued row, and counts only the rows under each namespace's
serving model, not a switch's backfill or a parked row, or, while this process cannot embed
that model, the rows the writer queued under the model a switch moves to, which the drain
meters as it settles them, while the writes that waited for that switch are queued anew at
its step's time; with the embedder down, an org's queued chunks are an unbounded backlog
that pauses its turns once the drain had a pass to reach them, and stay queued, then drain
once it answers, and the rows settled before a new backlog count for none of it; an org's
turn slots, held by a killed holder, free when their leases lapse, while another org's turns
go on."""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, leases
from server.core.datetimes import to_naive_utc, utc_now
from server.core.errors import ProviderUnavailableError
from server.embedding.content import content_embedder
from server.knowledge.app import content_sync, embed_drain, model_switch
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_backpressure as bp
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_metering, content_vectors
from server.knowledge.store import embed_queue as store
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

TEXTS = ("Leave is booked a week ahead. ", "Expenses are filed within a month.")


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        embed_drain._fair.clear()
        embed_drain._cannot.clear()
        embed_drain._spend.clear()
        yield found


async def _write(entry: content_directory.Entry, uri: str) -> None:
    segments, at = [], 0
    for i, text in enumerate(TEXTS):
        segments.append(Segment(i, len(TEXTS), at, at + len(text), text))
        at += len(text)
    write = Entry(
        source_uri=uri,
        op=Op.WRITE,
        segments=tuple(segments),
        contexts=("Handbook > Policies",) * len(TEXTS),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256("".join(TEXTS).encode()).hexdigest(),
    )
    assert await cw.write(entry.org, entry.namespace, 0, [write]) == [None]


async def _serve(
    shards: Shards, entry: content_directory.Entry, models: list[str]
) -> content_directory.Entry:
    """The namespace's directory row, pointed at `models` (the serving one first)."""
    await shards.fetch(
        "UPDATE loom.content_namespaces SET models = $3 WHERE org = $1 AND namespace = $2",
        entry.org,
        entry.namespace,
        models,
    )
    content_directory.forget(entry.org)
    return (await content_directory.resolve(entry.org, [entry.namespace])).placed[entry.namespace]


async def _queued(entry: content_directory.Entry) -> int:
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await client.query_all(
        "SELECT count() AS n FROM embed_queue WHERE org_id = {org_id:UInt64}",
        {"org_id": entry.org_id},
    )
    return int(rows[0]["n"])


async def _settled(entry: content_directory.Entry) -> dict[datetime, int]:
    """The namespace's settled queue rows by the minute they were metered in."""
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await client.query_all(
        "SELECT hour, sum(value) AS n FROM metering WHERE org_id = {org_id:UInt64}"
        " AND ns_id = {ns_id:UInt64} AND metric = {metric:String} GROUP BY hour",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "metric": store.SETTLED_METRIC},
    )
    return {r["hour"].replace(tzinfo=None): int(r["n"]) for r in rows}


async def test_only_a_placed_namespace_is_a_content_namespace(shards: Shards) -> None:
    entry = await directory_cases.place(unique_org("sync-placed"), "docs", shards.pooled[0])
    other = await directory_cases.place(unique_org("sync-placed"), "wiki", shards.pooled[1])
    asked = [
        (entry.org, entry.namespace),
        (entry.org, "elsewhere"),
        (other.org, other.namespace),
        (other.org, entry.namespace),
    ]
    assert await content_directory.placed(asked) == {
        (entry.org, entry.namespace),
        (other.org, other.namespace),
    }


async def test_an_org_whose_embedder_is_down_pauses_and_keeps_every_queued_chunk(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await directory_cases.place(unique_org("sync-paused"), "docs", shards.pooled[0])
    idle = await directory_cases.place(unique_org("sync-idle"), "docs", shards.pooled[0])
    [model] = entry.models
    base = type(embed_drain._base(content_embedder(model)))
    embed_many = base.embed_many

    async def down(self: Any, texts: list[str]) -> list[list[float]]:
        raise ProviderUnavailableError("the embedder did not answer", model=model)

    await _write(entry, "doc://handbook")
    shard = entry.shard_of_bucket(0)
    monkeypatch.setattr(base, "embed_many", down)
    for _ in range(2):
        assert (await embed_drain.drain([shard])).landed == 0
    assert await _queued(entry) == len(TEXTS)
    # The backlog read names when its oldest row was queued, in naive UTC, and sums the rows
    # settled in the minutes that began since then, from its first minute: here the rows of
    # another namespace of the org's, metered around them.
    now = to_naive_utc(utc_now())
    client = await content_directory.writer_client(shard)
    served = {entry.ns_id: bp.BacklogModels(model)}
    backlog = await store.backlog(client, entry.org_id, served, bp.read_from(now))
    assert (backlog.queued, backlog.settled) == (len(TEXTS), 0) and backlog.oldest is not None
    assert backlog.oldest.tzinfo is None and abs((now - backlog.oldest).total_seconds()) < 300
    first = bp.counted_from(backlog.oldest, now)
    other = entry.ns_id + 1_000_000
    minutes = {first - timedelta(minutes=2): 1000, first - timedelta(minutes=1): 100}
    minutes |= {first: 10, first + timedelta(minutes=1): 1}
    await client.insert(
        "metering",
        [
            content_metering.row(
                entry.org_id, other, entry.org, "other", store.SETTLED_METRIC, n, hour=at
            )
            for at, n in minutes.items()
        ],
    )
    both = {**served, other: bp.BacklogModels(model)}
    since = first - timedelta(minutes=2)
    assert (await store.backlog(client, entry.org_id, both, since)).settled == 11
    since = first + timedelta(minutes=1)
    assert (await store.backlog(client, entry.org_id, both, since)).settled == 1

    # Not judged while its rows may wait for the drain's next turn; unbounded once the drain
    # had a pass and settled none of them (two passes on, for the new backlog below too).
    assert await content_sync.pauses({entry.org, idle.org}) == {}
    later = utc_now() + timedelta(seconds=2 * settings.content_embed_drain_pass_seconds)
    monkeypatch.setattr(content_sync, "utc_now", lambda: later)
    found = await content_sync.pauses({entry.org, idle.org})
    assert list(found) == [entry.org]
    assert found[entry.org].reason == bp.EMBEDDING and math.isinf(found[entry.org].hours)
    assert found[entry.org].stored("t")["backlog_hours"] is None

    # The embedder answers: the queue drains, its settled rows metered as the org's share in
    # the minute the drain settled them.
    monkeypatch.setattr(base, "embed_many", embed_many)
    before = to_naive_utc(utc_now()).replace(second=0, microsecond=0)
    assert (await embed_drain.drain([shard])).landed == len(TEXTS)
    assert await _queued(entry) == 0
    [(minute, settled)] = (await _settled(entry)).items()
    assert settled == len(TEXTS) and minute.second == 0
    assert before <= minute <= to_naive_utc(utc_now())
    assert await content_sync.pauses({entry.org}) == {}
    # A new backlog the drain settled none of is unbounded a pass on: the rows it settled
    # before the backlog began count for none of it.
    await _write(entry, "doc://expenses")
    assert await _queued(entry) == len(TEXTS)
    assert math.isinf((await content_sync.pauses({entry.org}))[entry.org].hours)


async def test_the_backlog_counts_the_rows_under_each_namespaces_serving_model_alone(
    shards: Shards,
) -> None:
    """A switch's backfill, queued under the new model alone at its version's old time, and
    a parked row are no backlog's: the read leaves them out of its queued rows and of when
    its oldest was queued, so the rows settled before the writer's row count for none of
    it."""
    entry = await directory_cases.place(unique_org("sync-serving"), "docs", shards.pooled[0])
    [model] = entry.models
    shard = entry.shard_of_bucket(0)
    org_id, places = await content_directory.org_models(entry.org)
    assert (org_id, places) == (entry.org_id, {shard: [(entry.ns_id, (model,), ())]})
    assert await content_directory.org_models(unique_org("sync-serving")) == (None, {})
    client = await content_directory.writer_client(shard)
    now = to_naive_utc(utc_now()).replace(microsecond=0)
    written, backfilled = now - timedelta(minutes=5), now - timedelta(minutes=50)
    doc_key = doc_address("doc://handbook")

    def row(chunk: int, chunk_model: str, at: datetime) -> dict[str, Any]:
        return {
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "doc_key": doc_key,
            "content_version": 1,
            "chunk": chunk,
            "model": chunk_model,
            "org": entry.org,
            "namespace": entry.namespace,
            "ins_time": at,
        }

    await client.insert(
        "embed_queue",
        [row(0, model, written), row(1, "prefix:2:next", backfilled), row(2, model, backfilled)],
    )
    at_ms = int(backfilled.replace(tzinfo=UTC).timestamp() * 1000)
    await store.park(client, entry.org_id, entry.ns_id, [(at_ms, doc_key, 1, 2, model)])
    # Settled in the minute after the backfill's time, and since the writer's row.
    minute = now.replace(second=0)
    settled = {minute - timedelta(minutes=49): 1000, minute - timedelta(minutes=3): 7}
    names = (entry.org_id, entry.ns_id, entry.org, entry.namespace)
    metered = [
        content_metering.row(*names, store.SETTLED_METRIC, n, hour=at) for at, n in settled.items()
    ]
    await client.insert("metering", metered)
    served = {entry.ns_id: bp.BacklogModels(model)}
    found = await store.backlog(client, entry.org_id, served, bp.read_from(now))
    assert (found.queued, found.oldest, found.settled) == (1, written, 7)
    # Read with the backfill's model as the one served, it is its namespace's backlog.
    served = {entry.ns_id: bp.BacklogModels("prefix:2:next")}
    found = await store.backlog(client, entry.org_id, served, bp.read_from(now))
    assert (found.queued, found.oldest, found.settled) == (1, backfilled, 1007)


async def test_a_switch_from_a_model_this_process_cannot_embed_is_judged_by_the_writes(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace serves a prefix of another served model and switches to the configured
    one. The writer queues each chunk under both; the drain lands the new model's vectors
    and leaves the serving model's rows for the flip. The backlog is the rows queued under
    the new model beside one under the serving model, not a backfill row under the new model
    alone, and the drain meters the ones it settles, so the org is not paused for rows no
    pause drains sooner."""
    entry = await directory_cases.place(unique_org("sync-cannot"), "docs", shards.pooled[0])
    [model] = entry.models
    cannot = "prefix:8:another-model"
    assert settings.content_model_refusal(cannot) is not None
    await _serve(shards, entry, [cannot, model])
    shard = entry.shard_of_bucket(0)
    _, places = await content_directory.org_models(entry.org)
    assert places == {shard: [(entry.ns_id, (cannot, model), ())]}
    await _write(entry, "doc://handbook")
    client = await content_directory.writer_client(shard)
    backfilled = to_naive_utc(utc_now()).replace(microsecond=0) - timedelta(minutes=50)
    backfill = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": doc_address("doc://backfilled"),
        "content_version": 1,
        "chunk": 0,
        "model": model,
        "org": entry.org,
        "namespace": entry.namespace,
        "ins_time": backfilled,
    }
    await client.insert("embed_queue", [backfill])
    counted = {entry.ns_id: bp.BacklogModels(model, cannot)}
    now = to_naive_utc(utc_now())
    found = await store.backlog(client, entry.org_id, counted, bp.read_from(now))
    assert found.queued == len(TEXTS) and found.oldest is not None and found.oldest > backfilled

    for _ in range(2):
        await embed_drain.drain([shard])
    rows = await client.query_all(
        "SELECT model, count() AS n FROM embed_queue WHERE org_id = {org_id:UInt64} "
        "GROUP BY model ORDER BY model",
        {"org_id": entry.org_id},
    )
    assert {r["model"]: int(r["n"]) for r in rows} == {cannot: len(TEXTS), model: 1}
    assert sum((await _settled(entry)).values()) == len(TEXTS)
    found = await store.backlog(client, entry.org_id, counted, bp.read_from(now))
    assert (found.queued, found.oldest) == (0, None)
    later = utc_now() + timedelta(seconds=2 * settings.content_embed_drain_pass_seconds)
    monkeypatch.setattr(content_sync, "utc_now", lambda: later)
    assert await content_sync.pauses({entry.org}) == {}


@pytest.mark.parametrize("vectored", [True, False])
async def test_a_switch_from_a_model_this_process_cannot_embed_queues_the_waiting_writes_anew(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, vectored: bool
) -> None:
    """The namespace served a model this process cannot embed while it waited for its
    switch: its writes are queued under that model alone, fifty minutes ago. The switch's
    step queues them under the new model at its own time, when the drain can first take
    them, not beside those rows. While a chunk with a serving vector holds the flip they are
    its backfill, which no backlog counts, so the org does not pause; once it flips they are
    backlog from the step's time, and the rows settled before then count for none of it."""
    entry = await directory_cases.place(unique_org("sync-waited"), "docs", shards.pooled[0])
    [model] = entry.models
    cannot = "prefix:8:another-model"
    await _serve(shards, entry, [cannot])
    await _write(entry, "doc://handbook")
    shard = entry.shard_of_bucket(0)
    client = await content_directory.writer_client(shard)
    columns = "org_id, ns_id, doc_key, content_version, chunk, model, org, namespace, agent"
    queued = await client.query_all(
        f"SELECT {columns}, toUnixTimestamp64Milli(ins_time) AS at FROM embed_queue "
        "WHERE org_id = {org_id:UInt64} ORDER BY chunk",
        {"org_id": entry.org_id},
    )
    assert [r["model"] for r in queued] == [cannot] * len(TEXTS)
    # Queued fifty minutes ago, as by a write made then.
    waited = to_naive_utc(utc_now()).replace(microsecond=0) - timedelta(minutes=50)
    keys = [(r["at"], r["doc_key"], r["content_version"], r["chunk"], cannot) for r in queued]
    await store.settle(client, entry.org_id, entry.ns_id, keys)
    rows = [{**{k: v for k, v in r.items() if k != "at"}, "ins_time": waited} for r in queued]
    await client.insert("embed_queue", rows)
    if vectored:
        first = queued[0]
        vector = content_vectors.vector_row(
            entry.org_id,
            entry.ns_id,
            first["doc_key"],
            first["content_version"],
            first["chunk"],
            cannot,
            [1] * 8,
            0.01,
            bytes(32),
            hidden=False,
            hidden_passage=0,
        )
        await client.insert("vectors", [vector])

    switching = await _serve(shards, entry, [cannot, model])
    step = int(utc_now().timestamp() * 1000)
    stepped = await model_switch.advance(switching)
    requeued = await client.query_all(
        "SELECT toUnixTimestamp64Milli(ins_time) AS at FROM embed_queue "
        "WHERE org_id = {org_id:UInt64} AND model = {model:String}",
        {"org_id": entry.org_id, "model": model},
    )
    assert len(requeued) == len(TEXTS)
    assert all(step <= r["at"] <= int(utc_now().timestamp() * 1000) for r in requeued)
    now = to_naive_utc(utc_now())
    later = utc_now() + timedelta(seconds=2 * settings.content_embed_drain_pass_seconds)
    monkeypatch.setattr(content_sync, "utc_now", lambda: later)
    if vectored:
        assert stepped.models == (cannot, model)
        counted = {entry.ns_id: bp.BacklogModels(model, cannot)}
        found = await store.backlog(client, entry.org_id, counted, bp.read_from(now))
        assert (found.queued, found.oldest) == (0, None)
        assert await content_sync.pauses({entry.org}) == {}
        return
    # No chunk held the flip: the step flipped and deleted the old space. Rows the drain
    # settled for the org since the writes were queued count for none of the backlog.
    assert (stepped.models, stepped.retired) == ((model,), ())
    names = (entry.org_id, entry.ns_id, entry.org, entry.namespace)
    minute = waited.replace(second=0) + timedelta(minutes=1)
    metered = content_metering.row(*names, store.SETTLED_METRIC, 1000, hour=minute)
    await client.insert("metering", [metered])
    counted = {entry.ns_id: bp.BacklogModels(model)}
    found = await store.backlog(client, entry.org_id, counted, bp.read_from(now))
    assert found.queued == len(TEXTS) and found.oldest is not None
    assert found.oldest >= datetime.fromtimestamp(step / 1000, UTC).replace(tzinfo=None)
    assert found.settled == 0


async def test_a_killed_holders_turn_slots_free_when_their_leases_lapse(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, other = unique_org("sync-slots"), unique_org("sync-slots")
    monkeypatch.setattr(settings, "content_sync_org_turns", 2)
    # A holder killed mid-turn: its slots' rows stay, renewed no more.
    killed = [
        await leases.take(f"{content_sync.LEASE}:{org}:{n}", ttl_s=2, holder="killed-pod")
        for n in range(2)
    ]
    assert all(lease is not None for lease in killed)
    async with content_sync.turn_slot(org) as held:
        assert not held
    # Another org's turns go on.
    async with content_sync.turn_slot(other) as held:
        assert held
    await asyncio.sleep(2.5)
    async with content_sync.turn_slot(org) as first, content_sync.turn_slot(org) as second:
        assert (first, second) == (True, True)
        async with content_sync.turn_slot(org) as third:
            assert not third
    # A turn that ends releases its slot at once.
    async with content_sync.turn_slot(org) as again:
        assert again
