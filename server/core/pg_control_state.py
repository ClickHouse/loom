"""`ControlStore` on Postgres: a row of `loom.control_state` per key (pg migration 051).

The Postgres authority's backend of `server/core/control_state.py`, imported only under
`pg.enabled()` (`control_state.control_state`), so a ClickHouse-authority server opens no
Postgres connection. A write is one statement whose WHERE tests the version and incarnation,
so it lands or it does not and says which: `UPDATE … WHERE key = $1 AND rev = $2 AND gen = $3
RETURNING` for a compare-and-set, `INSERT … ON CONFLICT DO NOTHING RETURNING` for a create,
`DELETE … WHERE key, rev and gen` for a delete at a revision. Each statement is its own short
transaction on the pool (`pg.fetchrow`), and no ClickHouse call waits inside one.
"""

from __future__ import annotations

import secrets
from typing import Any

from server.core import pg
from server.core.control_state import Versioned

READ = "SELECT key, rev, by, gen, body FROM loom.control_state"
INSERT = (
    "INSERT INTO loom.control_state (key, rev, by, gen, body) VALUES ($1, 1, $2, $3, $4) "
    "ON CONFLICT (key) DO NOTHING RETURNING rev"
)
UPDATE = (
    "UPDATE loom.control_state SET rev = rev + 1, by = $4, body = $5 "
    "WHERE key = $1 AND rev = $2 AND gen = $3 RETURNING rev"
)
DELETE = "DELETE FROM loom.control_state WHERE key = $1 AND rev = $2 AND gen = $3"


def _versioned(r: Any) -> Versioned:
    return Versioned(str(r["key"]), int(r["rev"]), str(r["gen"]), str(r["by"]), dict(r["body"]))


class PgControlState:
    """The Postgres backend of the control-state contract."""

    async def read(self, key: str) -> Versioned | None:
        row = await pg.fetchrow(f"{READ} WHERE key = $1", key)
        return None if row is None else _versioned(row)

    async def read_prefix(self, prefix: str, *, limit: int | None = None) -> list[Versioned]:
        sql = f"{READ} WHERE starts_with(key, $1) ORDER BY key"
        if limit is not None:
            sql += " LIMIT $2"
            rows = await pg.fetch(sql, prefix, int(limit))
        else:
            rows = await pg.fetch(sql, prefix)
        return [_versioned(r) for r in rows]

    async def create(self, key: str, body: dict[str, Any]) -> bool:
        return (
            await pg.fetchrow(INSERT, key, secrets.token_hex(8), secrets.token_hex(8), body)
            is not None
        )

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        return await pg.fetchrow(UPDATE, key, rev, gen, secrets.token_hex(8), body) is not None

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        await pg.execute(DELETE, key, rev, gen)
        return await self.read(key) is None
