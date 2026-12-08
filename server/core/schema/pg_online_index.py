"""The one nontransactional Postgres migration form: a declared concurrent index."""

from __future__ import annotations

import logging
import re
from asyncio import sleep
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# Tries before the boot fails on a table lock held past `lock_timeout`.
LOCK_ATTEMPTS = 5

_ID = r"[a-z_][a-z0-9_]{0,62}"
# A column may name the C collation; the catalog check asks C of every text column.
_COLUMN = rf'{_ID}(?:\s+COLLATE\s+"C")?'
# A partial index's predicate, on one line, words separated by single spaces. It holds no
# `;`, `"` or `-`, so no second statement or comment can follow it.
_WORD = r"[A-Za-z0-9_()<>=':]+"
_PREDICATE = rf"{_WORD}(?: {_WORD})*"
_DECLARATION = re.compile(
    rf"-- loom:online-index (?P<schema>{_ID})\.(?P<name>{_ID}) ON "
    rf"(?P<table_schema>{_ID})\.(?P<table>{_ID}) \((?P<columns>{_ID}(?:, {_ID})*)\)"
    rf"(?: WHERE (?P<predicate>{_PREDICATE}))?\n"
)
_CREATE = re.compile(
    rf"CREATE\s+INDEX\s+CONCURRENTLY\s+(?P<name>{_ID})\s+ON\s+"
    rf"(?P<schema>{_ID})\.(?P<table>{_ID})\s+USING\s+btree\s*"
    rf"\((?P<columns>{_COLUMN}(?:\s*,\s*{_COLUMN})*)\)"
    rf"(?:\s+WHERE\s+(?P<predicate>{_PREDICATE}))?\s*;\s*"
)


async def retry_lock_waits[T](what: str, attempt: Callable[[], Awaitable[T]]) -> T:
    """Await `attempt`, trying again after a lock wait past `lock_timeout`, LOCK_ATTEMPTS
    tries in all."""
    import asyncpg

    for n in range(1, LOCK_ATTEMPTS):
        try:
            return await attempt()
        except asyncpg.exceptions.LockNotAvailableError:
            log.warning("%s waited too long for a lock; retrying", what)
            await sleep(n)
    return await attempt()


@dataclass(frozen=True)
class OnlineIndex:
    schema: str
    name: str
    table: str
    columns: tuple[str, ...]
    predicate: str | None
    sql: str

    @property
    def qualified(self) -> str:
        return f'"{self.schema}"."{self.name}"'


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
    )


_CATALOG = """
SELECT c.relkind::text AS relkind, tn.nspname AS table_schema, t.relname AS table_name,
       am.amname, i.indisvalid, i.indisready, i.indislive,
       NOT i.indisunique AND NOT i.indisexclusion
       AND i.indexprs IS NULL AND i.indnkeyatts = i.indnatts
       AND NOT i.indisreplident AND c.reloptions IS NULL AS plain,
       ARRAY(SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(attnum, n)
             JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
             ORDER BY k.n) AS columns,
       ARRAY(SELECT co.collname::text FROM unnest(i.indcollation) WITH ORDINALITY k(oid, n)
             LEFT JOIN pg_collation co
             ON co.oid = k.oid AND co.collnamespace = 'pg_catalog'::regnamespace
             ORDER BY k.n) AS collations,
       ARRAY(SELECT a.attcollation <> 0 FROM unnest(i.indkey) WITH ORDINALITY k(attnum, n)
             JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
             ORDER BY k.n) AS collatable,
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


async def _printed_predicate(conn: Any, index: OnlineIndex) -> str | None:
    """The declared predicate as this server prints it, from an index on an empty copy of
    the table, so the comparison holds across Postgres versions. The copy is dropped.

    The copy needs ACCESS SHARE on the table, which waits behind another replica's ALTER
    (ACCESS EXCLUSIVE); a wait past `lock_timeout` is retried as an ordinary file's is."""
    if index.predicate is None:
        return None

    async def _print() -> str:
        async with conn.transaction():
            await conn.execute(
                f'CREATE TEMP TABLE online_index_predicate (LIKE "{index.schema}"."{index.table}")'
            )
            await conn.execute(
                f"CREATE INDEX ON online_index_predicate ({', '.join(index.columns)}) "
                f"WHERE {index.predicate}"
            )
            printed: str = await conn.fetchval(
                "SELECT pg_get_expr(indpred, indrelid) FROM pg_index "
                "WHERE indrelid = 'pg_temp.online_index_predicate'::regclass"
            )
            await conn.execute("DROP TABLE online_index_predicate")
        return printed

    return await retry_lock_waits(f"online-index {index.qualified}", _print)


async def ready(conn: Any, index: OnlineIndex) -> bool | None:
    """Absent, matching incomplete, or matching ready; foreign objects always refuse."""
    row = await conn.fetchrow(_CATALOG, index.schema, index.name)
    if row is None:
        return None
    expected = {
        "relkind": "i",
        "table_schema": index.schema,
        "table_name": index.table,
        "amname": "btree",
        "plain": True,
        "columns": list(index.columns),
        "collations": ["C" if collatable else None for collatable in row["collatable"]],
        "options": [0] * len(index.columns),
        "default_opclasses": [True] * len(index.columns),
        "dependent": False,
    }
    differences = {key: row[key] for key, value in expected.items() if row[key] != value}
    # The printed predicate costs a DDL transaction: asked only when all else matches.
    if not differences and row["predicate"] != await _printed_predicate(conn, index):
        differences["predicate"] = row["predicate"]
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
    if state is False:
        await conn.execute(f"DROP INDEX CONCURRENTLY {index.qualified}")
    await conn.execute(index.sql)
    if await ready(conn, index) is not True:
        raise ValueError(f"online-index {index.qualified} did not become valid and ready")
