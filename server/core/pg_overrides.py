"""The runtime overrides under the Postgres authority: `loom.runtime_overrides` is a Postgres
table (`server.core.runtime_overrides` branches on `pg.enabled()`). The first boot of this
build copies the ClickHouse table of the same name into it, and that table stays as it was:
no Postgres-mode statement reads it again.

A write upserts its row, versioned by Postgres under the row lock, and bumps the
deployment's `config` generation in the same transaction. A reader reads the generation
first and the table only when the generation moved, so a write that commits between the
two reads is seen at the next read, never lost. No notice is sent: the workers child and
the CLI run no listener, and every process polls the one generation row.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core import pg, pg_generations
from server.core.logging_config import log_value

log = logging.getLogger(__name__)

# A copied row's version is the floor of its next write, which takes Postgres's clock in
# nanoseconds, the unit of the ClickHouse versions.
_UPSERT = (
    "INSERT INTO loom.runtime_overrides AS o (kind, key, value, deleted, version) "
    "VALUES ($1, $2, $3, $4, (extract(epoch FROM clock_timestamp()) * 1e9)::bigint) "
    "ON CONFLICT (kind, key) DO UPDATE SET value = EXCLUDED.value, "
    "deleted = EXCLUDED.deleted, version = GREATEST(o.version + 1, EXCLUDED.version) "
    "RETURNING version"
)
_ROWS = "SELECT kind, key, value, deleted, version FROM loom.runtime_overrides"
_COPY = (
    "INSERT INTO loom.runtime_overrides (kind, key, value, deleted, version) "
    "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::boolean[], $5::bigint[]) "
    "ON CONFLICT (kind, key) DO NOTHING"
)


async def write(kind: str, key: str, value: str, *, deleted: bool) -> int:
    """Store one row and bump `config` in one transaction; returns the row's version."""
    async with pg.transaction() as conn:
        version = await conn.fetchval(_UPSERT, kind, key, value, deleted)
        await pg_generations.bump(conn, "", [pg_generations.CONFIG])
    return int(version)


async def generation() -> int:
    return await pg_generations.current(pg_generations.CONFIG)


async def rows() -> list[dict[str, Any]]:
    return [dict(r) for r in await pg.fetch(_ROWS)]


async def copy_rows(conn: Any, found: list[dict[str, Any]]) -> int:
    """Insert a page of the first boot's copy (`runtime_overrides.copy_step`), each row
    not stored yet, and bump `config` when it added one: a process that read the table
    before the copy (a command started before the first boot) reads it again."""
    kept = []
    for r in found:
        row = (str(r["kind"]), str(r["key"]), str(r["value"]))
        if pg.unstorable(row):
            log.warning(
                "the runtime override copy skips %s %s: Postgres cannot store it",
                log_value(row[0]),
                log_value(row[1]),
            )
            continue
        kept.append((*row, bool(int(r["deleted"])), int(r["version"])))
    if not kept:
        return 0
    status = await conn.execute(_COPY, *(list(column) for column in zip(*kept, strict=True)))
    copied = int(status.split()[-1])
    if copied:
        await pg_generations.bump(conn, "", [pg_generations.CONFIG])
    return copied
