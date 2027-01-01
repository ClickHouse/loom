"""A content namespace's move to another shard, `loom content move`
(docs/architecture/content-shards.md#moving-a-namespace): every row of the namespace's
writer buckets on one shard copied to the target while it keeps serving, then their reads
and writes pointed at the target, then the source copy dropped once a backup of the target
holds it. A move takes every bucket a shard holds of the namespace, or a split's range of
them (`--buckets`), which leaves the shard the rest
(docs/architecture/content-shards.md#a-namespace-larger-than-a-shard). Postgres mode only:
ClickHouse-only and Loom Lite have no content shards.

A run is resumable: its `loom.content_moves` row records each step it finished, and a run
started again goes on after the last one.

1. The namespace's directory row turns `moving`, its target checked
   (`content_placement.check_target_shard`), in the transaction that writes the move's row.
   Reads and writes go on at the source.
2. Once no training of the namespace runs on the source, each table that carries `ins_time`,
   but those `_NOT_RANGED` names, is copied up to the source's clock at the step's start
   (`t0`), `content_move_range_seconds` of insert time a statement, the spans that hold no
   row skipped, by an `INSERT … SELECT` on the target's writer service that inserts the
   source rows the target lacks. Each range is then checked: of the source's rows in it,
   none may be missing on the target, else it is copied again, up to
   `content_move_check_attempts` times. `postings` and `pair_postings`, which carry no
   `ins_time`, are copied the same way by ranges of `content_move_postings_rows` rows in
   their key's order, and not checked: the source takes writes meanwhile, and steps 3 and 5
   replay the rows of both logged after. A split copies the rows of its buckets' document
   keys alone, the tables no document key places whole, and no code row or centre: the
   target trains its own slice's centres from the vectors copied
   (`vector_training.train_uncoded`) and codes each one (`vector_training.cover`).
3. The same from `t0` less the send bound up to the clock again (`t1`), and the postings
   and pairs the writers logged since an hour before `t0` (a split's of its buckets'
   documents); a split codes what it copied, and codes again each version the logged heads
   moved to another group or made live.
4. The target checked as the flip checks it (`content_directory.check_move_target`), then
   every writer lease of the buckets moved handed to the run, or taken once it expired
   (`content_writer.operation_leases`); a write meanwhile answers `writer_starting`.
5. Under the leases: the ranges from `t1` less the send bound to each table's last row,
   `embed_queue` whole, since the writer process stamps its `ins_time`, and the postings
   and pairs logged since an hour before `t1`. In a split the kept buckets' writers go on,
   so the tables it copies whole are read up to the source's clock as the step starts, past
   every row the moved buckets' stopped writers wrote.
6. The rows no range copies: `term_df` as one summed row per (term, level), the closed
   metering hours, the access bitmaps whole; a split recounts `term_df` and the live
   documents from what it copied instead. Then the derived rows made whole as a restore
   leaves them: queue rows the drain has nothing to send for deleted and the counts of
   chunks without a vector moved to exact reads, the spaces' newest complete generation
   kept with every vector coded (`vector_training.cover`) and every bitmap rebuilt, the
   masking watermarks at the epoch, so the target's first pass masks every head copied,
   and the namespace's term statistics on the target written whole from its `term_df`.
7. The flip, under every lease of the namespace: the target's `placement` row `active` one
   generation above any row of the namespace its shards hold, then in one Postgres
   transaction the directory row `active` on its new entries at that generation and the move
   `flipped`, with a split's `drop_before`, the source's clock under every lease, then the
   source's row `draining` at it (`active` after a split) and every other shard's `active`.
   A split then takes the moved buckets out of the source's `term_df` and count of live
   documents, by the target's figures. The leases go back; each bucket's next holder starts
   an epoch above every one the target holds.
8. A reader that still has the old row finds its shards at a newer generation, or the
   source `draining`, and reads the directory again (`content_placement.served`). Every
   erasure step's batch writes its heads on both copies until the drop (`content_writer`),
   and so do a hold's kept keys and the hold rule (`content_holds`); the masking pass masks
   both. Every read of a namespace spread over shards keeps the documents each shard owns
   (`content_directory.owned_keys`), so a split's source copy serves none.
9. Once a complete backup of the target started after the flip, the run marks the move
   `dropping` in a transaction that holds the namespace's directory row lock, finds the row
   still serving the moved buckets from the target and finds no restore of the target
   unfinished; a restore's set-back reads the move's step under the same lock. Once the
   directory caches' staleness bound and the longest read have passed, the source's row
   turns `dropping`, and the masking pass drops the source copy, leaving its id-only
   `dropped` row with this cell's number. A split deletes its buckets' rows from the
   source itself, their org lists' sums taken out first and their originals inserted before
   `drop_before` with no kept head naming them, and marks the source's counts for the
   recount.

A namespace erasure, and an org deletion's key step, aborts an unflipped move under the
namespace's leases and drops what the target holds (`content_move_abort`), and a run that
finds a move aborted finishes that first; after the flip the erasure drops both copies and
ends the move `dropped` in the transaction that gives the namespace a fresh id
(`content_erasure`), so a run started after it starts a new move. A run, a set-back or a
whole restore of the target ends `dropped` such a move an older build's erasure left open,
as that build does (docs/architecture/rolling-upgrades.md, rule 1429). No move flips onto a
target that is not `active` or that a restore of the namespace's org, or of the whole shard,
runs on (`content_directory.flip_move`); a run aborts an unflipped move whose target a
restore replaced, and starts a new one. A restore of the target before the drop's claim sets
the moved buckets back on their source copy (`content_restore.set_back`), and the claim
waits while one runs; a restore after the claim refuses a backup older than the flip
(`content_moves.check_backup`), and a whole one points the move at the shard it restored
into (`content_moves.retarget`). A whole restore of the source ends the move
(`content_moves.end_from`), `source_lost` before the claim, and so does a set-back that
finds that restore unfinished; a restore of the org on the target whose backup is older than
the flip then keeps the namespace's rows there. A restore of one org on a split's source
waits for the claim (`content_moves.check_no_split`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Final

from server.clients import clickhouse_cloud
from server.core import (
    ch,
    content_backups,
    content_directory,
    content_placement,
    leases,
    pg,
    rmt_carry,
)
from server.core.ch_target import ch_secure
from server.core.content_directory import Entry, ShardRange, ShardRefused
from server.core.listed_names import quoted_name
from server.erasure.app import content_masking
from server.knowledge.app import content_backups as backup_pass
from server.knowledge.app import (
    content_move_abort,
    content_recount,
    content_restore,
    content_term_stats,
    content_writer,
    org_lists,
    vector_training,
)
from server.knowledge.domain import content_metering, vector_lists
from server.knowledge.domain.content_postings import POSTING_TABLES, TermCount
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_metering as metering_store
from server.knowledge.store import content_moves as moves
from server.knowledge.store import content_postings
from server.knowledge.store import content_restores as restore_store
from server.knowledge.store import vector_codes as code_store
from server.knowledge.store.content_moves import Buckets, Move, Source
from server.settings import settings

log = logging.getLogger(__name__)

POLL_S: Final = 5.0  # not a setting: the pace of a wait's reads, which changes no outcome
# Step 9 starts the target's backup under the backup pass's own lease.
LEASE_KINDS: Final = ("content-backup",)
# The tables no insert-time range copies: `postings`, `pair_postings` and `term_df` carry
# no `ins_time`, and the first two are copied by ranges of their key instead (`_postings`);
# the metering hours, and `access_principal_groups`, whose merges fold rows of several
# inserts into one, are copied whole under the leases; the passes' own rows start from
# nothing on the target; the move writes the `placement` rows itself; and the org lists
# list the namespace's code rows on the target again (`org_lists`).
_NOT_RANGED: Final = frozenset(
    {
        *POSTING_TABLES,
        "term_df",
        "term_changes",
        "metering",
        "access_principal_groups",
        "pass_marks",
        "pass_sets",
        "placement",
        "vector_codes_org",
    }
)
# The ranged tables whose `ins_time` the writer process stamps, not the server: a chunk's
# queue rows under each model share one time (`content_writer`).
_WRITER_CLOCK: Final = frozenset({"embed_queue"})
# A split's target trains its own slice and codes its vectors itself.
_SLICE: Final = frozenset({"vector_codes", "vector_centres"})


@dataclass
class Report:
    """What a run did, and what step 9 waits for, '' for nothing."""

    org: str
    namespace: str
    move_id: str
    source: int
    target: int
    step: str
    # The writer buckets the move takes.
    first: int = 0
    last: int = 0
    # Range copies sent, the rows they and the whole copies wrote, and the ranges a check
    # sent again.
    ranges: int = 0
    rows: int = 0
    copied_again: int = 0
    # The logged rows of both posting tables, words' and pairs', the run inserted.
    postings: int = 0
    waiting: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _Run:
    move: Move
    entry: Entry
    source: ch.ContentShardClient
    target: ch.ContentShardClient
    reach: Source
    tables: list[moves.Table]
    report: Report
    # A split's buckets, None for a move of every bucket the source holds.
    buckets: Buckets | None = None


async def plan(
    org: str, namespace: str, to: int = 0, buckets: tuple[int, int] | None = None
) -> dict[str, Any]:
    """What a run would do: the writer buckets it takes (every one for a namespace on one
    shard, else `buckets`), their source shard, the target (`to`, or the one a new
    namespace of the org would go to, of those that hold none of it) and the step an
    unfinished move goes on after. A dry run's answer: it writes nothing."""
    move = await moves.open_move(org, namespace)
    if move is not None and await _goes_on(move):
        _check_asked(move, to, buckets)
        moved = move.moved
        return {
            "org": org,
            "namespace": namespace,
            "source": [moved.shard],
            "buckets": [moved.first, moved.last],
            "target": move.target,
            "goes_on_after": move.step,
        }
    entry = await _entry(org, namespace)
    first, last = _asked(entry, buckets)
    target = to or await content_directory.pick_shard(org, other_than=entry.shard_ids())
    content_directory.moved_ranges(entry, first, last, target)
    await _check_target(entry, target)
    return {
        "org": org,
        "namespace": namespace,
        "source": [entry.shard_of_bucket(first)],
        "buckets": [first, last],
        "target": target,
        "goes_on_after": "",
    }


async def move(
    org: str,
    namespace: str,
    to: int = 0,
    *,
    buckets: tuple[int, int] | None = None,
    backup: str = "",
) -> Report:
    """Move `namespace` of `org`, every writer bucket of a namespace on one shard or the
    `buckets` range of one spread over several, to shard `to` (by default the one a new
    namespace of the org would go to, of those that hold none of it), or go on with its
    unfinished move. `backup` names the target's ClickHouse Cloud service backup step 9
    waits for, where the target's warehouse is backed up so. The run ends at the flip when
    the target has no complete backup since then, or before the source copy is dropped:
    `waiting` says which, and a run started again goes on."""
    ch.set_query_tag("content_move")
    found = await moves.open_move(org, namespace)
    if found is not None and not await _goes_on(found):
        if found.step != moves.ABORTED:
            await content_move_abort.abort(await _entry(org, namespace))
        await content_move_abort.drop_aborted(await _entry(org, namespace), found)
        found = None
    if found is None:
        found = await _start(org, namespace, to, buckets)
    _check_asked(found, to, buckets)
    run = await _open(found)
    if run.entry.ns_id != found.ns_id:
        # An erasure gave the name a fresh id after the flip, and drops both copies. It
        # ended the move too, and `finish` raises MoveEnded, unless an older build's
        # erasure left the move open (docs/architecture/rolling-upgrades.md, rule 1429).
        run.move = await moves.finish(found, "dropped")
    else:
        if not run.move.past("copied"):
            await _copy(run)
        if not run.move.past("caught_up"):
            await _catch_up(run)
        if not run.move.past("flipped"):
            await _flip(run)
        await _drop_source(run, backup)
    run.report.step = run.move.step
    return run.report


async def _goes_on(found: Move) -> bool:
    """Whether a run goes on with the namespace's open move `found`: not when an erasure
    aborted it and stopped before its target copy turned `dropping`, nor when a restore
    replaced its target before the flip, as the copy there went with the lost shard. A run
    ends such a move first (`content_move_abort`)."""
    if found.step == moves.ABORTED:
        return False
    if found.past("flipped"):
        return True
    target = await content_directory.read_shard(found.target)
    return target.state != content_directory.REPLACED


def _check_asked(found: Move, to: int, buckets: tuple[int, int] | None) -> None:
    moved = found.moved
    if to and to != found.target:
        raise ShardRefused(
            f"the namespace's move to shard {found.target} is unfinished: run it again "
            f"without --to, or with --to {found.target}"
        )
    if buckets is not None and buckets != (moved.first, moved.last):
        raise ShardRefused(
            f"the namespace's move of buckets {moved.first}-{moved.last} is unfinished: run "
            "it again without --buckets, or with those"
        )


def _asked(entry: Entry, buckets: tuple[int, int] | None) -> tuple[int, int]:
    """The writer buckets a move takes: `buckets`, or every one of a namespace on one
    shard."""
    if buckets is not None:
        first, last = buckets
        if not 0 <= first <= last < entry.writer_buckets:
            raise ShardRefused(
                f"the namespace's writer buckets run from 0 to {entry.writer_buckets - 1}"
            )
        return buckets
    if len(entry.shard_ids()) != 1:
        raise ShardRefused(
            "the namespace is spread over shards: name the buckets to move with --buckets"
        )
    return 0, entry.writer_buckets - 1


async def _entry(org: str, namespace: str) -> Entry:
    found = await content_directory.org_entries(org, [namespace])
    if not found:
        raise ShardRefused(
            f"org {quoted_name(org)} has no content namespace {quoted_name(namespace)}"
        )
    return found[0]


async def _check_target(entry: Entry, target: int) -> None:
    """Refuse a target that may not take the namespace (`check_target_shard`), or that
    still drops a copy an aborted move left there."""
    await content_placement.check_target_shard(target, entry)
    c = await content_directory.writer_client(target)
    found = (await content_placement.rows(c, entry.org_id, [entry.ns_id])).get(entry.ns_id)
    if found is not None and found.state == "dropping":
        raise ShardRefused(
            f"shard {target} still drops a copy of the namespace: retry after its masking pass"
        )


async def _start(org: str, namespace: str, to: int, buckets: tuple[int, int] | None) -> Move:
    """Step 1."""
    entry = await _entry(org, namespace)
    if entry.state != "active":
        raise ShardRefused(f"namespace {entry.quoted()} is {entry.state}: retry after it")
    first, last = _asked(entry, buckets)
    target = to or await content_directory.pick_shard(org, other_than=entry.shard_ids())
    await _check_target(entry, target)
    source = [ShardRange(first, last, entry.shard_of_bucket(first))]
    async with content_directory.writing() as w:
        await content_directory.start_move(w, entry, target, first, last)
        return await moves.insert(w.conn, org, namespace, entry.ns_id, source, target)


def _split(entry: Entry, moved: ShardRange) -> bool:
    """Whether the move's source shard keeps some of the namespace's buckets."""
    after = entry.target if entry.state == "moving" else entry.shards
    return moved.shard in {r.shard for r in after}


async def _open(found: Move) -> _Run:
    moved = found.moved
    entry = await _entry(found.org, found.namespace)
    source = await content_directory.writer_client(moved.shard)
    target = await content_directory.writer_client(found.target)
    buckets = None
    skipped = _NOT_RANGED
    if _split(entry, moved):
        buckets = Buckets(
            *content_directory.bucket_keys(moved.first, moved.last, entry.writer_buckets)
        )
        skipped |= _SLICE
    names = [n for n in content_masking.DROPPED_TABLES if n not in skipped]
    tables = [t for t in await moves.tables(target, source, names) if "ins_time" in t.columns]
    report = Report(
        found.org,
        found.namespace,
        str(found.move_id),
        moved.shard,
        found.target,
        found.step,
        first=moved.first,
        last=moved.last,
    )
    reach = await _reach(moved.shard, found.target)
    return _Run(found, entry, source, target, reach, tables, report, buckets)


async def _reach(source_id: int, target_id: int) -> Source:
    """How the target's writer service reads the source shard (`Source`)."""
    source = await content_directory.get_shard(source_id)
    target = await content_directory.get_shard(target_id)
    held = await content_directory.get_warehouse(source.warehouse)
    if held.writer == (await content_directory.get_warehouse(target.warehouse)).writer:
        return Source(source.database)
    host, port, _ = content_directory.writer_route(source, held)
    secure = ch_secure(port=port)
    native = settings.content_move_native_port or (9440 if secure else 9000)
    return Source(
        source.database, f"{host}:{native}", settings.ch_user, settings.ch_password, secure
    )


# -- the copies ---------------------------------------------------------------------------


async def _write(run: _Run, statement: Callable[[], Awaitable[int]]) -> int:
    """Send one write to the target under `content_move_statement_seconds`, announced on
    the move's row first (`moves.sending`): an erasure that aborts the move waits for it.
    The rows it wrote."""
    deadline = settings.content_move_statement_seconds
    await moves.sending(run.move, datetime.now(UTC) + timedelta(seconds=deadline))
    try:
        with ch.statement_timeout(deadline):
            return await statement()
    finally:
        await moves.sent(run.move)


@contextlib.asynccontextmanager
async def _announced(run: _Run) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    """A block of writes to the target, each statement under
    `content_move_statement_seconds`: it yields the call that announces the next write on
    the move's row, as `_write` does."""

    async def announce() -> None:
        until = datetime.now(UTC) + timedelta(seconds=settings.content_move_statement_seconds)
        await moves.sending(run.move, until)

    try:
        with ch.statement_timeout(settings.content_move_statement_seconds):
            yield announce
    finally:
        await moves.sent(run.move)


async def _range(run: _Run, table: moves.Table, lo: datetime, hi: datetime) -> None:
    """Copy one range of `table`, then check it, copying it again while the check finds
    source rows the target lacks, up to `content_move_check_attempts` times."""
    e = run.entry

    def copy() -> Awaitable[int]:
        return moves.copy(run.target, table, run.reach, e.org_id, e.ns_id, lo, hi, run.buckets)

    async def missing() -> int:
        with ch.statement_timeout(settings.content_move_statement_seconds):
            return await moves.check(
                run.target, table, run.reach, e.org_id, e.ns_id, lo, hi, run.buckets
            )

    run.report.rows += await _write(run, copy)
    run.report.ranges += 1
    for _ in range(settings.content_move_check_attempts):
        if not await missing():
            return
        run.report.rows += await _write(run, copy)
        run.report.copied_again += 1
    if await missing():
        raise RuntimeError(
            f"content move: {table.name} rows inserted from {lo.isoformat()} to "
            f"{hi.isoformat()} still differ on shard {run.move.target}: run the move again"
        )


async def _ranges(
    run: _Run, lo: datetime | None, hi: datetime | None, *, whole_until: datetime | None = None
) -> None:
    """Copy and check every ranged table's rows inserted from `lo` (from the first, for
    None) up to `hi` (up to the last, for None), a span of `content_move_range_seconds` at
    a time, each span that holds no row on the source skipped. With no `hi`, under the
    leases, the tables whose `ins_time` the writer process stamps are read whole: its clock
    may run ahead of or behind the source's; and a split's tables that no document key
    places, which its kept buckets' writers go on inserting into, up to `whole_until`."""
    e = run.entry
    span_s = settings.content_move_range_seconds
    span = timedelta(seconds=span_s)
    for table in run.tables:
        until = hi
        if until is None and not moves.bucket_term(table, run.buckets):
            until = whole_until
        since = None if until is None and table.name in _WRITER_CLOCK else lo
        found = await moves.spans(run.source, table.name, e.org_id, e.ns_id, span_s, since, until)
        for start in found:
            first = start if since is None else max(start, since)
            end = start + span if until is None else min(until, start + span)
            await _range(run, table, first, end)


async def _postings(run: _Run) -> None:
    """The namespace's `postings`, then its `pair_postings`, which carry no insert time:
    `content_move_postings_rows` of the source's rows of a table at a time in its key's
    order, each range ending at the key the source reads that many rows on
    (`moves.postings_bound`), however its rows spread over terms, of a split's buckets
    alone. No range is checked: the source takes writes meanwhile, and the batch logs from
    an hour before `t0` hold every row a copy did not read (steps 3 and 5)."""
    e = run.entry
    for table in await moves.tables(run.target, run.source, POSTING_TABLES):
        after: moves.PostingKey | None = None
        while True:
            with ch.statement_timeout(settings.content_move_statement_seconds):
                upto = await moves.postings_bound(
                    run.source,
                    table.name,
                    e.org_id,
                    e.ns_id,
                    after,
                    settings.content_move_postings_rows,
                )
            copy = partial(
                moves.copy_postings,
                run.target,
                table,
                run.reach,
                e.org_id,
                e.ns_id,
                after,
                upto,
                run.buckets,
            )
            run.report.rows += await _write(run, copy)
            run.report.ranges += 1
            if upto is None:
                break
            after = upto


async def _postings_since(run: _Run, since: datetime) -> content_restore.Logged:
    """The postings and pairs of the moved buckets' documents their writers logged since
    `since`, inserted where the target lacks them (`content_restore.replay_postings`), and
    for a split, which codes its versions on the target, the versions to code again."""
    moved = run.move.moved
    buckets = range(moved.first, moved.last + 1)
    async with _announced(run) as announce:
        logged = await content_restore.replay_postings(
            run.target, run.entry, since, announce, buckets, recode=run.buckets is not None
        )
    run.report.postings += logged.postings
    return logged


async def _no_training(run: _Run) -> None:
    """Wait while a training of the namespace runs on the source: one that started before
    the namespace turned `moving` ends, and none starts after (`vector_training`)."""
    while True:
        if await vector_training.live_training(run.source, run.entry, run.report.source) is None:
            return
        await asyncio.sleep(POLL_S)


async def _copy(run: _Run) -> None:
    """Step 2: the ranges up to `t0`, and the postings after it is read, so the batch logs
    from an hour before it hold every posting their copy missed; then a split's slice
    trained and coded."""
    await _no_training(run)
    t0 = await moves.now(run.source)
    await _ranges(run, None, t0)
    await _postings(run)
    if run.buckets is not None:
        await _train(run)
        await _code(run, ())
    run.move = await moves.finish(run.move, "copied", t0=t0)


async def _train(run: _Run) -> None:
    """A split's slice on the target: the first generation of each space it keeps past
    `content_exhaustive_rows` vectors trained from the vectors copied, as the content
    tier's cutover trains (`vector_training.train_uncoded`). A space an earlier run
    trained keeps its generation."""
    e = run.entry
    found = await code_store.generations(run.target, e.org_id, e.ns_id)
    for model, rows in sorted((await moves.vector_rows(run.target, e.org_id, e.ns_id)).items()):
        if model not in e.models or model in e.retired:
            continue
        if rows <= settings.content_exhaustive_rows:
            continue
        if vector_lists.newest_complete(found, model) is not None:
            continue
        async with _announced(run) as announce:
            await vector_training.train_uncoded(run.target, e, model, rows, before_insert=announce)


async def _code(run: _Run, recoded: Collection[tuple[bytes, int]]) -> None:
    """A split's coding of what it copied, as its writers code: each version of `recoded`
    again under the group its newest head names, then every vector of a live version
    without a code row in its space's newest complete generation."""
    e = run.entry
    async with _announced(run) as announce:
        await content_restore.code_recoded(run.target, e, recoded, before_insert=announce)
        await vector_training.cover(run.target, e, before_insert=announce)


def _since(at: datetime | None) -> datetime:
    if at is None:
        raise RuntimeError("a content move's watermark is not recorded")
    return at


async def _catch_up(run: _Run) -> None:
    """Step 3."""
    t0 = _since(run.move.t0)
    t1 = await moves.now(run.source)
    await _ranges(run, t0 - timedelta(seconds=rmt_carry.send_bound_s()), t1)
    logged = await _postings_since(run, t0 - content_restore.LOG_MARGIN)
    if run.buckets is not None:
        await _code(run, logged.recoded)
    run.move = await moves.finish(run.move, "caught_up", t1=t1)


async def _flip(run: _Run) -> None:
    """Steps 4 to 7: steps 4 to 6 under the leases of the buckets the move takes, the flip
    under every lease of the namespace, as it moves each of its shards to the next
    generation. The target's row goes in before the directory's flip and the other shards'
    after it: a flip cut short before its commit leaves the namespace serving from its
    shards as they were, and one that fails from the commit on holds the leases until no
    reader's cached directory row is the old one, so no write lands on the target before
    then. The flip's check of the target comes first too, so a target that may not take
    the flip stops no write (`content_directory.check_move_target`)."""
    e = run.entry
    await content_directory.check_move_target(e)
    moved = run.move.moved
    taken = range(moved.first, moved.last + 1)
    async with content_writer.operation_leases(e.org, e.namespace, taken, entry=e):
        await moves.check_open(run.move)
        t1 = _since(run.move.t1)
        # No write of the buckets moved lands under their leases: each table is read to its
        # last row, but a split's whole ones, which its kept buckets' writers go on writing.
        whole_until = None if run.buckets is None else await moves.now(run.source)
        lo = t1 - timedelta(seconds=rmt_carry.send_bound_s())
        await _ranges(run, lo, None, whole_until=whole_until)
        logged = await _postings_since(run, t1 - content_restore.LOG_MARGIN)
        await _whole(run)
        after = replace(e, shards=e.target)
        await content_restore.settle_queue(run.target, after)
        await content_restore.count_unembedded(run.target, after)
        await content_restore.spaces_whole(run.target, after, logged.recoded)
        await content_masking.start_over(run.target, [after])
        replaced = 0 if run.buckets is not None else run.report.source
        await content_term_stats.refresh_namespace(
            run.target, after, run.move.target, replaced=replaced
        )
        rest = [b for b in range(e.writer_buckets) if b not in taken]
        async with content_writer.operation_leases(e.org, e.namespace, rest, entry=e):
            generation = await _next_generation(run)
            await content_placement.insert(
                run.target, [content_placement.placed_row(e, "active", generation)]
            )
            flipped_at = await moves.now(run.target)
            # Under every lease, every head that names an original on the source has
            # landed: a split's drop deletes only originals inserted before this.
            drop_before = None if run.buckets is None else await moves.now(run.source)
            try:
                async with content_directory.writing() as w:
                    run.entry = await content_directory.flip_move(w, e, generation)
                    run.move = await moves.finish(
                        run.move,
                        "flipped",
                        flipped_at=flipped_at,
                        drop_before=drop_before,
                        conn=w.conn,
                    )
            except ShardRefused:
                # Raised in the flip's transaction, which rolled back: the namespace still
                # serves from its shards as they were.
                raise
            except BaseException:
                # The flip may have committed with the other shards' rows as they were:
                # the leases go back once no reader's cached row is the old one.
                await asyncio.sleep(settings.acl_watermark_max_stale_seconds)
                raise
            try:
                await _drain(run)
                if run.buckets is not None:
                    await _take_out_counts(run)
            except BaseException:
                # The flip committed with the other shards' rows as they were: the same wait.
                await asyncio.sleep(settings.acl_watermark_max_stale_seconds)
                raise


async def _drain(run: _Run) -> None:
    """Every `placement` row of the namespace's shards but the target's at the flip's
    generation, unless the source's drop already began: the source's `draining` after a
    move of every bucket, `active` after a split, which keeps serving its other buckets,
    and every other shard's `active`. A reader that still has the old directory row then
    reads it again. A run started again after a flip cut short before this writes them
    first."""
    e = run.entry
    kept = "active" if run.buckets is not None else "draining"
    for shard in sorted({*e.shard_ids(), run.report.source} - {run.move.target}):
        c = await content_directory.writer_client(shard)
        found = (await content_placement.rows(c, e.org_id, [e.ns_id])).get(e.ns_id)
        if found is not None and found.state in ("dropping", "dropped"):
            continue
        if found is None or found.generation < e.generation:
            state = kept if shard == run.report.source else "active"
            await content_placement.insert(c, [content_placement.placed_row(e, state)])


async def _whole(run: _Run) -> None:
    """Step 6's copies, each of the target's rows of the namespace deleted first: the
    access bitmaps, rebuilt from their rows' merges; for a move of every bucket, `term_df`
    summed and the metering hours before the source's current one; for a split, which
    holds a part of the source's counts, `term_df` recounted from the postings copied
    and the live documents counted."""
    e = run.entry
    pair = {(e.org_id, e.ns_id)}
    tables = ["term_df", "metering", "access_principal_groups"]
    await restore_store.delete_pairs(run.target, tables, pair, content_masking.PATCHED_TABLES)
    whole = ["access_principal_groups"]
    if run.buckets is None:
        whole.append("metering")
        run.report.rows += await _write(
            run, lambda: moves.copy_term_df(run.target, run.reach, e.org_id, e.ns_id)
        )
    hour = (await moves.now(run.source)).replace(minute=0, second=0, microsecond=0)
    for t in await moves.tables(run.target, run.source, whole):
        before = hour if t.name == "metering" else None
        copy = partial(
            moves.copy_whole,
            run.target,
            t.name,
            t.columns,
            run.reach,
            e.org_id,
            e.ns_id,
            before_hour=before,
        )
        run.report.rows += await _write(run, copy)
    if run.buckets is not None:
        await _recount(run)


async def _recount(run: _Run) -> None:
    """A split's counts on the target, whose writers hold the leases: `term_df` recounted
    from its postings (`content_recount.recount_now`) and its live documents. Each run
    names its own corrections: an earlier run's were deleted with the target's rows."""
    e = run.entry
    attempt = f"move:{run.move.move_id}:{secrets.token_hex(8)}"
    await content_recount.recount_now(run.target, e.org_id, e.ns_id, attempt)
    found = await content_postings.documents(run.target, e.org_id, e.ns_id)
    delta = found.found - found.counted
    if delta:
        row = metering_store.count_row(
            e.org_id, e.ns_id, e.org, e.namespace, content_metering.DOCUMENTS, delta
        )
        await metering_store.insert(run.target, [row], f"metering:{attempt}:documents")


async def _take_out_counts(run: _Run) -> None:
    """A split's moved buckets taken out of the source's counts after the flip's commit,
    still under every lease: each (term, level) the target's `term_df` sums, recounted at
    step 6 from the same documents' postings, and its count of live documents, inserted
    negated on the source, whose `term_df` changes reach the term statistics. A search then
    counts each moved document once. The source's recount waits for the drop
    (`content_recount`), and the one the drop marks corrects what a run cut short here left
    counted twice."""
    e = run.entry
    token = f"move:{run.move.move_id}"
    after: TermCount | None = None
    page = 0
    limit = settings.content_move_term_df_rows
    while found := await moves.term_df_page(run.target, e.org_id, e.ns_id, after, limit):
        negated = [r._replace(chunks=-r.chunks, postings=-r.postings) for r in found]
        await content_postings.insert_term_counts(run.source, negated, f"term_df:{token}:{page}")
        after, page = found[-1], page + 1
    live = await content_postings.documents(run.target, e.org_id, e.ns_id)
    if live.found:
        row = metering_store.count_row(
            e.org_id, e.ns_id, e.org, e.namespace, content_metering.DOCUMENTS, -live.found
        )
        await metering_store.insert(run.source, [row], f"metering:{token}:documents")


async def _next_generation(run: _Run) -> int:
    """One above the namespace's generation and every `placement` row of its ids on its
    shards and the target: a move back to a shard finds the `dropped` row its last move
    left."""
    e = run.entry
    found = [e.generation]
    for shard in sorted({*e.shard_ids(), run.move.target}):
        c = await content_directory.writer_client(shard)
        row = (await content_placement.rows(c, e.org_id, [e.ns_id])).get(e.ns_id)
        if row is not None:
            found.append(row.generation)
    return max(found) + 1


# -- step 9 -------------------------------------------------------------------------------


# What a run waits for when a restore runs on the namespace, or set its moved buckets back.
SET_BACK: Final = (
    "a restore that runs on the namespace: the drop goes on once its moved buckets serve "
    "from the target"
)
# What a run waits for while the namespace reads `dropping` under its id.
DROPPING: Final = (
    "the namespace's drop: a namespace erasure under a legal hold, which turns it active "
    "again, or the org's deletion, which drops both copies"
)


def _on_target(entry: Entry, move: Move) -> bool:
    """Whether `entry` serves every bucket of the flipped `move` from its target, as the flip
    left them: no restore sets them back."""
    moved = move.moved
    buckets = range(moved.first, moved.last + 1)
    return entry.state == "active" and all(entry.shard_of_bucket(b) == move.target for b in buckets)


def _away(entry: Entry | None) -> str:
    """What a run waits for while `entry`, None once its row is gone, does not serve from
    its flipped move's target."""
    return DROPPING if entry is None or entry.state == "dropping" else SET_BACK


async def _drop_source(run: _Run, backup: str) -> None:
    """Step 9, once the target's backup holds the move (`_backed_up`) and the run claimed
    the drop (`_claim_drop`): the source's row `dropping` after the fence, then the move
    `dropped` once the masking pass left its `dropped` row. A split's source keeps serving
    its other buckets: the run deletes the moved buckets' rows there itself
    (`_drop_buckets`). Until the claim, a run that finds the moved buckets served from
    elsewhere or the namespace being dropped leaves the source copy as it is, and one that
    finds a restore of the target running waits for it."""
    if run.move.past("dropped"):
        return
    if not run.move.past("dropping"):
        if not _on_target(run.entry, run.move):
            run.report.waiting = _away(run.entry)
            return
        await _drain(run)
        waiting = await _backed_up(run, backup) or await _claim_drop(run)
        if waiting:
            run.report.waiting = waiting
            return
        if run.move.past("dropped"):
            return
    if run.buckets is not None:
        await _fence(run)
        await _drop_buckets(run)
        run.move = await moves.finish(run.move, "dropped")
        return
    e = run.entry
    found = (await content_placement.rows(run.source, e.org_id, [e.ns_id])).get(e.ns_id)
    if found is not None and found.state == "draining":
        # Readers that found the source copy before the flip finish first.
        await asyncio.sleep(_fence_s())
        dropping = content_placement.placed_row(e, "dropping", found.generation + 1)
        await content_placement.insert(run.source, [dropping])
    elif found is not None and found.state == "dropped":
        run.move = await moves.finish(run.move, "dropped")
        return
    run.report.waiting = "the source shard's masking pass, which drops the source copy"


async def _claim_drop(run: _Run) -> str:
    """Claim the source copy's drop: the move `dropping`, under the namespace's directory
    row lock while the row serves the moved buckets from the target, and while no restore
    of the target, whole or of the org, is unfinished (`content_directory.restore_runs_on`).
    A set-back reads the move under the directory row lock (`content_restore.set_back`), and
    a restore's run row written after the claim refuses a backup older than the flip
    (`content_moves.check_backup`), so the source copy has one owner and no restore loses
    what the move copied. '' once claimed, or once an erasure gave the namespace a fresh id
    meanwhile, which ends the move `dropped`; MoveEnded where the erasure ended it, as every
    erasure but an older build's does (docs/architecture/rolling-upgrades.md, rule 1429);
    else what the run waits for: a restore, or the drop of the namespace."""
    e = run.entry
    async with pg.transaction() as conn:
        found = await content_directory.lock_entry(conn, e.org, e.namespace)
        if found is not None and found.ns_id != run.move.ns_id:
            # The erasure drops both copies of the id the move copied.
            run.move = await moves.finish(run.move, "dropped", conn=conn)
            return ""
        if found is None or not _on_target(found, run.move):
            return _away(found)
        if await content_directory.restore_runs_on(conn, run.move.target, e.org):
            return SET_BACK
        run.move = await moves.claim_drop(conn, run.move)
    return ""


def _fence_s() -> float:
    """How long a reader may still read the source copy after the flip: the directory
    caches' staleness bound and the longest read."""
    return settings.acl_watermark_max_stale_seconds + settings.ch_timeout_read_s


async def _fence(run: _Run) -> None:
    """Wait until the fence has passed since the flip, by the target's clock."""
    left = _since(run.move.flipped_at) + timedelta(seconds=_fence_s()) - await moves.now(run.target)
    if left > timedelta(0):
        await asyncio.sleep(left.total_seconds())


async def _drop_buckets(run: _Run) -> None:
    """A split's drop on the source: the org lists' sums lose the moved documents' summed
    members (`org_lists.take_out`), the originals inserted before the flip's `drop_before`
    that no kept document names go (`moves.drop_blobs`), every table that keeps the moved
    buckets' rows apart deletes them (`moves.drop_buckets`), and the source's counts are
    marked for the daily recount, which corrects what the flip's take-out of them left off
    (`_take_out_counts`). The kept buckets' writers go on throughout."""
    e, buckets = run.entry, run.buckets
    if buckets is None:
        return
    before = _since(run.move.drop_before)
    await org_lists.take_out(run.source, run.report.source, e, (buckets.lo, buckets.hi))
    await moves.drop_blobs(run.source, e.org_id, e.ns_id, buckets, before)
    tables = await moves.tables(run.source, run.source, content_masking.DROPPED_TABLES)
    await moves.drop_buckets(
        run.source, tables, e.org_id, e.ns_id, buckets, content_masking.PATCHED_TABLES
    )
    await content_postings.mark_recount(
        run.source, org_id=e.org_id, ns_id=e.ns_id, org=e.org, namespace=e.namespace
    )


async def _backed_up(run: _Run, backup: str) -> str:
    """'' once a complete backup of the target started after the flip, by the target
    service's clock; else what the run waits for. Where Loom backs the target up, a backup
    is started now unless the backup pass holds the shard."""
    flipped = _since(run.move.flipped_at)
    shard = await content_directory.get_shard(run.move.target)
    warehouse = await content_directory.get_warehouse(shard.warehouse)
    if warehouse.cloud_service:
        if not backup:
            return (
                "a backup of the target's ClickHouse Cloud service started after the flip: "
                "run the move again with --backup <id> once one is done"
            )
        found = await clickhouse_cloud.backup(warehouse.cloud_service, backup)
        if found.status != "done" or found.started_at < flipped:
            raise ShardRefused(
                f"backup {backup} is {found.status} and started {found.started_at.isoformat()}: "
                f"name a done backup that started after the flip ({flipped.isoformat()})"
            )
        return ""
    dest = content_backups.destination(settings.content_backup_destination)
    path = content_backups.shard_path(settings.cell_number, shard.shard)
    if any(b.complete and b.started_at >= flipped for b in await backup_store.listed(dest, path)):
        return ""
    try:
        async with leases.cluster_lease(
            f"content-backup:{shard.shard}", ttl_s=backup_pass.LEASE_TTL_S
        ):
            await backup_pass.back_up(shard, dest, backup_pass.Result(), flipped)
    except leases.LeaseBusy:
        pass
    return "a complete backup of the target shard that started after the flip"


__all__ = ["Report", "ShardRefused", "move", "plan"]
