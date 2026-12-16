"""The Postgres migrations' SQL in apply order, less the CREATE TABLE of each table a later
file drops: the tables a migrated database holds, for the census tests."""

from __future__ import annotations

import re

from server.core.paths import PG_MIGRATIONS_DIR

_DROPPED = re.compile(r"^DROP TABLE IF EXISTS loom\.(\w+);", re.M)


def migrated_sql() -> str:
    sql = "\n".join(p.read_text() for p in sorted(PG_MIGRATIONS_DIR.glob("*.sql")))
    for table in _DROPPED.findall(sql):
        create = rf"CREATE (?:UNLOGGED )?TABLE IF NOT EXISTS loom\.{table} \(.*?\n\)[^;\n]*;"
        sql = re.sub(create, "", sql, flags=re.S)
    return sql
