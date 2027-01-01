"""An org deletion's steps on content shards (docs/architecture/content-shards.md#deleting-an-org),
which the org_delete job runs on a cell, the only place an org has a content namespace:
ClickHouse-only and Loom Lite never import this module.

1. The content key step, before the job's Postgres batches (`key_step`): each namespace's
   unflipped move aborted, its writers stopped and its rows left out of every read, in name
   order, a pass that runs out of time going on at the next, then one Postgres transaction
   deletes the org's source keys, hold keys and held source keys. From its commit no sealed
   byte of the org opens, in a shard, a batch log or a backup, held versions included: org
   deletion is outside hold scope. The org's wraps stay for main's key batch, since they
   wrap its memory and journal keys too.
2. The content shard step, after the batches (`shard_step`): on pooled shards the masking
   pass drops the org's namespaces whole, and the copies their moves left, and turns their
   `placement` rows `dropped`, ids only; the step waits until every row of the org reads
   so on each pooled shard the directory or one of the org's moves names. Then it reads
   the Cloud backup configurations, and each dedicated warehouse's services drop their
   filesystem caches and read them back, so a cell that cannot do either waits with every
   database in place. Each dedicated shard's namespaces get id-only `dropped` rows on a
   pooled shard, then its database is dropped and, where Loom backs it up, its backups
   deleted; the caches are dropped again and must read back empty on every replica. Each
   cache drop waits for the replicas at most the org's share of the pass
   (`org_delete._share`). Then the directory rows go (`content_directory.forget_org`).

Both can run again, so a deletion stopped anywhere resumes. The key step goes on after the
namespace the record's cursor keeps; `loom org erase`, which runs a deletion again, clears
the cursor and starts it from the first namespace. A key step run again after the shard
step dropped a dedicated database leaves that shard out. The shard step repeats from the
start.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from server.clients import clickhouse_cloud
from server.core import ch, ch_errors, content_directory, content_placement, election_fence
from server.core.content_directory import Entry, Shard, ShardRefused, Warehouse
from server.core.content_placement import Placed
from server.core.listed_names import quoted_name
from server.erasure.store import org_content, org_scope
from server.erasure.store import org_deletions as store
from server.erasure.store.org_deletions import PG_BATCHES, Deletion
from server.knowledge.app import (
    content_backups,
    content_erasure,
    content_move_abort,
    content_writer,
)
from server.settings import settings

log = logging.getLogger(__name__)

_PROBE_S = 10.0  # not a setting: a bound on one diagnostic read, not on serving


class PassTooShort(Exception):
    """The move abort or drop of the namespace that leads a pass's key step ran past the
    pass's time left: the step fails, which counts a round."""


async def key_step(
    record: Deletion,
    left_s: Callable[[], float],
    *,
    abort_left_s: Callable[[], float],
    leads: Callable[[], bool],
) -> bool:
    """Step 1 for `record`'s org, which then moves to its Postgres batches: each namespace
    stopped (`_stop`) in name order, then one transaction deletes the org's content keys,
    keeps its content id on the record with, the first time, the commit's time as
    `unreadable_at`, and moves the step. `record` takes the saved values once the
    transaction committed. The record's cursor keeps the last namespace stopped: once the
    time `left_s` gives it runs out, the step saves the record and returns False before the
    next namespace, and the next pass goes on after that one.

    It does the same at a namespace whose move's abort or drop has a wait longer than the
    time `abort_left_s` gives (StillSending), which may outlast `left_s`'s. It asks `leads`
    at each namespace it reaches, which is True for the first one its pass's step reaches:
    that namespace's abort or drop is not refused for its wait, since a later pass would
    reach it no earlier, so a refusal could hold it at every pass. It is cut where the time
    `abort_left_s` gives runs out instead, which fails the step (PassTooShort). True once
    moved."""
    org = record.org
    org_id, _ = await content_directory.org_places(org)
    registry = await content_directory.registry()
    dedicated = {s.shard for s in _dedicated(registry.shards.values(), org)}
    stopped = (record.cursor or {}).get("stopped")
    # Sorted again: the cursor compares names in Python's order, not Postgres's collation.
    entries = sorted(await content_directory.org_entries(org), key=lambda e: e.namespace)
    # A namespace a pass before stopped has its directory row `dropping` already.
    entries = [e for e in entries if stopped is None or e.namespace > stopped]
    for entry in entries:
        if left_s() <= 0:
            await store.save(record)
            return False
        try:
            await _stop(entry, dedicated, abort_left_s=abort_left_s, leads=leads())
        except content_move_abort.StillSending as e:
            log.info("org_delete: org %r: namespace %r waits: %s", org, entry.namespace, e)
            await store.save(record)
            return False
        record.cursor = {"stopped": entry.namespace}
    moved = dataclasses.replace(record, step=PG_BATCHES, cursor=None)
    async with election_fence.transaction() as conn:
        await org_scope.delete_content_keys(conn, org)
        if org_id is not None:
            moved.content = {**(record.content or {}), "org_id": org_id}
            if moved.unreadable_at is None:
                moved.unreadable_at = await conn.fetchval("SELECT clock_timestamp()")
        await store.save(moved, conn)
    record.step, record.cursor = moved.step, moved.cursor
    record.content, record.unreadable_at = moved.content, moved.unreadable_at
    return True


async def _stop(
    entry: Entry, dedicated: set[int], *, abort_left_s: Callable[[], float], leads: bool
) -> None:
    """No write of `entry`'s namespace lands from here and no read serves it.

    1. As a namespace erasure does, a move found unflipped is aborted, so no run flips it
       after, and what an aborted move copied turns `dropping` on its target
       (`_stop_move`). An abort whose lease takes may run longer than the time
       `abort_left_s` gives, or a drop whose wait for the move's last announced write is
       longer, raises StillSending, and a later pass does it; where the namespace `leads`
       the pass, it runs until that time is out and raises PassTooShort then.
    2. Under every writer lease of the namespace, its `placement` row turns `dropping` one
       generation up and is read back, on each shard that holds its rows or keeps a flipped
       move's source copy. These leases come with no take wait: the org's stop wait has
       outlasted every writer of the org.
    3. Its directory row turns `dropping`, which a writer's lease take and a move's start
       refuse. ShardRefused instead when the row changed since the step read it, and the
       next pass stops the namespace as it is then: a move started since (the next pass
       aborts it), or a flip, a renumbering, a change of writer buckets or a restore, after
       which the marks of step 2 may miss a shard or a bucket, or sit below the row's new
       generation.

    A namespace whose directory row reads `dropping` already leaves out the org's
    `dedicated` shards: that row keeps reads and writes off it, and the shard step drops
    their databases whole, or has dropped them."""
    entry = await _stop_move(entry, abort_left_s, leads=leads)
    moved = await content_erasure.moved_from(entry)
    shards = list(dict.fromkeys((*entry.shard_ids(), *moved)))
    if entry.state == "dropping":
        shards = [s for s in shards if s not in dedicated]
        if not shards:
            return
    buckets = range(entry.writer_buckets)
    async with content_writer.operation_leases(
        entry.org, entry.namespace, buckets, entry=entry, waited=True
    ):
        await content_erasure.mark_dropping(entry, shards)
        if entry.state != "dropping":
            async with content_directory.writing() as w:
                found = await content_directory.lock_entry(w.conn, entry.org, entry.namespace)
                if found is not None and found.state == "moving":
                    raise ShardRefused(
                        "a move of the namespace started while the org deletion stopped it: "
                        "the next pass aborts it"
                    )
                if found is not None and not found.placed_like(entry):
                    raise ShardRefused(
                        "the namespace's directory row changed while the org deletion stopped "
                        "it: the next pass stops it as it is now"
                    )
                await content_directory.set_state(w, entry.org, entry.namespace, "dropping")


async def _stop_move(entry: Entry, left_s: Callable[[], float], *, leads: bool) -> Entry:
    """`content_erasure.stop_move` of `entry` within the pass's time left (`left_s`). An
    abort or drop that may wait longer raises StillSending, and a later pass does it, except
    where the namespace leads the pass: a later pass would reach it no earlier, so it is not
    refused for its wait but cut where that time runs out, which fails the step
    (PassTooShort). A wait longer than every pass, as a take's wait at the longest lease TTL
    with a write timeout of minutes, then leaves the deletion stuck after its rounds rather
    than the supervisor cancelling every pass inside the step."""
    if not leads:
        return await content_erasure.stop_move(entry, left_s=left_s)
    left = left_s()
    try:
        async with asyncio.timeout(left) as cut:
            return await content_erasure.stop_move(entry, left_s=None)
    except TimeoutError:
        if not cut.expired():
            raise
        raise PassTooShort(
            f"the move of content namespace {quoted_name(entry.namespace)} did not end in the "
            f"pass's {left:.0f}s left: a move abort's lease takes may wait "
            f"{content_writer.operation_wait_bound_s():.0f}s (content_writer_lease_ttl_seconds, "
            "ch_timeout_write_s)"
        ) from None


async def shard_step(record: Deletion, left_s: Callable[[], float]) -> bool:
    """Step 2 for `record`'s org: True once no content shard holds a row of it and its
    directory rows are gone. An org with no content id has nothing to do. False, logged,
    while it waits for one of these:

    - the masking pass to drop its namespaces, and the copies their moves left, on the
      pooled shards;
    - a pooled shard it reads, or a dedicated warehouse's service at its cache drop, to
      answer;
    - a ClickHouse Cloud service's backup configuration to be read, before any database
      drops;
    - a dedicated warehouse's caches to be dropped and read, before any database drops, and
      to read back empty after: each drop waits for the replicas at most the time `left_s`
      gives, and none starts once it ran out;
    - a backup its dedicated shard's service still takes."""
    if not record.content:
        return True
    org, org_id = record.org, int(record.content["org_id"])
    _, places = await content_directory.org_places(org)
    registry = await content_directory.registry()
    dedicated = _dedicated(registry.shards.values(), org)
    named = set(places) | await content_erasure.moved_shards(org)
    pooled = [s for s in _pooled(registry.shards.values()) if s in named]
    if not await _pooled_dropped(org, org_id, pooled, places):
        return False
    held = _held(registry.shards.values(), registry.warehouses, org)
    kept = await _backups_kept(held) if record.dropped_at is None else timedelta()
    if kept is None:
        return False
    keeper = _keeper(registry.shards.values()) if dedicated else 0
    warehouses = {s.warehouse: registry.warehouses[s.warehouse] for s in dedicated}
    for warehouse in warehouses.values():
        # Once before the databases drop, so a cell whose caches cannot be dropped and read
        # waits with every database in place; once after, when they must read back empty.
        if await _drop_caches(org, warehouse, left_s) is None:
            return False
    for shard in dedicated:
        warehouse = warehouses[shard.warehouse]
        ns_ids = places.get(shard.shard, [])
        if not await _drop_dedicated(org, org_id, shard, warehouse, ns_ids, keeper):
            return False
    for warehouse in warehouses.values():
        cached = await _drop_caches(org, warehouse, left_s)
        if cached is None:
            return False
        if cached:
            log.info("org_delete: warehouse %s still caches %d bytes", warehouse.name, cached)
            return False
    await _dropped(record, list(warehouses.values()), kept)
    names = [w["name"] for w in record.content.get("warehouses", [])]
    await content_directory.forget_org(org, org_id, names, settings.org_delete_batch_rows)
    return True


def _dedicated(shards: Iterable[Shard], org: str) -> list[Shard]:
    """`org`'s dedicated shards of `shards`, by id."""
    return sorted(
        (s for s in shards if s.kind == "dedicated" and s.org == org), key=lambda s: s.shard
    )


def _pooled(shards: Iterable[Shard]) -> list[int]:
    """The pooled shards of `shards` a pass walks, by id."""
    return sorted(
        s.shard for s in shards if s.kind == "pooled" and s.state != content_directory.REPLACED
    )


async def _pooled_dropped(
    org: str, org_id: int, pooled: list[int], places: dict[int, list[int]]
) -> bool:
    """Whether every `placement` row of the org on each of the `pooled` shards reads
    `dropped`, one for each namespace the directory `places` there among them: the masking
    pass's drop of each namespace has returned, and of each copy a move left, which the
    directory may not name (an aborted or reverted move's target, a source copy). The
    `pooled` shards are those the directory or a move of the org names: the deletion reads
    no pooled shard that never held a row of the org. False, logged, while one of them does
    not answer (`_logged_as_wait`)."""
    for shard_id in pooled:
        try:
            c = await content_directory.writer_client(shard_id)
            found = {p.ns_id: p.state for p in await content_placement.org_rows(c, org_id)}
        except Exception as e:
            # Only a shard that does not answer is a wait: any other failure raises.
            if _logged_as_wait(org, f"pooled shard {shard_id}", e):
                return False
            raise
        named = places.get(shard_id, [])
        if any(n not in found for n in named) or any(s != "dropped" for s in found.values()):
            log.info("org_delete: org %r waits for the masking pass on shard %d", org, shard_id)
            return False
    return True


def _logged_as_wait(org: str, what: str, e: Exception) -> bool:
    """Whether `e`, raised by a read of `what` (a pooled shard, or a service of a dedicated
    warehouse), shows it not answering, which this logs as the org's wait. A pooled shard
    lost for good waits until a whole restore replaces it, which `_pooled` then leaves out.
    Any other failure, such as a registry endpoint that is not `host:port`, is the caller's
    to raise, logged here with `what` and what failed under it: the step's round records the
    error's own text, which names neither."""
    cause = ch_errors.shard_cause(e)
    if not ch_errors.no_answer(cause):
        log.warning("org_delete: org %r fails on %s: %s", org, what, cause)
        return False
    log.warning("org_delete: org %r waits for %s, which does not answer: %s", org, what, cause)
    return True


def _keeper(shards: Iterable[Shard]) -> int:
    """The pooled shard of `shards` that keeps a dedicated shard's namespaces' ids once its
    database is dropped: the cell's first pooled shard a pass walks, which a Postgres
    restore's reconcile reads."""
    pooled = _pooled(shards)
    if not pooled:
        raise RuntimeError(
            "this cell has no pooled content shard to keep a dropped dedicated shard's ids"
        )
    return min(pooled)


async def _drop_dedicated(
    org: str, org_id: int, shard: Shard, warehouse: Warehouse, ns_ids: list[int], keeper: int
) -> bool:
    """Drop dedicated shard `shard` of `warehouse`: the `placement` rows of its namespaces
    `ns_ids` written `dropped`, ids only and naming this cell, on pooled shard `keeper`, and
    read back, then its database dropped, then, where Loom backs it up, its backups deleted.
    False, logged, while `keeper` does not answer its first read (`_logged_as_wait`), or
    while the service still takes a backup of the shard. Once its database is gone its ids
    are kept already: they went in before the drop."""
    try:
        kept = await content_directory.writer_client(keeper)
        done = not ns_ids or await _ids_kept(kept, org_id, ns_ids)
    except Exception as e:
        # Only a keeper that does not answer is a wait: any other failure raises.
        if _logged_as_wait(org, f"pooled shard {keeper}", e):
            return False
        raise
    if not done:
        c = await content_directory.writer_client(shard.shard)
        found = await content_placement.rows(c, org_id, ns_ids)
        cell = settings.cell_number
        dropped = [
            Placed(org_id, n, found[n].generation + 1 if n in found else 1, "dropped", cell, "", "")
            for n in ns_ids
        ]
        await content_placement.insert(kept, dropped)
        if not await _ids_kept(kept, org_id, ns_ids):
            raise RuntimeError("a pooled content shard did not take a dropped shard's ids")
    service = await content_directory.warehouse_client(shard.warehouse)
    await org_content.drop_database(service, shard.database)
    if warehouse.cloud_service or await content_backups.forget_dropped(shard, service):
        return True
    log.info("org_delete: org %r waits for a backup of shard %d", org, shard.shard)
    return False


async def _ids_kept(c: ch.ContentShardClient, org_id: int, ns_ids: list[int]) -> bool:
    found = await content_placement.rows(c, org_id, ns_ids)
    return all(n in found and found[n].state == "dropped" for n in ns_ids)


async def _drop_caches(org: str, warehouse: Warehouse, left_s: Callable[[], float]) -> int | None:
    """Drop the filesystem cache of each service of `warehouse`, which holds only `org`'s
    shards, whole, on every replica of `ch_cluster`, and read back the bytes they still
    cache. None, logged, while one is not read: a service that does not answer the connect
    (`_logged_as_wait`), a replica that does not answer, or a cluster a service does not
    know, fails the read, and one replica's answer is never taken for the service's. So does
    a ClickHouse Cloud warehouse with no cluster set, whose endpoint balances over its
    replicas. Any other failure to reach a service, such as an endpoint that is not
    `host:port`, raises. Each drop waits for the replicas at most the time `left_s` gives,
    and fails past it; none starts once that time ran out."""
    if warehouse.cloud_service and not settings.ch_cluster:
        log.warning(
            "org_delete: warehouse %s is a ClickHouse Cloud service, one endpoint over its "
            "replicas: set LOOM_CH_CLUSTER so the deletion reads each replica's cache",
            warehouse.name,
        )
        return None
    try:
        clients = await content_directory.service_clients(warehouse)
    except Exception as e:
        # Only a service that does not answer is a wait: any other failure raises.
        if _logged_as_wait(org, f"a service of warehouse {warehouse.name}", e):
            return None
        raise
    total = 0
    for c in clients:
        wait_s = left_s()
        if wait_s <= 0:
            log.info(
                "org_delete: warehouse %s's caches wait for the next pass: "
                "the org's time in this pass ran out",
                warehouse.name,
            )
            return None
        try:
            await org_content.drop_cache(c, wait_s)
            replicas, cached = await org_content.cached_bytes(c)
        except Exception as e:  # noqa: BLE001 — an unread cache holds the step, not a round
            log.warning("org_delete: warehouse %s's caches not read: %s", warehouse.name, e)
            return None
        if not replicas:
            log.warning("org_delete: no replica of warehouse %s read its cache", warehouse.name)
            return None
        total += cached
    return total


def _held(shards: Iterable[Shard], warehouses: dict[str, Warehouse], org: str) -> list[Warehouse]:
    """Of `warehouses`, those that may have held `org`'s rows: the warehouses of the pooled
    `shards`, off which a namespace moved leaves its rows in their backups, and of its own
    dedicated ones. Another org's dedicated warehouse holds only that org's shards."""
    names = {s.warehouse for s in shards if s.kind == "pooled" or s.org == org}
    return [warehouses[n] for n in sorted(names)]


async def _backups_kept(warehouses: Iterable[Warehouse]) -> timedelta | None:
    """How long after the drops a backup of `warehouses` that held the org's rows may still
    be kept: two `content_backup_window_days` where Loom backs shards up (one window after
    the next base backup's), and where a ClickHouse Cloud service does, its backup period
    and retention from its configuration, so a backup under way at the drops is counted
    too; the longest of them. None, logged, when a configuration is not read."""
    kept = timedelta(days=2 * settings.content_backup_window_days)
    for w in warehouses:
        if not w.cloud_service:
            continue
        try:
            configured = await clickhouse_cloud.backup_configuration(w.cloud_service)
        except clickhouse_cloud.CloudApiError as e:
            log.warning("org_delete: the backup configuration of %s not read: %s", w.name, e)
            return None
        hours = configured.period_hours + configured.retention_hours
        kept = max(kept, timedelta(hours=hours))
    return kept


async def _dropped(record: Deletion, warehouses: list[Warehouse], kept: timedelta) -> None:
    """Keep on the record, before the directory rows go, the dedicated warehouses whose
    services `loom doctor` lists for deletion once their backups expired, and, the first
    time, when the org's shard rows were dropped and, `kept` later, when its last backup
    expires (`_backups_kept`)."""
    if record.dropped_at is None:
        now: datetime = await store.clock()
        record.dropped_at, record.backups_expire_at = now, now + kept
    content = dict(record.content or {})
    named = {w["name"]: w for w in content.get("warehouses", [])}
    for w in warehouses:
        named[w.name] = {
            "name": w.name,
            "services": list(dict.fromkeys((w.writer, w.search))),
            "cloud_service": w.cloud_service,
        }
    content["warehouses"] = [named[n] for n in sorted(named)]
    record.content = content
    await store.save(record)


async def findings() -> list[tuple[str, str]]:
    """For `loom doctor`: each dedicated warehouse an org deletion dropped whose backups
    have expired and one of whose services still answers within `_PROBE_S` (WARN): kept
    empty until then, so every backup that held the org's rows aged out while the service
    that holds them still existed, it is the operator's to delete now. A provider is not
    relied on to purge a deleted service's backups. The warehouses are probed side by side:
    the services of deleted orgs stop answering, and one after another their probes would
    outlast the doctor's line."""
    dropped = [
        (org, expired, named, [str(s) for s in named.get("services", [])])
        for org, expired, warehouses in await store.dropped_warehouses()
        for named in warehouses
    ]
    answered = await asyncio.gather(*(_answers(services) for *_, services in dropped))
    found = []
    for (org, expired, named, services), answers in zip(dropped, answered, strict=True):
        if not answers:
            continue
        cloud = named.get("cloud_service") or ""
        which = f"ClickHouse Cloud service {cloud}" if cloud else "services"
        found.append(
            (
                content_backups.WARN,
                f"warehouse {named['name']} of deleted org {org} holds no database, and its "
                f"backups expired at {expired.isoformat()}: delete its {which} "
                f"({', '.join(services)})",
            )
        )
    return found


async def _answers(services: list[str]) -> bool:
    """Whether a service at one of `services` (`host:port`) answers within `_PROBE_S`."""
    for endpoint in dict.fromkeys(services):
        try:
            async with asyncio.timeout(_PROBE_S):
                c = await content_directory.endpoint_client(endpoint)
                await c.query_one("SELECT 1 AS one")
            return True
        except Exception as e:  # noqa: BLE001 — a deleted service does not answer
            log.info("org_delete: service %s of a dropped warehouse not read: %r", endpoint, e)
    return False
