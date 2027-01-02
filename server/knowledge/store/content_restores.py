"""The statements of a content shard's restore (docs/architecture/content-shards.md
#restore): on Postgres, the run's `loom.content_restores` row; on a warehouse's writer
service, the `RESTORE` of a shard's database from its backup, the read of a database's UUID
and the drop of a database no serving shard is registered in; on the restored shard, the
presence reads of its replay, the read of the queue rows the drain has nothing to send for,
the deletes of the namespaces it does not restore and a per-org restore's copy back; on the
cell's own service, the erasures a replay of a batch of unknown outcome writes over.

A shard statement goes through a `ch.ContentShardClient`, which sends it with the
decision settings and under sequential consistency. ClickHouse-only and Loom Lite never
call this module.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch, ch_params, content_directory, governance_journal, pg
from server.core.datetimes import as_aware_utc
from server.knowledge.domain.content_replay import Table, joined, present_columns
from server.knowledge.store import content_moves
from server.knowledge.store.embed_queue import QueueRow

# A run's steps, each recorded once finished: its row written, its namespaces `restoring`
# with their `placement` rows fenced, its rows restored on the shard it brings back, done.
STEPS: Final = ("started", "fenced", "restored", "done")
_COLUMNS = "org, run_id, shard, step, started_at, backup, backup_started_at, target, ended_at"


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
    ended_at: datetime | None = None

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
        row["ended_at"],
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
    """A new run's row, at its first step, written under the shard's lock, so no move flips
    onto the shard, claims the drop of the source copy of one that flipped onto it, or is
    set back onto its source copy there, unseen (`content_directory.lock_shard`).
    ShardRefused when the backup started before the flip of a move onto the shard whose
    drop was claimed, while its namespace serves from the shard
    (`content_moves.check_backup`), and for one org's run while a split of its namespaces
    off the shard waits for its drop's claim (`content_moves.check_no_split`)."""
    async with pg.transaction() as conn:
        await content_directory.lock_shard(conn, shard)
        await content_moves.check_backup(conn, shard, org, backup, backup_started_at)
        if org:
            await content_moves.check_no_split(conn, shard, org)
        row = await conn.fetchrow(
            f"INSERT INTO loom.content_restores (org, run_id, shard, step, backup, "
            f"backup_started_at) VALUES ($1, $2, $3, 'started', $4, $5) RETURNING {_COLUMNS}",
            org,
            uuid.uuid4(),
            shard,
            backup,
            as_aware_utc(backup_started_at),
        )
    return _run(row)


async def finish(run: Run, step: str) -> Run:
    """Record that `run` finished `step`, and when, once it is `done`."""
    row = await pg.fetchrow_in_transaction(
        "UPDATE loom.content_restores SET step = $3, "
        "ended_at = CASE WHEN $3 = 'done' THEN now() END "
        f"WHERE org = $1 AND run_id = $2 RETURNING {_COLUMNS}",
        run.org,
        run.run_id,
        step,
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


@dataclass(frozen=True)
class Restores:
    """What the restores of the cell's shards mean for their backups."""

    # Shards an unfinished run restores or restores into: none is backed up, and none is
    # overdue. A shard a whole shard's run replaced is `replaced` in the registry.
    skipped: frozenset[int] = frozenset()
    # When each shard's newest finished run ended, as the shard it restored in place or the
    # one it restored into: a backup of the shard that started before then lacks rows the
    # run wrote, or holds rows it deleted.
    ended: Mapping[int, datetime] = field(default_factory=dict)
    # The shard each shard a finished whole shard's run replaced was restored into; when an
    # org's move copied in another cell's run of the same shard, this cell's own run wins.
    replaced: Mapping[int, int] = field(default_factory=dict)


async def restores(conn: Any = None) -> Restores:
    """Every run's mark on the backups (`Restores`), read on `conn` when given. On another
    cell's `conn` (the cell an org moves from) read only `ended`: `replaced` prefers runs
    into shards this process's cell drew."""
    rows = await (conn or pg).fetch(
        "SELECT shard, target, step, ended_at FROM loom.content_restores"
    )
    skipped: set[int] = set()
    ended: dict[int, datetime] = {}
    replaced: dict[int, int] = {}
    for r in rows:
        shard, target = int(r["shard"]), int(r["target"])
        if r["step"] != "done":
            skipped |= {shard, target} - {0}
            continue
        # A shard both cells held can have a run of each once an org moves between them
        # (`copy_whole_runs`): this cell's own, into a shard it drew, restored its backups.
        if target and (shard not in replaced or content_directory.issued_here(target)):
            replaced[shard] = target
        into = target or shard
        if into not in ended or r["ended_at"] > ended[into]:
            ended[into] = r["ended_at"]
    return Restores(frozenset(skipped), ended, replaced)


async def copy_whole_runs(source: Any, target: Any, shards: Sequence[int]) -> None:
    """Copy each finished whole shard run on `source` that restored one of `shards`, or
    restored a shard into one, to `target`, another cell's Postgres, which holds those
    shards under the same ids: `target` then refuses, as `source` does, a backup of the
    shard a run restored into that started before the run ended (`restores`). A run
    `target` holds already stays."""
    rows = await source.fetch(
        f"SELECT {_COLUMNS} FROM loom.content_restores WHERE org = '' AND step = 'done' "
        "AND (shard = ANY($1::bigint[]) OR target = ANY($1::bigint[]))",
        list(shards),
    )
    for r in rows:
        await target.execute(
            f"INSERT INTO loom.content_restores ({_COLUMNS}) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT (org, run_id) DO NOTHING",
            *r.values(),
        )


async def forget_shards(conn: Any, shards: Sequence[int]) -> None:
    """Delete the whole shard runs of `shards`, shards the cell no longer holds, in the
    caller's transaction `conn`."""
    await conn.execute(
        "DELETE FROM loom.content_restores WHERE org = '' AND shard = ANY($1::bigint[])",
        list(shards),
    )


# -- a warehouse's databases --------------------------------------------------------------

_DATABASES = "/* content:restore_databases */ SELECT name FROM system.databases"
_UUID = (
    "/* content:restore_database_uuid */ SELECT toString(uuid) AS uuid FROM system.databases "
    "WHERE name = {name:String}"
)
_RESTORE_STATUS = (
    "/* content:restore_status */ SELECT status, error FROM system.backups WHERE id = {id:String}"
)


async def databases(admin: ch.ContentShardClient) -> set[str]:
    """The databases on the service `admin` reaches."""
    return {str(r["name"]) for r in await admin.query_all(_DATABASES)}


async def database_uuid(admin: ch.ContentShardClient, database: str) -> str | None:
    """The UUID of `database` on the service `admin` reaches, None when it holds none: the
    same database reached under two warehouses' names has one, and a `RESTORE` gives the
    database it creates a new one."""
    row = await admin.query_one(_UUID, {"name": database})
    return None if row is None else str(row["uuid"])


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
    return once it is restored. RuntimeError when the service fails it, or when its
    `system.backups` row is gone: the table is in memory, so a restart lost it, or a read
    reached a server the `RESTORE` did not run on. A run started again restores anew."""
    restore_id = f"content-restore-{uuid.uuid4().hex}"
    await admin.execute(restore_sql(database, into, source, restore_id), settings=ch.UNTIMED)
    while True:
        row = await admin.query_one(_RESTORE_STATUS, {"id": restore_id})
        if row is None:
            raise RuntimeError(f"the restore of {database} is no longer in system.backups")
        if row["status"] == "RESTORED":
            return
        if row["status"] != "RESTORING":
            raise RuntimeError(f"the restore of {database} failed: {row['error']}")
        await asyncio.sleep(poll_s)


def drop_sql(database: str) -> str:
    """The drop of `database` and every table in it, whatever its size."""
    return (
        f"DROP DATABASE IF EXISTS {quote_identifier(database)} SYNC "
        "SETTINGS max_table_size_to_drop = 0"
    )


async def drop_database(admin: ch.ContentShardClient, database: str) -> None:
    """Drop `database`, which no serving shard names: a restore's scratch copy, a copy a
    failed attempt left, another shard's database a service's backup brought along, or the
    database of the shard a whole shard's restore replaced."""
    with governance_journal.not_journalled("content.restore"):
        await admin.execute(f"/* content:restore_drop */ {drop_sql(database)}")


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


def present_sql(table: Table) -> str:
    """A KEY or HEAD table's presence read: its keys among a namespace's rows whose lead
    columns, a prefix of the sort key after the ids, take one of the values given."""
    keys = ", ".join(f"hex(toString({c})) AS k{i}" for i, c in enumerate(present_columns(table)))
    lead = table.lead[0] if len(table.lead) == 1 else f"({', '.join(table.lead)})"
    return (
        f"/* content:restore_present */ SELECT DISTINCT {keys} FROM {table.name} "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        f"AND {lead} IN {{leads:Array({table.lead_type})}}"
    )


async def present(
    c: ch.ContentShardClient, table: Table, org_id: int, ns_id: int, leads: Sequence[Any]
) -> set[str]:
    """The keys (`content_replay.present_key`) the restored `table` holds among the rows of
    a namespace whose lead columns take one of `leads`, sorted and each once
    (`content_replay.leads`)."""
    found: set[str] = set()
    width = len(present_columns(table))
    for part in ch_params.chunks(leads):
        params = {"org_id": org_id, "ns_id": ns_id, "leads": part}
        rows = await c.query_all(present_sql(table), params)
        found |= {joined(str(r[f"k{i}"]) for i in range(width)) for r in rows}
    return found


_GROUP_INDEXES = (
    "/* content:restore_group_indexes */ SELECT DISTINCT group_index FROM access_groups "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
)


async def group_indexes(c: ch.ContentShardClient, org_id: int, ns_id: int) -> list[int]:
    """Every access-group index a namespace's writer buckets issued on the shard."""
    rows = await c.query_all(_GROUP_INDEXES, {"org_id": org_id, "ns_id": ns_id})
    return sorted(int(r["group_index"]) for r in rows)


# The user erasures of an org that may have run since a time: not completed or failed before
# it. A failed one counts: a step it completed does not run again when it resumes. On the
# cell's own service, where every erasure is recorded.
_ERASURES = (
    "/* content:restore_erasures */ SELECT id, scope_value "
    "FROM loom.erasure_requests FINAL WHERE org = {org:String} AND scope_type = 'user_id' "
    "AND (completed_at IS NULL OR completed_at >= {since:DateTime})"
)


async def erasures_since(
    cell: ch.CHClient, org: str, since: datetime
) -> list[tuple[uuid.UUID, str]]:
    """The id and user of each user erasure of `org` that may have run after `since`
    (`_ERASURES`). A decision statement: a restore leaves each user's content out."""
    with ch.decision_reads():
        rows = await cell.query_all(_ERASURES, {"org": org, "since": since})
    return [(uuid.UUID(str(r["id"])), str(r["scope_value"])) for r in rows]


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


_FIRST_ROW: Final[QueueRow] = (0, bytes(16), 0, 0, "")

# A page of a namespace's queue rows in key order after a row, parked rows left out, each
# with whether the drain has nothing to send for it: its version's newest head is not
# `live`, or there is none, or its chunk has a vector or a parked row (`embed_queue.park`)
# under its model. Each check reads only the page's documents or versions.
_QUEUE_PAGE = """
/* content:restore_queue_page */
WITH page AS (
    SELECT ins_time, doc_key, content_version, chunk, model FROM embed_queue
    WHERE org_id = {org_id:UInt64} AND ins_time >= fromUnixTimestamp64Milli({at:Int64})
      AND ins_time > toDateTime64(0, 3) AND ns_id = {ns_id:UInt64}
      AND (toUnixTimestamp64Milli(ins_time), doc_key, content_version, chunk, model)
          > ({at:Int64}, {doc_key:FixedString(16)}, {content_version:UInt64}, {chunk:UInt32},
             {model:String})
    ORDER BY ins_time, doc_key, content_version, chunk, model
    LIMIT {rows:UInt64}
)
SELECT toUnixTimestamp64Milli(ins_time) AS at, doc_key, content_version, chunk, model,
       (doc_key, content_version) NOT IN (
           SELECT doc_key, content_version FROM heads
           WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
             AND doc_key IN (SELECT doc_key FROM page)
           GROUP BY doc_key, content_version HAVING argMax(state, head_version) = 'live'
       ) OR (doc_key, content_version, chunk, model) IN (
           SELECT doc_key, content_version, chunk, model FROM vectors
           WHERE content_version IN (SELECT content_version FROM page)
             AND org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
       ) OR (doc_key, content_version, chunk, model) IN (
           SELECT doc_key, content_version, chunk, model FROM embed_queue
           WHERE org_id = {org_id:UInt64} AND ins_time = toDateTime64(0, 3)
             AND ns_id = {ns_id:UInt64} AND doc_key IN (SELECT doc_key FROM page)
       ) AS settled
FROM page
ORDER BY ins_time, doc_key, content_version, chunk, model
"""


async def queue_page(
    c: ch.ContentShardClient, org_id: int, ns_id: int, after: QueueRow | None, rows: int
) -> list[tuple[QueueRow, bool]]:
    """Up to `rows` of the namespace's queue rows after `after` (from the first when None),
    each with whether the drain has nothing to send for it (`_QUEUE_PAGE`)."""
    at, doc_key, content_version, chunk, model = after or _FIRST_ROW
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "at": at,
        "doc_key": doc_key,
        "content_version": content_version,
        "chunk": chunk,
        "model": model,
        "rows": rows,
    }
    found = await c.query_all(_QUEUE_PAGE, params)
    return [
        (
            (
                int(r["at"]),
                bytes(r["doc_key"]),
                int(r["content_version"]),
                int(r["chunk"]),
                str(r["model"]),
            ),
            bool(r["settled"]),
        )
        for r in found
    ]


# -- the deletes of a restore -------------------------------------------------------------


async def held_pairs(c: ch.ContentShardClient, tables: Iterable[str]) -> set[tuple[int, int]]:
    """The (org_id, ns_id) of the rows each of `tables` holds on the shard behind `c`,
    whether or not a `placement` row names them, but for the shard's own rows at org id 0:
    the metering worker's hour markers (`content_metering.marker_row`)."""
    found: set[tuple[int, int]] = set()
    for table in tables:
        rows = await c.query_all(
            f"/* content:restore_held */ SELECT DISTINCT org_id, ns_id FROM {table} "
            "WHERE org_id != 0"
        )
        found.update((int(r["org_id"]), int(r["ns_id"])) for r in rows)
    return found


def delete_sql(table: str, patched: bool) -> str:
    """The delete of every row of some (org_id, ns_id) pairs from `table`; a `patched`
    table's writes a patch part (`content_passes.PATCHED`)."""
    options = ""
    if patched:
        options = " SETTINGS lightweight_delete_mode = 'lightweight_update_force'"
    return (
        f"/* content:restore_delete */ DELETE FROM {table} "
        "WHERE (org_id, ns_id) IN {pairs:Array(Tuple(UInt64, UInt64))}" + options
    )


async def delete_pairs(
    c: ch.ContentShardClient,
    tables: Sequence[str],
    pairs: Collection[tuple[int, int]],
    patched: Collection[str],
) -> None:
    """Delete every row of each (org_id, ns_id) of `pairs` from each of `tables`, one
    lightweight delete a table, each returned once applied, those of `patched` writing a
    patch part: the namespaces a restored shard does not restore, or an org's rows a
    per-org restore copies back."""
    if not pairs:
        return
    params = {"pairs": sorted(pairs)}
    with governance_journal.not_journalled("content.restore"):
        for table in tables:
            await c.execute(delete_sql(table, table in patched), params)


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


# The versions of each held value's row below the value's newest purge, which hold it
# sealed. The purge deleted them (`shard_carried.drop_superseded`), a delete no batch log
# carries, so a backup taken before it brings them back.
_BELOW_PURGED: Final = (
    "/* content:restore_below_purged */ DELETE FROM knowledge_held_items "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND (doc_key, match_hmac, version) IN ("
    "SELECT h.doc_key, h.match_hmac, h.version FROM knowledge_held_items AS h "
    "INNER JOIN (SELECT doc_key, match_hmac, max(version) AS purged "
    "FROM knowledge_held_items WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND state = 'purged' GROUP BY doc_key, match_hmac) AS p USING (doc_key, match_hmac) "
    "WHERE h.org_id = {org_id:UInt64} AND h.ns_id = {ns_id:UInt64} AND h.version < p.purged)"
)


async def drop_below_purged(c: ch.ContentShardClient, org_id: int, ns_id: int) -> None:
    """Delete again, in a restored namespace, the versions of each held value's row below
    the value's newest purge (`_BELOW_PURGED`)."""
    with governance_journal.not_journalled("content.restore"):
        await c.execute(
            _BELOW_PURGED,
            {"org_id": org_id, "ns_id": ns_id},
            settings={"allow_nondeterministic_mutations": 1},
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
    "Restores",
    "Run",
    "columns",
    "copy_back",
    "copy_sql",
    "database_uuid",
    "databases",
    "delete_pairs",
    "delete_sql",
    "drop_below_purged",
    "drop_database",
    "drop_sql",
    "erasures_since",
    "finish",
    "group_indexes",
    "held_pairs",
    "open_run",
    "present",
    "present_sql",
    "restore_database",
    "restore_sql",
    "restores",
    "set_target",
    "sizes",
    "start_run",
]
