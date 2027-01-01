"""The content writer on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-writers.md): a write lands its version's
head, segments, postings, epoch and batch log row, and a write over it supersedes it; a
take-back leaves its document with no head until the next write; a batch whose lease went
stale by its log write lands no log row and no head, and leaves its batch number to the
next; a release writes the epoch's closing record and leaves the row released, which the
next take starts on at once under synchronous durability, in a new epoch; a live row refuses
another holder's take; a lease lost before the head's re-check answers outcome_unknown; a
batch whose heads did not land is closed by its holder, or by the next take after its holder
died, with `withdrawn` heads the document's head never reads, and a write retried after it
seals a version of its own past the withdrawn one; a take whose predecessor's log expired
marks the recount; a take ends a newest epoch that holds no row with a closing row; a write
forwarded through the listener lands, and a handover on request stops the holder until the
hand-back; an operation cancelled inside its take wait stops renewing the lease and lets a
released row go; an idle lease is released; the lease sweep keeps writer rows; a vector the
embedder returned lands while its version is live and is dropped once it ended; and a change
of bucket count takes every lease of the namespace, by a handover that waits for a take
still running and from a write that won the row after the change read it, after which each
bucket starts above the namespace's epochs, closes the epoch of a holder that stopped
unheard, and leaves a bucket a smaller count dropped untaken, even by a take that read the
count before the change. A returned vector lands with its code row, in its nearest list of
the slice's newest complete generation and, while a training builds the next one, in its
nearest list of that one too, and with bitmap rows that count it, which the batch
log carries and its code row not, and which a replay codes again; a narrowing, a widening
and a restore code the version's stored vectors again under its group's index, and a
`hidden_visible` head codes nothing; a batch whose heads did not land leaves its landed
versions their code rows, and its close codes a narrowing again under the kept head's group;
the bitmap rebuild after a group's deletion leaves no row holding its index, for more
holders than one form field carries too; and the read of a version's vectors selects only
the part holding it. A logged batch's `term_df` deltas sent again under their tokens count
once, in `term_df` and in each hour of `term_changes`, on any server profile."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

import numpy as np
import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, election_fence, leases, pg
from server.core.vectors.prefix import parse_prefix_label
from server.knowledge.app import content_vectors, writer_client, writer_listener
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import segments, vector_lists
from server.knowledge.domain.access_groups import (
    GROUP_ZERO,
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    Group,
    Member,
    bitmap_rows,
    intern,
    list_group,
    namespace_group,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.content_batch import Entry, Op, Read, StoredHead
from server.knowledge.domain.content_postings import CORPUS_TERM, Posting, term_id
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.content_vectors import sign_code
from server.knowledge.domain.segments import Segment
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import batch_logs, shard_segments, shard_writes
from server.knowledge.store import content_vectors as vector_store
from server.knowledge.store import vector_codes as code_store
from server.knowledge.store.content_postings import clear_mark, marks
from server.settings import settings
from tests.integration._content_shards import (
    Shards,
    refresh_term_stats,
    shard_term_counts,
    term_changes,
    term_changes_unmerged,
    term_stats,
    writer_shards,
)
from tests.integration._resources import (
    LEVEL_WITH_THE_VIEW_SETTING_OFF,
    add_insert_settings,
    unique_org,
)

pytestmark = pytest.mark.asyncio

URI = "doc://quarterly-report"
KEY = doc_address(URI)
EPOCH_START = datetime(2000, 1, 1)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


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
    # A superseding write gives both versions its own `head_version`.
    return sorted(found, key=lambda h: (h.head_version, h.content_version))


async def _rows(entry: content_directory.Entry, table: str, version: int) -> int:
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await shard.query_all(
        f"SELECT count() AS n FROM {table} WHERE org_id = {{org_id:UInt64}} "
        "AND ns_id = {ns_id:UInt64} AND content_version = {version:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "version": version},
    )
    return int(rows[0]["n"])


async def _pairs(entry: content_directory.Entry, version: int) -> list[Posting]:
    """The `pair_postings` rows of a version, every column."""
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await shard.query_all(
        f"SELECT {', '.join(Posting._fields)} FROM pair_postings "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND content_version = {version:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "version": version},
    )
    return [Posting(*(int(r[c]) for c in Posting._fields)) for r in rows]


async def _logs(entry: content_directory.Entry) -> list[batch_logs.Log]:
    return await batch_logs.page(
        ch.get_client(), entry.org_id, entry.ns_id, 0, EPOCH_START, None, 10_000, 1 << 40
    )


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
    for table in ("segments", "postings", "pair_postings", "chunk_terms"):
        assert logged[table] and await _rows(entry, table, version) == len(logged[table])
    # Its pair rows read back as the batch logged them, every column: "up" is no term, so
    # "quarterly numbers went up" pairs its first three words.
    pairs = await _pairs(entry, version)
    assert sorted(pairs) == sorted(Posting(**r) for r in logged["pair_postings"])
    assert {p.term for p in pairs} == {term_id("quarterly numbers"), term_id("numbers went")}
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


async def test_a_batch_sent_again_under_its_logged_tokens_counts_its_terms_once(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A logged batch's `term_df` deltas sent again under their logged tokens, through the
    writer's leased insert, leave `term_df` as it was and `term_changes` with each term once
    an hour: on the server's default profile, and at a `compatibility` level whose default
    for the view's deduplication is 0. The term statistics then hold the first counts."""
    entry = await _namespace(shards, "cw-resend")
    shard_id = entry.shard_of_bucket(0)
    shard = await content_directory.writer_client(shard_id)
    async with term_changes_unmerged(shard):
        written = _write(entry, "quarterly numbers went up and up")
        assert await cw.write(entry.org, entry.namespace, 0, [written]) == [None]
        [log] = await _logs(entry)
        deltas: dict[str, list[dict[str, Any]]] = {}
        for row in cb.rows_of(log.payload)["term_df"]:
            deltas.setdefault(row.pop(cb.TERM_DF_TOKEN), []).append(row)
        terms = {int(r["term"]) for rows in deltas.values() for r in rows}
        first = await shard_term_counts(shard, entry.org_id, entry.ns_id)
        assert set(first) == terms and CORPUS_TERM in terms
        for level in (None, LEVEL_WITH_THE_VIEW_SETTING_OFF):
            profile = f"compatibility {level}" if level else "the default profile"
            with monkeypatch.context() as m:
                if level:
                    add_insert_settings(shard, m, {"compatibility": level})
                with cw._sending(_bucket(entry)):
                    for token, rows in deltas.items():
                        await shard_writes.insert(shard, "term_df", rows, token)
            assert await shard_term_counts(shard, entry.org_id, entry.ns_id) == first, profile
            assert await term_changes(shard, entry.org_id, entry.ns_id) == {
                (t, 1) for t in terms
            }, profile
    await refresh_term_stats([shard_id])
    assert await term_stats(entry.org_id, entry.ns_id, shard_id) == first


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
    assert 0 < held.expires_in_s <= settings.content_writer_lease_ttl_seconds
    await cw.release(_bucket(entry))
    released = await leases.writer_row(name)
    assert released is not None and released.released and released.pod_address is None
    assert released.expires_in_s < 0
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


def _failing_insert(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    """The next insert into table `failing` fails; the batch's inserts sent before it or
    beside it land."""
    real = shard_writes.insert
    armed = [True]

    async def insert(c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == failing and armed and armed.pop():
            raise RuntimeError(f"the {table} insert failed")
        await real(c, table, rows, token)

    monkeypatch.setattr(shard_writes, "insert", insert)


async def _failed_update(
    entry: content_directory.Entry, monkeypatch: pytest.MonkeyPatch
) -> tuple[StoredHead, int]:
    """A first write that lands, then an update over it whose head insert fails: the first
    version's head, and the update's content version."""
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    _failing_insert(monkeypatch, "heads")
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


async def test_a_retried_write_seals_a_version_of_its_own_past_the_one_it_withdrew(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cw-retry")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    # The writer's clock stepped back behind the first version, so a version over it takes
    # the first one's content version plus one.
    behind = functools.partial(cb.version_past, now_ns=head.content_version - 10**9)
    monkeypatch.setattr(cb, "version_past", behind)
    # The postings insert fails once the segments landed: no head is sent.
    _failing_insert(monkeypatch, "postings")
    update = _write(entry, "second", Read(head.content_version, head.head_version))
    with pytest.raises(RuntimeError):
        await cw.write(entry.org, entry.namespace, 0, [update])
    failed = head.content_version + 1
    assert await _rows(entry, "segments", failed) == 1
    # The retry closes that batch with a withdrawn head, then writes the update again.
    assert await cw.write(entry.org, entry.namespace, 0, [update]) == [None]
    heads = await _heads(entry)
    assert {h.content_version: h.state for h in heads} == {
        head.content_version: "superseded",
        failed: "withdrawn",
        failed + 1: "live",
    }
    # Each version's chunk holds one seal, and the live version reads whole.
    assert [await _rows(entry, "segments", v) for v in (failed, failed + 1)] == [1, 1]
    read = await shard_segments.versions_at(entry.org, entry.namespace, {URI: (failed + 1, False)})
    assert segments.join(read[URI].segments) == "second"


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
        await cw.hand_back(org, namespace, [0])
        released = await leases.writer_row(name)
        assert released is not None and released.released
        live = cb.current(await _heads(entry))
        assert live is not None
        next_write = _write(entry, "resumed", Read(live.content_version, live.head_version))
        assert await cw.write(org, namespace, 0, [next_write]) == [None]
        assert _bucket(entry).epoch == 2
    finally:
        await listener.stop()


async def test_an_operation_cancelled_inside_its_take_wait_lets_its_row_go(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operation cancelled while it waits out its take stops renewing the lease. A row it
    took released is released again, so the bucket writes at once, with no restart; one it
    took from a holder that stopped unheard is left to expire, keeping that wait."""
    entry = await _namespace(shards, "cw-cancelled")
    org, namespace = entry.org, entry.namespace
    name = cw.lease_name(entry.org_id, entry.ns_id, 0)
    # Set where a take would start the renewer, which the test replaces with its own ticks:
    # the lease is held from then on.
    holding = asyncio.Event()
    monkeypatch.setattr(cw, "_start_renewer", holding.set)

    async def cancelled_take() -> leases.RowLease:
        holding.clear()
        taking = asyncio.create_task(cw.take_for_operation(org, namespace, 0))
        await asyncio.wait_for(holding.wait(), 30)
        lease = cw._writers.operations[(org, namespace, 0)]
        row = await leases.writer_row(name)
        assert row is not None and not row.stale and row.nonce == lease.nonce
        taking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await taking
        assert not cw.operation_holds(org, namespace, 0)
        return lease

    # The placed row is released; under local durability its take waits the TTL too.
    monkeypatch.setattr(settings, "pg_durability", "local")
    await cancelled_take()
    row = await leases.writer_row(name)
    assert row is not None and row.released
    monkeypatch.setattr(settings, "pg_durability", "synchronous")
    assert await cw.write(org, namespace, 0, [_write(entry, "first")]) == [None]

    # Its holder dies: this process forgets it, and its row expires.
    monkeypatch.setattr(cw, "_writers", cw._Writers(pod_address="127.0.0.1:2"))
    await pg.execute(
        "UPDATE loom.leases SET renewed_at = now() - interval '2 hours' WHERE name = $1", name
    )
    lease = await cancelled_take()
    row = await leases.writer_row(name)
    assert row is not None and row.nonce == lease.nonce and not row.released
    renewed_at = "SELECT renewed_at FROM loom.leases WHERE name = $1"
    before = await pg.fetchval(renewed_at, name)
    await cw.renew_once()
    assert await pg.fetchval(renewed_at, name) == before


async def test_an_idle_lease_is_released_with_its_closing_record(shards: Shards) -> None:
    entry = await _namespace(shards, "cw-idle")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    b = _bucket(entry)
    # The training check the batch started: no idle release while it runs.
    if b.training is not None:
        await b.training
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
    # It lands with its code row, in the same batch.
    assert await _rows(entry, "vector_codes", version) == 1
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
    assert await _rows(entry, "vector_codes", version) == 1


def _hand_over_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """A handover's holder is this process: its listener's handler, called in place."""

    async def ask_hand_over(
        _address: str, lease: leases.RowLease, own: str
    ) -> tuple[int, float] | None:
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


async def test_a_bucket_change_asked_while_a_take_runs_gets_its_lease_by_handover(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change of bucket count asks for bucket 0's lease after a write's take committed the
    released row, which owes no wait under synchronous durability, and before it made the
    bucket. The handover waits for the take and hands the bucket over, so the change does
    not wait for the row to expire, and the write finds the bucket let go: it answers
    writer_starting, having started no epoch and written no head."""
    entry = await _namespace(shards, "cw-take-race")
    asked = asyncio.Event()

    async def ask_hand_over(
        _address: str, lease: leases.RowLease, own: str
    ) -> tuple[int, float] | None:
        asked.set()
        return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    read = content_directory.read_for_write
    reads = 0
    change: asyncio.Task[content_directory.Entry] | None = None

    async def read_then_change(org: str, namespace: str) -> content_directory.Entry:
        nonlocal reads, change
        reads += 1
        found = await read(org, namespace)
        if reads == 2:
            # The take's second read, while it holds the row: the change asks for it now.
            change = asyncio.create_task(cw.change_buckets(org, namespace, 2))
            await asyncio.wait_for(asked.wait(), 10)
        return found

    monkeypatch.setattr(content_directory, "read_for_write", read_then_change)
    start = cw._start
    started: list[str] = []

    async def recorded_start(b: cw.Bucket) -> None:
        started.append(b.name)
        await start(b)

    monkeypatch.setattr(cw, "_start", recorded_start)
    write = cw.write(entry.org, entry.namespace, 0, [_write(entry, "raced")])
    [written] = await asyncio.gather(write, return_exceptions=True)
    assert change is not None
    # Without the handover the change waits twice the TTL and the send bound.
    new = await asyncio.wait_for(change, 10)
    assert new.writer_buckets == 2 and isinstance(written, cw.WriterStarting)
    assert await _heads(entry) == [] and cw._writers.buckets == {}
    assert cw._writers.operations == {} and cw._writers.taking_names == {}
    assert started == []
    await _released(new)
    assert await cw.submit(new, [_write(entry, "after the change")]) == [None]
    [head] = await _heads(entry)
    assert head.state == "live"


async def test_a_bucket_change_whose_take_loses_the_row_to_a_write_asks_the_writer(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change of bucket count reads bucket 0's row released, and a write's take wins the
    row before the change's own take lands. The change asks the write's holder to hand the
    lease over instead of waiting twice the TTL for a row its holder keeps renewing."""
    _hand_over_in_place(monkeypatch)
    entry = await _namespace(shards, "cw-take-lost")
    take_row = cw._take_row
    raced: list[str] = []

    async def write_first(lease: leases.RowLease, found: leases.WriterRow | None) -> bool:
        if not raced:
            raced.append(lease.name)
            won = _write(entry, "won the row")
            assert await cw.write(entry.org, entry.namespace, 0, [won]) == [None]
        return await take_row(lease, found)

    monkeypatch.setattr(cw, "_take_row", write_first)
    new = await asyncio.wait_for(cw.change_buckets(entry.org, entry.namespace, 2), 10)
    assert new.writer_buckets == 2 and cw._writers.buckets == {}
    [head] = await _heads(entry)
    assert head.state == "live"
    # The write's holder stopped: its closing record went before the handover.
    assert (await _logs(entry))[-1].kind == "closing"
    await _released(new)


async def test_a_bucket_change_closes_the_epoch_of_a_holder_that_stopped_unheard(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "cw-unheard")
    _failing_insert(monkeypatch, "heads")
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


# -- code rows and bitmap rows ---------------------------------------------------------------


async def _shard(entry: content_directory.Entry) -> ch.ContentShardClient:
    return await content_directory.writer_client(entry.shard_of_bucket(0))


async def _codes(entry: content_directory.Entry) -> list[dict[str, Any]]:
    """The namespace's code rows, the newest of each key, as `code_store.code_row` builds
    them, with their `ins_time`."""
    shard = await _shard(entry)
    rows = await shard.query_all(
        "SELECT model, list, hex(doc_key) AS doc_key_hex, content_version, chunk, code, "
        "group_index, ins_time FROM vector_codes FINAL WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} ORDER BY content_version, chunk",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return [
        {
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "model": r["model"],
            "list": r["list"],
            "doc_key": bytes.fromhex(r["doc_key_hex"]),
            "content_version": r["content_version"],
            "chunk": r["chunk"],
            "code": list(r["code"]),
            "group_index": r["group_index"],
            "ins_time": r["ins_time"],
        }
        for r in rows
    ]


def _sent(code: dict[str, Any]) -> dict[str, Any]:
    """A stored code row as its batch built it: the server sets `ins_time`."""
    return {k: v for k, v in code.items() if k != "ins_time"}


async def _bitmaps(
    entry: content_directory.Entry,
) -> dict[tuple[bytes, UUID], tuple[list[int], int]]:
    """Each (principal, source) bitmap of the namespace: its indexes and its row count."""
    shard = await _shard(entry)
    rows = await shard.query_all(
        "SELECT hex(principal) AS principal_hex, source, "
        "bitmapToArray(groupBitmapMergeState(groups)) AS indexes, sum(row_count) AS n "
        "FROM access_principal_groups WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "GROUP BY principal, source",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return {
        (bytes.fromhex(r["principal_hex"]), UUID(str(r["source"]))): (
            sorted(r["indexes"]),
            int(r["n"]),
        )
        for r in rows
    }


async def _index(entry: content_directory.Entry, group: bytes) -> int:
    shard = await _shard(entry)
    found = await group_store.stored_indexes(shard, entry.org_id, entry.ns_id, 0, {group})
    return found[group]


def _sign(entry: content_directory.Entry) -> list[int]:
    return [int(w) for w in sign_code(np.asarray(_values(entry), dtype=np.int8))]


async def _centres(
    entry: content_directory.Entry,
    generation: int,
    centres: dict[int, tuple[int, ...]],
    *,
    complete: bool,
) -> None:
    """Generation `generation`'s fine centres of the namespace's model by list index, each
    padded to the model's width, and its complete row when `complete`."""
    width = len(_values(entry))
    rows = [
        {
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "model": entry.models[0],
            "generation": generation,
            "level": vector_lists.FINE,
            "list": vector_lists.list_id(generation, index),
            "centre": list(centre) + [0] * (width - len(centre)),
            "scale": 0.01,
            "complete": 0,
        }
        for index, centre in centres.items()
    ]
    if complete:
        rows.append({**rows[0], "centre": [], "scale": 0.0, "complete": 1})
    await shard_writes.insert(await _shard(entry), "vector_centres", rows)


async def _replayed(
    entry: content_directory.Entry, logged: dict[str, Any], before: list[StoredHead]
) -> list[dict[str, Any]]:
    """The code rows a replay computes for a logged batch whose heads read `before`."""
    shard = await _shard(entry)
    written = logged.get("heads", [])
    chunks = await content_vectors.to_code(
        shard,
        entry.org_id,
        entry.ns_id,
        entry.models,
        logged,
        vector_lists.recoded(written, before),
        vector_lists.group_of(written, before),
    )
    lists = content_vectors.SliceLists()
    return await content_vectors.code_rows(lists, shard, entry.org_id, entry.ns_id, chunks)


async def test_a_returned_vector_lands_with_its_code_row_and_bitmap_rows_that_count_it(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace(shards, "cw-codes")
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    version = head.content_version
    zero = await _index(entry, GROUP_ZERO)
    # The write's batch adds its group's bitmap rows, which count no code row: its chunk
    # waits for its vector.
    assert await _codes(entry) == []
    assert await _bitmaps(entry) == {
        (PRINCIPAL_NAMESPACE, DIRECT): ([zero], 0),
        (PRINCIPAL_ALL, DIRECT): ([zero], 0),
    }
    assert await cw.submit_vectors(entry, [_vector(entry, URI, version)]) == [True]
    [code] = await _codes(entry)
    # A slice with no complete generation has one list.
    assert _sent(code) == {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "model": entry.models[0],
        "list": vector_lists.UNTRAINED_LIST,
        "doc_key": KEY,
        "content_version": version,
        "chunk": 0,
        "code": _sign(entry),
        "group_index": zero,
    }
    assert isinstance(code["ins_time"], datetime)
    assert await _bitmaps(entry) == {
        (PRINCIPAL_NAMESPACE, DIRECT): ([zero], 1),
        (PRINCIPAL_ALL, DIRECT): ([zero], 1),
    }
    # The log carries the bitmap rows and no code row.
    logged = cb.rows_of((await _logs(entry))[-1].payload)
    assert "vector_codes" not in logged
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id}
    assert logged["access_principal_groups"] == [
        {**ids, "principal": p, "source": DIRECT, "indexes": [zero], "row_count": 1}
        for p in (PRINCIPAL_NAMESPACE, PRINCIPAL_ALL)
    ]
    # A replay codes the logged batch again from its rows and the heads it read.
    assert await _replayed(entry, logged, [head]) == [_sent(code)]


async def test_a_code_row_joins_its_nearest_list_of_the_newest_complete_generation(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace(shards, "cw-lists")
    # Generation 1 is complete. The vector (3, -1, 0, 127, -128, 0, …) is nearest the
    # centre along its fourth coordinate.
    await _centres(entry, 1, {0: (0, 0, 0, 100), 1: (0, 0, 0, 0, 100)}, complete=True)
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    assert await cw.submit_vectors(entry, [_vector(entry, URI, head.content_version)]) == [True]
    [code] = await _codes(entry)
    assert code["list"] == vector_lists.list_id(1, 0)
    # A recompute left list 0 empty, with a zero centre: the next batch loads the
    # generation's centres again, and no vector joins it.
    await _centres(entry, 1, {0: ()}, complete=False)
    other = "doc://other-report"
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "other", uri=other)]) == [
        None
    ]
    [second] = await _heads(entry, other)
    vector = _vector(entry, other, second.content_version)
    assert await cw.submit_vectors(entry, [vector]) == [True]
    lists = {c["doc_key"]: c["list"] for c in await _codes(entry)}
    assert lists == {
        KEY: vector_lists.list_id(1, 0),
        doc_address(other): vector_lists.list_id(1, 1),
    }


async def test_while_a_generation_trains_a_code_row_joins_both_generations(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    # No training check: with no mark under the bucket's nonce, generation 2 reads as a
    # stopped training's, which a check deletes before the vectors' batch reads it.
    monkeypatch.setattr(cw, "_check_training", lambda _b, _shard: None)
    entry = await _namespace(shards, "cw-dual")
    # Generation 1 is complete; generation 2 trains, its complete row not stored yet.
    await _centres(entry, 1, {0: (0, 0, 0, 100), 1: (0, 0, 0, 0, 100)}, complete=True)
    await _centres(entry, 2, {0: (0, 0, 0, 0, 100), 1: (0, 0, 0, 100)}, complete=False)
    assert await cw.write(entry.org, entry.namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    assert await cw.submit_vectors(entry, [_vector(entry, URI, head.content_version)]) == [True]
    codes = await _codes(entry)
    assert sorted(c["list"] for c in codes) == [
        vector_lists.list_id(1, 0),
        vector_lists.list_id(2, 1),
    ]
    # One chunk, one group index and one `ins_time`, in both generations.
    assert len({(c["group_index"], c["ins_time"]) for c in codes}) == 1


def _narrow(entry: content_directory.Entry) -> Group:
    return list_group(entry.ns_id, DIRECT, AccessList(emails=("ana@example.com",)))


async def test_a_narrowing_and_a_widening_code_the_versions_vectors_under_the_new_index(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace(shards, "cw-narrow")
    org, namespace = entry.org, entry.namespace
    assert await cw.write(org, namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    version = head.content_version
    assert await cw.submit_vectors(entry, [_vector(entry, URI, version)]) == [True]
    [coded] = await _codes(entry)
    zero = coded["group_index"]

    narrow = _narrow(entry)
    over = Read(version, head.head_version)
    change = Entry(URI, Op.METADATA, over=over, content_version=version, group=narrow)
    assert await cw.write(org, namespace, 0, [change]) == [None]
    index = await _index(entry, narrow.id)
    assert index != zero
    # The newest row of the chunk's key wins, with the narrow group's index.
    [narrowed] = await _codes(entry)
    assert _sent(narrowed) == {**_sent(coded), "group_index": index}
    assert narrowed["ins_time"] > coded["ins_time"]
    bitmaps = await _bitmaps(entry)
    assert narrow.members and all(
        bitmaps[(m.principal, NIL_SOURCE)] == ([index], 1) for m in narrow.members
    )
    assert bitmaps[(PRINCIPAL_ALL, DIRECT)] == (sorted([zero, index]), 2)
    assert bitmaps[(PRINCIPAL_NAMESPACE, DIRECT)] == ([zero], 1)
    # Its log carries no vector and no code row: a replay codes the version again from
    # its stored vectors, with the group its new head names.
    logged = cb.rows_of((await _logs(entry))[-1].payload)
    assert "vectors" not in logged and "vector_codes" not in logged
    assert await _replayed(entry, logged, [head]) == [_sent(narrowed)]

    # A widening back to the namespace's group codes them again under its index.
    current = cb.current(await _heads(entry))
    assert current is not None
    wide = namespace_group(entry.ns_id, DIRECT)
    over = Read(version, current.head_version)
    widen = Entry(URI, Op.METADATA, over=over, content_version=version, group=wide)
    assert await cw.write(org, namespace, 0, [widen]) == [None]
    [widened] = await _codes(entry)
    assert _sent(widened) == _sent(coded) and widened["ins_time"] > narrowed["ins_time"]


async def test_a_restore_codes_its_kept_vectors_again_and_a_hidden_visible_head_does_not(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace(shards, "cw-restore")
    org, namespace = entry.org, entry.namespace
    assert await cw.write(org, namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    version = head.content_version
    assert await cw.submit_vectors(entry, [_vector(entry, URI, version)]) == [True]
    [coded] = await _codes(entry)
    zero = coded["group_index"]

    delete = Entry(URI, Op.DELETE, over=Read(version, head.head_version), content_version=version)
    assert await cw.write(org, namespace, 0, [delete]) == [None]
    assert await _codes(entry) == [coded]
    deleted = cb.current(await _heads(entry))
    assert deleted is not None and deleted.state == "deleted"
    over = Read(version, deleted.head_version)
    restore = Entry(URI, Op.RESTORE, over=over, content_version=version)
    assert await cw.write(org, namespace, 0, [restore]) == [None]
    [restored] = await _codes(entry)
    assert _sent(restored) == _sent(coded) and restored["ins_time"] > coded["ins_time"]
    assert (await _bitmaps(entry))[(PRINCIPAL_NAMESPACE, DIRECT)] == ([zero], 2)

    live = cb.current(await _heads(entry))
    assert live is not None and live.state == "live"
    over = Read(version, live.head_version)
    shown = Entry(
        URI, Op.METADATA, over=over, content_version=version, head={"hidden_visible": [7]}
    )
    assert await cw.write(org, namespace, 0, [shown]) == [None]
    assert await _codes(entry) == [restored]
    assert (await _bitmaps(entry))[(PRINCIPAL_NAMESPACE, DIRECT)] == ([zero], 2)


async def test_a_batch_whose_heads_did_not_land_leaves_landed_versions_their_code_rows(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A returned vector of a live version and a write of another document share a batch
    whose head insert fails after its other rows landed."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.2)
    entry = await _namespace(shards, "cw-killed")
    org, namespace = entry.org, entry.namespace
    assert await cw.write(org, namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    _failing_insert(monkeypatch, "heads")
    other = "doc://never-committed"
    found = await asyncio.gather(
        cw.write(org, namespace, 0, [_write(entry, "never", uri=other)], sync=False),
        cw.take_vectors(org, namespace, 0, [_vector(entry, URI, head.content_version)]),
        return_exceptions=True,
    )
    assert [type(f) for f in found] == [cw.OutcomeUnknown, cw.OutcomeUnknown]
    assert await _heads(entry, other) == []
    # The version whose head landed has its code row, and its bitmap rows count it.
    [code] = await _codes(entry)
    assert (code["doc_key"], code["content_version"]) == (KEY, head.content_version)
    zero = code["group_index"]
    assert (await _bitmaps(entry))[(PRINCIPAL_NAMESPACE, DIRECT)] == ([zero], 1)


async def test_the_close_of_a_narrowing_that_did_not_land_codes_it_under_its_heads_group(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The narrowing's code row lands and its head does not: the holder's close codes the
    version again under the group of the head it kept, the newest row of its key."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace(shards, "cw-unnarrowed")
    org, namespace = entry.org, entry.namespace
    assert await cw.write(org, namespace, 0, [_write(entry, "first")]) == [None]
    [head] = await _heads(entry)
    version = head.content_version
    assert await cw.submit_vectors(entry, [_vector(entry, URI, version)]) == [True]
    [coded] = await _codes(entry)

    _failing_insert(monkeypatch, "heads")
    narrow = _narrow(entry)
    over = Read(version, head.head_version)
    change = Entry(URI, Op.METADATA, over=over, content_version=version, group=narrow)
    with pytest.raises(cw.OutcomeUnknown):
        await cw.write(org, namespace, 0, [change])
    [narrowed] = await _codes(entry)
    assert narrowed["group_index"] == await _index(entry, narrow.id) != coded["group_index"]
    await cw.release(_bucket(entry))
    [closed] = await _codes(entry)
    assert _sent(closed) == _sent(coded) and closed["ins_time"] > narrowed["ins_time"]
    # The version keeps its head, and the close withdrew nothing.
    assert [(h.head_version, h.state) for h in await _heads(entry)] == [(head.head_version, "live")]


async def test_a_bitmap_rebuild_of_more_holders_than_one_field_carries_rebuilds_them_all(
    shards: Shards,
) -> None:
    """A deleted group named 2,500 principals: one delete removes every row that held its
    index, and the one principal a kept group names gets its row again."""
    entry = await _namespace(shards, "cw-rebuild-many")
    principals = [hashlib.sha256(f"p{n}".encode()).digest()[:16] for n in range(2_500)]
    big = Group(b"\x0b" * 16, DIRECT, "big", members=tuple(Member(p) for p in principals))
    kept = Group(b"\x0c" * 16, DIRECT, "kept", members=(Member(principals[0]),))
    interned = intern([big, kept], bucket=0, stored={}, largest=None)
    names = {"org": entry.org, "namespace": entry.namespace}
    shard = await _shard(entry)
    rows = {
        "access_groups": group_store.group_rows(entry.org_id, entry.ns_id, 0, interned, **names),
        "access_members": group_store.member_rows(entry.org_id, entry.ns_id, interned, **names),
        "access_principal_groups": [
            code_store.bitmap_row(entry.org_id, entry.ns_id, r)
            for r in bitmap_rows(interned.entries(), {})
        ],
    }
    for table, found in rows.items():
        await shard_writes.insert(shard, table, found)
    assert len(await _bitmaps(entry)) == 2_501
    # The compaction pass deleted the big group.
    for table in ("access_groups", "access_members"):
        await shard.execute(
            f"DELETE FROM {table} WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} "
            "AND access_group = unhex({group:String})",
            {"org_id": entry.org_id, "ns_id": entry.ns_id, "group": big.id.hex()},
        )
    index = interned.indexes[big.id]
    assert await code_store.rebuild_bitmaps(shard, entry.org_id, entry.ns_id, {index}) == 2
    left = interned.indexes[kept.id]
    assert await _bitmaps(entry) == {
        (principals[0], NIL_SOURCE): ([left], 0),
        (PRINCIPAL_ALL, DIRECT): ([left], 0),
    }


async def test_the_bitmap_rebuild_after_a_groups_deletion_leaves_no_row_holding_its_index(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hand_over_in_place(monkeypatch)
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace(shards, "cw-rebuild")
    org, namespace = entry.org, entry.namespace
    narrow = _narrow(entry)
    shared = "doc://shared-report"
    first = _write(entry, "first")
    second = replace(_write(entry, "second", uri=shared), group=narrow)
    assert await cw.write(org, namespace, 0, [first, second]) == [None, None]
    vectors = [
        _vector(entry, u, h.content_version) for u in (URI, shared) for h in await _heads(entry, u)
    ]
    assert await cw.submit_vectors(entry, vectors) == [True, True]
    zero, index = await _index(entry, GROUP_ZERO), await _index(entry, narrow.id)
    # The vectors' batch interned their stored groups again, members included.
    bitmaps = await _bitmaps(entry)
    assert bitmaps[(PRINCIPAL_ALL, DIRECT)] == (sorted([zero, index]), 2)
    assert narrow.members and all(
        bitmaps[(m.principal, NIL_SOURCE)] == ([index], 1) for m in narrow.members
    )

    # The compaction pass deleted the narrow group, and rebuilds under the writer lease.
    shard = await _shard(entry)
    for table in ("access_groups", "access_members"):
        await shard.execute(
            f"DELETE FROM {table} WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} "
            "AND access_group = unhex({group:String})",
            {"org_id": entry.org_id, "ns_id": entry.ns_id, "group": narrow.id.hex()},
        )
    await cw.take_for_operation(org, namespace, 0)
    try:
        assert await code_store.rebuild_bitmaps(shard, entry.org_id, entry.ns_id, {index}) == 1
    finally:
        await cw.hand_back(org, namespace, [0])
    # The member's row is gone, and the source's `ALL` row holds group 0 alone, counting its
    # code row; principal 0's row never held the index and stays.
    assert await _bitmaps(entry) == {
        (PRINCIPAL_NAMESPACE, DIRECT): ([zero], 1),
        (PRINCIPAL_ALL, DIRECT): ([zero], 1),
    }


async def test_the_read_of_a_versions_vectors_selects_only_the_parts_holding_it(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "cw-keyed")
    shard = await _shard(entry)
    versions = [(doc_address(f"doc://keyed/{i}"), 1000 + i) for i in range(4)]
    await shard.execute("SYSTEM STOP MERGES vectors")
    try:
        # One part a version, as batches write them.
        for key, version in versions:
            row = vector_store.vector_row(
                entry.org_id,
                entry.ns_id,
                key,
                version,
                0,
                entry.models[0],
                _values(entry),
                0.25,
                b"\x01" * 32,
                hidden=False,
                hidden_passage=0,
            )
            await shard_writes.insert(shard, "vectors", [row])
        wanted = versions[2]
        params = {
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "versions": [wanted[1]],
            "keys": [wanted],
            "models": list(entry.models),
        }
        plan = await shard.query_all(
            "EXPLAIN indexes = 1 " + code_store._TO_CODE, params, settings=ch.SHARD_KEYED_READ
        )
        lines = [str(r["explain"]).strip() for r in plan]
        # The partition holds the four parts, and the read selects one granule of one.
        assert "Parts: 4/4" in lines and "Parts: 1 | Granules: 1" in lines
        found = await code_store.vectors_of(
            shard, entry.org_id, entry.ns_id, [wanted], entry.models
        )
        assert [(s.doc_key, s.content_version, list(s.values)) for s in found] == [
            (*wanted, list(_values(entry)))
        ]
    finally:
        await shard.execute("SYSTEM START MERGES vectors")
