"""A content shard's restore on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#restore), from a full backup
on the test ClickHouse's backup disk (dev/clickhouse-ci/backups.xml) and the batch logs
written since: a whole shard comes back as a new shard with every write the writers
acknowledged after the backup, less a namespace the directory no longer names or places
elsewhere and another cell's, but with the metering worker's hour markers, and the lost
shard's database is dropped, told from every serving shard's by its UUID, and kept whole
where its `placement` table does not read; a read of the logs ends at its bytes and reads
only the payloads it returns, and a run stopped midway comes back the same when started
again; a shard's namespaces come back several at once, and one whose step failed alone stays
`restoring` until the run is started again; one org's namespaces come back in place, its
usage rows since the backup kept and its count of live documents exact, while another org's
rows on the shard stay as they were; either run gives the permission feeds of the namespaces
it restored a gap, and no other, and leaves no org list row of an org it restored on the
shard it restored, but another's; a batch whose outcome no record names is replayed, and a
user erasure that may have missed it ends its versions again, or waits for a hold that names
their document; the queue rows the drain settled after the backup stay settled, and its next
pass sends nothing and leaves the replaced shard out; a queue row the replay puts back
beside a parked row under its model is deleted and the parked row kept; a namespace a drop
took after the run read it is refused, and one whose row was deleted since is left out; a
whole shard's restore ends each flipped move off it, and each claimed move onto it whose
namespace an erasure renumbered, and deletes what a move copied onto it before a flip, the
move's row there or not; a move does not flip onto it while it runs, and after it a move
whose target it replaced, unflipped or with its drop claimed, ends and the namespace moves
again; a restore of one org on a move's target, from a backup older than the flip, keeps the
namespace's rows there once a whole restore of the source ended the move before its drop's
claim, and a whole restore of the target takes that backup and names the namespace; a
set-back refuses a source that is not `active`, one that does not answer, naming its whole
restore, or one whose whole restore started while it replayed, and the target's restore run
again ends the move and keeps the namespace; restores of one org, or whole ones, on two
shards whose moves cross both end, whole ones whether or not the lost shards answer and
without what only the sources' backups held; a restore of the source from a backup taken
before a set-back replays the namespace from the flip; and a held value purged after the
backup stays purged, its older row versions deleted again."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import random
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pytest
from clickhouse_connect.driver.binding import quote_identifier

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, content_placement, leases, pg
from server.core import content_backups as backups
from server.core.content_directory import Shard, ShardRefused
from server.erasure.app import content_masking
from server.knowledge.app import (
    content_erasure,
    content_holds,
    content_move,
    content_recount,
    content_restore,
    content_term_stats,
    embed_drain,
    org_lists,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.org_lists import GENERATION
from server.knowledge.domain.segments import Segment
from server.knowledge.store import (
    batch_logs,
    content_moves,
    content_postings,
    embed_queue,
    mirrors,
    permission_feeds,
    shard_carried,
    shard_writes,
)
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_metering as metering_store
from server.knowledge.store import content_restores as restore_store
from server.knowledge.store import content_term_stats as term_stats_store
from server.knowledge.store import content_vectors as vector_store
from server.knowledge.store import org_lists as org_lists_store
from server.knowledge.store.permission_feeds import FeedKey
from server.settings import settings
from server.workers import pass_context
from tests.integration._content_shards import Shards, refresh_term_stats, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FIRST, SECOND, THIRD = "doc://ann/first", "doc://ann/second", "doc://ann/third"
BOB = "doc://bob/notes"
SINCE = datetime(2000, 1, 1, tzinfo=UTC)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:

        async def ask_hand_over(
            _address: str, lease: leases.RowLease, own: str
        ) -> tuple[int, float] | None:
            return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

        monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        monkeypatch.setattr(content_restore, "POLL_S", 0.2)
        yield found


def _write(entry: content_directory.Entry, uri: str, text: str, user: str = "ann") -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        head={"user_id": user},
    )


async def _client(entry: content_directory.Entry) -> ch.ContentShardClient:
    return await content_directory.writer_client(entry.shard_of_bucket(0))


async def _head(entry: content_directory.Entry, uri: str) -> StoredHead | None:
    found = await shard_writes.heads_of(
        await _client(entry), entry.org_id, entry.ns_id, [doc_address(uri)]
    )
    return cb.current(found)


async def _current(entry: content_directory.Entry, uri: str) -> StoredHead:
    head = await _head(entry, uri)
    assert head is not None
    return head


async def _ended(c: ch.ContentShardClient, backup_id: str) -> dict[str, Any]:
    """The `system.backups` row of `backup_id` once it is no longer being taken."""
    for _ in range(1200):
        row = await c.query_one(
            "SELECT status, error FROM system.backups WHERE id = {id:String}", {"id": backup_id}
        )
        if row is not None and row["status"] != "CREATING_BACKUP":
            return row
        await asyncio.sleep(0.1)
    raise AssertionError(f"backup {backup_id} still running after 120 s")


async def _backup(shard_id: int) -> tuple[str, datetime, str]:
    """A full backup of shard `shard_id` on the backup disk: its name, when it started, and
    the source a restore reads it from."""
    c = await content_directory.writer_client(shard_id)
    database = (await content_directory.get_shard(shard_id)).database
    run = uuid.uuid4().hex[:8]
    started = await backup_store.now(c)
    name = backups.backup_name(started, full=True)
    source = f"Disk('backups', 'content-{run}/{backups.shard_path(0, shard_id)}/{name}/')"
    await backup_store.start(c, database, source, None, f"it-{run}")
    taken = await _ended(c, f"it-{run}")
    assert taken["status"] == "BACKUP_CREATED", taken["error"]
    return name, started, source


async def _backed_up(monkeypatch: pytest.MonkeyPatch, shard_id: int) -> None:
    """A full backup of shard `shard_id` on the backup disk, the one its restore reads."""
    name, started, source = await _backup(shard_id)

    async def backup_of(_shard: Shard, _backup: str) -> tuple[str, datetime]:
        return name, started

    monkeypatch.setattr(content_restore, "_backup_of", backup_of)
    monkeypatch.setattr(content_restore, "_source", lambda _shard, _name: source)


# Each table a test compares, as read back but for when each row was inserted, which a
# replayed row takes anew; `term_df` summed as its engine sums it. A queue row keeps the
# time the writer queued it, which its key holds.
_NS = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
_READ = {
    "heads": f"SELECT * EXCEPT (ins_time) FROM heads FINAL WHERE {_NS}",
    "segments": f"SELECT * EXCEPT (ins_time) FROM segments WHERE {_NS}",
    "chunk_terms": f"SELECT * EXCEPT (ins_time) FROM chunk_terms WHERE {_NS}",
    "postings": f"SELECT * FROM postings WHERE {_NS}",
    "vectors": f"SELECT * EXCEPT (ins_time) FROM vectors WHERE {_NS}",
    "embed_queue": f"SELECT * FROM embed_queue FINAL WHERE {_NS}",
    "term_df": "SELECT term, level, sum(chunks) AS chunks, sum(postings) AS postings "
    f"FROM term_df WHERE {_NS} GROUP BY term, level HAVING chunks != 0 OR postings != 0",
}


async def _rows(
    c: ch.ContentShardClient,
    entry: content_directory.Entry,
    tables: tuple[str, ...] = ("heads", "segments"),
) -> dict[str, list[dict[str, Any]]]:
    """Every row of `entry` in each of `tables` on the shard behind `c` (`_READ`)."""
    found = {}
    for table in tables:
        rows = await c.query_all(_READ[table], {"org_id": entry.org_id, "ns_id": entry.ns_id})
        found[table] = sorted(rows, key=repr)
    return found


async def _usage(c: ch.ContentShardClient, entry: content_directory.Entry) -> list[dict[str, Any]]:
    """`entry`'s `metering` rows on the shard behind `c` but its running counts, summed as
    the engine sums them."""
    return await c.query_all(
        "SELECT hour, metric, sum(value) AS value FROM metering "
        f"WHERE {_NS} AND hour != {{count_hour:DateTime('UTC')}} "
        "GROUP BY hour, metric ORDER BY hour, metric",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "count_hour": metering_store.COUNT_HOUR},
    )


async def _rollup(entry: content_directory.Entry) -> list[dict[str, Any]]:
    """The cell's term statistics rows of `entry`."""
    return await ch.get_client().query_all(
        "SELECT term, shard, chunks, postings FROM loom.content_term_stats FINAL "
        f"WHERE {_NS} AND is_deleted = 0",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )


async def _placed(c: ch.ContentShardClient, entry: content_directory.Entry) -> tuple[str, int]:
    row = await c.query_one(
        "SELECT state, generation FROM placement FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    assert row is not None
    return str(row["state"]), int(row["generation"])


async def _run_row(shard_id: int, org: str) -> dict[str, Any]:
    rows = await pg.fetch(
        "SELECT step, target FROM loom.content_restores WHERE shard = $1 AND org = $2",
        shard_id,
        org,
    )
    assert len(rows) == 1
    return dict(rows[0])


def _as_bytes(value: Any) -> Any:
    # A String column reads back as str or bytes by its content.
    return value.encode() if isinstance(value, str) else value


async def _logged(entry: content_directory.Entry) -> list[batch_logs.Log]:
    """Bucket 0's batch log rows of `entry`."""
    return await batch_logs.page(
        ch.get_client(), entry.org_id, entry.ns_id, 0, SINCE, None, 10_000, 1 << 40
    )


async def _state(entry: content_directory.Entry) -> str:
    return str(
        await pg.fetchval(
            "SELECT state FROM loom.content_namespaces WHERE org = $1 AND namespace = $2",
            entry.org,
            entry.namespace,
        )
    )


async def _leases(entry: content_directory.Entry) -> int:
    rows = await pg.fetch(
        "SELECT name FROM loom.leases WHERE starts_with(name, $1)",
        f"{content_directory.WRITER_LEASE}:{entry.org_id}:{entry.ns_id}:",
    )
    return len(rows)


async def _other_cells(c: ch.ContentShardClient) -> content_placement.Placed:
    """An `active` namespace of another cell on the shard behind `c`, with a row of its
    `writer_epochs`."""
    cell = settings.cell_number + 1
    org_id, ns_id = (cell << 48) | random.randrange(1, 1 << 40), (cell << 48) | 1
    theirs = content_placement.Placed(org_id, ns_id, 1, "active", cell, "elsewhere", "docs")
    await content_placement.insert(c, [theirs])
    row = {"org_id": org_id, "ns_id": ns_id, "org": "elsewhere", "namespace": "docs"}
    await shard_writes.insert(c, "writer_epochs", [{**row, "writer_bucket": 0, "epoch": 1}])
    assert await _epochs(c, theirs) == 1
    return theirs


async def _epochs(c: ch.ContentShardClient, p: content_placement.Placed) -> int:
    row = await c.query_one(
        f"SELECT count() AS n FROM writer_epochs WHERE {_NS}",
        {"org_id": p.org_id, "ns_id": p.ns_id},
    )
    return 0 if row is None else int(row["n"])


async def _code_org_row(c: ch.ContentShardClient, entry: content_directory.Entry) -> None:
    """A `vector_codes_org` row of `entry` under a generation-1 list, on the shard behind
    `c`."""
    first, _ = org_lists_store.generation_range(1)
    key = (doc_address(FIRST), 1, 0)
    row = org_lists_store.code_row(
        entry.org_id, entry.ns_id, "m", key, np.ones(4, dtype=np.int8), list_=first, group_index=0
    )
    await shard_writes.insert(c, "vector_codes_org", [row])


async def _org_rows(c: ch.ContentShardClient, org_id: int) -> int:
    """The org's `vector_codes_org` rows on the shard behind `c`."""
    row = await c.query_one(
        "SELECT count() AS n FROM vector_codes_org WHERE org_id = {org_id:UInt64}",
        {"org_id": org_id},
    )
    return 0 if row is None else int(row["n"])


async def _drop(shard_id: int) -> None:
    shard = await content_directory.get_shard(shard_id)
    admin = await content_directory.warehouse_client(shard.warehouse)
    await admin.execute(f"DROP DATABASE IF EXISTS {quote_identifier(shard.database)} SYNC")


async def test_a_whole_shard_comes_back_as_a_new_shard_with_every_acknowledged_write(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cr-shard")
    lost = shards.pooled[0]
    entry = await directory_cases.place(org, "docs", lost)
    gone = await directory_cases.place(org, "gone", lost)
    moved = await directory_cases.place(org, "moved", lost)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    for e in (gone, moved):
        assert await cw.submit(e, [_write(e, FIRST, f"{e.namespace} notes")]) == [None]
    old = await _client(entry)
    # Another cell's namespace, which that cell's directory places on the lost shard.
    theirs = await _other_cells(old)
    # The metering worker's hour markers, the shard's own rows at org id 0, which no
    # `placement` row names.
    measures = {cm.STORED_BYTES, cm.SEARCH_CPU}
    hour = metering_store.this_hour()
    markers = [metering_store.marker_row(m, hour) for m in measures]
    await metering_store.insert(old, markers, f"it-markers-{org}")
    # An org list row of the org, which no set holds: the restore deletes it on the copy.
    await _code_org_row(old, entry)
    assert await _org_rows(old, entry.org_id) == 1
    await _backed_up(monkeypatch, lost)
    # It leaves the lost shard after the backup, so the run drops the lost database.
    await content_placement.insert(
        old, [dataclasses.replace(theirs, state="dropped", generation=2)]
    )

    # After the backup: a second document and the first one's delete, in the logs alone.
    assert await cw.submit(entry, [_write(entry, SECOND, "second notes")]) == [None]
    first = await _current(entry, FIRST)
    over = Read(first.content_version, first.head_version)
    delete = Entry(FIRST, Op.DELETE, over=over, content_version=first.content_version)
    assert await cw.submit(entry, [delete]) == [None]
    # `gone` loses its directory row, as a namespace an erasure gave a new id does.
    await pg.execute(
        "DELETE FROM loom.content_namespaces WHERE org = $1 AND namespace = 'gone'", org
    )
    # `moved` is placed on the other shard now, as a namespace a move took away.
    await pg.execute(
        "UPDATE loom.content_namespaces SET shard = jsonb_build_array(jsonb_build_object("
        "'first', 0, 'last', $3::bigint, 'shard', $4::bigint)) "
        "WHERE org = $1 AND namespace = $2",
        org,
        "moved",
        moved.writer_buckets - 1,
        shards.pooled[1],
    )
    # Its move flipped and had not dropped its copy on the lost shard.
    async with pg.transaction() as conn:
        move = await content_moves.insert(
            conn, org, "moved", moved.ns_id, moved.shards, shards.pooled[1]
        )
        await conn.execute(
            "UPDATE loom.content_moves SET step = 'flipped' WHERE org = $1 AND move_id = $2",
            org,
            move.move_id,
        )
    # A listing of a source mirrored into the namespace, which the restore makes stale, and
    # the source's feed row, which it gives a gap.
    listed_at = datetime.now(UTC)
    mirrored = str(uuid.uuid4())
    await mirrors.record_listing(org, "docs", mirrored, "drive", listed_at)
    feed = FeedKey(org, "docs", mirrored)
    await permission_feeds.listed(feed, started_at=listed_at, cursor="c0")
    served = await _rows(old, entry)
    await refresh_term_stats([lost])
    assert {r["shard"] for r in await _rollup(entry)} == {lost}
    drop_lost = content_restore._drop_lost
    fenced: list[tuple[str, int]] = []

    async def fenced_then_dropped(lost_shard: Shard, **kw: Any) -> str:
        fenced.append(await _placed(old, entry))
        return await drop_lost(lost_shard, **kw)

    monkeypatch.setattr(content_restore, "_drop_lost", fenced_then_dropped)

    report = await content_restore.restore_shard(lost)
    try:
        assert report.target not in (0, lost)
        assert (report.namespaces, report.dropped, report.unknown) == (1, 3, 0)
        assert report.left_over == ""
        new = await content_directory.writer_client(report.target)
        # Every head and segment the lost shard served, with every field.
        assert await _rows(new, entry) == served
        for e in (gone, moved):
            rows = await new.query_one(
                "SELECT count() AS n FROM heads WHERE ns_id = {ns_id:UInt64}", {"ns_id": e.ns_id}
            )
            assert rows is not None and rows["n"] == 0
            assert (await _placed(new, e))[0] == "dropped"
        # An id no directory row names loses its batch logs and leases; one placed on
        # another shard keeps them, which that shard's writers still use.
        assert await _logged(gone) == [] and await _leases(gone) == 0
        assert await _logged(moved) != [] and await _leases(moved) > 0
        # The hour markers stay: the stored-bytes quota reads its hour by them.
        assert set(await metering_store.markers(new)) == measures
        # The org's org list rows the backup held are gone from the copy.
        assert await _org_rows(new, entry.org_id) == 0
        # Another cell's namespace leaves the restored copy, its row `dropped` for its cell.
        assert await _epochs(new, theirs) == 0
        placed = (await content_placement.rows(new, theirs.org_id, [theirs.ns_id]))[theirs.ns_id]
        assert (placed.state, placed.cell, placed.org) == ("dropped", theirs.cell, "")
        stale = await ch.get_client().query_all(
            f"SELECT started_at FROM {mirrors.LISTINGS} FINAL "
            "WHERE org = {org:String} AND namespace = 'docs'",
            {"org": org},
        )
        assert [r["started_at"].year for r in stale] == [1970]
        row = await permission_feeds.read(feed)
        assert row is not None and row.gap_at is not None and row.gap_at > listed_at
        assert (row.cursor, row.t0) == ("c0", listed_at)

        content_directory.clear()
        back = await content_directory.read_for_write(org, "docs")
        assert (back.state, back.generation) == ("active", entry.generation + 2)
        assert {r.shard for r in back.shards} == {report.target}
        assert (await _current(back, SECOND)).state == "live"
        assert await _placed(new, back) == ("active", entry.generation + 2)
        # The lost shard's rows stayed fenced until the run dropped its database.
        assert fenced == [("restoring", entry.generation + 1)]
        lost_shard = await content_directory.get_shard(lost)
        admin = await content_directory.warehouse_client(lost_shard.warehouse)
        databases = {
            str(r["name"]) for r in await admin.query_all("SELECT name FROM system.databases")
        }
        assert lost_shard.database not in databases
        assert (await content_directory.get_shard(report.target)).database in databases
        states = {
            int(r["shard"]): str(r["state"])
            for r in await pg.fetch(
                "SELECT shard, state FROM loom.content_shards WHERE shard = ANY($1::bigint[])",
                [lost, report.target],
            )
        }
        assert states == {lost: content_directory.REPLACED, report.target: "active"}
        # The move ended with it: the restore kept no copy of `moved`, which no erasure
        # step then waits for.
        assert await content_moves.open_move(org, "moved") is None
        assert await content_moves.draining(org, "moved", moved.ns_id) == []
        assert await _run_row(lost, "") == {"step": "done", "target": report.target}
        # No pass reaches the lost shard again, nor another restore of it: a run on it does
        # only the last step again, which finds nothing left.
        served_shards = await content_directory.serving_shards()
        assert report.target in served_shards and lost not in served_shards
        with pytest.raises(ShardRefused, match="replaced by a restore already"):
            await content_restore.restore_shard(lost, backup="b1")
        monkeypatch.setattr(content_restore, "_drop_lost", drop_lost)
        again = await content_restore.restore_shard(lost)
        assert (again.target, again.namespaces, again.left_over) == (report.target, 0, "")
        assert (await content_restore.plan(lost))["left_over"] == ""
        # The term statistics are the new shard's, written whole before it served.
        page = await term_stats_store.namespace_page(
            new, entry.org_id, entry.ns_id, 0, content_term_stats.PAGE
        )
        assert page
        rollup = await _rollup(entry)
        assert {r["shard"] for r in rollup} == {report.target}
        counted = {(r["term"], r["chunks"], r["postings"]) for r in rollup}
        # A term the deleted document alone held counts nothing and is written deleted.
        held = [r for r in page if r["term"] == 0 or r["chunks"] or r["postings"]]
        assert counted == {(r["term"], r["chunks"], r["postings"]) for r in held}

        # The next write lands on the new shard, in an epoch above every head it holds.
        top = max(cb.epoch_of(h["head_version"]) for h in served["heads"])
        assert await cw.submit(back, [_write(back, THIRD, "third notes")]) == [None]
        third = await _current(back, THIRD)
        assert third.state == "live" and cb.epoch_of(third.head_version) > top + 1
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def test_one_orgs_namespaces_come_back_in_place_and_no_other_org_changes(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A per-org run waits out the directory caches and the longest read, and the org lists'
    # readers once it dropped a set.
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.5)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 5.0)
    monkeypatch.setattr(org_lists, "_wait_s", lambda: 0.05)
    # No org check runs: it drops a set under a model no namespace serves, as these are.
    monkeypatch.setattr(org_lists, "start_check", lambda _entry: None)
    shard_id = shards.pooled[0]
    a = await directory_cases.place(unique_org("cr-org-a"), "docs", shard_id)
    b = await directory_cases.place(unique_org("cr-org-b"), "docs", shard_id)
    # Both orgs hold an org lists' set, whose sums count members of their rows here.
    await org_lists_store.insert(
        [
            org_lists_store.record_row(e.org, e.org_id, "m", 1, GENERATION, lists=1, dim=4)
            for e in (a, b)
        ]
    )
    c = await content_directory.writer_client(shard_id)
    for e in (a, b):
        assert await cw.submit(e, [_write(e, FIRST, "first notes")]) == [None]
        await _code_org_row(c, e)
    listed_at = datetime.now(UTC)
    feeds = {e.org: FeedKey(e.org, e.namespace, str(uuid.uuid4())) for e in (a, b)}
    for key in feeds.values():
        await permission_feeds.listed(key, started_at=listed_at, cursor="c0")
    await _backed_up(monkeypatch, shard_id)
    for e in (a, b):
        assert await cw.submit(e, [_write(e, SECOND, "second notes")]) == [None]
    tables = ("heads", "segments", "chunk_terms", "postings", "term_df", "vectors")
    a_served, b_served = await _rows(c, a, tables), await _rows(c, b, tables)
    assert a_served["postings"] and a_served["term_df"]
    b_placed = await _placed(c, b)
    # A's usage since the backup: its second batch's bytes, an hour's stored bytes and
    # search CPU; and a count of live documents 3 above its heads.
    hour, ns = metering_store.this_hour(), (a.org_id, a.ns_id, a.org, a.namespace)
    since = [
        metering_store.row(*ns, cm.STORED_BYTES, 5000, hour=hour),
        metering_store.row(*ns, cm.SEARCH_CPU, 777, hour=hour),
        metering_store.count_row(*ns, cm.DOCUMENTS, 3),
    ]
    await metering_store.insert(c, since, f"it-usage-{a.org}")
    a_usage = await _usage(c, a)
    assert {r["metric"] for r in a_usage} >= {cm.WRITTEN_BYTES, cm.STORED_BYTES, cm.SEARCH_CPU}
    assert await content_postings.documents(c, a.org_id, a.ns_id) == (2, 5)
    # A's rows lost on the shard: the backup brings the first back, the logs the second.
    patched = content_masking.PATCHED_TABLES
    await restore_store.delete_pairs(c, ("heads", "segments"), {(a.org_id, a.ns_id)}, patched)
    assert await _rows(c, a) == {"heads": [], "segments": []}

    report = await content_restore.restore_org(shard_id, a.org)

    assert (report.target, report.namespaces, report.dropped) == (shard_id, 1, 0)
    assert report.batches >= 2
    assert await _rows(c, a, tables) == a_served
    assert await _rows(c, b, tables) == b_served
    assert await _placed(c, b) == b_placed
    # A's usage rows stay as the shard took them, and its count is moved to its heads.
    assert await _usage(c, a) == a_usage
    assert await content_postings.documents(c, a.org_id, a.ns_id) == (2, 2)
    assert await _placed(c, a) == ("active", a.generation + 2)
    # A's set went, since its sums may count members the restored rows lack, and so did
    # A's org list rows on the shard; B's set and rows stay.
    assert await org_lists_store.holders([a.org_id, b.org_id]) == {b.org_id}
    assert (await _org_rows(c, a.org_id), await _org_rows(c, b.org_id)) == (0, 1)
    content_directory.clear()
    back = await content_directory.read_for_write(a.org, "docs")
    assert (back.state, back.generation, back.shards) == ("active", a.generation + 2, a.shards)
    other = await content_directory.read_for_write(b.org, "docs")
    assert (other.state, other.generation) == ("active", b.generation)
    assert await _run_row(shard_id, a.org) == {"step": "done", "target": 0}
    # The restored org's feed takes a gap; the other org's keeps its evidence.
    restored = await permission_feeds.read(feeds[a.org])
    untouched = await permission_feeds.read(feeds[b.org])
    assert restored is not None and restored.gap_at is not None
    assert untouched is not None and untouched.gap_at is None
    databases = await c.query_all("SELECT name FROM system.databases")
    scratch = f"{(await content_directory.get_shard(shard_id)).database}_restore"
    assert not [r["name"] for r in databases if r["name"].startswith(scratch)]

    assert await cw.submit(back, [_write(back, THIRD, "third notes")]) == [None]
    assert (await _current(back, THIRD)).state == "live"


def _held_value(uri: str, state: str, version: int) -> dict[str, Any]:
    """The held row of one value of `uri` as a carry takes it: sealed while held, with no
    sealed span once purged."""
    sealed = state == "held"
    return {
        "source_uri": uri,
        "match_hmac": "m1",
        "item_id": "m1",
        "placeholder_ref": "m1",
        "kind": "email",
        "revision": 1,
        "state": state,
        "preview_enc": "around the value" if sealed else "",
        "sealed_span": "the value" if sealed else "",
        "version": version,
    }


async def test_a_held_values_purge_after_the_backup_stays_purged_after_a_restore(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No batch log carries a purge's delete of the value's older row versions: the restore
    deletes them again, so the backup brings back no sealed value. Fails where the restore
    leaves them."""
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.5)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 5.0)
    monkeypatch.setattr(org_lists, "_wait_s", lambda: 0.05)
    monkeypatch.setattr(org_lists, "start_check", lambda _entry: None)
    shard_id = shards.pooled[0]
    e = await directory_cases.place(unique_org("cr-purged"), "docs", shard_id)
    c = await content_directory.writer_client(shard_id)
    assert await cw.submit(e, [_write(e, FIRST, "first notes")]) == [None]
    v = (await _current(e, FIRST)).content_version

    def carry(state: str, version: int) -> Entry:
        rows = {"knowledge_held_items": (_held_value(FIRST, state, version),)}
        return Entry(FIRST, Op.CARRY, content_version=v, rows=rows)

    assert await cw.submit(e, [carry("held", 1)]) == [None]
    await _backed_up(monkeypatch, shard_id)
    assert await cw.submit(e, [carry("purged", 2)]) == [None]
    await shard_carried.drop_superseded(c, e.org_id, e.ns_id, doc_address(FIRST), "m1", 2)
    read = f"SELECT state, sealed_span FROM knowledge_held_items WHERE {_NS} ORDER BY version"
    params = {"org_id": e.org_id, "ns_id": e.ns_id}
    assert [tuple(r.values()) for r in await c.query_all(read, params)] == [("purged", "")]

    report = await content_restore.restore_org(shard_id, e.org)

    assert report.namespaces == 1
    assert [tuple(r.values()) for r in await c.query_all(read, params)] == [("purged", "")]


async def test_a_batch_the_backup_holds_in_part_comes_back_whole_and_term_df_is_recounted(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost = shards.pooled[0]
    entry = await directory_cases.place(unique_org("cr-part"), "docs", lost)
    text = "ranking notes on lexical scoring and lexical ranking"
    assert await cw.submit(entry, [_write(entry, FIRST, text)]) == [None]
    old = await _client(entry)
    tables = ("heads", "segments", "chunk_terms", "postings", "term_df", "embed_queue")
    served = await _rows(old, entry, tables)
    assert served["postings"] and served["term_df"] and served["embed_queue"]
    model = entry.models[0]
    assert await vector_store.unembedded(old, entry.org_id, entry.ns_id, model) == 1
    assert await content_postings.documents(old, entry.org_id, entry.ns_id) == (1, 1)
    # The backup copied the batch's heads and none of its text, terms, queue rows or counts,
    # as a backup that copied those tables before the batch and `heads` after it does.
    lexical = ("segments", "chunk_terms", "postings", "term_df", "embed_queue", "metering")
    await restore_store.delete_pairs(
        old, lexical, {(entry.org_id, entry.ns_id)}, content_masking.PATCHED_TABLES
    )
    await _backed_up(monkeypatch, lost)

    report = await content_restore.restore_shard(lost)
    try:
        new = await content_directory.writer_client(report.target)
        # The text, terms and queue rows from the batch log; `term_df` recounted from the
        # postings, the count of chunks without a vector from the chunks, and the count of
        # live documents from the heads.
        assert await _rows(new, entry, tables) == served
        assert await vector_store.unembedded(new, entry.org_id, entry.ns_id, model) == 1
        assert await content_postings.documents(new, entry.org_id, entry.ns_id) == (1, 1)
        assert report.rows >= len(served["segments"]) + len(served["postings"])
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def test_queue_rows_the_drain_settled_after_the_backup_are_not_sent_again(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost = shards.pooled[0]
    entry = await directory_cases.place(unique_org("cr-drained"), "docs", lost)
    model = entry.models[0]
    written = [_write(entry, FIRST, "kept notes"), _write(entry, SECOND, "ended notes")]
    assert await cw.submit(entry, written) == [None, None]
    await _backed_up(monkeypatch, lost)
    # After the backup the second document ends, and the drain lands the first one's vector
    # and deletes both queue rows, deletes the batch logs do not hold.
    second = await _current(entry, SECOND)
    over = Read(second.content_version, second.head_version)
    delete = Entry(SECOND, Op.DELETE, over=over, content_version=second.content_version)
    assert await cw.submit(entry, [delete]) == [None]
    for state in (embed_drain._fair, embed_drain._cannot, embed_drain._spend):
        state.clear()
    drained = await embed_drain.drain([lost])
    assert (drained.landed, drained.ended) == (1, 1)
    old = await _client(entry)
    assert await vector_store.unembedded(old, entry.org_id, entry.ns_id, model) == 0

    report = await content_restore.restore_shard(lost)
    try:
        new = await content_directory.writer_client(report.target)
        found = await _rows(new, entry, ("vectors", "embed_queue"))
        assert len(found["vectors"]) == 1 and found["embed_queue"] == []
        assert await vector_store.unembedded(new, entry.org_id, entry.ns_id, model) == 0
        # The next pass walks the shards that serve, sends nothing and takes no count off. It
        # reads the directory and the registry afresh, as a process does once it hears of
        # the run's changes.
        failed: list[str] = []
        monkeypatch.setattr(pass_context, "note_failure", lambda _e, what="": failed.append(what))
        content_directory.clear()
        again = await embed_drain.drain()
        assert (again.embedded, again.tokens, again.ended, failed) == (0, 0, 0, [])
        assert (await _rows(new, entry, ("vectors",)))["vectors"] == found["vectors"]
        assert await vector_store.unembedded(new, entry.org_id, entry.ns_id, model) == 0
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def test_a_queue_row_put_back_beside_a_parked_row_under_its_model_is_deleted(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost = shards.pooled[0]
    entry = await directory_cases.place(unique_org("cr-parked"), "docs", lost)
    assert await cw.submit(entry, [_write(entry, FIRST, "parked notes")]) == [None]
    old = await _client(entry)
    # The chunk's queue rows are parked before the backup, as the drain parks those under
    # the model a switch moves to. The batch log still holds them at their queued time, so
    # the replay puts them back beside the parked rows.
    queued = await restore_store.queue_page(old, entry.org_id, entry.ns_id, None, 10)
    assert queued and not any(settled for _, settled in queued)
    await embed_queue.park(old, entry.org_id, entry.ns_id, [row for row, _ in queued])
    assert await restore_store.queue_page(old, entry.org_id, entry.ns_id, None, 10) == []
    parked = await _rows(old, entry, ("embed_queue",))
    assert len(parked["embed_queue"]) == len(queued)
    await _backed_up(monkeypatch, lost)

    report = await content_restore.restore_shard(lost)
    try:
        new = await content_directory.writer_client(report.target)
        assert await restore_store.queue_page(new, entry.org_id, entry.ns_id, None, 10) == []
        assert await _rows(new, entry, ("embed_queue",)) == parked
    finally:
        await cw.shut_down()
        await _drop(report.target)


@pytest.mark.parametrize("held", [False, True], ids=["free", "held"])
async def test_a_batch_of_unknown_outcome_ends_again_under_a_later_user_erasure(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Held: an active hold names bob's document, so the run leaves his version as the
    erasure's step would have, and writes the step's wait, which the release leg runs."""
    lost = shards.pooled[0]
    org = unique_org("cr-unknown")
    entry = await directory_cases.place(org, "docs", lost)
    await _backed_up(monkeypatch, lost)
    assert await cw.submit(entry, [_write(entry, FIRST, "ann's notes")]) == [None]
    assert await cw.submit(entry, [_write(entry, BOB, "bob's notes", user="bob")]) == [None]

    # A holder one epoch up logged bob's batch again and stopped before any record of it.
    cell = ch.get_client()
    logs = await _logged(entry)
    newest = max((r for r in logs if r.kind == batch_logs.BATCH), key=lambda r: r.head_version)
    version = cb.head_version(cb.epoch_of(max(r.head_version for r in logs)) + 1, 0)
    rows = {
        table: [{**r, "head_version": version} if "head_version" in r else r for r in found]
        for table, found in cb.rows_of(newest.payload).items()
    }
    unknown = batch_logs.Log(
        entry.org_id,
        entry.ns_id,
        entry.org,
        0,
        version,
        batch_logs.BATCH,
        True,
        cb.payload(rows),
        datetime.now(UTC),
    )
    await batch_logs.write(cell, unknown)
    # Bob's erasure, still running when the restore starts.
    erasure = uuid.uuid4()
    await cell.insert(
        "loom.erasure_requests",
        [
            {
                "id": erasure,
                "org": org,
                "scope_type": "user_id",
                "scope_value": "bob",
                "requester": "it",
                "status": "in_progress",
                "version": 1,
            }
        ],
    )
    if held:
        await pg.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, placed_at, "
            "updated_at, version, targets) VALUES ($1, 'docs', 1, 'active', now(), now(), 1, $2)",
            org,
            f'[["document", "{BOB}", ""]]',
        )

    report = await content_restore.restore_shard(lost)
    try:
        assert report.unknown == 1
        content_directory.clear()
        back = await content_directory.read_for_write(org, "docs")
        new = await content_directory.writer_client(report.target)
        keys = {"org_id": entry.org_id, "ns_id": entry.ns_id, "doc": doc_address(BOB)}
        head_sql = (
            "SELECT * FROM heads FINAL WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
            " AND doc_key = {doc:FixedString(16)}"
        )
        waits_sql = (
            "SELECT hold, erasure, user_id, done FROM hold_waits FINAL WHERE org_id = "
            "{org_id:UInt64} AND ns_id = {ns_id:UInt64} AND doc_key = {doc:FixedString(16)}"
        )
        row = await new.query_one(head_sql, keys)
        assert row is not None
        waits = await new.query_all(waits_sql, keys)
        if held:
            assert (row["state"], row["head_version"]) == ("live", version)
            assert [(w["hold"], w["erasure"], w["user_id"], w["done"]) for w in waits] == [
                (1, erasure, "bob", 0)
            ]
            # Once the hold is let go, the release leg runs the wait the restore wrote.
            await pg.execute("UPDATE loom.legal_holds SET state = 'released' WHERE org = $1", org)
            released = content_holds.Released()
            await content_erasure.finish_waits(released, float("inf"))
            assert (released.waits, released.failed, released.unreadable) == (1, [], 0)
            row = await new.query_one(head_sql, keys)
            assert row is not None and row["state"] == "erased"
            assert [w["done"] for w in await new.query_all(waits_sql, keys)] == [1]
            return
        assert waits == []
        # Above the unknown batch, at the epoch the restore gave the bucket.
        erased_at = cb.head_version(cb.epoch_of(version) + 1, 0)
        assert (row["state"], row["head_version"]) == ("erased", erased_at)
        for column, value in cb.ERASED_COLUMNS.items():
            assert _as_bytes(row[column]) == _as_bytes(value), column
        assert (await _current(back, FIRST)).state == "live"

        # The next holder starts above the erased head.
        assert await cw.submit(back, [_write(back, THIRD, "third notes")]) == [None]
        third = await _current(back, THIRD)
        assert cb.epoch_of(third.head_version) > cb.epoch_of(erased_at)
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def test_a_run_stopped_midway_comes_back_the_same_when_started_again(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost = shards.pooled[0]
    org = unique_org("cr-resume")
    entry = await directory_cases.place(org, "docs", lost)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    await _backed_up(monkeypatch, lost)
    for uri, text in ((SECOND, "second notes"), (THIRD, "third notes")):
        assert await cw.submit(entry, [_write(entry, uri, text)]) == [None]
    tables = ("heads", "segments", "chunk_terms", "postings", "term_df")
    served = await _rows(await _client(entry), entry, tables)
    # A read ends at the row whose payload brings it to its bytes.
    logs = await _logged(entry)
    first = len(logs[0].payload.encode())
    for max_bytes, n in ((1, 1), (first, 1), (first + 1, 2)):
        page = await batch_logs.page(
            ch.get_client(), entry.org_id, entry.ns_id, 0, SINCE, None, 100, max_bytes
        )
        assert page == logs[:n]
    # One logged batch a read, cut by its bytes, and a page; the run stops after its first
    # page went in, and again at its recount once started again.
    monkeypatch.setattr(settings, "content_restore_page_rows", 100)
    monkeypatch.setattr(settings, "content_restore_page_bytes", 1)
    insert_page = content_restore._insert_page
    recount_now = content_recount.recount_now
    stops = ["page", "recount"]

    async def page_then_stop(*args: Any) -> None:
        await insert_page(*args)
        if stops[:1] == ["page"]:
            stops.pop(0)
            raise RuntimeError("stopped")

    async def stop_at_recount(*args: Any) -> int:
        if stops == ["recount"]:
            stops.pop(0)
            raise RuntimeError("stopped")
        return await recount_now(*args)

    monkeypatch.setattr(content_restore, "_insert_page", page_then_stop)
    monkeypatch.setattr(content_recount, "recount_now", stop_at_recount)
    for _ in stops[:]:
        with pytest.raises(RuntimeError, match="stopped"):
            await content_restore.restore_shard(lost)
        run = await _run_row(lost, "")
        assert run["step"] == "restored" and run["target"] not in (0, lost)
        assert await _state(entry) == "restoring"

    report = await content_restore.restore_shard(lost)
    try:
        assert report.target == run["target"] and report.namespaces == 1
        new = await content_directory.writer_client(report.target)
        assert await _rows(new, entry, tables) == served
        assert await _run_row(lost, "") == {"step": "done", "target": report.target}
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def test_a_shards_namespaces_come_back_at_once_and_a_failed_one_alone_waits(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 2 at a time, two of three namespaces replay at once; the one whose step fails
    stays `restoring` while the others serve, and the run started again brings it back."""
    lost = shards.pooled[0]
    org = unique_org("cr-at-once")
    entries = [await directory_cases.place(org, name, lost) for name in ("a", "b", "c")]
    for e in entries:
        assert await cw.submit(e, [_write(e, FIRST, f"{e.namespace} first notes")]) == [None]
    await _backed_up(monkeypatch, lost)
    for e in entries:
        assert await cw.submit(e, [_write(e, SECOND, f"{e.namespace} second notes")]) == [None]
    tables = ("heads", "segments", "postings", "term_df")
    served = {e.namespace: await _rows(await _client(e), e, tables) for e in entries}
    monkeypatch.setattr(settings, "knowledge_content_recount_now_concurrency", 2)
    replay, spaces = content_restore._replay, content_restore.spaces_whole
    running, most, failing = 0, 0, ["b"]

    async def counted(*args: Any) -> Any:
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            await asyncio.sleep(0.2)
            return await replay(*args)
        finally:
            running -= 1

    async def fails_once(c: Any, entry: content_directory.Entry, *args: Any) -> None:
        if entry.namespace in failing:
            failing.remove(entry.namespace)
            raise RuntimeError("stopped")
        await spaces(c, entry, *args)

    monkeypatch.setattr(content_restore, "_replay", counted)
    monkeypatch.setattr(content_restore, "spaces_whole", fails_once)
    with pytest.raises(RuntimeError, match="stopped"):
        await content_restore.restore_shard(lost)
    assert most == 2
    assert [await _state(e) for e in entries] == ["active", "restoring", "active"]

    report = await content_restore.restore_shard(lost)
    try:
        assert report.namespaces == 1
        new = await content_directory.writer_client(report.target)
        for e in entries:
            assert await _state(e) == "active"
            assert await _rows(new, e, tables) == served[e.namespace]
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def test_a_replay_read_reads_only_the_payloads_it_returns(shards: Shards) -> None:
    cell = ch.get_client()
    org_id, at = random.randrange(1, 1 << 40), datetime.now(UTC).replace(microsecond=0)
    logs = [
        batch_logs.Log(
            org_id, 1, "acme", 0, cb.head_version(1, i), batch_logs.BATCH, True, "x" * (1 << 20), at
        )
        for i in range(40)
    ]
    await asyncio.gather(*(batch_logs.write(cell, log) for log in logs))
    tag = f"it-replay-read-{uuid.uuid4().hex[:8]}"
    with ch.query_tag(tag):
        page = await batch_logs.page(cell, org_id, 1, 0, SINCE, None, 40, 1)
    assert page == logs[:1]
    await cell.execute("SYSTEM FLUSH LOGS query_log")
    read = await cell.query_one(
        "SELECT read_bytes FROM system.query_log WHERE type = 'QueryFinish' "
        "AND position(log_comment, {tag:String}) > 0",
        {"tag": tag},
    )
    # The cut reads the payloads' sizes alone, and the page one granule of payloads at most
    # (10 MiB by default), never the 40 MiB of every row the read looked at.
    assert read is not None and int(read["read_bytes"]) < 20 << 20


async def test_a_replaced_shards_database_is_told_from_every_serving_shard_by_its_uuid(
    shards: Shards,
) -> None:
    live = await content_directory.get_shard(shards.pooled[1])
    # A replaced shard's record naming the database a serving shard is registered in, as
    # when a later restore took the name the loss left free: that shard's, never left over,
    # through any warehouse row naming its service.
    replaced = dataclasses.replace(
        live, shard=live.shard + 10_000, state=content_directory.REPLACED
    )
    assert await content_restore.leftover(replaced) is None
    alias = f"{live.warehouse}-alias"
    await content_restore.register_warehouse(alias, shards.search, "", "")
    assert await content_restore.leftover(dataclasses.replace(replaced, warehouse=alias)) is None
    assert live.database in await restore_store.databases(
        await content_directory.warehouse_client(live.warehouse)
    )
    # A database no serving shard is registered in is left over.
    name = f"{live.database}_left"
    orphan = dataclasses.replace(replaced, database=name)
    admin = await content_directory.warehouse_client(live.warehouse)
    await admin.execute(f"CREATE DATABASE {quote_identifier(name)}")
    try:
        await admin.execute(
            f"CREATE TABLE {quote_identifier(name)}.placement AS "
            f"{quote_identifier(live.database)}.placement"
        )
        left = await content_restore.leftover(orphan)
        assert left is not None and not left.shared and left.ours == [] and not left.unread
        assert left.describe().endswith(
            f"`loom content restore --shard {orphan.shard} --apply` drops it"
        )
        # A damaged one, whose `placement` table does not read, is named and kept whole:
        # whether another cell serves from it is not known.
        await admin.execute(f"DROP TABLE {quote_identifier(name)}.placement SYNC")
        left = await content_restore.leftover(orphan)
        assert left is not None and left.unread
        text = await content_restore._drop_lost(orphan)
        assert "whose placement table was not read" in text
        assert f"run DROP DATABASE IF EXISTS `{name}` SYNC" in text
        assert name in await restore_store.databases(admin)
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {quote_identifier(name)} SYNC")
    # A database its service no longer holds leaves nothing.
    assert await content_restore.leftover(orphan) is None


async def test_a_namespace_a_drop_took_after_the_run_read_it_is_refused(shards: Shards) -> None:
    entry = await directory_cases.place(unique_org("cr-race"), "docs", shards.pooled[0])
    async with content_directory.writing() as w:
        await content_directory.set_state(w, entry.org, entry.namespace, "dropping")
    with pytest.raises(ShardRefused, match="is dropping: retry after it"):
        async with content_directory.writing() as w:
            await content_directory.start_restore(w, entry)
    assert await _state(entry) == "dropping"


async def test_a_namespace_deleted_after_the_run_read_it_is_left_out(shards: Shards) -> None:
    entry = await directory_cases.place(unique_org("cr-gone"), "docs", shards.pooled[0])
    async with content_directory.writing() as w:
        restoring = await content_directory.start_restore(w, entry)
    assert restoring is not None and restoring.state == "restoring"
    # Its org is deleted, and its directory row with it.
    await pg.execute(
        "DELETE FROM loom.content_namespaces WHERE org = $1 AND namespace = $2",
        entry.org,
        entry.namespace,
    )
    async with content_directory.writing() as w:
        assert await content_directory.start_restore(w, entry) is None
    with pytest.raises(ShardRefused, match="was deleted while it was restored: run the"):
        async with content_directory.writing() as w:
            await content_directory.end_restore(w, restoring, entry.generation + 2)


async def _copied_to(entry: content_directory.Entry, target: int) -> None:
    """`entry`'s move to `target` stopped after its bulk copy."""

    async def stopped(_run: Any) -> None:
        raise ConnectionError("the target shard went away")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_move, "_catch_up", stopped)
        with pytest.raises(ConnectionError):
            await content_move.move(entry.org, entry.namespace, target)


async def _moves(org: str) -> dict[str, tuple[str, bool]]:
    rows = await pg.fetch(
        "SELECT namespace, step, ended_at IS NOT NULL AS ended FROM loom.content_moves "
        "WHERE org = $1",
        org,
    )
    return {str(r["namespace"]): (str(r["step"]), bool(r["ended"])) for r in rows}


async def test_a_moves_target_restored_whole_loses_what_the_move_copied_and_the_move_ends(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup taken while a move copied holds its rows and no `placement` row of them: the
    restore deletes them, whether or not the move's row is still there. An erasure that
    aborted a move onto the lost shard ends it once the restore replaced the shard. A move
    run while the restore runs does not flip onto the shard, and a run after it aborts the
    move and moves the namespace again."""
    org = unique_org("cr-moved")
    lost, source = shards.pooled
    kept = await directory_cases.place(org, "kept", lost)
    moving = await directory_cases.place(org, "moving", source)
    erased = await directory_cases.place(org, "erased", source)
    deleted = await directory_cases.place(org, "deleted", source)
    for e in (kept, moving, erased, deleted):
        assert await cw.submit(e, [_write(e, FIRST, f"{e.namespace} notes")]) == [None]
    for e in (moving, erased, deleted):
        await _copied_to(e, lost)
    old = await content_directory.writer_client(lost)
    for e in (moving, erased, deleted):
        assert await _rows(old, e) != {"heads": [], "segments": []}, e.namespace
    await _backed_up(monkeypatch, lost)

    async def mark(_conn: Any) -> None:
        return None

    # An erasure aborts its move and marks its copy on the lost shard `dropping`, then the
    # org's deletion deletes the move's row.
    assert await content_erasure.drop_namespaces(org, ["deleted"], mark=mark) == 1
    await pg.execute_in_transaction(
        "DELETE FROM loom.content_moves WHERE org = $1 AND namespace = 'deleted'", org
    )
    # The erasure aborts the move, then cannot mark the lost target's copy `dropping`.
    writer = content_directory.writer_client

    async def gone(shard_id: int) -> ch.ContentShardClient:
        if shard_id == lost:
            raise ConnectionError("the target shard is lost")
        return await writer(shard_id)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_directory, "writer_client", gone)
        with pytest.raises(ConnectionError):
            await content_erasure.drop_namespaces(org, ["erased"], mark=mark)
    assert await _moves(org) == {"moving": ("copied", False), "erased": ("aborted", False)}
    # The stopped move runs again while the restore runs, its target's service answering.
    restore_database = content_restore._restore_database
    refused: list[str] = []

    async def moved_meanwhile(*args: Any) -> Any:
        with pytest.raises(ShardRefused) as found:
            await content_move.move(org, "moving")
        refused.append(str(found.value))
        return await restore_database(*args)

    monkeypatch.setattr(content_restore, "_restore_database", moved_meanwhile)

    report = await content_restore.restore_shard(lost)
    try:
        assert refused == ["a shard the move flips is not active: run the move after its restore"]
        new = await content_directory.writer_client(report.target)
        assert (await _rows(new, kept))["heads"]
        for e in (moving, erased, deleted):
            assert await _rows(new, e) == {"heads": [], "segments": []}, e.namespace
        # The erasure ends the move and drops the namespace on its source.
        assert await content_erasure.drop_namespaces(org, ["erased"], mark=mark) == 1
        assert (await _moves(org))["erased"] == ("aborted", True)

        async def waits(_run: Any, _backup: str) -> str:
            return "a backup"

        monkeypatch.setattr(content_move, "_backed_up", waits)
        # This process may still hold the registry with the new shard `closed`, as the
        # restore left it before its last step.
        content_directory.clear()
        # The refused move left the namespace serving from its source.
        [still] = await content_directory.org_entries(org, ["moving"])
        assert (still.state, still.shard_ids()) == ("moving", (source,))
        assert (await _moves(org))["moving"] == ("caught_up", False)
        moved = await content_move.move(org, "moving", report.target)
        assert (moved.target, moved.step) == (report.target, "flipped")
        steps = await pg.fetch(
            "SELECT step, ended_at IS NOT NULL AS ended FROM loom.content_moves "
            "WHERE org = $1 AND namespace = 'moving' ORDER BY started_at",
            org,
        )
        assert [(r["step"], r["ended"]) for r in steps] == [
            ("aborted", True),
            ("flipped", False),
        ]
        on_source = await content_directory.writer_client(source)
        assert await _rows(new, moving) == await _rows(on_source, moving)
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def test_a_move_whose_drop_was_claimed_ends_after_a_whole_restore_of_its_target(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move flipped onto the lost shard and claimed its drop, then stopped before the
    source's row turned `dropping`. A whole restore of its target from a backup since the
    flip points the move at the new shard, so its run, with the lost service gone, drops the
    source copy and ends, and the namespace moves again. A restore stopped once it pointed
    the move still names it, in its dry run and when it runs again, and no claimed move onto
    the new shard since."""
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.2)
    monkeypatch.setattr(org_lists, "start_check", lambda _entry: None)
    org = unique_org("cr-claimed")
    lost, source = shards.pooled
    entry = await directory_cases.place(org, "moved", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]

    async def backed_up(_run: Any, _backup: str) -> str:
        return ""

    claim = content_move._claim_drop

    async def claimed_then_stopped(run: Any) -> str:
        assert await claim(run) == ""
        raise ConnectionError("the run stopped after its claim")

    monkeypatch.setattr(content_move, "_backed_up", backed_up)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_move, "_claim_drop", claimed_then_stopped)
        with pytest.raises(ConnectionError):
            await content_move.move(org, "moved", lost)
    assert await _moves(org) == {"moved": ("dropping", False)}
    on_source = await content_directory.writer_client(source)
    assert (await _placed(on_source, entry))[0] == "draining"
    # The backup the claim waited for, taken since the flip.
    await _backed_up(monkeypatch, lost)
    # The dry run and the report name the namespace whose move still drops its source copy.
    assert (await content_restore.plan(lost))["moves_to_finish"] == [f"{org}/moved"]

    async def stopped(_lost: Any) -> str:
        raise ConnectionError("the run stopped before its last step")

    # The run stops after the transaction that pointed the move at the new shard.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_restore, "_drop_lost", stopped)
        with pytest.raises(ConnectionError):
            await content_restore.restore_shard(lost)
    # A new process, as a dry run is, reads the lost shard `replaced`.
    content_directory.clear()
    # Another org's move onto the new shard, stopped once it claimed its drop: the restore
    # did not point it, so neither its dry run nor the run started again names it.
    run = await restore_store.open_run(lost, "")
    assert run is not None
    other = unique_org("cr-claimed-other")
    elsewhere = await directory_cases.place(other, "other", source)
    assert await cw.submit(elsewhere, [_write(elsewhere, FIRST, "other notes")]) == [None]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_move, "_claim_drop", claimed_then_stopped)
        with pytest.raises(ConnectionError):
            await content_move.move(other, "other", run.target)
    assert await _moves(other) == {"other": ("dropping", False)}
    assert (await content_restore.plan(lost))["moves_to_finish"] == [f"{org}/moved"]

    report = await content_restore.restore_shard(lost)

    try:
        assert report.moves_to_finish == [f"{org}/moved"]
        target = await pg.fetchval("SELECT target FROM loom.content_moves WHERE org = $1", org)
        assert target == report.target
        writer = content_directory.writer_client

        async def gone(shard_id: int) -> ch.ContentShardClient:
            if shard_id == lost:
                raise ConnectionError("the target shard is lost")
            return await writer(shard_id)

        monkeypatch.setattr(content_directory, "writer_client", gone)
        # The run waits this and the directory caches' staleness bound before the source's
        # row turns `dropping`.
        monkeypatch.setattr(settings, "ch_timeout_read_s", 1.0)
        content_directory.clear()
        moved = await content_move.move(org, "moved")
        assert (moved.target, moved.step) == (report.target, "dropping")
        assert moved.waiting.startswith("the source shard's masking pass")
        assert (await _placed(on_source, entry))[0] == "dropping"
        await content_masking.mask_shard(source, content_masking.Result())
        assert (await content_move.move(org, "moved")).step == "dropped"
        assert await _moves(org) == {"moved": ("dropped", True)}
        [back] = await content_directory.org_entries(org, ["moved"])
        assert (back.state, back.shard_ids()) == ("active", (report.target,))
        assert (await _current(back, FIRST)).state == "live"
        # The ended move holds the namespace no longer: a new one starts.
        await _copied_to(back, source)
        steps = await pg.fetch(
            "SELECT step, target, ended_at IS NOT NULL AS ended FROM loom.content_moves "
            "WHERE org = $1 ORDER BY started_at",
            org,
        )
        assert [(r["step"], r["target"], r["ended"]) for r in steps] == [
            ("dropped", report.target, True),
            ("copied", source, False),
        ]
    finally:
        await cw.shut_down()
        await _drop(report.target)


@pytest.mark.parametrize("older", [False, True], ids=["ended", "left_open"])
async def test_a_claimed_move_an_erasure_renumbered_ends_by_a_whole_restore(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, older: bool
) -> None:
    """A move flipped onto the lost shard and claimed its drop, then stopped, and an erasure
    gave its namespace a fresh id, ending the move `dropped` in that transaction. An older
    build's erasure leaves the move open, and the transaction that sets the lost shard
    `replaced` ends it `dropped`, as its next run would. Either way it holds the namespace
    no longer, and neither a whole restore's dry run nor its report names it."""
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.2)
    monkeypatch.setattr(org_lists, "start_check", lambda _entry: None)
    org = unique_org("cr-renumbered")
    lost, source = shards.pooled
    entry = await directory_cases.place(org, "moved", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]

    async def backed_up(_run: Any, _backup: str) -> str:
        return ""

    claim = content_move._claim_drop

    async def claimed_then_stopped(run: Any) -> str:
        assert await claim(run) == ""
        raise ConnectionError("the run stopped after its claim")

    monkeypatch.setattr(content_move, "_backed_up", backed_up)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_move, "_claim_drop", claimed_then_stopped)
        with pytest.raises(ConnectionError):
            await content_move.move(org, "moved", lost)
    # The backup the claim waited for, taken since the flip.
    await _backed_up(monkeypatch, lost)

    if older:
        await _erased_on_an_older_build(org, "moved")
    else:
        assert await content_erasure.drop_namespaces(org, ["moved"], mark=_no_mark) == 1
    assert (await content_directory.read_for_write(org, "moved")).ns_id != entry.ns_id
    assert await _moves(org) == {"moved": ("dropping", False) if older else ("dropped", True)}
    assert (await content_restore.plan(lost))["moves_to_finish"] == []

    report = await content_restore.restore_shard(lost)

    try:
        assert report.moves_to_finish == []
        assert await _moves(org) == {"moved": ("dropped", True)}
        # The ended move holds the namespace no longer: its next move starts anew.
        assert await content_moves.open_move(org, "moved") is None
    finally:
        await cw.shut_down()
        await _drop(report.target)


async def _no_mark(_conn: Any) -> None:
    return None


async def _erased_on_an_older_build(org: str, namespace: str) -> None:
    """A namespace erasure as a build without `content_moves.end_renumbered` runs it: the
    fresh id, with the old id's flipped move left open."""

    async def leaves_open(*_args: Any) -> None:
        return None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_moves, "end_renumbered", leaves_open)
        assert await content_erasure.drop_namespaces(org, [namespace], mark=_no_mark) == 1


@dataclasses.dataclass(frozen=True)
class _Moved:
    """An org's namespace `moved` moved from shard `source` onto shard `target`, which holds
    its namespace `kept` (moved onto `source` too where crossed), after both shards' backups
    (`taken`, the name, start and restore source of each)."""

    org: str
    source: int
    target: int
    kept: content_directory.Entry
    taken: dict[int, tuple[str, datetime, str]]


async def _moved_after_backups(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, prefix: str, *, crossed: bool = False
) -> _Moved:
    """Both namespaces hold FIRST, which only the backups and the target's copy of `moved`
    hold, as the replay reads no batch logged before a backup started, and SECOND, written
    after the flip, which the batch logs hold too. A restore reads those backups. Where
    `crossed`, `kept` moves onto `source` as `moved` moves off it, both before SECOND."""
    # A restore's fence: the directory caches' bound and the longest read. The read bound is
    # also the deadline of every read these tests send outside a statement_timeout() scope,
    # BACKUP and RESTORE included (`ch.statement_class`), and the clock read before a leased
    # write there (`rmt_carry.measure_send_clock`), so it stays high enough for a loaded
    # runner.
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.2)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 1.0)
    monkeypatch.setattr(org_lists, "_wait_s", lambda: 0.05)
    monkeypatch.setattr(org_lists, "start_check", lambda _entry: None)
    org = unique_org(prefix)
    source, target = shards.pooled
    moved = await directory_cases.place(org, "moved", source)
    kept = await directory_cases.place(org, "kept", target)
    for e in (moved, kept):
        assert await cw.submit(e, [_write(e, FIRST, f"{e.namespace} notes")]) == [None]
    # Both shards' backups start after the first batches were logged.
    await asyncio.sleep(1)
    taken = {shard_id: await _backup(shard_id) for shard_id in (source, target)}

    async def backup_of(shard: Shard, _backup: str) -> tuple[str, datetime]:
        name, started, _ = taken[shard.shard]
        return name, started

    async def waits(_run: Any, _backup: str) -> str:
        return "a backup"

    monkeypatch.setattr(content_restore, "_backup_of", backup_of)
    monkeypatch.setattr(content_restore, "_source", lambda shard, _name: taken[shard.shard][2])
    monkeypatch.setattr(content_move, "_backed_up", waits)
    assert (await content_move.move(org, "moved", target)).step == "flipped"
    if crossed:
        assert (await content_move.move(org, "kept", source)).step == "flipped"
    content_directory.clear()
    [flipped] = await content_directory.org_entries(org, ["moved"])
    [kept_now] = await content_directory.org_entries(org, ["kept"])
    assert await cw.submit(flipped, [_write(flipped, SECOND, "after the flip")]) == [None]
    assert await cw.submit(kept_now, [_write(kept_now, SECOND, "kept second")]) == [None]
    # As where the backup is older than the logs' margin: no log holds the first batches.
    monkeypatch.setattr(content_restore, "LOG_MARGIN", timedelta(0))
    return _Moved(org, source, target, kept, taken)


async def _served_whole(org: str, target: int, names: tuple[str, ...]) -> None:
    """Each of `names` of `org` serves from `target` with FIRST and SECOND live."""
    content_directory.clear()
    for name in names:
        [back] = await content_directory.org_entries(org, [name])
        assert (back.state, back.shard_ids()) == ("active", (target,)), name
        for uri in (FIRST, SECOND):
            assert (await _current(back, uri)).state == "live", (name, uri)


async def test_a_moves_target_restored_after_its_source_keeps_what_the_move_copied(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of one org on a move's target, from a backup older than the flip, whose
    set-back failed as the source did not answer; then the source restored whole, which ends
    the move `source_lost` before its drop's claim. A whole restore of the target then takes
    that backup, and names the namespace. The target alone holds what the move copied: the
    org's run started again keeps the namespace's rows there and brings it back with them,
    and copies the org's other namespace back from the backup."""
    m = await _moved_after_backups(shards, monkeypatch, "cr-sole")
    org, source, target = m.org, m.source, m.target
    writer = content_directory.writer_client

    async def gone(shard_id: int) -> ch.ContentShardClient:
        if shard_id == source:
            raise ConnectionError("the source shard is lost")
        return await writer(shard_id)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_directory, "writer_client", gone)
        with pytest.raises(ShardRefused, match="once a whole restore of it has started"):
            await content_restore.restore_org(target, org)
    assert await _run_row(target, org) == {"step": "started", "target": 0}
    restored_source = await content_restore.restore_shard(source)
    try:
        assert await _moves(org) == {"moved": ("source_lost", True)}
        # No restore of the target has ended yet: `_backup_of` refuses none of its backups.
        assert target not in (await restore_store.restores()).ended
        name, started, _ = m.taken[target]
        planned = await content_restore.plan(target)
        assert (planned["backup"], planned["sole_copies"]) == (name, [f"{org}/moved"])
        whole = await restore_store.start_run(target, "", name, started)
        await restore_store.finish(whole, "done")
        # The target's copy of the org's other namespace loses its heads: only the backup
        # holds FIRST's.
        on_target = await content_directory.writer_client(target)
        pair = {(m.kept.org_id, m.kept.ns_id)}
        await restore_store.delete_pairs(
            on_target, ("heads",), pair, content_masking.PATCHED_TABLES
        )
        assert not await shard_writes.heads_of(
            on_target, m.kept.org_id, m.kept.ns_id, [doc_address(FIRST)]
        )

        report = await content_restore.restore_org(target, org)

        assert (report.set_back, report.namespaces) == (0, 2)
        assert report.sole_copies == [f"{org}/moved"]
        assert await _run_row(target, org) == {"step": "done", "target": 0}
        await _served_whole(org, target, ("moved", "kept"))
    finally:
        await cw.shut_down()
        await _drop(restored_source.target)


async def test_a_set_back_onto_a_source_being_restored_whole_ends_the_move(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of the target fails at its set-back while the source is not `active`,
    before it takes the namespace, and in the transaction that places the namespace back
    once a whole restore of the source wrote its run row while the set-back replayed. The
    namespace stays on the target, the move flipped. Run again while the source's restore is
    unfinished, its set-back ends the move `source_lost`, and it keeps the namespace's rows
    on the target with every write."""
    m = await _moved_after_backups(shards, monkeypatch, "cr-race")
    org, source, target = m.org, m.source, m.target
    name, started, _ = m.taken[source]
    async with content_directory.writing() as w:
        await content_directory.set_shard_state(w, source, "closed")
    closed = "the move's source shard is not active: run this restore again once it is"
    with pytest.raises(ShardRefused, match=closed):
        await content_restore.restore_org(target, org)
    content_directory.clear()
    [served] = await content_directory.org_entries(org, ["moved"])
    assert (served.state, served.shard_ids()) == ("active", (target,))
    async with content_directory.writing() as w:
        await content_directory.set_shard_state(w, source, "active")
    count_documents = content_restore._count_documents
    raced: list[bool] = []

    async def source_run_starts(c: ch.ContentShardClient, run: Any, entry: Any) -> None:
        # The first namespace brought back is the set-back's, onto the source.
        if not raced:
            raced.append(True)
            await restore_store.start_run(source, "", name, started)
        await count_documents(c, run, entry)

    monkeypatch.setattr(content_restore, "_count_documents", source_run_starts)
    runs = "a whole restore of the move's source shard runs: run this restore again"
    with pytest.raises(ShardRefused, match=runs):
        await content_restore.restore_org(target, org)
    content_directory.clear()
    [held] = await content_directory.org_entries(org, ["moved"])
    assert (held.state, held.shard_ids()) == ("restoring", (target,))
    assert await _moves(org) == {"moved": ("flipped", False)}

    report = await content_restore.restore_org(target, org)

    assert (report.set_back, report.sole_copies) == (0, [f"{org}/moved"])
    assert await _moves(org) == {"moved": ("source_lost", True)}
    assert await _run_row(target, org) == {"step": "done", "target": 0}
    await _served_whole(org, target, ("moved", "kept"))


def _source_refused(org: str, source: int) -> str:
    """The refusal of a set-back whose source shard is lost and does not answer."""
    return (
        f"shard {source}, the source of the move of '{org}/moved', does not answer (the "
        "shard is lost): run this restore again once it answers, or, if its service is lost, "
        f"once a whole restore of it has started (`loom content restore --shard {source} "
        "--warehouse <another warehouse> --apply`, with --writer to register that warehouse "
        "and, on ClickHouse Cloud, --backup; docs/architecture/content-shards.md#restore)"
    )


async def test_a_set_back_whose_source_does_not_answer_names_the_sources_whole_restore(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both shards of a move flipped before its drop's claim are lost, and no restore of the
    source runs. The target's whole restore refuses at its set-back, naming the source's
    whole restore, and leaves the move and the namespace as they were."""
    m = await _moved_after_backups(shards, monkeypatch, "cr-silent")
    org, source, target = m.org, m.source, m.target
    writer = content_directory.writer_client

    async def gone(shard_id: int) -> ch.ContentShardClient:
        if shard_id in (source, target):
            raise ConnectionError("the shard is lost")
        return await writer(shard_id)

    monkeypatch.setattr(content_directory, "writer_client", gone)
    with pytest.raises(ShardRefused) as refused:
        await content_restore.restore_shard(target)
    assert str(refused.value) == _source_refused(org, source)
    assert await _moves(org) == {"moved": ("flipped", False)}
    content_directory.clear()
    [served] = await content_directory.org_entries(org, ["moved"])
    assert (served.state, served.shard_ids()) == ("active", (target,))


async def test_a_source_restored_from_a_backup_taken_before_a_set_back_keeps_every_write(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup of the source taken between the flip and the set-back holds the source copy
    as the flip left it, without SECOND. A restore of the org on the target sets the
    namespace back, which marks none of the source's backups; a restore of the org on the
    source from that backup then replays the namespace's logs from the flip and brings
    SECOND back."""
    m = await _moved_after_backups(shards, monkeypatch, "cr-drained")
    org, source, target = m.org, m.source, m.target
    m.taken[source] = await _backup(source)
    assert (await content_restore.restore_org(target, org)).set_back == 1
    assert await _moves(org) == {"moved": ("reverted", True)}
    await _served_whole(org, source, ("moved",))
    assert source not in (await restore_store.restores()).ended
    assert (await content_restore.plan(source, org))["backup"] == m.taken[source][0]

    report = await content_restore.restore_org(source, org)

    assert (report.set_back, report.namespaces) == (0, 1)
    await _served_whole(org, source, ("moved",))


async def test_restores_of_one_org_on_two_shards_set_back_the_moves_between_them(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each shard holds a namespace the org moved there from the other, both flipped before
    the drop's claim, and a restore of the org is unfinished on each. The restore on one
    sets its moved namespace back on the other, whose restore of the org is no bar, and the
    restore on the other does the same, then restores the namespace set back onto it: both
    end, and each namespace serves from where it was with every write."""
    m = await _moved_after_backups(shards, monkeypatch, "cr-cross", crossed=True)
    org, source, target = m.org, m.source, m.target
    for shard_id in (source, target):
        name, started, _ = m.taken[shard_id]
        await restore_store.start_run(shard_id, org, name, started)

    on_target = await content_restore.restore_org(target, org)
    on_source = await content_restore.restore_org(source, org)

    assert (on_target.set_back, on_target.namespaces) == (1, 0)
    assert (on_source.set_back, on_source.namespaces) == (1, 1)
    assert await _moves(org) == {"moved": ("reverted", True), "kept": ("reverted", True)}
    for shard_id in (source, target):
        assert await _run_row(shard_id, org) == {"step": "done", "target": 0}
    await _served_whole(org, source, ("moved",))
    await _served_whole(org, target, ("kept",))


async def _served_after_both_lost(
    org: str, restored: dict[int, int], names: dict[int, str]
) -> None:
    """Each of `names` of `org`, by the shard its move went to, serves from the shard that
    replaced that one with SECOND, which the batch logs hold, and without FIRST: the move
    copied it after the target's backup started, and the source's restore deleted it from
    its copy of the source's backup, which holds it, as of a namespace placed elsewhere."""
    content_directory.clear()
    for shard_id, ns in names.items():
        [back] = await content_directory.org_entries(org, [ns])
        assert (back.state, back.shard_ids()) == ("active", (restored[shard_id],)), ns
        assert (await _current(back, SECOND)).state == "live", ns
        assert await _head(back, FIRST) is None, ns


async def test_whole_restores_of_two_shards_end_the_moves_between_them(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each shard holds a namespace the org moved there from the other, both flipped before
    the drop's claim, and a whole restore is unfinished on each. Each restore's set-back
    finds the other's restore unfinished and ends the move `source_lost`, as neither keeps
    the source copy, and the dry run says so: both restores end, each naming the namespace
    moved onto its shard in `sole_copies`, and each namespace serves from the shard that
    replaced its target with what was written after the backups, and without what only the
    source's backup held."""
    m = await _moved_after_backups(shards, monkeypatch, "cr-cross-whole", crossed=True)
    org, source, target = m.org, m.source, m.target
    for shard_id in (source, target):
        name, started, _ = m.taken[shard_id]
        await restore_store.start_run(shard_id, "", name, started)
    planned = await content_restore.plan(target)
    assert (planned["set_back"], planned["sole_copies"]) == ([], [f"{org}/moved"])
    assert await content_restore.set_back(target) == 0
    assert await content_restore.set_back(source) == 0
    assert await _moves(org) == {"moved": ("source_lost", True), "kept": ("source_lost", True)}
    restored: dict[int, int] = {}
    try:
        for shard_id, ns in ((target, "moved"), (source, "kept")):
            report = await content_restore.restore_shard(shard_id)
            restored[shard_id] = report.target
            assert (report.set_back, report.sole_copies) == (0, [f"{org}/{ns}"])
        await _served_after_both_lost(org, restored, {target: "moved", source: "kept"})
    finally:
        await cw.shut_down()
        for new in restored.values():
            await _drop(new)


async def test_whole_restores_of_two_lost_shards_end_the_moves_between_them(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As above, with neither lost shard's service answering. The target's restore refuses
    at the source copy while no restore of the source runs, naming that restore; the
    source's restore then ends the move onto it before it reads the target, and its own move
    as it replaces the shard; and the target's restore run again ends. Both moves end
    `source_lost`."""
    m = await _moved_after_backups(shards, monkeypatch, "cr-cross-lost", crossed=True)
    org, source, target = m.org, m.source, m.target
    writer = content_directory.writer_client

    async def gone(shard_id: int) -> ch.ContentShardClient:
        if shard_id in (source, target):
            raise ConnectionError("the shard is lost")
        return await writer(shard_id)

    monkeypatch.setattr(content_directory, "writer_client", gone)
    with pytest.raises(ShardRefused) as refused:
        await content_restore.restore_shard(target)
    assert str(refused.value) == _source_refused(org, source)
    assert await _moves(org) == {"moved": ("flipped", False), "kept": ("flipped", False)}
    restored: dict[int, int] = {}
    try:
        on_source = await content_restore.restore_shard(source)
        restored[source] = on_source.target
        assert (on_source.set_back, on_source.sole_copies) == (0, [f"{org}/kept"])
        on_target = await content_restore.restore_shard(target)
        restored[target] = on_target.target
        assert (on_target.set_back, on_target.sole_copies) == (0, [f"{org}/moved"])
        assert await _moves(org) == {
            "moved": ("source_lost", True),
            "kept": ("source_lost", True),
        }
        await _served_after_both_lost(org, restored, {target: "moved", source: "kept"})
    finally:
        await cw.shut_down()
        for new in restored.values():
            await _drop(new)
