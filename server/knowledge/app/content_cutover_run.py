"""The content tier's cutover run (docs/architecture/content-shards.md#the-cutover-run):
every Postgres-mode org through the copy's steps 1-7 (`content_cutover`), a base backup of
every shard that holds the copies (step 8), then the drop of what the cell kept of them
(step 9). No path calls it yet: the full-stop release runs it (`run`), and steps 8 and 9 may
run while the deployment serves.

Once every org's namespaces verified, step 8 waits for a base backup of each shard that
holds a copied namespace and verifies it: on ClickHouse Cloud the service's next scheduled
backup, by its record in the Cloud API, done and started after the copy last ended;
elsewhere a backup this run starts under the shard's backup lease
(`content_backups.back_up`), by its listing at the destination. Each verified backup is
recorded against the copy's last end. A shard lost before its backup verified is rebuilt
from main's tables (`rebuild`). Step 9 then refuses before the copy ended for every org or
while a run copies again, while a namespace that a document head or a sync member of main
names has no verified copy, or while a shard lacks a backup verified since the copy's last
end; else it writes main's carried waits done, deletes the migrated namespaces' originals
from main's store and their documents-class rows from every census table that keeps other
classes beside them, empties the guard's tables, deletes the documents' content keys and
drops the Postgres tables content shards replace (`DROPPED_PG`). Once the copy first ended,
a run copies again only the namespaces main holds rows of with no verified copy
(`_copy_again`): a namespace the deployment made since lives on its shard alone, and one
the deployment wrote to on its shard since is refused, not copied over.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Final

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
from server.knowledge.store import batch_logs, blobs, content_restores, pg_blobs
from server.knowledge.store import content_cutover as store
from server.settings import settings

log = logging.getLogger(__name__)

# A run and a rebuild hold `content-cutover` for the whole of their work, and a second one
# raises LeaseBusy at once; step 8 takes each shard's backup lease,
# `content-backup:<shard>`, as the backups worker's look does.
LEASE_KINDS: Final = ("content-cutover", "content-backup")
_LEASE: Final = "content-cutover"
_LEASE_TTL_S: Final = 60.0  # not a setting: renewed every sixth of it while held
# not a setting: the pace of step 8's reads while it waits, which changes no outcome
POLL_S: Final = 30.0
# What a shard whose database or `placement` table is gone answers.
_GONE: Final = frozenset({UNKNOWN_DATABASE_CODE, UNKNOWN_TABLE_CODE})


class CutoverRefused(RuntimeError):
    """A step the cutover cannot take yet: step 9 before the copy ended for every org and
    every shard holds a verified backup, or a rebuild of a shard whose copy cannot be made
    again."""


class ShardLost(RuntimeError):
    """A shard holds no longer the copies its backup would keep: step 8 stops, and the shard
    is rebuilt from main's tables (`rebuild`)."""


@dataclass
class Report:
    """What a run did: the namespaces it copied, the shards whose backup it verified, and
    whether step 9 ran to its end."""

    copied: list[str] = field(default_factory=list)
    backed_up: list[int] = field(default_factory=list)
    finished: bool = False


async def run() -> Report:
    """Take every Postgres-mode org through steps 1-7 (`cutover_org`), then steps 8 and 9,
    under the `content-cutover` lease; a run stopped anywhere starts again where it stopped,
    its verified namespaces and backups recorded. Nothing under ClickHouse alone, which has
    no content shards. CutoverMismatch, once every org is tried, when a namespace did not
    verify; steps 8 and 9 wait for a run in which every one does."""
    report = Report()
    if not pg.enabled():
        return report
    ch.set_query_tag("content_cutover")
    # Its statements name the tables the guard keeps every other reader from.
    with shard_replaced_tables.migrating():
        async with leases.cluster_lease(_LEASE, ttl_s=_LEASE_TTL_S):
            if await store.record(store.FINISHED) == pg_cursors.DONE:
                report.finished = True
                return report
            # A run stopped after step 9's drop has only the rest of step 9 left.
            if not await store.heads_dropped():
                copied_at = await _copy_all(report)
                report.backed_up = await back_up_all(copied_at)
            await finish()
            report.finished = True
    return report


async def _copy_all(report: Report) -> datetime:
    """Run steps 1-7 for every org, the namespaces copied added to `report`; when they last
    ended for every org. Once they first ended the deployment may serve, and a namespace it
    makes lives on its shard alone, so later runs copy only what `_copy_again` names."""
    if await store.record(store.FIRST_COPIED):
        return await _copy_again(report)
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
    # The first end before the last: a run stopped between them takes `_copy_again`.
    await store.set_record(store.FIRST_COPIED, copied_at.isoformat())
    await store.set_record(store.COPIED, copied_at.isoformat())
    return copied_at


async def _copy_again(report: Report) -> datetime:
    """Steps 1-7 again, once they first ended, for each namespace that a document head or a
    sync member of main names and that has no verified copy, such as one main took its first
    writes into since; when they last ended. One whose shard may hold writes served since
    the first end is refused (`_check_unserved`). The last end is cleared before the first
    such copy and recorded anew after the last, so until a run records it step 9 refuses and
    every shard's backup waits to verify against it."""
    owed = await store.unverified()
    last = await store.record(store.COPIED)
    if last and not owed:
        return datetime.fromisoformat(last)
    if last:
        await store.set_record(store.COPIED, "")
    first = datetime.fromisoformat(await store.record(store.FIRST_COPIED))
    refused = []
    for org, namespace in owed:
        try:
            await _check_unserved(org, namespace, first)
            if await content_cutover.cutover_namespace(org, namespace):
                report.copied.append(quoted_scope(org, namespace))
        except CutoverMismatch as e:
            log.warning("content cutover: %s", e)
            refused.append(quoted_scope(org, namespace))
    if refused:
        raise content_cutover.refusal(refused)
    copied_at = datetime.now(UTC)
    await store.set_record(store.COPIED, copied_at.isoformat())
    return copied_at


async def _check_unserved(org: str, namespace: str, first: datetime) -> None:
    """CutoverMismatch when the namespace has a directory row and its shard may hold writes
    the deployment served since the copy first ended at `first`: its batch log holds a row
    of it since, or no longer reaches back that far. A copy starts again from nothing, so it
    would delete those writes for main's rows."""
    entries = await content_directory.org_entries(org, [namespace])
    if not entries:
        return
    [entry] = entries
    if not _logs_reach(first):
        why = "the batch logs no longer reach back to it"
    elif await batch_logs.written_since(
        ch.get_client(), entry.org_id, entry.ns_id, first - content_restore.LOG_MARGIN
    ):
        why = "its batch log holds writes since"
    else:
        return
    raise CutoverMismatch(
        f"{entry.quoted()} is not copied again: its shard may hold writes served since the "
        f"copy first ended at {first.isoformat()}, which a copy from main's tables would "
        f"delete ({why}); once its shard holds what it should, record it verified "
        "(`knowledge.store.content_cutover.set_done`)"
    )


def _logs_reach(first: datetime) -> bool:
    """Whether the batch logs still hold every row written since the copy first ended at
    `first`, read from `content_restore.LOG_MARGIN` before it as a replay reads them: they
    are kept `BATCH_LOG_DAYS`."""
    since = first - content_restore.LOG_MARGIN
    return datetime.now(UTC) - since < timedelta(days=backups.BATCH_LOG_DAYS)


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
    the copy last ended at `copied_at` or after the last restore of the shard, and record it
    verified for that end. ShardLost for a shard that holds no longer a copied namespace's
    `placement` row, before the backup started or after it completed. The shards whose
    backup it verified."""
    copy = copied_at.isoformat()
    registry = await content_directory.registry()
    ended = (await content_restores.restores()).ended
    verified = []
    for shard_id, entries in (await _migrated()).items():
        if await store.record(store.BACKED_UP, str(shard_id)) == copy:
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
        await store.set_record(store.BACKED_UP, copy, str(shard_id))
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
    ledger since the copy first ended replay and they serve again. Under the
    `content-cutover` lease, so no run verifies or drops meanwhile. CutoverRefused before
    step 7 first ended for every org, once the shard's backup verified against the copy's
    last end, once the batch logs no longer reach back to the copy's first end, or once
    step 9 dropped main's tables."""
    async with leases.cluster_lease(_LEASE, ttl_s=_LEASE_TTL_S):
        first = await store.record(store.FIRST_COPIED)
        if not first:
            raise CutoverRefused("the cutover's copy has not ended: run it again")
        last = await store.record(store.COPIED)
        if last and await store.record(store.BACKED_UP, str(shard_id)) == last:
            raise CutoverRefused(
                f"content shard {shard_id}'s backup verified: restore it from that"
            )
        if await store.heads_dropped():
            raise CutoverRefused("step 9 dropped main's document tables: restore from a backup")
        # The deployment may have written to the shard since the copy first ended.
        first_end = datetime.fromisoformat(first)
        if not _logs_reach(first_end):
            raise CutoverRefused(
                f"the batch logs no longer reach back to the copy's first end at {first}, "
                f"so a replay onto main's tables would miss writes: restore content shard "
                f"{shard_id} from its newest backup (`content_restore.restore_shard`)"
            )
        base = content_restore.Base("cutover", first_end, _copy_onto)
        return await content_restore.restore_shard(
            shard_id, warehouse, database=database, base=base
        )


async def _copy_onto(target: int, entries: Sequence[Entry]) -> None:
    """Steps 2-7 of each of `entries` again, onto shard `target`, its row pointed there. Its
    reads of main's document tables pass the guard on them (`migrating`)."""
    c = await content_directory.writer_client(target)
    with shard_replaced_tables.migrating():
        for entry in entries:
            if len(entry.shards) != 1:
                raise CutoverRefused(f"{entry.quoted()} spans shards since its copy")
            waiting = await content_cutover.user_waits(entry.org, entry.namespace)
            onto = replace(entry, shards=tuple(replace(r, shard=target) for r in entry.shards))
            await content_cutover.copy_namespace(c, onto, target, waiting)


# -- step 9: what the cell kept of the copies goes -----------------------------------------


async def finish() -> None:
    """Step 9: CutoverRefused before the copy ended for every org or while a run copies
    again, while a namespace that a document head or a sync member of main names has no
    verified copy, or while a shard that holds copies lacks a backup verified since the
    copy's last end (`_check_finishable`). Else, for each migrated namespace, main's waits
    its shard holds written done and its originals deleted from main's store; its
    documents-class rows deleted from each census table that keeps other classes beside
    them; every table of the guard emptied; then each org's document content keys deleted
    and the Postgres tables content shards replace dropped. A run stopped after the drop
    does the rest again, and the refusals it checked before it are not checked again."""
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
            if ns in entries:
                await _settle_waits(entries[ns])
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
    each org's namespaces verified (`store.COPIED`), and while a run copies them again;
    while a namespace that a document head or a sync member of main names has no verified
    copy; and for shards that hold copies with no backup verified since the copy's last end.
    A namespace made since the copy, on its shard from the start, holds no rows of main's
    and is not waited for."""
    copied = await store.record(store.COPIED)
    if not copied:
        raise CutoverRefused("the cutover's copy has not ended for every org: run it again")
    owed = await store.unverified()
    if owed:
        listed, unlisted = leading_names(quoted_scope(org, ns) for org, ns in owed)
        raise CutoverRefused(
            f"namespaces with documents on main and no verified copy, {len(owed)} in all: "
            f"{listed}{', ...' if unlisted else ''}; run the cutover again"
        )
    lacking = [
        str(s) for s in await _migrated() if await store.record(store.BACKED_UP, str(s)) != copied
    ]
    if lacking:
        raise CutoverRefused(f"content shards with no verified backup: {', '.join(lacking)}")


async def _settle_waits(entry: Entry) -> None:
    """Write done each of main's waiting rows of `entry`'s namespace whose waits its shards
    hold; one they do not is left and logged."""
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
        if waits <= held:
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
    "finish",
    "rebuild",
    "run",
]
