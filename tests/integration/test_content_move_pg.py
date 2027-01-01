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
the namespace's row, and one after the flip drops both copies and ends the move, which a run
or a set-back ends where an older build's erasure left it open; a held erasure and the
hold's release after the flip end versions on both copies, the hold's kept key on both, and
one in a split's window reads each document's missing kept keys on its bucket's shard; an
org deletion's key step aborts an unflipped move, its shard step waits for the target copy's
drop, and the abort of the namespace that leads a pass is cut at the pass's time left; a
move does not start under an erasure's key step; a restore of the target before the drop
sets the namespace back on its source copy with what it took since, whether or not the
flip's `draining` row landed there, and a restore of the org that held only that namespace
there restores no backup; a move's drop and a set-back never both take the source copy,
whichever comes first; the drop waits while a restore of the target runs, and a restore
after the drop's claim refuses a backup older than the flip; a move does not flip onto a
target a restore runs on, or that is not `active`; a foreign target is refused; and a
namespace spreads over three shards by writer-bucket range, two splits and a change of
bucket count apart, each shard holding the documents of its buckets alone and every read
serving each document once, between a split's flip and its drop too, the shards' counts
summing to the namespace's and a search ranking as on one shard; a split cut short goes on
while its kept buckets take writes, its originals go with the documents that name them, a
narrowed document admits the same callers on the target, and once its drop was claimed a
restore of the target does not set it back; each shard a split spans comes back from its
backup with its buckets alone; an erasure of a spread namespace reaches every shard it
spans; a user erasure during a split's pause runs again without counting its attempt and
ends the user's versions after the flip; and a user erasure between a split's flip and its
drop, and the release leg's run of its waits, decide each moved document on the target, a
step that read the directory before the flip by running again
(docs/architecture/content-shards.md#a-namespace-larger-than-a-shard)."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, content_placement, leases, pg
from server.core.content_directory import ShardRange, ShardRefused
from server.core.errors import BackendUnavailableError, MoveHoldsWriters
from server.core.schema import content_migrate
from server.embedding import content as content_embedding
from server.erasure.app import content_masking, org_delete_content, saga, saga_steps
from server.erasure.store import org_deletions
from server.erasure.store.org_deletions import CONTENT_KEYS, CONTENT_SHARDS
from server.knowledge.app import (
    content_bm25,
    content_erasure,
    content_holds,
    content_move,
    content_recount,
    content_restore,
    content_search,
    content_term_stats,
    org_lists,
    shard_reads,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import list_group, namespace_group, principals
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.content_batch import Embedded, Entry, Op, StoredHead
from server.knowledge.domain.content_postings import term_id
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.legal_holds import Target
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import content_moves, content_postings, shard_holds, shard_writes
from server.knowledge.store import content_restores as restore_store
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration._content_shards import Shards, refresh_term_stats, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_holds_pg import _finish, _place, _release
from tests.integration.test_content_restore_pg import _backed_up as _backed_up_shard
from tests.integration.test_content_restore_pg import _drop as _drop_shard
from tests.integration.test_vector_leg_pg import _query, _values
from tests.unit.test_content_search import LEXICAL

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
        # The drop's fence: the directory caches' bound and the longest read. The read bound
        # stays high enough for the clock read before each leased write
        # (`rmt_carry.measure_send_clock`) on a loaded runner.
        monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.2)
        monkeypatch.setattr(settings, "ch_timeout_read_s", 1.0)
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
    "pair_postings": "pair_postings",
    "embed_queue": "embed_queue FINAL",
    "writer_epochs": "writer_epochs",
    "access_groups": "access_groups FINAL",
}
# The compared tables that carry no `ins_time`.
_UNTIMED = ("postings", "pair_postings")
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
        columns = "*" if times or table in _UNTIMED else "* EXCEPT (ins_time)"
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
    words too: a range ends at the key the bound's rows reach, inside a term as well, of
    `postings` and of `pair_postings` alike, whose five rows are one pair's here: a pair
    range bounded or copied from `postings` lands other rows."""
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

    held = await _rows(source, entry)
    assert sum(r["term"] == 0 for r in held["postings"]) == 5
    # One pair a document, "shared words": the digit is no term.
    assert [r["term"] for r in held["pair_postings"]] == [term_id("shared words")] * 5
    assert not {r["term"] for r in held["pair_postings"]} & {r["term"] for r in held["postings"]}
    # No range holds more than the bound's 2 rows: each document has one chunk, so no two
    # rows share a key, and the corpus term's 5 rows take several ranges.
    rows = len(held["postings"]) + len(held["pair_postings"])
    assert max(copied) <= 2 and sum(copied) == rows
    assert len(copied) >= rows // 2
    moved = await _rows(target, entry)
    assert (moved["postings"], moved["pair_postings"]) == (held["postings"], held["pair_postings"])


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
    for table in ("postings", "pair_postings", "heads"):
        assert moved[table] == served[table], table
    after = await _now(org, "docs")
    for uri in written:
        assert (await _current(target, after, uri)).state == "live"


async def test_a_range_with_more_rows_of_a_key_than_the_checks_attempts_copies_them_all(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each batch inserts its group's `access_groups` row again under one key. With no merge
    on either shard, one range holds three of them, more than the check's one attempt + 1:
    the range's first copy takes them all, where a copy that kept one a key never passed."""
    org = unique_org("cm-key")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    monkeypatch.setattr(settings, "content_move_check_attempts", 1)
    # Spans count from the epoch, so a day's ends at midnight: one of 10**9 s holds the run.
    span_s = 10**9
    monkeypatch.setattr(settings, "content_move_range_seconds", span_s)
    params = {"org_id": entry.org_id, "ns_id": entry.ns_id}
    clients = [await content_directory.writer_client(s) for s in (source, target)]
    for c in clients:
        await c.execute("SYSTEM STOP MERGES access_groups")
    try:
        # A document a batch, all in one writer bucket: the key holds the bucket.
        for i, uri in enumerate(_in_bucket(0, entry.writer_buckets, "key", 3)):
            assert await cw.submit(entry, [_write(entry, uri, f"notes {i}")]) == [None]
        held = await clients[0].query_all(f"SELECT * FROM access_groups WHERE {_NS}", params)
        assert len(held) == 3
        assert len({(r["access_group"], r["bucket"]) for r in held}) == 1
        spans = await content_moves.spans(
            clients[0], "access_groups", entry.org_id, entry.ns_id, span_s, None, None
        )
        assert len(spans) == 1
        report = await content_move.move(org, "docs", target)
        assert report.step == "dropping" and report.copied_again == 0
        moved = await clients[1].query_all(f"SELECT * FROM access_groups WHERE {_NS}", params)
        assert sorted(moved, key=repr) == sorted(held, key=repr)
    finally:
        for c in clients:
            await c.execute("SYSTEM START MERGES access_groups")


@pytest.mark.parametrize("split", [False, True])
async def test_a_move_reads_a_source_on_another_service_through_remote(
    shards: Shards, backed_up: None, split: bool
) -> None:
    """A move reads the source through `remote`; a split reads there the heads that name
    the originals it copies."""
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
        a = shards.pooled[0]
        reach = await content_move._reach(a, far)
        assert reach.endpoint.endswith(":9000") and not reach.secure
        if not split:
            entry = await directory_cases.place(org, "docs", a)
            assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
            source = await _rows(a, entry)

            report = await content_move.move(org, "docs", far)

            assert report.step == "dropping"
            assert await _rows(far, entry) == source
            return
        uris = _one_a_bucket(4)
        texts = {uri: f"far notes {i}" for i, uri in enumerate(uris)}
        entry = await _spread_four(org, a, texts)
        on_a = await content_directory.writer_client(a)
        blob = {"hold_no": 0, "part": 0, "data": "x", "size": 1, "org": org, "namespace": "docs"}
        names = {"org_id": entry.org_id, "ns_id": entry.ns_id}
        rows = [{**names, **blob, "sha256": _sha(t)} for t in texts.values()]
        await on_a.insert("document_blobs", rows)

        report = await content_move.move(org, "docs", far, buckets=(2, 3))

        assert report.step == "dropped"
        assert await _blobs(far, entry) == {_sha(texts[u]) for u in uris[2:]}
        assert await _blobs(a, entry) == {_sha(texts[u]) for u in uris[:2]}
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
    # The key transaction ends the move: the erasure drops both copies of the old id.
    assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}
    assert await content_moves.open_move(org, "docs") is None
    for shard in (target, source):
        found = await _placed(shard, entry)
        assert found is not None and found.state == "dropping"
    # No namespace serves the moved id from the target: a restore of it may start from a
    # backup older than the flip.
    flipped_at = await pg.fetchval("SELECT flipped_at FROM loom.content_moves WHERE org = $1", org)
    for of in (org, ""):
        run = await restore_store.start_run(target, of, "B0", flipped_at - timedelta(seconds=1))
        await restore_store.finish(run, "done")


@pytest.mark.parametrize("older", [False, True], ids=["ended", "left_open"])
async def test_an_erasure_while_the_drop_waits_for_a_backup_ends_the_move_unclaimed(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, older: bool
) -> None:
    """An erasure gives the namespace a fresh id while the run waits for the target's
    backup, and ends the move `dropped` unclaimed in that transaction, as it drops both
    copies of the moved id: the run's claim finds the move ended, and a restore of the
    target may start from a backup older than the flip. The claim ends `dropped` a move an
    older build's erasure left open."""
    org = unique_org("cm-erase-wait")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]
    claimed: list[content_moves.Move] = []
    claim_drop = content_moves.claim_drop

    async def erased_meanwhile(_run: Any, _backup: str) -> str:
        if older:
            await _erased_on_an_older_build(org, "docs")
        else:
            assert await content_erasure.drop_namespaces(org, ["docs"], mark=_mark) == 1
        return ""

    async def claims(conn: Any, move: content_moves.Move) -> content_moves.Move:
        claimed.append(move)
        return await claim_drop(conn, move)

    monkeypatch.setattr(content_move, "_backed_up", erased_meanwhile)
    monkeypatch.setattr(content_moves, "claim_drop", claims)
    if older:
        report = await content_move.move(org, "docs", target)
        assert (report.step, report.waiting) == ("dropped", "")
    else:
        with pytest.raises(content_moves.MoveEnded):
            await content_move.move(org, "docs", target)
    assert claimed == []
    assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}
    assert (await _now(org, "docs")).ns_id != entry.ns_id
    for shard in (target, source):
        found = await _placed(shard, entry)
        assert found is not None and found.state == "dropping", shard
    flipped_at = await pg.fetchval("SELECT flipped_at FROM loom.content_moves WHERE org = $1", org)
    run = await restore_store.start_run(target, "", "B0", flipped_at - timedelta(seconds=1))
    await restore_store.finish(run, "done")


async def test_an_erasure_after_the_claim_ends_the_move_and_frees_the_namespace(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run claimed the source copy's drop and stopped, then an erasure gave the namespace
    a fresh id. The erasure's key transaction ends the move `dropped`, so no open move holds
    the fresh namespace: it takes a change of its writer buckets, and a move of it starts
    afresh."""
    org = unique_org("cm-erase-claimed")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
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
            await content_move.move(org, "docs", target)
    assert await _move_row(org) == {"step": "dropping", "target": target, "ended": False}

    assert await content_erasure.drop_namespaces(org, ["docs"], mark=_mark) == 1
    assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}
    assert await content_moves.open_move(org, "docs") is None
    assert (await cw.change_buckets(org, "docs", 2)).writer_buckets == 2
    assert (await content_move.plan(org, "docs"))["goes_on_after"] == ""


@pytest.mark.parametrize("ends", ["run", "set_back"])
async def test_a_move_an_older_builds_erasure_left_open_ends_at_its_next_run_or_set_back(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """An older build's erasure gives the namespace a fresh id after the flip and leaves the
    move open (docs/architecture/rolling-upgrades.md, rule 1429). The move's next run ends
    it `dropped`, and so does a set-back of its target, which sets nothing back; the fresh
    namespace then takes a change of its writer buckets."""
    org = unique_org("cm-erase-older")
    source, target = shards.pooled
    entry = await directory_cases.place(org, "docs", source)
    assert await cw.submit(entry, [_write(entry, FIRST, "first notes")]) == [None]

    async def waits(_run: Any, _backup: str) -> str:
        return "a complete backup of the target shard that started after the flip"

    monkeypatch.setattr(content_move, "_backed_up", waits)
    assert (await content_move.move(org, "docs", target)).step == "flipped"
    await _erased_on_an_older_build(org, "docs")
    assert await _move_row(org) == {"step": "flipped", "target": target, "ended": False}

    if ends == "run":
        assert (await content_move.move(org, "docs")).step == "dropped"
    else:
        assert await content_restore.set_back(target) == 0
    assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}
    assert (await cw.change_buckets(org, "docs", 2)).writer_buckets == 2
    for shard in (target, source):
        found = await _placed(shard, entry)
        assert found is not None and found.state == "dropping", shard


async def _erased_on_an_older_build(org: str, namespace: str) -> None:
    """A namespace erasure as a build without `content_moves.end_renumbered` runs it: the
    fresh id, with the old id's flipped move left open."""

    async def leaves_open(*_args: Any) -> None:
        return None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_moves, "end_renumbered", leaves_open)
        assert await content_erasure.drop_namespaces(org, [namespace], mark=_mark) == 1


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


async def test_a_held_erasure_in_a_splits_window_reads_each_documents_versions_on_its_shard(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From a split's flip to its drop the source copy keeps the moved bucket's rows as they
    were at the flip. A namespace erasure under a document hold reads the versions that lack
    a kept key on the shard of each document's bucket alone, and the writer still puts a
    moved document's kept key on the source copy; the version no hold keeps ends on both
    copies."""
    org = unique_org("cm-split-held")
    source, target = shards.pooled
    await directory_cases.place(org, "docs", source)
    await cw.change_buckets(org, "docs", 2)
    entry = await _now(org, "docs")
    [kept] = _in_bucket(0, 2, "kept", 1)
    held, free = _in_bucket(1, 2, "moved", 2)
    writes = [_write(entry, u, f"notes {u}") for u in (kept, held, free)]
    assert await cw.submit(entry, writes) == [None] * 3

    async def pending(_run: Any, _backup: str) -> str:
        return "a complete backup of the target shard that started after the flip"

    monkeypatch.setattr(content_move, "_backed_up", pending)
    assert (await content_move.move(org, "docs", target, buckets=(1, 1))).step == "flipped"
    await _place(org, 1, Target("document", kept), Target("document", held))
    shard_of = {id(await content_directory.writer_client(s)): s for s in (source, target)}
    asked: list[tuple[int, list[bytes]]] = []
    lacking = shard_holds.lacking

    async def spy(c: Any, org_id: int, ns_id: int, holds: Any) -> list[shard_holds.Lacking]:
        asked.append((shard_of[id(c)], sorted(k for k, _ in holds.docs)))
        return await lacking(c, org_id, ns_id, holds)

    monkeypatch.setattr(shard_holds, "lacking", spy)
    assert await content_erasure.drop_namespaces(org, ["docs"], mark=_mark, saga="") == 1
    assert sorted(asked) == sorted([(source, [doc_address(kept)]), (target, [doc_address(held)])])
    after = await _now(org, "docs")
    assert (after.ns_id, after.state) == (entry.ns_id, "active")
    assert await _held_keys(source, after, kept) == [1]
    assert await _newest_state(source, after, kept) == "live"
    for shard in (target, source):
        assert await _held_keys(shard, after, held) == [1]
        assert await _newest_state(shard, after, held) == "live"
        assert await _newest_state(shard, after, free) == "erased"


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


@pytest.mark.parametrize("when", ["drop_first", "fenced", "ending", "erased"])
async def test_a_moves_drop_and_a_set_back_never_both_take_the_source_copy(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """The drop claims the move under the namespace's directory row lock while the row
    serves from the target, and a set-back reads the move's step under that lock as it
    turns the row `restoring`. A set-back that listed the move before the drop's claim
    leaves the source copy to the restore; a drop that read the directory row before a
    set-back fenced the source writes no row there; and a drop once the namespace serves
    from its source again leaves its rows alone. An erasure that runs once the namespace
    serves from its source again, before the set-back ends the move, ends it `dropped`, and
    the set-back still counts the namespace."""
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
        if when == "erased" and step == "reverted":
            # After the set-back handed its leases back, before the move's end.
            assert await content_erasure.drop_namespaces(org, ["docs"], mark=_mark) == 1
        return await finish(move, step, **kw)

    async def read_before(_org: str, _namespace: str) -> content_directory.Entry:
        return flipped

    monkeypatch.setattr(content_restore, "_bring_back", fenced)
    monkeypatch.setattr(content_moves, "finish", ending)
    if when == "fenced":
        # The drop read the directory row before the set-back turned it `restoring`.
        monkeypatch.setattr(content_move, "_entry", read_before)

    assert await content_restore.set_back(target) == 1

    if when == "erased":
        assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}
        fresh = await _now(org, "docs")
        assert fresh.ns_id != entry.ns_id and fresh.state == "active"
        for shard in (source, target):
            placed = await _placed(shard, entry)
            assert placed is not None and placed.state == "dropping", shard
        return

    [report] = drops
    assert report.step == "flipped"
    assert report.waiting == content_move.SET_BACK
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
    with pytest.raises(ShardRefused, match="a restore of a shard the move flips runs"):
        await content_move.move(org, "docs", target)
    assert await _move_row(org) == {"step": "caught_up", "target": target, "ended": False}
    moving = await _now(org, "docs")
    assert (moving.state, moving.shards) == ("moving", _on(source, entry))
    await restore_store.finish(run, "done")
    async with content_directory.writing() as w:
        await content_directory.set_shard_state(w, target, "closed")
    try:
        with pytest.raises(ShardRefused, match="a shard the move flips is not active"):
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
    key step's read under them places the namespace on the target, which is dropped with the
    source copy, nothing of the old id stays `active` on either shard, and the key
    transaction ends the move."""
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
    assert await _move_row(org) == {"step": "dropped", "target": target, "ended": True}
    # Both masking passes drop their copy.
    for shard in (source, target):
        await content_masking.mask_shard(shard, content_masking.Result())
        assert all(rows == [] for rows in (await _rows(shard, entry)).values()), shard


async def test_an_org_deletion_aborts_an_unflipped_move_and_waits_for_its_target_copy(
    shards: Shards,
) -> None:
    """The deletion's key step aborts the move, so no run flips it after, and marks what
    the target holds `dropping`; the shard step waits until the target's masking pass
    dropped that copy, which the directory never named. With less time for the abort than
    its lease takes may run, the key step leaves the move to a later pass."""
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
    # Less time for the abort than its lease takes may run leaves the move to a later pass,
    # however long the org's share, where another namespace leads the pass's key step.
    wait_s = cw.operation_wait_bound_s()
    assert not await org_delete_content.key_step(
        record, lambda: 600.0, abort_left_s=lambda: wait_s - 1, leads=lambda: False
    )
    assert await _move_row(org) == {"step": "copied", "target": target, "ended": False}

    assert await org_delete_content.key_step(
        record, lambda: 600.0, abort_left_s=lambda: wait_s, leads=lambda: False
    )

    assert await _move_row(org) == {"step": "aborted", "target": target, "ended": True}
    assert (await _now(org, "docs")).state == "dropping"
    with pytest.raises(ShardRefused, match="dropping"):
        await content_move.move(org, "docs", target)
    for shard in (source, target):
        found = await _placed(shard, entry)
        assert found is not None and found.state == "dropping", shard
    record.step = CONTENT_SHARDS
    await content_masking.mask_shard(source, content_masking.Result())
    assert await org_delete_content.shard_step(record, lambda: 600.0) is False
    await content_masking.mask_shard(target, content_masking.Result())
    assert all(rows == [] for rows in (await _rows(target, entry)).values())
    assert await org_delete_content.shard_step(record, lambda: 600.0) is True
    assert await content_directory.org_places(org) == (None, {})


async def test_an_org_deletions_leading_abort_cut_at_the_pass_counts_and_keeps_the_move(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace that leads the pass's key step has its move aborted whatever the wait,
    but only within the pass's time left: a take's wait longer than that is cut, which fails
    the step (PassTooShort) with the move still open, no lease held and each bucket's row
    released again, as a failed take leaves it. The next pass with the time aborts it."""
    org = unique_org("cm-org-cut")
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
    # The writer lets its buckets go, and with no synchronous durability a take of a
    # released row waits the TTL and the send bound, as one of a stopped run's rows does.
    await cw.shut_down()
    monkeypatch.setattr(settings, "pg_durability", "local")
    moving = await _now(org, "docs")
    names = [cw.lease_name(moving.org_id, moving.ns_id, b) for b in range(moving.writer_buckets)]

    async with asyncio.timeout(30):
        with pytest.raises(org_delete_content.PassTooShort, match="'docs' did not end"):
            await org_delete_content.key_step(
                record, lambda: 600.0, abort_left_s=lambda: 1.0, leads=lambda: True
            )

    assert await _move_row(org) == {"step": "copied", "target": target, "ended": False}
    assert (await _now(org, "docs")).state == "moving"
    assert not any(cw.operation_holds(org, "docs", b) for b in range(moving.writer_buckets))
    for name in names:
        found = await leases.writer_row(name)
        assert found is not None and found.released, name
    monkeypatch.setattr(settings, "pg_durability", "synchronous")
    assert await org_delete_content.key_step(
        record, lambda: 600.0, abort_left_s=lambda: 600.0, leads=lambda: True
    )
    assert await _move_row(org) == {"step": "aborted", "target": target, "ended": True}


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
    with pytest.raises(BackendUnavailableError, match="refused a step.s rows"):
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


def _one_a_bucket(count: int, name: str = "spread") -> list[str]:
    """An address in each of `count` writer buckets, in bucket order."""
    found: dict[int, str] = {}
    i = 0
    while len(found) < count:
        uri = f"doc://{name}-{i}"
        found.setdefault(content_directory.doc_bucket(doc_address(uri), count), uri)
        i += 1
    return [found[b] for b in range(count)]


def _near_first(monkeypatch: pytest.MonkeyPatch, entry: content_directory.Entry) -> None:
    """Every search's query vector: in the first document's cluster."""

    async def near(_text: str, _model: str, *, reads: Any) -> list[float]:
        return [float(x) for x in _query(entry, 0, 1)]

    monkeypatch.setattr(content_embedding, "documents_vector", near)


async def _with_vectors(entry: content_directory.Entry, uris: list[str], first: int = 0) -> None:
    vectors = []
    for i, uri in enumerate(uris, first):
        head = await _current(entry.shard_of(doc_address(uri)), entry, uri)
        vectors.append(
            Embedded(
                doc_key=doc_address(uri),
                content_version=head.content_version,
                chunk=0,
                model=entry.models[0],
                values=_values(entry, i),
                scale=0.01,
                input_hmac=b"\x01" * 32,
                hidden=False,
                hidden_passage=0,
            )
        )
    assert await cw.submit_vectors(entry, vectors) == [True] * len(uris)


async def _served(org: str, texts: dict[str, str]) -> tuple[list[str], list[str]]:
    """The documents a list pages and those a search finds, in their order, once each get
    serves its text."""
    caller = principals()
    for uri, text in texts.items():
        got = await shard_reads.get(org, "docs", uri, caller)
        assert got.document is not None and got.document.text == text, uri
    page = await shard_reads.list_page(org, "docs", caller, limit=50)
    answer = await content_search.search(
        org, ["docs"], "spread notes", caller, limit=50, lexical_weight=LEXICAL
    )
    assert answer.coverage == []
    return [d.source_uri for d in page.documents], [h.source_uri for h in answer.hits]


async def _held(shard: int, entry: content_directory.Entry) -> set[bytes]:
    """The documents whose heads `shard` holds of the namespace."""
    return {bytes(r["doc_key"]) for r in (await _rows(shard, entry))["heads"]}


async def _code_rows(shard: int, entry: content_directory.Entry) -> int:
    c = await content_directory.writer_client(shard)
    rows = await c.query_all(
        f"SELECT count() AS n FROM vector_codes WHERE {_NS}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return int(rows[0]["n"])


async def _term_counts(shard_ids: list[int], entry: content_directory.Entry) -> dict[Any, Any]:
    """The namespace's `term_df` sums of each (term, level) over `shard_ids`, those that
    sum to nothing left out: what the term statistics of a search over the shards count."""
    summed: dict[Any, tuple[int, int]] = {}
    for shard in shard_ids:
        for r in (await _rows(shard, entry))["term_df"]:
            key = (int(r["term"]), int(r["level"]))
            chunks, postings = summed.get(key, (0, 0))
            summed[key] = (chunks + int(r["chunks"]), postings + int(r["postings"]))
    return {k: v for k, v in summed.items() if v != (0, 0)}


async def _ranking(org: str, shard_ids: list[int]) -> dict[str, tuple[Any, ...]]:
    """Each document a search of the namespace finds, with the shards' term statistics
    refreshed: its rank in each leg and its fused score."""
    await refresh_term_stats(shard_ids)
    content_bm25.reset_cache()
    answer = await content_search.search(
        org, ["docs"], "spread notes", principals(), limit=50, lexical_weight=LEXICAL
    )
    assert answer.coverage == []
    return {h.source_uri: (h.vector_rank, h.lexical_rank, round(h.score, 9)) for h in answer.hits}


async def _documents(shard: int, entry: content_directory.Entry) -> tuple[int, int]:
    """The namespace's live documents on `shard` and their running count there."""
    c = await content_directory.writer_client(shard)
    found = await content_postings.documents(c, entry.org_id, entry.ns_id)
    return found.found, found.counted


async def test_a_namespace_larger_than_a_shard_spreads_over_three_shards_by_bucket_range(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()
    # Every query term draws candidates, so the keyword ranking reads the summed counts.
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    org = shards.dedicated_org
    a, b = shards.pooled
    c = shards.dedicated
    await directory_cases.place(org, "docs", a)
    await cw.change_buckets(org, "docs", 4)
    entry = await _now(org, "docs")
    # A document in each bucket of 12, so of 4 and of 6 alike, each scoring apart on the
    # query's keywords.
    uris = _one_a_bucket(12)
    texts = {uri: "spread " * (i + 1) + f"notes {i}" for i, uri in enumerate(uris)}
    writes = [_write(entry, uri, text) for uri, text in texts.items()]
    assert await cw.submit(entry, writes) == [None] * len(writes)
    await _with_vectors(entry, uris)

    _near_first(monkeypatch, entry)
    # Every bucket of a namespace on one shard moves by default; a split names its buckets,
    # by default to the org's dedicated shard.
    with pytest.raises(ShardRefused, match="start or end"):
        await content_move.plan(org, "docs", buckets=(1, 2))
    planned = await content_move.plan(org, "docs", buckets=(2, 3))
    assert (planned["source"], planned["buckets"], planned["target"]) == ([a], [2, 3], c)
    ranked = [await _ranking(org, [a])]
    whole = [await _term_counts([a], entry)]

    # Between a split's flip and its drop, both copies hold the moved buckets, every read
    # serves each document once, and the shards' counts sum to the namespace's.
    between: list[tuple[list[str], list[str]]] = []
    drop = content_move._drop_source

    async def read_first(run: Any, backup: str) -> None:
        if not run.move.past("dropped"):
            between.append(await _served(org, texts))
            spanned = sorted({run.report.source, *(r.shard for r in run.entry.shards)})
            assert await _term_counts(spanned, run.entry) == whole[-1]
            assert await _ranking(org, spanned) == ranked[-1]
        await drop(run, backup)

    monkeypatch.setattr(content_move, "_drop_source", read_first)

    report = await content_move.move(org, "docs", buckets=(2, 3))

    assert (report.source, report.target, report.step) == (a, c, "dropped")
    assert (report.first, report.last) == (2, 3)
    [(listed, found)] = between
    assert sorted(listed) == sorted(uris) and sorted(found) == sorted(uris)
    split = await _now(org, "docs")
    assert split.state == "active" and split.target == ()
    assert split.shards == (ShardRange(0, 1, a), ShardRange(2, 3, c))
    for shard in (a, c):
        placed = await _placed(shard, split)
        assert placed is not None
        assert (placed.state, placed.generation) == ("active", split.generation)
    assert await _move_row(org) == {"step": "dropped", "target": c, "ended": True}
    # Each shard holds its buckets' documents alone, and the target coded what it took.
    keys = {doc_address(uri): content_directory.doc_bucket(doc_address(uri), 4) for uri in uris}
    assert await _held(a, split) == {k for k, n in keys.items() if n < 2}
    assert await _held(c, split) == {k for k, n in keys.items() if n >= 2}
    assert await _code_rows(c, split) == 6
    # The source counts what it keeps: its recount finds nothing to correct.
    assert await _term_counts([a, c], split) == whole[-1]
    assert await _documents(a, split) == (6, 6) and await _documents(c, split) == (6, 6)
    on_a = await content_directory.writer_client(a)
    assert await content_recount.recount_now(on_a, split.org_id, split.ns_id, "it-split") == 0
    # The search ranks as it did on one shard.
    assert await _ranking(org, [a, c]) == ranked[-1]
    # A write goes to its bucket's shard.
    later = {
        uri: "notes " * (i + 1) + f"later {i}" for i, uri in enumerate(_one_a_bucket(4, "later"))
    }
    for uri, text in later.items():
        assert await cw.submit(split, [_write(split, uri, text)]) == [None]
        assert (await _current(split.shard_of(doc_address(uri)), split, uri)).state == "live"
    await _with_vectors(split, list(later), len(uris))
    texts |= later

    # Six buckets keep each shard's document keys; then a third shard takes bucket 2.
    with pytest.raises(ShardRefused, match="would move documents between shards"):
        await cw.change_buckets(org, "docs", 5)
    await cw.change_buckets(org, "docs", 6)
    six = await _now(org, "docs")
    assert six.shards == (ShardRange(0, 2, a), ShardRange(3, 5, c))
    between.clear()
    whole.append(await _term_counts([a, c], six))
    ranked.append(await _ranking(org, [a, c]))

    report = await content_move.move(org, "docs", b, buckets=(2, 2))

    assert (report.source, report.target, report.step) == (a, b, "dropped")
    [(listed, found)] = between
    assert sorted(listed) == sorted(texts)
    assert len(found) == len(set(found)) and set(uris) <= set(found) <= set(texts)
    spread = await _now(org, "docs")
    assert spread.shards == (ShardRange(0, 1, a), ShardRange(2, 2, b), ShardRange(3, 5, c))
    every = [doc_address(uri) for uri in texts]
    for r in spread.shards:
        mine = {k for k in every if r.first <= content_directory.doc_bucket(k, 6) <= r.last}
        assert await _held(r.shard, spread) == mine, r
        # The postings too: a bucket's log from before the change names other documents.
        lo, hi = content_directory.bucket_keys(r.first, r.last, 6)
        postings = (await _rows(r.shard, spread))["postings"]
        assert postings and all(lo <= p["doc_key8"] <= hi for p in postings), r
    listed, found = await _served(org, texts)
    assert sorted(listed) == sorted(texts)
    assert len(found) == len(set(found)) and set(uris) <= set(found) <= set(texts)
    assert await _term_counts([a, b, c], spread) == whole[-1]
    assert await _ranking(org, [a, b, c]) == ranked[-1]


def _in_bucket(bucket: int, count: int, name: str, n: int) -> list[str]:
    """`n` addresses in writer bucket `bucket` of `count`."""
    found: list[str] = []
    i = 0
    while len(found) < n:
        uri = f"doc://{name}-{i}"
        if content_directory.doc_bucket(doc_address(uri), count) == bucket:
            found.append(uri)
        i += 1
    return found


async def _spread_four(org: str, shard: int, texts: dict[str, str]) -> content_directory.Entry:
    """`org`'s namespace on `shard` in four writer buckets, holding `texts` with vectors."""
    await directory_cases.place(org, "docs", shard)
    await cw.change_buckets(org, "docs", 4)
    entry = await _now(org, "docs")
    writes = [_write(entry, uri, text) for uri, text in texts.items()]
    assert await cw.submit(entry, writes) == [None] * len(writes)
    await _with_vectors(entry, list(texts))
    return entry


async def _blobs(shard: int, entry: content_directory.Entry) -> set[str]:
    c = await content_directory.writer_client(shard)
    rows = await c.query_all(
        f"SELECT DISTINCT toString(sha256) AS sha256 FROM document_blobs WHERE {_NS}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return {str(r["sha256"]) for r in rows}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def test_a_split_cut_short_goes_on_and_is_not_set_back_once_its_drop_is_claimed(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A split stopped after its catch-up goes on from there with what its buckets took
    meanwhile, while its kept buckets' writers go on writing, the tables no document key
    places included; the originals its documents name go with them, and one a kept
    document names too stays, as does one a kept writer inserts after the flip; a narrowed
    document admits the same callers on the target;
    and once its drop is claimed, a restore of the target does not set the namespace back
    on a source copy that may lack the moved rows: the run started again ends the drop."""
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()
    org = shards.dedicated_org
    a, c = shards.pooled[0], shards.dedicated
    uris = _one_a_bucket(4)
    # Buckets 0 and 3 hold a document of the same text, whose one original both name.
    named = ("spread shared", "spread kept", "spread moved", "spread shared")
    texts = dict(zip(uris, named, strict=True))
    entry = await _spread_four(org, a, texts)
    ana = principals(emails=["ana@example.com"])
    [narrowed] = _in_bucket(2, 4, "narrowed", 1)
    narrow = list_group(entry.ns_id, DIRECT, AccessList(emails=("ana@example.com",)))
    only_ana = replace(_write(entry, narrowed, "spread for ana"), group=narrow)
    assert await cw.submit(entry, [only_ana]) == [None]
    await _with_vectors(entry, [narrowed])
    on_a = await content_directory.writer_client(a)
    blob = {"hold_no": 0, "part": 0, "data": "x", "size": 1, "org": org, "namespace": "docs"}
    names = {"org_id": entry.org_id, "ns_id": entry.ns_id}
    shas = sorted({_sha(t) for t in texts.values()})
    await on_a.insert("document_blobs", [{**names, **blob, "sha256": s} for s in shas])

    _near_first(monkeypatch, entry)

    async def finds(caller: frozenset[bytes]) -> set[str]:
        answer = await content_search.search(
            org, ["docs"], "spread", caller, limit=50, lexical_weight=LEXICAL
        )
        return {h.source_uri for h in answer.hits}

    assert narrowed in await finds(ana) and narrowed not in await finds(principals())

    refresh = content_term_stats.refresh_namespace

    async def cut(*_a: Any, **_kw: Any) -> int:
        raise ConnectionError("the cell's ClickHouse went away")

    monkeypatch.setattr(content_term_stats, "refresh_namespace", cut)
    with pytest.raises(ConnectionError):
        await content_move.move(org, "docs", buckets=(2, 3))
    assert await _move_row(org) == {"step": "caught_up", "target": c, "ended": False}
    moving = await _now(org, "docs")
    [meanwhile] = _in_bucket(3, 4, "meanwhile", 1)
    texts[meanwhile] = "spread meanwhile"
    assert await cw.submit(moving, [_write(moving, meanwhile, texts[meanwhile])]) == [None]
    monkeypatch.setattr(content_term_stats, "refresh_namespace", refresh)

    # Under the moved buckets' leases, a kept bucket's writer interns a new group after
    # each copy of a table no document key places, before its check reads it.
    kept_all = _in_bucket(0, 4, "kept", 8)
    kept_writes = list(kept_all)
    step_5 = [False]
    ranges, copy = content_move._ranges, content_moves.copy

    async def at_step_5(run: Any, lo: Any, hi: Any, **kw: Any) -> None:
        step_5[0] = hi is None
        await ranges(run, lo, hi, **kw)

    async def writes_after(target: Any, table: Any, *args: Any) -> int:
        copied = await copy(target, table, *args)
        if step_5[0] and not content_moves.bucket_term(table, args[-1]) and kept_writes:
            uri = kept_writes.pop()
            group = list_group(entry.ns_id, DIRECT, AccessList(emails=(f"{uri[6:]}@example.com",)))
            write = replace(_write(moving, uri, "spread kept meanwhile"), group=group)
            assert await cw.submit(moving, [write]) == [None]
        return copied

    monkeypatch.setattr(content_move, "_ranges", at_step_5)
    monkeypatch.setattr(content_moves, "copy", writes_after)
    # The drop is cut short after its claim.
    flipped: list[content_moves.Move] = []
    claim_drop = content_moves.claim_drop

    async def claims(conn: Any, move: content_moves.Move) -> content_moves.Move:
        flipped.append(move)
        return await claim_drop(conn, move)

    async def cut_drop(*_a: Any, **_kw: Any) -> None:
        raise ConnectionError("the source shard went away mid-drop")

    drop_buckets = content_moves.drop_buckets
    monkeypatch.setattr(content_moves, "claim_drop", claims)
    monkeypatch.setattr(content_moves, "drop_buckets", cut_drop)
    with pytest.raises(ConnectionError):
        await content_move.move(org, "docs")
    assert len(kept_writes) < 8
    assert await _move_row(org) == {"step": "dropping", "target": c, "ended": False}
    # A restore of the target that read the move while `flipped` leaves it too.
    [move] = flipped
    assert move.step == "flipped"
    assert not await content_restore._set_back(move)
    assert await content_restore.set_back(c) == 0
    split = await _now(org, "docs")
    assert split.state == "active" and split.shards == (ShardRange(0, 1, a), ShardRange(2, 3, c))
    assert await _move_row(org) == {"step": "dropping", "target": c, "ended": False}

    monkeypatch.setattr(content_moves, "drop_buckets", drop_buckets)
    # A kept bucket's writer uploads the moved document's bytes after the flip, its original
    # landing before its head: the drop deletes only originals inserted before the flip.
    late = {**names, **blob, "sha256": _sha("spread moved")}
    await on_a.insert("document_blobs", [late])
    assert (await content_move.move(org, "docs")).step == "dropped"

    written = set(kept_all) - set(kept_writes)
    every = [doc_address(u) for u in (*texts, narrowed, *written)]
    for r in split.shards:
        mine = {k for k in every if r.first <= content_directory.doc_bucket(k, 4) <= r.last}
        assert await _held(r.shard, split) == mine, r
    kept = {_sha("spread shared"), _sha("spread kept"), _sha("spread moved")}
    assert await _blobs(a, split) == kept
    assert await _blobs(c, split) == {_sha("spread shared"), _sha("spread moved")}
    # Every document is embedded, so a search reads the whole namespace.
    await _with_vectors(split, [meanwhile, *sorted(written)], len(texts))
    listed, found = await _served(org, texts)
    assert sorted(listed) == sorted(texts) and sorted(found) == sorted(texts)
    assert narrowed in await finds(ana) and narrowed not in await finds(principals())
    got = await shard_reads.get(org, "docs", narrowed, ana)
    assert got.document is not None and got.document.text == "spread for ana"
    assert (await shard_reads.get(org, "docs", narrowed, principals())).document is None


async def test_each_shard_a_split_spans_comes_back_from_its_backup_with_its_buckets_alone(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup of the source taken before the split's drop holds the moved buckets' rows
    and originals: the source's restore deletes them, as the drop does, and the target's
    keeps what it holds. After each, every read serves each document once."""
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()
    # A per-org restore waits out the directory caches, the longest read and the org lists'
    # readers.
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.5)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 5.0)
    monkeypatch.setattr(org_lists, "_wait_s", lambda: 0.05)
    monkeypatch.setattr(content_restore, "POLL_S", 0.2)
    org = shards.dedicated_org
    a, c = shards.pooled[0], shards.dedicated
    texts = {uri: f"spread notes {i}" for i, uri in enumerate(_one_a_bucket(4))}
    entry = await _spread_four(org, a, texts)
    on_a = await content_directory.writer_client(a)
    blob = {"hold_no": 0, "part": 0, "data": "x", "size": 1, "org": org, "namespace": "docs"}
    names = {"org_id": entry.org_id, "ns_id": entry.ns_id}
    originals = [{**names, **blob, "sha256": _sha(t)} for t in texts.values()]
    await on_a.insert("document_blobs", originals)

    _near_first(monkeypatch, entry)
    drop = content_move._drop_source

    async def backed_up_first(run: Any, backup: str) -> None:
        if not run.move.past("dropping"):
            await _backed_up_shard(monkeypatch, a)
        await drop(run, backup)

    monkeypatch.setattr(content_move, "_drop_source", backed_up_first)
    assert (await content_move.move(org, "docs", buckets=(2, 3))).step == "dropped"
    split = await _now(org, "docs")
    keys = {doc_address(uri): content_directory.doc_bucket(doc_address(uri), 4) for uri in texts}
    kept = {k for k, n in keys.items() if n < 2}
    moved = set(keys) - kept
    kept_blobs = {_sha(t) for uri, t in texts.items() if doc_address(uri) in kept}
    moved_blobs = {_sha(t) for t in texts.values()} - kept_blobs

    report = await content_restore.restore_org(a, org)

    assert report.namespaces == 1
    assert await _held(a, split) == kept and await _held(c, split) == moved
    # The originals the backup holds of the moved documents, inserted before the restored
    # copy's clock, go too.
    assert await _blobs(a, split) == kept_blobs and await _blobs(c, split) == moved_blobs
    lo, hi = content_directory.bucket_keys(0, 1, 4)
    assert all(lo <= p["doc_key8"] <= hi for p in (await _rows(a, split))["postings"])
    listed, found = await _served(org, texts)
    assert sorted(listed) == sorted(texts) and sorted(found) == sorted(texts)

    await _backed_up_shard(monkeypatch, c)
    assert (await content_restore.restore_org(c, org)).namespaces == 1
    assert await _held(a, split) == kept and await _held(c, split) == moved
    assert await _blobs(a, split) == kept_blobs and await _blobs(c, split) == moved_blobs
    listed, found = await _served(org, texts)
    assert sorted(listed) == sorted(texts) and sorted(found) == sorted(texts)


async def test_a_restore_of_one_org_on_a_splits_source_waits_for_the_drops_claim(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A split does not flip while a restore of its org runs on the shard it leaves, and a
    restore of the org there does not start before the split's drop is claimed: it would
    put the backup's copy of the moved buckets in place of the one a lost target sets them
    back on, whose replay starts an hour before the flip. A target lost then sets every
    moved document back on the source. `set_back_flip` names no flip for the split while the
    directory names its target, and names its flip once a set-back placed the namespace back
    on the source, before the set-back ends the move and after."""
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()
    org = shards.dedicated_org
    a, c = shards.pooled[0], shards.dedicated
    texts = {uri: f"spread notes {i}" for i, uri in enumerate(_one_a_bucket(4))}
    entry = await _spread_four(org, a, texts)

    async def waits(_run: Any, _backup: str) -> str:
        return "a backup"

    async def backup_of(_shard: Any, _backup: str) -> tuple[str, datetime]:
        return "a backup", datetime.now(UTC)

    _near_first(monkeypatch, entry)
    monkeypatch.setattr(content_move, "_backed_up", waits)
    monkeypatch.setattr(content_restore, "_backup_of", backup_of)
    run = await restore_store.start_run(a, org, "a backup", datetime.now(UTC))
    with pytest.raises(ShardRefused, match="a restore of a shard the move flips runs"):
        await content_move.move(org, "docs", buckets=(2, 3))
    await restore_store.finish(run, "done")
    assert (await content_move.move(org, "docs")).step == "flipped"
    split = await _now(org, "docs")
    assert split.shards == (ShardRange(0, 1, a), ShardRange(2, 3, c))

    with pytest.raises(ShardRefused, match=f"namespace '{org}/docs' moved buckets off shard {a}"):
        await content_restore.plan(a, org)
    with pytest.raises(ShardRefused, match=f"namespace '{org}/docs' moved buckets off shard {a}"):
        await content_restore.restore_org(a, org)
    open_runs = await pg.fetchval(
        "SELECT count(*) FROM loom.content_restores WHERE shard = $1 AND org = $2 "
        "AND step <> 'done'",
        a,
        org,
    )
    assert open_runs == 0
    every = {doc_address(uri) for uri in texts}
    assert await _held(a, split) == every
    # `set_back_flip` skips a split whose target the directory still names, and returns the
    # flip of one whose directory a set-back placed back on the source (`(a,)`) before it
    # ended the move.
    move = await content_moves.open_move(org, "docs")
    assert move is not None and move.flipped_at is not None
    before = datetime.now(UTC)
    ns_id = split.ns_id
    assert await content_moves.set_back_flip(a, org, ns_id, before, split.shard_ids()) is None
    assert await content_moves.set_back_flip(a, org, ns_id, before, (a,)) == move.flipped_at

    # The target is lost before any backup of it: its restore replays no batch log written
    # before the flip.
    monkeypatch.setattr(content_restore, "LOG_MARGIN", timedelta(0))
    assert await content_restore.set_back(c) == 1
    back = await _now(org, "docs")
    assert (back.state, back.shards) == ("active", (ShardRange(0, 3, a),))
    assert await _held(a, back) == every
    listed, found = await _served(org, texts)
    assert sorted(listed) == sorted(texts) and sorted(found) == sorted(texts)
    assert await _move_row(org) == {"step": "reverted", "target": c, "ended": True}
    flip = await content_moves.set_back_flip(a, org, ns_id, before, back.shard_ids())
    assert flip == move.flipped_at


async def test_a_claimed_split_drops_its_source_copy_after_a_whole_restore_of_its_target(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole restore of a split's target after the drop's claim leaves the namespace to
    the backup the claim waited for and points the move at the shard it restored into, so
    the run started again drops the moved buckets from the source."""
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()
    monkeypatch.setattr(content_restore, "POLL_S", 0.2)
    org = shards.dedicated_org
    a, c = shards.pooled[0], shards.dedicated
    texts = {uri: f"spread notes {i}" for i, uri in enumerate(_one_a_bucket(4))}
    entry = await _spread_four(org, a, texts)

    async def cut_drop(*_a: Any, **_kw: Any) -> None:
        raise ConnectionError("the source shard went away mid-drop")

    _near_first(monkeypatch, entry)
    drop_buckets = content_moves.drop_buckets
    monkeypatch.setattr(content_moves, "drop_buckets", cut_drop)
    with pytest.raises(ConnectionError):
        await content_move.move(org, "docs", buckets=(2, 3))
    assert await _move_row(org) == {"step": "dropping", "target": c, "ended": False}
    monkeypatch.setattr(content_moves, "drop_buckets", drop_buckets)
    await _backed_up_shard(monkeypatch, c)

    report = await content_restore.restore_shard(c)
    try:
        assert (report.set_back, report.namespaces) == (0, 1)
        assert await _move_row(org) == {
            "step": "dropping",
            "target": report.target,
            "ended": False,
        }
        restored = await _now(org, "docs")
        assert restored.shards == (ShardRange(0, 1, a), ShardRange(2, 3, report.target))

        assert (await content_move.move(org, "docs")).step == "dropped"

        buckets = {doc_address(u): content_directory.doc_bucket(doc_address(u), 4) for u in texts}
        kept = {k for k, b in buckets.items() if b < 2}
        assert await _held(a, restored) == kept
        assert await _held(report.target, restored) == set(buckets) - kept
        listed, found = await _served(org, texts)
        assert sorted(listed) == sorted(texts) and sorted(found) == sorted(texts)
    finally:
        await cw.shut_down()
        await _drop_shard(report.target)


async def test_a_move_of_one_shards_whole_entry_replays_its_own_buckets_alone(
    shards: Shards, backed_up: None
) -> None:
    """A move that takes every bucket one shard holds of a spread namespace is no split, as
    that shard keeps none: its replay of the batch logs still inserts on the target the
    postings of its own buckets' documents alone, which no other shard's erasure reaches
    there."""
    org = shards.dedicated_org
    a, b = shards.pooled
    c = shards.dedicated
    texts = {uri: f"spread notes {i}" for i, uri in enumerate(_one_a_bucket(4))}
    await _spread_four(org, a, texts)
    assert (await content_move.move(org, "docs", c, buckets=(2, 3))).step == "dropped"
    spread = await _now(org, "docs")

    report = await content_move.move(org, "docs", b, buckets=(2, 3))

    # The source copy waits for its masking pass.
    assert report.step == "dropping"
    moved = await _now(org, "docs")
    assert moved.shards == (ShardRange(0, 1, a), ShardRange(2, 3, b))
    lo, hi = content_directory.bucket_keys(2, 3, 4)
    postings = (await _rows(b, moved))["postings"]
    assert postings and all(lo <= p["doc_key8"] <= hi for p in postings)
    assert await _held(b, moved) == await _held(c, spread)


async def test_an_erasure_of_a_spread_namespace_reaches_every_shard_it_spans(
    shards: Shards, backed_up: None
) -> None:
    """A user's erasure ends their versions on the shard of each one's bucket; the
    namespace's drops its copy on every shard, and no row of it is left on any."""
    org = shards.dedicated_org
    a, c = shards.pooled[0], shards.dedicated
    uris = _one_a_bucket(4)
    await directory_cases.place(org, "docs", a)
    await cw.change_buckets(org, "docs", 4)
    entry = await _now(org, "docs")
    # Bob wrote the documents of buckets 0 and 3, ann the others.
    users = ("bob", "ann", "ann", "bob")
    writes = [
        _write(entry, u, f"notes {i}", user)
        for i, (u, user) in enumerate(zip(uris, users, strict=True))
    ]
    assert await cw.submit(entry, writes) == [None] * 4
    assert (await content_move.move(org, "docs", buckets=(2, 3))).step == "dropped"
    split = await _now(org, "docs")

    assert await content_erasure.erase_user(org, "bob", ["bob"]) == 2

    for uri, user in zip(uris, users, strict=True):
        shard = split.shard_of(doc_address(uri))
        assert await _newest_state(shard, split, uri) == ("erased" if user == "bob" else "live")

    async def mark(_conn: Any) -> None:
        return None

    assert await content_erasure.drop_namespaces(org, ["docs"], mark=mark) == 1
    for shard in (a, c):
        found = await _placed(shard, split)
        assert found is not None and found.state == "dropping"
        await content_masking.mask_shard(shard, content_masking.Result())
        gone = await _placed(shard, split)
        assert gone is not None and gone.state == "dropped"
        client = await content_directory.writer_client(shard)
        held = await restore_store.held_pairs(client, content_masking.DROPPED_TABLES)
        assert (split.org_id, split.ns_id) not in held, shard


async def test_a_user_erasure_met_by_a_splits_pause_runs_again_without_counting_its_attempt(
    shards: Shards, backed_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's erasure during a split's recount, under the moved buckets' leases, writes
    nothing and fails with MoveHoldsWriters, whose attempt the saga gives back; once the
    split flips, it ends the user's versions on the shard of each one's bucket."""
    org = shards.dedicated_org
    a = shards.pooled[0]
    uris = _one_a_bucket(4)
    await directory_cases.place(org, "docs", a)
    await cw.change_buckets(org, "docs", 4)
    entry = await _now(org, "docs")
    # Bob wrote the documents of buckets 0 and 3, a kept and a moved one; ann the others.
    users = ("bob", "ann", "ann", "bob")
    writes = [
        _write(entry, u, f"notes {i}", user)
        for i, (u, user) in enumerate(zip(uris, users, strict=True))
    ]
    assert await cw.submit(entry, writes) == [None] * 4
    met: list[MoveHoldsWriters] = []
    recount = content_move._recount

    async def erased_meanwhile(run: Any) -> None:
        with pytest.raises(MoveHoldsWriters) as e:
            await content_erasure.erase_user(org, "bob", ["bob"])
        met.append(e.value)
        await recount(run)

    monkeypatch.setattr(content_move, "_recount", erased_meanwhile)
    assert (await content_move.move(org, "docs", buckets=(2, 3))).step == "dropped"

    [refused] = met
    step = saga_steps.ErasureStepError("content_shards.erase_by_user", refused)
    assert saga._gives_back_attempt(step)
    split = await _now(org, "docs")
    for uri in uris:
        assert await _newest_state(split.shard_of(doc_address(uri)), split, uri) == "live"
    assert await content_erasure.erase_user(org, "bob", ["bob"]) == 2
    for uri, user in zip(uris, users, strict=True):
        shard = split.shard_of(doc_address(uri))
        assert await _newest_state(shard, split, uri) == ("erased" if user == "bob" else "live")


async def _waits(shard: int, entry: content_directory.Entry) -> dict[tuple[int, bytes], int]:
    """Each `hold_waits` key of `entry` on `shard`, (hold, doc_key), and whether it is done."""
    c = await content_directory.writer_client(shard)
    rows = await c.query_all(
        f"SELECT hold, hex(doc_key) AS doc_key_hex, done FROM hold_waits FINAL WHERE {_NS}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return {(int(r["hold"]), bytes.fromhex(r["doc_key_hex"])): int(r["done"]) for r in rows}


async def test_a_user_erasure_in_a_splits_window_decides_each_moved_document_on_the_target(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From a split's flip to its drop the source copy keeps the moved bucket's rows as they
    were at the flip. A user erasure decides each moved document by its heads and holds on
    the target: a version another writer changed there since stays, and so does one a hold
    names by a tag it took there, with a wait; the release leg leaves the source copy's
    waits of the moved bucket to the target, where a hold still names the document."""
    org = unique_org("cm-split-erase")
    source, target = shards.pooled
    await directory_cases.place(org, "docs", source)
    await cw.change_buckets(org, "docs", 2)
    entry = await _now(org, "docs")
    retaken, retagged, ended, waited = _in_bucket(1, 2, "moved", 4)
    drive, legal = source_tag("drive"), source_tag("legal")
    writes = [_write(entry, u, f"bob's {u}", "bob") for u in (retaken, retagged, ended)]
    carls = _write(entry, waited, "carl's notes", "carl")
    writes.append(replace(carls, head={**carls.head, "tags": [drive]}))
    assert await cw.submit(entry, writes) == [None] * 4
    # Carl's erasure before the split leaves a wait on the source under the drive hold.
    await _place(org, 1, Target("source", "drive"))
    assert await content_erasure.erase_user(org, "carl", ["carl"], saga=str(uuid.uuid4())) == 0
    assert await _waits(source, entry) == {(1, doc_address(waited)): 0}

    async def pending(_run: Any, _backup: str) -> str:
        return "a complete backup of the target shard that started after the flip"

    monkeypatch.setattr(content_move, "_backed_up", pending)
    assert (await content_move.move(org, "docs", target, buckets=(1, 1))).step == "flipped"
    split = await _now(org, "docs")
    assert split.shard_of(doc_address(waited)) == target

    async def change(uri: str, **head: Any) -> None:
        current = await _current(target, split, uri)
        over = cb.Read(current.content_version, current.head_version)
        meta = Entry(uri, Op.METADATA, over=over, content_version=over.content_version, head=head)
        assert await cw.submit(split, [meta]) == [None]

    # On the target alone: ann's head on one of bob's versions, a legal tag on another and
    # on carl's, which a legal hold then names, and the drive hold let go.
    await change(retaken, user_id="ann")
    await change(retagged, tags=[legal])
    await change(waited, tags=[drive, legal])
    await _place(org, 2, Target("source", "legal"))
    await _release(org, 1)

    assert await content_erasure.erase_user(org, "bob", ["bob"], saga=str(uuid.uuid4())) == 1
    states = {u: await _newest_state(target, split, u) for u in (retaken, retagged, ended)}
    assert states == {retaken: "live", retagged: "live", ended: "erased"}
    # The writer puts the erasure's head on the source copy too.
    assert await _newest_state(source, split, ended) == "erased"
    assert await _waits(target, split) == {
        (1, doc_address(waited)): 0,
        (2, doc_address(retagged)): 0,
    }
    # The source copy's wait of carl's document, whose tags there no active hold names, runs
    # on the target alone, where the legal hold names it.
    assert await _finish() == 0
    assert await _newest_state(target, split, waited) == "live"
    assert await _waits(source, split) == {(1, doc_address(waited)): 0}


async def test_a_user_erasure_that_read_the_directory_before_a_splits_flip_runs_again(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user step that read the namespace's row before a split's flip and pages after it
    reads the moved documents' heads and tags on the source copy, as they were at the flip.
    Its page reads the row again before it writes, fails, and runs again on the row as it
    is now: a version another writer changed on the target stays, and so does one a hold
    names by a tag it took there."""
    org = unique_org("cm-split-reread")
    source, target = shards.pooled
    await directory_cases.place(org, "docs", source)
    await cw.change_buckets(org, "docs", 2)
    entry = await _now(org, "docs")
    retaken, retagged, ended = _in_bucket(1, 2, "moved", 3)
    writes = [_write(entry, u, f"bob's {u}", "bob") for u in (retaken, retagged, ended)]
    assert await cw.submit(entry, writes) == [None] * 3

    async def pending(_run: Any, _backup: str) -> str:
        return "a complete backup of the target shard that started after the flip"

    monkeypatch.setattr(content_move, "_backed_up", pending)
    assert (await content_move.move(org, "docs", target, buckets=(1, 1))).step == "flipped"
    split = await _now(org, "docs")
    legal = source_tag("legal")
    for uri, head in ((retaken, {"user_id": "ann"}), (retagged, {"tags": [legal]})):
        current = await _current(target, split, uri)
        over = cb.Read(current.content_version, current.head_version)
        meta = Entry(uri, Op.METADATA, over=over, content_version=over.content_version, head=head)
        assert await cw.submit(split, [meta]) == [None]
    await _place(org, 1, Target("source", "legal"))

    # The step's read of the org's rows is the one before the flip.
    read = content_directory.org_entries
    before = [entry]

    async def org_entries(org: str, namespaces: Any = None) -> list[content_directory.Entry]:
        if namespaces is None and before:
            return [before.pop()]
        return await read(org, namespaces)

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    with pytest.raises(BackendUnavailableError) as e:
        await content_erasure.erase_user(org, "bob", ["bob"], saga=str(uuid.uuid4()))
    assert e.value.extra["reason"] == "namespace_moved"
    for uri in (retaken, retagged, ended):
        assert await _newest_state(target, split, uri) == "live"
    assert await _waits(target, split) == {}

    assert await content_erasure.erase_user(org, "bob", ["bob"], saga=str(uuid.uuid4())) == 1
    states = {u: await _newest_state(target, split, u) for u in (retaken, retagged, ended)}
    assert states == {retaken: "live", retagged: "live", ended: "erased"}
    assert await _waits(target, split) == {(1, doc_address(retagged)): 0}
