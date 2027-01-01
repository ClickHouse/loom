"""`CountConn` plays the dedicated Postgres connection the erasure census and the failover
guard count on (`steps_pg.pg_residue`, `steps_pg.pg_written_after`): it answers a count
with 1, a row of counts with 1 under every name and a read of rows with none, and keeps
each count and statement in order between the marks of its transactions. `counting` puts
it where `pg.dedicated` yields it, under the Postgres authority, and `on_a_bitmap_read` is
what a count of a user's rows by a name they hold sends."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import memory_names, steps_pg
from tests.unit._pg_counts import CountConn, counting, on_a_bitmap_read


def test_a_count_answers_one_and_is_kept_in_order_with_its_transaction() -> None:
    """Fails when a count answers other than 1, when a row of counts holds a name without
    1, when a read of rows answers a row or is kept as a count, or when a count, a
    statement or the begin or end of a transaction is left out or kept out of order."""
    conn = CountConn()

    async def run() -> list[Any]:
        async with conn.transaction():
            await conn.execute("SET LOCAL enable_seqscan = off")
            first = await conn.fetchval("COUNT A", "o", ["o/ann"])
        row = await conn.fetchrow("COUNT B", "o")
        return [first, row["n_verified_by"], row["n_locked_by"], await conn.fetch("READ", "o")]

    assert asyncio.run(run()) == [1, 1, 1, []]
    assert conn.asked == [
        ("BEGIN", ()),
        ("SET LOCAL enable_seqscan = off", ()),
        ("COUNT A", ("o", ["o/ann"])),
        ("COMMIT", ()),
        ("COUNT B", ("o",)),
    ]


def test_counting_puts_one_connection_where_each_dedicated_connection_is_yielded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `counting` leaves the Postgres authority off, when a `pg.dedicated` yields
    another connection than the one `counting` returned, or when a report is held or a
    memory of another's is named."""
    conn = counting(monkeypatch)

    async def run() -> None:
        async with pg.dedicated(session_class="long") as first, pg.dedicated() as second:
            assert first is conn and second is conn
        assert await steps_pg._held_reports(conn, "o", [("a", "r1")]) == set()
        assert await memory_names.named_memories("o", ["ann"]) == memory_names.Named()

    assert pg.enabled()
    asyncio.run(run())
    assert conn.asked == []


def test_on_a_bitmap_read_is_what_a_count_by_a_name_sends() -> None:
    """Fails when `on_a_bitmap_read` is not what the step's count of a user's rows by a name
    they hold sends (`steps_pg._count_named`): the count alone in a transaction, after the
    settings that force a bitmap read of an index."""
    conn = CountConn()
    count = "SELECT count(*) FROM loom.corrections WHERE org = $1 AND person_keys && $2::text[]"
    assert asyncio.run(steps_pg._count_named(conn, count, "o", ["o/ann"])) == 1
    assert conn.asked == on_a_bitmap_read(count, "o", ["o/ann"])
