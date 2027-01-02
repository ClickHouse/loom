"""The content tier's cutover run (docs/architecture/content-shards.md#the-cutover-run):
every Postgres-mode org through the copy's steps 1-7 (`content_cutover`), a base backup of
every shard that holds the copies (step 8), then the drop of what the cell kept of them
(step 9). No path calls it yet. Only steps 1-7 must end before the deployment serves, and
`copy` runs them alone: step 8 may wait two backup intervals for a shard's backup, and steps
8 and 9 may refuse, so `run` takes them while it serves.

Once every org's namespaces verified, step 8 waits for a base backup of each shard that
holds a copied namespace and verifies it: on ClickHouse Cloud the service's next scheduled
backup, by its record in the Cloud API, done and started after the copy ended; elsewhere a
backup this run starts under the shard's backup lease (`content_backups.back_up`), by its
listing at the destination. Each verified backup is recorded. A shard lost before its backup
verified is rebuilt from main's tables (`rebuild`). Step 9 then refuses before the copy
ended for every org, while a namespace that a document head or a sync member of main names
has no verified copy, or while a shard lacks a verified backup; else it runs the cell's
release for main's waiting rows no active hold covers, writes main's carried waits done,
deletes the migrated namespaces' originals from main's store and their documents-class rows
from every census table that keeps other classes beside them, empties the guard's tables,
deletes the documents' content keys and drops the Postgres tables content shards replace
(`DROPPED_PG`). The copy's end is final: a copy or a run after it copies nothing and a copy
takes no lease, and a namespace main names with no verified copy then holds step 9 alone,
whose refusal names it, keeps main's tables and asks the operator to report it to Loom's
maintainers.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from server.clients import clickhouse_cloud
from server.core import (
    ch,
    content_directory,
    content_placement,
    leases,
    pg,
    pg_cursors,
    shard_replaced_tables,
)
from server.core import content_backups as backups
from server.core.ch_errors import UNKNOWN_DATABASE_CODE, UNKNOWN_TABLE_CODE, error_code
from server.core.content_directory import Entry, Shard
from server.core.listed_names import leading_names, quoted_name, quoted_scope
from server.erasure.app import ledger_reads
from server.knowledge.app import content_backups, content_cutover, content_restore
from server.knowledge.app.content_cutover import CutoverMismatch
from server.knowledge.domain import content_seal
from server.knowledge.store import blobs, content_restores, pg_blobs
from server.knowledge.store import content_cutover as store
from server.knowledge.store.content_restores import Run
from server.settings import settings

log = logging.getLogger(__name__)

# A rebuild holds `content-cutover` for its whole work, a run for the copy and again for
# steps 8 and 9. A copy waits for another's end (`copy`); a rebuild, or a run past the copy,
# raises LeaseBusy at once. Step 8 takes each shard's backup lease, `content-backup:<shard>`,
# as the backups worker's look does.
LEASE_KINDS: Final = ("content-cutover", "content-backup")
_LEASE: Final = "content-cutover"
_LEASE_TTL_S: Final = 60.0  # not a setting: renewed every sixth of it while held
# not a setting: the pace of the reads of a wait for another process's copy or for a
# shard's backup, which changes no outcome
POLL_S: Final = 30.0
# not a setting: what a rebuild leaves itself to copy a shard from main's tables and replay
# its batch logs before they may drop the oldest row it replays
_REBUILD_TIME: Final = timedelta(days=1)
# What a shard whose database or `placement` table is gone answers.
_GONE: Final = frozenset({UNKNOWN_DATABASE_CODE, UNKNOWN_TABLE_CODE})


class CutoverRefused(RuntimeError):
    """A step the cutover cannot take yet: step 8 with no backup destination or no backup in
    two backup intervals, step 9 before the copy ended for every org and every shard holds a
    verified backup or while a namespace main names has no verified copy, or a rebuild of a
    shard whose copy cannot be made again."""


class ShardLost(RuntimeError):
    """A shard holds no longer the copies its backup would keep: step 8 stops, and the shard
    is rebuilt from main's tables (`rebuild`)."""


@dataclass
class Report:
    """What a run did: the namespaces it copied, when the copy ended (None under ClickHouse
    alone), the shards whose backup it verified, and whether step 9 ran to its end."""

    copied: list[str] = field(default_factory=list)
    copied_at: datetime | None = None
    backed_up: list[int] = field(default_factory=list)
    finished: bool = False


async def copy() -> Report:
    """Steps 1-7 alone, the part that must end before the deployment serves: every
    Postgres-mode org through the copy (`_copy_all`) under the `content-cutover` lease and
    inside the guard's `migrating()`. The copy's end is final, so it is read first without
    the lease, and a copy after it takes no lease. While another process holds the lease,
    it waits until that one records the end or lets the lease go, so of processes that start
    together one copies and the others wait. Nothing under ClickHouse alone, which has no
    content shards. CutoverMismatch, once every org is tried, when a namespace did not
    verify."""
    report = Report()
    if not pg.enabled():
        return report
    ch.set_query_tag("content_cutover")
    # Its statements name the tables the guard keeps every other reader from.
    with shard_replaced_tables.migrating():
        while True:
            if recorded := await store.record(store.COPIED):
                report.copied_at = datetime.fromisoformat(recorded)
                return report
            try:
                async with leases.cluster_lease(_LEASE, ttl_s=_LEASE_TTL_S):
                    report.copied_at = await _copy_all(report)
                    return report
            except leases.LeaseBusy as e:
                if e.name != _LEASE:  # a lease the copy takes, not another process's copy
                    raise
            await asyncio.sleep(POLL_S)


async def run() -> Report:
    """The copy (`copy`), then steps 8 and 9 under the `content-cutover` lease, taken again;
    a run stopped anywhere starts again where it stopped, its verified namespaces and
    backups recorded, and a second run that finds the lease held past the copy raises
    LeaseBusy at once. Nothing under ClickHouse alone. After the copy's end it copies
    nothing and refuses nothing at the copy, but returns only once steps 8 and 9 end: step 8
    may wait two backup intervals for each shard's backup and raise ShardLost or
    CutoverRefused, and step 9 raises CutoverRefused while it cannot run
    (`_check_finishable`). So the deployment serves once the copy ended, not once `run`
    returns."""
    report = await copy()
    if report.copied_at is None:
        return report
    with shard_replaced_tables.migrating():
        async with leases.cluster_lease(_LEASE, ttl_s=_LEASE_TTL_S):
            if await store.record(store.FINISHED) == pg_cursors.DONE:
                report.finished = True
                return report
            # A run stopped after step 9's drop has only the rest of step 9 left.
            if not await store.heads_dropped():
                report.backed_up = await back_up_all(report.copied_at)
            await finish()
            report.finished = True
    return report


async def _copy_all(report: Report) -> datetime:
    """Run steps 1-7 for every org, the namespaces copied added to `report`, unless a run
    ended them already; when they ended for every org. Its caller holds the
    `content-cutover` lease inside `migrating()`, and another process may have recorded the
    end since its caller read it. Their end is final: after it this copies nothing, refuses
    nothing and returns the recorded end. The deployment serves from then on while steps 8
    and 9 run, and a namespace that a document head or a sync member of main names with no
    verified copy holds step 9 alone (`_check_finishable`)."""
    recorded = await store.record(store.COPIED)
    if recorded:
        return datetime.fromisoformat(recorded)
    refused = 0
    for org in await store.orgs():
        try:
            copied = await content_cutover.cutover_org(org)
            report.copied += [quoted_scope(org, ns) for ns in copied]
        except CutoverMismatch as e:
            log.warning("content cutover: org %s: %s", quoted_name(org), e)
            refused += 1
    if refused:
        raise CutoverMismatch(f"{refused} orgs did not verify, each refusal logged")
    copied_at = datetime.now(UTC)
    await store.set_record(store.COPIED, copied_at.isoformat())
    return copied_at


def _owed_text(owed: Sequence[tuple[str, str]]) -> str:
    """Why the namespaces `owed` names hold step 9 once the copy ended, and what the
    operator does: a document head or a sync member of main names them with no verified
    copy, which only a broken rule leaves; no run copies them, since a copy would delete
    what the shard served since, and main's tables stay, since main may hold documents or
    sync state of them that no shard holds. No step clears such a namespace, so the operator
    reports it to Loom's maintainers on the bug form, and erasure still reaches main's
    tables."""
    listed, unlisted = leading_names(quoted_scope(org, ns) for org, ns in owed)
    return (
        "namespaces that a document head or a sync member of main names with no verified "
        f"copy after the copy ended, {len(owed)} in all: {listed}{', ...' if unlisted else ''}; "
        "no run copies them, and main's tables stay, since main may hold documents or sync "
        "state of them that no shard holds. Only a bug leaves one and no step clears it: "
        "report it to Loom's maintainers on the bug form (`loom report --open` opens it), the "
        "names redacted if they are private. The deployment serves meanwhile, and erasure "
        "still reaches main's tables"
    )


async def _migrated() -> dict[int, list[Entry]]:
    """The directory rows of the namespaces whose copy verified, by the shard that holds
    them."""
    found: dict[int, list[Entry]] = defaultdict(list)
    for org in await store.migrated_orgs():
        verified = await store.verified(org)
        async with pg.connection() as conn:
            rows = await content_directory.org_rows(conn, org)
        for e in rows:
            if e.namespace in verified:
                for shard_id in e.shard_ids():
                    found[shard_id].append(e)
    return dict(sorted(found.items()))


# -- step 8: a base backup of every shard that holds copies --------------------------------


async def back_up_all(copied_at: datetime) -> list[int]:
    """Wait for, or take, a backup of each shard that holds a copied namespace, started after
    the copy ended at `copied_at` or after the last restore of the shard, and record it
    verified. ShardLost for a shard that holds no longer a copied namespace's `placement`
    row, before the backup started or after it completed. The shards whose backup it
    verified."""
    registry = await content_directory.registry()
    ended = (await content_restores.restores()).ended
    verified = []
    for shard_id, entries in (await _migrated()).items():
        if await store.record(store.BACKED_UP, str(shard_id)) == pg_cursors.DONE:
            continue
        shard = registry.shards[shard_id]
        since = max(copied_at, ended.get(shard_id, copied_at))
        await _check_held(shard_id, entries)
        service = registry.warehouses[shard.warehouse].cloud_service
        if service:
            await _cloud_backup(service, shard_id, since)
        else:
            await _own_backup(shard, since)
        # Held both before the backup started and after it completed, the copies are in it.
        await _check_held(shard_id, entries)
        await store.set_record(store.BACKED_UP, pg_cursors.DONE, str(shard_id))
        verified.append(shard_id)
    return verified


async def _check_held(shard_id: int, entries: Sequence[Entry]) -> None:
    """ShardLost when shard `shard_id` answers without its database or its `placement`
    table, or without the `placement` row of one of `entries`, whether its client connects
    or queries first. Any other failure, such as a timeout or a service that is waking up,
    is raised as it is, and the run is retried."""
    try:
        c = await content_directory.writer_client(shard_id)
        placed = {(p.org_id, p.ns_id) for p in await content_placement.every(c)}
    except Exception as e:  # only a shard that answers without its tables is lost
        # A failed connect carries the server's answer as its cause.
        if not {error_code(e), error_code(e.__cause__ or "")} & _GONE:
            raise
        raise ShardLost(_lost_text(shard_id, "its database or its tables are gone")) from e
    gone = [e.quoted() for e in entries if (e.org_id, e.ns_id) not in placed]
    if gone:
        listed, unlisted = leading_names(gone)
        raise ShardLost(
            _lost_text(shard_id, f"it holds no copy of {listed}{', ...' if unlisted else ''}")
        )


def _lost_text(shard_id: int, why: str) -> str:
    return (
        f"content shard {shard_id} lost before its backup verified, {why}: rebuild it from "
        "main's tables (`content_cutover_run.rebuild`)"
    )


def _deadline() -> float:
    """When a wait for a shard's backup gives up: two backup intervals from now."""
    return time.monotonic() + 2 * settings.content_backup_hours * 3600


async def _cloud_backup(service: str, shard_id: int, since: datetime) -> None:
    """Wait for ClickHouse Cloud service `service` to complete a backup that started after
    `since`, by its record in the Cloud API."""
    deadline = _deadline()
    while True:
        found = await clickhouse_cloud.backups(service)
        if any(b.status == "done" and b.started_at > since for b in found):
            return
        if time.monotonic() > deadline:
            raise CutoverRefused(
                f"content shard {shard_id}: its service {service} completed no backup in two "
                f"backup intervals after {since.isoformat()}"
            )
        await asyncio.sleep(POLL_S)


async def _own_backup(shard: Shard, since: datetime) -> None:
    """Start a backup of `shard` at `content_backup_destination` under its backup lease, as
    the backups worker's look starts one, and wait until one that started after `since` is
    listed complete. A look the worker holds the lease for starts the same backup."""
    if not settings.content_backup_destination:
        raise CutoverRefused(content_backups.NO_DESTINATION)
    dest = backups.destination(settings.content_backup_destination)
    deadline = _deadline()
    while not await content_backups.backed_up_since(shard.shard, since):
        if time.monotonic() > deadline:
            raise CutoverRefused(
                f"content shard {shard.shard}: no backup completed in two backup intervals "
                f"after {since.isoformat()}"
            )
        try:
            name = f"content-backup:{shard.shard}"
            async with leases.cluster_lease(name, ttl_s=content_backups.LEASE_TTL_S):
                await content_backups.back_up(shard, dest, content_backups.Result(), since)
        except leases.LeaseBusy:
            pass
        await asyncio.sleep(POLL_S)


# -- the fault case: a shard lost before its backup verified -------------------------------


async def rebuild(
    shard_id: int, warehouse: str = "", *, database: str = ""
) -> content_restore.Report:
    """Shard `shard_id`, lost after step 7 and before its backup verified, rebuilt as a
    whole shard's restore whose base is main's tables (`content_restore.Base`): its
    namespaces go `restoring`, steps 2-7 copy them again into `database` of `warehouse` (by
    default `<database>_r<shard>` of the lost shard's), then the batch logs and the erasure
    ledger since step 7 ended replay and they serve again. A rebuild stopped midway goes on
    where it stopped. Under the `content-cutover` lease, so no run verifies or drops
    meanwhile. CutoverRefused before step 7 ended for every org, once the shard's backup
    verified, once step 9 dropped main's tables, or once the batch logs may drop a row the
    replay needs before it reads them (`_check_reach`); `content_restore.ShardRefused` while
    a restore of the shard from a backup is open."""
    async with leases.cluster_lease(_LEASE, ttl_s=_LEASE_TTL_S):
        copied = await store.record(store.COPIED)
        if not copied:
            raise CutoverRefused("the cutover's copy has not ended: run it again")
        if await store.record(store.BACKED_UP, str(shard_id)) == pg_cursors.DONE:
            raise CutoverRefused(
                f"content shard {shard_id}'s backup verified: restore it from that"
            )
        if await store.heads_dropped():
            raise CutoverRefused("step 9 dropped main's document tables: restore from a backup")
        run = await content_restores.open_run(shard_id, "")
        # An open restore from a backup is refused by the restore itself.
        if run is None or run.backup == content_restore.BASE_NAME:
            _check_reach(shard_id, copied, run)
        base = content_restore.Base(datetime.fromisoformat(copied), _copy_onto)
        return await content_restore.restore_shard(
            shard_id, warehouse, database=database, base=base
        )


def _check_reach(shard_id: int, copied: str, run: Run | None) -> None:
    """CutoverRefused when a rebuild of shard `shard_id` may replay the batch logs after they
    drop a write made since an hour before the copy ended at `copied`, where its replay
    starts. One that still copies the shard from main's tables, a new one or the stopped
    `run` short of its `restored` step, leaves itself a day (`_REBUILD_TIME`) for that copy
    and the replay; a stopped one past it need only start its replay before then."""
    since = datetime.fromisoformat(copied) - content_restore.LOG_MARGIN
    left = since + timedelta(days=backups.BATCH_LOG_DAYS) - datetime.now(UTC)
    replays_only = run is not None and run.past("restored")
    if left >= _REBUILD_TIME or (replays_only and left > timedelta(0)):
        return
    if run is None:
        raise CutoverRefused(
            f"content shard {shard_id}: the batch logs may drop writes made since the copy "
            f"ended at {copied} before a rebuild replays them; restore the shard from a backup "
            "that started after that end (`content_restore.restore_shard`). With none, no "
            "restore brings back every write the shard took since the copy"
        )
    # Its namespaces are `restoring`, and a restore from a backup refuses an open run.
    raise CutoverRefused(
        f"content shard {shard_id}: the batch logs may drop writes made since the copy ended "
        f"at {copied} before its rebuild, open as restore run {run.run_id}, replays them, and "
        "no other restore takes its namespaces over: no restore brings back every write the "
        "shard took since the copy"
    )


async def _copy_onto(target: int, entries: Sequence[Entry]) -> None:
    """Steps 2-7 of each of `entries` again, onto shard `target`, its row pointed there. Its
    reads of main's document tables pass the guard on them (`migrating`)."""
    c = await content_directory.writer_client(target)
    with shard_replaced_tables.migrating():
        for entry in entries:
            if len(entry.shards) != 1:
                raise CutoverRefused(f"{entry.quoted()} spans shards since its copy")
            waiting = await content_cutover.carried_waits(entry.org, entry.namespace)
            onto = replace(entry, shards=tuple(replace(r, shard=target) for r in entry.shards))
            await content_cutover.copy_namespace(c, onto, target, waiting)


# -- step 9: what the cell kept of the copies goes -----------------------------------------


async def finish() -> None:
    """Step 9: CutoverRefused before the copy ended for every org, while a namespace that a
    document head or a sync member of main names has no verified copy, or while a shard
    that holds copies lacks a verified backup (`_check_finishable`). Else, for each migrated
    namespace, main's waiting rows no active hold covers run by the cell's release
    (`content_cutover.release_waits`) while the tables it reads stand, the waits its shard
    holds written done and its originals deleted from main's store; its documents-class
    rows deleted from each census table that keeps other classes beside them; every table
    of the guard emptied; then each org's document content keys deleted and the Postgres
    tables content shards replace dropped. A run stopped after the drop does the rest
    again, and the refusals it checked before it are not checked again."""
    dropped = await store.heads_dropped()
    if not dropped:
        await _check_finishable()
    classed = await store.class_tables(ledger_reads.namespace_census())
    classed = [t for t in classed if t not in shard_replaced_tables.GUARDED]
    orgs = await store.migrated_orgs()
    for org in orgs:
        namespaces = sorted(await store.verified(org))
        async with pg.connection() as conn:
            entries = {e.namespace: e for e in await content_directory.org_rows(conn, org)}
        for ns in namespaces:
            rows = None if dropped else (await content_cutover.release_waits(org, ns)).rows
            if ns in entries:
                await _settle_waits(entries[ns], rows)
            await _drop_originals(org, ns)
        for table in classed:
            await store.delete_documents_class(table, org, namespaces)
    for table in sorted(shard_replaced_tables.GUARDED):
        await store.truncate(table)
    if not dropped:
        for org in orgs:
            await store.drop_document_keys(org)
        await store.drop_pg_tables()
    await store.set_record(store.FINISHED, pg_cursors.DONE)


async def _check_finishable() -> None:
    """CutoverRefused before steps 1-7 ended for every org, which a run records only once
    each org's namespaces verified (`store.COPIED`); while a namespace that a document head
    or a sync member of main names has no verified copy; and for shards that hold copies
    with no verified backup. A namespace made since the copy, on its shard from the start,
    holds no rows of main's and is not waited for."""
    if not await store.record(store.COPIED):
        raise CutoverRefused("the cutover's copy has not ended for every org: run it again")
    if owed := await store.unverified():
        raise CutoverRefused(_owed_text(owed))
    lacking = [
        str(s)
        for s in await _migrated()
        if await store.record(store.BACKED_UP, str(s)) != pg_cursors.DONE
    ]
    if lacking:
        raise CutoverRefused(f"content shards with no verified backup: {', '.join(lacking)}")


async def _settle_waits(entry: Entry, rows: list[dict[str, Any]] | None = None) -> None:
    """Write done each of main's waiting rows of `entry`'s namespace, `rows` when the cell's
    release read them, that names a hold and whose waits, one per hold, its shards hold;
    any other is left waiting and logged. A row that names no hold has no shard wait, so
    only the cell's release writes it done."""
    if rows is None:
        rows = await store.waiting(entry.org, entry.namespace)
    if not rows:
        return
    held: set[tuple[int, str, bytes]] = set()
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        held |= await store.wait_keys(c, entry.org_id, entry.ns_id)
    done = []
    for r in rows:
        doc_key = content_seal.doc_address(str(r["source_uri"]))
        waits = {(int(h), str(r["erasure_id"]), doc_key) for h in r["hold_ids"]}
        if waits and waits <= held:
            done.append(r)
    await store.write_done(done)
    if len(done) < len(rows):
        log.warning(
            "content cutover: %s: %d waiting erasure rows no shard holds, left waiting",
            entry.quoted(),
            len(rows) - len(done),
        )


async def _drop_originals(org: str, namespace: str) -> None:
    """Delete the namespace's originals from main's store, a page of the catalog at a time:
    their catalog rows, the bytes rows and the bucket objects their locations name."""
    limit = settings.content_cutover_page_documents
    after = ""
    while page := await pg_blobs.page(org, namespace, after, limit):
        deleted = await blobs.delete(org, namespace, [e.sha for e in page])
        if deleted.error is not None:
            raise deleted.error
        if deleted.kept:
            log.warning(
                "content cutover: %s: %d originals kept, their objects outside the bucket",
                quoted_scope(org, namespace),
                deleted.kept,
            )
        after = page[-1].sha


__all__ = [
    "CutoverRefused",
    "Report",
    "ShardLost",
    "back_up_all",
    "copy",
    "finish",
    "rebuild",
    "run",
]
