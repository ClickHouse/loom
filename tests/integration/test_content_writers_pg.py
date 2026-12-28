"""The content writer on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-writers.md): a write lands its version's
head, segments, postings, epoch and batch log row, and a write over it supersedes it; a
release writes the epoch's closing record and leaves the row released, which the next take
starts on at once under synchronous durability, in a new epoch; a live row refuses another
holder's take; a lease lost before the head's re-check answers outcome_unknown; and the
lease sweep keeps writer rows."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncIterator
from datetime import datetime

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, election_fence, leases, pg
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import batch_logs, shard_writes
from server.knowledge.store.content_postings import marks
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

URI = "doc://quarterly-report"
KEY = doc_address(URI)
EPOCH_START = datetime(2000, 1, 1)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "pg_durability", "synchronous")
        # Renewal ticks a sixth of the TTL apart, none of them during a test.
        monkeypatch.setattr(settings, "content_writer_lease_ttl_seconds", 600)
        # The batch logs are on the cell's ClickHouse, which every test's own Postgres
        # shares: org ids of this test's own keep its rows apart.
        await pg.fetchval("SELECT setval('loom.content_org_ids', $1)", _first_org_id())
        cell = ch.get_client()
        await cell.connect()
        try:
            yield found
        finally:
            await cw.shut_down()
            cw._buckets.clear()
            cw._operations.clear()
            await cell.disconnect()


def _first_org_id() -> int:
    return secrets.randbelow(1 << 40) + 1


async def _namespace(shards: Shards, label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", shards.pooled[0])


def _write(entry: content_directory.Entry, text: str, over: Read | None = None) -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=URI,
        op=Op.WRITE,
        over=over,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


async def _heads(entry: content_directory.Entry) -> list[StoredHead]:
    shard = await content_directory.client(entry.shard_of_bucket(0))
    found = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, [KEY])
    return sorted(found, key=lambda h: h.head_version)


async def _rows(entry: content_directory.Entry, table: str, version: int) -> int:
    shard = await content_directory.client(entry.shard_of_bucket(0))
    rows = await shard.query_all(
        f"SELECT count() AS n FROM {table} WHERE org_id = {{org_id:UInt64}} "
        "AND ns_id = {ns_id:UInt64} AND content_version = {version:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "version": version},
    )
    return int(rows[0]["n"])


async def _logs(entry: content_directory.Entry) -> list[batch_logs.Log]:
    return await batch_logs.since(ch.get_client(), entry.org_id, entry.ns_id, 0, EPOCH_START)


def _bucket(entry: content_directory.Entry) -> cw.Bucket:
    return cw._buckets[cw.lease_name(entry.org_id, entry.ns_id, 0)]


async def test_a_write_lands_its_version_and_a_write_over_it_supersedes_it(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "cw-write")
    first = _write(entry, "quarterly numbers went up")
    assert await cw.write(entry.org, entry.namespace, 0, [first]) == [None]
    b = _bucket(entry)
    assert b.epoch == 1
    [head] = await _heads(entry)
    assert head.state == "live" and head.head_version == cb.head_version(1, 1)
    row = head.row
    assert (row["org"], row["namespace"], row["writer_bucket"]) == (entry.org, "docs", 0)
    assert (row["source_uri"], row["source_id"]) == (URI, DIRECT)
    assert first.group is not None and bytes(row["access_group"]) == first.group.id
    assert (row["revision"], row["content_sha256"]) == (1, first.content_sha256)
    assert row["key_no"] >= 1 and row["wrapped_key"] and row["enc"] == b""
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    version = head.content_version
    [log] = await _logs(entry)
    assert (log.kind, log.head_version, log.prev_landed) == ("batch", head.head_version, True)
    logged = cb.rows_of(log.payload)
    assert [bytes(h["doc_key"]) for h in logged["heads"]] == [KEY]
    for table in ("segments", "postings", "chunk_terms"):
        assert logged[table] and await _rows(entry, table, version) == len(logged[table])
    shard = await content_directory.client(entry.shard_of_bucket(0))
    assert await shard_writes.last_epoch(shard, entry.org_id, entry.ns_id, 0) == 1

    second = _write(entry, "quarterly numbers went down", Read(version, head.head_version))
    assert await cw.write(entry.org, entry.namespace, 0, [second]) == [None]
    old, new = await _heads(entry)
    assert (old.content_version, old.state) == (version, "superseded")
    assert new.state == "live" and new.content_version > version
    assert old.head_version == new.head_version == cb.head_version(1, 2)
    # The superseded version's term counts are corrected by the namespace's recount.
    assert (entry.org_id, entry.ns_id) in {(m.org_id, m.ns_id) for m in await marks(shard)}
    # A write over the version it superseded is refused, and writes nothing.
    stale = _write(entry, "quarterly numbers went sideways", Read(version, head.head_version))
    assert await cw.write(entry.org, entry.namespace, 0, [stale]) == [cb.Refusal.MOVED]
    assert len(await _logs(entry)) == 2 and b.batch == 2


async def test_a_release_closes_the_epoch_and_the_next_take_starts_the_next_at_once(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "cw-release")
    name = cw.lease_name(entry.org_id, entry.ns_id, 0)
    placed = await leases.writer_row(name)
    assert placed is not None and placed.released and cw.take_wait_s(placed) == 0
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    held = await leases.writer_row(name)
    assert held is not None and not held.stale and held.holder == _bucket(entry).lease.holder
    await cw.release(_bucket(entry))
    released = await leases.writer_row(name)
    assert released is not None and released.released and released.pod_address is None
    [head] = await _heads(entry)
    over = Read(head.content_version, head.head_version)
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "next", over)]) == [None]
    assert _bucket(entry).epoch == 2
    logs = await _logs(entry)
    assert [(log.kind, log.head_version) for log in logs] == [
        ("batch", cb.head_version(1, 1)),
        ("closing", cb.head_version(1, 1)),
        ("batch", cb.head_version(2, 1)),
    ]
    assert logs[1].prev_landed and logs[2].prev_landed
    assert [h.head_version for h in await _heads(entry)] == [cb.head_version(2, 1)] * 2


async def test_a_live_row_refuses_another_holders_take(shards: Shards) -> None:
    entry = await _namespace(shards, "cw-held")
    name = cw.lease_name(entry.org_id, entry.ns_id, 0)
    other = leases.RowLease(name, ttl_s=600, holder="other:1:x")
    assert await leases.take_writer_row(other, await leases.writer_row(name), "10.0.0.9:7001")
    with pytest.raises(cw.NotHolder) as e:
        await cw.write(entry.org, entry.namespace, 0, [_write(entry, "refused")])
    assert e.value.pod_address == "10.0.0.9:7001"
    assert await _heads(entry) == [] and await _logs(entry) == []


async def test_a_lease_lost_before_the_recheck_answers_outcome_unknown(shards: Shards) -> None:
    entry = await _namespace(shards, "cw-lost")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    b = _bucket(entry)
    # Another take replaced the row while the batch ran.
    await pg.execute("UPDATE loom.leases SET nonce = gen_random_uuid() WHERE name = $1", b.name)
    over = Read(head.content_version, head.head_version)
    with pytest.raises(cw.OutcomeUnknown) as e:
        await cw.write(entry.org, entry.namespace, 0, [_write(entry, "second", over)])
    assert e.value.extra["outcome_unknown"] and b.lease.lost and b.name not in cw._buckets
    assert len(await _heads(entry)) == 2


async def test_the_lease_sweep_keeps_writer_rows(shards: Shards) -> None:
    entry = await _namespace(shards, "cw-sweep")
    name = cw.lease_name(entry.org_id, entry.ns_id, 0)
    other = f"cw-sweep-probe:{entry.org_id}"
    await pg.execute(
        "INSERT INTO loom.leases (name, holder, nonce, token, acquired_at, renewed_at, ttl_s) "
        "VALUES ($1, 'h', gen_random_uuid(), 1, now(), now(), 30)",
        other,
    )
    await pg.execute(
        "UPDATE loom.leases SET renewed_at = now() - interval '2 hours' "
        "WHERE name = ANY($1::text[])",
        [name, other],
    )
    await pg.execute(leases.ROW_SWEEP, *election_fence.fence_args())
    assert await leases.writer_row(name) is not None
    assert await pg.fetchval("SELECT count(*) FROM loom.leases WHERE name = $1", other) == 0
