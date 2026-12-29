"""An org deletion's steps on content shards (docs/architecture/content-shards.md#deleting-an-org),
which the org_delete job runs on a cell, the only place an org has a content namespace:
ClickHouse-only and Loom Lite never import this module.

1. The content key step, before the job's Postgres batches (`key_step`): each namespace's
   writers are stopped and its rows left out of every read, then one Postgres transaction
   deletes the org's source keys, hold keys and held source keys. From its commit no sealed
   byte of the org opens, in a shard, a batch log or a backup, held versions included: org
   deletion is outside hold scope. The org's wraps stay for main's key batch, since they
   wrap its memory and journal keys too.
2. The content shard step, after the batches (`shard_step`): on pooled shards the masking
   pass drops the org's namespaces whole and turns their `placement` rows `dropped`, ids
   only, which the step waits for; each dedicated shard's namespaces get id-only `dropped`
   rows on a pooled shard, then its database is dropped and, where Loom backs it up, its
   backups deleted; each dedicated warehouse's services drop their filesystem caches, read
   back empty on every replica. Then the directory rows go (`content_directory.forget_org`).

Both repeat from the start when run again, so a deletion stopped anywhere resumes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from server.core import content_directory, content_placement, election_fence
from server.core.content_directory import Entry, Shard, Warehouse
from server.core.content_placement import Placed
from server.erasure.store import org_content, org_scope
from server.erasure.store import org_deletions as store
from server.erasure.store.org_deletions import PG_BATCHES, Deletion
from server.knowledge.app import content_backups, content_erasure, content_writer
from server.settings import settings

log = logging.getLogger(__name__)

_PROBE_S = 10.0  # not a setting: a bound on one diagnostic read, not on serving


async def key_step(record: Deletion) -> None:
    """Step 1 for `record`'s org, which then moves to its Postgres batches: each namespace
    stopped (`_stop`), then one transaction deletes the org's content keys, keeps its
    content id on the record with, the first time, the commit's time as `unreadable_at`,
    and moves the step."""
    org = record.org
    org_id, _ = await content_directory.org_places(org)
    for entry in await content_directory.org_entries(org):
        await _stop(entry)
    async with election_fence.transaction() as conn:
        await org_scope.delete_content_keys(conn, org)
        if org_id is not None:
            record.content = {**(record.content or {}), "org_id": org_id}
            if record.unreadable_at is None:
                record.unreadable_at = await conn.fetchval("SELECT clock_timestamp()")
        record.step, record.cursor = PG_BATCHES, None
        await store.save(record, conn)


async def _stop(entry: Entry) -> None:
    """No write of `entry`'s namespace lands from here and no read serves it: under every
    writer lease of the namespace, its `placement` row on each shard that holds its rows,
    or takes them in a move, turns `dropping` one generation up, read back, then its
    directory row turns `dropping`, which a writer's lease take refuses."""
    shards = list(dict.fromkeys((*entry.shard_ids(), *(r.shard for r in entry.target))))
    buckets = range(entry.writer_buckets)
    async with content_writer.operation_leases(entry.org, entry.namespace, buckets, entry=entry):
        await content_erasure.mark_dropping(entry, shards)
        if entry.state != "dropping":
            async with content_directory.writing() as w:
                await content_directory.set_state(w, entry.org, entry.namespace, "dropping")


async def shard_step(record: Deletion) -> bool:
    """Step 2 for `record`'s org: True once no content shard holds a row of it and its
    directory rows are gone, False while the masking pass has not dropped its namespaces on
    a pooled shard yet. An org with no content id has nothing to do."""
    if not record.content:
        return True
    org, org_id = record.org, int(record.content["org_id"])
    _, places = await content_directory.org_places(org)
    registry = await content_directory.registry()
    dedicated = sorted(
        (s for s in registry.shards.values() if s.kind == "dedicated" and s.org == org),
        key=lambda s: s.shard,
    )
    own = {s.shard for s in dedicated}
    pooled = {shard: ns_ids for shard, ns_ids in places.items() if shard not in own}
    if not await _pooled_dropped(org_id, pooled):
        return False
    warehouses = {s.warehouse: registry.warehouses[s.warehouse] for s in dedicated}
    keeper = await _keeper(registry) if dedicated else 0
    for shard in dedicated:
        warehouse = warehouses[shard.warehouse]
        ns_ids = places.get(shard.shard, [])
        if not await _drop_dedicated(org_id, shard, warehouse, ns_ids, keeper):
            return False
    for warehouse in warehouses.values():
        if not await _caches_dropped(warehouse):
            return False
    await _dropped(record, list(warehouses.values()))
    names = [w["name"] for w in record.content.get("warehouses", [])]
    await content_directory.forget_org(org, org_id, names, settings.org_delete_batch_rows)
    return True


async def _pooled_dropped(org_id: int, pooled: dict[int, list[int]]) -> bool:
    """Whether the org's every `placement` row on each pooled shard of `pooled` reads
    `dropped`: the masking pass's drop of each namespace has returned."""
    for shard_id, ns_ids in sorted(pooled.items()):
        c = await content_directory.writer_client(shard_id)
        found = await content_placement.rows(c, org_id, ns_ids)
        if any(found.get(n) is None or found[n].state != "dropped" for n in ns_ids):
            return False
    return True


async def _keeper(registry: Any) -> int:
    """The pooled shard that keeps a dedicated shard's namespaces' ids once its database is
    dropped: the cell's first pooled shard a pass walks, which a Postgres restore's
    reconcile reads."""
    pooled: list[int] = [
        s.shard
        for s in registry.shards.values()
        if s.kind == "pooled" and s.state != content_directory.REPLACED
    ]
    if not pooled:
        raise RuntimeError(
            "this cell has no pooled content shard to keep a dropped dedicated shard's ids"
        )
    return min(pooled)


async def _drop_dedicated(
    org_id: int, shard: Shard, warehouse: Warehouse, ns_ids: list[int], keeper: int
) -> bool:
    """Drop dedicated shard `shard` of `warehouse`: the `placement` rows of its namespaces
    `ns_ids` written `dropped`, ids only and naming this cell, on pooled shard `keeper`, and
    read back, then its database dropped, then, where Loom backs it up, its backups deleted.
    False while its service still takes a backup of it. Once its database is gone its ids
    are kept already: they went in before the drop."""
    kept = await content_directory.writer_client(keeper)
    if ns_ids and not await _ids_kept(kept, org_id, ns_ids):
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
    if warehouse.cloud_service:
        return True
    return await content_backups.forget_dropped(shard, service)


async def _ids_kept(c: Any, org_id: int, ns_ids: list[int]) -> bool:
    found = await content_placement.rows(c, org_id, ns_ids)
    return all(n in found and found[n].state == "dropped" for n in ns_ids)


async def _caches_dropped(warehouse: Warehouse) -> bool:
    """Drop the filesystem cache of each service of `warehouse`, which held only the org's
    shards, whole: True once every replica of each reads back no cached byte. A replica
    that does not answer fails the read, and holds the deletion open."""
    for c in await content_directory.service_clients(warehouse):
        await org_content.drop_cache(c)
        replicas, cached = await org_content.cached_bytes(c)
        if not replicas or cached:
            log.info(
                "org_delete: warehouse %s still caches %d bytes on %d replica(s)",
                warehouse.name,
                cached,
                replicas,
            )
            return False
    return True


async def _dropped(record: Deletion, warehouses: list[Warehouse]) -> None:
    """Keep on the record, before the directory rows go, the dedicated warehouses whose
    services `loom doctor` lists for deletion once their backups expired, and, the first
    time, when the org's shard rows were dropped and when its last backup expires: one
    backup window after the next base backup's, `2 × content_backup_window_days`."""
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
    if record.dropped_at is None:
        now: datetime = await store.clock()
        record.dropped_at = now
        record.backups_expire_at = now + timedelta(days=2 * settings.content_backup_window_days)
    await store.save(record)


async def findings() -> list[tuple[str, str]]:
    """For `loom doctor`: each dedicated warehouse an org deletion dropped whose backups
    have expired and one of whose services still answers within `_PROBE_S` (WARN): kept
    empty until then, so every backup that held the org's rows aged out while the service
    that holds them still existed, it is the operator's to delete now. A provider is not
    relied on to purge a deleted service's backups."""
    found = []
    for org, expired, warehouses in await store.dropped_warehouses():
        for named in warehouses:
            services = [str(s) for s in named.get("services", [])]
            if not services or not await _answers(services):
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
                one = Warehouse("", endpoint, endpoint)
                (c,) = await content_directory.service_clients(one)
                await c.query_one("SELECT 1 AS one")
            return True
        except Exception as e:  # noqa: BLE001 — a deleted service does not answer
            log.info("org_delete: service %s of a dropped warehouse not read: %r", endpoint, e)
    return False
