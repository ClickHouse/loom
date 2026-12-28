"""The content writer on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-writers.md): a write lands its version's
head, segments, postings, epoch and batch log row, and a write over it supersedes it; a
take-back leaves its document with no head until the next write; a batch whose lease went
stale by its log write lands no log row and no head, and leaves its batch number to the
next; a release writes the epoch's closing record and leaves the row released, which the
next take starts on at once under synchronous durability, in a new epoch; a live row refuses
another holder's take; a lease lost before the head's re-check answers outcome_unknown; a
batch whose heads did not land is closed by its holder, or by the next take after its holder
died, with `withdrawn` heads the document's head never reads, and a take whose predecessor's
log expired marks the recount; a take ends a newest epoch that holds no row with a closing
row; a write forwarded through the listener lands, and a handover on request stops the
holder until the hand-back; an idle lease is released; the lease sweep keeps writer rows; a
vector the embedder returned lands while its version is live and is dropped once it ended;
and a change of bucket count takes every lease of the namespace, after which each bucket
starts above the namespace's epochs, closes the epoch of a holder that stopped unheard, and
leaves a bucket a smaller count dropped untaken, even by a take that read the count before
the change."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, election_fence, leases, pg
from server.core.vectors.prefix import parse_prefix_label
from server.knowledge.app import content_writer as cw
from server.knowledge.app import writer_client, writer_listener
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import batch_logs, shard_writes
from server.knowledge.store.content_postings import clear_mark, marks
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
        monkeypatch.setattr(settings, "content_writer_secret", "it-writer-secret")
        # A process takes writer leases only with a listener address; a test that forwards
        # starts a listener of its own.
        monkeypatch.setattr(cw, "_writers", cw._Writers(pod_address="127.0.0.1:1"))
        cell = ch.get_client()
        await cell.connect()
        try:
            yield found
        finally:
            await cw.shut_down()
            await cell.disconnect()


async def _namespace(shards: Shards, label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", shards.pooled[0])


def _write(
    entry: content_directory.Entry, text: str, over: Read | None = None, *, uri: str = URI
) -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        over=over,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


async def _heads(entry: content_directory.Entry, uri: str = URI) -> list[StoredHead]:
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    found = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, [doc_address(uri)])
    return sorted(found, key=lambda h: h.head_version)


async def _rows(entry: content_directory.Entry, table: str, version: int) -> int:
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await shard.query_all(
        f"SELECT count() AS n FROM {table} WHERE org_id = {{org_id:UInt64}} "
        "AND ns_id = {ns_id:UInt64} AND content_version = {version:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "version": version},
    )
    return int(rows[0]["n"])


async def _logs(entry: content_directory.Entry) -> list[batch_logs.Log]:
    return await batch_logs.since(ch.get_client(), entry.org_id, entry.ns_id, 0, EPOCH_START)


def _bucket(entry: content_directory.Entry) -> cw.Bucket:
    return cw._writers.buckets[(entry.org, entry.namespace, 0)]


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
    # Each `term_df` delta is logged with the token a replay inserts it under.
    assert logged["term_df"] and all(
        r[cb.TERM_DF_TOKEN].startswith(f"term_df:{entry.org_id}:") for r in logged["term_df"]
    )
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    assert await shard_writes.epochs(shard, entry.org_id, entry.ns_id, 0) == (1, 1)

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


async def test_a_take_back_leaves_its_document_with_no_head(shards: Shards) -> None:
    entry = await _namespace(shards, "cw-take-back")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [first] = await _heads(entry)
    over = Read(first.content_version, first.head_version)
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "second", over)]) == [None]
    second = cb.current(await _heads(entry))
    assert second is not None and second.content_version > first.content_version
    # The mark the second write set is cleared, so the take-back's own mark is the one read.
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    for mark in await marks(shard):
        if (mark.org_id, mark.ns_id) == (entry.org_id, entry.ns_id):
            await clear_mark(shard, mark)
    own = {(entry.org_id, entry.ns_id)}
    assert not own & {(m.org_id, m.ns_id) for m in await marks(shard)}

    taken = second.content_version
    # A take-back of the superseded version built on the head names another version.
    aside = Entry(
        URI,
        Op.TAKE_BACK,
        over=Read(taken, second.head_version),
        content_version=first.content_version,
    )
    assert await cw.write(entry.org, entry.namespace, 0, [aside]) == [cb.Refusal.MOVED]
    assert cb.current(await _heads(entry)) == second
    take_back = Entry(
        URI, Op.TAKE_BACK, over=Read(taken, second.head_version), content_version=taken
    )
    assert await cw.write(entry.org, entry.namespace, 0, [take_back]) == [None]
    heads = await _heads(entry)
    assert cb.current(heads) is None
    assert {h.content_version: h.state for h in heads} == {
        first.content_version: "superseded",
        taken: "taken_back",
    }
    assert own <= {(m.org_id, m.ns_id) for m in await marks(shard)}
    # A write built on the superseded version is refused; one that read no head lands.
    stale = _write(entry, "third", Read(first.content_version, second.head_version))
    assert await cw.write(entry.org, entry.namespace, 0, [stale]) == [cb.Refusal.MOVED]
    again = Entry(URI, Op.TAKE_BACK, over=None, content_version=taken)
    assert await cw.write(entry.org, entry.namespace, 0, [again]) == [cb.Refusal.ABSENT]
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "third")]) == [None]
    heads = await _heads(entry)
    third = cb.current(heads)
    assert third is not None and third.state == "live" and third.content_version > taken
    assert {h.content_version: h.state for h in heads} == {
        first.content_version: "superseded",
        taken: "taken_back",
        third.content_version: "live",
    }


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
    assert e.value.extra["outcome_unknown"] and b.lease.lost and b.key not in cw._writers.buckets
    assert len(await _heads(entry)) == 2


async def test_a_lease_gone_stale_by_the_log_write_lands_no_log_row_and_no_head(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cw-stale-log")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    b = _bucket(entry)
    read_keys = cw._keys

    async def stalled(*a: Any) -> Any:
        # The holder's loop stalls in step 2, past half the TTL with no renewal.
        found = await read_keys(*a)
        b.lease._renewed = time.monotonic() - b.lease.ttl_s
        return found

    monkeypatch.setattr(cw, "_keys", stalled)
    over = Read(head.content_version, head.head_version)
    with pytest.raises(cw.WriterStarting):
        await cw.write(entry.org, entry.namespace, 0, [_write(entry, "second", over)])
    assert [log.kind for log in await _logs(entry)] == ["batch"]
    assert [h.head_version for h in await _heads(entry)] == [head.head_version]
    assert cw.held_bucket(entry.org, entry.namespace, 0) is b
    # After a renewal, the next write takes batch 2, and its row says batch 1 landed.
    monkeypatch.setattr(cw, "_keys", read_keys)
    b.lease.renewal_landed(time.monotonic())
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "third", over)]) == [None]
    logs = await _logs(entry)
    assert [(log.kind, log.head_version, log.prev_landed) for log in logs] == [
        ("batch", cb.head_version(1, 1), True),
        ("batch", cb.head_version(1, 2), True),
    ]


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


def _failing_head_insert(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next head insert fails, after its batch's rows landed."""
    real = shard_writes.insert
    armed = [True]

    async def insert(c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads" and armed and armed.pop():
            raise RuntimeError("the head insert failed")
        await real(c, table, rows, token)

    monkeypatch.setattr(shard_writes, "insert", insert)


async def _failed_update(
    entry: content_directory.Entry, monkeypatch: pytest.MonkeyPatch
) -> tuple[StoredHead, int]:
    """A first write that lands, then an update over it whose head insert fails: the first
    version's head, and the update's content version."""
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    _failing_head_insert(monkeypatch)
    update = _write(entry, "second", Read(head.content_version, head.head_version))
    # A failed head insert may have landed: the write answers outcome_unknown.
    with pytest.raises(cw.OutcomeUnknown):
        await cw.write(entry.org, entry.namespace, 0, [update])
    unclosed = _bucket(entry).unclosed
    assert unclosed is not None
    created = next(h for h in unclosed.heads if h["state"] == "live")
    return head, int(created["content_version"])


async def _marked(entry: content_directory.Entry) -> bool:
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    return (entry.org_id, entry.ns_id) in {(m.org_id, m.ns_id) for m in await marks(shard)}


async def test_the_holder_closes_its_own_batch_whose_heads_did_not_land(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cw-own")
    head, failed = await _failed_update(entry, monkeypatch)
    await cw.release(_bucket(entry))
    found = {h.content_version: h for h in await _heads(entry)}
    assert (found[failed].state, found[failed].head_version) == (
        "withdrawn",
        cb.head_version(1, 3),
    )
    # The document's head is still the first version's, whose rows a write's read finds.
    current = cb.current(list(found.values()))
    assert current is not None and current.content_version == head.content_version
    assert (current.state, current.head_version) == ("live", head.head_version)
    # The failed version's rows stay for the masking pass, which its head ends.
    assert await _rows(entry, "segments", failed) == 1
    logs = await _logs(entry)
    assert [(log.kind, log.head_version, log.prev_landed) for log in logs] == [
        ("batch", cb.head_version(1, 1), True),
        ("batch", cb.head_version(1, 2), True),
        ("batch", cb.head_version(1, 3), False),
        ("closing", cb.head_version(1, 3), True),
    ]
    assert [h["state"] for h in cb.rows_of(logs[2].payload)["heads"]] == ["withdrawn"]
    assert await _marked(entry)


async def test_a_take_after_its_holders_died_closes_the_batch_they_left(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cw-died")
    head, failed = await _failed_update(entry, monkeypatch)
    name = cw.lease_name(entry.org_id, entry.ns_id, 0)
    # Its holder dies: this process forgets it, and its row expires.
    dead = cw._writers
    if dead.renewer is not None:
        dead.renewer.cancel()
    monkeypatch.setattr(cw, "_writers", cw._Writers(pod_address="127.0.0.1:2"))
    await pg.execute(
        "UPDATE loom.leases SET renewed_at = now() - interval '2 hours' WHERE name = $1", name
    )
    # The next holder took epoch 2 and died before it closed epoch 1's batch.
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    names = {"org": entry.org, "namespace": entry.namespace}
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id, "writer_bucket": 0}
    await shard_writes.insert(shard, "writer_epochs", [{**ids, **names, "epoch": 2}])
    monkeypatch.setattr(cw, "take_wait_s", lambda _found: 0.0)
    # A write built on the first version's head commits: the withdrawn row is no head.
    third = _write(entry, "third", Read(head.content_version, head.head_version))
    assert await cw.write(entry.org, entry.namespace, 0, [third]) == [None]
    assert _bucket(entry).epoch == 3
    found = {h.content_version: h for h in await _heads(entry)}
    assert (found[failed].state, found[failed].head_version) == (
        "withdrawn",
        cb.head_version(3, 0),
    )
    assert found[head.content_version].state == "superseded"
    logs = await _logs(entry)
    # Then epoch 2, which holds no row, gets its closing row.
    assert [(log.kind, log.head_version, log.prev_landed) for log in logs] == [
        ("batch", cb.head_version(1, 1), True),
        ("batch", cb.head_version(1, 2), True),
        ("closing", cb.head_version(1, 2), False),
        ("closing", cb.head_version(2, 0), True),
        ("batch", cb.head_version(3, 1), True),
    ]
    closed = cb.rows_of(logs[2].payload)["heads"]
    assert [(h["content_version"], h["state"]) for h in closed] == [(failed, "withdrawn")]
    assert await _marked(entry)


async def test_a_take_after_its_holders_log_expired_marks_the_recount(shards: Shards) -> None:
    entry = await _namespace(shards, "cw-expired")
    # A holder wrote under epoch 1, and its batch log rows left with the table's TTL.
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    names = {"org": entry.org, "namespace": entry.namespace}
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id, "writer_bucket": 0}
    await shard_writes.insert(shard, "writer_epochs", [{**ids, **names, "epoch": 1}])
    assert not await _marked(entry)
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    assert _bucket(entry).epoch == 2 and await _marked(entry)
    # Epoch 1 holds no row: the take ends it before it inserts epoch 2.
    assert [(log.kind, log.head_version) for log in await _logs(entry)] == [
        ("closing", cb.head_version(1, 0)),
        ("batch", cb.head_version(2, 1)),
    ]


async def _listener() -> tuple[writer_listener.Listener, str]:
    """This process's writer listener on a free port, and its address. The port listens
    from its bind: a request waits in its backlog until the server serves it."""
    listener = writer_listener.Listener(writer_listener.bind(0, 1))
    address = f"127.0.0.1:{listener.port}"
    cw.set_pod_address(address)
    return listener, address


async def test_a_forward_lands_through_the_listener_and_a_handover_stops_the_holder(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "cw-forward")
    org, namespace = entry.org, entry.namespace
    name = cw.lease_name(entry.org_id, entry.ns_id, 0)
    listener, address = await _listener()
    try:
        assert await cw.write(org, namespace, 0, [_write(entry, "first")]) == [None]
        row = await leases.writer_row(name)
        assert row is not None and row.pod_address == address
        [head] = await _heads(entry)
        forwarded = _write(entry, "forwarded", Read(head.content_version, head.head_version))
        found = await writer_client.forward(address, org, namespace, 0, [forwarded], sync=True)
        assert found == [None]
        assert sorted(h.state for h in await _heads(entry)) == ["live", "superseded"]
        # An operation asks the holder, here this same process, to hand the lease over.
        lease = await cw.take_for_operation(org, namespace, 0)
        row = await leases.writer_row(name)
        assert row is not None and not row.stale and row.nonce == lease.nonce
        assert lease.token is not None and cw._writers.buckets == {}
        logs = await _logs(entry)
        assert (logs[-1].kind, logs[-1].head_version) == ("closing", cb.head_version(1, 2))
        # While the operation holds it, writes answer writer_starting, forwarded or not.
        with pytest.raises(writer_client.WriterStarting):
            await writer_client.forward(address, org, namespace, 0, [forwarded], sync=True)
        with pytest.raises(cw.WriterStarting):
            await cw.write(org, namespace, 0, [forwarded])
        await cw.hand_back(org, namespace, 0)
        released = await leases.writer_row(name)
        assert released is not None and released.released
        live = cb.current(await _heads(entry))
        assert live is not None
        next_write = _write(entry, "resumed", Read(live.content_version, live.head_version))
        assert await cw.write(org, namespace, 0, [next_write]) == [None]
        assert _bucket(entry).epoch == 2
    finally:
        await listener.stop()


async def test_an_idle_lease_is_released_with_its_closing_record(shards: Shards) -> None:
    entry = await _namespace(shards, "cw-idle")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    b = _bucket(entry)
    b.used_at = time.monotonic() - settings.content_writer_idle_release_seconds - 1
    await cw.renew_once()
    await asyncio.gather(*cw._writers.releasing)
    row = await leases.writer_row(b.name)
    assert row is not None and row.released and row.pod_address is None
    logs = await _logs(entry)
    assert [(log.kind, log.head_version) for log in logs] == [
        ("batch", cb.head_version(1, 1)),
        ("closing", cb.head_version(1, 1)),
    ]
    assert cw._writers.buckets == {}


def _values(entry: content_directory.Entry) -> tuple[int, ...]:
    """An int8 vector of the namespace's model's width."""
    parsed = parse_prefix_label(entry.models[0])
    assert parsed is not None
    return (3, -1, 0, 127, -128) + (0,) * (parsed[0] - 5)


def _vector(entry: content_directory.Entry, uri: str, version: int) -> cb.Embedded:
    return cb.Embedded(
        doc_key=doc_address(uri),
        content_version=version,
        chunk=0,
        model=entry.models[0],
        values=_values(entry),
        scale=0.25,
        input_hmac=b"\x01" * 32,
        hidden=False,
        hidden_passage=0,
    )


async def test_a_returned_vector_lands_while_its_head_is_live_and_is_dropped_once_it_ended(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace(shards, "cw-vectors")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    version = head.content_version
    # Its chunk was queued for a vector, and none was reused.
    assert await _rows(entry, "embed_queue", version) == 1
    assert await _rows(entry, "vectors", version) == 0
    assert await cw.submit_vectors(entry, [_vector(entry, URI, version)]) == [True]
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await shard.query_all(
        "SELECT doc_key, chunk, model, vector, scale, input_hmac, hidden, hidden_passage "
        "FROM vectors WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND content_version = {version:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "version": version},
    )
    assert [
        (
            bytes(r["doc_key"]),
            r["chunk"],
            r["model"],
            list(r["vector"]),
            r["scale"],
            bytes(r["input_hmac"]),
            r["hidden"],
            r["hidden_passage"],
        )
        for r in rows
    ] == [(KEY, 0, entry.models[0], list(_values(entry)), 0.25, b"\x01" * 32, 0, 0)]
    # A batch of returned vectors alone: its log carries them, and no head.
    logged = cb.rows_of((await _logs(entry))[-1].payload)
    assert [r["content_version"] for r in logged["vectors"]] == [version]
    assert not logged.get("heads")
    # A new version supersedes it: a vector of the old one is dropped and writes nothing.
    over = Read(version, head.head_version)
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "next", over)]) == [None]
    batches = len(await _logs(entry))
    assert await cw.submit_vectors(entry, [_vector(entry, URI, version)]) == [False]
    assert await _rows(entry, "vectors", version) == 1 and len(await _logs(entry)) == batches


def _hand_over_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """A handover's holder is this process: its listener's handler, called in place."""

    async def ask_hand_over(_address: str, lease: leases.RowLease, own: str) -> int | None:
        return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)


def _of_bucket(label: str, bucket: int, count: int) -> str:
    """A document address of writer bucket `bucket` under `count` buckets."""
    uris = (f"doc://{label}/{i}" for i in range(64))
    return next(u for u in uris if content_directory.doc_bucket(doc_address(u), count) == bucket)


async def _released(entry: content_directory.Entry) -> None:
    for name in entry.lease_names():
        row = await leases.writer_row(name)
        assert row is not None and row.released


async def test_a_bucket_change_takes_every_lease_and_each_bucket_starts_above_its_epochs(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hand_over_in_place(monkeypatch)
    entry = await _namespace(shards, "cw-buckets")
    org, namespace = entry.org, entry.namespace
    moved = _of_bucket("cw-buckets", 1, 2)
    first = _write(entry, "moves to bucket 1", uri=moved)
    assert await cw.write(org, namespace, 0, [first]) == [None]
    [old] = await _heads(entry, moved)
    held = _bucket(entry)

    new = await cw.change_buckets(org, namespace, 2)
    assert new.writer_buckets == 2
    assert new.shards == (content_directory.ShardRange(0, 1, entry.shards[0].shard),)
    assert held.lease.lost and cw._writers.buckets == {} and cw._writers.operations == {}
    await _released(new)
    # The holder's handover wrote its closing record.
    assert (await _logs(entry))[-1].kind == "closing"

    # A sender that read the old count reaches bucket 0, which refuses the document.
    over = Read(old.content_version, old.head_version)
    stale = _write(entry, "sent by the old count", over, uri=moved)
    with pytest.raises(writer_client.NamespaceMoved):
        await cw.write(org, namespace, 0, [stale])
    # Bucket 1 takes its released row at once, above every epoch the namespace had.
    assert await cw.submit(new, [stale]) == [None]
    bucket = cw._writers.buckets[(org, namespace, 1)]
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    top = await shard_writes.epochs(shard, entry.org_id, entry.ns_id, 0)
    assert bucket.epoch == top.top and bucket.epoch > cb.epoch_of(old.head_version)
    superseded, live = sorted(await _heads(entry, moved), key=lambda h: h.content_version)
    assert (superseded.state, live.state) == ("superseded", "live")
    assert superseded.head_version == live.head_version == cb.head_version(bucket.epoch, 1)
    assert live.row["writer_bucket"] == 1 and superseded.row["writer_bucket"] == 0


async def test_a_bucket_change_closes_the_epoch_of_a_holder_that_stopped_unheard(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cw-unheard")
    _failing_head_insert(monkeypatch)
    with pytest.raises(cw.OutcomeUnknown):
        await cw.write(entry.org, entry.namespace, 0, [_write(entry, "never committed")])
    # Its holder stops without a word: the row expires, and no handover is answered.
    gone = cw._writers.buckets.pop((entry.org, entry.namespace, 0))
    await pg.execute(
        "UPDATE loom.leases SET renewed_at = now() - interval '2 hours' WHERE name = $1",
        gone.name,
    )
    # The full wait after a take of an expired row is the unit tests'.
    monkeypatch.setattr(cw, "take_wait_s", lambda _found: 0.0)

    new = await cw.change_buckets(entry.org, entry.namespace, 2)
    assert new.writer_buckets == 2
    logs = await _logs(entry)
    assert [(log.kind, log.head_version, log.prev_landed) for log in logs] == [
        ("batch", cb.head_version(1, 1), True),
        ("closing", cb.head_version(1, 1), False),
    ]
    # The version the batch created has no head of its own: it gets a withdrawn one, at
    # batch 0 of the operation's epoch, and the namespace is marked for its recount.
    [head] = await _heads(entry)
    assert (head.state, head.head_version) == ("withdrawn", cb.head_version(2, 0))
    assert await _marked(entry)
    await _released(new)


async def test_a_bucket_a_smaller_count_dropped_is_never_taken(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hand_over_in_place(monkeypatch)
    entry = await _namespace(shards, "cw-shrink")
    upper = _of_bucket("cw-shrink", 1, 2)
    two = await cw.change_buckets(entry.org, entry.namespace, 2)
    assert (await cw.change_buckets(entry.org, entry.namespace, 1)).writer_buckets == 1
    # A sender whose directory cache still reads two buckets sends to bucket 1.
    stale = _write(entry, "sent by the old count", uri=upper)
    with pytest.raises(writer_client.NamespaceMoved):
        await cw.submit(two, [stale])
    key = (entry.org, entry.namespace, 1)
    row = await leases.writer_row(cw.lease_name(entry.org_id, entry.ns_id, 1))
    assert key not in cw._writers.buckets and row is not None and row.released
    # Two buckets again: bucket 1 takes its released row at once, on the new count.
    again = await cw.change_buckets(entry.org, entry.namespace, 2)
    assert await cw.submit(again, [stale]) == [None]
    assert cw._writers.buckets[key].entry.writer_buckets == 2
    [head] = await _heads(entry, upper)
    assert head.state == "live" and head.row["writer_bucket"] == 1


async def test_a_take_that_held_the_row_after_a_change_of_count_lets_it_go(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change from two buckets to one commits and hands bucket 1's row back between a
    take's directory read and its take of the row: the take reads the count again, lets
    the row go and refuses, so no holder keeps bucket 1 under the old count."""
    _hand_over_in_place(monkeypatch)
    entry = await _namespace(shards, "cw-race")
    await cw.change_buckets(entry.org, entry.namespace, 2)
    read = content_directory.read_for_write
    changed = False

    async def read_then_change(org: str, namespace: str) -> content_directory.Entry:
        nonlocal changed
        found = await read(org, namespace)
        if not changed:
            changed = True
            # The take read two buckets: the change to one lands before it takes the row.
            assert (await cw.change_buckets(org, namespace, 1)).writer_buckets == 1
        return found

    monkeypatch.setattr(content_directory, "read_for_write", read_then_change)
    with pytest.raises(writer_client.NamespaceMoved):
        await cw.take(entry.org, entry.namespace, 1)
    assert (entry.org, entry.namespace, 1) not in cw._writers.buckets
    row = await leases.writer_row(cw.lease_name(entry.org_id, entry.ns_id, 1))
    assert row is not None and row.released
