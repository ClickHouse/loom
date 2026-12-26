"""The statements the index build sends on a plane's staging table (`IndexSpec`) that are
the same for every plane: the table's active parts by partition, the mutation that builds
a partition's graphs and its state since a read of ClickHouse's clock beside whether the
partition's parts hold their graphs, the swap of a partition into the index table, and
the namespaces that hold rows of the staging table or of the index table. The plane's
store sends the ones that read its source table (`build.IndexStore`), and picks each
one's table by `BuildReads`.

A partition id is checked to be hexadecimal before a mutation or a swap names it
(`checked_ids`, the check the stores and the erasure step make too), and every table
name is the spec's, never a request's.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Final, NamedTuple

from server.core.ch import statement_timeout
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index.domain import FILL_SECONDS, MATERIALIZE_FAIL_SECONDS, IndexSpec

# A partition id as ClickHouse derives one from a partition key.
_PARTITION_ID: Final = re.compile(r"[0-9a-f]+")
# What the reason of a mutation ClickHouse killed reads as when it names none.
KILLED: Final = "the mutation was killed"

# The active parts of each partition of a staging table, by partition, on the replica
# that answers, and how many of them hold their graph: the merge phase waits on the
# count, and the graphs are built once every part has its own.
STAGING_PARTS = (
    "SELECT partition_id, count() AS parts, sum(rows) AS n, "
    "countIf(secondary_indices_uncompressed_bytes > 0) AS graphs, groupArray(rows) AS part_rows "
    "FROM system.parts WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)} GROUP BY partition_id ORDER BY partition_id"
)
# ClickHouse's clock, which stamps a mutation's `create_time`, as text
# `MATERIALIZE_STATE` parses back.
CLOCK = "SELECT toString(now64(3, 'UTC')) AS now"
# The mutations that build the graphs of one partition of a staging table since `since`,
# a `CLOCK` read: their ids, whether every one is done, whether one was killed, and the
# reason of a failed attempt made `persist` seconds or more after its mutation was
# created; and whether an active part of the partition lacks its graph. The partition is
# named in the command, so two builds in flight never read each other's mutation. A
# MergeTree table drops a killed mutation from `system.mutations` rather than flag it
# (`is_killed`): the build reads that kill from the ids. One statement reads both system
# tables, so one replica answers with its own mutations and its own parts, and the
# mutations are a scalar subquery, which ClickHouse runs before the parts are read: a
# mutation that ends between the two reads is seen under way, never done beside a part
# it had not built yet.
MATERIALIZE_STATE = (
    "WITH (SELECT tuple(groupArray(mutation_id), min(is_done), max(is_killed), "
    "anyIf(latest_fail_reason, latest_fail_reason != '' "
    "AND latest_fail_time >= create_time + toIntervalSecond({persist:UInt32}))) "
    "FROM system.mutations WHERE database = currentDatabase() AND table = {table:String} "
    "AND position(command, 'MATERIALIZE INDEX embedding_hnsw') > 0 "
    "AND position(command, concat('PARTITION ID \\'', {pid:String}, '\\'')) > 0 "
    "AND create_time >= toDateTime(parseDateTime64BestEffort({since:String}, 3, 'UTC'))) "
    "AS m SELECT m.1 AS ids, m.2 AS done, m.3 AS killed, m.4 AS failure, "
    "countIf(secondary_indices_uncompressed_bytes > 0) < count() AS lacking "
    "FROM system.parts WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id = {pid:String}"
)


def materialize_sql(spec: IndexSpec) -> str:
    """The graphs of one partition of the spec's staging table, built by a mutation
    ClickHouse runs in the background (`mutations_sync = 0`)."""
    return (
        f"ALTER TABLE {spec.staging_table} MATERIALIZE INDEX embedding_hnsw "
        "IN PARTITION ID {pid:String}"
    )


def replace_sql(spec: IndexSpec) -> str:
    """The staging table's parts of one partition, graphs and all, in place of the index
    table's partition of the same id: one atomic swap that searches never see half
    done."""
    return (
        f"ALTER TABLE {spec.index_table} REPLACE PARTITION ID {{pid:String}} "
        f"FROM {spec.staging_table}"
    )


def staged_sql(spec: IndexSpec) -> str:
    """The namespaces that hold a row of the spec's staging table (`_held_sql`)."""
    return _held_sql(spec.staging_table)


def indexed_sql(spec: IndexSpec) -> str:
    """The namespaces that hold a row of the spec's index table (`_held_sql`)."""
    return _held_sql(spec.index_table)


def _held_sql(table: str) -> str:
    """The namespaces that hold a row of `table`, the spec's staging or index table: a
    scan of its `org` and `namespace` columns, the first two of its sort key."""
    return f"SELECT org, namespace FROM {table} GROUP BY org, namespace ORDER BY org, namespace"


class BuildReads(NamedTuple):
    """A store's statements that read or fill one table, the index table or its staging
    table: the table, what a lacked row is, the fill, the partition ids and one stored
    key."""

    table: str
    missing: str
    fill: str
    partition_ids: str
    sample_one: str


class WalkReads(NamedTuple):
    """A store's `BuildReads` of the index table and its staging table, by whether the
    table is the staging table, and the same for a namespace whose rows expire, whose
    read of lacked rows and fill leave out the rows past their expiry."""

    plain: Mapping[bool, BuildReads]
    expiring: Mapping[bool, BuildReads]

    def of(self, staged: bool, days: int = 0) -> BuildReads:
        """The statements on the staging table with `staged`, else the index table, in a
        namespace whose rows expire `days` after their `created_at` (0: never)."""
        return (self.expiring if days else self.plain)[staged]


def checked_ids(table: str, ids: Iterable[str]) -> list[str]:
    """`ids`, partition ids `table` returned, each checked to be hexadecimal before a
    statement names it; raises on one that is not."""
    out = list(ids)
    if not all(_PARTITION_ID.fullmatch(pid) for pid in out):
        raise ValueError(f"{table} returned a partition id that is not hexadecimal")
    return out


async def parts(spec: IndexSpec, ids: list[str], *, ch: _CHClient | None = None) -> dict[str, Any]:
    """The spec's staging table's active parts of the partitions `ids` (a namespace's, as
    its store read them) on the replica that answers: the ids (`ids`), how many parts
    (`parts`), their rows (`n`), each part's rows (`part_rows`) and the partitions whose
    parts do not all hold their graph yet (`lacking`)."""
    out: dict[str, Any] = {"ids": ids, "parts": 0, "n": 0, "part_rows": [], "lacking": []}
    if not ids:
        return out
    rows = await (ch or _default_client()).query_all(
        STAGING_PARTS, params={"table": spec.staging_name, "ids": ids}
    )
    for row in rows:
        count = int(row["parts"] or 0)
        out["parts"] += count
        out["n"] += int(row["n"] or 0)
        out["part_rows"] += [int(n) for n in row["part_rows"] or ()]
        if int(row["graphs"] or 0) < count:
            out["lacking"].append(str(row["partition_id"]))
    return out


async def materialize(spec: IndexSpec, pid: str, *, ch: _CHClient | None = None) -> None:
    """Ask ClickHouse to build the graphs of the staging table's partition `pid`: the
    mutation runs in the background."""
    (pid,) = checked_ids(spec.staging_table, [pid])
    await (ch or _default_client()).execute(
        materialize_sql(spec), params={"pid": pid}, settings={"mutations_sync": 0}
    )


async def clock(*, ch: _CHClient | None = None) -> str:
    """ClickHouse's clock now, the one that stamps the mutations `materialize_state`
    reads, whichever store holds the build's state."""
    row = await (ch or _default_client()).query_one(CLOCK)
    if row is None:
        raise RuntimeError("ClickHouse returned no row for its clock")
    return str(row["now"])


async def materialize_state(
    spec: IndexSpec, pid: str, *, since: str, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The mutations that build the graphs of the staging table's partition `pid`
    created at or after `since` (a `clock` read): their ids, sorted (`ids`),
    whether every one is done (`done`), and why one failed for good (`failure`, '' with
    none): it was killed and flagged so, or an attempt still failed
    `MATERIALIZE_FAIL_SECONDS` after its mutation was created. An earlier failed attempt
    is ClickHouse's to try again. A killed mutation that ClickHouse dropped is missing
    from `ids`, and so is a finished one it no longer keeps. Beside them, whether an
    active part of the partition lacks its graph (`lacking`), read on the same replica
    after the mutations."""
    row = await (ch or _default_client()).query_one(
        MATERIALIZE_STATE,
        {
            "table": spec.staging_name,
            "pid": pid,
            "since": since,
            "persist": MATERIALIZE_FAIL_SECONDS,
        },
    )
    row = row or {}
    ids = sorted(str(i) for i in row.get("ids") or ())
    failure = str(row.get("failure") or "") or (KILLED if row.get("killed") else "")
    return {
        "ids": ids,
        "done": bool(ids) and bool(row.get("done")),
        "failure": failure,
        "lacking": bool(row.get("lacking")),
    }


async def replace(spec: IndexSpec, pid: str, *, ch: _CHClient | None = None) -> None:
    """Move the staging table's partition `pid` into the index table, in place of the
    index table's partition of that id, within `FILL_SECONDS`: the build stamps the swap
    as a fill."""
    (pid,) = checked_ids(spec.staging_table, [pid])
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(
            replace_sql(spec), params={"pid": pid}, settings={"max_execution_time": FILL_SECONDS}
        )


async def staged(spec: IndexSpec, *, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """Every (org, namespace) that holds a row of the spec's staging table."""
    rows = await (ch or _default_client()).query_all(staged_sql(spec))
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def indexed(spec: IndexSpec, *, ch: _CHClient | None = None) -> frozenset[tuple[str, str]]:
    """Every (org, namespace) that holds a row of the spec's index table."""
    rows = await (ch or _default_client()).query_all(indexed_sql(spec))
    return frozenset((str(r["org"]), str(r["namespace"])) for r in rows)
