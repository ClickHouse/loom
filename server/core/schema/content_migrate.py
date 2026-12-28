"""The content shards' schema: the numbered files of `schemas/content_migrations/`, applied
to each shard's database on its warehouse's writer service, against that database's own
`_migrations` ledger (docs/architecture/content-directory.md).

The rules are the journal's (docs/development/migrations.md): additive only, and an applied
file never edited; a ledger row whose checksum no longer matches its file refuses. A file
that changes a sort-key column or the index granularity makes the table again, and refuses
first on a shard where it holds a row (docs/architecture/content-shards.md#the-schema).

The runner refuses a self-managed database on more than one host before it makes any
table, since there sequential consistency covers only quorum inserts
(docs/architecture/content-shards.md). It fills in `{free_entries_to_lower_merges}` with the
writer service's merge pool entries less `MERGES_AT_CEILING`, so that ClickHouse lowers the
largest merge once fewer entries are free, and on every run sets that figure again on each
table whose figure differs: ClickHouse checks it against the pool only at CREATE and ALTER,
so a table keeps the figure of the pool it was made on.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch, content_directory
from server.core.hashing import sha256_text
from server.core.paths import CONTENT_MIGRATIONS_DIR
from server.core.schema.journal import sorted_migrations, split_statements

_LEDGER = (
    "CREATE TABLE IF NOT EXISTS _migrations (filename String, checksum String, "
    "applied_at DateTime64(3) DEFAULT now64(3)) "
    "ENGINE = ReplacingMergeTree(applied_at) ORDER BY filename "
    "SETTINGS non_replicated_deduplication_window = 1000"
)

# The writer service's merge pool: `BackgroundMergesAndMutationsPoolSize` is the task count
# ClickHouse checks a table's `number_of_free_entries_in_pool_to_lower_max_size_of_merge`
# against, which `system.server_settings` overstates where the server lowered its pool.
# `cloud_mode` and a `Shared` database engine name ClickHouse Cloud.
_SERVICE = (
    "SELECT toUInt8(getSettingOrDefault('cloud_mode', false)) AS cloud, "
    "(SELECT any(engine) FROM system.databases WHERE name = {database:String}) AS engine, "
    "(SELECT count() FROM system.clusters WHERE cluster = {database:String}) AS hosts, "
    "(SELECT toUInt64(any(value)) FROM system.metrics "
    "WHERE metric = 'BackgroundMergesAndMutationsPoolSize') AS pool"
)
_FREE_ENTRIES = "{free_entries_to_lower_merges}"
_FIGURE = "number_of_free_entries_in_pool_to_lower_max_size_of_merge"
# Each table's figure as its definition holds it, '' for a table that sets none.
_FIGURES = (
    f"SELECT name, extract(create_table_query, '{_FIGURE} = ([0-9]+)') AS figure "
    "FROM system.tables WHERE database = currentDatabase()"
)
# The merges the writer service's cache headroom holds at the merge ceiling
# (docs/architecture/content-shards.md#settings); the
# `merge_total_max_bytes_to_prewarm_cache` of `heads` and `vectors` is as many merges at
# their ceilings, and a new value comes with a migration that alters them all.
MERGES_AT_CEILING = 6


class ContentMigrationDrift(RuntimeError):
    """A content migration applied to a shard was edited since."""


class ContentShardReplicated(RuntimeError):
    """A self-managed shard database on more than one host."""


def migration_files(mig_dir: Path = CONTENT_MIGRATIONS_DIR) -> list[Path]:
    return sorted_migrations(mig_dir.glob("*.sql"))


def plan(applied: dict[str, str], files: list[Path]) -> list[Path]:
    """The files still to apply; raises ContentMigrationDrift on an edited one."""
    for f in files:
        digest = applied.get(f.name)
        if digest is not None and digest != sha256_text(f.read_text()):
            raise ContentMigrationDrift(f"applied content migration {f.name} was edited")
    return [f for f in files if f.name not in applied]


def refuse_replicated(service: Mapping[str, Any], database: str) -> None:
    """Raise ContentShardReplicated for a self-managed `database` on more than one host, on
    a writer service whose `_SERVICE` row is `service`. A host is a replica of a shard of
    the database's cluster, so every replica and every shard counts, an inactive one too: it
    comes back."""
    cloud = int(service["cloud"]) == 1 or service["engine"] == "Shared"
    if not cloud and service["engine"] == "Replicated" and int(service["hosts"]) > 1:
        raise ContentShardReplicated(
            f"content shard database {database} is on {int(service['hosts'])} hosts; "
            "a self-managed shard takes one"
        )


def free_entries(service: Mapping[str, Any]) -> int:
    """The `{free_entries_to_lower_merges}` of a writer service whose `_SERVICE` row is
    `service`: its merge pool entries less `MERGES_AT_CEILING`, at least 0."""
    return max(int(service["pool"]) - MERGES_AT_CEILING, 0)


def statements(text: str, free: int) -> list[str]:
    """A content migration's statements with the pool placeholder filled in."""
    return [s.replace(_FREE_ENTRIES, str(free)) for s in split_statements(text)]


async def set_figure(c: ch.ContentShardClient, free: int) -> list[str]:
    """Set `number_of_free_entries_in_pool_to_lower_max_size_of_merge` to `free` on each
    table of the shard whose figure differs. The tables set."""
    rows = await c.query_all(_FIGURES)
    stale = sorted(str(r["name"]) for r in rows if str(r["figure"]) not in ("", str(free)))
    for name in stale:
        await c.execute(f"ALTER TABLE {quote_identifier(name)} MODIFY SETTING {_FIGURE} = {free}")
    return stale


async def apply_at(
    host: str, port: int, database: str, files: list[Path] | None = None
) -> list[str]:
    """Create `database` on the writer service at `host:port`, set every table's merge
    figure to its pool and apply the files it lacks. A self-managed database on more than
    one host raises ContentShardReplicated before any table is made. The names applied."""
    # The `default` database only for these statements: its client is closed after them.
    admin = ch.ContentShardClient(host, port, "default")
    await admin.connect_once()
    try:
        await admin.execute(f"CREATE DATABASE IF NOT EXISTS {quote_identifier(database)}")
        [service] = await admin.query_all(_SERVICE, {"database": database})
    finally:
        await admin.disconnect()
    refuse_replicated(service, database)
    free = free_entries(service)
    c = await ch.content_shard_client(host, port, database)
    await c.execute(_LEDGER)
    # Before the files: an ALTER of a table whose figure is above the pool is refused.
    await set_figure(c, free)
    rows = await c.query_all("SELECT filename, checksum FROM _migrations FINAL")
    todo = plan({str(r["filename"]): str(r["checksum"]) for r in rows}, files or migration_files())
    for f in todo:
        text = f.read_text()
        for statement in statements(text, free):
            await c.execute(statement)
        await c.insert("_migrations", [{"filename": f.name, "checksum": sha256_text(text)}])
    return [f.name for f in todo]


async def apply_shard(shard_id: int) -> list[str]:
    """Apply the content migrations to registered shard `shard_id`, on its warehouse's
    writer service, which runs the merges the figure bounds."""
    shard = await content_directory.get_shard(shard_id)
    warehouse = await content_directory.get_warehouse(shard.warehouse)
    return await apply_at(*content_directory.writer_route(shard, warehouse))
