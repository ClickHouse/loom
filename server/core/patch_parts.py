"""The statements on lightweight-update patch parts that the fold worker
(`server/erasure/workers/patch_fold.py`), the retention restamp, `loom backup`
(`server/cli/backup.py`) and the patch gauges share.

A lightweight `UPDATE` writes a patch part that reads apply until a fold (`APPLY PATCHES`)
writes its values into the parts. `BACKUP` copies no patch part, so a backup taken over an
unfolded patch restores the values from before it. A folded patch part stays active until
the engine removes it, so nothing here counts patch parts: `unfolded` reads the patch parts
written after the last finished fold of their partition, and `probe` compares each part's
checksum read with and without its patches. A fold is a mutation, which ClickHouse runs on
a part only after every older mutation of that part: `pending_mutations` names what a fold
would wait behind.

The reads that must see every replica go through `replicas.read`, on the cluster the caller
resolved once for its pass or run (`replicas.cluster`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from server.core.ch_names import database, split_table
from server.core.replicas import REPLICA_SKEW_S, read
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import read_time


@dataclass(frozen=True)
class Unfolded:
    table: str  # "loom.<name>"
    partition_id: str
    rows: int
    oldest: datetime  # modification_time of the oldest patch part no finished fold covers


@dataclass(frozen=True)
class Mutation:
    """A mutation of a Loom table that some replica has not finished."""

    table: str  # "loom.<name>"
    mutation_id: str
    created: datetime
    fold: str | None  # the partition a fold names; None for any other mutation
    partitions: frozenset[str]  # the partitions with a part it has still to do
    fail_reason: str = ""


def _names(tables: Iterable[str]) -> list[str]:
    return sorted({split_table(t)[1] for t in tables})


# A patch part's partition id is `patch-<hash>-<partition id>`. One row per patch part,
# whichever replicas hold it, so its rows count once. A fold covers a patch part only when
# it was created more than the clock margin after the part was written: APPLY PATCHES skips
# a patch written after the fold was created, both times count whole seconds, and the
# writer's clock may run behind the fold's. A fold within the margin leaves the partition
# listed, which costs one more fold.
UNFOLDED_SQL: Final = """
SELECT p.table AS table, p.partition_id AS partition_id, sum(p.rows) AS rows,
       min(p.modified) AS oldest
FROM (
    SELECT table, replaceRegexpOne(partition_id, '^patch-[0-9a-f]+-', '') AS partition_id,
           name, any(rows) AS rows, min(modification_time) AS modified
    FROM {parts}
    WHERE database = {{db:String}} AND active AND startsWith(name, 'patch-')
    GROUP BY table, partition_id, name
) AS p
LEFT JOIN (
    SELECT table, extract(command, 'PARTITION ID ''([^'']*)''') AS partition_id,
           max(create_time) AS folded_at
    FROM {mutations}
    WHERE database = {{db:String}} AND is_done AND command LIKE '%APPLY PATCHES%'
    GROUP BY table, partition_id
) AS f ON f.table = p.table AND f.partition_id = p.partition_id
WHERE f.folded_at <= p.modified + toIntervalSecond({{margin:UInt32}})
GROUP BY p.table, p.partition_id
"""


async def unfolded(*, cluster: str, ch: _CHClient | None = None) -> list[Unfolded]:
    """Every partition holding a patch part that no finished fold covers, on any replica of
    `cluster`. A replica down leaves its parts unread; the fold of the parts it holds runs
    when it is back."""
    ch = ch or _default_client()
    params = {"db": database(), "margin": REPLICA_SKEW_S}
    sql, params = read(cluster, UNFOLDED_SQL, params, skip_unavailable=True)
    # With no fold, `folded_at` reads the epoch.
    rows = await ch.query_all(sql, params=params, settings={"join_use_nulls": 0})
    return [
        Unfolded(
            f"loom.{r['table']}", str(r["partition_id"]), int(r["rows"]), read_time(r["oldest"])
        )
        for r in rows
    ]


async def patched_partitions(
    tables: Iterable[str], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """The partitions with an active patch part on the connected server, by each table of
    `tables` that has one."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT table, arraySort(groupUniqArray("
        "replaceRegexpOne(partition_id, '^patch-[0-9a-f]+-', ''))) AS partitions"
        " FROM system.parts WHERE database = {db:String} AND table IN {tables:Array(String)}"
        " AND active AND startsWith(name, 'patch-') GROUP BY table ORDER BY table",
        params={"db": database(), "tables": _names(tables)},
    )
    return {f"loom.{r['table']}": [str(p) for p in r["partitions"]] for r in rows}


def fold_tag(partition_id: str) -> str:
    """How system.mutations shows the command of a fold of one partition."""
    return f"APPLY PATCHES IN PARTITION ID '{partition_id}'"


async def fold(table: str, partition_id: str, *, wait: bool, ch: _CHClient | None = None) -> None:
    """Write the patches of one partition into its parts. Per partition: on a table with a
    TTL the fold rewrites each part it touches whole."""
    ch = ch or _default_client()
    await ch.execute(
        f"ALTER TABLE {table} APPLY PATCHES IN PARTITION ID {{p:String}} "
        f"SETTINGS mutations_sync = {2 if wait else 0}",
        params={"p": partition_id},
    )


# A part's name starts with its partition id and `_`; a patch part's partition id is
# `patch-<hash>-<partition id>`. A mutation lists a row on each replica that holds it.
PENDING_SQL: Final = """
SELECT table, mutation_id, any(command) AS cmd, min(create_time) AS created,
       max(latest_fail_reason) AS fail_reason,
       groupUniqArrayArray(arrayMap(
           part -> replaceRegexpOne(splitByChar('_', part)[1], '^patch-[0-9a-f]+-', ''),
           parts_to_do_names)) AS partitions
FROM {mutations}
WHERE database = {{db:String}} AND table IN {{tables:Array(String)}} AND NOT is_done
GROUP BY table, mutation_id
ORDER BY created, table, mutation_id
"""
_FOLD_RE: Final = re.compile(r"APPLY PATCHES IN PARTITION ID '([^']*)'")


async def pending_mutations(
    tables: Iterable[str], *, cluster: str, ch: _CHClient | None = None
) -> list[Mutation]:
    """The mutations of `tables` some replica of `cluster` has not finished, the oldest
    first."""
    ch = ch or _default_client()
    params = {"db": database(), "tables": _names(tables)}
    rows = await ch.query_all(*read(cluster, PENDING_SQL, params, skip_unavailable=True))
    return [
        Mutation(
            table=f"loom.{r['table']}",
            mutation_id=str(r["mutation_id"]),
            created=read_time(r["created"]),
            fold=m[1] if (m := _FOLD_RE.search(str(r["cmd"]))) else None,
            partitions=frozenset(str(p) for p in r["partitions"]),
            fail_reason=str(r["fail_reason"] or ""),
        )
        for r in rows
    ]


# A fold lists a row on each replica that holds it; it is done once every one says so.
FOLDS_DONE_SQL: Final = """
SELECT table, extract(any(command), 'PARTITION ID ''([^'']*)''') AS partition_id
FROM {mutations}
WHERE database = {{db:String}} AND table IN {{tables:Array(String)}}
  AND command LIKE '%APPLY PATCHES%' AND create_time >= {{since:DateTime}}
GROUP BY table, mutation_id
HAVING min(is_done) = 1
"""


async def folds_done(
    tables: Iterable[str], since: datetime, *, cluster: str, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """(table, partition) of each fold of `tables` created at or after `since` that every
    replica of `cluster` listing it has finished."""
    ch = ch or _default_client()
    params = {"db": database(), "tables": _names(tables), "since": since.replace(microsecond=0)}
    rows = await ch.query_all(*read(cluster, FOLDS_DONE_SQL, params, skip_unavailable=True))
    return {(f"loom.{r['table']}", str(r["partition_id"])) for r in rows}


async def _patched_columns(table: str, ch: _CHClient) -> list[str]:
    """The table's own columns that its active patch parts carry: the patch parts' system
    columns are not the table's."""
    db, name = split_table(table)
    rows = await ch.query_all(
        "SELECT DISTINCT pc.column AS c FROM system.parts_columns AS pc"
        " INNER JOIN system.columns AS c"
        " ON c.database = pc.database AND c.table = pc.table AND c.name = pc.column"
        " WHERE pc.database = {db:String} AND pc.table = {t:String} AND pc.active"
        " AND startsWith(pc.name, 'patch-') ORDER BY c",
        params={"db": db, "t": name},
    )
    return [str(r["c"]) for r in rows]


async def probe(table: str, partition_ids: list[str], *, ch: _CHClient | None = None) -> int:
    """The parts of `partition_ids` whose checksum over the patched columns differs read
    without their patches and with them: an unfolded patch. A part in one read only (merged
    between the two) is not counted; the next round reads it again."""
    ch = ch or _default_client()
    columns = await _patched_columns(table, ch)
    if not columns or not partition_ids:
        return 0
    sql = (
        f"SELECT _part AS part, sum(cityHash64({', '.join(f'`{c}`' for c in columns)})) AS h"
        f" FROM {table} WHERE _partition_id IN {{partitions:Array(String)}} GROUP BY _part"
    )
    params = {"partitions": partition_ids}
    sums = []
    for apply in (0, 1):
        rows = await ch.query_all(sql, params=params, settings={"apply_patch_parts": apply})
        sums.append({str(r["part"]): int(r["h"]) for r in rows})
    without, patched = sums
    return sum(1 for part, h in without.items() if patched.get(part, h) != h)


# How long the flush waits for a replica that is registered active but does not answer.
FLUSH_TIMEOUT_S: Final = 30  # not a setting: a flush on a live replica takes under a second
# A replica that is down is not waited for, and one that does not answer in time reads
# NULL instead of failing the statement; one that answers with an error still fails it.
_FLUSH_SETTINGS: Final = {
    "distributed_ddl_output_mode": "null_status_on_timeout_only_active",
    "distributed_ddl_task_timeout": FLUSH_TIMEOUT_S,
}


async def flush_part_log(*, cluster: str, ch: _CHClient | None = None) -> None:
    """Write out the part log on every replica of `cluster` that answers, so a patch part
    written a moment ago is in it. A replica down is skipped: the part log reads skip it
    too, and the flush runs there once it is back."""
    ch = ch or _default_client()
    if not cluster:
        await ch.execute("SYSTEM FLUSH LOGS part_log")
        return
    await ch.execute(f"SYSTEM FLUSH LOGS ON CLUSTER '{cluster}' part_log", settings=_FLUSH_SETTINGS)


PATCHES_WRITTEN_SQL: Final = """
SELECT table, part_name FROM {part_log}
WHERE database = {{db:String}} AND table IN {{tables:Array(String)}}
  AND event_type = 'NewPart' AND startsWith(part_name, 'patch-')
  AND event_time >= {{since:DateTime}} - toIntervalSecond({{margin:UInt32}})
  AND event_time <= {{until:DateTime}} + toIntervalSecond({{margin:UInt32}})
"""


async def patches_written_since(
    tables: Iterable[str],
    since: datetime,
    *,
    until: datetime,
    cluster: str,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """(table, part) of each patch part of `tables` created from `since` to `until`, each
    widened by the clock margin between replicas, on any replica of `cluster` that answers:
    each replica logs only the parts it wrote, by its own clock."""
    ch = ch or _default_client()
    params = {
        "db": database(),
        "tables": _names(tables),
        "since": since.replace(microsecond=0),
        "until": until.replace(microsecond=0),
        "margin": REPLICA_SKEW_S,
    }
    sql, params = read(cluster, PATCHES_WRITTEN_SQL, params, skip_unavailable=True)
    rows = await ch.query_all(sql, params=params)
    return [(f"loom.{r['table']}", str(r["part_name"])) for r in rows]


# The table a running statement updates when it is a lightweight `UPDATE`, after any
# leading comment.
_COMMENT_EDGE: Final = re.compile(r"/\*|\*/")
_UPDATE_RE: Final = re.compile(r"UPDATE\s+([`\"\w.]+)", re.IGNORECASE)
_PROCESSES_SQL: Final = (
    "SELECT current_database AS db, query FROM {processes}"
    " WHERE positionCaseInsensitive(query, 'UPDATE') > 0"
)


def _update_table(sql: str) -> str | None:
    """Skip leading comments once, counting nested blocks as ClickHouse does."""
    pos = 0
    while pos < len(sql):
        if sql[pos].isspace():
            pos += 1
        elif sql.startswith("--", pos):
            end = sql.find("\n", pos + 2)
            if end < 0:
                return None
            pos = end + 1
        elif sql.startswith("/*", pos):
            depth = 1
            for edge in _COMMENT_EDGE.finditer(sql, pos + 2):
                depth += 1 if edge[0] == "/*" else -1
                if depth == 0:
                    pos = edge.end()
                    break
            else:
                return None
        else:
            break
    match = _UPDATE_RE.match(sql, pos)
    return match[1] if match else None


async def updates_running(
    tables: Iterable[str], *, cluster: str, ch: _CHClient | None = None
) -> list[str]:
    """The tables of `tables` a lightweight `UPDATE` runs on now, on any replica of
    `cluster`: each one writes a patch part when it ends."""
    ch = ch or _default_client()
    wanted = {split_table(t): t for t in tables}
    rows = await ch.query_all(*read(cluster, _PROCESSES_SQL, {}, skip_unavailable=True))
    found: set[str] = set()
    for r in rows:
        target = _update_table(str(r["query"]))
        if target is None:
            continue
        db, _, name = target.replace("`", "").replace('"', "").rpartition(".")
        table = wanted.get((db or str(r["db"]), name))
        if table is not None:
            found.add(table)
    return sorted(found)
