"""The statements on lightweight-update patch parts that the fold worker
(`server/erasure/workers/patch_fold.py`), `loom backup` (`server/cli/backup.py`) and the
patch gauges share.

A lightweight `UPDATE` writes a patch part that reads apply until a fold (`APPLY PATCHES`)
writes its values into the parts. `BACKUP` copies no patch part, so a backup taken over an
unfolded patch restores the values from before it. A folded patch part stays active until
the engine removes it, so nothing here counts patch parts: `unfolded` reads the patch parts
written after the last finished fold of their partition, and `probe` compares each part's
checksum read with and without its patches.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core.ch_names import database, split_table
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import read_time
from server.settings import settings


@dataclass(frozen=True)
class Unfolded:
    table: str  # "loom.<name>"
    partition_id: str
    rows: int
    oldest: datetime  # modification_time of the oldest patch part no finished fold covers


def cluster() -> str:
    """The cluster whose replicas the reads and the log flush reach; '' for the connected
    server, where tables are not replicated."""
    return settings.ch_cluster if settings.ch_replicated_mergetree and settings.ch_cluster else ""


def _system(name: str, on: str) -> str:
    return f"clusterAllReplicas({{cluster:String}}, system.{name})" if on else f"system.{name}"


def _params(on: str, **params: Any) -> dict[str, Any]:
    return {**params, "cluster": on} if on else params


# A replica down leaves its parts unread; the fold of the parts it holds runs when it is back.
_SKIP: Final = {"skip_unavailable_shards": 1}

# A patch part's partition id is `patch-<hash>-<partition id>`. One row per patch part,
# whichever replicas hold it, so its rows count once.
UNFOLDED_SQL: Final = """
SELECT p.table AS table, p.partition_id AS partition_id, sum(p.rows) AS rows,
       min(p.modified) AS oldest
FROM (
    SELECT table, replaceRegexpOne(partition_id, '^patch-[0-9a-f]+-', '') AS partition_id,
           name, any(rows) AS rows, min(modification_time) AS modified
    FROM {parts}
    WHERE database = {db:String} AND active AND startsWith(name, 'patch-')
    GROUP BY table, partition_id, name
) AS p
LEFT JOIN (
    SELECT table, extract(command, 'PARTITION ID ''([^'']*)''') AS partition_id,
           max(create_time) AS folded_at
    FROM {mutations}
    WHERE database = {db:String} AND is_done AND command LIKE '%APPLY PATCHES%'
    GROUP BY table, partition_id
) AS f ON f.table = p.table AND f.partition_id = p.partition_id
WHERE p.modified > f.folded_at
GROUP BY p.table, p.partition_id
SETTINGS join_use_nulls = 0
"""


async def unfolded(ch: _CHClient | None = None) -> list[Unfolded]:
    """Every partition holding a patch part written after the last finished fold of that
    partition, on any replica."""
    ch = ch or _default_client()
    on = cluster()
    sql = UNFOLDED_SQL.replace("{parts}", _system("parts", on)).replace(
        "{mutations}", _system("mutations", on)
    )
    rows = await ch.query_all(sql, params=_params(on, db=database()), settings=_SKIP)
    return [
        Unfolded(
            f"loom.{r['table']}", str(r["partition_id"]), int(r["rows"]), read_time(r["oldest"])
        )
        for r in rows
    ]


async def patched_partitions(table: str, *, ch: _CHClient | None = None) -> list[str]:
    """The partitions of `table` with an active patch part on the connected server."""
    ch = ch or _default_client()
    db, name = split_table(table)
    rows = await ch.query_all(
        "SELECT replaceRegexpOne(partition_id, '^patch-[0-9a-f]+-', '') AS p FROM system.parts"
        " WHERE database = {db:String} AND table = {t:String} AND active"
        " AND startsWith(name, 'patch-') GROUP BY p ORDER BY p",
        params={"db": db, "t": name},
    )
    return [str(r["p"]) for r in rows]


async def fold(table: str, partition_id: str, *, wait: bool, ch: _CHClient | None = None) -> None:
    """Write the patches of one partition into its parts. Per partition: on a table with a
    TTL the fold rewrites each part it touches whole."""
    ch = ch or _default_client()
    await ch.execute(
        f"ALTER TABLE {table} APPLY PATCHES IN PARTITION ID {{p:String}} "
        f"SETTINGS mutations_sync = {2 if wait else 0}",
        params={"p": partition_id},
    )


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


async def flush_part_log(ch: _CHClient | None = None) -> None:
    """Write out the part log on every replica, so a patch part written a moment ago is in
    it."""
    ch = ch or _default_client()
    on = cluster()
    where = f"ON CLUSTER '{on}' " if on else ""
    await ch.execute(f"SYSTEM FLUSH LOGS {where}part_log")


async def patches_written_since(
    tables: Iterable[str], since: datetime, *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """(table, part) of each patch part of `tables` created at or after `since` less the
    clock margin between replicas, on any replica: each replica logs only the parts it
    wrote, by its own clock."""
    ch = ch or _default_client()
    on = cluster()
    names = sorted({split_table(t)[1] for t in tables})
    rows = await ch.query_all(
        f"SELECT table, part_name FROM {_system('part_log', on)}"
        " WHERE database = {db:String} AND table IN {tables:Array(String)}"
        " AND event_type = 'NewPart' AND startsWith(part_name, 'patch-')"
        " AND event_time >= {since:DateTime} - INTERVAL 5 SECOND",
        params=_params(on, db=database(), tables=names, since=since.replace(microsecond=0)),
        settings=_SKIP,
    )
    return [(f"loom.{r['table']}", str(r["part_name"])) for r in rows]


# The table a running statement updates when it is a lightweight `UPDATE`, after any
# leading comment.
_UPDATE_RE: Final = re.compile(
    r"^\s*(?:/\*.*?\*/\s*|--[^\n]*\n\s*)*UPDATE\s+([`\"\w.]+)", re.IGNORECASE | re.DOTALL
)


async def updates_running(tables: Iterable[str], *, ch: _CHClient | None = None) -> list[str]:
    """The tables of `tables` a lightweight `UPDATE` runs on now, on any replica: each one
    writes a patch part when it ends."""
    ch = ch or _default_client()
    on = cluster()
    wanted = {split_table(t): t for t in tables}
    rows = await ch.query_all(
        f"SELECT current_database AS db, query FROM {_system('processes', on)}"
        " WHERE positionCaseInsensitive(query, 'UPDATE') > 0",
        params=_params(on),
        settings=_SKIP,
    )
    found: set[str] = set()
    for r in rows:
        m = _UPDATE_RE.match(str(r["query"]))
        if m is None:
            continue
        db, _, name = m[1].replace("`", "").replace('"', "").rpartition(".")
        table = wanted.get((db or str(r["db"]), name))
        if table is not None:
            found.add(table)
    return sorted(found)
