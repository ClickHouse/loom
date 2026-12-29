"""The masking and compaction passes on a Postgres database and content shards of the test's
own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#the-masking-pass): after a
user erasure the masking pass deletes the erased version's segments and the head rows below
an erased or scrubbed version's newest with a patch part and no mutation, advances its
watermark, and a second run deletes nothing; the compaction pass then leaves no masked row
to a read that skips the patch parts. A headless version that no head insert can still land
for loses its segments. A dropped namespace's old id loses its rows of every table but its
`dropped` `placement` row, and its batch logs, term statistics and lease rows. An erased
head past its evidence window leaves, and one whose version kept an earlier row stays. An
access group a record a day old found unreferenced goes with its members, under the writer
leases, which go back."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, leases, pg
from server.erasure.app import content_compaction, content_masking
from server.erasure.store import content_passes as store
from server.knowledge.app import content_erasure, group_deletion, writer_client
from server.knowledge.app import content_writer as cw
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import access_groups
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

MINE = "doc://ann/notes"
THEIRS = "doc://bob/report"
KEPT = "doc://bob/kept"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:

        async def ask_hand_over(_address: str, lease: leases.RowLease, own: str) -> int | None:
            return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

        monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
        # A run masks the heads inserted up to now, not a recount's settle time ago.
        monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
        yield found


async def _namespace(label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", None)


def _write(entry: content_directory.Entry, uri: str, text: str, **head: Any) -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        segments=(segment,),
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


async def _mask(shard_id: int) -> content_masking.Result:
    result = content_masking.Result()
    await content_masking.mask_shard(shard_id, result)
    return result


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
    await content_compaction.compact_shard(shard_id, compacted)
    assert compacted.namespaces >= 1
    # The rows the patch parts masked left the parts.
    assert await _heads(c, entry, MINE, apply_patch_parts=0) == mine_heads[1:]
    assert await _heads(c, entry, THEIRS, apply_patch_parts=0) == theirs_heads[1:]
    assert await _heads(c, entry, KEPT, apply_patch_parts=0) == kept_heads
    assert await _segments(c, entry, MINE) == 0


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
    shards: Shards,
) -> None:
    old = await _namespace("cp-drop")
    shard_id, c = await _shard(old)
    assert await cw.submit(old, [_write(old, MINE, "dropped with the namespace")]) == [None]

    async def mark(_conn: Any) -> None:
        return None

    assert await content_erasure.drop_namespaces(old.org, ["docs"], mark=mark) == 1
    # The slice's term statistics, as a refresh wrote them while the namespace was active.
    cell = ch.get_client()
    names = {"org": old.org, "namespace": old.namespace, "org_id": old.org_id}
    stat = {"ns_id": old.ns_id, "shard": shard_id, "chunks": 1, "postings": 1, "crossings": []}
    await cell.insert("content_term_stats", [{**names, **stat, "term": 0}])
    where = "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}"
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

    assert await group_deletion.run(c, shard_id, [entry], now, store.new_run()) == 1
    where = (
        "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} AND access_group = {g:FixedString(16)}"
    )
    for table in ("access_groups", "access_members"):
        assert not await _count(c, f"{table} {where}", o=entry.org_id, n=entry.ns_id, g=group)
    assert not await _count(c, "pass_sets WHERE run = {r:UInt64}", r=record)
    assert cw._writers.operations == {}
    # The namespace's own group, which its head references, stays.
    assert await access_groups.unreferenced_now(c, entry.org_id, entry.ns_id, limit=10) == []
