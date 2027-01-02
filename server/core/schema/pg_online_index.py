"""The nontransactional Postgres migration forms: a declared concurrent index, and the
concurrent drop of one an earlier file declared. A partitioned table takes neither
concurrently: its index is built on each partition concurrently and then created on the
table, which adopts them (`build`), and dropped in a short transaction (`drop`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from server.core import pg

_ID = r"[a-z_][a-z0-9_]{0,62}"
# A key is a column or one text field of a jsonb column, such as `(row->>'updated_at')`.
_KEY = rf"(?:{_ID}|\({_ID}->>'{_ID}'\))"
# A key may name the C collation; the catalog check asks C of every text key.
_COLLATED_KEY = rf'{_KEY}(?:\s+COLLATE\s+"C")?'
# A partial index's predicate, on one line, words separated by single spaces. It holds no
# `;` or `"`, and a `-` only in `->>`, so no second statement or comment can follow it.
_WORD = r"(?:[A-Za-z0-9_()<>=':]|->>)+"
_PREDICATE = rf"{_WORD}(?: {_WORD})*"
_DECLARATION = re.compile(
    rf"-- loom:online-index (?P<schema>{_ID})\.(?P<name>{_ID}) ON "
    rf"(?P<table_schema>{_ID})\.(?P<table>{_ID}) \((?P<columns>{_KEY}(?:, {_KEY})*)\)"
    rf"(?: WHERE (?P<predicate>{_PREDICATE}))?\n"
)
_CREATE = re.compile(
    rf"CREATE\s+INDEX\s+CONCURRENTLY\s+(?P<name>{_ID})\s+ON\s+"
    rf"(?P<schema>{_ID})\.(?P<table>{_ID})\s+USING\s+btree\s*"
    rf"\((?P<columns>{_COLLATED_KEY}(?:\s*,\s*{_COLLATED_KEY})*)\)"
    rf"(?:\s+WHERE\s+(?P<predicate>{_PREDICATE}))?\s*;\s*"
)


@dataclass(frozen=True)
class OnlineIndex:
    schema: str
    name: str
    table: str
    columns: tuple[str, ...]
    predicate: str | None
    sql: str
    # The statement's keys as written, with their collations.
    keys: str

    @property
    def qualified(self) -> str:
        return f'"{self.schema}"."{self.name}"'

    @property
    def on_table(self) -> str:
        return f'"{self.schema}"."{self.table}"'

    @property
    def needs_print_check(self) -> bool:
        """Whether a key or the predicate is checked as the server prints it."""
        return self.predicate is not None or any(map(_is_field_key, self.columns))


def _is_field_key(key: str) -> bool:
    """Whether a declared key is a jsonb field, `(column->>'field')`, not a column."""
    return key.startswith("(")


def parse(sql: str) -> OnlineIndex | None:
    """Refuse malformed directives before a connection or ledger write is made."""
    if "loom:online-index" not in sql:
        return None
    declaration = _DECLARATION.match(sql)
    create = _CREATE.fullmatch(sql[declaration.end() :]) if declaration else None
    if declaration is None or create is None:
        raise ValueError("invalid online-index migration declaration or SQL")
    columns = tuple(declaration["columns"].split(", "))
    actual = tuple(part.split()[0] for part in create["columns"].split(","))
    if (
        declaration["schema"] != declaration["table_schema"]
        or any(declaration[key] != create[key] for key in ("schema", "name", "table", "predicate"))
        or columns != actual
        or len(set(columns)) != len(columns)
    ):
        raise ValueError("online-index SQL does not match its declaration")
    return OnlineIndex(
        declaration["schema"],
        declaration["name"],
        declaration["table"],
        columns,
        declaration["predicate"],
        sql[declaration.end() :],
        " ".join(create["columns"].split()),
    )


_DROP = re.compile(
    rf"-- loom:drop-online-index (?P<schema>{_ID})\.(?P<name>{_ID})\n"
    rf"DROP INDEX CONCURRENTLY IF EXISTS (?P=schema)\.(?P=name);\s*"
)


@dataclass(frozen=True)
class DroppedIndex:
    """An online index an earlier file declared, which this file drops concurrently: the
    runner builds it no more and checks it on no boot."""

    schema: str
    name: str

    @property
    def qualified(self) -> str:
        return f'"{self.schema}"."{self.name}"'


def parse_drop(sql: str) -> DroppedIndex | None:
    """Refuse a malformed drop directive before a connection or ledger write is made."""
    if "loom:drop-online-index" not in sql:
        return None
    drop = _DROP.fullmatch(sql)
    if drop is None:
        raise ValueError("invalid drop-online-index migration declaration or SQL")
    return DroppedIndex(drop["schema"], drop["name"])


def declared(sql: str) -> OnlineIndex | DroppedIndex | None:
    """A file's online form: an index it builds, one it drops, or None for an ordinary
    file."""
    return parse_drop(sql) or parse(sql)


_CATALOG = """
SELECT c.relkind::text AS relkind, tn.nspname AS table_schema, t.relname AS table_name,
       t.relkind::text AS table_relkind,
       am.amname, i.indisvalid, i.indisready, i.indislive,
       NOT i.indisunique AND NOT i.indisexclusion AND i.indnkeyatts = i.indnatts
       AND NOT i.indisreplident AND c.reloptions IS NULL AS plain,
       ARRAY(SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(attnum, n)
             LEFT JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
             ORDER BY k.n) AS columns,
       ARRAY(SELECT pg_get_indexdef(i.indexrelid, n, false)
             FROM generate_series(1, i.indnatts::int) n) AS printed_columns,
       ARRAY(SELECT co.collname::text FROM unnest(i.indcollation) WITH ORDINALITY k(oid, n)
             LEFT JOIN pg_collation co
             ON co.oid = k.oid AND co.collnamespace = 'pg_catalog'::regnamespace
             ORDER BY k.n) AS collations,
       ARRAY(SELECT v <> 0 FROM unnest(i.indcollation) v) AS collatable,
       ARRAY(SELECT v FROM unnest(i.indoption) v) AS options,
       pg_get_expr(i.indpred, i.indrelid) AS predicate,
       ARRAY(SELECT op.opcdefault FROM unnest(i.indclass) WITH ORDINALITY k(oid, n)
             JOIN pg_opclass op ON op.oid = k.oid ORDER BY k.n) AS default_opclasses,
       EXISTS(SELECT 1 FROM pg_constraint WHERE conindid = c.oid)
       OR EXISTS(SELECT 1 FROM pg_depend WHERE classid = 'pg_class'::regclass
                 AND objid = c.oid AND deptype IN ('e', 'x'))
       OR EXISTS(SELECT 1 FROM pg_inherits WHERE inhrelid = c.oid) AS dependent
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_index i ON i.indexrelid = c.oid
LEFT JOIN pg_class t ON t.oid = i.indrelid
LEFT JOIN pg_namespace tn ON tn.oid = t.relnamespace
LEFT JOIN pg_am am ON am.oid = c.relam
WHERE n.nspname = $1 AND c.relname = $2
"""


async def _server_print(conn: Any, index: OnlineIndex) -> tuple[list[str], str | None]:
    """The declared keys and predicate as this server prints them, from an index on an empty
    copy of the table in a transaction rolled back, so the comparison holds across Postgres
    versions.

    The copy needs ACCESS SHARE on the table, which waits behind another replica's ALTER
    (ACCESS EXCLUSIVE); a wait past `lock_timeout` is retried as an ordinary file's is."""
    import asyncpg

    where = f" WHERE {index.predicate}" if index.predicate else ""

    async def _print() -> tuple[list[str], str | None]:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute(
                f'CREATE TEMP TABLE online_index_print (LIKE "{index.schema}"."{index.table}")'
            )
            await conn.execute(
                f"CREATE INDEX ON online_index_print ({', '.join(index.columns)}){where}"
            )
            row = await conn.fetchrow(
                "SELECT ARRAY(SELECT pg_get_indexdef(indexrelid, n, false) "
                "FROM generate_series(1, indnatts::int) n) AS printed_columns, "
                "pg_get_expr(indpred, indrelid) AS predicate FROM pg_index "
                "WHERE indrelid = 'pg_temp.online_index_print'::regclass"
            )
            return list(row["printed_columns"]), row["predicate"]
        finally:
            await tx.rollback()

    try:
        return await pg.retry_lock_waits(
            f"online-index {index.qualified} key and predicate check", _print
        )
    except asyncpg.exceptions.InsufficientPrivilegeError as e:
        raise ValueError(
            f"online-index {index.qualified}: this role may not create the temporary table "
            "its key and predicate check needs: GRANT TEMP ON DATABASE <database> TO <role>"
        ) from e


async def ready(conn: Any, index: OnlineIndex) -> bool | None:
    """Absent, matching incomplete, or matching ready; foreign objects always refuse."""
    row = await conn.fetchrow(_CATALOG, index.schema, index.name)
    if row is None:
        return None
    expected: dict[str, Any] = {
        # The index of a partitioned table is a partitioned index.
        "relkind": "I" if row["table_relkind"] == "p" else "i",
        "table_schema": index.schema,
        "table_name": index.table,
        "amname": "btree",
        "plain": True,
        # A field key has no column name: its print is compared below.
        "columns": [None if _is_field_key(c) else c for c in index.columns],
        "collations": ["C" if collatable else None for collatable in row["collatable"]],
        "options": [0] * len(index.columns),
        "default_opclasses": [True] * len(index.columns),
        "dependent": False,
    }
    if not index.needs_print_check:
        expected["predicate"] = None
    differences = {key: row[key] for key, value in expected.items() if row[key] != value}
    # The print costs a DDL transaction: asked only when all else matches.
    if not differences and index.needs_print_check:
        columns, predicate = await _server_print(conn, index)
        expected_print = {"printed_columns": columns, "predicate": predicate}
        differences = {key: row[key] for key, value in expected_print.items() if row[key] != value}
    if differences:
        raise ValueError(
            f"online-index {index.qualified} has a different definition or dependency: "
            f"{differences}"
        )
    return bool(row["indisvalid"] and row["indisready"] and row["indislive"])


async def build(conn: Any, index: OnlineIndex, *, recorded: bool) -> None:
    state = await ready(conn, index)
    if recorded and state is not True:
        raise ValueError(f"recorded online-index {index.qualified} is absent or invalid")
    if state is True:
        return

    if await conn.fetchval(_RELKIND, index.on_table) == "p":
        await _build_partitioned(conn, index, rebuild=state is False)
    else:
        # The build waits for the table's writers and every older snapshot, holding a lock
        # that no reader or writer conflicts with, so it waits without the session's
        # `lock_timeout`. A failed build fails the migration, whose owner closes the
        # session: only success restores the timeout.
        timeout = await conn.fetchval("SHOW lock_timeout")
        await conn.execute("SET lock_timeout = 0")
        if state is False:
            await conn.execute(f"DROP INDEX CONCURRENTLY {index.qualified}")
        await conn.execute(index.sql)
        await conn.execute("SELECT set_config('lock_timeout', $1, false)", timeout)
    if await ready(conn, index) is not True:
        raise ValueError(f"online-index {index.qualified} did not become valid and ready")


# A relation's kind, by its qualified name ($1): 'p' for a partitioned table, 'I' for a
# partitioned index; NULL when there is none.
_RELKIND = "SELECT relkind::text FROM pg_class WHERE oid = to_regclass($1)"

# The partitions of the table ($1) that hold no valid, ready index of the name a build
# gives one (`$2` and the partition's oid), each with whether an index of that name is
# there (an interrupted concurrent build's). A partition being detached is left out, as
# the table's index leaves it out.
_UNINDEXED = """
SELECT p.relname::text AS partition, p.oid::bigint AS oid, xi.indexrelid IS NOT NULL AS present
FROM pg_inherits h JOIN pg_class p ON p.oid = h.inhrelid
LEFT JOIN pg_class x ON x.relnamespace = p.relnamespace AND x.relname = $2 || p.oid::text
LEFT JOIN pg_index xi ON xi.indexrelid = x.oid AND xi.indrelid = p.oid
WHERE h.inhparent = to_regclass($1) AND NOT h.inhdetachpending AND p.relkind = 'r'
    AND NOT coalesce(xi.indisvalid AND xi.indisready AND xi.indislive, false)
ORDER BY p.relname
"""

# How many times the partitions without the index are listed and built before the table's
# index is created: a partition attached during a pass, ahead of its hour, and empty, is
# built by the next pass or, after the last, by that creation.
_PARTITION_PASSES = 3


def partition_prefix(index: OnlineIndex) -> str:
    """The name of a partition's index before the partition's oid, which keeps it within
    Postgres's 63 bytes. Two declared indexes on one table whose names begin alike up to
    here would name a partition's indexes alike, so `pg_migrate` refuses such a pair."""
    return f"{index.name[:40]}_"


async def _build_partitioned(conn: Any, index: OnlineIndex, *, rebuild: bool) -> None:
    """Build `index` on a partitioned table, which takes no concurrent build: each partition
    without it gets its own index, built concurrently without the session's
    `lock_timeout` as a plain table's is, and then the table's index is created in one
    short transaction, which adopts the partitions' indexes and builds one only on a
    partition attached since, ahead of its hour, and empty. A partition attached later gets
    it as it is attached. That transaction locks the table and its partitions against
    writes while it runs, waiting the session's `lock_timeout` at most for them, retried as
    an ordinary file's lock waits are.

    An incomplete one is dropped first: a partitioned index takes no concurrent drop, and
    dropping it drops its partitions' indexes under ACCESS EXCLUSIVE on the table and every
    partition, which queues their readers too, for the session's `lock_timeout` at most a
    try, five tries."""
    import asyncpg

    where = f" WHERE {index.predicate}" if index.predicate else ""
    if rebuild:
        await _locked(conn, f"online-index {index.qualified} drop", f"DROP INDEX {index.qualified}")
    prefix = partition_prefix(index)
    timeout = await conn.fetchval("SHOW lock_timeout")
    await conn.execute("SET lock_timeout = 0")
    for _ in range(_PARTITION_PASSES):
        partitions = await conn.fetch(_UNINDEXED, index.on_table, prefix)
        if not partitions:
            break
        for p in partitions:
            name = pg.quote(f"{prefix}{p['oid']}")
            if p["present"]:
                await conn.execute(
                    f"DROP INDEX CONCURRENTLY IF EXISTS {pg.quote(index.schema)}.{name}"
                )
            try:
                await conn.execute(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON "
                    f"{pg.quote(index.schema)}.{pg.quote(p['partition'])} "
                    f"USING btree ({index.keys}){where}"
                )
            except asyncpg.exceptions.UndefinedTableError:
                continue  # dropped meanwhile, so it needs none
    await conn.execute("SELECT set_config('lock_timeout', $1, false)", timeout)
    await _locked(
        conn,
        f"online-index {index.qualified}",
        f"CREATE INDEX IF NOT EXISTS {pg.quote(index.name)} ON {index.on_table} "
        f"USING btree ({index.keys}){where}",
    )


async def _locked(conn: Any, what: str, sql: str) -> None:
    """Run `sql`, a statement that locks the table, under the session's `lock_timeout`,
    trying again after a wait past it."""

    async def _run() -> None:
        await conn.execute(sql)

    await pg.retry_lock_waits(what, _run)


async def drop(conn: Any, index: DroppedIndex) -> None:
    """Drop the index concurrently, if it is there. As a build does, it waits for the
    table's transactions without the session's `lock_timeout`, which only success
    restores. A partitioned table's index takes no concurrent drop: it is dropped, with its
    partitions' indexes, in a short transaction under ACCESS EXCLUSIVE on the table and
    every partition, which queues their readers as well as their writers, for the session's
    `lock_timeout` at most a try, five tries."""
    if await conn.fetchval(_RELKIND, index.qualified) == "I":
        await _locked(
            conn, f"online-index {index.qualified} drop", f"DROP INDEX IF EXISTS {index.qualified}"
        )
        return
    timeout = await conn.fetchval("SHOW lock_timeout")
    await conn.execute("SET lock_timeout = 0")
    await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index.qualified}")
    await conn.execute("SELECT set_config('lock_timeout', $1, false)", timeout)
