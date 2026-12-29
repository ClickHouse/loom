"""The statements of a content shard's restore (docs/architecture/content-shards.md
#restore): on Postgres, the run's `loom.content_restores` row; on a warehouse's writer
service, the `RESTORE` of a shard's database from its backup and the drop of a database
no shard is registered in; on the restored shard, the presence reads of its replay, the
deletes of the namespaces it does not restore and a per-org restore's copy back; on the
cell's own service, the erasures a replay of a batch of unknown outcome writes over.

A shard statement goes through a `ch.ContentShardClient`, which sends it with the
decision settings and under sequential consistency. ClickHouse-only and Loom Lite never
call this module.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch, ch_params, governance_journal, pg
from server.core.datetimes import as_aware_utc
from server.knowledge.domain.content_replay import Table, present_columns

# A run's steps, each recorded once finished: its row written, its namespaces `restoring`
# with their `placement` rows fenced, its rows restored on the shard it brings back, done.
STEPS: Final = ("started", "fenced", "restored", "done")
_COLUMNS = "org, run_id, shard, step, started_at, backup, backup_started_at, target, replay_at"


@dataclass(frozen=True)
class Run:
    """A restore's row: `org` '' for a whole shard."""

    org: str
    run_id: uuid.UUID
    shard: int
    step: str
    started_at: datetime
    backup: str
    backup_started_at: datetime
    target: int = 0
    replay_at: datetime | None = None

    def past(self, step: str) -> bool:
        """Whether the run has finished `step`."""
        return STEPS.index(self.step) >= STEPS.index(step)


def _run(row: Mapping[str, Any]) -> Run:
    return Run(
        str(row["org"]),
        row["run_id"],
        int(row["shard"]),
        str(row["step"]),
        row["started_at"],
        str(row["backup"]),
        row["backup_started_at"],
        int(row["target"]),
        row["replay_at"],
    )


async def open_run(shard: int, org: str) -> Run | None:
    """The unfinished run of (`shard`, `org`), if any."""
    row = await pg.fetchrow(
        f"SELECT {_COLUMNS} FROM loom.content_restores "
        "WHERE shard = $1 AND org = $2 AND step <> 'done'",
        shard,
        org,
    )
    return None if row is None else _run(row)


async def start_run(shard: int, org: str, backup: str, backup_started_at: datetime) -> Run:
    """A new run's row, at its first step."""
    row = await pg.fetchrow_in_transaction(
        f"INSERT INTO loom.content_restores (org, run_id, shard, step, backup, "
        f"backup_started_at) VALUES ($1, $2, $3, 'started', $4, $5) RETURNING {_COLUMNS}",
        org,
        uuid.uuid4(),
        shard,
        backup,
        as_aware_utc(backup_started_at),
    )
    return _run(row)


async def finish(run: Run, step: str, **changes: Any) -> Run:
    """Record that `run` finished `step`, with the columns `changes` sets (`target`,
    `replay_at`)."""
    sets = ["step = $3", *(f"{c} = ${i}" for i, c in enumerate(changes, start=4))]
    row = await pg.fetchrow_in_transaction(
        f"UPDATE loom.content_restores SET {', '.join(sets)} "
        f"WHERE org = $1 AND run_id = $2 RETURNING {_COLUMNS}",
        run.org,
        run.run_id,
        step,
        *changes.values(),
    )
    return _run(row)


async def set_target(conn: Any, run: Run, target: int) -> Run:
    """Record the shard a whole shard's restore registered, in the transaction of `conn`
    that registers it, so a run that stops after it registers that shard again never."""
    row = await conn.fetchrow(
        f"UPDATE loom.content_restores SET target = $3 WHERE org = $1 AND run_id = $2 "
        f"RETURNING {_COLUMNS}",
        run.org,
        run.run_id,
        target,
    )
    return _run(row)


# -- a warehouse's databases --------------------------------------------------------------

_DATABASES = "/* content:restore_databases */ SELECT name FROM system.databases"
_RESTORE_STATUS = (
    "/* content:restore_status */ SELECT status, error FROM system.backups WHERE id = {id:String}"
)


async def databases(admin: ch.ContentShardClient) -> set[str]:
    """The databases on the service `admin` reaches."""
    return {str(r["name"]) for r in await admin.query_all(_DATABASES)}


def restore_sql(database: str, into: str, source: str, restore_id: str) -> str:
    """The `RESTORE` of every table of `database` as database `into`, from the backup at
    `source` (`content_backups.Destination.target`), whose base backups ClickHouse reads
    from what the backup names, sent async."""
    return (
        f"/* content:restore */ RESTORE DATABASE {quote_identifier(database)} AS "
        f"{quote_identifier(into)} FROM {source} SETTINGS id = '{restore_id}' ASYNC"
    )


async def restore_database(
    admin: ch.ContentShardClient, database: str, into: str, source: str, poll_s: float
) -> None:
    """Restore `database` as `into` from `source` on the service `admin` reaches, and
    return once it is restored. RuntimeError when the service fails it."""
    restore_id = f"content-restore-{uuid.uuid4().hex}"
    await admin.execute(restore_sql(database, into, source, restore_id))
    while True:
        row = await admin.query_one(_RESTORE_STATUS, {"id": restore_id})
        status = "" if row is None else str(row["status"])
        if status == "RESTORED":
            return
        if status not in ("", "RESTORING"):
            raise RuntimeError(f"the restore of {database} failed: {row and row['error']}")
        await asyncio.sleep(poll_s)


async def drop_database(admin: ch.ContentShardClient, database: str) -> None:
    """Drop `database`, which no registered shard names: a restore's scratch copy, a copy
    a failed attempt left, or another shard's database a service's backup brought along."""
    with governance_journal.not_journalled("content.restore"):
        await admin.execute(
            f"/* content:restore_drop */ DROP DATABASE IF EXISTS {quote_identifier(database)} "
            "SYNC SETTINGS max_table_size_to_drop = 0"
        )


async def columns(c: ch.ContentShardClient, table: str) -> list[str]:
    """The columns of `table` in the database `c` reaches, in order."""
    rows = await c.query_all(
        "/* content:restore_columns */ SELECT name FROM system.columns "
        "WHERE database = currentDatabase() AND table = {table:String} "
        "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL') ORDER BY position",
        {"table": table},
    )
    return [str(r["name"]) for r in rows]


# -- the replay's reads -------------------------------------------------------------------


def _present_sql(table: Table, since: bool) -> str:
    keys = ", ".join(f"hex(toString({c})) AS k{i}" for i, c in enumerate(present_columns(table)))
    newer = f" AND {table.version} >= {{since:DateTime64(3)}}" if since else ""
    return (
        f"/* content:restore_present */ SELECT DISTINCT {keys} FROM {table.name} "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        f"AND {table.lead} IN {{leads:Array({table.lead_type})}}{newer}"
    )


async def present(
    c: ch.ContentShardClient,
    table: Table,
    org_id: int,
    ns_id: int,
    leads: Iterable[Any],
    since: datetime | None = None,
) -> set[tuple[str, ...]]:
    """The keys (`content_replay.present_key`) the restored `table` holds among the rows of
    a namespace whose lead column takes one of `leads`; with `since`, only those of rows
    inserted at or after it."""
    found: set[tuple[str, ...]] = set()
    width = len(present_columns(table))
    for part in ch_params.chunks(sorted(set(leads))):
        params: dict[str, Any] = {"org_id": org_id, "ns_id": ns_id, "leads": part}
        if since is not None:
            params["since"] = since
        rows = await c.query_all(_present_sql(table, since is not None), params)
        found |= {tuple(str(r[f"k{i}"]) for i in range(width)) for r in rows}
    return found


_GROUP_INDEXES = (
    "/* content:restore_group_indexes */ SELECT DISTINCT group_index FROM access_groups "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
)


async def group_indexes(c: ch.ContentShardClient, org_id: int, ns_id: int) -> list[int]:
    """Every access-group index a namespace's writer buckets issued on the shard."""
    rows = await c.query_all(_GROUP_INDEXES, {"org_id": org_id, "ns_id": ns_id})
    return sorted(int(r["group_index"]) for r in rows)


# The user and speaker erasures of an org that may have run since a time: not failed, and
# not completed before it. On the cell's own service, where every erasure is recorded.
_ERASURES = (
    "/* content:restore_erasures */ SELECT DISTINCT scope_type, scope_value "
    "FROM loom.erasure_requests FINAL WHERE org = {org:String} "
    "AND scope_type IN ('user_id', 'speaker') AND status != 'failed' "
    "AND (completed_at IS NULL OR completed_at >= {since:DateTime})"
)


async def erasures_since(cell: ch.CHClient, org: str, since: datetime) -> list[tuple[str, str]]:
    """(scope type, scope value) of each user and speaker erasure of `org` that may have
    run after `since` (`_ERASURES`)."""
    rows = await cell.query_all(_ERASURES, {"org": org, "since": since})
    return [(str(r["scope_type"]), str(r["scope_value"])) for r in rows]


_SIZES = (
    "/* content:restore_sizes */ SELECT org_id, ns_id, count() AS heads FROM heads "
    "WHERE (org_id, ns_id) IN {pairs:Array(Tuple(UInt64, UInt64))} GROUP BY org_id, ns_id"
)


async def sizes(
    c: ch.ContentShardClient, pairs: Collection[tuple[int, int]]
) -> dict[tuple[int, int], int]:
    """The head rows the shard holds of each (org_id, ns_id) of `pairs`: the order the
    namespaces come back in, smallest first."""
    if not pairs:
        return {}
    rows = await c.query_all(_SIZES, {"pairs": sorted(pairs)})
    return {(int(r["org_id"]), int(r["ns_id"])): int(r["heads"]) for r in rows}


# -- the deletes of a restore -------------------------------------------------------------

# Compact parts with block columns: a delete writes a patch part
# (`content_passes.PATCHED`).
_PATCHED: Final = frozenset({"heads", "vectors", "chunk_terms"})


def delete_sql(table: str) -> str:
    """The delete of every row of some (org_id, ns_id) pairs from `table`."""
    options = ""
    if table in _PATCHED:
        options = " SETTINGS lightweight_delete_mode = 'lightweight_update_force'"
    return (
        f"/* content:restore_delete */ DELETE FROM {table} "
        "WHERE (org_id, ns_id) IN {pairs:Array(Tuple(UInt64, UInt64))}" + options
    )


async def delete_pairs(
    c: ch.ContentShardClient, tables: Sequence[str], pairs: Collection[tuple[int, int]]
) -> None:
    """Delete every row of each (org_id, ns_id) of `pairs` from each of `tables`, one
    lightweight delete a table, each returned once applied: the namespaces a restored shard
    does not restore, or an org's rows a per-org restore copies back."""
    if not pairs:
        return
    params = {"pairs": sorted(pairs)}
    with governance_journal.not_journalled("content.restore"):
        for table in tables:
            await c.execute(delete_sql(table), params)


def copy_sql(table: str, cols: Sequence[str], scratch: str, ordered: bool) -> str:
    """The copy back of a per-org restore: `table`'s rows of some (org_id, ns_id) pairs
    from the scratch database `scratch` on the same service, in `content_version` order
    where `ordered`, so the shard's parts stay in write order."""
    names = ", ".join(quote_identifier(c) for c in cols)
    order = " ORDER BY content_version" if ordered else ""
    return (
        f"/* content:restore_copy */ INSERT INTO {table} ({names}) SELECT {names} FROM "
        f"{quote_identifier(scratch)}.{quote_identifier(table)} "
        f"WHERE (org_id, ns_id) IN {{pairs:Array(Tuple(UInt64, UInt64))}}{order}"
    )


async def copy_back(
    c: ch.ContentShardClient,
    table: str,
    cols: Sequence[str],
    scratch: str,
    pairs: Collection[tuple[int, int]],
) -> None:
    """Copy `table`'s columns `cols` of each (org_id, ns_id) of `pairs` from the scratch
    database `scratch` into the shard, `vectors` in `content_version` order."""
    sql = copy_sql(table, cols, scratch, table == "vectors")
    await c.execute(sql, {"pairs": sorted(pairs)})


__all__ = [
    "STEPS",
    "Run",
    "columns",
    "copy_back",
    "copy_sql",
    "databases",
    "delete_pairs",
    "delete_sql",
    "drop_database",
    "erasures_since",
    "finish",
    "group_indexes",
    "open_run",
    "present",
    "restore_database",
    "restore_sql",
    "set_target",
    "sizes",
    "start_run",
]
