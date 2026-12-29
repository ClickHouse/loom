"""`loom content shard add`: register a content shard, pooled or dedicated to one org, a
database of a warehouse, and the warehouse with its services when it is new
(docs/architecture/content-directory.md#dedicated-shards). Postgres authority only.

The run checks the shard against the registry first, as `register_shard` would, then
registers the warehouse when it is new, applies the content migrations to the shard's
database on the warehouse's writer service, and registers the shard last, `active`: no
namespace is placed on it before its tables exist. A run that stopped midway is run again
as it was; once the shard is registered, a run that names its database, kind and org
registers nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from server.core import content_directory
from server.core.content_directory import Shard, ShardRefused
from server.core.schema import content_migrate
from server.settings import settings

__all__ = ["Plan", "ShardRefused", "add", "plan"]


@dataclass(frozen=True)
class Plan:
    """What a run registers: shard `database` of `warehouse`, `kind` (`dedicated` to `org`,
    or `pooled`) at `target_bytes`, and the warehouse with `writer` and `search` when
    `new_warehouse`. `shard` is the shard registered already, 0 while there is none."""

    warehouse: str
    database: str
    kind: str
    org: str
    target_bytes: int
    new_warehouse: bool
    writer: str = ""
    search: str = ""
    cloud_service: str = ""
    shard: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "shard": self.shard,
            "warehouse": self.warehouse,
            "database": self.database,
            "kind": self.kind,
            "org": self.org,
            "target_bytes": self.target_bytes,
            "registers_warehouse": self.new_warehouse,
        }


async def plan(
    warehouse: str,
    database: str,
    *,
    org: str = "",
    target_bytes: int = 0,
    writer: str = "",
    search: str = "",
    cloud_service: str = "",
) -> Plan:
    """The run for shard `database` of `warehouse`: dedicated to `org` when one is named,
    else pooled, at `target_bytes` or else `content_shard_target_bytes`. A warehouse not
    registered takes its `writer` service endpoint, its `search` one (the writer's when
    '') and the ClickHouse Cloud service whose backups hold it; a registered one takes
    none, or the ones it has. ShardRefused for what `register_shard` refuses, for a new
    warehouse with no writer and for other services than a registered one's."""
    kind = "dedicated" if org else "pooled"
    target = target_bytes or settings.content_shard_target_bytes
    registry = await content_directory.registry()
    found = registry.warehouses.get(warehouse)
    if found is None and not writer:
        raise ShardRefused(f"warehouse {warehouse} is not registered: name its --writer")
    named = (writer, search or writer, cloud_service)
    if found is not None and writer and named != (found.writer, found.search, found.cloud_service):
        raise ShardRefused(f"warehouse {warehouse} is registered with other services")
    held = [s for s in registry.shards.values() if s.warehouse == warehouse]
    same = next((s for s in held if s.database == database), None)
    if same is not None and (same.kind, same.org) == (kind, org):
        return Plan(warehouse, database, kind, org, same.target_bytes, False, shard=same.shard)
    others = [(s.kind, s.org, s.database) for s in held]
    content_directory.check_shard(kind, org, database, target, others)
    return Plan(
        warehouse,
        database,
        kind,
        org,
        target,
        found is None,
        writer,
        search or writer,
        cloud_service,
    )


async def add(run: Plan) -> Plan:
    """Do `run`: the warehouse when new, the shard's schema, then the shard. The run as
    done, naming its shard; a run planned again from there registers nothing."""
    if run.shard:
        return run
    if run.new_warehouse:
        async with content_directory.writing() as w:
            await content_directory.register_warehouse(
                w, run.warehouse, run.writer, run.search, cloud_service=run.cloud_service
            )
    warehouse = await content_directory.get_warehouse(run.warehouse)
    # Not registered yet: the shard's route, from its warehouse's writer service.
    unregistered = Shard(0, run.kind, run.org, run.warehouse, run.database, "", run.target_bytes)
    await content_migrate.apply_at(*content_directory.writer_route(unregistered, warehouse))
    async with content_directory.writing() as w:
        shard = await content_directory.register_shard(
            w, run.kind, run.org, run.warehouse, run.database, run.target_bytes
        )
    return replace(run, shard=shard)
