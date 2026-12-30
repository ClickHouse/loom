"""A content namespace's move to another shard, `loom content move`
(docs/architecture/content-shards.md#moving-a-namespace): every row of the namespace copied
from its source shard to the target while it keeps serving, then its reads and writes
pointed at the target, then the source copy dropped once a backup of the target holds it.
Postgres mode only: ClickHouse-only and Loom Lite have no content shards.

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
   `content_move_check_attempts` times. `postings`, which carry no `ins_time`, are copied
   the same way by ranges of `content_move_postings_rows` rows in their key's order, and not
   checked: the source takes writes meanwhile, and steps 3 and 5 replay the postings logged
   after.
3. The same from `t0` less the send bound up to the clock again (`t1`), and the postings
   the writers logged since an hour before `t0`.
4. The target checked as the flip checks it (`content_directory.check_move_target`), then
   every writer lease of the namespace handed to the run, or taken once it expired
   (`content_writer.operation_leases`); a write meanwhile answers `writer_starting`.
5. Under the leases: the ranges from `t1` less the send bound to each table's last row,
   `embed_queue` whole, since the writer process stamps its `ins_time`, and the postings
   logged since an hour before `t1`.
6. The rows no range copies: `term_df` as one summed row per (term, level), the closed
   metering hours, the access bitmaps whole. Then the derived rows made whole as a restore
   leaves them: queue rows the drain has nothing to send for deleted and the counts of
   chunks without a vector moved to exact reads, the spaces' newest complete generation
   kept with every vector coded (`vector_training.cover`) and every bitmap rebuilt, the
   masking watermarks at the epoch, so the target's first pass masks every head copied,
   and the namespace's term statistics written whole from the target's `term_df`.
7. The flip: the target's `placement` row `active` one generation above any row of the
   namespace either shard holds, then in one Postgres transaction the directory row
   `active` on the target at that generation and the move `flipped`, then the source's row
   `draining` at it. The leases go back; each bucket's next holder starts an epoch above
   every one the target holds.
8. A reader that still has the old row finds the source `draining` and reads the
   directory again (`content_placement.served`). Every erasure step's batch writes its
   heads on both copies until the drop (`content_writer`), and the masking pass masks
   both. The hold rule writes on the target alone: a set-back onto the source copy writes
   it again (`content_holds.rule_after_restore`).
9. Once a complete backup of the target started after the flip, the run marks the move
   `dropping` in a transaction that holds the namespace's directory row lock, finds the row
   still serving from the target and finds no restore of the target unfinished; a restore's
   set-back reads the move's step under the same lock. Once the directory caches' staleness
   bound and the longest read have passed, the source's row turns `dropping`, and the
   masking pass drops the source copy, leaving its id-only `dropped` row with this cell's
   number.

A namespace erasure, and an org deletion's key step, aborts an unflipped move under the
namespace's leases and drops what the target holds (`content_move_abort`), and a run that
finds a move aborted finishes that first; after the flip the erasure drops both copies
(`content_erasure`). No move flips onto a target that is not `active` or that a restore of
the namespace's org, or of the whole shard, runs on (`content_directory.flip_move`); a run
aborts an unflipped move whose target a restore replaced, and starts a new one. A restore of
the target before the drop's claim sets the namespace back on its source copy
(`content_restore.set_back`), and the claim waits while one runs; a restore after the claim
refuses a backup older than the flip (`content_moves.check_backup`). A whole restore of the
source ends the move (`content_moves.end_from`), `source_lost` before the claim, and so does
a set-back that finds that restore unfinished; a restore of the org on the target whose
backup is older than the flip then keeps the namespace's rows there.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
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
from server.core.content_directory import Entry, ShardRefused
from server.erasure.app import content_masking
from server.knowledge.app import content_backups as backup_pass
from server.knowledge.app import (
    content_move_abort,
    content_restore,
    content_term_stats,
    content_writer,
    vector_training,
)
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_moves as moves
from server.knowledge.store import content_restores as restore_store
from server.knowledge.store.content_moves import Move, Source
from server.settings import settings

log = logging.getLogger(__name__)

POLL_S: Final = 5.0  # not a setting: the pace of a wait's reads, which changes no outcome
# Step 9 starts the target's backup under the backup pass's own lease.
LEASE_KINDS: Final = ("content-backup",)
# The tables no range copies: `postings` and `term_df` carry no `ins_time`; the metering
# hours, and `access_principal_groups`, whose merges fold rows of several inserts into one,
# are copied whole under the leases; the passes' own rows start from nothing on the
# target; the move writes the `placement` rows itself; and the org lists list the
# namespace's code rows on the target again (`org_lists`).
_NOT_RANGED: Final = frozenset(
    {
        "postings",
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


@dataclass
class Report:
    """What a run did, and what step 9 waits for, '' for nothing."""

    org: str
    namespace: str
    move_id: str
    source: int
    target: int
    step: str
    # Range copies sent, the rows they and the whole copies wrote, and the ranges a check
    # sent again.
    ranges: int = 0
    rows: int = 0
    copied_again: int = 0
    # The logged postings the run inserted.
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


async def plan(org: str, namespace: str, to: int = 0) -> dict[str, Any]:
    """What a run would do: the namespace's source and target shards (`to`, or the one a
    new namespace of the org would go to, other than the source) and the step an
    unfinished move goes on after. A dry run's answer: it writes nothing."""
    move = await moves.open_move(org, namespace)
    if move is not None and await _goes_on(move):
        _check_to(move, to)
        return {
            "org": org,
            "namespace": namespace,
            "source": move.source_shards(),
            "target": move.target,
            "goes_on_after": move.step,
        }
    entry = await _entry(org, namespace)
    source = _source_shard(entry)
    target = to or await content_directory.pick_shard(org, other_than=source)
    await _check_target(entry, target)
    return {
        "org": org,
        "namespace": namespace,
        "source": [source],
        "target": target,
        "goes_on_after": "",
    }


async def move(org: str, namespace: str, to: int = 0, *, backup: str = "") -> Report:
    """Move `namespace` of `org` to shard `to` (by default the one a new namespace of the
    org would go to, other than its own), or go on with its unfinished move. `backup` names
    the target's ClickHouse Cloud service backup step 9 waits for, where the target's
    warehouse is backed up so. The run ends at the flip when the target has no complete
    backup since then, or before the masking pass dropped the source copy: `waiting`
    says which, and a run started again goes on."""
    ch.set_query_tag("content_move")
    found = await moves.open_move(org, namespace)
    if found is not None and not await _goes_on(found):
        if found.step != moves.ABORTED:
            await content_move_abort.abort(await _entry(org, namespace))
        await content_move_abort.drop_aborted(await _entry(org, namespace), found)
        found = None
    if found is None:
        found = await _start(org, namespace, to)
    _check_to(found, to)
    run = await _open(found)
    if run.entry.ns_id != found.ns_id:
        # An erasure gave the name a fresh id after the flip, and drops both copies.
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


def _check_to(found: Move, to: int) -> None:
    if to and to != found.target:
        raise ShardRefused(
            f"the namespace's move to shard {found.target} is unfinished: run it again "
            f"without --to, or with --to {found.target}"
        )


async def _entry(org: str, namespace: str) -> Entry:
    found = await content_directory.org_entries(org, [namespace])
    if not found:
        raise ShardRefused(f"org {org} has no content namespace {namespace}")
    return found[0]


def _source_shard(entry: Entry) -> int:
    shards = entry.shard_ids()
    if len(shards) != 1:
        raise ShardRefused("a move takes a namespace whose writer buckets one shard holds")
    return shards[0]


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


async def _start(org: str, namespace: str, to: int) -> Move:
    """Step 1."""
    entry = await _entry(org, namespace)
    if entry.state != "active":
        raise ShardRefused(f"namespace {org}/{namespace} is {entry.state}: retry after it")
    source = _source_shard(entry)
    target = to or await content_directory.pick_shard(org, other_than=source)
    await _check_target(entry, target)
    async with content_directory.writing() as w:
        await content_directory.start_move(w, entry, target)
        return await moves.insert(w.conn, org, namespace, entry.ns_id, entry.shards, target)


async def _open(found: Move) -> _Run:
    [source_id] = found.source_shards()
    entry = await _entry(found.org, found.namespace)
    source = await content_directory.writer_client(source_id)
    target = await content_directory.writer_client(found.target)
    names = [n for n in content_masking.DROPPED_TABLES if n not in _NOT_RANGED]
    tables = [t for t in await moves.tables(target, source, names) if "ins_time" in t.columns]
    report = Report(
        found.org, found.namespace, str(found.move_id), source_id, found.target, found.step
    )
    reach = await _reach(source_id, found.target)
    return _Run(found, entry, source, target, reach, tables, report)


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


async def _range(run: _Run, table: moves.Table, lo: datetime, hi: datetime) -> None:
    """Copy one range of `table`, then check it, copying it again while the check finds
    source rows the target lacks, up to `content_move_check_attempts` times."""
    e = run.entry

    def copy() -> Awaitable[int]:
        return moves.copy(run.target, table, run.reach, e.org_id, e.ns_id, lo, hi)

    async def missing() -> int:
        with ch.statement_timeout(settings.content_move_statement_seconds):
            return await moves.check(run.target, table, run.reach, e.org_id, e.ns_id, lo, hi)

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


async def _ranges(run: _Run, lo: datetime | None, hi: datetime | None) -> None:
    """Copy and check every ranged table's rows inserted from `lo` (from the first, for
    None) up to `hi` (up to the last, for None), a span of `content_move_range_seconds` at
    a time, each span that holds no row on the source skipped. With no `hi`, under the
    leases, the tables whose `ins_time` the writer process stamps are read whole: its clock
    may run ahead of or behind the source's."""
    e = run.entry
    span_s = settings.content_move_range_seconds
    span = timedelta(seconds=span_s)
    for table in run.tables:
        since = None if hi is None and table.name in _WRITER_CLOCK else lo
        found = await moves.spans(run.source, table.name, e.org_id, e.ns_id, span_s, since, hi)
        for start in found:
            first = start if since is None else max(start, since)
            end = start + span if hi is None else min(hi, start + span)
            await _range(run, table, first, end)


async def _postings(run: _Run) -> None:
    """The namespace's `postings`, which carry no insert time: `content_move_postings_rows`
    of the source's rows at a time in its key's order, each range ending at the key the
    source reads that many rows on (`moves.postings_bound`), however its rows spread over
    terms. No range is checked: the source takes writes meanwhile, and the batch logs from
    an hour before `t0` hold every posting a copy did not read (steps 3 and 5)."""
    e = run.entry
    [table] = await moves.tables(run.target, run.source, ["postings"])
    after: moves.PostingKey | None = None
    while True:
        with ch.statement_timeout(settings.content_move_statement_seconds):
            upto = await moves.postings_bound(
                run.source, e.org_id, e.ns_id, after, settings.content_move_postings_rows
            )
        copy = partial(
            moves.copy_postings, run.target, table, run.reach, e.org_id, e.ns_id, after, upto
        )
        run.report.rows += await _write(run, copy)
        run.report.ranges += 1
        if upto is None:
            return
        after = upto


async def _postings_since(run: _Run, since: datetime) -> None:
    async def announce() -> None:
        until = datetime.now(UTC) + timedelta(seconds=settings.content_move_statement_seconds)
        await moves.sending(run.move, until)

    try:
        run.report.postings += await content_restore.replay_postings(
            run.target, run.entry, since, announce
        )
    finally:
        await moves.sent(run.move)


async def _no_training(run: _Run) -> None:
    """Wait while a training of the namespace runs on the source: one that started before
    the namespace turned `moving` ends, and none starts after (`vector_training`)."""
    while True:
        if await vector_training.live_training(run.source, run.entry, run.report.source) is None:
            return
        await asyncio.sleep(POLL_S)


async def _copy(run: _Run) -> None:
    """Step 2: the ranges up to `t0`, and the postings after it is read, so the batch logs
    from an hour before it hold every posting their copy missed."""
    await _no_training(run)
    t0 = await moves.now(run.source)
    await _ranges(run, None, t0)
    await _postings(run)
    run.move = await moves.finish(run.move, "copied", t0=t0)


def _since(at: datetime | None) -> datetime:
    if at is None:
        raise RuntimeError("a content move's watermark is not recorded")
    return at


async def _catch_up(run: _Run) -> None:
    """Step 3."""
    t0 = _since(run.move.t0)
    t1 = await moves.now(run.source)
    await _ranges(run, t0 - timedelta(seconds=rmt_carry.send_bound_s()), t1)
    await _postings_since(run, t0 - content_restore.LOG_MARGIN)
    run.move = await moves.finish(run.move, "caught_up", t1=t1)


async def _flip(run: _Run) -> None:
    """Steps 4 to 7. The target's row goes in before the directory's flip and the source's
    after it: a flip cut short before its commit leaves the namespace serving from the
    source, and one that fails from the commit on holds the leases until no reader's
    cached directory row names the source, so no write lands on the target before then.
    The flip's check of the target comes first too, so a target that may not take the
    flip stops no write (`content_directory.check_move_target`)."""
    e = run.entry
    await content_directory.check_move_target(e)
    async with content_writer.operation_leases(
        e.org, e.namespace, range(e.writer_buckets), entry=e
    ):
        await moves.check_open(run.move)
        t1 = _since(run.move.t1)
        # No write lands under the leases: each table is read to its last row.
        await _ranges(run, t1 - timedelta(seconds=rmt_carry.send_bound_s()), None)
        await _postings_since(run, t1 - content_restore.LOG_MARGIN)
        await _whole(run)
        moved = replace(e, shards=e.target)
        await content_restore.settle_queue(run.target, moved)
        await content_restore.count_unembedded(run.target, moved)
        await content_restore.spaces_whole(run.target, moved)
        await content_masking.start_over(run.target, [moved])
        await content_term_stats.refresh_namespace(
            run.target, moved, run.move.target, replaced=run.report.source
        )
        generation = await _next_generation(run)
        await content_placement.insert(
            run.target, [content_placement.placed_row(e, "active", generation)]
        )
        flipped_at = await moves.now(run.target)
        try:
            async with content_directory.writing() as w:
                run.entry = await content_directory.flip_move(w, e, generation)
                run.move = await moves.finish(
                    run.move, "flipped", flipped_at=flipped_at, conn=w.conn
                )
        except ShardRefused:
            # Raised in the flip's transaction, which rolled back: the source still serves.
            raise
        except BaseException:
            # The flip may have committed with the source's row still `active`: the leases
            # go back once no reader's cached row names the source.
            await asyncio.sleep(settings.acl_watermark_max_stale_seconds)
            raise
        try:
            await _drain(run)
        except BaseException:
            # The flip committed with the source's row still `active`: the same wait.
            await asyncio.sleep(settings.acl_watermark_max_stale_seconds)
            raise


async def _drain(run: _Run) -> None:
    """The source's `placement` row `draining` at the flip's generation, unless the drop
    already began: a reader that still has the old directory row then reads it again. A
    run started again after a flip cut short before this writes it first."""
    e = run.entry
    found = (await content_placement.rows(run.source, e.org_id, [e.ns_id])).get(e.ns_id)
    if found is None or found.state == "active":
        await content_placement.insert(
            run.source, [content_placement.placed_row(e, "draining", e.generation)]
        )


async def _whole(run: _Run) -> None:
    """Step 6's copies, each of the target's rows of the namespace deleted first: `term_df`
    summed, the metering hours before the source's current one, and the access bitmaps,
    rebuilt from their rows' merges."""
    e = run.entry
    pair = {(e.org_id, e.ns_id)}
    tables = ["term_df", "metering", "access_principal_groups"]
    await restore_store.delete_pairs(run.target, tables, pair, content_masking.PATCHED_TABLES)
    run.report.rows += await _write(
        run, lambda: moves.copy_term_df(run.target, run.reach, e.org_id, e.ns_id)
    )
    hour = (await moves.now(run.source)).replace(minute=0, second=0, microsecond=0)
    for t in await moves.tables(run.target, run.source, tables[1:]):
        before = hour if t.name == "metering" else None
        whole = partial(
            moves.copy_whole,
            run.target,
            t.name,
            t.columns,
            run.reach,
            e.org_id,
            e.ns_id,
            before_hour=before,
        )
        run.report.rows += await _write(run, whole)


async def _next_generation(run: _Run) -> int:
    """One above the namespace's generation and every `placement` row of its ids on
    either shard: a move back to a shard finds the `dropped` row its last move left."""
    e = run.entry
    found = [e.generation]
    for c in (run.source, run.target):
        row = (await content_placement.rows(c, e.org_id, [e.ns_id])).get(e.ns_id)
        if row is not None:
            found.append(row.generation)
    return max(found) + 1


# -- step 9 -------------------------------------------------------------------------------


# What a run waits for when a restore of the target sets the namespace back, or did.
SET_BACK: Final = (
    "the restore of the target shard, which sets the namespace back on its source copy"
)
# What a run waits for while the namespace reads `dropping` under its id: a namespace
# erasure under a legal hold turns it `active` again, and an org deletion drops both copies.
DROPPING: Final = (
    "the erasure or org deletion that reads the namespace dropping, which turns it active "
    "again or drops both copies"
)


def _on_target(entry: Entry, move: Move) -> bool:
    """Whether `entry` serves from the target of the flipped `move`, as the flip left it: no
    restore sets it back."""
    return entry.state == "active" and entry.shard_ids() == (move.target,)


def _away(entry: Entry | None) -> str:
    """What a run waits for while `entry`, None once its row is gone, does not serve from
    its flipped move's target."""
    return DROPPING if entry is None or entry.state == "dropping" else SET_BACK


async def _drop_source(run: _Run, backup: str) -> None:
    """Step 9, once the target's backup holds the move (`_backed_up`) and the run claimed
    the drop (`_claim_drop`): the source's row `dropping` after the fence, then the move
    `dropped` once the masking pass left its `dropped` row. Until the claim, a run that
    finds the namespace served from elsewhere or being dropped leaves the source copy as it
    is, and one that finds a restore of the target running waits for it."""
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
    e = run.entry
    found = (await content_placement.rows(run.source, e.org_id, [e.ns_id])).get(e.ns_id)
    if found is not None and found.state == "draining":
        # Readers that found the source copy before the flip finish first.
        await asyncio.sleep(settings.acl_watermark_max_stale_seconds + settings.ch_timeout_read_s)
        dropping = content_placement.placed_row(e, "dropping", found.generation + 1)
        await content_placement.insert(run.source, [dropping])
    elif found is not None and found.state == "dropped":
        run.move = await moves.finish(run.move, "dropped")
        return
    run.report.waiting = "the source shard's masking pass, which drops the source copy"


async def _claim_drop(run: _Run) -> str:
    """Claim the source copy's drop: the move `dropping`, under the namespace's directory
    row lock while the row serves from the target, and while no restore of the target, whole
    or of the org, is unfinished (`content_directory.restore_runs_on`). A set-back reads the
    move under the directory row lock (`content_restore.set_back`), and a restore's run row
    written after the claim refuses a backup older than the flip
    (`content_moves.check_backup`), so the source copy has one owner and no restore loses
    what the move copied. '' once claimed, else what the run waits for: a restore, or the
    drop of the namespace."""
    e = run.entry
    async with pg.transaction() as conn:
        found = await content_directory.lock_entry(conn, e.org, e.namespace)
        if found is None or not _on_target(found, run.move):
            return _away(found)
        if await content_directory.restore_runs_on(conn, run.move.target, e.org):
            return SET_BACK
        run.move = await moves.claim_drop(conn, run.move)
    return ""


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
