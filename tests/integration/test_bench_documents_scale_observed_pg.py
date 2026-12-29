"""The observed arm's distinct access-set count under the Postgres authority
(`bench/documents_scale_observed.py`), read on real heads in a database of the test's own."""

from __future__ import annotations

import json
import os

import pytest

from bench import documents_scale_observed as dso
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

HEAD = (
    "INSERT INTO loom.knowledge_heads "
    "(org, namespace, source_uri, version, revision, deleted, user_id, row) "
    "VALUES ($1, $2, $3, 1, 1, $4, '-', $5::jsonb)"
)


async def test_the_count_reads_the_live_heads_and_leaves_an_empty_list_out() -> None:
    import asyncpg

    from server.core import pg

    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    if not pg.enabled():
        pytest.skip("the pytest process is not of the Postgres authority")
    org, mirror = unique_org("observed-sets"), "obs-mirror"
    heads = [
        ("doc-0", "", False),  # the default: no list, and no JSON to cast
        ("doc-1", json.dumps({"presenters": "set-a"}), False),
        ("doc-2", json.dumps({"presenters": "set-a"}), False),
        ("doc-3", json.dumps({"presenters": "set-b"}), False),
        ("doc-4", json.dumps({"presenters": "set-c"}), True),  # deleted: not live
    ]
    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            for uri, access, deleted in heads:
                row = json.dumps({"source_uri": uri, "access_json": access})
                await conn.execute(HEAD, org, mirror, uri, deleted, row)
            assert await dso.pg_access_set_count(conn, org, mirror) == 2
        finally:
            await conn.close()
