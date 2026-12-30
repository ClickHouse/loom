"""The copy engines of `loom cell move precopy`: an org's rows of one table at a time,
unit by unit, from the source cell C1 to the target cell C2, each unit verified at C2 and
recorded in C2's `loom.cell_move_units`. A Postgres unit is read in one snapshot and
checked by digest; a ClickHouse unit is checked by its fingerprint at C1 before and after
the read and at C2 after the write. docs/architecture/cells.md, "Precopy", gives the units,
the order of each step and why.

`apply` records each ClickHouse unit with its part sets at both cells (`PartSets`): the
parts that hold the org's rows in the partition. A later pass reads a unit again only at a
cell where they changed.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.cli.cell_move_fence import Side
from server.cli.copy_units import FORM, READ_SETTINGS
from server.core import authority_copy, ch_names
from server.core.schema.staging_tables import SOURCE_SQL, staging_statement
from server.core.schema.vector_codec_ddl import CODEC_SETTINGS_SQL, NO_CODEC, CodecSettings

# A unit's attempts before the move stops (exit 5).
ATTEMPTS = 3  # not a setting: a unit that fails three verifications in a row has a cause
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
# The name every staging table at C2 starts with: one move per cell at a time, so each one
# there is this move's.
STAGING_PREFIX = "_cell_move_"
# A ClickHouse unit's `parts`: `<C1's part set>/<C2's>` (`join_sets`), '' when not read.
_RECORD = (
    "INSERT INTO loom.cell_move_units "
    "(org, move_id, source_table, namespace, partition_id, unit, fingerprint, parts) "
    "VALUES ($1, $2, $3, $4, $5, '', $6, $7) "
    "ON CONFLICT (org, move_id, source_table, namespace, partition_id, unit) "
    "DO UPDATE SET fingerprint = EXCLUDED.fingerprint, parts = EXCLUDED.parts, "
    "verified_at = now()"
)
_RECORD_SETS = (
    "UPDATE loom.cell_move_units SET parts = $6 WHERE org = $1 AND move_id = $2 "
    "AND source_table = $3 AND namespace = '' AND partition_id = $4 AND unit = '' "
    "AND fingerprint = $5"
)
_UNRECORD = (
    "DELETE FROM loom.cell_move_units WHERE org = $1 AND move_id = $2 AND source_table = $3 "
    "AND namespace = $4 AND partition_id = $5"
)


class CopyFailed(Exception):
    """A unit failed its verification `ATTEMPTS` times, or an abort's sweeps still found
    rows of the org; the move stops with exit 5."""


class NotCopyable(Exception):
    """A table the two cells cannot copy between as they stand; the move stops (exit 2)."""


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
    sets: str = "",
) -> None:
    """Record a verified unit (or `authority_copy.FORGOTTEN`, unrecorded) at C2, with a
    ClickHouse unit's part sets (`join_sets`) when they were read."""
    await conn.execute(
        _RECORD, move.org, move.move_id, table, namespace, partition, fingerprint, sets
    )


async def record_sets(
    conn: Any, move: Move, table: str, partition: str, fingerprint: str, sets: str
) -> None:
    """Record the part sets at which a ClickHouse unit was read again and still matched
    its recorded `fingerprint`."""
    async with conn.transaction():
        await as_move(conn, move)
        await conn.execute(
            _RECORD_SETS, move.org, move.move_id, table, partition, fingerprint, sets
        )


async def recorded(conn: Any, move: Move, table: str) -> set[tuple[str, str]]:
    """The units of `table` C2 records for the move, as (namespace, partition) pairs."""
    rows = await conn.fetch(
        "SELECT namespace, partition_id FROM loom.cell_move_units "
        "WHERE org = $1 AND move_id = $2 AND source_table = $3",
        move.org,
        move.move_id,
        table,
    )
    return {(str(r["namespace"]), str(r["partition_id"])) for r in rows}


# --- Postgres ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PgTable:
    """A Postgres table as a copy names it: its stored columns, the order a unit is read in
    (its primary key, each text column under the "C" collation, else the whole row), and
    the children its deletes cascade to."""

    name: str
    columns: tuple[str, ...]
    order: tuple[str, ...]
    by_namespace: bool
    children: tuple[PgTable, ...] = ()

    def select(self) -> str:
        cols = ", ".join(_pg_ident(c) for c in self.columns)
        order = ", ".join(self.order) or 'r::text COLLATE "C"'
        where = "org = $1" + (" AND namespace = $2" if self.by_namespace else "")
        return f"SELECT {cols} FROM loom.{_pg_ident(self.name)} r WHERE {where} ORDER BY {order}"


def _pg_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


_COLUMNS = (
    "SELECT a.attname FROM pg_attribute a "
    "WHERE a.attrelid = to_regclass($1) AND a.attnum > 0 AND NOT a.attisdropped "
    "AND a.attgenerated = '' ORDER BY a.attnum"
)
# The primary key's columns in order, each with whether it sorts by a collation.
_KEY = (
    "SELECT a.attname, a.attcollation <> 0 AS collated FROM pg_index i "
    "CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, n) "
    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
    "WHERE i.indrelid = to_regclass($1) AND i.indisprimary ORDER BY k.n"
)


async def pg_table(
    source: Any, target: Any, name: str, children: Sequence[str] = (), *, child: bool = False
) -> PgTable:
    """`name` as both cells store it, a `child` copied whole for the org in its parent's
    unit. Refuses (`NotCopyable`) a table C2 lacks or lacking one of C1's columns: C2's
    schema is the same or newer, never older. A text key column sorts under "C" on both
    cells, whatever each database's default collation, so both stream a unit's rows in one
    order."""
    qualified = f"loom.{name}"
    columns = tuple(r["attname"] for r in await source.fetch(_COLUMNS, qualified))
    theirs = {r["attname"] for r in await target.fetch(_COLUMNS, qualified)}
    if not columns or not set(columns) <= theirs:
        missing = sorted(set(columns) - theirs) or ["the table"]
        raise NotCopyable(f"{qualified}: the target lacks {', '.join(missing)}")
    order = tuple(
        _pg_ident(r["attname"]) + (' COLLATE "C"' if r["collated"] else "")
        for r in await source.fetch(_KEY, qualified)
    )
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


async def copy_pg_table(source: Any, target: Any, move: Move, table: PgTable, *, fmt: str) -> int:
    """Copy every unit of `table` C1 lists, then delete each unit C2 records that C1 no
    longer lists; returns the units copied."""
    listed = await pg_units(source, table, move.org)
    for namespace in listed:
        await copy_pg_unit(source, target, move, table, namespace, fmt=fmt)
    gone = await recorded(target, move, table.name) - {(n, "") for n in listed}
    for namespace, _ in sorted(gone):
        await drop_pg_unit(target, move, table, namespace)
    return len(listed)


async def drop_pg_unit(target: Any, move: Move, table: PgTable, namespace: str) -> None:
    """Delete a unit C1 no longer lists, the org's rows of `namespace` in `table` at C2
    (its children's by their cascade), with its record, in one transaction."""
    async with target.transaction():
        await as_move(target, move)
        await target.execute(
            f"DELETE FROM loom.{_pg_ident(table.name)} WHERE org = $1 AND namespace = $2",
            move.org,
            namespace,
        )
        await target.execute(_UNRECORD, move.org, move.move_id, table.name, namespace, "")


async def clear_pg(
    target: Any,
    move: Move,
    name: str,
    *,
    batch: int = 5000,
    before: Callable[[], Awaitable[None]] | None = None,
    then: Callable[[Any, str], Awaitable[None]] | None = None,
) -> int:
    """Delete the org's rows of `name` at a cell (C2, or C1 at removal) in batches, each
    its own transaction, after `before()` and followed in the transaction by
    `then(conn, org)` when given; its children's go by their cascade. Returns the rows
    deleted."""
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
            if then is not None:
                await then(target, move.org)
        n = int(str(status).rsplit(" ", 1)[-1])
        deleted += n
        if n < batch:
            return deleted


async def pg_major(conn: Any) -> int:
    return int(await conn.fetchval("SELECT current_setting('server_version_num')::int")) // 10000


# --- ClickHouse -------------------------------------------------------------------------


class Databases(NamedTuple):
    """Each cell's ClickHouse databases, by the alias a table name starts with
    (`ch_names.SCHEMA`, `ch_names.TELEMETRY`)."""

    source: dict[str, str]
    target: dict[str, str]


class ChTarget(NamedTuple):
    """A ClickHouse table at C2 as a delete names it: its physical name and whether it
    carries a projection, which a lightweight delete refuses (deleted by mutation).
    `by_org`: it is replicated and partitioned by org, so the org's partition is dropped. A
    delete that empties the partition's last quorum part would leave Keeper naming the part,
    and every sequentially consistent read of the table answering code 289."""

    physical: str
    projected: bool
    by_org: bool = False


@dataclass(frozen=True)
class ChTable:
    """A ClickHouse table as a copy names it: its logical name (`loom.x`), its physical
    names at each cell, its stored columns, whether each cell's engine merges rows (read
    with `FINAL`), whether C2's carries a projection and whether it is staged."""

    name: str
    source: str
    target: str
    columns: tuple[str, ...]
    source_final: bool
    target_final: bool
    projected: bool
    staged: bool
    # C2's is replicated and partitioned by org (`ChTarget.by_org`).
    target_by_org: bool = False

    @property
    def at_target(self) -> ChTarget:
        return ChTarget(self.target, self.projected, self.target_by_org)

    def staging(self, owner: str) -> str:
        """The staging table of the run `owner` at C2, so a replaced run's statements never
        reach the current run's."""
        db, table = self.target.split(".", 1)
        name = f"{STAGING_PREFIX}{owner[:12]}_{table.strip('`')}"
        return f"{db}.{ch_names.quote(name)}"

    def fingerprint_sql(self, physical: str, final: bool) -> str:
        cols = ", ".join(ch_names.quote(c) for c in self.columns)
        return (
            f"SELECT count() AS {_ROWS}, toString(sum(cityHash64(tuple({cols})))) AS {_HASH} "
            f"FROM {physical}{' FINAL' if final else ''} "
            f"WHERE org = {{org:String}} AND _partition_id = {{p:String}} "
            f"SETTINGS {READ_SETTINGS}"
        )

    def read_sql(self) -> str:
        cols = ", ".join(ch_names.quote(c) for c in self.columns)
        return (
            f"SELECT {cols} FROM {self.source}{' FINAL' if self.source_final else ''} "
            f"WHERE org = {{org:String}} AND _partition_id = {{p:String}} "
            f"SETTINGS {READ_SETTINGS} FORMAT Native"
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


def by_org(engine: str, partition_key: str) -> bool:
    """Whether a table of `engine` is replicated with a partition for each org."""
    return engine.startswith("Replicated") and partition_key == "org"


async def _engine(client: Any, database: str, table: str) -> tuple[bool, bool, bool] | None:
    """Whether the table's engine merges rows, whether it carries a projection and whether
    it is replicated with a partition for each org; None when the cell has no such table."""
    row = await client.query_one(
        "SELECT engine, partition_key, create_table_query FROM system.tables "
        "WHERE database = {db:String} AND name = {t:String}",
        {"db": database, "t": table},
    )
    if row is None:
        return None
    engine = str(row["engine"]).removeprefix("Replicated").removeprefix("Shared")
    return (
        engine != "MergeTree",
        " PROJECTION " in str(row["create_table_query"]),
        by_org(str(row["engine"]), str(row["partition_key"])),
    )


async def ch_table(
    source: Any, target: Any, name: str, databases: Databases, *, staged: bool
) -> ChTable:
    """`name` (`loom.x`) as both cells store it. Refuses (`NotCopyable`) a table C2 lacks
    or lacking one of C1's columns."""
    alias, table = name.split(".", 1)
    c1_db, c2_db = databases.source[alias], databases.target[alias]
    columns = tuple(
        str(r["name"])
        for r in await _ch_columns(source, c1_db, table)
        if r["default_kind"] not in _COMPUTED
    )
    theirs = {str(r["name"]) for r in await _ch_columns(target, c2_db, table)}
    if not columns or not set(columns) <= theirs:
        missing = sorted(set(columns) - theirs) or ["the table"]
        raise NotCopyable(f"{name}: the target lacks {', '.join(missing)}")
    source_engine = await _engine(source, c1_db, table)
    target_engine = await _engine(target, c2_db, table)
    if source_engine is None or target_engine is None:
        raise NotCopyable(f"{name}: a cell lacks the table")
    return ChTable(
        name=name,
        source=_physical(c1_db, table),
        target=_physical(c2_db, table),
        columns=columns,
        source_final=source_engine[0],
        target_final=target_engine[0],
        projected=target_engine[1],
        staged=staged,
        target_by_org=target_engine[2],
    )


async def ch_target(target: Any, name: str, databases: dict[str, str]) -> ChTarget | None:
    """`name` (`loom.x`) at C2 alone, for a delete; None when C2 has no such table."""
    alias, table = name.split(".", 1)
    found = await _engine(target, databases[alias], table)
    return None if found is None else ChTarget(_physical(databases[alias], table), *found[1:])


async def ch_units(source: Any, table: ChTable, org: str, *, threads: int) -> list[str]:
    """C1's partitions holding the org's rows of `table`."""
    rows = await source.query_all(
        f"SELECT DISTINCT _partition_id AS {_PARTITION} FROM {table.source} "
        f"WHERE org = {{org:String}} ORDER BY {_PARTITION} SETTINGS {READ_SETTINGS}",
        {"org": org, "threads": threads},
    )
    return [str(r[_PARTITION]) for r in rows]


class Fingerprint(NamedTuple):
    """A ClickHouse unit's rows of the org: their count and the sum of their hashes."""

    rows: int
    hash: str


async def _fingerprint(client: Any, sql: str, params: dict[str, Any]) -> Fingerprint:
    row = await client.query_one(sql, params)
    assert row is not None  # an aggregate over no rows answers its one row
    return Fingerprint(int(row[_ROWS]), str(row[_HASH]))


async def unit_fingerprint(
    client: Any, table: ChTable, org: str, p: str, *, target: bool, threads: int
) -> str:
    """The org's rows of partition `p` of `table` at C1 (at C2 with `target`), as a unit's
    record holds them: `form:count:sum of row hashes`."""
    physical, final = (
        (table.target, table.target_final) if target else (table.source, table.source_final)
    )
    params = {"org": org, "p": p, "threads": threads}
    now = await _fingerprint(client, table.fingerprint_sql(physical, final), params)
    return f"{FORM}:{now.rows}:{now.hash}"


# The part set of a partition where no part holds a row of the org. A read set is never '',
# so a unit recorded with '' (by `precopy`, which reads none) is read again.
NO_PARTS = "-"
# A patch part's partition id is `patch-<hash>-<partition id>`.
_PATCHED = "replaceRegexpOne(partition_id, '^patch-[0-9a-f]+-', '')"


def join_sets(c1: str, c2: str) -> str:
    """A ClickHouse unit's recorded `parts`: its part set at C1 and at C2."""
    return f"{c1}/{c2}"


def split_sets(parts: str) -> tuple[str, str]:
    """A recorded `parts` as (C1's part set, C2's); '' for one that was not read."""
    c1, _, c2 = parts.partition("/")
    return c1, c2


@dataclass(frozen=True)
class PartSets:
    """Where `apply` reads a ClickHouse unit's part set at each cell: a hash of the parts
    that hold the org's rows in the partition, on every server of the cell, each named with
    its server, and of the partition's patch parts. A part name carries its mutation
    version, so an insert of the org's rows, a merge or a mutation of a part that holds
    them, or a lightweight update in the partition changes the set; another org's insert,
    which writes a part of its own, does not."""

    source: Side
    target: Side
    databases: Databases
    threads: int

    async def at_source(self, table: ChTable, org: str, p: str = "") -> dict[str, str]:
        """Each partition holding the org's rows of `table` at C1 (only `p` when named)."""
        return await self._sets_at(self.source, table.source, self.databases.source, table, org, p)

    async def at_target(self, table: ChTable, org: str, p: str = "") -> dict[str, str]:
        """Each partition holding the org's rows of `table` at C2 (only `p` when named)."""
        return await self._sets_at(self.target, table.target, self.databases.target, table, org, p)

    async def _sets_at(
        self, side: Side, physical: str, databases: dict[str, str], table: ChTable, org: str, p: str
    ) -> dict[str, str]:
        where, params = "WHERE org = {org:String}", {"org": org, "threads": self.threads}
        if p:
            where, params = where + " AND _partition_id = {p:String}", {**params, "p": p}
        rows = await side.client.query_all(
            f"SELECT _partition_id AS {_PARTITION}, toString(cityHash64(arraySort("
            f"groupUniqArray(concat(hostName(), '/', _part))))) AS {_HASH} "
            f"FROM {side.table(physical)} {where} GROUP BY {_PARTITION} "
            f"SETTINGS {READ_SETTINGS}",
            params,
            settings=side.read_settings,
        )
        sets = {str(r[_PARTITION]): str(r[_HASH]) for r in rows}
        alias, name = table.name.split(".", 1)
        for patched, h in (await _patch_sets(side, databases[alias], name, p)).items():
            if patched in sets:
                sets[patched] += f"+{h}"
        return sets


async def _patch_sets(side: Side, database: str, table: str, p: str) -> dict[str, str]:
    """Each partition of the table with patch parts, by a hash of their names on every
    server: a lightweight update writes one and leaves the data parts as they were."""
    where = (
        "database = {db:String} AND table = {t:String} AND active "
        "AND startsWith(partition_id, 'patch-')"
    )
    params = {"db": database, "t": table}
    if p:
        where, params = f"{where} AND {_PATCHED} = {{p:String}}", {**params, "p": p}
    rows = await side.client.query_all(
        f"SELECT {_PATCHED} AS {_PARTITION}, toString(cityHash64(arraySort("
        f"groupArray(concat(hostName(), '/', name))))) AS {_HASH} "
        f"FROM {side.system('parts')} WHERE {where} GROUP BY {_PARTITION}",
        params,
        settings=side.read_settings,
    )
    return {str(r[_PARTITION]): str(r[_HASH]) for r in rows}


async def _read(source: Any, table: ChTable, params: dict[str, Any], into: Any) -> None:
    async with source.raw_stream(table.read_sql(), params) as stream:
        async for chunk in stream:
            into.write(chunk)


async def copy_ch_unit(
    source: Any,
    target: Any,
    target_pg: Any,
    move: Move,
    table: ChTable,
    p: str,
    *,
    threads: int,
    sets: PartSets | None = None,
) -> str | None:
    """Copy the org's rows of partition `p` and record the unit at C2 once it verifies, with
    its part sets when `sets` reads them; returns its fingerprint. A unit C1 changed during
    its read lands as read and stays unrecorded, for the next pass or the delta after the
    hold (None). C2 holding other rows than the attempt read or sent is tried again, and the
    `ATTEMPTS`th raises `CopyFailed`. A staged table's staging table must exist
    (`create_staging`, once a pass)."""
    if not _PARTITION_ID.match(p):
        raise NotCopyable(f"{table.name}: partition id {p!r} is not one ClickHouse names")
    unit = f"{table.name}/{p}"
    params = {"org": move.org, "p": p, "threads": threads}
    at_source = table.fingerprint_sql(table.source, table.source_final)
    at_target = table.fingerprint_sql(table.target, table.target_final)
    for attempt in range(1, ATTEMPTS + 1):
        # C1's part set is read before its rows, C2's once the copy is in place and before
        # it is verified: a change after either read changes that set.
        c1_set = (await sets.at_source(table, move.org, p)).get(p, NO_PARTS) if sets else ""
        with tempfile.SpooledTemporaryFile(_SPOOL_BYTES) as block:
            before = await _fingerprint(source, at_source, params)
            await _read(source, table, params, block)
            after = await _fingerprint(source, at_source, params)
            async with target_pg.transaction():
                await as_move(target_pg, move)
                await record(target_pg, move, table.name, "", p, authority_copy.FORGOTTEN)
            await clear_ch(target, table.at_target, move.org, p)
            # A partition C1 no longer holds the org in (its rows deleted there) is one the
            # clear has emptied: there is nothing to insert, only the empty unit to verify.
            written = 0
            if before.rows:
                written = await _write(target, table, move, p, block, move.token(unit, attempt))
        c2_set = (await sets.at_target(table, move.org, p)).get(p, NO_PARTS) if sets else ""
        landed = await _fingerprint(target, at_target, params)
        # The count first: C2 holding other rows than the insert sent is a difference
        # whatever C1 did during the read.
        if landed.rows != written:
            continue
        if after != before:
            return None  # a write landed at C1 during the read, which fails nothing
        if landed != before:
            continue
        fingerprint = f"{FORM}:{before.rows}:{before.hash}"
        recorded_sets = join_sets(c1_set, c2_set) if sets else ""
        async with target_pg.transaction():
            await as_move(target_pg, move)
            await record(target_pg, move, table.name, "", p, fingerprint, recorded_sets)
        return fingerprint
    raise CopyFailed(
        f"{table.name}: partition {p} did not verify at the target in {ATTEMPTS} attempts"
    )


async def _write(target: Any, table: ChTable, move: Move, p: str, block: Any, token: str) -> int:
    """Insert `block` into partition `p` of C2's table, through the run's staging table
    when the table is `staged` (`create_staging` creates it); returns the rows written."""
    if not table.staged:
        return int(await target.insert_native(table.target, table.columns, block, token=token))
    staging = table.staging(move.owner)
    await target.execute(f"ALTER TABLE {staging} DROP PARTITION ID '{p}'")
    written = await target.insert_native(staging, table.columns, block, token=token)
    await target.execute(f"ALTER TABLE {staging} MOVE PARTITION ID '{p}' TO TABLE {table.target}")
    return int(written)


async def create_staging(target: Any, table: ChTable, staging: str) -> None:
    """Create the run's staging table of `table` at C2 unless it exists, as
    `staging_statement` builds one: with the codec settings a coded table needs."""
    database, name = (part.strip("`") for part in table.target.split(".", 1))
    row = await target.query_one(SOURCE_SQL, {"db": database, "t": name})
    if row is None:
        raise NotCopyable(f"{table.name}: the target lacks the table")
    ddl = str(row["create_query"])
    codec = NO_CODEC
    if "Quantized(" in ddl:
        codec = CodecSettings.from_rows(await target.query_all(CODEC_SETTINGS_SQL))
    statement, settings = staging_statement(
        str(row["database_engine"]), ddl, table.target, staging, lambda: codec
    )
    await target.execute(statement, settings=settings or None)


async def copy_ch_table(
    source: Any, target: Any, target_pg: Any, move: Move, table: ChTable, *, threads: int
) -> tuple[int, int]:
    """Copy every unit of `table` C1 lists, delete each unit C2 records that C1 no longer
    lists, and drop the run's staging table, after a failed unit too; returns the units
    copied and, of them, the ones left unrecorded for the next pass or the delta after the
    hold."""
    listed = await ch_units(source, table, move.org, threads=threads)
    unrecorded = 0
    try:
        if table.staged and listed:
            # Once a pass: a replicated cell's database logs every CREATE for each replica
            # to run, even of a table that exists.
            await create_staging(target, table, table.staging(move.owner))
        for p in listed:
            copied = await copy_ch_unit(source, target, target_pg, move, table, p, threads=threads)
            if copied is None:
                unrecorded += 1
        gone = await recorded(target_pg, move, table.name) - {("", p) for p in listed}
        for _, p in sorted(gone):
            await drop_ch_unit(target, target_pg, move, table.name, table.at_target, p)
    finally:
        if table.staged:
            await drop_staging(target, table.staging(move.owner))
    return len(listed), unrecorded


async def drop_ch_unit(
    target: Any, target_pg: Any, move: Move, name: str, table: ChTarget, p: str
) -> None:
    """Delete a unit C1 no longer lists, the org's rows of partition `p` of `name` at C2:
    marked unrecorded, deleted, then its record."""
    async with target_pg.transaction():
        await as_move(target_pg, move)
        await record(target_pg, move, name, "", p, authority_copy.FORGOTTEN)
    await clear_ch(target, table, move.org, p)
    async with target_pg.transaction():
        await as_move(target_pg, move)
        await target_pg.execute(_UNRECORD, move.org, move.move_id, name, "", p)


async def staging_tables(target: Any, databases: Sequence[str]) -> list[str]:
    """Every staging table at C2, of any run, by physical name."""
    rows = await target.query_all(
        "SELECT database, name FROM system.tables WHERE database IN {dbs:Array(String)} "
        "AND startsWith(name, {prefix:String})",
        {"dbs": list(databases), "prefix": STAGING_PREFIX},
    )
    return sorted(_physical(str(r["database"]), str(r["name"])) for r in rows)


async def drop_staging(target: Any, physical: str) -> None:
    # A failed unit may leave the org's rows here, past the server's drop size limit.
    await target.execute(
        f"DROP TABLE IF EXISTS {physical} SYNC SETTINGS max_table_size_to_drop = 0"
    )


async def clear_ch(
    target: Any,
    table: ChTarget,
    org: str,
    partition: str = "",
    *,
    before: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Delete the org's rows of `table` at a cell (C2, or C1 at removal), of `partition`
    alone when one is named, if a read finds one. `before()`, when given, runs between that
    read and the delete. The delete is done before it returns; a table with a projection
    takes a mutation, and one with a partition for each org loses the org's
    (`ChTarget.by_org`). Returns whether the read found a row."""
    where, params = "WHERE org = {org:String}", {"org": org}
    if partition:
        where, params = where + " AND _partition_id = {p:String}", {**params, "p": partition}
    found = await target.query_one(
        f"SELECT count() AS n FROM (SELECT 1 FROM {table.physical} {where} LIMIT 1) "
        f"SETTINGS {READ_SETTINGS}",
        {**params, "threads": 1},
    )
    if found is None or not int(found["n"]):
        return False
    if before is not None:
        await before()
    if table.by_org:
        # Before 26.12 ClickHouse takes the part's name out of Keeper only after its wait for
        # the replicas: the first drop does not wait, and the second waits for both.
        for sync in (0, 2):
            await target.execute(
                f"ALTER TABLE {table.physical} DROP PARTITION {{org:String}}",
                {"org": org},
                settings={"alter_sync": sync, "max_partition_size_to_drop": 0},
            )
    elif table.projected:
        await target.execute(
            f"ALTER TABLE {table.physical} DELETE {where}", params, settings={"mutations_sync": 2}
        )
    else:
        await target.execute(
            f"DELETE FROM {table.physical} {where}",
            params,
            settings={"lightweight_deletes_sync": 2},
        )
    return True
