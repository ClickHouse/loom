"""The masking and compaction passes on a Postgres database and content shards of the test's
own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#the-masking-pass): after a
user erasure the masking pass deletes the erased version's segments and the head rows below
an erased or scrubbed version's newest with a patch part and no mutation, advances its
watermark, and a second run deletes nothing; the compaction pass then leaves no masked row
to a read that skips the patch parts. An erased withdrawn version keeps only the head row
its erasure wrote. A superseded version keeps its heads and segments, a deleted one its
vectors too, and both lose their code rows, chunk terms and queued chunks. Every ended
version keeps its postings and pairs, a headless one's too, until the daily step that starts
the compaction pass, whose rewrite then leaves no masked posting part, and that step leaves
a deleted version restored since the run; a page of keys a statement, it deletes the rows one
delete of every handed run's keys would, each page reading only its keys' granules and
finding its end in reads of about a page of keys each, wherever it starts. A compaction
run whose daily step failed keeps an erased head and names the error, and a step whose keys
have waited the TTL less the interval and two days stages the erased version whose handed
run the TTL took again, a restage cut short going on at the next step without staging a
namespace again, and deletes its postings and pairs. A version restored while a run deletes
keeps the rows its restore wrote, one whose restore was between its rows and its head
included, and one whose restore failed after its marker keeps them until its head could no
longer land, then loses them; no TTL takes a restore's marker, as it does an abandoned run's
keys. A headless version that no head insert can still land for loses its segments. A
dropped namespace's old id loses its rows of every table but its `dropped` `placement` row,
and its restore markers, batch logs, term statistics and lease rows. An erased head leaves
only once the masking pass and the centre recompute have read it, and one whose version kept
an earlier row stays. An access group a record a day old found unreferenced goes with its
members, under the writer leases, which go back. The retired-version purge takes an
`imported` document's superseded version past the retirement window, and its deleted one
past the restore window, from every table, and keeps another class's; before it deletes, a
person's decision on a held value and the rows of a snapshot a later catalog names go onto
the newest version it leaves, under that version's writer for the decision, and a deleted
document's last version leaves with its decisions. The space pass takes a
partition's masked segments out of its parts, once within its days; a writer replica that
does not answer holds the rewrite until one interval past the shard's bound; and the
compaction bound reads each org's stored bytes at the shard's newest metered hour."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, ch_params, content_directory, leases, pg
from server.core.vectors.prefix import parse_prefix_label
from server.erasure.app import content_compaction, content_masking, content_retired_purge
from server.erasure.store import census
from server.erasure.store import content_passes as store
from server.knowledge.app import content_erasure, group_deletion, vector_training, writer_client
from server.knowledge.app import content_writer as cw
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import (
    RESTORES_RUN,
    RESTORING,
    Embedded,
    Entry,
    Op,
    Read,
    StoredHead,
    current,
    head_row,
)
from server.knowledge.domain.content_metering import STORED_BYTES
from server.knowledge.domain.content_postings import POSTING_TABLES, doc_key8
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import access_groups, shard_writes
from server.knowledge.store import content_metering as metering
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import (
    REPLICA_DOWN,
    ch_client_from_env,
    replica_down_since,
    unique_org,
)

pytestmark = pytest.mark.asyncio

MINE = "doc://ann/notes"
THEIRS = "doc://bob/report"
KEPT = "doc://bob/kept"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:

        async def ask_hand_over(
            _address: str, lease: leases.RowLease, own: str
        ) -> tuple[int, float] | None:
            return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

        monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
        # A run masks the heads inserted up to now, not a recount's settle time ago.
        monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
        yield found


async def _namespace(label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", None)


def _segment(text: str) -> Segment:
    return Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)


def _write(
    entry: content_directory.Entry, uri: str, text: str, over: Read | None = None, **head: Any
) -> Entry:
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        over=over,
        segments=(_segment(text),),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        head=head,
    )


async def _shard(entry: content_directory.Entry) -> tuple[int, ch.ContentShardClient]:
    shard_id = entry.shard_of_bucket(0)
    return shard_id, await content_directory.writer_client(shard_id)


async def _count(c: Any, sql: str, **params: Any) -> int:
    """`count()` of `sql`'s rows, on a shard's client or the cell's."""
    row = await c.query_one(f"SELECT count() AS n FROM {sql}", params)
    return int((row or {}).get("n") or 0)


async def _heads(
    c: ch.ContentShardClient, entry: content_directory.Entry, uri: str, **s: Any
) -> list[int]:
    rows = await c.query_all(
        "SELECT head_version FROM heads WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key = {k:FixedString(16)} ORDER BY head_version",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address(uri)},
        settings=s or None,
    )
    return [int(r["head_version"]) for r in rows]


async def _segments(c: ch.ContentShardClient, entry: content_directory.Entry, uri: str) -> int:
    return await _count(
        c,
        "segments WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} AND doc_key = {k:FixedString(16)}",
        o=entry.org_id,
        n=entry.ns_id,
        k=doc_address(uri),
    )


async def _stored(c: ch.ContentShardClient, entry: content_directory.Entry, uri: str) -> StoredHead:
    """The document's head: its newest version's newest row. A write's batch writes the new
    version's head and its old version's `superseded` row at one head version."""
    found = await shard_writes.heads_of(c, entry.org_id, entry.ns_id, [doc_address(uri)])
    return max(found, key=lambda h: (h.head_version, h.content_version))


def _vector(entry: content_directory.Entry, uri: str, version: int) -> Embedded:
    """An int8 vector of the namespace's model's width, as the embedder returns one."""
    parsed = parse_prefix_label(entry.models[0])
    assert parsed is not None
    return Embedded(
        doc_key=doc_address(uri),
        content_version=version,
        chunk=0,
        model=entry.models[0],
        values=(3, -1, 0, 127) + (0,) * (parsed[0] - 4),
        scale=0.25,
        input_hmac=b"\x01" * 32,
        hidden=False,
        hidden_passage=0,
    )


async def _version_rows(
    c: ch.ContentShardClient, entry: content_directory.Entry, uri: str, version: int
) -> dict[str, int]:
    """The rows of one version of the document in each table a masking delete names it in."""
    key = {"o": entry.org_id, "n": entry.ns_id, "v": version}
    by_key = "org_id = {o:UInt64} AND ns_id = {n:UInt64} AND content_version = {v:UInt64}"
    found = {}
    for table in ("heads", "segments", "vectors", "vector_codes", "chunk_terms", "embed_queue"):
        where = f"{table} WHERE {by_key} AND doc_key = {{k:FixedString(16)}}"
        found[table] = await _count(c, where, **key, k=doc_address(uri))
    where = f"postings WHERE {by_key} AND doc_key8 = {{k8:UInt64}}"
    found["postings"] = await _count(c, where, **key, k8=doc_key8(doc_address(uri)))
    return found


async def _mask(shard_id: int) -> content_masking.Result:
    result = content_masking.Result()
    await content_masking.mask_shard(shard_id, result)
    return result


async def _daily_step(shard_id: int, c: ch.ContentShardClient) -> int:
    """The masking pass's daily step on shard `shard_id` behind `c`, at the shard's clock."""
    return await content_masking.mask_postings(c, shard_id, await store.now(c))


async def test_a_user_erasures_rows_are_masked_then_compacted_out_of_their_parts(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-user")
    shard_id, c = await _shard(entry)
    mine = _write(entry, MINE, "ann's notes", user_id="ann")
    theirs = _write(entry, THEIRS, "bob's report", user_id="bob", published_by="Ann")
    kept = _write(entry, KEPT, "bob's other report", user_id="bob")
    assert await cw.submit(entry, [mine, theirs, kept]) == [None, None, None]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 2
    mine_heads, theirs_heads = await _heads(c, entry, MINE), await _heads(c, entry, THEIRS)
    assert len(mine_heads) == 2 and len(theirs_heads) == 2
    kept_heads = await _heads(c, entry, KEPT)

    # No merge folds the heads' patch parts into their parts before the checks below.
    await c.execute("SYSTEM STOP MERGES heads")
    try:
        result = await _mask(shard_id)
        assert result.deletes > 0 and result.namespaces >= 1
        # The erased version's segments; the head rows below the erased and the scrubbed
        # version's newest, the one that named the user among them; the live document as it
        # was.
        assert await _segments(c, entry, MINE) == 0
        assert await _segments(c, entry, THEIRS) == 1 and await _segments(c, entry, KEPT) == 1
        assert await _heads(c, entry, MINE) == mine_heads[1:]
        assert await _heads(c, entry, THEIRS) == theirs_heads[1:]
        assert await _heads(c, entry, KEPT) == kept_heads
        # The heads' delete wrote a patch part and no mutation: a read that skips the patch
        # parts still finds the rows below.
        assert await store.patched_parts(c, "heads")
        mutations = "system.mutations WHERE database = currentDatabase() AND table = 'heads'"
        assert not await _count(c, mutations)
        assert len(await _heads(c, entry, MINE, apply_patch_parts=0)) == 2
        # The watermark advanced, and nothing is left for a second run to stage.
        marks = await store.marks(c, [store.MASKING])
        assert (entry.org_id, entry.ns_id, store.MASKING) in marks
        assert (await _mask(shard_id)).staged == 0
    finally:
        await c.execute("SYSTEM START MERGES heads")

    compacted = content_compaction.Result()
    await content_compaction.compact_shard(shard_id, compacted, 24)
    assert compacted.namespaces >= 1
    # The rows the patch parts masked left the parts.
    assert await _heads(c, entry, MINE, apply_patch_parts=0) == mine_heads[1:]
    assert await _heads(c, entry, THEIRS, apply_patch_parts=0) == theirs_heads[1:]
    assert await _heads(c, entry, KEPT, apply_patch_parts=0) == kept_heads
    assert await _segments(c, entry, MINE) == 0


async def test_an_erased_withdrawn_version_keeps_only_the_head_row_its_erasure_wrote(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-withdrawn")
    shard_id, c = await _shard(entry)
    assert await cw.submit(entry, [_write(entry, THEIRS, "bob's report", user_id="bob")]) == [None]
    # Ann's batch over bob's document did not land: its `withdrawn` head, which names her, a
    # content version above bob's.
    live = await _stored(c, entry, THEIRS)
    version = live.content_version + 1
    row = {**live.row, "org_id": entry.org_id, "ns_id": entry.ns_id}
    withdrawn = {**row, "content_version": version, "state": "withdrawn", "user_id": "ann"}
    await shard_writes.insert(c, "heads", [head_row(withdrawn)])
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    assert (await _version_rows(c, entry, THEIRS, version))["heads"] == 2

    await _mask(shard_id)
    # The batch's row, which named her, is gone; the erasure's `withdrawn` row stays below
    # bob's head, which is as it was.
    left = await c.query_all(
        "SELECT state, user_id FROM heads WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key = {k:FixedString(16)} AND content_version = {v:UInt64}",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address(THEIRS), "v": version},
    )
    assert [(r["state"], r["user_id"]) for r in left] == [("withdrawn", "-")]
    found = await shard_writes.heads_of(c, entry.org_id, entry.ns_id, [doc_address(THEIRS)])
    assert current(found) == live
    assert await _segments(c, entry, THEIRS) == 1


async def test_a_superseded_and_a_deleted_version_keep_what_history_and_restore_read(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace("cp-ended")
    shard_id, c = await _shard(entry)
    first, doomed = _write(entry, MINE, "first draft"), _write(entry, THEIRS, "short lived")
    assert await cw.submit(entry, [first, doomed]) == [None, None]
    old, gone = await _stored(c, entry, MINE), await _stored(c, entry, THEIRS)
    vectors = [
        _vector(entry, MINE, old.content_version),
        _vector(entry, THEIRS, gone.content_version),
    ]
    assert await cw.submit_vectors(entry, vectors) == [True, True]
    over = Read(old.content_version, old.head_version)
    assert await cw.submit(entry, [_write(entry, MINE, "second draft", over)]) == [None]
    delete = Entry(
        THEIRS,
        Op.DELETE,
        over=Read(gone.content_version, gone.head_version),
        content_version=gone.content_version,
    )
    assert await cw.submit(entry, [delete]) == [None]
    new = await _stored(c, entry, MINE)
    before = await _version_rows(c, entry, THEIRS, gone.content_version)
    assert all(before.values()), before

    await _mask(shard_id)
    derived = {"vector_codes": 0, "chunk_terms": 0, "embed_queue": 0}
    # A superseded version keeps its heads and segments for history reads, and its postings
    # until the daily step.
    superseded = await _version_rows(c, entry, MINE, old.content_version)
    assert superseded.pop("postings")
    assert superseded == {"heads": 2, "segments": 1, "vectors": 0, **derived}
    # A deleted one keeps its vectors too, which a restore codes again.
    deleted = await _version_rows(c, entry, THEIRS, gone.content_version)
    assert deleted.pop("postings") == before["postings"]
    assert deleted == {"heads": 2, "segments": 1, "vectors": 1, **derived}
    live = await _version_rows(c, entry, MINE, new.content_version)
    assert live["heads"] == 1 and live["segments"] == 1 and live["embed_queue"] == 1
    assert live["chunk_terms"] and live["postings"]


async def _deleted_version(
    entry: content_directory.Entry, c: ch.ContentShardClient
) -> tuple[int, Entry]:
    """A coded version of THEIRS, deleted, and the restore of it that carries its segment."""
    assert await cw.submit(entry, [_write(entry, THEIRS, "back again")]) == [None]
    head = await _stored(c, entry, THEIRS)
    version = head.content_version
    assert await cw.submit_vectors(entry, [_vector(entry, THEIRS, version)]) == [True]
    over = Read(version, head.head_version)
    delete = Entry(THEIRS, Op.DELETE, over=over, content_version=version)
    assert await cw.submit(entry, [delete]) == [None]
    deleted = await _stored(c, entry, THEIRS)
    restore = Entry(
        THEIRS,
        Op.RESTORE,
        over=Read(version, deleted.head_version),
        content_version=version,
        segments=(_segment("back again"),),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
    )
    return version, restore


async def test_a_version_restored_while_a_run_deletes_keeps_the_rows_its_restore_wrote(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace("cp-restore")
    shard_id, c = await _shard(entry)
    version, restore = await _deleted_version(entry, c)
    real_staged = store.staged
    restored: list[Any] = []

    async def staged(c: Any, run: int) -> dict[str, int]:
        # The restore lands once the run staged the version, before its deletes.
        restored.append(await cw.submit(entry, [restore]))
        return await real_staged(c, run)

    monkeypatch.setattr(store, "staged", staged)
    result = await _mask(shard_id)
    assert restored == [[None]] and result.staged >= 1
    assert (await _stored(c, entry, THEIRS)).state == "live"
    rows = await _version_rows(c, entry, THEIRS, version)
    assert all(rows.values()), rows


async def test_a_restore_between_its_rows_and_its_head_keeps_them_across_a_run(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace("cp-restore-held")
    shard_id, c = await _shard(entry)
    version, restore = await _deleted_version(entry, c)
    landed, go = asyncio.Event(), asyncio.Event()
    real_heads = cw._insert_heads

    async def insert_heads(*args: Any, **kw: Any) -> bool:
        # The restore's marker and rows are in; its head waits for the whole run.
        landed.set()
        await go.wait()
        return await real_heads(*args, **kw)

    monkeypatch.setattr(cw, "_insert_heads", insert_heads)
    restoring = asyncio.create_task(cw.submit(entry, [restore]))
    await asyncio.wait_for(landed.wait(), 30)
    # The run stages the version, still `deleted`, and its deletes read it so: the marker
    # alone keeps the restore's rows.
    result = await _mask(shard_id)
    assert result.staged >= 1 and (await _stored(c, entry, THEIRS)).state == "deleted"
    go.set()
    assert await restoring == [None]
    assert (await _stored(c, entry, THEIRS)).state == "live"
    rows = await _version_rows(c, entry, THEIRS, version)
    assert all(rows.values()), rows


async def _fail_heads(
    entry: content_directory.Entry, write: Entry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Submit `write`, whose head insert fails once its rows (and a restore's marker) are
    in, then close its batch."""
    real_heads = cw._insert_heads
    armed = [True]

    async def insert_heads(*args: Any, **kw: Any) -> bool:
        if armed and armed.pop():
            raise RuntimeError("the heads insert failed")
        return await real_heads(*args, **kw)

    monkeypatch.setattr(cw, "_insert_heads", insert_heads)
    with pytest.raises(writer_client.OutcomeUnknown):
        await cw.submit(entry, [write])
    await cw.release(cw._writers.buckets[(entry.org, entry.namespace, 0)])


def _clock_ahead(monkeypatch: pytest.MonkeyPatch, by: timedelta) -> None:
    """Every later run reads the shard's clock `by` ahead."""
    real_now = store.now

    async def later(c: ch.ContentShardClient) -> Any:
        return await real_now(c) + by

    monkeypatch.setattr(store, "now", later)


async def test_a_restore_that_failed_after_its_marker_loses_its_rows_once_it_cannot_land(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace("cp-restore-failed")
    shard_id, c = await _shard(entry)
    version, restore = await _deleted_version(entry, c)
    deleted = await _heads(c, entry, THEIRS)
    await _fail_heads(entry, restore, monkeypatch)
    # Its close writes no head for a version that has one: the version stays deleted.
    assert await _heads(c, entry, THEIRS) == deleted
    # The run that stages the deleted head finds the marker, whose restore's head could
    # still land: every row of the version stays, through the daily step too.
    await _mask(shard_id)
    assert await _daily_step(shard_id, c) == 1
    rows = await _version_rows(c, entry, THEIRS, version)
    assert all(rows.values()), rows

    # Past the orphan lag a run stages the version from its marker alone, which its deletes
    # no longer count: the restore's rows go, and the version's own the first run left.
    _clock_ahead(monkeypatch, timedelta(seconds=content_masking.orphan_lag_s() + 60))
    result = await _mask(shard_id)
    assert result.staged >= 1
    assert await _daily_step(shard_id, c) == 1
    rows = await _version_rows(c, entry, THEIRS, version)
    derived = {"vector_codes": 0, "chunk_terms": 0, "postings": 0, "embed_queue": 0}
    assert {t: rows[t] for t in derived} == derived, rows
    assert rows["heads"] == len(deleted) and rows["segments"] and rows["vectors"]


async def _postings(
    c: ch.ContentShardClient, entry: content_directory.Entry, uri: str, version: int
) -> tuple[int, int]:
    """The version's postings and pairs."""
    where = (
        "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} AND doc_key8 = {k8:UInt64} "
        "AND content_version = {v:UInt64}"
    )
    key = {"o": entry.org_id, "n": entry.ns_id, "v": version, "k8": doc_key8(doc_address(uri))}
    return (
        await _count(c, f"postings {where}", **key),
        await _count(c, f"pair_postings {where}", **key),
    )


async def test_ended_versions_keep_their_postings_and_pairs_until_the_compaction_takes_them(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the hourly run deletes an ended version's postings or pairs, when the
    compaction leaves any of them, a headless version's too, or a masked posting part, or
    when the daily step takes a deleted version a restore made live since the hourly run."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace("cp-daily")
    shard_id, c = await _shard(entry)
    first = _write(entry, MINE, "first draft of the quarterly notes")
    erased = _write(entry, "doc://ann/diary", "ann's private diary entry", user_id="ann")
    deleted = _write(entry, KEPT, "a report that was deleted")
    orphan = _write(entry, "doc://gone/orphan", "a batch that never reached its head")
    assert await cw.submit(entry, [first, erased, deleted, orphan]) == [None] * 4
    ended = {u: await _stored(c, entry, u) for u in (MINE, "doc://ann/diary", KEPT)}
    old = ended[MINE]
    over = Read(old.content_version, old.head_version)
    again = _write(entry, MINE, "second draft of the quarterly notes", over)
    gone = ended[KEPT]
    delete = Entry(
        KEPT, Op.DELETE, over=Read(gone.content_version, gone.head_version),
        content_version=gone.content_version,
    )  # fmt: skip
    assert await cw.submit(entry, [again, delete]) == [None, None]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    # A batch whose head insert failed, which its close withdrew, and one whose head rows
    # are gone, as if it never reached them.
    draft = _write(entry, "doc://bob/draft", "a draft that never landed")
    await _fail_heads(entry, draft, monkeypatch)
    ended["doc://bob/draft"] = await _stored(c, entry, "doc://bob/draft")
    assert ended["doc://bob/draft"].state == "withdrawn"
    ended["doc://gone/orphan"] = await _stored(c, entry, "doc://gone/orphan")
    await c.execute(
        "DELETE FROM heads WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key = {k:FixedString(16)}",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address("doc://gone/orphan")},
        settings=ch.SHARD_PATCH_DELETE,
    )
    # A deleted version that a restore brings back between the hourly run and the daily step.
    version, restore = await _deleted_version(entry, c)
    ended[THEIRS] = await _stored(c, entry, THEIRS)
    before = {u: await _postings(c, entry, u, h.content_version) for u, h in ended.items()}
    assert all(p and q for p, q in before.values()), before

    # Past the orphan lag, so the run stages the headless version too.
    _clock_ahead(monkeypatch, timedelta(seconds=content_masking.orphan_lag_s() + 60))
    result = await _mask(shard_id)
    assert result.staged >= len(ended)
    for uri, head in ended.items():
        assert await _postings(c, entry, uri, head.content_version) == before[uri], uri
        rows = await _version_rows(c, entry, uri, head.content_version)
        assert rows["chunk_terms"] == 0, uri
    assert await cw.submit(entry, [restore]) == [None]
    # The restore wrote its postings and pairs beside the version's own, which stay, as they
    # do on a restore within the hourly run's settle time.
    restored = await _postings(c, entry, THEIRS, version)
    assert restored == tuple(2 * n for n in before[THEIRS])

    compacted = content_compaction.Result()
    await content_compaction.compact_shard(shard_id, compacted, 24)
    assert compacted.daily_runs == 1
    for uri, head in ended.items():
        if uri != THEIRS:
            assert await _postings(c, entry, uri, head.content_version) == (0, 0), uri
    assert await _postings(c, entry, THEIRS, version) == restored
    # The rewrite took the masked rows out of the posting tables' parts.
    masked = {m.table for m in await store.masked_tables(c) if m.masked}
    assert not masked & set(POSTING_TABLES), masked
    # The step dropped the run's partition: the next step deletes nothing.
    assert await _daily_step(shard_id, c) == 0


async def test_the_daily_step_deletes_a_page_of_keys_a_statement_the_rows_one_delete_would(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a daily-step delete names more keys than a page's set holds, binds more
    run numbers than one form field carries, or when the pages delete other rows than one
    delete of every handed run's keys would: an ended version's postings or pairs left, or
    a live version's taken."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    entry = await _namespace("cp-pages")
    shard_id, c = await _shard(entry)
    erased = [f"doc://ann/note-{i}" for i in range(3)]
    kept = [f"doc://bob/report-{i}" for i in range(3)]
    writes = [_write(entry, u, f"ann's note {u}", user_id="ann") for u in erased]
    writes += [_write(entry, u, f"bob's first report {u}") for u in kept]
    assert await cw.submit(entry, writes) == [None] * 6
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 3
    await _mask(shard_id)
    first = {u: await _stored(c, entry, u) for u in kept}
    again = [
        _write(entry, u, f"bob's second report {u}", Read(h.content_version, h.head_version))
        for u, h in first.items()
    ]
    assert await cw.submit(entry, again) == [None] * 3
    second = {u: await _stored(c, entry, u) for u in kept}
    await _mask(shard_id)
    handed = await store.handed_runs(c)
    # Two runs of three keys: each more than a page, so each goes a key range at a time.
    assert list(handed.values()) == [3, 3]
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 2)
    settle = timedelta(seconds=settings.knowledge_content_recount_settle_s)
    cutoff = store.marker_cutoff(await store.now(c) - settle, content_masking.orphan_lag_s())
    every = store.page_params(store.HandedPage(tuple(handed)))
    one, before = {}, {}
    for table in POSTING_TABLES:
        states = sorted(store.DAILY_MASKED[table])
        where = store.named_sql(table, states, False, store.PAGE)
        one[table] = await _count(
            c, f"{table} WHERE {where}", **every, states=states, marker_cutoff=cutoff
        )
        before[table] = await _count(c, table)
    real = store.mask_handed
    named: list[tuple[store.HandedPage, int]] = []

    async def counted(
        shard: ch.ContentShardClient, table: str, page: store.HandedPage, **kw: Any
    ) -> None:
        keys = await _count(
            shard,
            f"pass_sets WHERE {store.PAGE} AND kind IN {{states:Array(String)}}",
            **store.page_params(page),
            states=sorted(store.DAILY_STATES),
        )
        named.append((page, keys))
        await real(shard, table, page, **kw)

    monkeypatch.setattr(store, "mask_handed", counted)
    assert await _daily_step(shard_id, c) == 2
    assert len(named) == 4 * len(POSTING_TABLES)
    assert all(0 < n <= 2 and ch_params.fits(list(p.runs)) for p, n in named), named
    for table in POSTING_TABLES:
        assert before[table] - await _count(c, table) == one[table] > 0, table
    for uri in erased:
        version = (await _stored(c, entry, uri)).content_version
        assert await _postings(c, entry, uri, version) == (0, 0), uri
    for uri in kept:
        assert await _postings(c, entry, uri, first[uri].content_version) == (0, 0), uri
        assert all(await _postings(c, entry, uri, second[uri].content_version)), uri
    assert await store.handed_runs(c) == {}


async def test_a_page_of_a_handed_run_reads_only_the_granules_of_its_keys(
    shards: Shards,
) -> None:
    """Fails when a page's key bounds are ones the primary key's index does not read, such
    as a tuple comparison: each page's statement then reads its whole run, and deleting a
    run of R keys a page at a time reads about R squared rows."""
    entry = await _namespace("cp-page-index")
    shard_id, c = await _shard(entry)
    run = store.new_run()
    # 100,000 keys of one namespace, about a dozen granules, in key order.
    await c.execute(
        "INSERT INTO pass_sets (org_id, ns_id, run, kind, doc_key, content_version, org, "
        "namespace) SELECT 7, 11, {run:UInt64}, 'erased', "
        "toFixedString(unhex(leftPad(hex(number), 32, '0')), 16), 1, '', '' "
        "FROM numbers(100000)",
        {"run": run},
        dedup=False,
    )

    def key(n: int) -> store.Key:
        return (7, 11, n.to_bytes(16, "big"), 1)

    page = store.HandedPage((run,), key(30_000), key(50_000))
    params = {**store.page_params(page), "states": ["erased"]}
    where = f"{store.PAGE} AND kind IN {{states:Array(String)}}"

    async def granules(condition: str, values: dict[str, Any]) -> int:
        """The granules a read of the rows of `condition` takes once the indexes have been
        read: a count of a partition alone would read none."""
        sql = f"EXPLAIN ESTIMATE SELECT max(doc_key) FROM pass_sets WHERE {condition}"
        return sum(int(r["marks"]) for r in await c.query_all(sql, values))

    try:
        assert await _count(c, f"pass_sets WHERE {where}", **params) == 20_000
        # The page's keys are a fifth of the run's: a few granules of its dozen.
        whole = await granules(store.RUN, {"run": run})
        assert 2 * await granules(where, params) < whole, whole
    finally:
        await store.drop_run(c, run)


@pytest.mark.parametrize(
    ("per_namespace", "parts"),
    [
        pytest.param(960_000, 2, id="one-namespace-in-two-parts"),
        pytest.param(16_000, 60, id="a-namespace-a-part"),
        pytest.param(480, 1, id="many-namespaces-in-one-part"),
    ],
)
async def test_a_page_end_of_a_handed_run_reads_about_a_page_of_keys_a_state_wherever_it_starts(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, per_namespace: int, parts: int
) -> None:
    """Fails when finding a page's end reads more than about a page of keys for the page's
    last namespace, a page for the keys before it and a page of each state's keys in it,
    wherever the page starts: as a read of every state's keys sorted by key did in a
    namespace of more keys than a page, which it read to its end, so paging a namespace of
    R keys at M keys a page read about R squared over 2M rows; or as reading each state's
    keys apart across namespaces does, where a granule holds several namespaces and so
    every state. The runs hold one namespace, a namespace a part as a restage inserts
    them, or many namespaces in one part as a run's stage inserts them."""
    page, granule, total = 40_000, 8192, 960_000
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", page)
    entry = await _namespace("cp-page-end")
    _, c = await _shard(entry)
    run = store.new_run()
    states = sorted(store.DAILY_STATES)
    # Twenty-four pages of keys, the states interleaved: the nth key is of namespace
    # 11 + n // per_namespace, in part n // (total / parts).
    for part in range(parts):
        await c.execute(
            "INSERT INTO pass_sets (org_id, ns_id, run, kind, doc_key, content_version, org, "
            "namespace) SELECT 7, 11 + intDiv(number, {per_namespace:UInt64}), {run:UInt64}, "
            "{states:Array(String)}[number % length({states:Array(String)}) + 1], "
            "toFixedString(unhex(leftPad(hex(number), 32, '0')), 16), 1, '', '' "
            "FROM numbers({total:UInt64}) WHERE intDiv(number, {per_part:UInt64}) = {part:UInt64}",
            {
                "per_namespace": per_namespace,
                "run": run,
                "states": states,
                "total": total,
                "per_part": total // parts,
                "part": part,
            },
            dedup=False,
        )

    def key(n: int) -> store.Key:
        return (7, 11 + n // per_namespace, n.to_bytes(16, "big"), 1)

    tag = f"it-page-end-{uuid.uuid4().hex[:12]}"
    ends: list[store.Key] = []
    try:
        after = store.FIRST_KEY
        while True:
            with ch.query_tag(f"{tag}-{len(ends)}"):
                end = await store.page_end(c, run, after)
            if end is None:
                break
            ends.append(end)
            after = end
    finally:
        await store.drop_run(c, run)
    # The last page is a page of keys: no key past it.
    assert ends == [key(page * n - 1) for n in range(1, total // page)]
    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        found = client.query(
            "SELECT splitByChar(' ', log_comment)[1] AS page, sum(read_rows) FROM system.query_log "
            "WHERE type = 'QueryFinish' AND startsWith(log_comment, {tag:String}) "
            "AND event_date >= yesterday() GROUP BY page",
            parameters={"tag": tag},
        ).result_rows
    finally:
        client.close()
    reads = dict(found)
    pages = [f"{tag}-{n}" for n in range(total // page)]
    assert sorted(reads) == sorted(pages), reads
    read = [int(reads[p]) for p in pages]
    # Those reads, each with a few granules past its page.
    assert all(r <= (len(states) + 2) * (page + 4 * granule) for r in read), read


async def test_a_late_daily_step_stages_again_an_erased_version_whose_handed_run_the_ttl_took(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a compaction run whose daily step failed deletes an erased head whose
    postings and pairs no step has deleted, loses the step's error, or leaves the shard out
    of its `late` shards and `loom doctor`'s findings once its keys have waited a day past
    the interval; or when a step whose keys have waited the TTL of `pass_sets` less the
    interval and two days leaves the postings and pairs of an erased version whose handed
    run that TTL took."""
    entry = await _namespace("cp-restage")
    shard_id, c = await _shard(entry)
    # The shard's last step went through before the erasure.
    assert await _daily_step(shard_id, c) == 0
    assert await cw.submit(entry, [_write(entry, MINE, "ann's notes", user_id="ann")]) == [None]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    version = (await _stored(c, entry, MINE)).content_version
    assert all(await _postings(c, entry, MINE, version))
    await _mask(shard_id)
    [handed] = await store.handed_runs(c)
    erased_head = await _heads(c, entry, MINE)

    async def recompute_slice(_c: Any, _e: content_directory.Entry, _shard: int) -> bool:
        return True

    async def fails(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("memory limit exceeded")

    real_now = store.now

    def clock(by: timedelta) -> None:
        async def later(c: ch.ContentShardClient) -> Any:
            return await real_now(c) + by

        monkeypatch.setattr(store, "now", later)

    monkeypatch.setattr(vector_training, "recompute_slice", recompute_slice)
    interval = timedelta(hours=settings.content_compaction_interval_hours)
    # A day and an hour past the interval, the erased head is past its evidence window.
    clock(interval + timedelta(days=1, hours=1))
    result = content_compaction.Result()
    with monkeypatch.context() as m:
        m.setattr(store, "mask_handed", fails)
        with pytest.raises(RuntimeError, match="daily step failed: memory limit exceeded"):
            await content_compaction.compact_shard(shard_id, result, 24)
    assert result.late == [shard_id] and await _heads(c, entry, MINE) == erased_head
    found = await content_masking.findings()
    assert any(g == "FAIL" and t.startswith(f"content shard {shard_id}'s") for g, t in found)

    # The TTL takes the handed run's keys, as it does 30 days after a step that never went
    # through; before then the next step stages the erased version again by its head.
    await store.drop_run(c, handed)
    restage = content_masking.restage_after() + timedelta(hours=1)
    clock(restage)
    real_restage = store.restage
    staged: list[tuple[int, int]] = []

    async def counted(shard: ch.ContentShardClient, run: int, org_id: int, ns_id: int) -> None:
        staged.append((org_id, ns_id))
        await real_restage(shard, run, org_id, ns_id)

    monkeypatch.setattr(store, "restage", counted)
    # A restage cut short before its hand-over keeps what it staged, and the next step goes
    # on from the namespaces it has not staged: none here.
    with monkeypatch.context() as m:
        m.setattr(store, "hand_over", fails)
        with pytest.raises(RuntimeError, match="memory limit exceeded"):
            await _daily_step(shard_id, c)
    begun = await store.restaging(c)
    assert begun is not None and (entry.org_id, entry.ns_id) in staged
    assert await store.restaged_in(c, begun[0]) == set(staged)
    staged.clear()
    # The restage's run holds the shard's ended versions: a key range of each at a time.
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 1)
    assert await _daily_step(shard_id, c) == 1
    assert staged == [] and await store.restaging(c) is None
    assert await _postings(c, entry, MINE, version) == (0, 0)
    assert (0, 0, store.RESTAGED) in await store.marks(c, [store.RESTAGED])
    # The step went through: the compaction's next run deletes the erased head.
    clock(restage + timedelta(hours=1))
    await content_compaction.compact_shard(shard_id, content_compaction.Result(), 24)
    assert await _heads(c, entry, MINE) == []


async def test_the_restore_markers_outlive_the_ttl_that_takes_an_abandoned_runs_keys(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-marker-ttl")
    _, c = await _shard(entry)
    month_ago = await store.now(c) - timedelta(days=31)
    row = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "org": entry.org,
        "namespace": entry.namespace,
        "doc_key": doc_address(THEIRS),
        "content_version": 1,
        "head_version": 1,
        "ins_time": month_ago,
    }
    marker = {**row, "run": RESTORES_RUN, "kind": RESTORING}
    abandoned = {**row, "run": store.new_run(), "kind": store.DELETED}
    await shard_writes.insert(c, "pass_sets", [marker, abandoned])
    # A merge applies the TTL.
    await c.execute("OPTIMIZE TABLE pass_sets FINAL")
    left = await c.query_all(
        "SELECT run, kind FROM pass_sets WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}",
        {"o": entry.org_id, "n": entry.ns_id},
    )
    assert [(int(r["run"]), r["kind"]) for r in left] == [(RESTORES_RUN, RESTORING)]


async def test_an_erased_head_waits_for_the_masking_pass_and_the_centres(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace("cp-erased-order")
    shard_id, c = await _shard(entry)
    assert await cw.submit(entry, [_write(entry, MINE, "ann's notes", user_id="ann")]) == [None]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    erased = await _heads(c, entry, MINE)
    recomputed: list[int] = []

    async def recompute_slice(_c: Any, e: content_directory.Entry, _shard: int) -> bool:
        recomputed.append(e.ns_id)
        return True

    monkeypatch.setattr(vector_training, "recompute_slice", recompute_slice)
    real_now = store.now

    async def compact() -> None:
        # Two days on: the erased head is past its evidence window.
        async def later(c: ch.ContentShardClient) -> Any:
            return await real_now(c) + timedelta(days=2)

        with monkeypatch.context() as m:
            m.setattr(store, "now", later)
            await content_compaction.compact_shard(shard_id, content_compaction.Result(), 24)

    # No masking run has read the erased head: it stays, and so does the row below it.
    await compact()
    assert await _heads(c, entry, MINE) == erased and entry.ns_id not in recomputed
    await _mask(shard_id)
    assert await _heads(c, entry, MINE) == erased[1:]
    # The centres are recomputed for the erased version before its erased head leaves.
    await compact()
    assert entry.ns_id in recomputed and await _heads(c, entry, MINE) == []


async def test_a_headless_version_no_head_insert_can_still_land_for_loses_its_segments(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-orphan")
    shard_id, c = await _shard(entry)
    assert await cw.submit(entry, [_write(entry, KEPT, "kept", user_id="bob")]) == [None]
    now = await store.now(c)
    old = int((now - timedelta(days=1)).timestamp()) * 10**9
    recent = int(now.timestamp()) * 10**9
    names = {"org": entry.org, "namespace": entry.namespace}
    rows = [
        {
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "doc_key": doc_address(uri),
            "content_version": version,
            "chunk": 0,
            **names,
            "enc": "sealed",
            "window_start": 0,
            "window_end": 1,
            "chunk_count": 1,
        }
        for uri, version in (("doc://gone/orphan", old), ("doc://gone/landing", recent))
    ]
    await c.insert("segments", rows)
    await _mask(shard_id)
    assert await _segments(c, entry, "doc://gone/orphan") == 0
    # A version written within the lag may still get its head.
    assert await _segments(c, entry, "doc://gone/landing") == 1
    assert await _segments(c, entry, KEPT) == 1


async def test_a_dropped_namespaces_old_id_leaves_every_table_but_its_dropped_row(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    old = await _namespace("cp-drop")
    shard_id, c = await _shard(old)
    assert await cw.submit(old, [_write(old, MINE, "dropped with the namespace")]) == [None]
    # A restore's marker, in the partition no run drops.
    _, restore = await _deleted_version(old, c)
    assert await cw.submit(old, [restore]) == [None]
    where = "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}"
    markers = f"pass_sets {where} AND run = 0"
    assert await _count(c, markers, o=old.org_id, n=old.ns_id) == 1

    async def mark(_conn: Any) -> None:
        return None

    assert await content_erasure.drop_namespaces(old.org, ["docs"], mark=mark) == 1
    # The slice's term statistics, as a refresh wrote them while the namespace was active.
    cell = ch.get_client()
    names = {"org": old.org, "namespace": old.namespace, "org_id": old.org_id}
    stat = {"ns_id": old.ns_id, "shard": shard_id, "chunks": 1, "postings": 1, "crossings": []}
    await cell.insert("content_term_stats", [{**names, **stat, "term": 0}])
    logs, stats = f"loom.content_batch_logs {where}", f"loom.content_term_stats {where}"
    assert await _count(cell, logs, o=old.org_id, n=old.ns_id)
    assert await _count(cell, stats, o=old.org_id, n=old.ns_id)
    prefix = f"content-writer:{old.org_id}:{old.ns_id}:"
    leases_sql = "SELECT count(*) FROM loom.leases WHERE name LIKE $1"
    assert await pg.fetchval(leases_sql, prefix + "%")

    result = await _mask(shard_id)
    assert result.dropped == 1
    for table in store.DROPPED:
        found = await _count(
            c,
            f"{table} WHERE org_id = {{o:UInt64}} AND ns_id = {{n:UInt64}}",
            o=old.org_id,
            n=old.ns_id,
        )
        assert found == 0, table
    assert not await _count(c, markers, o=old.org_id, n=old.ns_id)
    placed = await c.query_all(
        "SELECT state, org, namespace FROM placement WHERE org_id = {o:UInt64} "
        "AND ns_id = {n:UInt64}",
        {"o": old.org_id, "n": old.ns_id},
    )
    assert [(str(r["state"]), r["org"], r["namespace"]) for r in placed] == [("dropped", "", "")]
    assert not await _count(cell, logs, o=old.org_id, n=old.ns_id)
    assert not await _count(cell, stats, o=old.org_id, n=old.ns_id)
    assert not await pg.fetchval(leases_sql, prefix + "%")
    # The fresh id takes writes, which the next run leaves.
    content_directory.clear()
    [fresh] = await content_directory.org_entries(old.org, ["docs"])
    assert await cw.submit(fresh, [_write(fresh, MINE, "written after")]) == [None]
    assert (await _mask(shard_id)).dropped == 0
    assert await _segments(c, fresh, MINE) == 1


async def test_an_erased_head_past_its_evidence_leaves_unless_an_earlier_row_is_left(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-evidence")
    _shard_id, c = await _shard(entry)
    mine = _write(entry, MINE, "ann's notes", user_id="ann")
    theirs = _write(entry, THEIRS, "ann's report", user_id="ann")
    assert await cw.submit(entry, [mine, theirs]) == [None, None]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 2
    [mine_first, _], [_, theirs_erased] = (
        await _heads(c, entry, MINE),
        await _heads(c, entry, THEIRS),
    )
    # MINE's earlier row goes first, as the masking pass deletes it; THEIRS keeps its own.
    run = store.new_run()
    await c.execute(
        "INSERT INTO pass_sets (org_id, ns_id, run, kind, doc_key, content_version, "
        "head_version, org, namespace) SELECT org_id, ns_id, {r:UInt64}, 'head', doc_key, "
        "content_version, head_version, org, namespace FROM heads WHERE org_id = {o:UInt64} "
        "AND ns_id = {n:UInt64} AND doc_key = {k:FixedString(16)} AND head_version = {h:UInt64}",
        {"r": run, "o": entry.org_id, "n": entry.ns_id, "k": doc_address(MINE), "h": mine_first},
    )
    await store.delete_heads(c, run)
    await store.drop_run(c, run)

    later = await store.now(c) + timedelta(hours=1)
    span = store.Span(entry.org_id, entry.ns_id, content_masking.EPOCH, later)
    run = store.new_run()
    left = await store.stage_erased_heads(c, run, [span])
    assert (await store.staged(c, run)).get(store.HEAD) == 2
    await store.delete_heads(c, run)
    await store.drop_run(c, run)
    assert await _heads(c, entry, MINE) == []
    assert await _heads(c, entry, THEIRS) == [theirs_erased]
    assert set(left) == {(entry.org_id, entry.ns_id)}


async def test_a_group_unreferenced_a_day_apart_goes_with_its_members_under_the_leases(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-groups")
    shard_id, c = await _shard(entry)
    assert await cw.submit(entry, [_write(entry, KEPT, "kept", user_id="bob")]) == [None]
    group = uuid.uuid4().bytes
    names = {"org": entry.org, "namespace": entry.namespace}
    key = {"org_id": entry.org_id, "ns_id": entry.ns_id}
    await c.insert(
        "access_groups",
        [
            {
                **key,
                "access_group": group,
                "bucket": 0,
                "group_index": 900,
                "source_id": uuid.uuid4(),
                **names,
            }
        ],
    )
    await c.insert(
        "access_members",
        [
            {
                **key,
                "access_group": group,
                "principal": uuid.uuid4().bytes,
                "source_id": uuid.uuid4(),
                **names,
            }
        ],
    )
    now = await store.now(c)
    record = store.new_run()
    rows = access_groups.record_rows(entry.org_id, entry.ns_id, record, [group], **names)
    await c.insert("pass_sets", [{**r, "ins_time": now - timedelta(days=2)} for r in rows])

    deleted, read = await group_deletion.run(c, shard_id, [entry], now, store.new_run())
    assert deleted == 1 and read == {record}
    await store.drop_run(c, record)
    where = (
        "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} AND access_group = {g:FixedString(16)}"
    )
    for table in ("access_groups", "access_members"):
        assert not await _count(c, f"{table} {where}", o=entry.org_id, n=entry.ns_id, g=group)
    assert not await _count(c, "pass_sets WHERE run = {r:UInt64}", r=record)
    assert cw._writers.operations == {}
    # The namespace's own group, which its head references, stays.
    assert await access_groups.unreferenced_now(c, entry.org_id, entry.ns_id, limit=10) == []


async def test_the_retired_purge_takes_an_imported_documents_ended_versions_past_their_windows(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "knowledge_retired_version_purge_seconds", 604_800)
    entry = await _namespace("cp-retired")
    shard_id, c = await _shard(entry)
    imported = {"source_class": "imported"}
    first = _write(entry, MINE, "first draft", **imported)
    doomed = _write(entry, THEIRS, "short lived", **imported)
    own = _write(entry, KEPT, "a person's draft")
    assert await cw.submit(entry, [first, doomed, own]) == [None, None, None]
    old, gone, kept = [await _stored(c, entry, uri) for uri in (MINE, THEIRS, KEPT)]
    assert await cw.submit_vectors(entry, [_vector(entry, THEIRS, gone.content_version)]) == [True]
    again = _write(entry, MINE, "second draft", Read(old.content_version, old.head_version))
    second = _write(
        entry, KEPT, "their second draft", Read(kept.content_version, kept.head_version)
    )
    assert await cw.submit(entry, [again, second]) == [None, None]
    delete = Entry(
        THEIRS,
        Op.DELETE,
        over=Read(gone.content_version, gone.head_version),
        content_version=gone.content_version,
    )
    assert await cw.submit(entry, [delete]) == [None]
    new = await _stored(c, entry, MINE)
    await _mask(shard_id)
    await _daily_step(shard_id, c)
    none = {t: 0 for t in ("heads", "segments", "vectors", "vector_codes", "chunk_terms")}
    none |= {"embed_queue": 0, "postings": 0}
    ended = {**none, "heads": 2, "segments": 1}

    # Eight days on, past the seven-day window: the imported superseded version leaves every
    # table; the deleted one waits out the restore window, with its vectors; a version of
    # another class stays.
    _clock_ahead(monkeypatch, timedelta(days=8))
    result = content_retired_purge.Result()
    await content_retired_purge.purge_shard(shard_id, result)
    assert result.staged == 2 and result.deletes == len(store.RETIRED_TABLES)
    assert await _version_rows(c, entry, MINE, old.content_version) == none
    assert await _version_rows(c, entry, THEIRS, gone.content_version) == {**ended, "vectors": 1}
    assert await _version_rows(c, entry, KEPT, kept.content_version) == ended
    live = await _version_rows(c, entry, MINE, new.content_version)
    assert live["heads"] == 1 and live["segments"] == 1

    # 91 days on in all: the deleted version leaves too, and a later run stages nothing.
    _clock_ahead(monkeypatch, timedelta(days=83))
    result = content_retired_purge.Result()
    await content_retired_purge.purge_shard(shard_id, result)
    assert result.staged == 2 and result.deletes == len(store.RETIRED_TABLES)
    assert await _version_rows(c, entry, THEIRS, gone.content_version) == none
    assert await _version_rows(c, entry, KEPT, kept.content_version) == ended
    result = content_retired_purge.Result()
    await content_retired_purge.purge_shard(shard_id, result)
    assert (result.staged, result.deletes) == (0, 0)


def _held(uri: str, key: str, state: str, version: int) -> dict[str, Any]:
    """A held row of `uri` Ann wrote, as a carry takes it."""
    return {
        "source_uri": uri,
        "match_hmac": key,
        "item_id": key,
        "placeholder_ref": key,
        "kind": "email",
        "revision": 1,
        "state": state,
        "preview_enc": f"around {key}",
        "sealed_span": f"sealed {key}",
        "user_id": "ann",
        "version": version,
    }


def _catalog(uri: str, version: int, dataset: str, snapshot: int) -> dict[str, Any]:
    """A catalog row of `uri`'s `dataset` naming `snapshot`, as a carry takes it."""
    return {
        "source_uri": uri,
        "dataset_id": dataset,
        "doc_version": version,
        "snapshot_id": snapshot,
        "version": version,
    }


def _snapshot_rows(uri: str, version: int, dataset: str, snapshot: int, n: int) -> list[Any]:
    return [
        {
            "source_uri": uri,
            "dataset_id": dataset,
            "snapshot_id": snapshot,
            "row_id": i,
            "doc_version": version,
            "s1": f"cell {i}",
        }
        for i in range(n)
    ]


async def _rows_of(
    c: ch.ContentShardClient, entry: content_directory.Entry, table: str, columns: str
) -> list[tuple[Any, ...]]:
    """`columns` of each row of `table` in the namespace, read without FINAL."""
    rows = await c.query_all(
        f"SELECT {columns} FROM {table} WHERE org_id = {{o:UInt64}} AND ns_id = {{n:UInt64}} "
        f"ORDER BY {columns}",
        {"o": entry.org_id, "n": entry.ns_id},
    )
    return [tuple(r.values()) for r in rows]


async def test_the_retired_purge_carries_a_decision_and_a_named_snapshot_to_the_newer_version(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ann releases a held value in her version, which a dataset's snapshot is typed from;
    Bob writes the next, whose catalog names the same snapshot, as a recheck's does. Once
    Ann's version retires, the release is on Bob's version, at its revision, under its
    writer and with no sealed value, and the snapshot's rows are there too: the next sync
    reads the decision and holds the value no more, the dataset still has its rows, and an
    erasure of Ann finds nothing of hers. A run cut short after its carry carries nothing
    twice. Fails where the purge takes the decision or the rows with the version, or keeps
    them on it."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "knowledge_retired_version_purge_seconds", 604_800)
    entry = await _namespace("cp-decided")
    shard_id, c = await _shard(entry)
    first = _write(entry, MINE, "first draft", source_class="imported", user_id="ann")
    assert await cw.submit(entry, [first]) == [None]
    old = await _stored(c, entry, MINE)
    v1 = old.content_version
    rows = {
        "knowledge_held_items": (
            _held(MINE, "released", "released", 10),
            _held(MINE, "held", "held", 10),
            _held(MINE, "held-again", "released", 10),
        ),
        "datasets": (_catalog(MINE, v1, "d1", 1), _catalog(MINE, v1, "d0", 0)),
        "dataset_rows": (
            *_snapshot_rows(MINE, v1, "d1", 1, 3),
            *_snapshot_rows(MINE, v1, "d0", 0, 2),
        ),
    }
    assert await cw.submit(entry, [Entry(MINE, Op.CARRY, content_version=v1, rows=rows)]) == [None]
    again = _write(
        entry,
        MINE,
        "second draft",
        Read(v1, old.head_version),
        source_class="imported",
        user_id="bob",
    )
    assert await cw.submit(entry, [dataclasses.replace(again, revision=2)]) == [None]
    v2 = (await _stored(c, entry, MINE)).content_version
    rows = {
        "knowledge_held_items": ({**_held(MINE, "held-again", "held", 11), "user_id": "bob"},),
        "datasets": (_catalog(MINE, v2, "d1", 1),),
    }
    assert await cw.submit(entry, [Entry(MINE, Op.CARRY, content_version=v2, rows=rows)]) == [None]
    await _mask(shard_id)  # as the masking pass does long before the version retires
    await _daily_step(shard_id, c)

    _clock_ahead(monkeypatch, timedelta(days=8))
    real_purge = store.purge

    async def cut_short(*_a: Any) -> None:
        raise RuntimeError("the pass stopped")

    monkeypatch.setattr(store, "purge", cut_short)
    with pytest.raises(RuntimeError):
        await content_retired_purge.purge_shard(shard_id, content_retired_purge.Result())
    monkeypatch.setattr(store, "purge", real_purge)
    result = content_retired_purge.Result()
    await content_retired_purge.purge_shard(shard_id, result)
    assert result.staged == 2

    held = await _rows_of(
        c,
        entry,
        "knowledge_held_items",
        "match_hmac, content_version, revision, state, user_id, sealed_span, preview_enc = ''",
    )
    # The held row's preview is sealed under its version's key; the decision has none.
    assert held == [
        ("held-again", v2, 1, "held", "bob", "sealed held-again", False),
        ("released", v2, 2, "released", "bob", "", True),
    ]
    assert await _rows_of(c, entry, "datasets", "dataset_id, content_version") == [("d1", v2)]
    assert await _rows_of(
        c, entry, "dataset_rows", "dataset_id, snapshot_id, row_id, content_version"
    ) == [("d1", 1, i, v2) for i in range(3)]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 0
    params = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "ns": "docs",
        "uid": "ann",
        "person_addresses": [],
        "person_asserters": [],
        "person_keys": [],
        "spellings": ["ann"],
    }
    for row in census.CONTENT_SHARD_SUBSTRATES:
        if row.user_pred:
            table = row.table.removeprefix("content.")
            where = f"({row.ns_pred}) AND ({row.user_pred})"
            assert not await _count(c, f"{table} WHERE {where}", **params), table


async def test_the_retired_purge_of_a_deleted_documents_last_version_keeps_no_decision(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document deleted with a decision on its one version: once the restore window
    passed, the version leaves with the decision, as main's purge of a whole address keeps
    none."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "knowledge_retired_version_purge_seconds", 604_800)
    entry = await _namespace("cp-decided-gone")
    shard_id, c = await _shard(entry)
    assert await cw.submit(entry, [_write(entry, MINE, "draft", source_class="imported")]) == [None]
    doc = await _stored(c, entry, MINE)
    rows = {"knowledge_held_items": (_held(MINE, "released", "released", 10),)}
    carry = Entry(MINE, Op.CARRY, content_version=doc.content_version, rows=rows)
    delete = Entry(
        MINE,
        Op.DELETE,
        over=Read(doc.content_version, doc.head_version),
        content_version=doc.content_version,
    )
    assert await cw.submit(entry, [carry]) == [None]
    assert await cw.submit(entry, [delete]) == [None]

    _clock_ahead(monkeypatch, timedelta(days=91))
    result = content_retired_purge.Result()
    await content_retired_purge.purge_shard(shard_id, result)
    assert result.staged == 2
    assert await _rows_of(c, entry, "knowledge_held_items", "match_hmac") == []


async def _masked_segments(
    c: ch.ContentShardClient, entry: content_directory.Entry, uri: str
) -> int:
    """The document's `segments` rows in the parts, read past the lightweight deletes'
    mask."""
    rows = await c.query_all(
        "SELECT count() AS n FROM segments WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key = {k:FixedString(16)}",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address(uri)},
        settings={"apply_deleted_mask": 0},
    )
    return int(rows[0]["n"])


async def test_the_space_pass_takes_the_masked_segments_out_of_a_partition_past_its_share(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-space")
    shard_id, c = await _shard(entry)
    mine, kept = _write(entry, MINE, "ann's notes", user_id="ann"), _write(entry, KEPT, "bob's")
    assert await cw.submit(entry, [mine, kept]) == [None, None]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    await _mask(shard_id)
    # No merge takes the masked row out before the checks below.
    await c.execute("SYSTEM STOP MERGES segments")
    try:
        # The masking pass's lightweight delete hid the erased segment, which stays in its
        # part.
        assert await _segments(c, entry, MINE) == 0
        assert await _masked_segments(c, entry, MINE) == 1
        partition = str(entry.ns_id % 64)
        assert await store.space_shares(c) == [store.Share(partition, 1, 2)]
    finally:
        await c.execute("SYSTEM START MERGES segments")

    result = content_compaction.Result()
    await content_compaction.compact_shard(shard_id, result, 24)
    assert result.partitions == 1
    assert await store.space_shares(c) == []
    assert await _masked_segments(c, entry, MINE) == 0
    assert await _segments(c, entry, KEPT) == 1
    # The shard's `space` mark: a run within `content_space_pass_days` sends none.
    marks = await store.marks(c, [store.SPACE])
    assert (0, 0, store.SPACE) in marks
    again = content_compaction.Result()
    await content_compaction.compact_shard(shard_id, again, 24)
    assert again.partitions == 0


async def _writer_replicas(shard_id: int, replicas: int) -> None:
    """Record `replicas` for the writer service of shard `shard_id`'s warehouse, as `loom
    content warehouse set` does, and drop this process's registry for the new count."""
    warehouse = (await content_directory.get_shard(shard_id)).warehouse
    async with content_directory.writing() as w:
        await content_directory.set_writer_replicas(w, warehouse, replicas)
    content_directory._registry.clear()


async def test_a_writer_replica_that_does_not_answer_holds_the_rewrite_to_past_the_bound(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace("cp-replica")
    shard_id, c = await _shard(entry)
    await replica_down_since(c)
    assert await cw.submit(entry, [_write(entry, MINE, "ann's notes", user_id="ann")]) == [None]
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    # No merge folds the heads' patch part into their part before the checks below.
    await c.execute("SYSTEM STOP MERGES heads")
    try:
        await _mask(shard_id)
        kept = await _heads(c, entry, MINE)
        assert len(await _heads(c, entry, MINE, apply_patch_parts=0)) == len(kept) + 1
        monkeypatch.setattr(settings, "ch_cluster", REPLICA_DOWN)
        await _writer_replicas(shard_id, 2)
        # The replica that does not answer is left out of the count, not a failed read.
        assert await store.replicas_answering(c) == 1
        now = await store.now(c)
        due = store.shard_mark_row(store.REWRITE, now - timedelta(hours=30))
        await store.write_marks(c, [due])
        held = content_compaction.Result()
        await content_compaction.compact_shard(shard_id, held, 24)
        assert list(held.deferred) == [shard_id] and held.statements == 0
        # A look that retries it runs its rewrite alone, and waits again.
        retried = await content_compaction.retry({}, held.deferred, now)
        assert retried.deferred == held.deferred and retried.statements == 0
        assert len(await _heads(c, entry, MINE, apply_patch_parts=0)) == len(kept) + 1
    finally:
        await c.execute("SYSTEM START MERGES heads")
        await _writer_replicas(shard_id, 1)

    # One interval past the bound the rewrite runs on the replica that answers.
    await _writer_replicas(shard_id, 2)
    try:
        overdue = store.shard_mark_row(store.REWRITE, now - timedelta(hours=48))
        await store.write_marks(c, [overdue])
        done = content_compaction.Result()
        await content_compaction.compact_shard(shard_id, done, 24)
    finally:
        await _writer_replicas(shard_id, 1)
    assert done.deferred == {} and done.statements > 0
    assert await _heads(c, entry, MINE, apply_patch_parts=0) == kept


async def test_the_compaction_bound_reads_each_orgs_stored_bytes_at_the_newest_metered_hour(
    shards: Shards,
) -> None:
    entry = await _namespace("cp-bound")
    shard_id, c = await _shard(entry)
    assert await cw.submit(entry, [_write(entry, MINE, "notes")]) == [None]
    # Before a metering pass, the org stores nothing on the shard: the bound is the interval.
    assert await store.org_stored(c) == {entry.org_id: 0}
    assert await content_compaction._bounds([shard_id]) == {shard_id: 24}

    pb = settings.content_source_pb_bytes
    hour = metering.this_hour()
    names = (entry.org_id, entry.ns_id, entry.org, entry.namespace, STORED_BYTES)
    rows = [
        metering.row(*names, 7, hour=hour - timedelta(hours=1)),
        metering.marker_row(STORED_BYTES, hour - timedelta(hours=1)),
        metering.row(*names, 50 * pb, hour=hour),
        metering.marker_row(STORED_BYTES, hour),
        # A row of an hour with no marker yet is not read.
        metering.row(*names, 1, hour=hour + timedelta(hours=1)),
    ]
    await metering.insert(c, rows, uuid.uuid4().hex)
    assert await store.org_stored(c) == {entry.org_id: 50 * pb}
    # 50 PB at 12 PB a day: 100 hours.
    assert await content_compaction._bounds([shard_id]) == {shard_id: 100}
