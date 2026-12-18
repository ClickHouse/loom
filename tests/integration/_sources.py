"""A document source registry row seeded where the server keeps it (an add needs a
reachable store to probe), and the retirement state read back. ClickHouse fills the columns
a seed leaves out; under the Postgres authority the registry is a Postgres head
(`server/knowledge/store/pg_sources.py`), so the row ClickHouse stored is copied there."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from server.core import pg
from server.knowledge.store import pg_sources
from server.settings import settings

NAME = "design-decks"
CONFIG = {"folder_ids": ["1AbCdEfGhIjKlMnOp"], "include": ["slides"]}

_STORED = (
    "SELECT "
    + ", ".join(
        "toString(source_id) AS source_id" if c == "source_id" else c for c in pg_sources.COLUMNS
    )
    + " FROM loom.knowledge_sources FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}"
)


def seed_source(
    ch: Any, org: str, ns: str, name: str = NAME, credential: str = "not-a-sealed-value"
) -> None:
    put_source(
        ch,
        {
            "org": org,
            "namespace": ns,
            "name": name,
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "credential_enc": credential,
            "created_by": "alice",
            "active": True,
        },
    )


def put_source(ch: Any, row: dict[str, Any]) -> None:
    """Register `row` ({column: value}) over its name's row, as a later version would."""
    ch.insert("loom.knowledge_sources", [list(row.values())], column_names=list(row))
    if not pg.enabled():
        return
    key = {"org": row["org"], "ns": row["namespace"], "name": row["name"]}
    stored = list(ch.query(_STORED, parameters=key).named_results())

    async def copy(conn: Any) -> None:
        async with conn.transaction():
            await conn.execute(
                f"DELETE FROM {pg_sources.TABLE} WHERE org = $1 AND namespace = $2 AND name = $3",
                *key.values(),
            )
            await pg_sources.copy(conn, stored)

    _in_postgres(copy)


def retirement(ch: Any, org: str, ns: str) -> list[tuple[bool, str]]:
    """Each source row of the namespace as (active, credential_enc)."""
    if pg.enabled():
        rows = _in_postgres(
            lambda conn: conn.fetch(
                f"SELECT active, credential_enc FROM {pg_sources.TABLE}"
                " WHERE org = $1 AND namespace = $2",
                org,
                ns,
            )
        )
    else:
        rows = ch.query(
            "SELECT active, credential_enc FROM loom.knowledge_sources FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": ns},
        ).result_rows
    return [(bool(r[0]), str(r[1])) for r in rows]


def _in_postgres[T](work: Callable[[Any], Awaitable[T]]) -> T:
    """`work(conn)` on a connection and a loop of its own: a seed runs from a sync or an
    async test alike, and leaves the pool of the test's own loop alone."""

    async def run() -> T:
        import asyncpg

        conn = await asyncpg.connect(settings.pg_dsn)
        try:
            return await work(conn)
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, run()).result()
