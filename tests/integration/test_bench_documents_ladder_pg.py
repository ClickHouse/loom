"""The documents scale ladder's Postgres heads (`bench/documents_scale_ladder.py`): the
heads its `INSERT … SELECT FROM generate_series` writes are, field by field, the rows
`head()` builds through the server's own `encode_row` and `slim_head`, in a database of the
test's own that holds every Postgres migration."""

from __future__ import annotations

import json

import pytest

from bench import documents_scale_ladder as ladder
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

NS = "docs-1000"
ROWS = 50


async def test_the_generated_heads_are_the_reference_heads() -> None:
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(ladder.pg_heads_sql(), ladder.ORG, NS, 0, ROWS - 1)
            rows = await conn.fetch(
                "SELECT source_uri, version, revision, deleted, user_id, chunks_revision, "
                "row FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2",
                ladder.ORG,
                NS,
            )
        finally:
            await conn.close()
    got = {r["source_uri"]: r for r in rows}
    assert len(got) == ROWS
    for d in range(ROWS):
        want = json.loads(json.dumps(ladder.head(d, NS)))
        row = got[want["source_uri"]]
        assert json.loads(row["row"]) == want
        assert (row["version"], row["revision"], row["deleted"]) == (ladder.VERSION, 1, False)
        assert (row["user_id"], row["chunks_revision"]) == ("-", None)
