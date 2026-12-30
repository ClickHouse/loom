"""A content namespace's move to another shard on a Postgres database and content shards of
the test's own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md
#moving-a-namespace): every row the writers acknowledged, before the move and while it
copies, reaches the target, `term_df` summed alike, and the namespace's term statistics are
the target's at the flip; the postings go in ranges of a bound number of rows, the corpus
term's over several, and a write between those ranges' copies reaches the target; a reader
and a writer go to the target after it, an erasure runs on both copies until the drop, and
the masking pass drops the source copy, leaving its id-only `dropped` row; a move reads a
source on another service through `remote`; a move stopped midway goes on from its last
step; a flip cut short before its commit leaves the namespace serving from the source, and
one cut short after it is finished by the next run while erasures wait for it; queue rows
parked at the epoch or stamped ahead of the source's clock reach the target; a namespace
erasure before the flip aborts the move and drops what the target holds, whenever it read
the namespace's row, and one after the flip drops both copies; a held erasure and the
hold's release after the flip end versions on both copies, the hold's kept key on both; an
org deletion's key step aborts an unflipped move, and its shard step waits for the target
copy's drop; a move does not start under an erasure's key step; a restore of the target
before the drop sets the namespace back on its source copy with what it took since,
whether or not the flip's `draining` row landed there, and a restore of the org that held
only that namespace there restores no backup; a move's drop and a set-back never both take
the source copy, whichever comes first; the drop waits while a restore of the target runs,
and a restore after the drop's claim refuses a backup older than the flip; a move does not
flip onto a target a restore runs on, or that is not `active`; a foreign target is
refused."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, content_placement, leases, pg
from server.core.content_directory import ShardRange, ShardRefused
from server.core.errors import BackendUnavailableError
from server.core.schema import content_migrate
from server.erasure.app import content_masking, org_delete_content
from server.erasure.store import org_deletions
from server.erasure.store.org_deletions import CONTENT_KEYS, CONTENT_SHARDS
from server.knowledge.app import (
    content_erasure,
    content_holds,
    content_move,
    content_restore,
    content_term_stats,
    org_lists,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.legal_holds import Target
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_moves, shard_writes
from server.knowledge.store import content_restores as restore_store
from server.settings import settings
from tests.integration._content_shards import Shards, refresh_term_stats, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_holds_pg import _place, _release

pytestmark = pytest.mark.asyncio

FIRST, SECOND, THIRD, LATER = "doc://ann/first", "doc://ann/second", "doc://ann/third", "doc://x"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:

        async def ask_hand_over(
            _address: str, lease: leases.RowLease, own: str
        ) -> tuple[int, float] | None:
            return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

        monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        # The drop's fence: the directory caches' bound and the longest read.
        monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.2)
        monkeypatch.setattr(settings, "ch_timeout_read_s", 0.2)
        # A day's range would hold every row: a minute's makes the copy take several, and
        # a few postings a term range several of those.
        monkeypatch.setattr(settings, "content_move_range_seconds", 60)
        monkeypatch.setattr(settings, "content_move_postings_rows", 2)
        monkeypatch.setattr(org_lists, "start_check", lambda _entry: None)
        yield found


@pytest.fixture
def backed_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """The target holds a complete backup since the flip: the backups have tests of their
    own (tests/integration/test_content_backups_pg.py)."""

    async def done(_run: Any, _backup: str) -> str:
        return ""

    monkeypatch.setattr(content_move, "_backed_up", done)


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


_NS = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
# Each table a test compares, every column as stored, the latest version of a replacing
# table's rows; `term_df` summed as its engine sums it.
_FROM = {
    "heads": "heads FINAL",
    "segments": "segments",
    "chunk_terms": "chunk_terms",
    "postings": "postings",
    "embed_queue": "embed_queue FINAL",
    "writer_epochs": "writer_epochs",
    "access_groups": "access_groups FINAL",
}
_TERM_DF = (
    "SELECT term, level, sum(chunks) AS chunks, sum(postings) AS postings "
    f"FROM term_df WHERE {_NS} GROUP BY term, level HAVING chunks != 0 OR postings != 0"
)


async def _rows(
    shard: int, entry: content_directory.Entry, *, times: bool = True
) -> dict[str, list[dict[str, Any]]]:
    """Every row of `entry` in each compared table on `shard`, without `ins_time` unless
    `times`: a replayed row takes it anew, a copied one keeps it."""
    c = await content_directory.writer_client(shard)
    params = {"org_id": entry.org_id, "ns_id": entry.ns_id}
    found = {}
    for table, source in _FROM.items():
        columns = "*" if times or table == "postings" else "* EXCEPT (ins_time)"
        rows = await c.query_all(f"SELECT {columns} FROM {source} WHERE {_NS}", params)
        found[table] = sorted(rows, key=repr)
    found["term_df"] = sorted(await c.query_all(_TERM_DF, params), key=repr)
    return found


def _on(shard: int, entry: content_directory.Entry) -> tuple[ShardRange, ...]:
    return content_directory.one_entry(shard, entry.writer_buckets)


async def _placed(shard: int, entry: content_directory.Entry) -> content_placement.Placed | None:
    c = await content_directory.writer_client(shard)
    return (await content_placement.rows(c, entry.org_id, [entry.ns_id])).get(entry.ns_id)


async def _current(shard: int, entry: content_directory.Entry, uri: str) -> StoredHead:
    c = await content_directory.writer_client(shard)
    found = await shard_writes.heads_of(c, entry.org_id, entry.ns_id, [doc_address(uri)])
    head = cb.current(found)
    assert head is not None
    return head


async def _newest_state(shard: int, entry: content_directory.Entry, uri: str) -> str:
    """The state of the document's newest head row on `shard`, an erased one's included."""
    c = await content_directory.writer_client(shard)
    found = await shard_writes.heads_of(c, entry.org_id, entry.ns_id, [doc_address(uri)])
    return max(found, key=lambda h: (h.content_version, h.head_version)).state


async def _move_row(org: str) -> dict[str, Any]:
    rows = await pg.fetch(
        "SELECT step, target, ended_at IS NOT NULL AS ended FROM loom.content_moves "
        "WHERE org = $1 ORDER BY started_at",
        org,
    )
    return dict(rows[-1])


async def _rollup_shards(entry: content_directory.Entry) -> set[int]:
    rows = await ch.get_client().query_all(
        "SELECT shard FROM loom.content_term_stats FINAL "
        f"WHERE {_NS} AND is_deleted = 0 AND term != 0",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return {int(r["shard"]) for r in rows}


async def _now(org: str, namespace: str) -> content_directory.Entry:
    content_directory.clear()
    [entry] = await content_directory.org_entries(org, [namespace])
    return entry


async def test_a_namespace_moves_with_every_acknowledged_write_and_drops_its_source_copy(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cm-move")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    other = await directory_cases.place(org, "other", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    assert await cw.submit(other, [_write(other, FIRST, "other notes")]) == [None]
    await refresh_term_stats([source])
    assert await _rollup_shards(entry) == {source}
    # Another org's dedicated shard is no target, and a dry run names the default one.
    with pytest.raises(ShardRefused, match="dedicated to another org"):
        await content_move.plan(org, "docs", shards.dedicated)
    planned = await content_move.plan(org, "docs")
    assert (planned["source"], planned["target"], planned["goes_on_after"]) == (
        [source],
        target,
        "",
    )

    # Writes land on the source while the bulk copy runs, and after it.
    copy = content_move._copy

    async def written_meanwhile(run: Any) -> None:
        moving = await _now(org, "docs")
        assert moving.state == "moving" and moving.target == _on(target, entry)
        assert await cw.submit(moving, [_write(moving, SECOND, "second notes")]) == [None]
        await copy(run)
        assert await cw.submit(moving, [_write(moving, THIRD, "third notes")]) == [None]

    monkeypatch.setattr(content_move, "_copy", written_meanwhile)
    served = None
    flip = content_move._flip

    async def flipped(run: Any) -> None:
        nonlocal served
        await flip(run)
        # Read back once the leases went back: no write lands between.
        served = await _rows(source, entry)

    monkeypatch.setattr(content_move, "_flip", flipped)

    report = await content_move.move(org, "docs")

    assert (report.source, report.target, report.step) == (source, target, "dropping")
    assert report.waiting.startswith("the source shard's masking pass")
    assert report.ranges > 0 and report.rows > 0
    assert served is not None and served["heads"] and served["postings"] and served["term_df"]
    moved = await _rows(target, entry)
    assert moved == served
    after = await _now(org, "docs")
    assert (after.state, after.shards, after.target) == ("active", _on(target, entry), ())
    assert after.generation == entry.generation + 1
    target_row, source_row = await _placed(target, entry), await _placed(source, entry)
    assert target_row is not None and source_row is not None
    assert (target_row.state, target_row.generation) == ("active", after.generation)
    # The target's backup holds the move already: the source copy is dropping, past the
    # `draining` row the flip left.
    assert (source_row.state, source_row.generation) == ("dropping", after.generation + 1)
    # The term statistics are the target's from the flip.
    assert await _rollup_shards(entry) == {target}
    assert await _move_row(org) == {"step": "dropping", "target": target, "ended": False}
    # A reader goes to the target; the other namespace stays where it was.
    found = await content_placement.served(org, ["docs", "other"])
    assert found.placed["docs"].shards == _on(target, entry)
    assert found.placed["other"].shards == _on(source, other)
    # A write lands on the target under an epoch above every one copied.
    assert await cw.submit(after, [_write(after, LATER, "later notes")]) == [None]
    head = await _current(target, after, LATER)
    assert cb.epoch_of(head.head_version) > max(
        cb.epoch_of(r["head_version"]) for r in moved["heads"]
    )

    # The masking pass drops the source copy; the move then ends.
    await content_masking.mask_shard(source, content_masking.Result())
    report = await content_move.move(org, "docs")
    assert (report.step, report.waiting) == ("dropped", "")
    dropped = await _placed(source, entry)
    assert dropped is not None
    assert (dropped.state, dropped.org, dropped.namespace) == ("dropped", "", "")
    assert dropped.cell == settings.cell_number
    assert all(rows == [] for rows in (await _rows(source, entry)).values())
    assert (await _rows(source, other))["heads"]
    assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}


async def test_the_postings_go_in_ranges_of_a_bound_number_of_rows_whatever_their_terms(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every chunk has a posting of the corpus term, 0, and these documents share their
    words too: a range ends at the key the bound's rows reach, inside a term as well."""
    org = unique_org("cm-terms")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    docs = [_write(entry, f"doc://ann/{i}", f"shared words {i}") for i in range(5)]
    assert await cw.submit(entry, docs) == [None] * 5
    copied: list[int] = []
    copy = content_moves.copy_postings

    async def counted(*args: Any) -> int:
        copied.append(await copy(*args))
        return copied[-1]

    monkeypatch.setattr(content_moves, "copy_postings", counted)
    with pytest.MonkeyPatch.context() as mp:

        async def stopped(_run: Any) -> None:
            raise ConnectionError("stopped after the bulk copy")

        mp.setattr(content_move, "_catch_up", stopped)
        with pytest.raises(ConnectionError):
            await content_move.move(org, "docs", target)

    held = (await _rows(source, entry))["postings"]
    assert sum(r["term"] == 0 for r in held) == 5
    # No range holds more than the bound's 2 rows: each document has one chunk, so no two
    # rows share a key, and the corpus term's 5 rows take several ranges.
    assert max(copied) <= 2 and sum(copied) == len(held)
    assert len(copied) >= len(held) // 2
    assert (await _rows(target, entry))["postings"] == held


async def test_a_write_between_the_postings_ranges_copies_reaches_the_target(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source takes writes while its postings are copied, by ranges no insert time
    bounds: the copy does not check them, and the batch logs carry what it did not read."""
    org = unique_org("cm-write")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    docs = [_write(entry, f"doc://ann/{i}", f"first notes {i}") for i in range(3)]
    assert await cw.submit(entry, docs) == [None] * 3
    copy = content_moves.copy_postings
    written: list[str] = []

    async def written_between(*args: Any) -> int:
        rows = await copy(*args)
        # After each range's copy, a write whose corpus posting lands in the first range.
        moving = await _now(org, "docs")
        uri = f"doc://ann/meanwhile-{len(written)}"
        assert await cw.submit(moving, [_write(moving, uri, "meanwhile notes")]) == [None]
        written.append(uri)
        return rows

    monkeypatch.setattr(content_moves, "copy_postings", written_between)
    served = None
    flip = content_move._flip

    async def flipped(run: Any) -> None:
        nonlocal served
        await flip(run)
        served = await _rows(source, entry)

    monkeypatch.setattr(content_move, "_flip", flipped)

    report = await content_move.move(org, "docs", target)

    assert report.step == "dropping" and len(written) > 1
    assert served is not None
    moved = await _rows(target, entry)
    assert moved["postings"] == served["postings"] and moved["heads"] == served["heads"]
    after = await _now(org, "docs")
    for uri in written:
        assert (await _current(target, after, uri)).state == "live"


async def test_a_move_reads_a_source_on_another_service_through_remote(
    shards: Shards, backed_up: None
) -> None:
    # A warehouse whose writer service is the test ClickHouse under its other name.
    host, _, port = shards.writer.rpartition(":")
    other = shards.search if shards.search != shards.writer else f"{host}:{port}"
    if other == shards.writer:
        pytest.skip("the test ClickHouse has no second name")
    suffix = uuid.uuid4().hex[:8]
    database = f"cm_far_{suffix}"
    async with content_directory.writing() as w:
        await content_directory.register_warehouse(w, f"cm-far-{suffix}", other, other)
        far = await content_directory.register_shard(
            w, "pooled", "", f"cm-far-{suffix}", database, 1 << 40
        )
    await content_migrate.apply_shard(far)
    try:
        org = unique_org("cm-remote")
        entry = await directory_cases.place(org, "docs", shards.pooled[0])
        assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
        source = await _rows(shards.pooled[0], entry)
        reach = await content_move._reach(shards.pooled[0], far)
        assert reach.endpoint.endswith(":9000") and not reach.secure

        report = await content_move.move(org, "docs", far)

        assert report.step == "dropping"
        assert await _rows(far, entry) == source
    finally:
        async with content_directory.writing() as w:
            await content_directory.set_shard_state(w, far, "closed")
        admin = await content_directory.warehouse_client(f"cm-far-{suffix}")
        await admin.execute(f"DROP DATABASE IF EXISTS {database} SYNC")


async def test_a_move_stopped_midway_goes_on_from_its_last_step(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cm-again")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    refresh = content_term_stats.refresh_namespace

    async def cut(*_a: Any, **_kw: Any) -> int:
        raise ConnectionError("the cell's ClickHouse went away")

    monkeypatch.setattr(content_term_stats, "refresh_namespace", cut)
    with pytest.raises(ConnectionError):
        await content_move.move(org, "docs", target)
    assert await _move_row(org) == {"step": "caught_up", "target": target, "ended": False}
    # The leases went back: the namespace takes writes at its source meanwhile.
    moving = await _now(org, "docs")
    assert moving.state == "moving" and cw._writers.operations == {}
    assert await cw.submit(moving, [_write(moving, SECOND, "second notes")]) == [None]
    # Another target is refused while the move is unfinished.
    with pytest.raises(ShardRefused, match="unfinished"):
        await content_move.move(org, "docs", shards.dedicated)

    monkeypatch.setattr(content_term_stats, "refresh_namespace", refresh)
    report = await content_move.move(org, "docs")

    assert report.step == "dropping"
    assert await _rows(target, entry) == await _rows(source, entry)
    assert (await _current(target, entry, SECOND)).state == "live"


async def test_a_namespace_erasure_before_the_flip_aborts_the_move_and_drops_the_target_copy(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cm-abort")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]

    async def stopped(_run: Any) -> None:
        raise ConnectionError("stopped after the bulk copy")

    monkeypatch.setattr(content_move, "_catch_up", stopped)
    with pytest.raises(ConnectionError):
        await content_move.move(org, "docs", target)
    assert (await _rows(target, entry))["heads"]

    async def mark(_conn: Any) -> None:
        return None

    assert await content_erasure.drop_namespaces(org, ["docs"], mark=mark) == 1

    assert await _move_row(org) == {"step": "aborted", "target": target, "ended": True}
    fresh = await _now(org, "docs")
    assert (fresh.state, fresh.shards) == ("active", _on(source, entry))
    assert fresh.ns_id != entry.ns_id
    copied = await _placed(target, entry)
    assert copied is not None and copied.state == "dropping"
    # The target's masking pass drops what the move copied, as the source's drops the rest.
    await content_masking.mask_shard(target, content_masking.Result())
    gone = await _placed(target, entry)
    assert gone is not None and gone.state == "dropped"
    assert all(rows == [] for rows in (await _rows(target, entry)).values())


async def test_an_erasure_after_the_flip_runs_on_both_copies_until_the_drop(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cm-erase")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    mine, theirs = _write(entry, FIRST, "ann's notes"), _write(entry, SECOND, "bob's", "bob")
    assert await cw.submit(entry, [mine, theirs]) == [None, None]

    async def waits(_run: Any, _backup: str) -> str:
        return "a complete backup of the target shard that started after the flip"

    monkeypatch.setattr(content_move, "_backed_up", waits)
    report = await content_move.move(org, "docs", target)
    assert (report.step, report.waiting) == ("flipped", await waits(None, ""))

    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 1

    after = await _now(org, "docs")
    for shard in (target, source):
        assert await _newest_state(shard, after, FIRST) == "erased"
        assert await _newest_state(shard, after, SECOND) == "live"

    async def mark(_conn: Any) -> None:
        return None

    assert await content_erasure.drop_namespaces(org, ["docs"], mark=mark) == 1
    for shard in (target, source):
        found = await _placed(shard, entry)
        assert found is not None and found.state == "dropping"
    # The run then ends the move: the erasure drops both copies.
    assert (await content_move.move(org, "docs")).step == "dropped"
    assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}


async def _held_keys(shard: int, entry: content_directory.Entry, uri: str) -> list[int]:
    c = await content_directory.writer_client(shard)
    rows = await c.query_all(
        f"SELECT hold_no FROM held_keys FINAL WHERE {_NS} AND doc_key = {{k:FixedString(16)}}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "k": doc_address(uri)},
    )
    return sorted(int(r["hold_no"]) for r in rows)


async def test_a_held_erasure_and_its_release_after_the_flip_end_versions_on_both_copies(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace erasure under a document hold after the flip writes the hold's kept key
    on the source copy as well, and ends there, as on the target, the version no hold
    keeps; the hold's release then ends the held one on both copies. Neither waits for the
    drop."""
    org = unique_org("cm-held")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    writes = [_write(entry, FIRST, "the named one"), _write(entry, SECOND, "free notes")]
    assert await cw.submit(entry, writes) == [None, None]

    async def waits(_run: Any, _backup: str) -> str:
        return "a complete backup of the target shard that started after the flip"

    monkeypatch.setattr(content_move, "_backed_up", waits)
    assert (await content_move.move(org, "docs", target)).step == "flipped"
    await _place(org, 1, Target("document", FIRST))

    async def mark(_conn: Any) -> None:
        return None

    assert await content_erasure.drop_namespaces(org, ["docs"], mark=mark, saga="") == 1
    after = await _now(org, "docs")
    assert (after.ns_id, after.state) == (entry.ns_id, "active")
    for shard in (target, source):
        assert await _held_keys(shard, after, FIRST) == [1]
        assert await _newest_state(shard, after, FIRST) == "live"
        assert await _newest_state(shard, after, SECOND) == "erased"

    await _release(org, 1)
    released = content_holds.Released()
    await content_holds._let_go(org, "docs", 1, released)
    assert released.holds == 1
    for shard in (target, source):
        assert await _newest_state(shard, after, FIRST) == "erased"


@pytest.mark.parametrize("drained", [True, False], ids=["draining", "drain_not_landed"])
async def test_a_restore_of_the_target_before_the_drop_sets_the_namespace_back_on_its_source(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, drained: bool
) -> None:
    """The source copy is fenced and set back whether the flip's `draining` row landed on it
    or it is still `active`. A restore of the org on the target, whose one namespace there
    the move put, then restores no backup."""
    org = unique_org("cm-back")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]

    async def waits(_run: Any, _backup: str) -> str:
        return "a backup"

    async def lost(_run: Any) -> None:
        raise ConnectionError("the source shard went away")

    monkeypatch.setattr(content_move, "_backed_up", waits)
    if drained:
        await content_move.move(org, "docs", target)
    else:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(content_move, "_drain", lost)
            with pytest.raises(ConnectionError):
                await content_move.move(org, "docs", target)
    after = await _now(org, "docs")
    left_on_source = await _placed(source, entry)
    assert left_on_source is not None
    assert left_on_source.state == ("draining" if drained else "active")
    # A write after the flip, which only the target and the batch logs hold.
    assert await cw.submit(after, [_write(after, SECOND, "second notes")]) == [None]
    on_target = await _rows(target, entry, times=False)
    bring_back = content_restore._bring_back
    fenced: list[tuple[str, int]] = []

    async def seen_fenced(*args: Any, **kw: Any) -> None:
        found = await _placed(source, entry)
        assert found is not None
        fenced.append((found.state, found.generation))
        await bring_back(*args, **kw)

    async def backup_of(_shard: Any, _backup: str) -> tuple[str, datetime]:
        return "a backup", datetime.now(UTC)

    async def copy_back(*_a: Any) -> None:
        raise AssertionError("the run restores no backup")

    monkeypatch.setattr(content_restore, "_bring_back", seen_fenced)
    monkeypatch.setattr(content_restore, "_backup_of", backup_of)
    monkeypatch.setattr(content_restore, "_copy_back", copy_back)

    report = await content_restore.restore_org(target, org)

    assert (report.namespaces, report.set_back) == (0, 1)
    assert fenced == [("restoring", after.generation + 1)]
    runs = await pg.fetch(
        "SELECT step FROM loom.content_restores WHERE shard = $1 AND org = $2", target, org
    )
    assert [r["step"] for r in runs] == ["done"]
    back = await _now(org, "docs")
    assert (back.state, back.shards) == ("active", _on(source, entry))
    assert back.generation == after.generation + 2
    assert (await _current(source, back, SECOND)).state == "live"
    restored = await _rows(source, entry, times=False)
    for table in ("heads", "segments", "chunk_terms", "postings", "term_df"):
        assert restored[table] == on_target[table], table
    placed = await _placed(source, entry)
    assert placed is not None and (placed.state, placed.generation) == ("active", back.generation)
    left = await _placed(target, entry)
    assert left is not None and left.state == "dropping"
    assert await _move_row(org) == {"step": "reverted", "target": target, "ended": True}
    assert await content_restore.set_back(target) == 0
    # The namespace takes writes on its source again.
    assert await cw.submit(back, [_write(back, THIRD, "third notes")]) == [None]
    assert (await _current(source, back, THIRD)).state == "live"


@pytest.mark.parametrize("when", ["drop_first", "fenced", "ending"])
async def test_a_moves_drop_and_a_set_back_never_both_take_the_source_copy(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """The drop claims the move under the namespace's directory row lock while the row
    serves from the target, and a set-back reads the move's step under that lock as it
    turns the row `restoring`. A set-back that listed the move before the drop's claim
    leaves the source copy to the restore; a drop that read the directory row before a
    set-back fenced the source writes no row there; and a drop once the namespace serves
    from its source again leaves its rows alone."""
    org = unique_org("cm-race")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    backup = ["a backup"]

    async def backed_up(_run: Any, _backup: str) -> str:
        return backup[0]

    monkeypatch.setattr(content_move, "_backed_up", backed_up)
    assert (await content_move.move(org, "docs", target)).step == "flipped"
    flipped = await _now(org, "docs")
    listed = await content_moves.flipped_onto(target)
    # The target's backup holds the move from here.
    backup[0] = ""

    if when == "drop_first":
        set_back: list[int] = []

        async def listed_before(_shard: int) -> list[content_moves.Move]:
            return listed

        async def fence(seconds: float) -> None:
            # In the drop's fence, after its claim and before its `dropping` row.
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(content_moves, "flipped_onto", listed_before)
                set_back.append(await content_restore.set_back(target))
            await asyncio.sleep(seconds)

        monkeypatch.setattr(content_move, "asyncio", SimpleNamespace(sleep=fence))
        report = await content_move.move(org, "docs")

        assert set_back == [0]
        assert report.waiting.startswith("the source shard's masking pass")
        assert await _move_row(org) == {"step": "dropping", "target": target, "ended": False}
        placed = await _placed(source, entry)
        assert placed is not None
        assert (placed.state, placed.generation) == ("dropping", flipped.generation + 1)
        await content_masking.mask_shard(source, content_masking.Result())
        assert (await content_move.move(org, "docs")).step == "dropped"
        assert (await _now(org, "docs")).shards == _on(target, entry)
        assert (await _current(target, flipped, FIRST)).state == "live"
        return

    drops: list[content_move.Report] = []
    bring_back, finish = content_restore._bring_back, content_moves.finish

    async def fenced(*args: Any, **kw: Any) -> None:
        if when == "fenced":
            drops.append(await content_move.move(org, "docs"))
        await bring_back(*args, **kw)

    async def ending(move: content_moves.Move, step: str, **kw: Any) -> content_moves.Move:
        if when == "ending" and step == "reverted":
            drops.append(await content_move.move(org, "docs"))
        return await finish(move, step, **kw)

    async def read_before(_org: str, _namespace: str) -> content_directory.Entry:
        return flipped

    monkeypatch.setattr(content_restore, "_bring_back", fenced)
    monkeypatch.setattr(content_moves, "finish", ending)
    if when == "fenced":
        # The drop read the directory row before the set-back turned it `restoring`.
        monkeypatch.setattr(content_move, "_entry", read_before)

    assert await content_restore.set_back(target) == 1

    [report] = drops
    assert report.step == "flipped"
    assert report.waiting.startswith("the restore of the target shard")
    back = await _now(org, "docs")
    assert (back.state, back.shards) == ("active", _on(source, entry))
    assert back.generation == flipped.generation + 2
    placed = await _placed(source, entry)
    assert placed is not None and (placed.state, placed.generation) == ("active", back.generation)
    await content_masking.mask_shard(source, content_masking.Result())
    assert (await _current(source, back, FIRST)).state == "live"
    assert await _move_row(org) == {"step": "reverted", "target": target, "ended": True}


async def test_a_moves_drop_waits_while_a_restore_of_its_target_runs(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of the target whose run row came before the drop's claim sets the namespace
    back on its source copy, even when its first attempt failed and its backup is older than
    the flip: the claim waits while the run is unfinished, and the run started again sets
    the namespace back, its source copy holding every row."""
    org = unique_org("cm-wait")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    backup = ["a backup"]

    async def backed_up(_run: Any, _backup: str) -> str:
        return backup[0]

    monkeypatch.setattr(content_move, "_backed_up", backed_up)
    assert (await content_move.move(org, "docs", target)).step == "flipped"
    move = await content_moves.open_move(org, "docs")
    assert move is not None and move.flipped_at is not None
    before_flip = move.flipped_at - timedelta(seconds=1)

    async def backup_of(_shard: Any, _backup: str) -> tuple[str, datetime]:
        return "a backup before the flip", before_flip

    async def copy_back(*_a: Any) -> None:
        raise AssertionError("the run restores no backup")

    async def unanswered(_move: content_moves.Move) -> bool:
        raise ConnectionError("the source shard does not answer")

    monkeypatch.setattr(content_restore, "_backup_of", backup_of)
    monkeypatch.setattr(content_restore, "_copy_back", copy_back)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_restore, "_set_back", unanswered)
        with pytest.raises(ConnectionError):
            await content_restore.restore_org(target, org)
    # A backup of the target since the flip completes: the drop still waits.
    backup[0] = ""
    waits = await content_move.move(org, "docs")
    assert (waits.step, waits.waiting) == ("flipped", content_move.SET_BACK)
    placed = await _placed(source, entry)
    assert placed is not None and placed.state == "draining"

    report = await content_restore.restore_org(target, org)

    assert report.set_back == 1
    back = await _now(org, "docs")
    assert (back.state, back.shards) == ("active", _on(source, entry))
    await content_masking.mask_shard(source, content_masking.Result())
    assert (await _current(source, back, FIRST)).state == "live"
    assert await _move_row(org) == {"step": "reverted", "target": target, "ended": True}


async def test_a_restore_of_the_target_refuses_a_backup_older_than_a_claimed_flip(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the run claimed the drop, the target and its backups since the flip alone hold
    what the move copied: a restore of the target, of the org or whole, refuses a backup
    that started before the flip, whether the source copy is `dropping` or `dropped`, in its
    dry run too, and writes no run row. A backup since the flip is taken, and so is an older
    one for another org's restore, or once the namespace moved on to another shard."""
    org = unique_org("cm-old")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    assert (await content_move.move(org, "docs", target)).step == "dropping"
    flipped_at = await pg.fetchval("SELECT flipped_at FROM loom.content_moves WHERE org = $1", org)
    before_flip = flipped_at - timedelta(seconds=1)

    async def backup_of(_shard: Any, _backup: str) -> tuple[str, datetime]:
        return "B0", before_flip

    async def copy_back(*_a: Any) -> None:
        raise AssertionError("the run restores a backup older than the flip")

    monkeypatch.setattr(content_restore, "_backup_of", backup_of)
    monkeypatch.setattr(content_restore, "_copy_back", copy_back)
    refused = "backup B0 started before the move of .* flipped onto shard"
    for step in ("dropping", "dropped"):
        if step == "dropped":
            await content_masking.mask_shard(source, content_masking.Result())
            assert (await content_move.move(org, "docs")).step == "dropped"
        with pytest.raises(ShardRefused, match=refused):
            await content_restore.plan(target, org, backup="B0")
        with pytest.raises(ShardRefused, match=refused):
            await content_restore.restore_org(target, org, backup="B0")
        with pytest.raises(ShardRefused, match=refused):
            await restore_store.start_run(target, "", "B0", before_flip)
    assert await restore_store.open_run(target, org) is None
    assert await restore_store.open_run(target, "") is None
    for of, started in ((unique_org("cm-other"), before_flip), (org, flipped_at)):
        await restore_store.finish(await restore_store.start_run(target, of, "B1", started), "done")
    moved = await _now(org, "docs")
    assert (await _current(target, moved, FIRST)).state == "live"
    # The namespace moves back: the target no longer serves it, and its source does.
    assert (await content_move.move(org, "docs", source)).step == "dropping"
    back_at = await pg.fetchval(
        "SELECT flipped_at FROM loom.content_moves WHERE org = $1 AND target = $2", org, source
    )
    await restore_store.finish(await restore_store.start_run(target, "", "B0", before_flip), "done")
    with pytest.raises(ShardRefused, match="backup B2 started before the move of"):
        await restore_store.start_run(source, org, "B2", back_at - timedelta(seconds=1))


async def test_a_move_does_not_flip_onto_a_shard_a_restore_runs_on(
    shards: Shards, backed_up: None
) -> None:
    """The flip reads its target's registry row under a share lock, which a restore's run
    row is written under: it refuses while a restore of the namespace's org on the target
    is unfinished, and while the target is not `active`."""
    org = unique_org("cm-restoring")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    run = await restore_store.start_run(target, org, "a backup", datetime.now(UTC))
    with pytest.raises(ShardRefused, match="a restore of the move's target shard runs"):
        await content_move.move(org, "docs", target)
    assert await _move_row(org) == {"step": "caught_up", "target": target, "ended": False}
    moving = await _now(org, "docs")
    assert (moving.state, moving.shards) == ("moving", _on(source, entry))
    await restore_store.finish(run, "done")
    async with content_directory.writing() as w:
        await content_directory.set_shard_state(w, target, "closed")
    try:
        with pytest.raises(ShardRefused, match="target shard is not active"):
            await content_move.move(org, "docs")
    finally:
        async with content_directory.writing() as w:
            await content_directory.set_shard_state(w, target, "active")
    assert (await _now(org, "docs")).state == "moving"

    report = await content_move.move(org, "docs")

    assert report.step == "dropping"
    assert await _rows(target, entry) == await _rows(source, entry)


async def _mark(_conn: Any) -> None:
    return None


async def _copied(org: str, entry: content_directory.Entry, target: int, mp: Any) -> None:
    """`entry`'s move to `target` stopped after its bulk copy, at `copied`."""

    async def stopped(_run: Any) -> None:
        raise ConnectionError("stopped after the bulk copy")

    mp.setattr(content_move, "_catch_up", stopped)
    with pytest.raises(ConnectionError):
        await content_move.move(org, entry.namespace, target)
    mp.undo()
    assert (await _rows(target, entry))["heads"]


async def test_an_erasure_that_read_the_row_before_the_move_started_aborts_it(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step reads the row again before it drops the namespace: a move that started since
    its first read is aborted, and what the target holds is dropped."""
    org = unique_org("cm-early")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    # `entry` is the step's first read, before the move started.
    with pytest.MonkeyPatch.context() as mp:
        await _copied(org, entry, target, mp)

    await content_erasure._drop(entry, mark=_mark, saga="")

    assert await _move_row(org) == {"step": "aborted", "target": target, "ended": True}
    fresh = await _now(org, "docs")
    assert (fresh.state, fresh.shards, fresh.ns_id != entry.ns_id) == (
        "active",
        _on(source, entry),
        True,
    )
    for shard in (source, target):
        found = await _placed(shard, entry)
        assert found is not None and found.state == "dropping", shard
    await content_masking.mask_shard(target, content_masking.Result())
    assert all(rows == [] for rows in (await _rows(target, entry)).values())


async def test_an_erasure_whose_row_predates_the_flip_drops_both_copies(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The move flipped after the step read the row, while it waited for the leases: the
    key step's read under them places the namespace on the target, which is dropped with
    the source copy, and nothing of the old id stays `active` on either shard."""
    org = unique_org("cm-late")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]

    async def waits(_run: Any, _backup: str) -> str:
        return "a backup"

    monkeypatch.setattr(content_move, "_backed_up", waits)
    assert (await content_move.move(org, "docs", target)).step == "flipped"
    flipped = await _now(org, "docs")

    async def as_read(e: content_directory.Entry) -> content_directory.Entry:
        return e

    # The row as the step read it, before the flip.
    monkeypatch.setattr(content_erasure, "stop_move", as_read)
    await content_erasure._drop(entry, mark=_mark, saga="")

    for shard in (source, target):
        found = await _placed(shard, entry)
        assert found is not None, shard
        assert (found.state, found.generation) == ("dropping", flipped.generation + 1), shard
    assert (await _now(org, "docs")).ns_id != entry.ns_id
    # The run then ends the move, and both masking passes drop their copy.
    assert (await content_move.move(org, "docs")).step == "dropped"
    for shard in (source, target):
        await content_masking.mask_shard(shard, content_masking.Result())
        assert all(rows == [] for rows in (await _rows(shard, entry)).values()), shard


async def test_an_org_deletion_aborts_an_unflipped_move_and_waits_for_its_target_copy(
    shards: Shards,
) -> None:
    """The deletion's key step aborts the move, so no run flips it after, and marks what
    the target holds `dropping`; the shard step waits until the target's masking pass
    dropped that copy, which the directory never named."""
    org = unique_org("cm-org")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    with pytest.MonkeyPatch.context() as mp:
        await _copied(org, entry, target, mp)
    async with pg.transaction() as conn:
        await conn.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)", org
        )
    record = await org_deletions.start(org, 0.0)
    record.step = CONTENT_KEYS
    await org_deletions.save(record)

    assert await org_delete_content.key_step(record, lambda: 600.0)

    assert await _move_row(org) == {"step": "aborted", "target": target, "ended": True}
    assert (await _now(org, "docs")).state == "dropping"
    with pytest.raises(ShardRefused, match="dropping"):
        await content_move.move(org, "docs", target)
    for shard in (source, target):
        found = await _placed(shard, entry)
        assert found is not None and found.state == "dropping", shard
    record.step = CONTENT_SHARDS
    await content_masking.mask_shard(source, content_masking.Result())
    assert await org_delete_content.shard_step(record) is False
    await content_masking.mask_shard(target, content_masking.Result())
    assert all(rows == [] for rows in (await _rows(target, entry)).values())
    assert await org_delete_content.shard_step(record) is True
    assert await content_directory.org_places(org) == (None, {})


async def test_a_move_started_after_the_erasures_read_refuses_its_key_step_and_vice_versa(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cm-race")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    # Under an erasure's key step no move starts.
    async with content_directory.writing() as w:
        await content_directory.begin_key_step(w, entry)
    with pytest.raises(ShardRefused, match="an erasure of the namespace is running"):
        await content_move.move(org, "docs", target)
    async with content_directory.writing() as w:
        await content_directory.end_key_step(w, entry)
    assert await pg.fetchval("SELECT count(*) FROM loom.content_moves WHERE org = $1", org) == 0

    with pytest.MonkeyPatch.context() as mp:
        await _copied(org, entry, target, mp)

    async def as_read(e: content_directory.Entry) -> content_directory.Entry:
        return e

    # A move that started between the step's read and its leases refuses the key step:
    # nothing is dropped, and the saga runs the step again.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_erasure, "stop_move", as_read)
        with pytest.raises(ShardRefused, match="turned moving"):
            await content_erasure._drop(entry, mark=_mark, saga="")
    assert (await _placed(source, entry)).state == "active"  # type: ignore[union-attr]
    assert await _move_row(org) == {"step": "copied", "target": target, "ended": False}
    await content_erasure._drop(entry, mark=_mark, saga="")
    assert await _move_row(org) == {"step": "aborted", "target": target, "ended": True}
    copied = await _placed(target, entry)
    assert copied is not None and copied.state == "dropping"


async def test_a_flip_cut_short_before_its_commit_leaves_the_source_serving(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("cm-cut")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]

    async def cut(*_a: Any) -> content_directory.Entry:
        raise ConnectionError("the cell's Postgres went away")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_directory, "flip_move", cut)
        with pytest.raises(pg.PostgresUnavailableError):
            await content_move.move(org, "docs", target)
    assert await _move_row(org) == {"step": "caught_up", "target": target, "ended": False}
    # Reads and writes go on at the source, whose row the flip did not touch.
    content_directory.clear()
    found = await content_placement.served(org, ["docs"])
    assert found.placed["docs"].shards == _on(source, entry)
    source_row = await _placed(source, entry)
    assert source_row is not None and source_row.state == "active"
    moving = await _now(org, "docs")
    assert await cw.submit(moving, [_write(moving, SECOND, "second notes")]) == [None]
    assert (await _current(source, moving, SECOND)).state == "live"

    report = await content_move.move(org, "docs")

    assert report.step == "dropping"
    assert (await _current(target, entry, SECOND)).state == "live"
    # The run's flip goes one generation above the target's row the cut one left.
    target_row = await _placed(target, entry)
    assert target_row is not None and target_row.generation == entry.generation + 2


async def test_a_flip_cut_short_after_its_commit_is_finished_by_the_next_run(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's row stayed `active`: an erasure step fails meanwhile rather than leave
    the source copy unerased, and the next run writes the row before anything else."""
    org = unique_org("cm-after")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "ann's notes")]) == [None]

    async def waits(_run: Any, _backup: str) -> str:
        return "a backup"

    async def lost(_run: Any) -> None:
        raise ConnectionError("the source shard went away")

    monkeypatch.setattr(content_move, "_backed_up", waits)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_move, "_drain", lost)
        with pytest.raises(ConnectionError):
            await content_move.move(org, "docs", target)
    assert await _move_row(org) == {"step": "flipped", "target": target, "ended": False}
    source_row = await _placed(source, entry)
    assert source_row is not None and source_row.state == "active"
    with pytest.raises(BackendUnavailableError, match="refused an erasure step.s rows"):
        await content_erasure.erase_user(org, "ann", ["ann"])
    after = await _now(org, "docs")
    assert await _newest_state(target, after, FIRST) == "live"

    report = await content_move.move(org, "docs")

    assert (report.step, report.waiting) == ("flipped", "a backup")
    source_row = await _placed(source, entry)
    assert source_row is not None
    assert (source_row.state, source_row.generation) == ("draining", after.generation)
    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 1
    for shard in (target, source):
        assert await _newest_state(shard, after, FIRST) == "erased"


async def test_queue_rows_parked_at_the_epoch_or_stamped_ahead_reach_the_target(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queue row's `ins_time` is the writer process's clock, and a parked one's the
    epoch: the ranges skip the spans between, and the last copy under the leases reads the
    queue whole, whatever time its rows carry."""
    org = unique_org("cm-queue")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    c = await content_directory.writer_client(source)
    insert = (
        "INSERT INTO embed_queue (org_id, ns_id, doc_key, content_version, chunk, model, "
        "org, namespace, ins_time) VALUES ({org_id:UInt64}, {ns_id:UInt64}, "
        "unhex('00112233445566778899aabbccddeeff'), {version:UInt64}, 0, 'm', {org:String}, "
        "'docs', {at:String})"
    )

    async def queue(version: int, at: str) -> None:
        params = {"org_id": entry.org_id, "ns_id": entry.ns_id, "org": org}
        await c.execute(insert, {**params, "version": version, "at": at})

    # Parked before the move, so the bulk copy's spans run from the epoch.
    await queue(1, "1970-01-01 00:00:00.000")
    catch_up = content_move._catch_up

    async def stamped(run: Any) -> None:
        await catch_up(run)
        # After the second copy read the clock: parked since, and a writer clock a day
        # ahead of the source's.
        await queue(2, "1970-01-01 00:00:00.000")
        await queue(3, (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"))

    async def kept(*_a: Any) -> None:
        return None

    monkeypatch.setattr(content_move, "_catch_up", stamped)
    # The queue rows name no chunk, which the target's queue settling would delete.
    monkeypatch.setattr(content_restore, "settle_queue", kept)

    report = await content_move.move(org, "docs", target)

    assert report.step == "dropping" and report.ranges < 100
    moved = (await _rows(target, entry))["embed_queue"]
    assert moved == (await _rows(source, entry))["embed_queue"]
    assert {r["content_version"] for r in moved} >= {1, 2, 3}


async def test_a_restore_of_the_lost_source_ends_its_flipped_moves(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until a restore replaces the source, an erasure step of the moved namespace fails on
    its copy; in the transaction that sets the shard `replaced` each move off it ends,
    `source_lost` where its drop was not claimed and `dropped` where it was, and the steps
    run on the target alone."""
    org, claimed = unique_org("cm-lost"), unique_org("cm-lost-claimed")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    other = await directory_cases.place(claimed, "docs", source)
    for e in (entry, other):
        assert await cw.submit(e, [_write(e, FIRST, "ann's notes")]) == [None]
    backup = [""]

    async def backed_up(_run: Any, _backup: str) -> str:
        return backup[0]

    monkeypatch.setattr(content_move, "_backed_up", backed_up)
    assert (await content_move.move(claimed, "docs", target)).step == "dropping"
    backup[0] = "a backup"
    assert (await content_move.move(org, "docs", target)).step == "flipped"
    writer = content_directory.writer_client

    async def gone(shard_id: int) -> ch.ContentShardClient:
        if shard_id == source:
            raise ConnectionError("the source shard is lost")
        return await writer(shard_id)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_directory, "writer_client", gone)
        with pytest.raises(ConnectionError):
            await content_erasure.erase_user(org, "ann", ["ann"])
        async with pg.transaction() as conn:
            # A move off another shard is left as it is.
            await content_moves.end_from(conn, shards.dedicated)
        assert await _move_row(org) == {"step": "flipped", "target": target, "ended": False}
        async with pg.transaction() as conn:
            await content_moves.end_from(conn, source)
        assert await _move_row(org) == {"step": "source_lost", "target": target, "ended": True}
        assert await _move_row(claimed) == {"step": "dropped", "target": target, "ended": True}
        assert await content_erasure.erase_user(org, "ann", ["ann"]) == 1
    after = await _now(org, "docs")
    assert await _newest_state(target, after, FIRST) == "erased"
