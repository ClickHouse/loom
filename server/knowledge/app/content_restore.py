"""A content shard's restore, `loom content restore` (docs/architecture/content-shards.md
#restore): a whole shard into a new one, or one org's namespaces of a shard in place, from
the shard's backup and the batch logs written since, so no acknowledged write is lost and
nothing erased comes back. Postgres mode only: ClickHouse-only and Loom Lite have no
content shards.

A run is resumable: its `loom.content_restores` row records each step it finished, and a
namespace it brought back is `active` again, so a run started again picks up the rest.

1. Every namespace it restores is set `restoring`, which reads leave out and name in
   `coverage`, and every writer lease of theirs is handed to the run, or taken after the
   full wait (`content_writer.operation_leases`). Their `placement` rows on the shard are
   fenced `restoring` one generation up, so no holder lands a head insert there after the
   replay starts. A per-org run then waits out the directory caches' staleness bound and
   the longest statement, so no reader that still sees the namespace `active` reaches a
   row the copy deletes.
2. The rows come back. A whole shard: the shard's backup restored as a new database,
   registered as a new shard; on ClickHouse Cloud the operator restores the service's
   backup into a new service and the run registers it. Of what the backup holds, the
   namespaces the directory no longer places on the shard, an erased namespace's old id,
   a deleted org's, or one moved to another shard, are deleted before anything serves.
   One org: the backup restored into a scratch database on the shard's own service, the
   org's rows deleted from the shard and copied back from it.
3. Each namespace in turn, smallest first: its writer buckets' batch logs since an hour
   before the backup started are replayed (`content_replay`), and a user erasure that may
   have missed a batch of unknown outcome ends its versions again; each bucket gets an
   epoch above every head replayed; its pass watermarks start at the epoch, so the first
   masking run looks at every head the restore left; its `term_df` is recounted from its
   postings; its listings are marked stale; its spaces keep their newest complete
   generation and every vector without a code row gets one; its access bitmaps are
   rebuilt; its term statistics are written whole; then it is `active` two generations
   above the one it was restored at, on the new shard after a whole shard's restore, and
   its leases go back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from server.clients import clickhouse_cloud
from server.core import ch, content_backups, content_directory, content_placement, pg
from server.core.content_directory import Entry, Shard, ShardRefused
from server.core.datetimes import iso_utc_ms
from server.core.schema import content_migrate
from server.erasure.app import content_masking
from server.knowledge.app import (
    content_recount,
    content_term_stats,
    content_vectors,
    content_writer,
    vector_training,
)
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_replay
from server.knowledge.store import access_groups, batch_logs, mirrors, shard_writes, vector_codes
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_restores as store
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
    # Namespaces the backup held that the directory no longer places on the shard.
    dropped: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "shard": self.shard,
            "target": self.target,
            "namespaces": self.namespaces,
            "batches": self.batches,
            "unknown": self.unknown,
            "rows": self.rows,
            "dropped": self.dropped,
        }


# -- the backup ---------------------------------------------------------------------------


async def _backup_of(shard: Shard, backup: str) -> tuple[str, datetime]:
    """The backup a run restores `shard` from, and when it started: on a Cloud warehouse
    the service backup `backup` names, which must be complete; otherwise `backup`, or the
    newest complete backup under the shard's directory."""
    warehouse = await content_directory.get_warehouse(shard.warehouse)
    if warehouse.cloud_service:
        if not backup:
            raise ShardRefused("a Cloud warehouse's restore names the service backup it used")
        found = await clickhouse_cloud.backup(warehouse.cloud_service, backup)
        if found.status != "done":
            raise ShardRefused(f"backup {backup} is {found.status}, not done")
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
    return chosen[0].name, chosen[0].started_at


def _source(shard: Shard, name: str) -> str:
    """The `RESTORE … FROM` of `shard`'s backup `name` under the destination."""
    dest = content_backups.destination(settings.content_backup_destination)
    return dest.target(f"{content_backups.shard_path(settings.cell_number, shard.shard)}/{name}")


async def plan(shard_id: int, org: str = "", backup: str = "") -> dict[str, Any]:
    """What a run of shard `shard_id` (one org's namespaces when `org` is named) would
    restore, from which backup, and the step an unfinished run resumes after: a dry run's
    answer, which writes nothing."""
    shard = await content_directory.get_shard(shard_id)
    run = await store.open_run(shard_id, org)
    if run is None:
        name, started = await _backup_of(shard, backup)
    else:
        name, started = run.backup, run.backup_started_at
    return {
        "shard": shard_id,
        "org": org,
        "namespaces": [f"{e.org}/{e.namespace}" for e in await _on(shard_id, org)],
        "backup": name,
        "backup_started_at": iso_utc_ms(started),
        "resumes_after": "" if run is None else run.step,
    }


# -- step 1: restoring, the leases and the fence ------------------------------------------


async def _on(shard_id: int, org: str = "") -> list[Entry]:
    """The directory rows of the namespaces on `shard_id`, of `org` alone when named."""
    async with pg.connection() as conn:
        found = await content_directory.namespaces_on(conn, shard_id)
    return [e for e in found if not org or e.org == org]


def _check_states(entries: Sequence[Entry]) -> None:
    for e in entries:
        if e.state not in _RESTORABLE:
            raise ShardRefused(f"namespace {e.org}/{e.namespace} is {e.state}: retry after it")


async def _start(entries: Sequence[Entry], run: Run) -> list[Entry]:
    """The namespaces a run still restores: before it is fenced, `entries` checked and set
    `restoring`; after, those still `restoring`."""
    if run.past("fenced"):
        return [e for e in entries if e.state == "restoring"]
    _check_states(entries)
    out = []
    async with content_directory.writing() as w:
        for e in entries:
            if e.state != "restoring":
                e = await content_directory.set_state(w, e.org, e.namespace, "restoring")
            out.append(e)
    return out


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
    batches: list[content_replay.Batch] = field(default_factory=list)
    rows: int = 0
    # Each bucket's epoch from now on, above every head of it on the shard.
    epochs: dict[int, int] = field(default_factory=dict)


def _by_columns(rows: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """`rows` grouped by their columns, in order: one insert takes one column list."""
    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    for r in rows:
        groups.setdefault(tuple(sorted(r)), []).append(r)
    return list(groups.values())


async def _insert_missing(
    c: ch.ContentShardClient, entry: Entry, found: Sequence[content_replay.Batch], at: datetime
) -> int:
    """Insert what the shard lacks of the batches `found`, table by table in a batch's
    order (`content_replay.missing`): on a table versioned by insert time, the keys this
    restore inserted since `at` count as held. The rows inserted."""
    inserted = 0
    for name in cb.INSERT_ORDER:
        table = content_replay.TABLES.get(name)
        rows = content_replay.candidates(table, found) if table is not None else []
        if table is None or not rows:
            continue
        present: set[tuple[str, ...]] = set()
        if table.rule != content_replay.WHOLE:
            leads = [content_replay.lead_value(table, r) for r in rows]
            since = at if table.rule == content_replay.NEWEST else None
            present = await store.present(c, table, entry.org_id, entry.ns_id, leads, since)
        todo = content_replay.missing(table, rows, present)
        for group in _by_columns(todo):
            await shard_writes.insert(c, name, group)
        inserted += len(todo)
    return inserted


async def _erasures(org: str, since: datetime) -> content_replay.Erased:
    """The user erasures of `org` that may have run after `since`: not failed, and not
    completed before it. Each user's spellings as the erasure's step folds them."""
    from server.erasure.app.saga_steps import folded_spellings

    users: set[str] = set()
    names: set[str] = set()
    for scope_type, value in await store.erasures_since(ch.get_client(), org, since):
        if scope_type == "user_id":
            users.add(value)
            names |= {value.lower(), *await folded_spellings(org, value)}
        else:
            names.add(value.lower())
    return content_replay.Erased(frozenset(users), frozenset(names))


async def _replay(
    c: ch.ContentShardClient, run: Run, entry: Entry, buckets: Sequence[int]
) -> _Replayed:
    """Replay each of `buckets`' batch logs since an hour before the backup started, and
    write over a batch of unknown outcome what a later user erasure would have, in the
    epoch the bucket's next holder starts above."""
    if run.replay_at is None:
        raise RuntimeError("a restore replays only once its rows are restored")
    cell = ch.get_client()
    since = run.backup_started_at - LOG_MARGIN
    out = _Replayed()
    for bucket in buckets:
        logs = await batch_logs.since(cell, entry.org_id, entry.ns_id, bucket, since)
        found = content_replay.batches(logs)
        out.rows += await _insert_missing(c, entry, found, run.replay_at)
        held = await shard_writes.epochs(c, entry.org_id, entry.ns_id, bucket)
        epoch = max(held.top, content_replay.top_epoch(found)) + 1
        unknown = content_replay.unknown_since(found)
        if unknown is not None:
            erased = await _erasures(entry.org, unknown)
            heads = content_replay.erasure_heads(found, erased, cb.head_version(epoch, 0))
            ended = content_replay.Batch(cb.head_version(epoch, 0), {"heads": heads})
            out.rows += await _insert_missing(c, entry, [ended], run.replay_at)
            found.append(ended)
        out.epochs[bucket] = epoch
        out.batches += found
    return out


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
    c: ch.ContentShardClient, entry: Entry, again: Mapping[tuple[bytes, int], bytes]
) -> int:
    """Code each version of `again` from its stored vectors under the group it names, in
    its writer bucket's index for that group, as the writer codes a narrowing. The rows
    inserted."""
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
        await shard_writes.insert(c, "vector_codes", rows)
        inserted += len(rows)
    return inserted


async def _vectors(c: ch.ContentShardClient, entry: Entry, replayed: _Replayed) -> None:
    """The namespace's spaces as a writer leaves them: the newest complete generation kept
    (`vector_training.keep_complete`), each version a replayed head moved to another group
    coded again, every vector left without a code row coded (`vector_training.cover`),
    and every bitmap row rebuilt with its count of code rows."""
    await vector_training.keep_complete(c, entry)
    docs = {bytes(r["doc_key"]) for b in replayed.batches for r in b.rows.get("heads", ())}
    if docs:
        heads = await shard_writes.head_rows_of(c, entry.org_id, entry.ns_id, sorted(docs))
        await _code_again(c, entry, content_replay.coded_again(replayed.batches, heads))
    await vector_training.cover(c, entry)
    indexes = await store.group_indexes(c, entry.org_id, entry.ns_id)
    await vector_codes.rebuild_bitmaps(c, entry.org_id, entry.ns_id, indexes)


async def _bring_back(
    c: ch.ContentShardClient,
    run: Run,
    entry: Entry,
    leases: _Leases,
    report: Report,
    *,
    lost: int,
    into: int,
) -> None:
    """Replay `entry`'s buckets on shard `lost` onto shard `into` (behind `c`), make its
    derived rows whole, and set it `active` on `into`, two generations above the one it was
    restored at: its fence took the one above."""
    buckets = [b for r in entry.shards if r.shard == lost for b in range(r.first, r.last + 1)]
    replayed = await _replay(c, run, entry, buckets)
    await _next_epochs(c, entry, replayed)
    await content_masking.start_over(c, [entry])
    await content_recount.recount_now(c, entry.org_id, entry.ns_id, str(run.run_id))
    await mirrors.stale_listings(entry.org, [entry.namespace])
    await _vectors(c, entry, replayed)
    await content_term_stats.refresh_namespace(c, entry, into, replaced=lost)
    generation = entry.generation + 2
    serving = content_placement.placed_row(entry, "active", generation)
    for shard_id in sorted({into if r.shard == lost else r.shard for r in entry.shards}):
        client = c if shard_id == into else await content_directory.writer_client(shard_id)
        await content_placement.insert(client, [serving])
    async with content_directory.writing() as w:
        await content_directory.end_restore(w, entry, generation, lost=lost, into=into)
    await leases.hand_back(entry)
    report.namespaces += 1
    report.batches += len(replayed.batches)
    report.unknown += sum(not b.recorded for b in replayed.batches)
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
    """Each of `entries` brought back, smallest first."""
    sizes = await store.sizes(c, {(e.org_id, e.ns_id) for e in entries})
    for entry in sorted(entries, key=lambda e: (sizes.get((e.org_id, e.ns_id), 0), e.ns_id)):
        await _bring_back(c, run, entry, leases, report, lost=lost, into=into)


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
    shard_id: int, warehouse: str = "", *, database: str = "", backup: str = ""
) -> Report:
    """Restore shard `shard_id` whole into database `database` of registered warehouse
    `warehouse`, from backup `backup`, and point its namespaces there. On a Cloud warehouse
    `warehouse` is the new service the operator restored the service backup `backup`
    into, and `database` defaults to the lost shard's; otherwise the run restores the
    newest complete backup by default into `<database>_r<shard>` of `warehouse`, the lost
    shard's own by default."""
    ch.set_query_tag("content_restore")
    lost = await content_directory.get_shard(shard_id)
    run = await store.open_run(shard_id, "")
    if run is None:
        _check_states(await _on(shard_id))
        name, started = await _backup_of(lost, backup)
        run = await store.start_run(shard_id, "", name, started)
    report = Report(str(run.run_id), shard_id)
    if not run.past("fenced"):
        # Before the namespaces are read: no namespace is placed on the shard after.
        async with content_directory.writing() as w:
            await content_directory.set_shard_state(w, shard_id, "closed")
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
        if not run.past("restored"):
            run = await _restore_database(run, lost, warehouse or lost.warehouse, database, report)
        c = await content_directory.writer_client(run.target)
        entries = await _again(entries)
        await _bring_back_all(c, run, entries, leases, report, lost=shard_id, into=run.target)
    finally:
        await leases.close()
    async with content_directory.writing() as w:
        await content_directory.set_shard_state(w, run.target, "active")
    await store.finish(run, "done")
    report.target = run.target
    return report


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
    """Step 2 of a whole shard: its rows on the new shard, migrated, less the namespaces
    no directory row places on the lost one; then the new shard's clock, from which the
    replay tells its own inserts."""
    old = await content_directory.get_warehouse(lost.warehouse)
    admin = await content_directory.warehouse_client(warehouse)
    if old.cloud_service:
        # The operator restored the lost service's backup into this warehouse's new
        # service: every database the service held came with it.
        if warehouse == old.name:
            raise ShardRefused("a Cloud warehouse's shard restores into a new warehouse")
        database = database or lost.database
        held = await store.databases(admin)
        if database not in held:
            raise ShardRefused(f"warehouse {warehouse} holds no database {database}")
        if not run.target:
            run = await _register(run, lost, warehouse, database)
        registry = await content_directory.registry()
        for s in registry.shards.values():
            if s.warehouse == old.name and s.database != database and s.database in held:
                await store.drop_database(admin, s.database)
    else:
        database = database or f"{lost.database}_r{lost.shard}"
        if not run.target:
            if database in await store.databases(admin):
                raise ShardRefused(f"warehouse {warehouse} already holds database {database}")
            run = await _register(run, lost, warehouse, database)
        # A copy an earlier attempt left is dropped and restored again.
        target = await content_directory.get_shard(run.target)
        await store.drop_database(admin, target.database)
        source = _source(lost, run.backup)
        await store.restore_database(admin, lost.database, target.database, source, POLL_S)
    await content_migrate.apply_shard(run.target)
    c = await content_directory.writer_client(run.target)
    report.dropped = await _keep_placed(c, await _on(lost.shard))
    return await store.finish(run, "restored", replay_at=await backup_store.now(c))


async def _keep_placed(c: ch.ContentShardClient, entries: Sequence[Entry]) -> int:
    """Delete from the restored shard behind `c` the rows of each namespace of this cell
    its `placement` holds that is not one of `entries`, whose rows come back. Its
    `placement` row stays, `dropped` with its names cleared: an id no directory row names
    any more (an erasure's old id, a deleted org's) also loses its batch logs, term
    statistics and leases; an id a directory row places on another shard keeps them.
    Another cell's rows are left alone. Each of `entries` is checked against its row
    (`content_placement.check_target`). The namespaces dropped."""
    kept = {(e.org_id, e.ns_id): e for e in entries}
    placed = await content_placement.every(c)
    for p in placed:
        if (p.org_id, p.ns_id) in kept:
            content_placement.check_target(kept[(p.org_id, p.ns_id)], p)
    # A `dropped` row's rows may be in the backup still: it copies the tables one at a time.
    gone = [p for p in placed if p.cell == settings.cell_number and (p.org_id, p.ns_id) not in kept]
    if not gone:
        return 0
    await store.delete_pairs(c, content_masking.DROPPED_TABLES, {(p.org_id, p.ns_id) for p in gone})
    dropping = [p for p in gone if p.state != "dropped"]
    async with pg.connection() as conn:
        named = await content_directory.named_ns_ids(conn, {p.ns_id for p in dropping})
    forgotten = [p for p in dropping if p.ns_id not in named]
    moved = [p for p in dropping if p.ns_id in named]
    if forgotten:
        await content_masking.finish_drops(c, forgotten)
    if moved:
        await content_masking.finish_drops(c, moved, cell_rows=False)
    return len(dropping)


# -- one org ------------------------------------------------------------------------------


def _scratch_name(shard: Shard) -> str:
    return f"{shard.database}_restore"


async def restore_org(shard_id: int, org: str, *, backup: str = "") -> Report:
    """Restore `org`'s namespaces on shard `shard_id` in place from the shard's backup
    `backup` (the newest complete one by default), every other org's rows serving
    throughout. The backup goes into a scratch database on the shard's own service, so a
    warehouse ClickHouse Cloud backs up, whose backups restore only into a new service,
    is refused here."""
    ch.set_query_tag("content_restore")
    shard = await content_directory.get_shard(shard_id)
    warehouse = await content_directory.get_warehouse(shard.warehouse)
    if warehouse.cloud_service:
        raise ShardRefused(
            "one org of a ClickHouse Cloud warehouse's shard restores only through a scratch "
            "service; restore the whole shard instead"
        )
    run = await store.open_run(shard_id, org)
    if run is None:
        entries = await _on(shard_id, org)
        if not entries:
            raise ShardRefused(f"org {org} has no namespace on shard {shard_id}")
        _check_states(entries)
        name, started = await _backup_of(shard, backup)
        run = await store.start_run(shard_id, org, name, started)
    report = Report(str(run.run_id), shard_id, shard_id)
    c = await content_directory.writer_client(shard_id)
    entries = await _start(await _on(shard_id, org), run)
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
            await _copy_back(c, shard, run, entries)
            run = await store.finish(run, "restored", replay_at=await backup_store.now(c))
        await _bring_back_all(c, run, entries, leases, report, lost=shard_id, into=shard_id)
    finally:
        await leases.close()
    await store.finish(run, "done")
    return report


# Every table a per-org restore deletes and copies back: a namespace's `writer_epochs` stay,
# so its next epoch is above every one its buckets had.
_COPIED: Final = tuple(t for t in content_masking.DROPPED_TABLES if t != "writer_epochs")


async def _copy_back(
    c: ch.ContentShardClient, shard: Shard, run: Run, entries: Sequence[Entry]
) -> None:
    """Step 2 of one org: the shard's backup restored into a scratch database, the org's
    rows deleted from the shard and copied back from it, then the scratch dropped."""
    for e in entries:
        found = await content_placement.rows(c, e.org_id, [e.ns_id])
        content_placement.check_target(e, found.get(e.ns_id))
    admin = await content_directory.warehouse_client(shard.warehouse)
    scratch = _scratch_name(shard)
    await store.drop_database(admin, scratch)
    await store.restore_database(admin, shard.database, scratch, _source(shard, run.backup), POLL_S)
    from_scratch = await content_directory.warehouse_client(shard.warehouse, scratch)
    pairs = {(e.org_id, e.ns_id) for e in entries}
    await store.delete_pairs(c, _COPIED, pairs)
    for table in _COPIED:
        held = set(await store.columns(from_scratch, table))
        cols = [col for col in await store.columns(c, table) if col in held]
        await store.copy_back(c, table, cols, scratch, pairs)
    await store.drop_database(admin, scratch)


__all__ = [
    "Report",
    "ShardRefused",
    "plan",
    "register_warehouse",
    "restore_org",
    "restore_shard",
]
