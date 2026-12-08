"""A search's barrier read of the memory deliveries, on a Postgres database of the test's
own: it answers from the deliveries still owed and not parked, through their index, and a
boot refuses an index of that name with another predicate."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.memory.store import pg_memory
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

# The database is the test's own, so fixed org names cannot meet another test's rows.
ORG, OTHER = "acme", "other"
# Per org and namespace: (settled, parked, owed targets): the settled and parked rows are
# what the barrier must not read. The other org owes other namespaces, at other
# generations, so a read that lost an org filter would answer differently.
_DELIVERIES = {
    ORG: {
        "a": (400, 40, [pg_memory.MEMORY_ROW, pg_memory.SEARCH_DOC]),
        "b": (400, 40, [pg_memory.AUDIT_ROW]),
        "c": (400, 40, [pg_memory.SEARCH_DOC]),
    },
    OTHER: {
        "a": (300, 20, [pg_memory.AUDIT_ROW]),
        "b": (300, 20, [pg_memory.SEARCH_DOC]),
        "c": (300, 20, [pg_memory.AUDIT_ROW]),
    },
}


async def _seed(conn: Any) -> dict[tuple[str, str], int]:
    generations = {}
    for org, namespaces in _DELIVERIES.items():
        for namespace, (settled, parked, owed) in namespaces.items():
            total = settled + parked + len(owed)
            await conn.execute(
                "INSERT INTO loom.memory_revisions (org, namespace, seq, user_id, memory_id, "
                "version, content_sha256, actor, source_class, audit) "
                "SELECT $1, $2, s, '-', gen_random_uuid(), 1, 'x', 'a', 'derived', '{}'::jsonb "
                "FROM generate_series(1, $3::bigint) s",
                org,
                namespace,
                total,
            )
            # Settled: taken over, waiting for the sweep. Parked: an endless lease.
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_token, "
                "lease_until, fenced_until) "
                "SELECT $1, $2, s, 0, 2, now(), NULL FROM generate_series(1, $3::bigint) s "
                "UNION ALL SELECT $1, $2, s, 3, 1, 'infinity', now() "
                "FROM generate_series($3::bigint + 1, $3::bigint + $4) s",
                org,
                namespace,
                settled,
                parked,
            )
            for i, targets in enumerate(owed, start=settled + parked + 1):
                await conn.execute(
                    "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                    "lease_until) VALUES ($1, $2, $3, $4, now() + interval '30 seconds')",
                    org,
                    namespace,
                    i,
                    targets,
                )
            await conn.execute(
                "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, $3)",
                org,
                namespace,
                total,
            )
            generations[org, namespace] = total
    await conn.execute("ANALYZE loom.memory_deliveries")
    await conn.execute("ANALYZE loom.scope_generations")
    return generations


async def test_the_barrier_reads_the_owed_deliveries_through_their_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            generation = await _seed(conn)
            sent: list[str] = []

            async def fetch(sql: str, *args: Any) -> list[Any]:
                sent.append(sql)
                rows = await conn.fetch(sql, *args)
                # One row per scope: another org's generation would add a second.
                assert len({r["scope"] for r in rows}) == len(rows), rows
                return rows

            monkeypatch.setattr(pg, "fetch", fetch)
            assert await pg_memory.unsearchable_through(ORG, None) == {
                "a": generation[ORG, "a"],
                "c": generation[ORG, "c"],
            }
            assert await pg_memory.unsearchable_through(ORG, ["a", "b"]) == {
                "a": generation[ORG, "a"]
            }
            assert await pg_memory.unsearchable_through(ORG, None, pg_memory.MEMORY_ROW) == {
                "a": generation[ORG, "a"]
            }
            assert await pg_memory.unsearchable_through(OTHER, None) == {
                "b": generation[OTHER, "b"]
            }
            # The generic plan, which a prepared statement may settle on whatever its values:
            # EXPLAIN takes no parameters, so a function runs it on the statement's text.
            await conn.execute(
                "CREATE FUNCTION pg_temp.generic_plan(q text) RETURNS SETOF text "
                "LANGUAGE plpgsql AS $f$ BEGIN "
                "RETURN QUERY EXECUTE 'EXPLAIN (GENERIC_PLAN) ' || q; END $f$"
            )
            for sql in sent:
                plan = await conn.fetch("SELECT * FROM pg_temp.generic_plan($1)", sql)
                text = "\n".join(r[0] for r in plan)
                assert "memory_deliveries_owed" in text, text
        finally:
            await conn.close()


async def test_an_index_of_that_name_with_another_predicate_refuses_the_boot() -> None:
    import asyncpg

    from server.core.schema import pg_migrate

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DROP INDEX loom.memory_deliveries_owed")
            await conn.execute(
                "CREATE INDEX memory_deliveries_owed ON loom.memory_deliveries "
                '(org COLLATE "C", namespace COLLATE "C") WHERE NOT settled'
            )

            @contextlib.asynccontextmanager
            async def connect() -> AsyncIterator[Any]:
                yield conn

            with pytest.raises(ValueError, match="different definition"):
                await pg_migrate.migrate(connect=connect)
        finally:
            await conn.close()
