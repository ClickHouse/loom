"""A content shard's restore, `loom content restore` (docs/architecture/content-shards.md
#restore): a whole shard into a new one, or one org's namespaces of a shard in place, from
the shard's backup and the batch logs written since, so no acknowledged write is lost and
nothing erased comes back. Postgres mode only: ClickHouse-only and Loom Lite have no
content shards.

A run is resumable: its `loom.content_restores` row records each step it finished, and a
namespace it brought back is `active` again, so a run started again picks up the rest.

Once its row is written, after which no move flips onto the shard or claims the drop of the
source copy of one that flipped onto it (`content_directory.lock_shard`), a run sets each
namespace a move put on the shard, whose drop the move's run has not claimed, back on its
source copy (`set_back`): no backup or batch log of the shard may hold what the move copied
there. A set-back that finds a whole restore of the source unfinished before it reads the
source ends the move `source_lost` instead. One that reads the source fails the run while
that shard is not `active` (`content_directory.check_set_back`), and refuses it, naming the
source's whole restore, where the source's service does not answer. A run on a source whose
backup started before a set-back there ended replays the namespace from the flip (`_since`).

A run's row is refused for a backup that started before the flip of a move whose drop was
claimed, while its namespace serves from the shard (`content_moves.check_backup`): a backup
since the flip holds what the move copied, so a whole shard's run points such a move at the
shard it restores into, from which the move's run goes on, and its report names the
namespace (`content_moves.retarget`). A whole shard's run ends each flipped move off the
shard, whose source copy it does not keep (`content_moves.end_from`); where the drop was not
claimed, the target holds the only live copy of what the move copied (`_sole_copies`). A
run of one org on the target whose backup started before the flip keeps such a namespace's
rows there. A whole shard's run names it in its report and brings back only what its
backup and the logs hold of it: rows that only the source's backup holds stay lost, as the
source's whole restore deleted them. One org's run does not start while a split of its
namespaces off the shard waits for its drop's claim (`content_moves.check_no_split`): it
would bring the moved buckets back from the backup in place of the copy a set-back needs.

1. Every namespace it restores is set `restoring`, which reads leave out and name in
   `coverage`, and every writer lease of theirs is handed to the run, or taken after the
   full wait (`content_writer.operation_leases`). Their `placement` rows on the shard are
   fenced `restoring` one generation up, so no holder lands a head insert there after the
   replay starts. A per-org run then waits out the directory caches' staleness bound and
   the longest statement, so no reader that still sees the namespace `active` reaches a
   row the copy deletes.
2. The rows come back. A whole shard: the shard's backup restored as a new database,
   registered as a new shard; on ClickHouse Cloud the operator restores the service's backup
   into a new service and the run registers it. A shard the content tier's cutover lost
   before its backup verified comes back as a new database its copy fills from main's
   tables instead (`Base`). Of what the backup holds, the namespaces the
   directory no longer places on the shard, an erased namespace's old id, a deleted org's,
   or one moved to another shard, and another cell's namespaces, which that cell's directory
   still places on the lost shard, are deleted before anything serves, and so are the rows
   of every id no `placement` row there names, such as what a move copied onto the shard
   before its flip; the rest are fenced as on the lost shard. One org: the backup restored
   into a scratch database of the run's own on the shard's service, the org's rows deleted
   from the shard and copied back from it, but for its `writer_epochs` and `metering` rows,
   which stay, and its org list rows, which go below. Either way the org lists' sets of this
   cell's orgs with rows in the backup go, since their sums may count members the restored
   rows lack, then those orgs' org list rows on the restored shard and the restored
   namespaces' on their other shards, and each org trains again
   (`org_lists.after_shard_restore`).
3. Each namespace, smallest first, several at once: its writer buckets' batch logs since an
   hour before the backup started, or the flip (`_since`), are replayed a page at a time,
   every bucket's in the order they were logged (`content_replay`), and a user erasure that
   may have missed a batch of unknown outcome ends its versions again, or waits for the
   legal holds that name their document; each bucket gets an epoch above every head
   replayed; a namespace with a legal hold record gets the hold rule's `erased` heads again,
   which no batch log carries (`content_holds.rule_after_restore`); the versions of a held
   value's row below its purge, whose delete no batch log carries either, are deleted again
   (`content_restores.drop_below_purged`); its pass watermarks start at the epoch, so the
   first masking run looks at every head the restore left; its listings are marked stale,
   and its permission feeds take a gap (`permission_feeds.mark_restored`); its spaces keep
   their newest complete generation and every vector without a code row gets one; its access
   bitmaps are rebuilt; its `term_df` is recounted from its postings; its queue rows the
   drain has nothing to send for are deleted and its counts of chunks without a vector
   recounted from its chunks; its count of live documents is recounted from its heads; its
   term statistics are written whole; then it is `active` two generations above the one it
   was restored at, on the new shard after a whole shard's restore, and its leases go back.
   The namespaces' steps and the statements of their recounts share one bound
   (`content_recount.now_concurrency`), no more namespaces are under way than
   `pg_pool_max_size`, each namespace serves once its own steps end, and one that fails
   before it serves stays `restoring` while the others go on.

The shards a run restores or restores into are not backed up while it runs, and no backup
of them that started before it ended is restored (`content_restores.restores`), nor one
that started before the content tier's cutover copy ended, whose rows went through no
batch (`_check_after_cutover`). A whole shard's run ends by setting the lost shard
`replaced`, which no pass, backup or check reaches again
(`content_directory.serving_shards`), and by dropping its database where its service still
answers, or only this cell's rows there while another cell's namespaces serve from it
(`leftover`); `loom doctor` names what is left (`content_backups.findings`), and a run on
the replaced shard does that last step again.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import heapq
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from server.clients import clickhouse_cloud
from server.core import ch, ch_errors, content_backups, content_directory, content_placement, pg
from server.core.background import bounded_gather
from server.core.content_directory import Entry, Shard, ShardRefused
from server.core.datetimes import iso_utc_ms
from server.core.listed_names import quoted_name
from server.core.schema import content_migrate
from server.erasure.app import content_masking
from server.knowledge.app import (
    content_holds,
    content_recount,
    content_term_stats,
    content_vectors,
    content_writer,
    model_switch,
    org_lists,
    vector_training,
)
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain import content_replay
from server.knowledge.domain.content_postings import POSTING_TABLES
from server.knowledge.store import (
    access_groups,
    batch_logs,
    content_moves,
    content_postings,
    embed_queue,
    mirrors,
    permission_feeds,
    shard_holds,
    shard_writes,
    vector_codes,
)
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import content_metering as metering_store
from server.knowledge.store import content_restores as store
from server.knowledge.store import content_vectors as vector_store
from server.knowledge.store.content_restores import Run
from server.settings import settings

log = logging.getLogger(__name__)

POLL_S: Final = 5.0  # not a setting: the pace of a wait's reads, which changes no outcome
# The batch logs a replay reads start this long before the backup did: the margin covers
# the writers' clocks against the service's (docs/architecture/content-shards.md#restore).
LOG_MARGIN: Final = timedelta(hours=1)
# The states a run restores a namespace from: a namespace being moved or dropped waits for
# its operation.
_RESTORABLE: Final = frozenset({"active", "restoring"})
# A replay's parses and row work (`_off_loop`). Not `content_writer._BUILDS`: a batch take's
# close must not wait behind a second-long parse.
_REPLAYS: Final = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-content-restore")


@dataclass
class Report:
    """What a run did."""

    run_id: str
    shard: int
    target: int = 0
    # Namespaces brought back by this invocation.
    namespaces: int = 0
    # Logged batches replayed, those among them whose outcome no record named, and the
    # rows the replay inserted.
    batches: int = 0
    unknown: int = 0
    rows: int = 0
    # Namespaces the backup held that the run deleted: this cell's namespaces the directory
    # no longer places on the shard, another cell's namespaces, and ids no `placement` row
    # names.
    dropped: int = 0
    # Namespaces a move put on the shard after its backup, set back on their source copy
    # (`set_back`).
    set_back: int = 0
    # Namespaces a move left with no live copy but the shard's (`_sole_copies`). A whole run
    # brings back only what its backup and the logs hold of them, not rows that only the
    # move's source's backup holds.
    sole_copies: list[str] = field(default_factory=list)
    # Namespaces whose move onto the shard had claimed its drop, pointed at the shard the
    # run restored into (`content_moves.retarget`): each one's source copy stays, and
    # every erasure batch writes it, until `loom content move` runs its move again.
    moves_to_finish: list[str] = field(default_factory=list)
    # What the replaced shard's database still holds on its service once the run ends, and
    # what removes it; '' for nothing.
    left_over: str = ""

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


# -- the backup ---------------------------------------------------------------------------


# What a whole shard's run from a `Base` records as its backup: no backup is named so.
BASE_NAME: Final = "cutover"


@dataclass(frozen=True)
class Base:
    """A whole shard's base that is no backup: the content tier's cutover copy from main's
    tables, which take no write after it (`content_cutover_run.rebuild`). The run's row
    names it `BASE_NAME`, the replay reads the batch logs from an hour before `started_at`,
    and `copy` copies the namespaces restored onto the new shard, whose id it is given."""

    started_at: datetime
    copy: Callable[[int, Sequence[Entry]], Awaitable[None]]


def _check_resumed(run: Run, backup: str, base: Base | None = None) -> None:
    """ShardRefused when the open run `run` is started again from another source than its
    own: a `backup` other than the one it restores, a `base` for a run from a backup, or
    none for a run from a base."""
    what = f"shard {run.shard}'s open restore run {run.run_id}"
    if run.backup == BASE_NAME and base is None:
        raise ShardRefused(
            f"{what} copies the shard from main's tables: run it again with "
            "`content_cutover_run.rebuild`"
        )
    if run.backup != BASE_NAME and base is not None:
        raise ShardRefused(f"{what} restores backup {run.backup}: run the restore again")
    if backup and backup != run.backup:
        raise ShardRefused(
            f"{what} restores backup {run.backup}, not {backup}: run it again naming that "
            "backup or none"
        )


async def _backup_of(shard: Shard, backup: str) -> tuple[str, datetime]:
    """The backup a run restores `shard` from, and when it started: on a Cloud warehouse
    the service backup `backup` names, which must be complete; otherwise `backup`, or the
    newest complete backup under the shard's directory. A backup that started before the
    shard's last restore ended is refused: it lacks what that restore wrote back, and a
    backup taken while a restore ran can lack rows older than the logs it replays. So is one
    that started before the content tier's cutover copy ended (`_check_after_cutover`). One
    older than the flip of a move whose drop was claimed is refused as the run's row is
    written (`content_moves.check_backup`)."""
    ended = (await store.restores()).ended.get(shard.shard)
    warehouse = await content_directory.get_warehouse(shard.warehouse)
    if warehouse.cloud_service:
        if not backup:
            raise ShardRefused("a Cloud warehouse's restore names the service backup it used")
        found = await clickhouse_cloud.backup(warehouse.cloud_service, backup)
        if found.status != "done":
            raise ShardRefused(f"backup {backup} is {found.status}, not done")
        if ended is not None and found.started_at < ended:
            raise ShardRefused(f"backup {backup} {_before(shard, ended)}")
        await _check_after_cutover(found.id, found.started_at)
        return found.id, found.started_at
    dest = content_backups.destination(settings.content_backup_destination)
    path = content_backups.shard_path(settings.cell_number, shard.shard)
    done = sorted(
        (b for b in await backup_store.listed(dest, path) if b.complete),
        key=lambda b: b.started_at,
    )
    chosen = [b for b in done if b.name == backup] if backup else done[-1:]
    if not chosen:
        raise ShardRefused(f"no complete backup {backup or ''} of shard {shard.shard}".strip())
    if ended is not None and chosen[0].started_at < ended:
        raise ShardRefused(f"backup {chosen[0].name} {_before(shard, ended)}")
    await _check_after_cutover(chosen[0].name, chosen[0].started_at)
    return chosen[0].name, chosen[0].started_at


async def _check_after_cutover(name: str, started: datetime) -> None:
    """ShardRefused for backup `name`, started at `started`, when that is before the content
    tier's cutover copy ended: the rows the copy wrote went through no batch, so neither the
    backup nor the batch logs hold them, and the restore would serve their namespaces
    without them (`content_cutover_run`)."""
    copied = await cutover_store.record(cutover_store.COPIED)
    if copied and started < datetime.fromisoformat(copied):
        raise ShardRefused(
            f"backup {name} started before the content cutover's copy ended ({copied}), so it "
            "lacks the rows the copy wrote: restore from a backup taken since, or before step 9 "
            "rebuild the shard from main's tables (`content_cutover_run.rebuild`)"
        )


def _before(shard: Shard, ended: datetime) -> str:
    return (
        f"started before shard {shard.shard}'s last restore ended ({iso_utc_ms(ended)}): "
        "restore from a backup taken since"
    )


def _source(shard: Shard, name: str) -> str:
    """The `RESTORE … FROM` of `shard`'s backup `name` under the destination."""
    dest = content_backups.destination(settings.content_backup_destination)
    return dest.target(f"{content_backups.shard_path(settings.cell_number, shard.shard)}/{name}")


async def plan(
    shard_id: int, org: str = "", *, warehouse: str = "", database: str = "", backup: str = ""
) -> dict[str, Any]:
    """What a run of shard `shard_id` (one org's namespaces when `org` is named) would
    restore, from which backup, and the step an unfinished run resumes after; on a shard a
    whole shard's restore replaced, what its database still holds (`_drop_lost`). A dry
    run's answer: it writes nothing, and refuses the backup, or on a replaced shard the
    flags, that `--apply` refuses."""
    shard = await content_directory.get_shard(shard_id)
    run = await store.open_run(shard_id, org)
    if not org and _end_only(shard, run, warehouse=warehouse, database=database, backup=backup):
        return {
            "shard": shard_id,
            "target": (await store.restores()).replaced.get(shard_id, 0),
            "left_over": await _drop_lost(shard, remove=False),
        }
    if run is None:
        name, started = await _backup_of(shard, backup)
        async with pg.connection() as conn:
            await content_moves.check_backup(conn, shard_id, org, name, started)
            if org:
                await content_moves.check_no_split(conn, shard_id, org)
    else:
        _check_resumed(run, backup)
        name, started = run.backup, run.backup_started_at
    moved = [m for m in await content_moves.flipped_onto(shard_id) if not org or m.org == org]
    sole = await _sole_copies(shard_id, org, started)
    # A move whose source a whole restore replaces ends `source_lost` instead (`set_back`).
    ending = [m for m in moved if await store.open_run(m.source_shards()[0], "") is not None]
    for m in ending:
        if m.flipped_at is not None and m.flipped_at > started:
            sole[m.ns_id] = f"{m.org}/{m.namespace}"
    # Only a whole shard's run points them at the shard it restores into, in the
    # transaction that sets this one `replaced` (`content_moves.retarget`).
    onto = shard_id
    if run is not None and shard.state == content_directory.REPLACED:
        onto = run.target
    return {
        "shard": shard_id,
        "org": org,
        "namespaces": [f"{e.org}/{e.namespace}" for e in await _on(shard_id, org)],
        "set_back": [f"{m.org}/{m.namespace}" for m in moved if m not in ending],
        "sole_copies": sorted(sole.values()),
        "moves_to_finish": [] if org else await _pointed(onto, started),
        "backup": name,
        "backup_started_at": iso_utc_ms(started),
        "resumes_after": "" if run is None else run.step,
    }


async def _pointed(onto: int, backup_started: datetime) -> list[str]:
    """The `org/namespace` of each claimed move onto `onto` (`content_moves.claimed_onto`)
    that flipped by `backup_started`: the moves a whole restore points at the shard it
    restores into.

    `content_moves.check_backup` refuses a backup older than the flip of a claimed move
    onto the lost shard, so each such move flipped by then. It skips a move whose namespace
    an older build's erasure renumbered after the claim and left open, as it matches a move
    by its ns id: `claimed_onto` leaves that move out, and the transaction that sets the
    lost shard `replaced` ends it `dropped` (`content_moves.retarget`). Nothing flips onto
    the new shard before that transaction commits, so a move that flipped onto it after the
    backup started is not one the restore pointed."""
    return sorted(
        f"{m.org}/{m.namespace}"
        for m in await content_moves.claimed_onto(onto)
        if m.flipped_at is not None and m.flipped_at <= backup_started
    )


def _end_only(shard: Shard, run: Run | None, *, warehouse: str, database: str, backup: str) -> bool:
    """Whether a whole shard's run on `shard` does only the last step of the finished
    restore that replaced it, again: a replaced shard is not restored again, so a
    `--warehouse`, `--database` or `--backup` is refused."""
    if run is not None or shard.state != content_directory.REPLACED:
        return False
    if warehouse or database or backup:
        raise ShardRefused(
            f"shard {shard.shard} was replaced by a restore already: a run without "
            "--warehouse, --database or --backup removes what its database still holds"
        )
    return True


# -- step 1: restoring, the leases and the fence ------------------------------------------


async def _on(shard_id: int, org: str = "") -> list[Entry]:
    """The directory rows of the namespaces on `shard_id`, of `org` alone when named."""
    async with pg.connection() as conn:
        found = await content_directory.namespaces_on(conn, shard_id)
    return [e for e in found if not org or e.org == org]


def _check_states(entries: Sequence[Entry]) -> None:
    for e in entries:
        if e.state not in _RESTORABLE:
            raise ShardRefused(f"namespace {e.quoted()} is {e.state}: retry after it")


async def _start(entries: Sequence[Entry], run: Run) -> list[Entry]:
    """The namespaces a run still restores: before it is fenced, `entries` set `restoring`,
    each checked under its row's lock (`content_directory.start_restore`), less those whose
    row is gone; after, those still `restoring`."""
    if run.past("fenced"):
        return [e for e in entries if e.state == "restoring"]
    async with content_directory.writing() as w:
        started = [await content_directory.start_restore(w, e) for e in entries]
    return [e for e in started if e is not None]


async def _fence(c: ch.ContentShardClient, entries: Sequence[Entry]) -> None:
    """Each namespace's `placement` row on the shard behind `c` `restoring` one generation
    up: a holder's head insert there is refused from now on."""
    rows = [content_placement.placed_row(e, "restoring", e.generation + 1) for e in entries]
    await content_placement.insert(c, rows)


class _Leases:
    """The writer leases of the namespaces a run restores, each namespace's handed back
    on its own once it serves again, the rest when the run ends."""

    def __init__(self) -> None:
        self.held: dict[tuple[str, str], contextlib.AsyncExitStack] = {}

    async def take(self, entries: Sequence[Entry]) -> None:
        """Every bucket's lease of each of `entries`, all at once, then those of any bucket
        a change of count added before the namespaces were set `restoring`: such a change
        read the count before the run took the leases."""
        taken = {(e.org, e.namespace): e.writer_buckets for e in entries}
        await self._take([(e, range(e.writer_buckets)) for e in entries])
        grown = [
            (e, range(taken[(e.org, e.namespace)], e.writer_buckets))
            for e in await _again(entries)
            if e.writer_buckets > taken[(e.org, e.namespace)]
        ]
        await self._take(grown)

    async def _take(self, wanted: Sequence[tuple[Entry, range]]) -> None:
        async def one(e: Entry, buckets: range) -> None:
            stack = self.held.setdefault((e.org, e.namespace), contextlib.AsyncExitStack())
            leases = content_writer.operation_leases(e.org, e.namespace, buckets, entry=e)
            await stack.enter_async_context(leases)

        found = await asyncio.gather(*(one(e, b) for e, b in wanted), return_exceptions=True)
        failed = [f for f in found if isinstance(f, BaseException)]
        if failed:
            raise failed[0]

    async def hand_back(self, e: Entry) -> None:
        stack = self.held.pop((e.org, e.namespace), None)
        if stack is not None:
            await stack.aclose()

    async def close(self) -> None:
        for stack in self.held.values():
            await stack.aclose()
        self.held.clear()


async def _again(entries: Sequence[Entry]) -> list[Entry]:
    """`entries`' directory rows read again, those still `restoring`."""
    keys = {(e.org, e.namespace) for e in entries}
    shards = {r.shard for e in entries for r in e.shards}
    found: dict[tuple[str, str], Entry] = {}
    for shard_id in sorted(shards):
        for e in await _on(shard_id):
            if (e.org, e.namespace) in keys and e.state == "restoring":
                found[(e.org, e.namespace)] = e
    return list(found.values())


# -- step 3: one namespace back -----------------------------------------------------------


@dataclass
class _Replayed:
    """What a namespace's replay did: the logged batches it replayed, those among them
    whose outcome no record named, and the rows it inserted; each bucket's epoch from now
    on, above every head of it on the shard; the versions a replayed head moved to another
    group or made live again, which are coded again (`content_replay.recoded`)."""

    batches: int = 0
    unknown: int = 0
    rows: int = 0
    epochs: dict[int, int] = field(default_factory=dict)
    recoded: set[tuple[bytes, int]] = field(default_factory=set)


async def _insert_missing(
    c: ch.ContentShardClient,
    entry: Entry,
    found: Sequence[content_replay.Batch],
    tables: Collection[str] = cb.INSERT_ORDER,
) -> int:
    """Insert what the shard lacks of the batches `found`, table by table in a batch's
    order (`content_replay.missing`), of `tables` alone. The rows inserted."""
    inserted = 0
    for name in cb.INSERT_ORDER:
        table = content_replay.TABLES.get(name) if name in tables else None
        if table is None:
            continue
        rows, leads = await _off_loop(_candidates, table, found)
        if not rows:
            continue
        present: set[str] = set()
        if leads:
            present = await store.present(c, table, entry.org_id, entry.ns_id, leads)
        for group in await _off_loop(_missing, table, rows, present):
            await shard_writes.insert(c, name, group)
            inserted += len(group)
    return inserted


def _candidates(
    table: content_replay.Table, found: Sequence[content_replay.Batch]
) -> tuple[list[Mapping[str, Any]], list[Any]]:
    """The rows of `table` in `found` a replay may insert (`content_replay.candidates`) and,
    on a KEY or HEAD table, the leads their presence read takes (`content_replay.leads`).
    Run on the replay thread."""
    rows = content_replay.candidates(table, found)
    if table.rule not in (content_replay.KEY, content_replay.HEAD):
        return rows, []
    return rows, content_replay.leads(table, rows)


def _missing(
    table: content_replay.Table, rows: Sequence[Mapping[str, Any]], present: set[str]
) -> list[Sequence[Mapping[str, Any]]]:
    """The inserts of the `rows` the restored `table` lacks (`content_replay.missing`), in
    groups that share their columns. Run on the replay thread."""
    return cb.same_columns(content_replay.missing(table, rows, present))


async def _erasures(org: str, since: datetime) -> list[content_replay.Erasure]:
    """The user erasures of `org` that may have run after `since`: not completed or failed
    before it. Each with its user's spellings as the erasure's step folds them."""
    from server.erasure.app.saga_steps import folded_spellings

    found = await store.erasures_since(ch.get_client(), org, since)
    spellings = {user: await folded_spellings(org, user) for user in {u for _, u in found}}
    return [
        content_replay.Erasure(erasure, user, frozenset({user.lower(), *spellings[user]}))
        for erasure, user in found
    ]


async def _logged(
    cell: ch.CHClient, entry: Entry, bucket: int, since: datetime, limit: int, max_bytes: int
) -> AsyncIterator[content_replay.Batch]:
    """Bucket `bucket`'s batches logged since `since`, in head order
    (`content_replay.Reader`), read up to `limit` log rows and `max_bytes` of payload at a
    time, each parsed only as it is taken, on the replay thread (`_off_loop`)."""
    reader = content_replay.Reader()
    after = None
    while page := await batch_logs.page(
        cell, entry.org_id, entry.ns_id, bucket, since, after, limit, max_bytes
    ):
        decided = reader.feed(page)
        while (b := await _off_loop(next, decided, None)) is not None:
            yield b
        after = page[-1]
    for b in await _off_loop(reader.end):
        yield b


async def _off_loop[T](step: Callable[..., T], *args: Any) -> T:
    """`step(*args)` on the replay thread, awaited. A cancelled awaiter leaves its step
    running there; what it makes belongs to the cancelled replay, which nothing reads
    again: a run started again reads the logs with a reader of its own."""
    return await asyncio.get_running_loop().run_in_executor(_REPLAYS, step, *args)


_NEVER: Final = datetime.min.replace(tzinfo=UTC)


async def _in_log_order(
    streams: Mapping[int, AsyncIterator[content_replay.Batch]],
) -> AsyncIterator[tuple[int, content_replay.Batch]]:
    """Every bucket's batches of `streams` in one order, by when each was logged, a
    bucket's own in head order: each sorts at the latest log time of its bucket so far, as
    a holder whose clock is behind the one before it still logged after it. So a key
    logged by two buckets, as a document's rows are across a change of bucket count, goes
    in at its newest last."""
    heap: list[tuple[datetime, int, int, content_replay.Batch]] = []
    latest: dict[int, datetime] = {}
    order = 0

    async def push(bucket: int) -> None:
        nonlocal order
        b = await anext(streams[bucket], None)
        if b is None:
            return
        latest[bucket] = max(latest.get(bucket, _NEVER), b.written_at or _NEVER)
        order += 1
        heapq.heappush(heap, (latest[bucket], bucket, order, b))

    for bucket in streams:
        await push(bucket)
    while heap:
        _, bucket, _, b = heapq.heappop(heap)
        yield bucket, b
        await push(bucket)


async def _since(run: Run, entry: Entry, lost: int) -> datetime:
    """When a replay of `entry` onto what the run restores of shard `lost` reads the batch
    logs from: an hour before the run's backup started, or, if earlier, an hour before the
    flip of a move off `lost` that was set back and that ended after that point or has not
    ended yet (`content_moves.set_back_flip`). Such a backup can hold the source copy as the
    flip left it, without what was written on the move's target since. A split that has only
    flipped was not set back: the backup holds its kept buckets as written."""
    since = run.backup_started_at - LOG_MARGIN
    placed = entry.shard_ids()
    flipped = await content_moves.set_back_flip(lost, entry.org, entry.ns_id, since, placed)
    return since if flipped is None else min(since, flipped - LOG_MARGIN)


async def _replay(
    c: ch.ContentShardClient, entry: Entry, buckets: Sequence[int], since: datetime
) -> _Replayed:
    """Replay `buckets`' batch logs since `since` (`_since`), and write over each bucket's
    batches of unknown outcome what a later user erasure would have, in the epoch its next
    holder starts above. The buckets share `content_restore_page_rows` log rows and
    `content_restore_page_bytes` of payload a read, and the batches go in a page at a time,
    once their logged payloads reach `content_restore_page_bytes`. Only the head rows of the
    batches of unknown outcome are kept past their page."""
    cell = ch.get_client()
    cap = settings.content_restore_page_bytes
    share = max(1, len(buckets))
    rows, size = max(1, settings.content_restore_page_rows // share), max(1, cap // share)
    streams = {b: _logged(cell, entry, b, since, rows, size) for b in buckets}
    out = _Replayed()
    tops = dict.fromkeys(buckets, 0)
    unknown: dict[int, list[content_replay.Batch]] = defaultdict(list)
    page: list[content_replay.Batch] = []
    filled = 0
    async for bucket, batch in _in_log_order(streams):
        tops[bucket] = max(tops[bucket], content_replay.top_epoch([batch]))
        if not batch.recorded:
            heads = {"heads": batch.rows.get("heads", [])}
            unknown[bucket].append(dataclasses.replace(batch, rows=heads))
        page.append(batch)
        filled += batch.size
        if filled >= cap:
            await _insert_page(c, entry, page, out)
            page, filled = [], 0
    await _insert_page(c, entry, page, out)
    for bucket in buckets:
        held = await shard_writes.epochs(c, entry.org_id, entry.ns_id, bucket)
        out.epochs[bucket] = max(held.top, tops[bucket]) + 1
        out.rows += await _end_erased(c, entry, unknown[bucket], out.epochs[bucket])
    return out


@dataclass
class Logged:
    """What a move's replay of the postings and pairs found: the rows it inserted, and the
    versions whose logged heads moved them to another group or made them live again
    (`content_replay.recoded`), judged against every head the shard then holds of their
    documents."""

    postings: int = 0
    recoded: set[tuple[bytes, int]] = field(default_factory=set)


async def replay_postings(
    c: ch.ContentShardClient,
    entry: Entry,
    since: datetime,
    before_page: Callable[[], Awaitable[None]],
    buckets: Collection[int],
    *,
    recode: bool = False,
) -> Logged:
    """Insert the `postings` and `pair_postings` rows of the documents in `entry`'s writer
    `buckets` that those buckets logged since `since` and the shard behind `c` lacks, a page
    of `content_restore_page_bytes` of logged payload at a time, `before_page` awaited ahead
    of each page's inserts: a move's copy of the rows written after its whole copy of them
    (`content_move`). With `recode`, the versions the logged heads `recoded` too,
    which a split codes again on its target: a whole move copies its code rows."""
    cell = ch.get_client()
    cap = settings.content_restore_page_bytes
    out = Logged()

    async def insert(page: Sequence[content_replay.Batch]) -> None:
        await before_page()
        out.postings += await _insert_missing(c, entry, page, POSTING_TABLES)
        if recode:
            out.recoded |= await _recoded(c, entry, page)

    for bucket in buckets:
        page: list[content_replay.Batch] = []
        filled = 0
        logged = _logged(cell, entry, bucket, since, settings.content_restore_page_rows, cap)
        async for batch in logged:
            batch = await _off_loop(_in_buckets, batch, entry.writer_buckets, buckets)
            page.append(batch)
            filled += batch.size
            if filled >= cap:
                await insert(page)
                page, filled = [], 0
        if page:
            await insert(page)
    return out


def _in_buckets(
    batch: content_replay.Batch, writer_buckets: int, buckets: Collection[int]
) -> content_replay.Batch:
    """`batch`'s postings, pairs and heads of the documents in `buckets` of
    `writer_buckets` alone. A bucket's log from before a change of bucket count holds
    documents of other buckets now, which a move's target does not take. Run on the replay
    thread."""

    def kept(row: Mapping[str, Any]) -> bool:
        key = row["doc_key8"].to_bytes(8, "big") if "doc_key8" in row else bytes(row["doc_key"])
        return content_directory.doc_bucket(key, writer_buckets) in buckets

    names = (*POSTING_TABLES, "heads")
    rows = {name: [r for r in batch.rows.get(name, ()) if kept(r)] for name in names}
    return dataclasses.replace(batch, rows=rows)


async def _insert_page(
    c: ch.ContentShardClient, entry: Entry, page: Sequence[content_replay.Batch], out: _Replayed
) -> None:
    """Insert what the shard lacks of `page`, then add the versions its heads moved to
    another group or made live again, judged against every head the shard then holds of
    their documents: the backup's and those replayed so far."""
    if not page:
        return
    out.rows += await _insert_missing(c, entry, page)
    out.batches += len(page)
    out.unknown += sum(not b.recorded for b in page)
    out.recoded |= await _recoded(c, entry, page)


async def _recoded(
    c: ch.ContentShardClient, entry: Entry, page: Sequence[content_replay.Batch]
) -> set[tuple[bytes, int]]:
    """The versions the heads of `page` moved to another group or made live again
    (`content_replay.recoded`), judged against every head the shard holds of their
    documents."""
    docs = {
        bytes(r["doc_key"]) for b in page for r in b.rows.get("heads", ()) if r["state"] == "live"
    }
    if not docs:
        return set()
    heads = await shard_writes.head_rows_of(c, entry.org_id, entry.ns_id, sorted(docs))
    return content_replay.recoded(page, heads)


async def _end_erased(
    c: ch.ContentShardClient, entry: Entry, unknown: Sequence[content_replay.Batch], epoch: int
) -> int:
    """The heads a user erasure would have written over the batches `unknown` of one
    bucket, whose outcome no record names, at the first head version of `epoch`. The
    erasures read are those not completed or failed before the earliest of them was logged,
    less the margin of the writers' clocks against the service's, which `completed_at` is
    on. As the erasure's step, the run skips a document an active hold names and writes a
    `hold_waits` row per hold and erasure, which the release leg runs; holds that cannot be
    read fail the run, which runs again. The rows inserted."""
    logged = content_replay.unknown_since(unknown)
    if logged is None:
        return 0
    erasures = await _erasures(entry.org, logged - LOG_MARGIN)
    version = cb.head_version(epoch, 0)
    ended = content_replay.erasure_heads(unknown, erasures, version)
    if not ended:
        return 0
    holds = await content_holds.read(entry)
    docs = {bytes(head["doc_key"]) for head, _ in ended}
    named = await shard_holds.named(c, entry.org_id, entry.ns_id, holds.shard, docs)
    heads: list[dict[str, Any]] = []
    waits: list[dict[str, Any]] = []
    for head, by in ended:
        doc = bytes(head["doc_key"])
        if doc not in named:
            heads.append(head)
            continue
        waits += [
            content_holds.wait_row(entry, hold, e.id, doc, e.user, done=False)
            for hold in named[doc]
            for e in by
        ]
    batch = content_replay.Batch(version, {"hold_waits": waits, "heads": heads})
    return await _insert_missing(c, entry, [batch])


async def _next_epochs(c: ch.ContentShardClient, entry: Entry, replayed: _Replayed) -> None:
    """A `writer_epochs` row of each replayed bucket at its epoch from `_replay`, so its
    next holder's heads sort above every head the shard holds of the namespace."""
    rows = [
        {
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "org": entry.org,
            "namespace": entry.namespace,
            "writer_bucket": bucket,
            "epoch": epoch,
        }
        for bucket, epoch in sorted(replayed.epochs.items())
    ]
    await shard_writes.insert(c, "writer_epochs", rows)


async def _code_again(
    c: ch.ContentShardClient,
    entry: Entry,
    again: Mapping[tuple[bytes, int], bytes],
    *,
    before_insert: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Code each version of `again` from its stored vectors under the group it names, in
    its writer bucket's index for that group, as the writer codes a narrowing, awaiting
    `before_insert` ahead of each insert. The rows inserted."""
    by_bucket: dict[int, dict[tuple[bytes, int], bytes]] = defaultdict(dict)
    for version, group in again.items():
        by_bucket[content_directory.doc_bucket(version[0], entry.writer_buckets)][version] = group
    lists = content_vectors.SliceLists()
    inserted = 0
    for bucket, groups in sorted(by_bucket.items()):
        index = await access_groups.stored_indexes(
            c, entry.org_id, entry.ns_id, bucket, set(groups.values())
        )
        interned = {
            "access_groups": [{"access_group": g, "group_index": i} for g, i in index.items()]
        }
        coded = await content_vectors.to_code(
            c, entry.org_id, entry.ns_id, entry.models, interned, groups.keys(), groups
        )
        rows = await content_vectors.code_rows(lists, c, entry.org_id, entry.ns_id, coded)
        if before_insert is not None:
            await before_insert()
        await shard_writes.insert(c, "vector_codes", rows)
        inserted += len(rows)
    return inserted


async def code_recoded(
    c: ch.ContentShardClient,
    entry: Entry,
    recoded: Collection[tuple[bytes, int]],
    *,
    before_insert: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Code each version of `recoded` whose newest head is still live again under the group
    it names (`content_replay.coded_again`), awaiting `before_insert` ahead of each insert.
    The rows inserted."""
    if not recoded:
        return 0
    docs = sorted({doc for doc, _ in recoded})
    heads = await shard_writes.head_rows_of(c, entry.org_id, entry.ns_id, docs)
    again = content_replay.coded_again(recoded, heads)
    return await _code_again(c, entry, again, before_insert=before_insert)


async def spaces_whole(
    c: ch.ContentShardClient, entry: Entry, recoded: Collection[tuple[bytes, int]] = ()
) -> None:
    """The namespace's spaces as a writer leaves them: the newest complete generation kept
    (`vector_training.keep_complete`), each version of `recoded` whose newest head is still
    live coded again under the group it names, every vector left without a code row coded
    (`vector_training.cover`), and every bitmap row rebuilt with its count of code rows."""
    await vector_training.keep_complete(c, entry)
    await code_recoded(c, entry, recoded)
    await vector_training.cover(c, entry)
    indexes = await store.group_indexes(c, entry.org_id, entry.ns_id)
    await vector_codes.rebuild_bitmaps(c, entry.org_id, entry.ns_id, indexes)


async def settle_queue(c: ch.ContentShardClient, entry: Entry) -> None:
    """Delete the namespace's queue rows the drain has nothing to send for: their version is
    not live, or their chunk has a vector or a parked row under their model. The replay puts
    back the queue rows the drain deleted since the backup, as the drain's deletes are not
    logged, and a backup copies `embed_queue` and `vectors` at different times; the drain
    would embed such a chunk again, or take its count off below the exact read
    `count_unembedded` moves it to. Read `content_restore_queue_page_rows` rows at a
    time."""
    after = None
    rows = settings.content_restore_queue_page_rows
    while page := await store.queue_page(c, entry.org_id, entry.ns_id, after, rows):
        settled = [row for row, done in page if done]
        await embed_queue.settle(c, entry.org_id, entry.ns_id, settled)
        after = page[-1][0]


async def count_unembedded(c: ch.ContentShardClient, entry: Entry) -> None:
    """Move the namespace's `metering` count of chunks without a vector under each model
    it queues under to an exact read of its chunks, as a change of model does: the batch
    logs' deltas are not replayed (`content_replay.NOT_REPLAYED`)."""
    for model in model_switch.queued_models(entry):
        # One model on both sides: `unembedded` counts its live chunks without a vector.
        found = await vector_store.backfill(c, entry.org_id, entry.ns_id, model, model)
        delta = found.unembedded - found.counted_unembedded
        if delta:
            await vector_store.count_unembedded(
                c, entry.org_id, entry.ns_id, model, delta, org=entry.org, namespace=entry.namespace
            )


async def _count_documents(c: ch.ContentShardClient, run: Run, entry: Entry) -> None:
    """Move the namespace's running count of live documents to an exact read of its heads,
    as the daily recount does: the batch logs' deltas are not replayed
    (`content_replay.NOT_REPLAYED`), and the run holds its writer leases, so no batch moves
    the count meanwhile."""
    found = await content_postings.documents(c, entry.org_id, entry.ns_id)
    delta = found.found - found.counted
    if delta:
        o, n = entry.org_id, entry.ns_id
        row = metering_store.count_row(o, n, entry.org, entry.namespace, cm.DOCUMENTS, delta)
        token = f"metering:restore:{run.run_id}:{o}:{n}:{cm.DOCUMENTS}:{delta}"
        await metering_store.insert(c, [row], token)


async def _bring_back(
    c: ch.ContentShardClient,
    run: Run,
    entry: Entry,
    leases: _Leases,
    report: Report,
    *,
    lost: int,
    into: int,
    slots: asyncio.Semaphore,
    set_back: bool = False,
) -> None:
    """Replay `entry`'s buckets on shard `lost` onto shard `into` (behind `c`), make its
    derived rows whole, and set it `active` on `into`, two generations above the one it was
    restored at: its fence took the one above. Its steps hold a slot of `slots`, the bound
    the run's namespaces share, but for its recount, whose plan and ranges take a slot each
    (`content_recount.recount_now`). The recount comes after the bitmaps are rebuilt, since
    it reads which chunks the namespace-wide bitmap holds. A `set_back` places the namespace
    on its source copy only while the source serves and no whole restore of it runs
    (`content_directory.check_set_back`)."""
    buckets = [b for r in entry.shards if r.shard == lost for b in range(r.first, r.last + 1)]
    async with slots:
        replayed = await _replay(c, entry, buckets, await _since(run, entry, lost))
        await _next_epochs(c, entry, replayed)
        replayed.rows += await content_holds.rule_after_restore(c, entry, buckets)
        await store.drop_below_purged(c, entry.org_id, entry.ns_id)
        await content_masking.start_over(c, [entry])
        await mirrors.stale_listings(entry.org, [entry.namespace])
        await permission_feeds.mark_restored(entry.org, [entry.namespace], datetime.now(UTC))
        await spaces_whole(c, entry, replayed.recoded)
    # Not under the namespace's slot: its ranges would wait for the slot it holds.
    await content_recount.recount_now(c, entry.org_id, entry.ns_id, str(run.run_id), slots)
    async with slots:
        await settle_queue(c, entry)
        await count_unembedded(c, entry)
        await _count_documents(c, run, entry)
        await content_term_stats.refresh_namespace(c, entry, into, replaced=lost)
        generation = entry.generation + 2
        serving = content_placement.placed_row(entry, "active", generation)
        for shard_id in sorted({into if r.shard == lost else r.shard for r in entry.shards}):
            client = c if shard_id == into else await content_directory.writer_client(shard_id)
            await content_placement.insert(client, [serving])
        async with content_directory.writing() as w:
            if set_back:
                # The namespace's row before the source's registry row, the order
                # `_set_back` and the drop's claim take them in.
                await content_directory.lock_namespace(w.conn, entry.org, entry.namespace)
                await content_directory.check_set_back(w.conn, into)
            await content_directory.end_restore(w, entry, generation, lost=lost, into=into)
    await leases.hand_back(entry)
    report.namespaces += 1
    report.batches += replayed.batches
    report.unknown += replayed.unknown
    report.rows += replayed.rows


async def _bring_back_all(
    c: ch.ContentShardClient,
    run: Run,
    entries: Sequence[Entry],
    leases: _Leases,
    report: Report,
    *,
    lost: int,
    into: int,
) -> None:
    """Each of `entries` brought back, smallest first, several at once but no more than the
    statement bound nor `pg_pool_max_size`: their steps and their recounts' statements share
    one bound of `content_recount.now_concurrency()` at a time (`_bring_back`), and each
    serves once its own steps end. One that fails is logged as it fails while the others go
    on, and stays `restoring` if it failed before it was set `active`; the error of the
    smallest one that failed is raised once every namespace has ended."""
    sizes = await store.sizes(c, {(e.org_id, e.ns_id) for e in entries})
    ordered = sorted(entries, key=lambda e: (sizes.get((e.org_id, e.ns_id), 0), e.ns_id))
    at_once = content_recount.now_concurrency()
    slots = asyncio.Semaphore(at_once)

    async def back(entry: Entry) -> None:
        try:
            await _bring_back(c, run, entry, leases, report, lost=lost, into=into, slots=slots)
        except Exception as e:
            # Logged as it fails: the run raises it only once the others have ended.
            log.warning("content restore: %s failed: %s", entry.quoted(), e)
            raise

    # No more namespaces under way than slots, nor than the Postgres pool: each runs its
    # Postgres statements one at a time, and past the pool one could wait out the statement
    # timeout for a connection and fail its namespace. A freed slot goes to the longest
    # waiter, so a namespace's next step can wait behind every range another has queued.
    under_way = min(at_once, settings.pg_pool_max_size)
    found = await bounded_gather(under_way, (back(e) for e in ordered), return_exceptions=True)
    failed = [f for f in found if isinstance(f, BaseException)]
    if failed:
        raise failed[0]


# -- a move's target ----------------------------------------------------------------------


async def set_back(shard_id: int, org: str = "") -> int:
    """Set each namespace a flipped move put on shard `shard_id` (of `org` alone when
    named) back on its source copy, which the move drops only once a backup of the shard
    holds what it copied: no backup or batch log of the shard holds the copied rows
    before then. The namespace is `restoring` meanwhile, its source copy fenced, the batch
    logs its writer buckets wrote since an hour before the flip replayed there, and its
    derived rows made whole, as a restore brings a namespace back (`_bring_back`); its rows
    on the shard turn `dropping` where its service answers, and its move ends `reverted`,
    so a move started again copies it afresh. A split's source copy is the source shard's
    `active` one, which serves the buckets the split left there, and its moved buckets join
    them again. A namespace whose drop the move's run claimed is left to the restore: its
    backup started after the flip (`content_moves.check_backup`), so it holds the
    namespace. Where a whole restore of the source is unfinished before the set-back reads
    the source, the move ends `source_lost` instead, as that restore keeps no copy of a
    namespace the directory places elsewhere, and the run keeps the namespace on the shard
    (`_sole_copies`); nothing is read from the source then, whose service may be gone.
    Where the source does not answer its read, ShardRefused with the error, naming the
    source's whole restore; any other error of the read fails the run as it is. Once the
    set-back started, ShardRefused while the source shard is not `active`, or once a whole
    restore of it wrote its run row (`content_directory.check_set_back`). The namespaces
    set back."""
    done = 0
    for move in await content_moves.flipped_onto(shard_id):
        if (not org or move.org == org) and await _set_back(move):
            done += 1
    return done


async def _sole_copies(shard_id: int, org: str, started: datetime) -> dict[int, str]:
    """The namespaces on shard `shard_id` (of `org` alone when named) a move put there after
    `started`, when a run's backup started, whose source copy a whole restore of the source
    did not keep, each `org/namespace` by its ns id: the shard holds the only live copy of
    what the move copied (`content_moves.source_lost_onto`). Read once the run's set-back is
    done."""
    moves = await content_moves.source_lost_onto(shard_id, org, started)
    return {m.ns_id: f"{m.org}/{m.namespace}" for m in moves}


async def _set_back(move: content_moves.Move) -> bool:
    [source] = move.source_shards()
    found = await content_directory.org_entries(move.org, [move.namespace])
    if not found or found[0].ns_id != move.ns_id:
        # An erasure gave the name a fresh id after the flip, and dropped both copies. It
        # ended the move too, unless it ran on an older build
        # (docs/architecture/rolling-upgrades.md, rule 1434); or an org deletion deleted the
        # move, then the row.
        await _end(move, "dropped")
        return False
    entry = found[0]
    if move.target not in entry.shard_ids():
        # Placed back by an earlier attempt.
        await _end(move, "reverted")
        return True
    flipped = move.flipped_at
    if flipped is None:
        return False
    async with pg.transaction() as conn:
        # Before the source is read: a whole restore of it usually runs because its service
        # is gone. That restore keeps no copy of a namespace the directory places elsewhere,
        # so the target holds the only live copy, as it does once that restore ends the move
        # (`content_moves.end_from`).
        await content_directory.lock_namespace(conn, entry.org, entry.namespace)
        if not await content_moves.unclaimed(conn, move):
            return False
        if await content_directory.restore_runs_on(conn, source, ""):
            await content_moves.finish(move, "source_lost", conn=conn)
            return False
    try:
        c = await content_directory.writer_client(source)
        placed = (await content_placement.rows(c, entry.org_id, [entry.ns_id])).get(entry.ns_id)
    except Exception as e:
        # Only a source that does not answer is refused: any other failure, an error it
        # answered or a registry endpoint that is not host:port, does not show it lost, and
        # fails the run as it is.
        cause = ch_errors.shard_cause(e)
        if not ch_errors.no_answer(cause):
            raise
        # A whole restore of a lost source ends the move once its run row is written. It
        # restores into another warehouse, as the lost one's does not answer either
        # (`_check_target`).
        raise ShardRefused(
            f"shard {source}, the source of the move of {move.quoted()}, does not answer "
            f"({cause}): run this restore again once it answers, or, if its service is lost, "
            "once a whole restore of it has started (`loom content restore --shard "
            f"{source} --warehouse <another warehouse> --apply`, with --writer to register "
            "that warehouse and, on ClickHouse Cloud, --backup; "
            "docs/architecture/content-shards.md#restore)"
        ) from e
    # A split's source serves the buckets it kept `active`, as a whole move's does where
    # the flip's `draining` row did not land.
    if placed is None or placed.state in ("dropping", "dropped"):
        return False
    async with content_directory.writing() as w:
        # The move's run claims the drop under the same lock while the row serves from the
        # target (`content_move._claim_drop`): a claim that came first leaves the namespace
        # to the restore, whose backup holds it; else the row turns `restoring` here, and no
        # claim comes after. Where a whole restore of the source wrote its run row since the
        # read above, the set-back refuses here, and this restore run again ends the move.
        await content_directory.lock_namespace(w.conn, entry.org, entry.namespace)
        if not await content_moves.unclaimed(w.conn, move):
            return False
        await content_directory.check_set_back(w.conn, source)
        started = await content_directory.start_restore(w, entry)
    if started is None:
        return False
    # The run of a restore, in memory: its replay starts an hour before the flip.
    run = Run(move.org, move.move_id, move.target, "restored", flipped, "", flipped)
    leases = _Leases()
    try:
        await leases.take([started])
        # `active` where the flip's `draining` row did not land, or a split's source;
        # `restoring` where an earlier attempt fenced it; and `active` two generations up
        # where one placed it back and failed before the directory did: a fence one up lands
        # below that row and changes nothing, as a head insert is guarded at the
        # directory's generation.
        if placed.state != "restoring":
            await _fence(c, [started])
        report = Report(str(move.move_id), move.target, source)
        slots = asyncio.Semaphore(content_recount.now_concurrency())
        await _bring_back(
            c,
            run,
            started,
            leases,
            report,
            lost=move.target,
            into=source,
            slots=slots,
            set_back=True,
        )
    finally:
        await leases.close()
    try:
        target = await content_directory.writer_client(move.target)
        dropping = content_placement.placed_row(started, "dropping", started.generation + 2)
        await content_placement.insert(target, [dropping])
    except Exception as e:  # noqa: BLE001 — a lost service serves nothing; a restore drops it
        log.warning("content restore: moved copy on shard %d not marked: %s", move.target, e)
    await _end(move, "reverted")
    return True


async def _end(move: content_moves.Move, step: str) -> None:
    """End `move` at `step`, `reverted` once the namespace serves from its source copy
    again, or `dropped` once an erasure gave it a fresh id. The set-back holds no lock here,
    so an erasure may have ended the move `dropped` already (`content_moves.end_renumbered`),
    or an org deletion deleted it."""
    with contextlib.suppress(content_moves.MoveEnded):
        await content_moves.finish(move, step)


# -- a whole shard ------------------------------------------------------------------------


async def register_warehouse(name: str, writer: str, search: str, cloud_service: str) -> None:
    """Warehouse `name` registered with its writer service, its search service (the
    writer's when ''), and the ClickHouse Cloud service whose backups hold it, unless it is
    registered already: the new service a Cloud shard's restore goes into."""
    if name in (await content_directory.registry()).warehouses:
        return
    async with content_directory.writing() as w:
        await content_directory.register_warehouse(
            w, name, writer, search or writer, cloud_service=cloud_service
        )


async def restore_shard(
    shard_id: int,
    warehouse: str = "",
    *,
    database: str = "",
    backup: str = "",
    base: Base | None = None,
) -> Report:
    """Restore shard `shard_id` whole into database `database` of registered warehouse
    `warehouse`, from backup `backup`, and point its namespaces there. On a Cloud warehouse
    `warehouse` is the new service the operator restored the service backup `backup`
    into, and `database` can only be the lost shard's; otherwise the run restores the
    newest complete backup by default into `<database>_r<shard>` of `warehouse`, the lost
    shard's own by default. A run started again restores into the shard it registered, from
    the source it started from (`_check_resumed`). On a shard such a run replaced, only that
    run's last step runs again (`_drop_lost`). Each flipped move off the shard ends with it,
    `dropped` where its drop was claimed and `source_lost` where not
    (`content_moves.end_from`): the restore deletes what the backup held of such a
    namespace, which serves from the move's target. Each move onto the shard whose drop was
    claimed goes on from the shard the run restores into, and the report names its
    namespace, but one whose namespace an older build's erasure renumbered since the claim
    ends `dropped` (`content_moves.retarget`). With `base`, the new shard is a database of
    `warehouse` that the base's copy fills, on any warehouse (`_copy_base`)."""
    ch.set_query_tag("content_restore")
    lost = await content_directory.get_shard(shard_id)
    run = await store.open_run(shard_id, "")
    if _end_only(lost, run, warehouse=warehouse, database=database, backup=backup):
        target = (await store.restores()).replaced.get(shard_id, 0)
        return Report("", shard_id, target, left_over=await _drop_lost(lost))
    if run is not None:
        _check_resumed(run, backup, base)
    warehouse, database = await _target_of(run, lost, warehouse, database, copied=bool(base))
    if run is None or not run.target:
        await _check_target(lost, warehouse, database, copied=bool(base))
    if run is None:
        _check_states(await _on(shard_id))
        name, started = (BASE_NAME, base.started_at) if base else await _backup_of(lost, backup)
        run = await store.start_run(shard_id, "", name, started)
    if not run.past("fenced"):
        # Before the namespaces are read: no namespace is placed on the shard after.
        async with content_directory.writing() as w:
            await content_directory.set_shard_state(w, shard_id, "closed")
    # After the run's row: no move flips onto the shard after (`flip_move`).
    report = Report(str(run.run_id), shard_id, set_back=await set_back(shard_id))
    # The lost shard held their only live copy: they come back as the backup and logs have
    # them.
    sole = await _sole_copies(shard_id, "", run.backup_started_at)
    report.sole_copies = sorted(sole.values())
    entries = await _start(await _on(shard_id), run)
    leases = _Leases()
    try:
        await leases.take(entries)
        if not run.past("fenced"):
            try:
                await _fence(await content_directory.writer_client(shard_id), entries)
            except Exception as e:  # noqa: BLE001 — a lost service takes no write either
                log.warning("content restore: shard %d not fenced: %s", shard_id, e)
            run = await store.finish(run, "fenced")
        if not run.past("restored") and base is not None:
            run = await _copy_base(run, lost, warehouse, database, base)
        elif not run.past("restored"):
            run = await _restore_database(run, lost, warehouse, database, report)
        c = await content_directory.writer_client(run.target)
        entries = await _again(entries)
        await _bring_back_all(c, run, entries, leases, report, lost=shard_id, into=run.target)
    finally:
        await leases.close()
    async with content_directory.writing() as w:
        await content_directory.set_shard_state(w, run.target, "active")
        await content_directory.set_shard_state(w, shard_id, content_directory.REPLACED)
        # The restore kept no source copy of a move off the shard: those moves end.
        await content_moves.end_from(w.conn, shard_id)
        # A move onto the shard whose drop was claimed drops its source copy from here on.
        await content_moves.retarget(w.conn, shard_id, run.target)
    # Read after the commit, so a run stopped after it and started again names them too.
    report.moves_to_finish = await _pointed(run.target, run.backup_started_at)
    report.left_over = await _drop_lost(lost)
    await store.finish(run, "done")
    report.target = run.target
    return report


async def _drop_lost(lost: Shard, *, remove: bool = True) -> str:
    """Remove what the replaced shard `lost`'s database holds where its service still
    answers, as a move drops its source copy: no erasure, org deletion or pass reaches a
    replaced shard, so its rows would outlive them (`leftover`). Returns what is left with
    what removes it, which a run (`remove` set) also logs:

    - '' when the database holds nothing of this cell, or the run removed it;
    - all of it on a dry run;
    - all of it where its `placement` table was not read: whether another cell's
      namespaces serve from it is then not known, so the run keeps it;
    - the error, where its service did not answer.
    """
    try:
        left = await leftover(lost)
        if left is None:
            return ""
        if remove and not left.unread:
            await left.remove()
            if left.shared:
                log.warning(
                    "content restore: database %s of replaced shard %d on warehouse %s "
                    "kept: another cell's namespaces serve from it; this cell's rows there "
                    "are deleted",
                    lost.database,
                    lost.shard,
                    lost.warehouse,
                )
            return ""
        text = left.describe()
    except Exception as e:  # noqa: BLE001 — a lost service need not answer; the run ends
        text = (
            f"database {lost.database} of replaced content shard {lost.shard} on warehouse "
            f"{lost.warehouse} not read or removed ({e}): `loom doctor` names what is left "
            "once its service answers"
        )
    if remove:
        log.warning("content restore: %s", text)
    return text


@dataclass(frozen=True)
class Leftover:
    """What the database of a shard a whole shard's restore replaced still holds on its
    service: all of it, or, where another cell's namespaces serve from it (`shared`), the
    rows of this cell's namespaces whose `placement` rows are not `dropped` (`ours`). Where
    its `placement` table was not read (`unread`, the error), whether another cell's
    namespaces serve from it is not known, and nothing removes it."""

    shard: Shard
    admin: ch.ContentShardClient
    shared: bool
    ours: list[content_placement.Placed]
    unread: str = ""

    def describe(self) -> str:
        """What is left, and what removes it, for `loom doctor` and the run's report."""
        where = (
            f"warehouse {self.shard.warehouse} still holds database {self.shard.database} of "
            f"replaced content shard {self.shard.shard}"
        )
        if self.unread:
            return (
                f"{where}, whose placement table was not read ({self.unread}): once no other "
                f"cell's namespaces serve from it, run {store.drop_sql(self.shard.database)} "
                "on its writer service"
            )
        again = f"`loom content restore --shard {self.shard.shard} --apply`"
        if not self.shared:
            return f"{where}: {again} drops it"
        pairs = ", ".join(f"({p.org_id}, {p.ns_id})" for p in self.ours)
        return (
            f"{where}, with this cell's (org_id, ns_id) {pairs} beside another cell's "
            f"namespaces: {again} deletes their rows there"
        )

    async def remove(self) -> None:
        """Drop the database, or, where shared, delete this cell's rows from it and set
        their `placement` rows `dropped`: the namespaces serve elsewhere, and keep their
        batch logs, term statistics and leases."""
        if not self.shared:
            await store.drop_database(self.admin, self.shard.database)
            return
        c = await content_directory.warehouse_client(self.shard.warehouse, self.shard.database)
        pairs = {(p.org_id, p.ns_id) for p in self.ours}
        await store.delete_pairs(
            c, content_masking.DROPPED_TABLES, pairs, content_masking.PATCHED_TABLES
        )
        await content_masking.finish_drops(c, self.shard.shard, self.ours, cell_rows=False)


async def leftover(lost: Shard) -> Leftover | None:
    """What the replaced shard `lost`'s database still holds on its service (`Leftover`).
    None when the service no longer holds the database, when a shard that serves is
    registered in it (the target, or a later shard given the name its loss left free,
    reached through any warehouse row), or when another cell shares it and it holds no row
    of this cell. The databases are told apart by their UUIDs: a warehouse's name is not its
    service, and a `RESTORE` gives the database it creates a new UUID. Raises what an
    unanswering service raises."""
    admin = await content_directory.warehouse_client(lost.warehouse)
    held = await store.database_uuid(admin, lost.database)
    if held is None or held in await _serving_uuids(lost):
        return None
    try:
        c = await content_directory.warehouse_client(lost.warehouse, lost.database)
        placed = await content_placement.every(c)
    except Exception as e:  # noqa: BLE001 — a damaged database must still be reported
        return Leftover(lost, admin, False, [], unread=str(e))
    live = [p for p in placed if p.state != "dropped"]
    shared = any(p.cell != settings.cell_number for p in live)
    ours = [p for p in live if p.cell == settings.cell_number]
    if shared and not ours:
        return None
    return Leftover(lost, admin, shared, ours)


async def _serving_uuids(lost: Shard) -> set[str]:
    """The UUIDs of the databases of `lost`'s name that a shard other than `lost` and not
    `replaced` is registered in, each read through its own warehouse: such a database is
    that shard's, whichever service it is on."""
    registry = await content_directory.registry()
    found: set[str] = set()
    for s in registry.shards.values():
        if s.shard == lost.shard or s.state == content_directory.REPLACED:
            continue
        if s.database != lost.database:
            continue
        admin = await content_directory.warehouse_client(s.warehouse)
        uuid = await store.database_uuid(admin, s.database)
        if uuid is not None:
            found.add(uuid)
    return found


async def _target_of(
    run: Run | None, lost: Shard, warehouse: str, database: str, *, copied: bool = False
) -> tuple[str, str]:
    """The warehouse and database a whole shard's run restores into: those of the shard an
    earlier attempt registered, which a `warehouse` or `database` naming another refuses;
    else those given, by default the lost shard's warehouse and `<database>_r<shard>`. On
    Cloud the restored service holds every database under its old name, so the database is
    the lost shard's and another is refused: the run drops the lost warehouse's other
    shards' databases there. A `copied` run's database is a new one on any warehouse, as
    off Cloud."""
    if run is not None and run.target:
        target = await content_directory.get_shard(run.target)
        if warehouse not in ("", target.warehouse) or database not in ("", target.database):
            raise ShardRefused(
                f"this restore registered shard {target.shard} in {target.warehouse}."
                f"{target.database}: run it again without another --warehouse or --database"
            )
        return target.warehouse, target.database
    old = await content_directory.get_warehouse(lost.warehouse)
    if not old.cloud_service or copied:
        return warehouse or lost.warehouse, database or f"{lost.database}_r{lost.shard}"
    if database not in ("", lost.database):
        raise ShardRefused(
            f"the restored service holds shard {lost.shard} in its own database "
            f"{lost.database}: run it again without --database"
        )
    return warehouse or lost.warehouse, lost.database


async def _check_target(
    lost: Shard, warehouse: str, database: str, *, copied: bool = False
) -> None:
    """Refuse a whole shard's target before the run takes anything out of service. On
    ClickHouse Cloud, the operator's new service: a warehouse other than the lost one's,
    holding no registered shard, whose restore has brought `database`, the lost shard's
    (`_target_of`). Elsewhere, or for a `copied` run, a registered warehouse that does not
    hold `database` yet."""
    old = await content_directory.get_warehouse(lost.warehouse)
    admin = await content_directory.warehouse_client(warehouse)
    held = await store.databases(admin)
    if not old.cloud_service or copied:
        if database in held:
            raise ShardRefused(f"warehouse {warehouse} already holds database {database}")
        return
    if warehouse == old.name:
        raise ShardRefused(
            "a Cloud warehouse's shard restores into the new service its backup was restored "
            "into: name it with --warehouse"
        )
    registry = await content_directory.registry()
    if any(s.warehouse == warehouse for s in registry.shards.values()):
        raise ShardRefused(f"warehouse {warehouse} holds shards already: name the new service")
    if database not in held:
        raise ShardRefused(f"warehouse {warehouse} holds no database {database}")


async def _register(run: Run, lost: Shard, warehouse: str, database: str) -> Run:
    """The shard the run restores into, registered `closed` with the run's row naming it,
    so it takes no new namespace before the run ends."""
    async with content_directory.writing() as w:
        target = await content_directory.register_shard(
            w, lost.kind, lost.org, warehouse, database, lost.target_bytes
        )
        await content_directory.set_shard_state(w, target, "closed")
        return await store.set_target(w.conn, run, target)


async def _restore_database(
    run: Run, lost: Shard, warehouse: str, database: str, report: Report
) -> Run:
    """Step 2 of a whole shard: its rows on the new shard, migrated, the org lists' sets and
    org list rows of their orgs dropped, less the namespaces no directory row places on the
    lost one, and the rest fenced as on the lost shard."""
    old = await content_directory.get_warehouse(lost.warehouse)
    admin = await content_directory.warehouse_client(warehouse)
    if not run.target:
        run = await _register(run, lost, warehouse, database)
    if old.cloud_service:
        # The operator restored the lost service's backup into this warehouse's new
        # service: every database the service held came with it. A database a shard of
        # this warehouse is registered in stays.
        registry = await content_directory.registry()
        ours = {s.database for s in registry.shards.values() if s.warehouse == warehouse}
        held = await store.databases(admin)
        for s in registry.shards.values():
            if s.warehouse == old.name and s.database in held - ours:
                await store.drop_database(admin, s.database)
    else:
        # A copy an earlier attempt left is dropped and restored again.
        await store.drop_database(admin, database)
        source = _source(lost, run.backup)
        await store.restore_database(admin, lost.database, database, source, POLL_S)
    await content_migrate.apply_shard(run.target)
    c = await content_directory.writer_client(run.target)
    entries = await _on(lost.shard)
    kept = {(e.org_id, e.ns_id): e for e in entries}
    placed = await content_placement.every(c)
    for p in placed:
        if (p.org_id, p.ns_id) in kept:
            content_placement.check_target(kept[(p.org_id, p.ns_id)], p)
    # Before any other row of the copy changes, the org lists' sets of the orgs it restores
    # and of this cell's other orgs with a row here go, which waits out every writer and
    # search of the cell, then those orgs' org list rows on the copy and the restored
    # namespaces' on their other shards. A run started again on a copy it does not restore
    # again (a Cloud service's) reads no org of a row an earlier attempt turned `dropped`,
    # so this comes first.
    here = {
        p.org_id: p.org for p in placed if p.cell == settings.cell_number and p.state != "dropped"
    }
    orgs = {e.org_id: e.org for e in entries} | here
    restoring = [e for e in entries if e.state == "restoring"]
    await org_lists.after_shard_restore(orgs, c, lost.shard, restoring)
    report.dropped = await _keep_placed(c, lost.shard, placed, kept)
    await _drop_unowned(c, lost.shard, entries)
    # A backup taken while a move copied onto the lost shard holds rows of the namespace
    # and no `placement` row of it, whatever became of the move and its org since: the rows
    # of every id no `placement` row names go too, unless the namespace serves from here.
    tables = content_masking.DROPPED_TABLES
    unplaced = await store.held_pairs(c, tables)
    unplaced -= kept.keys() | {(p.org_id, p.ns_id) for p in placed}
    await store.delete_pairs(c, tables, unplaced, content_masking.PATCHED_TABLES)
    report.dropped += len(unplaced)
    # The backup's `placement` rows say `active`: until the namespace serves again, the
    # passes that read them leave it alone.
    await _fence(c, restoring)
    return await store.finish(run, "restored")


async def _copy_base(run: Run, lost: Shard, warehouse: str, database: str, base: Base) -> Run:
    """Step 2 of a whole shard from a base that is no backup: a new database of `warehouse`
    registered and migrated, the restored namespaces fenced there as on the lost shard, their
    orgs' org lists' sets dropped as after a restore, then the namespaces copied onto it by
    `base.copy`. A copy an earlier attempt left is dropped and made again."""
    if not run.target:
        run = await _register(run, lost, warehouse, database)
    admin = await content_directory.warehouse_client(warehouse)
    await store.drop_database(admin, database)
    await content_migrate.apply_shard(run.target)
    c = await content_directory.writer_client(run.target)
    restoring = [e for e in await _on(lost.shard) if e.state == "restoring"]
    await _fence(c, restoring)
    orgs = {e.org_id: e.org for e in restoring}
    await org_lists.after_shard_restore(orgs, c, lost.shard, restoring)
    await base.copy(run.target, restoring)
    return await store.finish(run, "restored")


async def _keep_placed(
    c: ch.ContentShardClient,
    lost: int,
    placed: Sequence[content_placement.Placed],
    kept: Collection[tuple[int, int]],
) -> int:
    """`placed` is the restored copy's `placement` rows, and `kept` the (org id, ns id) of
    the namespaces whose rows come back. Delete the rows of every other namespace from the
    copy behind `c`; its `placement` row stays, `dropped` with its names cleared. An id of
    this cell no directory row names any more (an erasure's old id, a deleted org's) also
    loses its batch logs, term statistics, org lists' records on shard `lost` and leases; an
    id a directory row places on another shard keeps them, and so does another cell's
    namespace, which that cell's directory still places on the lost shard. Returns how many
    namespaces it dropped."""
    # A `dropped` row's rows may be in the backup still: it copies the tables one at a time.
    gone = [p for p in placed if (p.org_id, p.ns_id) not in kept]
    if not gone:
        return 0
    pairs = {(p.org_id, p.ns_id) for p in gone}
    await store.delete_pairs(
        c, content_masking.DROPPED_TABLES, pairs, content_masking.PATCHED_TABLES
    )
    dropping = [p for p in gone if p.state != "dropped"]
    ours = [p for p in dropping if p.cell == settings.cell_number]
    async with pg.connection() as conn:
        named = await content_directory.named_ns_ids(conn, {p.ns_id for p in ours})
    forgotten = [p for p in ours if p.ns_id not in named]
    elsewhere = [p for p in dropping if p.cell != settings.cell_number or p.ns_id in named]
    if forgotten:
        await content_masking.finish_drops(c, lost, forgotten)
    if elsewhere:
        await content_masking.finish_drops(c, lost, elsewhere, cell_rows=False)
    return len(dropping)


async def _drop_unowned(c: ch.ContentShardClient, shard: int, entries: Sequence[Entry]) -> None:
    """Delete from the restored copy behind `c` the rows of each of `entries` spread over
    shards whose writer buckets another shard holds, originals first, as a split's drop
    deletes them (`content_moves.drop_blobs`, `drop_buckets`): a backup taken before a
    split's drop holds the moved buckets' rows, which no read serves and no later erasure of
    them reaches here. The run holds every lease of the namespace, so every original on the
    copy was inserted before the copy's clock it reads first. One org's run does not start
    while a split off the shard may still be set back on it
    (`content_moves.check_no_split`)."""
    spread = [e for e in entries if any(r.shard != shard for r in e.shards)]
    if not spread:
        return
    before = await content_moves.now(c)
    tables = await content_moves.tables(c, c, content_masking.DROPPED_TABLES)
    for e in spread:
        for r in e.shards:
            if r.shard == shard:
                continue
            buckets = content_moves.Buckets(
                *content_directory.bucket_keys(r.first, r.last, e.writer_buckets)
            )
            await content_moves.drop_blobs(c, e.org_id, e.ns_id, buckets, before)
            await content_moves.drop_buckets(
                c, tables, e.org_id, e.ns_id, buckets, content_masking.PATCHED_TABLES
            )


# -- one org ------------------------------------------------------------------------------


def _scratch_name(shard: Shard, run: Run) -> str:
    """The scratch database of a per-org run: its own, so two orgs of one shard restore at
    once, and no shard's database."""
    return f"{shard.database}_restore_{run.run_id.hex}"


async def restore_org(shard_id: int, org: str, *, backup: str = "") -> Report:
    """Restore `org`'s namespaces on shard `shard_id` in place from the shard's backup
    `backup` (the newest complete one by default), every other org's rows serving
    throughout; a run started again restores the backup it started from (`_check_resumed`).
    The backup goes into a scratch database on the shard's own service, so a warehouse
    ClickHouse Cloud backs up, whose backups restore only into a new service, is refused
    here."""
    ch.set_query_tag("content_restore")
    shard = await content_directory.get_shard(shard_id)
    warehouse = await content_directory.get_warehouse(shard.warehouse)
    if warehouse.cloud_service:
        raise ShardRefused(
            "one org of a ClickHouse Cloud warehouse's shard restores only through a scratch "
            "service; restore the whole shard instead"
        )
    run = await store.open_run(shard_id, org)
    if run is not None:
        _check_resumed(run, backup)
    if run is None:
        entries = await _on(shard_id, org)
        if not entries:
            raise ShardRefused(f"org {quoted_name(org)} has no namespace on shard {shard_id}")
        _check_states(entries)
        name, started = await _backup_of(shard, backup)
        run = await store.start_run(shard_id, org, name, started)
    # After the run's row: no move of the org flips onto the shard after (`flip_move`).
    report = Report(str(run.run_id), shard_id, shard_id, set_back=await set_back(shard_id, org))
    sole = await _sole_copies(shard_id, org, run.backup_started_at)
    report.sole_copies = sorted(sole.values())
    c = await content_directory.writer_client(shard_id)
    entries = await _start(await _on(shard_id, org), run)
    if not entries and not run.past("fenced"):
        # No namespace of the org is left to restore here (set back, or deleted since).
        await store.finish(run, "done")
        return report
    leases = _Leases()
    try:
        await leases.take(entries)
        if not run.past("fenced"):
            await _fence(c, entries)
            # Readers whose cached directory still says `active` finish first.
            await asyncio.sleep(
                settings.acl_watermark_max_stale_seconds + settings.ch_timeout_read_s
            )
            run = await store.finish(run, "fenced")
        entries = await _again(entries)
        if not run.past("restored"):
            # The shard's rows of a sole copy stay: the backup lacks what its move copied.
            copied = [e for e in entries if e.ns_id not in sole]
            if copied:
                await _copy_back(c, shard, run, copied)
                await _drop_unowned(c, shard_id, copied)
                orgs = {e.org_id: e.org for e in copied}
                await org_lists.after_shard_restore(orgs, c, shard_id, entries)
            run = await store.finish(run, "restored")
        await _bring_back_all(c, run, entries, leases, report, lost=shard_id, into=shard_id)
    finally:
        await leases.close()
    await store.finish(run, "done")
    return report


# Every table a per-org restore deletes and copies back. A namespace's `writer_epochs` stay,
# so its next epoch is above every one its buckets had, and so do its `metering` rows: they
# count the usage that happened, and its running counts are moved to exact reads. Its
# `vector_codes_org` rows are not copied: the restore deletes every row of the org there
# (`org_lists.after_shard_restore`).
_KEPT: Final = frozenset({"writer_epochs", "metering"})
_COPIED: Final = tuple(
    t for t in content_masking.DROPPED_TABLES if t not in _KEPT and t != "vector_codes_org"
)


async def _copy_back(
    c: ch.ContentShardClient, shard: Shard, run: Run, entries: Sequence[Entry]
) -> None:
    """Step 2 of one org: the shard's backup restored into a scratch database, the org's
    rows of `_COPIED` deleted from the shard and copied back from it, then the scratch
    dropped."""
    for e in entries:
        found = await content_placement.rows(c, e.org_id, [e.ns_id])
        content_placement.check_target(e, found.get(e.ns_id))
    admin = await content_directory.warehouse_client(shard.warehouse)
    scratch = _scratch_name(shard, run)
    await store.drop_database(admin, scratch)
    await store.restore_database(admin, shard.database, scratch, _source(shard, run.backup), POLL_S)
    from_scratch = await content_directory.warehouse_client(shard.warehouse, scratch)
    pairs = {(e.org_id, e.ns_id) for e in entries}
    await store.delete_pairs(c, _COPIED, pairs, content_masking.PATCHED_TABLES)
    for table in _COPIED:
        held = set(await store.columns(from_scratch, table))
        cols = [col for col in await store.columns(c, table) if col in held]
        await store.copy_back(c, table, cols, scratch, pairs)
    await store.drop_database(admin, scratch)


__all__ = [
    "BASE_NAME",
    "Base",
    "Logged",
    "Report",
    "ShardRefused",
    "code_recoded",
    "count_unembedded",
    "plan",
    "register_warehouse",
    "replay_postings",
    "restore_org",
    "restore_shard",
    "set_back",
    "settle_queue",
    "spaces_whole",
]
