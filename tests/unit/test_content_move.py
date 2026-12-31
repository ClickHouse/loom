"""A content namespace's move (server/knowledge/app/content_move.py,
server/knowledge/store/content_moves.py) without stores: the tables it copies by range and
those it does not, its statements and where they read the source, a range copied again while
its check finds rows missing, the ranges' spans and the postings' key ranges, the flip's
order and its failures, the drop's claim, a move an erasure aborted or whose target a
restore replaced, the source copies the masking pass works on, an erasure's heads on a moved
copy, and the command's refusals.
tests/integration/test_content_move_pg.py moves namespaces on Postgres and ClickHouse."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import content as content_cli
from server.core import ch, content_directory, content_placement, pg
from server.core.content_directory import Entry, ShardRange, ShardRefused
from server.core.errors import BackendUnavailableError
from server.erasure.app import content_masking
from server.erasure.store import content_passes
from server.knowledge.app import content_move, content_move_abort, content_writer
from server.knowledge.store import content_moves as moves
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 1, 1, tzinfo=UTC)
ENTRY = Entry(
    org="acme",
    namespace="docs",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 1, 1),),
    state="moving",
    generation=3,
    writer_buckets=2,
    target=(ShardRange(0, 1, 2),),
)
HEADS = moves.Table("heads", ("org_id", "ns_id", "doc_key", "head_version", "ins_time"))


def _schema_tables() -> dict[str, str]:
    """Each content shard table's column block, by name."""
    text = (ROOT / "schemas/content_schema.sql").read_text()
    return dict(re.findall(r"CREATE TABLE (\w+)\s*\((.*?)\)\s*ENGINE", text, re.S))


def test_every_namespace_table_is_copied_by_range_or_named_as_copied_otherwise() -> None:
    """A table a namespace drop deletes from is copied by its `ins_time` ranges, or named
    in `_NOT_RANGED` with how its rows reach the target: a new table cannot be left
    behind on the source."""
    tables = _schema_tables()
    for name in content_passes.DROPPED:
        if name in content_move._NOT_RANGED:
            continue
        assert "`ins_time`" in tables[name], f"{name} has no ins_time to range on"
    assert content_move._NOT_RANGED <= {*content_passes.DROPPED, "placement", "pass_sets"}


def test_a_copy_reads_the_source_database_on_one_service_and_remote_across_two() -> None:
    same = moves.Source("shard_a")
    assert same.table("heads") == "`shard_a`.`heads`" and same.params() == {}
    far = moves.Source("shard_a", "ch.example:9440", "loom", "secret", secure=True)
    found = far.table("heads")
    # The credentials ride as parameters: no statement's text holds them.
    assert found.startswith("remoteSecure({move_endpoint:String}, {move_database:String}, ")
    assert "'heads'" in found and "secret" not in found
    assert far.params()["move_password"] == "secret"
    assert moves.Source("shard_a", "ch.example:9000").table("x").startswith("remote(")


def test_a_ranges_copy_inserts_the_rows_the_target_lacks_in_the_same_range() -> None:
    sql = moves.copy_sql(HEADS, moves.Source("src"))
    assert sql.startswith("/* content:move_copy */ INSERT INTO `heads`")
    row = "cityHash64(tuple(`org_id`, `ns_id`, `doc_key`, `head_version`, `ins_time`))"
    assert f"{row} GLOBAL NOT IN (SELECT {row} FROM `heads` WHERE" in sql
    # Both sides read the range alone.
    assert sql.count("ins_time >= {lo:DateTime64(3)} AND ins_time < {hi:DateTime64(3)}") == 2
    assert "ORDER BY" not in sql
    vectors = moves.copy_sql(moves.Table("vectors", ("content_version",)), moves.Source("s"))
    assert vectors.endswith("ORDER BY content_version")


def test_a_ranges_check_counts_the_source_rows_the_target_lacks() -> None:
    sql = moves.check_sql(HEADS, moves.Source("src"))
    assert sql.startswith("/* content:move_check */ SELECT countIf(NOT held) AS missing FROM")
    assert "SELECT DISTINCT cityHash64(tuple(" in sql and "FROM `src`.`heads`" in sql


def test_the_postings_are_copied_by_a_range_of_their_key() -> None:
    """A range is cut at a (term, level, doc_key8), spelt out column by column so the
    primary index reads it, and both sides read the range alone."""
    postings = moves.Table("postings", ("term", "chunk"))
    after = (
        "(term > {lo_term:UInt64} OR term = {lo_term:UInt64} AND (level > {lo_level:UInt16} "
        "OR level = {lo_level:UInt16} AND doc_key8 > {lo_doc:UInt64}))"
    )
    upto = (
        "(term < {hi_term:UInt64} OR term = {hi_term:UInt64} AND (level < {hi_level:UInt16} "
        "OR level = {hi_level:UInt16} AND doc_key8 <= {hi_doc:UInt64}))"
    )
    sql = moves.postings_sql(postings, moves.Source("s"), after=True, upto=True)
    assert sql.startswith("/* content:move_copy */ INSERT INTO `postings`")
    assert "GLOBAL NOT IN (SELECT cityHash64(tuple(`term`, `chunk`)) FROM `postings`" in sql
    assert sql.count(f"AND {after} AND {upto}") == 2 and "ins_time" not in sql
    first = moves.postings_sql(postings, moves.Source("s"), after=False, upto=True)
    assert "lo_" not in first and first.count(upto) == 2
    last = moves.postings_sql(postings, moves.Source("s"), after=True, upto=False)
    assert "hi_" not in last and last.count(after) == 2


def test_a_postings_range_ends_at_the_key_its_rows_reach_in_key_order() -> None:
    sql = moves.bound_sql(after=True, rows=5)
    assert sql.startswith("/* content:move_postings_bound */ SELECT term, level, doc_key8")
    assert "AND (term > {lo_term:UInt64}" in sql
    assert sql.endswith("ORDER BY term, level, doc_key8 LIMIT 1 OFFSET 4")
    assert "{lo_" not in moves.bound_sql(after=False, rows=5)


def test_a_spans_read_names_each_span_of_insert_time_that_holds_a_row() -> None:
    sql = moves.spans_sql("heads", since=True, until=False)
    assert "SELECT DISTINCT intDiv(toUnixTimestamp64Milli(ins_time), {span_ms:Int64})" in sql
    assert "ins_time >= {lo:DateTime64(3)}" in sql and "{hi:" not in sql
    assert "{lo:" not in moves.spans_sql("heads", since=False, until=True)


def test_the_whole_copies() -> None:
    term_df = moves.term_df_sql(moves.Source("s"))
    assert "GROUP BY org_id, ns_id, term, level" in term_df
    assert "HAVING chunks != 0 OR postings != 0" in term_df
    metering = moves.whole_sql("metering", ["hour"], moves.Source("s"), " AND hour < {b:DateTime}")
    assert metering.endswith("AND hour < {b:DateTime}")


def _run(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[str]]:
    calls: list[str] = []
    move = moves.Move("acme", uuid.uuid4(), "docs", 11, ENTRY.shards, 2, "started")
    report = content_move.Report("acme", "docs", str(move.move_id), 1, 2, "started")
    run = content_move._Run(move, ENTRY, "src", "dst", moves.Source("db"), [HEADS], report)  # type: ignore[arg-type]

    async def sending(_move: moves.Move, until: datetime) -> None:
        calls.append("announce")

    async def sent(_move: moves.Move) -> None:
        calls.append("answered")

    monkeypatch.setattr(moves, "sending", sending)
    monkeypatch.setattr(moves, "sent", sent)
    return run, calls


async def test_a_range_is_copied_again_while_its_check_finds_rows_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, calls = _run(monkeypatch)
    missing = [2, 1, 0]

    async def copy(*_a: Any) -> int:
        calls.append("copy")
        return 5

    async def check(*_a: Any) -> int:
        calls.append("check")
        return missing.pop(0)

    monkeypatch.setattr(moves, "copy", copy)
    monkeypatch.setattr(moves, "check", check)
    await content_move._range(run, HEADS, T0, T0 + timedelta(hours=1))
    # Each write announced on the move's row first, its answer recorded after.
    assert calls == ["announce", "copy", "answered", "check"] * 3
    assert (run.report.ranges, run.report.copied_again, run.report.rows) == (1, 2, 15)


async def test_a_range_still_missing_rows_after_its_attempts_stops_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _run(monkeypatch)
    monkeypatch.setattr(settings, "content_move_check_attempts", 2)

    async def copy(*_a: Any) -> int:
        return 0

    async def check(*_a: Any) -> int:
        return 1

    monkeypatch.setattr(moves, "copy", copy)
    monkeypatch.setattr(moves, "check", check)
    with pytest.raises(RuntimeError, match="still differ on shard 2"):
        await content_move._range(run, HEADS, T0, T0 + timedelta(hours=1))
    assert run.report.copied_again == 2


async def test_the_ranges_cover_the_spans_that_hold_rows_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A range a span that holds rows, cut at the step's bounds: none for the empty spans
    between, such as the years between a parked queue row at the epoch and the rest."""
    run, _ = _run(monkeypatch)
    queue = moves.Table("embed_queue", ("ins_time",))
    run.tables = [HEADS, queue]
    monkeypatch.setattr(settings, "content_move_range_seconds", 3600)
    asked: list[tuple[str, datetime | None, datetime | None]] = []
    ranges: list[tuple[str, datetime | int, datetime | int]] = []
    epoch = datetime.fromtimestamp(0, UTC)

    async def spans(
        _c: Any, table: str, org_id: int, ns_id: int, span_s: int, lo: Any, hi: Any
    ) -> list[datetime]:
        assert (org_id, ns_id, span_s) == (7, 11, 3600)
        asked.append((table, lo, hi))
        found = [epoch, T0, T0 + timedelta(hours=2)]
        return [t for t in found if lo is None or t + timedelta(hours=1) > lo]

    async def one(_run: Any, table: moves.Table, lo: Any, hi: Any) -> None:
        ranges.append((table.name, lo, hi))

    monkeypatch.setattr(moves, "spans", spans)
    monkeypatch.setattr(content_move, "_range", one)
    await content_move._ranges(run, None, T0 + timedelta(minutes=150))
    hi = T0 + timedelta(minutes=150)
    assert asked == [("heads", None, hi), ("embed_queue", None, hi)]
    assert ranges[:3] == [
        ("heads", epoch, epoch + timedelta(hours=1)),
        ("heads", T0, T0 + timedelta(hours=1)),
        ("heads", T0 + timedelta(hours=2), hi),
    ]

    # Under the leases each table is read to its last row, and the queue, whose time the
    # writer process stamps, whole.
    asked.clear()
    ranges.clear()
    lo = T0 + timedelta(minutes=30)
    await content_move._ranges(run, lo, None)
    assert asked == [("heads", lo, None), ("embed_queue", None, None)]
    assert ranges[:2] == [
        ("heads", lo, T0 + timedelta(hours=1)),
        ("heads", T0 + timedelta(hours=2), T0 + timedelta(hours=3)),
    ]
    assert ranges[2:] == [
        ("embed_queue", epoch, epoch + timedelta(hours=1)),
        ("embed_queue", T0, T0 + timedelta(hours=1)),
        ("embed_queue", T0 + timedelta(hours=2), T0 + timedelta(hours=3)),
    ]


@pytest.mark.parametrize("ends", [0, 1, 3])
async def test_the_postings_go_in_key_ranges_that_cover_every_row_unchecked(
    monkeypatch: pytest.MonkeyPatch, ends: int
) -> None:
    """Each range starts past the key the last one ended at, the corpus term's several of
    them included, and the last runs to the last row. No range is checked: the source takes
    writes meanwhile, which the batch logs' replay carries."""
    run, calls = _run(monkeypatch)
    monkeypatch.setattr(settings, "content_move_postings_rows", 10)
    keys = [moves.PostingKey(0, 0, 5), moves.PostingKey(0, 0, 9), moves.PostingKey(7, 2, 1)]
    found = [*keys[:ends], None]
    asked: list[moves.PostingKey | None] = []
    ranges: list[tuple[moves.PostingKey | None, moves.PostingKey | None]] = []

    async def tables(_t: Any, _s: Any, names: Any) -> list[moves.Table]:
        return [moves.Table(n, ("term",)) for n in names]

    async def bound(
        c: Any, org_id: int, ns_id: int, after: moves.PostingKey | None, rows: int
    ) -> moves.PostingKey | None:
        assert (c, org_id, ns_id, rows) == ("src", 7, 11, 10)
        asked.append(after)
        return found.pop(0)

    async def copy(
        c: Any, table: moves.Table, _s: Any, org_id: int, ns_id: int, after: Any, upto: Any
    ) -> int:
        assert (c, table.name, org_id, ns_id) == ("dst", "postings", 7, 11)
        calls.append("copy")
        ranges.append((after, upto))
        return 10

    async def check(*_a: Any) -> int:
        raise AssertionError("a postings range is not checked")

    monkeypatch.setattr(moves, "tables", tables)
    monkeypatch.setattr(moves, "postings_bound", bound)
    monkeypatch.setattr(moves, "copy_postings", copy)
    monkeypatch.setattr(moves, "check", check)
    await content_move._postings(run)
    ends_at = [None, *keys[:ends]]
    assert asked == ends_at
    assert ranges == list(zip(ends_at, [*keys[:ends], None], strict=True))
    assert calls == ["announce", "copy", "answered"] * (ends + 1)
    assert (run.report.ranges, run.report.rows) == (ends + 1, 10 * (ends + 1))


async def test_a_move_whose_row_ended_sends_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = _run(monkeypatch)

    async def ended(_move: moves.Move, _until: datetime) -> None:
        raise moves.MoveEnded("ended")

    sent: list[str] = []

    async def statement() -> int:
        sent.append("sent")
        return 1

    monkeypatch.setattr(moves, "sending", ended)
    with pytest.raises(content_directory.ShardRefused):
        await content_move._write(run, statement)
    assert sent == []


async def test_the_first_copy_waits_for_a_training_on_the_source_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _run(monkeypatch)
    marks = ["training", "training", None]
    waits: list[float] = []

    async def live_training(c: Any, entry: Entry, shard: int) -> str | None:
        assert (c, entry, shard) == ("src", ENTRY, 1)
        return marks.pop(0)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(content_move.vector_training, "live_training", live_training)
    monkeypatch.setattr(content_move.asyncio, "sleep", sleep)
    await content_move._no_training(run)
    assert waits == [content_move.POLL_S] * 2 and marks == []


async def test_the_masking_pass_works_on_a_moves_source_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `draining` source copy is masked as the namespace's entry on the source shard, and
    a `dropping` one whose namespace serves elsewhere is dropped as moved away, or whole
    with its cell's rows on a pooled shard once its org is being deleted."""
    on_target = Entry(**{**ENTRY.__dict__, "state": "active", "shards": ENTRY.target, "target": ()})
    erased = Entry(**{**on_target.__dict__, "namespace": "old", "ns_id": 12})
    rows = [
        content_placement.Placed(7, 11, 4, "draining", 0, "acme", "docs"),
        content_placement.Placed(7, 12, 4, "dropping", 0, "acme", "old"),
        content_placement.Placed(7, 13, 2, "dropping", 0, "acme", "gone"),
    ]

    async def every(_c: Any) -> list[content_placement.Placed]:
        return rows

    async def org_entries(_org: str, _names: Any = None) -> list[Entry]:
        return [on_target, erased]

    async def retired_orgs(orgs: list[str]) -> list[str]:
        return orgs

    monkeypatch.setattr(content_placement, "every", every)
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_masking.org_deletions, "retired_orgs", retired_orgs)
    found = await content_masking.placements("c", 1)  # type: ignore[arg-type]
    assert [(e.ns_id, e.shard_ids()) for e in found.active] == [(11, (1,))]
    assert [p.ns_id for p in found.moved] == [12]
    assert [p.ns_id for p in found.dropped] == [13]
    found = await content_masking.placements("c", 1, pooled=True)  # type: ignore[arg-type]
    assert [p.ns_id for p in found.dropped] == [12, 13] and found.moved == []
    # On the target the namespace is served, and the source's rows there are none.
    rows[:] = [content_placement.Placed(7, 11, 4, "active", 0, "acme", "docs")]
    found = await content_masking.placements("c", 2)  # type: ignore[arg-type]
    assert [(e.ns_id, e.shard_ids()) for e in found.active] == [(11, (2,))]


@pytest.mark.parametrize("state", ["dropping", "dropped", "active"])
async def test_an_erasures_rows_go_on_the_moved_copy_and_a_refusal_fails_unless_it_drops(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A hold's kept keys and an erasure's heads go on the source copy under the erasure
    guard; a refusal there is left once its drop began, and any other fails the batch
    before its rows land on the namespace's shard, so the step runs again on both. A batch
    with neither reads no move."""
    flipped = Entry(**{**ENTRY.__dict__, "state": "active", "shards": ENTRY.target, "target": ()})
    bucket = content_writer.Bucket(flipped, 0, None)  # type: ignore[arg-type]
    sent: list[tuple[str, str, bool]] = []
    reads: list[int] = []

    async def draining(_org: str, _ns: str, ns_id: int) -> list[int]:
        reads.append(ns_id)
        return [1]

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def insert_guarded(
        _b: Any, c: str, table: str, rows: Any, *, erasure: bool = False
    ) -> bool:
        sent.append((c, table, erasure))
        return bool(rows)  # the copy's guard refuses every row

    async def rows(c: str, org_id: int, ns_ids: Any) -> dict[int, content_placement.Placed]:
        assert (c, org_id, list(ns_ids)) == ("shard1", 7, [11])
        return {11: content_placement.Placed(7, 11, 5, state, 0, "acme", "docs")}

    monkeypatch.setattr(moves, "draining", draining)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_writer, "_insert_guarded", insert_guarded)
    monkeypatch.setattr(content_placement, "rows", rows)
    await content_writer._send_to_source_copies(bucket, [], [])
    assert reads == [] and sent == []
    for held, heads, tables in (
        ([{"hold_no": 1}], [], ["held_keys"]),
        ([], [{"state": "erased"}], ["held_keys", "heads"]),
    ):
        sent.clear()
        if state == "active":
            with pytest.raises(BackendUnavailableError, match="shard 1 refused"):
                await content_writer._send_to_source_copies(bucket, held, heads)
        else:
            await content_writer._send_to_source_copies(bucket, held, heads)
        assert sent == [("shard1", t, True) for t in tables]


def _flip_run(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> Any:
    """A run at its flip, each step but the placement rows and the directory's flip a
    no-op."""
    run, _ = _run(monkeypatch)
    run.move = replace(run.move, step="caught_up", t1=T0)
    run.tables = []

    @contextlib.asynccontextmanager
    async def leases(*_a: Any, **_kw: Any) -> AsyncIterator[None]:
        calls.append("leases")
        try:
            yield
        finally:
            calls.append("handed back")

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    async def generation(_run: Any) -> int:
        return 4

    async def insert(c: str, placed: Any) -> None:
        calls.extend(f"{c}:{p.state}:{p.generation}" for p in placed)

    async def rows(c: str, _org_id: int, _ns_ids: Any) -> dict[int, Any]:
        return {11: content_placement.Placed(7, 11, 3, "active", 0, "acme", "docs")}

    async def now(_c: Any) -> datetime:
        return T0

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[Any]:
        yield content_directory.Writing("conn")

    async def flip_move(_w: Any, entry: Entry, generation: int) -> Entry:
        calls.append(f"flip:{generation}")
        return replace(entry, state="active", shards=entry.target, target=(), generation=generation)

    async def finish(move: moves.Move, step: str, **_kw: Any) -> moves.Move:
        calls.append(step)
        return replace(move, step=step)

    async def sleep(seconds: float) -> None:
        calls.append(f"sleep:{seconds}")

    async def check_move_target(entry: Entry) -> None:
        calls.append(f"target {entry.target[0].shard} checked")

    monkeypatch.setattr(content_writer, "operation_leases", leases)
    monkeypatch.setattr(content_directory, "check_move_target", check_move_target)
    for name in ("check_open", "sending", "sent"):
        monkeypatch.setattr(moves, name, nothing)
    monkeypatch.setattr(moves, "now", now)
    monkeypatch.setattr(moves, "finish", finish)
    monkeypatch.setattr(content_move, "_postings_since", nothing)
    monkeypatch.setattr(content_move, "_whole", nothing)
    monkeypatch.setattr(content_move, "_next_generation", generation)
    for name in ("settle_queue", "count_unembedded", "spaces_whole"):
        monkeypatch.setattr(content_move.content_restore, name, nothing)
    monkeypatch.setattr(content_masking, "start_over", nothing)
    monkeypatch.setattr(content_move.content_term_stats, "refresh_namespace", nothing)
    monkeypatch.setattr(content_placement, "insert", insert)
    monkeypatch.setattr(content_placement, "rows", rows)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "flip_move", flip_move)
    monkeypatch.setattr(content_move.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 10)
    return run


async def test_the_flip_writes_the_targets_row_before_the_directory_and_the_sources_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    run = _flip_run(monkeypatch, calls)
    await content_move._flip(run)
    assert calls == [
        "target 2 checked",
        "leases",
        "dst:active:4",
        "flip:4",
        "flipped",
        "src:draining:4",
        "handed back",
    ]


async def test_a_flip_cut_short_keeps_the_source_serving_or_the_leases_until_caches_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flip its transaction refused left the source's row untouched, so reads and writes
    go on there and the leases go back at once; one that may have committed, or failed
    after its commit, gives the leases back only once the readers' cached rows turned."""
    calls: list[str] = []
    run = _flip_run(monkeypatch, calls)

    async def refused(*_a: Any) -> Entry:
        calls.append("flip refused")
        raise ShardRefused("the namespace's move was aborted or its row changed")

    monkeypatch.setattr(content_directory, "flip_move", refused)
    with pytest.raises(ShardRefused):
        await content_move._flip(run)
    assert calls == ["target 2 checked", "leases", "dst:active:4", "flip refused", "handed back"]

    calls.clear()
    run = _flip_run(monkeypatch, calls)

    async def unanswered(*_a: Any) -> Entry:
        calls.append("flip unanswered")
        raise pg.PostgresUnavailableError("the commit's answer was lost")

    monkeypatch.setattr(content_directory, "flip_move", unanswered)
    with pytest.raises(pg.PostgresUnavailableError):
        await content_move._flip(run)
    assert calls[-3:] == ["flip unanswered", "sleep:10", "handed back"]
    assert not [c for c in calls if c.startswith("src:")]

    calls.clear()
    run = _flip_run(monkeypatch, calls)

    async def lost(c: str, placed: Any) -> None:
        if c == "src":
            raise ConnectionError("the source shard went away")

    monkeypatch.setattr(content_placement, "insert", lost)
    with pytest.raises(ConnectionError):
        await content_move._flip(run)
    assert calls == ["target 2 checked", "leases", "flip:4", "flipped", "sleep:10", "handed back"]

    # A refusal after the commit waits too: only the flip's own transaction rolled back.
    calls.clear()
    run = _flip_run(monkeypatch, calls)

    async def drain_refused(_run: Any) -> None:
        raise ShardRefused("the source shard refused the row")

    monkeypatch.setattr(content_move, "_drain", drain_refused)
    with pytest.raises(ShardRefused):
        await content_move._flip(run)
    assert calls[-4:] == ["flip:4", "flipped", "sleep:10", "handed back"]


async def test_a_target_that_may_not_take_the_flip_stops_no_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flip's check of the target comes before the leases: a restore of the target
    refuses the run without stopping the namespace's writes."""
    calls: list[str] = []
    run = _flip_run(monkeypatch, calls)

    async def restoring(_entry: Entry) -> None:
        raise ShardRefused("a restore of the move's target shard runs: run the move after it")

    monkeypatch.setattr(content_directory, "check_move_target", restoring)
    with pytest.raises(ShardRefused, match="a restore of the move's target shard runs"):
        await content_move._flip(run)
    assert calls == []


async def test_a_run_after_the_flip_writes_the_sources_draining_row_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    run = _flip_run(monkeypatch, calls)
    run.entry = replace(ENTRY, state="active", shards=ENTRY.target, target=(), generation=4)
    run.move = replace(run.move, step="flipped", flipped_at=T0)

    async def waits(_run: Any, _backup: str) -> str:
        calls.append("backup?")
        return "a backup"

    monkeypatch.setattr(content_move, "_backed_up", waits)
    await content_move._drop_source(run, "")
    assert calls == ["src:draining:4", "backup?"]
    assert run.report.waiting == "a backup"


CLAIMED = ["backup?", "locked", "restore?", "claimed", "sleep:12", "src:dropping:5"]


@pytest.mark.parametrize(
    ("served", "step", "locked", "restore", "expected"),
    [
        ("restoring", "flipped", "", False, []),
        ("source", "flipped", "", False, []),
        ("target", "flipped", "restoring", False, ["backup?", "locked"]),
        ("target", "flipped", "source", False, ["backup?", "locked"]),
        ("target", "flipped", "target", True, ["backup?", "locked", "restore?"]),
        ("target", "flipped", "target", False, CLAIMED),
        ("target", "dropping", "", False, ["sleep:12", "src:dropping:5"]),
        ("dropping", "flipped", "", False, []),
        ("target", "flipped", "dropping", False, ["backup?", "locked"]),
    ],
    ids=[
        "set_back_runs",
        "set_back",
        "fenced_since",
        "set_back_since",
        "restore_runs",
        "claimed",
        "resumed",
        "being_dropped",
        "dropped_since",
    ],
)
async def test_the_source_copy_drops_only_after_the_runs_claim(
    monkeypatch: pytest.MonkeyPatch,
    served: str,
    step: str,
    locked: str,
    restore: bool,
    expected: list[str],
) -> None:
    """The run claims the drop under the namespace's directory row lock while the row serves
    from the target and no restore of the target runs. A run that finds the namespace set
    back, being set back or being dropped, before the lock or under it, or a restore of the
    target unfinished, writes nothing on the source copy, and says which it waits for; a
    claimed run goes on without waiting for the backup again."""
    calls: list[str] = []
    run = _flip_run(monkeypatch, calls)
    on_target = replace(ENTRY, state="active", shards=ENTRY.target, target=(), generation=4)
    rows = {
        "target": on_target,
        "restoring": replace(on_target, state="restoring"),
        "source": replace(on_target, shards=ENTRY.shards, generation=6),
        "dropping": replace(on_target, state="dropping"),
    }
    run.entry = rows[served]
    run.move = replace(run.move, step=step, flipped_at=T0)

    async def placed(_c: str, _org_id: int, _ns_ids: Any) -> dict[int, Any]:
        return {11: content_placement.Placed(7, 11, 4, "draining", 0, "acme", "docs")}

    async def backed_up(_run: Any, _backup: str) -> str:
        calls.append("backup?")
        return ""

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        yield "conn"

    async def lock_entry(_conn: Any, _org: str, _namespace: str) -> Entry:
        calls.append("locked")
        return rows[locked]

    async def restore_runs_on(_conn: Any, shard_id: int, org: str) -> bool:
        assert (shard_id, org) == (run.move.target, "acme")
        calls.append("restore?")
        return restore

    async def claim_drop(_conn: Any, move: moves.Move) -> moves.Move:
        calls.append("claimed")
        return replace(move, step="dropping")

    monkeypatch.setattr(content_placement, "rows", placed)
    monkeypatch.setattr(content_move, "_backed_up", backed_up)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(content_directory, "lock_entry", lock_entry)
    monkeypatch.setattr(content_directory, "restore_runs_on", restore_runs_on)
    monkeypatch.setattr(moves, "claim_drop", claim_drop)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 2)

    await content_move._drop_source(run, "")

    assert calls == expected
    if expected[-1:] == ["src:dropping:5"]:
        waiting = "the source shard's masking pass, which drops the source copy"
    elif "dropping" in (served, locked):
        waiting = content_move.DROPPING
    else:
        waiting = content_move.SET_BACK
    assert run.report.waiting == waiting


async def test_a_move_an_erasure_aborted_has_its_target_copy_dropped_before_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    aborted = moves.Move("acme", uuid.uuid4(), "docs", 11, ENTRY.shards, 2, moves.ABORTED)
    active = replace(ENTRY, state="active", target=())

    async def open_move(_org: str, _ns: str) -> moves.Move:
        return aborted

    async def entry(_org: str, _ns: str) -> Entry:
        return active

    async def drop_aborted(e: Entry, move: moves.Move) -> None:
        assert (e, move) == (active, aborted)
        calls.append("drop_aborted")

    async def start(_org: str, _ns: str, to: int) -> moves.Move:
        calls.append(f"start:{to}")
        raise ShardRefused("stop here")

    monkeypatch.setattr(moves, "open_move", open_move)
    monkeypatch.setattr(content_move, "_entry", entry)
    monkeypatch.setattr(content_move_abort, "drop_aborted", drop_aborted)
    monkeypatch.setattr(content_move, "_start", start)
    with pytest.raises(ShardRefused, match="stop here"):
        await content_move.move("acme", "docs", 3)
    assert calls == ["drop_aborted", "start:3"]


@pytest.mark.parametrize(
    ("step", "state", "ended"),
    [
        ("copied", content_directory.REPLACED, True),
        ("caught_up", content_directory.REPLACED, True),
        ("copied", "active", False),
        # After the flip the namespace serves from the target: a restore set it back first.
        ("flipped", content_directory.REPLACED, False),
    ],
)
async def test_an_unflipped_move_whose_target_a_restore_replaced_is_aborted_for_a_new_one(
    monkeypatch: pytest.MonkeyPatch, step: str, state: str, ended: bool
) -> None:
    calls: list[str] = []
    found = moves.Move("acme", uuid.uuid4(), "docs", 11, ENTRY.shards, 2, step)

    async def open_move(_org: str, _ns: str) -> moves.Move:
        return found

    async def entry(_org: str, _ns: str) -> Entry:
        return ENTRY

    async def read_shard(shard_id: int) -> content_directory.Shard:
        assert shard_id == 2
        return content_directory.Shard(2, "pooled", "", "w", "db", state, 1 << 40)

    async def abort(e: Entry) -> None:
        assert e == ENTRY
        calls.append("abort")

    async def drop_aborted(e: Entry, move: moves.Move) -> None:
        assert move == found
        calls.append("drop_aborted")

    async def start(_org: str, _ns: str, to: int) -> moves.Move:
        calls.append(f"start:{to}")
        raise ShardRefused("stop here")

    async def opened(move: moves.Move) -> Any:
        calls.append(f"go on:{move.step}")
        raise ShardRefused("stop here")

    async def target(_entry: Entry, to: int) -> None:
        return None

    monkeypatch.setattr(moves, "open_move", open_move)
    monkeypatch.setattr(content_move, "_entry", entry)
    monkeypatch.setattr(content_directory, "read_shard", read_shard)
    monkeypatch.setattr(content_move_abort, "abort", abort)
    monkeypatch.setattr(content_move_abort, "drop_aborted", drop_aborted)
    monkeypatch.setattr(content_move, "_start", start)
    monkeypatch.setattr(content_move, "_open", opened)
    monkeypatch.setattr(content_move, "_check_target", target)
    with pytest.raises(ShardRefused, match="stop here"):
        await content_move.move("acme", "docs", 3 if ended else 0)
    assert calls == (["abort", "drop_aborted", "start:3"] if ended else [f"go on:{step}"])
    # A dry run plans the new move where a run would start one.
    planned = await content_move.plan("acme", "docs", 3 if ended else 0)
    assert planned["goes_on_after"] == ("" if ended else step)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    content_cli._add_content_parser(parser.add_subparsers(dest="cmd"))
    return parser


@pytest.mark.parametrize("given", [["--namespace", "docs"], ["--namespace", "acme/"]])
def test_the_command_refuses_a_namespace_without_its_org(
    given: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    args = _parser().parse_args(["content", "move", *given])
    assert args.func(args) == 2
    assert "--namespace names <org>/<namespace>" in capsys.readouterr().err


def test_the_command_refuses_without_content_shards(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    args = _parser().parse_args(["content", "move", "--namespace", "acme/docs"])
    assert args.func(args) == 2
    assert "content shards exist only under the Postgres authority" in capsys.readouterr().err


def test_the_commands_dry_run_prints_the_plan_and_a_refusal_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seen: dict[str, Any] = {}

    def connected(work: Callable[[Any], Awaitable[int]], **kw: Any) -> int:
        seen.update(kw)
        return asyncio.run(work(None))

    async def plan(org: str, namespace: str, to: int) -> dict[str, Any]:
        return {"org": org, "namespace": namespace, "target": to}

    async def move(*_a: Any, **_kw: Any) -> content_move.Report:
        raise content_move.ShardRefused("the shard is dedicated to another org")

    monkeypatch.setattr(content_cli, "run_connected", connected)
    monkeypatch.setattr(content_move, "plan", plan)
    monkeypatch.setattr(content_move, "move", move)
    args = _parser().parse_args(["content", "move", "--namespace", "acme/docs", "--to", "4"])
    assert args.func(args) == 0
    assert '"target": 4' in capsys.readouterr().out
    # A dry run reads only, and declares no org.
    assert seen["orgs"] == ()
    args = _parser().parse_args(["content", "move", "--namespace", "acme/docs", "--apply"])
    assert args.func(args) == 1
    assert "dedicated to another org" in capsys.readouterr().err
    assert seen["orgs"] == ("acme",)


def test_a_moves_statements_go_through_a_shard_client() -> None:
    """Every statement of the store's shard half takes a `ContentShardClient`, which sends
    the decision settings."""
    for name in (
        "columns",
        "tables",
        "now",
        "spans",
        "postings_bound",
        "copy",
        "copy_postings",
        "check",
        "copy_whole",
    ):
        annotations = getattr(moves, name).__annotations__
        assert any(
            v in ("ch.ContentShardClient", ch.ContentShardClient) for v in annotations.values()
        ), name
