"""The copy engines of `loom cell move precopy` (docs/architecture/cells.md, "Moving an
org"): an org's rows of one table at a time, unit by unit, from the source cell C1 to the
target cell C2, each unit verified at C2 and recorded in C2's `loom.cell_move_units`.

A Postgres unit is a table's rows of the org (of one namespace, when the table has a
`namespace` column and no cascading child), with its children's rows. C1 reads it in one
`REPEATABLE READ READ ONLY` transaction; C2 deletes its copy, writes the rows with `COPY
FROM`, reads them back in the same format, compares the SHA-256 of both streams and
records the unit, all in one transaction. Equal majors copy in the binary format; a newer
C2 reads the text format, with both sessions on `TEXT_SETTINGS`.

A ClickHouse unit is a table's rows of the org in one of C1's partitions. Its fingerprint
is the count and the sum of `cityHash64` over every stored column, read with `FINAL` on an
engine that merges rows; C1's is read before and after the rows, which must agree. C2
marks the unit unrecorded, deletes its copy, writes the rows with an insert token of the
move, its owner, the unit and the attempt, and records the unit once the rows written and
C2's fingerprint match C1's. A view's source or target (`staged`) is written to a staging
table and moved into place by partition, so C2's views do not fire on the copy. `apply`
records each unit with its partition's part set at both cells (`Parts`), so a later pass
reads only the partitions whose parts changed.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from server.cli.cell_move_fence import Side
from server.core import authority_copy, ch_names, pg_mirrors

# A unit's attempts before the move stops (exit 5).
ATTEMPTS = 3
# The session settings of both cells' copy sessions: the text format pg_dump uses, which a
# newer major reads as an older one wrote it.
TEXT_SETTINGS = {
    "DateStyle": "ISO",
    "IntervalStyle": "postgres",
    "TimeZone": "UTC",
    "extra_float_digits": "3",
    "bytea_output": "hex",
}
# Rows past this stay in a temporary file instead of memory while a unit is copied.
_SPOOL_BYTES = 64 << 20
# A partition id as ClickHouse names it, the one value written into an ALTER statement.
_PARTITION_ID = re.compile(r"^[0-9A-Za-z_-]{1,128}$")
# The names a copy's reads give what they compute, which no table's column takes: an alias
# that shadowed a column would be read in its place.
_ROWS, _HASH, _PARTITION = "_cell_move_rows", "_cell_move_hash", "_cell_move_partition"
# The stored columns' kinds a copy carries; the rest are computed by the table.
_COMPUTED = ("MATERIALIZED", "ALIAS", "EPHEMERAL")
# A ClickHouse unit's `parts` is `<C1's part set>/<C2's>` (`Parts`), '' when not read.
_RECORD = (
    "INSERT INTO loom.cell_move_units "
    "(org, move_id, source_table, namespace, partition_id, unit, fingerprint, parts) "
    "VALUES ($1, $2, $3, $4, $5, '', $6, $7) "
    "ON CONFLICT (org, move_id, source_table, namespace, partition_id, unit) "
    "DO UPDATE SET fingerprint = EXCLUDED.fingerprint, parts = EXCLUDED.parts, "
    "verified_at = now()"
)
_RECORD_PARTS = (
    "UPDATE loom.cell_move_units SET parts = $6 WHERE org = $1 AND move_id = $2 "
    "AND source_table = $3 AND namespace = '' AND partition_id = $4 AND unit = '' "
    "AND fingerprint = $5"
)


class CopyFailed(Exception):
    """A unit failed its verification `ATTEMPTS` times; the move stops with exit 5."""


class NotCopyable(Exception):
    """A table the two cells cannot copy between as they stand; `plan` stops (exit 2)."""


@dataclass(frozen=True)
class Move:
    """The move a copy session writes for: its id, its current owner and its org."""

    move_id: str
    owner: str
    org: str

    def token(self, unit: str, attempt: int) -> str:
        """The insert token of one attempt at one unit: a retry of the attempt lands once,
        and no other attempt or owner's copy is dropped as its duplicate."""
        return f"{self.move_id}/{self.owner}/{unit}/{attempt}"


async def as_move(conn: Any, move: Move) -> None:
    """Make the open transaction on C2's `conn` the move's own session, which C2's fence
    lets write the org's rows while its tenancy row reads `incoming`."""
    await conn.execute(
        "SELECT set_config('loom.move_id', $1, true), set_config('loom.move_owner', $2, true)",
        move.move_id,
        move.owner,
    )


async def record(
    conn: Any,
    move: Move,
    table: str,
    namespace: str,
    partition: str,
    fingerprint: str,
    parts: str = "",
) -> None:
    """Record a verified unit (or `authority_copy.FORGOTTEN`, unrecorded) at C2."""
    await conn.execute(
        _RECORD, move.org, move.move_id, table, namespace, partition, fingerprint, parts
    )


async def record_parts(
    conn: Any, move: Move, table: str, partition: str, fingerprint: str, parts: str
) -> None:
    """Record the part sets at which a ClickHouse unit was read again and still matched
    its recorded `fingerprint`."""
    async with conn.transaction():
        await as_move(conn, move)
        await conn.execute(
            _RECORD_PARTS, move.org, move.move_id, table, partition, fingerprint, parts
        )


# --- Postgres ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PgTable:
    """A Postgres table as a copy names it: its stored columns, the order a unit is read in
    (its primary key, else the whole row), and the children its deletes cascade to."""

    name: str
    columns: tuple[str, ...]
    order: tuple[str, ...]
    by_namespace: bool
    children: tuple[PgTable, ...] = ()

    def select(self) -> str:
        cols = ", ".join(_pg_ident(c) for c in self.columns)
        order = ", ".join(_pg_ident(c) for c in self.order) or 'r::text COLLATE "C"'
        where = "org = $1" + (" AND namespace = $2" if self.by_namespace else "")
        return f"SELECT {cols} FROM loom.{_pg_ident(self.name)} r WHERE {where} ORDER BY {order}"


def _pg_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


_COLUMNS = (
    "SELECT a.attname FROM pg_attribute a "
    "WHERE a.attrelid = to_regclass($1) AND a.attnum > 0 AND NOT a.attisdropped "
    "AND a.attgenerated = '' ORDER BY a.attnum"
)
_KEY = (
    "SELECT a.attname FROM pg_index i "
    "CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, n) "
    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
    "WHERE i.indrelid = to_regclass($1) AND i.indisprimary ORDER BY k.n"
)


async def pg_table(
    source: Any, target: Any, name: str, children: Sequence[str] = (), *, child: bool = False
) -> PgTable:
    """`name` as both cells store it, a `child` copied whole for the org in its parent's
    unit. Refuses (`NotCopyable`) a table C2 lacks or lacking one of C1's columns: C2's
    schema is the same or newer, never older."""
    qualified = f"loom.{name}"
    columns = tuple(r["attname"] for r in await source.fetch(_COLUMNS, qualified))
    theirs = {r["attname"] for r in await target.fetch(_COLUMNS, qualified)}
    if not columns or not set(columns) <= theirs:
        missing = sorted(set(columns) - theirs) or ["the table"]
        raise NotCopyable(f"{qualified}: the target lacks {', '.join(missing)}")
    order = tuple(r["attname"] for r in await source.fetch(_KEY, qualified))
    kids = tuple([await pg_table(source, target, c, child=True) for c in children])
    by_namespace = "namespace" in columns and not kids and not child
    return PgTable(name, columns, order, by_namespace, kids)


async def pg_units(source: Any, table: PgTable, org: str) -> list[str]:
    """The namespaces of the org's rows in `table` at C1, or `['']` for one unit."""
    if not table.by_namespace:
        return [""]
    rows = await source.fetch(
        f"SELECT DISTINCT namespace FROM loom.{_pg_ident(table.name)} WHERE org = $1 "
        "ORDER BY namespace",
        org,
    )
    return [str(r["namespace"]) for r in rows]


class _Digest:
    """A COPY stream's SHA-256, and its bytes in a spool file when `keep` is set."""

    def __init__(self, keep: bool) -> None:
        self.hash = hashlib.sha256()
        self.spool = tempfile.SpooledTemporaryFile(_SPOOL_BYTES) if keep else None

    async def __call__(self, chunk: bytes) -> None:
        self.hash.update(chunk)
        if self.spool is not None:
            self.spool.write(chunk)


async def _copy_out(conn: Any, table: PgTable, args: list[Any], fmt: str, keep: bool) -> _Digest:
    digest = _Digest(keep)
    await conn.copy_from_query(table.select(), *args, output=digest, format=fmt)
    return digest


async def copy_pg_unit(
    source: Any, target: Any, move: Move, table: PgTable, namespace: str, *, fmt: str
) -> str:
    """Copy one unit, verified, and record it at C2; returns its fingerprint. A mismatch
    is tried again with a fresh read, and the `ATTEMPTS`th raises `CopyFailed`."""
    args: list[Any] = [move.org, namespace] if table.by_namespace else [move.org]
    tables = (table, *table.children)
    where = "org = $1" + (" AND namespace = $2" if table.by_namespace else "")
    for _ in range(ATTEMPTS):
        read: list[_Digest] = []
        try:
            async with source.transaction(isolation="repeatable_read", readonly=True):
                for t in tables:
                    read.append(await _copy_out(source, t, args[: 1 + t.by_namespace], fmt, True))
            async with target.transaction():
                await as_move(target, move)
                await target.execute(
                    f"DELETE FROM loom.{_pg_ident(table.name)} WHERE {where}", *args
                )
                for t, got in zip(tables, read, strict=True):
                    assert got.spool is not None
                    got.spool.seek(0)
                    await target.copy_to_table(
                        t.name,
                        source=got.spool,
                        columns=list(t.columns),
                        schema_name="loom",
                        format=fmt,
                    )
                sent = [d.hash.hexdigest() for d in read]
                for t, digest in zip(tables, sent, strict=True):
                    back = await _copy_out(target, t, args[: 1 + t.by_namespace], fmt, False)
                    if back.hash.hexdigest() != digest:
                        raise _Mismatch
                fingerprint = "sha256:" + hashlib.sha256(" ".join(sent).encode()).hexdigest()
                await record(target, move, table.name, namespace, "", fingerprint)
                return fingerprint
        except _Mismatch:
            continue
        finally:
            for got in read:
                if got.spool is not None:
                    got.spool.close()
    raise CopyFailed(
        f"loom.{table.name}: the rows read back at the target differ from the source's "
        f"{ATTEMPTS} times; a column's type writes differently there"
    )


class _Mismatch(Exception):
    pass


async def clear_pg(
    target: Any,
    move: Move,
    name: str,
    *,
    batch: int = 5000,
    before: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Delete the org's rows of `name` at a cell (C2, or C1 at removal) in batches, each
    its own transaction and each after `before()` when given; its children's go by their
    cascade. Returns the rows deleted."""
    sql = (
        f"DELETE FROM loom.{_pg_ident(name)} WHERE (tableoid, ctid) IN ("
        f"SELECT tableoid, ctid FROM loom.{_pg_ident(name)} WHERE org = $1 LIMIT $2)"
    )
    deleted = 0
    while True:
        if before is not None:
            await before()
        async with target.transaction():
            await as_move(target, move)
            status = await target.execute(sql, move.org, batch)
        n = int(str(status).rsplit(" ", 1)[-1])
        deleted += n
        if n < batch:
            return deleted


async def pg_major(conn: Any) -> int:
    return int(await conn.fetchval("SELECT current_setting('server_version_num')::int")) // 10000


# --- ClickHouse -------------------------------------------------------------------------


@dataclass(frozen=True)
class ChTable:
    """A ClickHouse table as a copy names it: its logical name (`loom.x`), its physical
    names at each cell, its stored columns, whether its engine merges rows (read with
    `FINAL`), whether it carries a projection (deleted by mutation) and whether it is
    staged."""

    name: str
    source: str
    target: str
    columns: tuple[str, ...]
    final: bool
    projected: bool
    staged: bool

    @property
    def staging(self) -> str:
        db, table = self.target.split(".", 1)
        return f"{db}.{ch_names.quote('_cell_move_' + table.strip('`'))}"

    def fingerprint_sql(self, physical: str) -> str:
        cols = ", ".join(ch_names.quote(c) for c in self.columns)
        final = " FINAL" if self.final else ""
        return (
            f"SELECT count() AS {_ROWS}, toString(sum(cityHash64(tuple({cols})))) AS {_HASH} "
            f"FROM {physical}{final} WHERE org = {{org:String}} AND _partition_id = {{p:String}}"
        )

    def read_sql(self) -> str:
        cols = ", ".join(ch_names.quote(c) for c in self.columns)
        final = " FINAL" if self.final else ""
        return (
            f"SELECT {cols} FROM {self.source}{final} "
            "WHERE org = {org:String} AND _partition_id = {p:String} FORMAT Native"
        )


def _physical(database: str, table: str) -> str:
    return f"{ch_names.quote(database)}.{ch_names.quote(table)}"


async def _ch_columns(client: Any, database: str, table: str) -> list[dict[str, Any]]:
    return list(
        await client.query_all(
            "SELECT name, default_kind FROM system.columns "
            "WHERE database = {db:String} AND table = {t:String} ORDER BY position",
            {"db": database, "t": table},
        )
    )


async def ch_table(
    source: Any,
    target: Any,
    name: str,
    databases: tuple[dict[str, str], dict[str, str]],
    *,
    staged: bool,
) -> ChTable:
    """`name` (`loom.x`) as both cells store it; `databases` map each cell's aliases to its
    databases. Refuses (`NotCopyable`) a table C2 lacks or lacking one of C1's columns."""
    alias, table = name.split(".", 1)
    c1_db, c2_db = databases[0][alias], databases[1][alias]
    columns = tuple(
        str(r["name"])
        for r in await _ch_columns(source, c1_db, table)
        if r["default_kind"] not in _COMPUTED
    )
    theirs = {str(r["name"]) for r in await _ch_columns(target, c2_db, table)}
    if not columns or not set(columns) <= theirs:
        missing = sorted(set(columns) - theirs) or ["the table"]
        raise NotCopyable(f"{name}: the target lacks {', '.join(missing)}")
    row = await source.query_one(
        "SELECT engine, create_table_query FROM system.tables "
        "WHERE database = {db:String} AND name = {t:String}",
        {"db": c1_db, "t": table},
    )
    engine = str(row["engine"]).removeprefix("Replicated").removeprefix("Shared")
    return ChTable(
        name=name,
        source=_physical(c1_db, table),
        target=_physical(c2_db, table),
        columns=columns,
        final=engine != "MergeTree",
        projected=" PROJECTION " in str(row["create_table_query"]),
        staged=staged,
    )


async def ch_units(source: Any, table: ChTable, org: str) -> list[str]:
    """C1's partitions holding the org's rows of `table`."""
    rows = await source.query_all(
        f"SELECT DISTINCT _partition_id AS {_PARTITION} FROM {table.source} "
        f"WHERE org = {{org:String}} ORDER BY {_PARTITION}",
        {"org": org},
    )
    return [str(r[_PARTITION]) for r in rows]


async def fingerprint(client: Any, table: ChTable, physical: str, org: str, p: str) -> str:
    """The org's rows of partition `p` of `physical`: `count:sum of row hashes`."""
    row = await client.query_one(table.fingerprint_sql(physical), {"org": org, "p": p})
    return f"{int(row[_ROWS])}:{row[_HASH]}"


async def part_sets(side: Side, database: str, table: str, partition: str = "") -> dict[str, str]:
    """Each partition of the table (only `partition` when one is named) by a hash of its
    active parts on every server of the cell, each part named with its server. A part name
    carries its mutation version, so an insert, a merge, a mutation or a lightweight delete
    on any server changes its partition's hash. A lightweight update's patch parts count in
    their data partition, as in `copy_units.part_sets`."""
    having, params = "", {"db": database, "t": table}
    if partition:
        having, params = " HAVING p = {p:String}", {**params, "p": partition}
    rows = await side.client.query_all(
        "SELECT replaceRegexpOne(partition_id, '^patch-[0-9a-f]+-', '') AS p, "
        "toString(cityHash64(arraySort(groupArray(concat(hostName(), '/', name))))) AS h "
        f"FROM {side.system('parts')} WHERE database = {{db:String}} AND table = {{t:String}} "
        f"AND active GROUP BY p{having}",
        params,
        settings=side.read_settings,
    )
    return {str(r["p"]): str(r["h"]) for r in rows}


@dataclass(frozen=True)
class Parts:
    """Where `apply` reads a ClickHouse table's part sets: each cell's servers and its
    databases by alias."""

    source: Side
    target: Side
    databases: tuple[dict[str, str], dict[str, str]]

    async def at_source(self, table: ChTable, partition: str = "") -> dict[str, str]:
        alias, name = table.name.split(".", 1)
        return await part_sets(self.source, self.databases[0][alias], name, partition)

    async def at_target(self, table: ChTable, partition: str = "") -> dict[str, str]:
        alias, name = table.name.split(".", 1)
        return await part_sets(self.target, self.databases[1][alias], name, partition)


def mirror_writes(name: str) -> contextlib.AbstractContextManager[None]:
    """The mover's writes to a ClickHouse table (`loom.x`) at C2. A security mirror's are
    written as its sender writes them, inside `publishing()`: its rows are C1's mirror
    rows, delivered from the head the move copies too. Any other table needs nothing."""
    if pg_mirrors.mirrored(name):
        return pg_mirrors.publishing()
    return contextlib.nullcontext()


async def copy_ch_unit(
    source: Any,
    target: Any,
    target_pg: Any,
    move: Move,
    table: ChTable,
    p: str,
    parts: Parts | None = None,
) -> str:
    """Copy the org's rows of partition `p`, verified, and record the unit at C2, with the
    partition's part sets when `parts` reads them; returns its fingerprint."""
    if not _PARTITION_ID.match(p):
        raise NotCopyable(f"{table.name}: partition id {p!r} is not one ClickHouse names")
    with mirror_writes(table.name):
        for attempt in range(1, ATTEMPTS + 1):
            # C1's part set is read before its rows, C2's once the copy is in place and
            # before it is verified: a change after either read changes that set.
            c1_parts = (await parts.at_source(table, p)).get(p, "") if parts else ""
            before = await fingerprint(source, table, table.source, move.org, p)
            block = await source.raw_bytes(table.read_sql(), {"org": move.org, "p": p})
            after = await fingerprint(source, table, table.source, move.org, p)
            if before != after:
                continue  # a write landed at C1 during the read
            async with target_pg.transaction():
                await as_move(target_pg, move)
                await record(target_pg, move, table.name, "", p, authority_copy.FORGOTTEN)
            await clear_ch(target, table, move.org, p)
            # A partition C1 no longer holds the org in (its rows deleted there) is one the
            # clear has emptied: there is nothing to insert, only the empty unit to verify.
            empty = before.startswith("0:")
            if not empty and not await _insert_unit(target, move, table, p, block, before, attempt):
                continue
            c2_parts = (await parts.at_target(table, p)).get(p, "") if parts else ""
            if await fingerprint(target, table, table.target, move.org, p) != before:
                continue
            recorded_parts = f"{c1_parts}/{c2_parts}" if parts else ""
            async with target_pg.transaction():
                await as_move(target_pg, move)
                await record(target_pg, move, table.name, "", p, f"f1:{before}", recorded_parts)
            return f"f1:{before}"
    raise CopyFailed(
        f"{table.name}: partition {p} did not verify at the target in {ATTEMPTS} attempts"
    )


async def _insert_unit(
    target: Any, move: Move, table: ChTable, p: str, block: bytes, before: str, attempt: int
) -> bool:
    """Insert C1's block of the unit at C2, through the staging table for a view's source;
    False when the rows written are not C1's."""
    into = table.target
    if table.staged:
        await target.execute(f"CREATE TABLE IF NOT EXISTS {table.staging} AS {table.target}")
        await target.execute(f"ALTER TABLE {table.staging} DROP PARTITION ID '{p}'")
        into = table.staging
    written = await target.insert_native(
        into,
        table.columns,
        block,
        settings={"insert_deduplication_token": move.token(f"{table.name}/{p}", attempt)},
    )
    # A short write fails here. A block dropped as a duplicate of its token still reports
    # its rows, so only the fingerprint of C2's copy, read after this, catches that one.
    if written != int(before.split(":", 1)[0]):
        return False
    if table.staged:
        if await fingerprint(target, table, table.staging, move.org, p) != before:
            return False
        await target.execute(
            f"ALTER TABLE {table.staging} MOVE PARTITION ID '{p}' TO TABLE {table.target}"
        )
    return True


async def drop_staging(target: Any, table: ChTable) -> None:
    if table.staged:
        await target.execute(f"DROP TABLE IF EXISTS {table.staging}")


async def clear_ch(target: Any, table: ChTable, org: str, partition: str = "") -> None:
    """Delete the org's rows of `table` at C2, of one partition when one is named, done
    before it returns. A table that carries a projection takes a mutation."""
    where, params = "WHERE org = {org:String}", {"org": org}
    if partition:
        where, params = where + " AND _partition_id = {p:String}", {**params, "p": partition}
    with mirror_writes(table.name):
        if table.projected:
            await target.execute(
                f"ALTER TABLE {table.target} DELETE {where}", params, settings={"mutations_sync": 2}
            )
        else:
            await target.execute(
                f"DELETE FROM {table.target} {where}",
                params,
                settings={"lightweight_deletes_sync": 2},
            )
