"""Lease rows against Postgres, on a database of the test's own (LOOM_PG_DSN): of takers
racing for a free name one wins; a taker after the expiry gets the name with a larger
token while the first holder's renewal and release find nothing of theirs; two processes
contending for one name hold it one after the other; the sweep deletes a dead holder's
row; and the restore step empties the table and moves the token sequence above every
token drawn before the restore (server/core/leases.py, `RowLease`)."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from server.core import leases, pg
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


async def _row(name: str) -> Any:
    return await pg.fetchrow(
        "SELECT holder, token, acquired_at, renewed_at, ttl_s FROM loom.leases WHERE name = $1",
        name,
    )


async def test_of_takers_racing_for_a_free_name_one_wins(dsn: str) -> None:
    taken = await asyncio.gather(
        *(leases.take("race", ttl_s=30, row=True, holder=f"taker-{i}") for i in range(8))
    )
    won = [lease for lease in taken if lease is not None]
    assert len(won) == 1 and isinstance(won[0], leases.RowLease)
    row = await _row("race")
    assert (row["holder"], row["token"], row["ttl_s"]) == (won[0].holder, won[0].token, 30.0)
    assert row["acquired_at"] == row["renewed_at"]
    await won[0].release()
    assert await _row("race") is None


async def test_a_taker_after_the_expiry_gets_a_larger_token_and_the_first_loses(
    dsn: str,
) -> None:
    first = await leases.take("job", ttl_s=1, row=True, holder="first")
    assert first is not None and first.token is not None
    assert await leases.take("job", ttl_s=1, row=True, holder="second") is None
    assert await first.renew()
    await asyncio.sleep(1.2)  # past the expiry on the Postgres clock
    second = await leases.take("job", ttl_s=30, row=True, holder="first")
    assert second is not None and second.token is not None and second.token > first.token
    assert not await first.renew()  # the same holder name, another token
    await first.release()
    row = await _row("job")
    assert (row["holder"], row["token"], row["ttl_s"]) == ("first", second.token, 30.0)
    await second.release()
    assert await _row("job") is None


_CONTENDER = """
import asyncio, time
from server.core import leases, pg

async def main():
    async with leases.cluster_lease(
        "contended", ttl_s=10, wait_s=30, poll_s=0.05, row=True
    ) as lease:
        start = time.time()
        await asyncio.sleep(0.5)
        print(lease.token, start, time.time(), flush=True)
    await pg.close_pool()

asyncio.run(main())
"""


async def test_two_processes_contending_for_one_name_hold_it_one_after_the_other(
    dsn: str,
) -> None:
    env = {
        **os.environ,
        "LOOM_PG_DSN": dsn,
        "LOOM_STORAGE_AUTHORITY": "postgres",
        "PYTHONPATH": str(ROOT),
    }
    procs = [
        await asyncio.create_subprocess_exec(
            sys.executable, "-c", _CONTENDER, env=env, cwd=ROOT, stdout=asyncio.subprocess.PIPE
        )
        for _ in range(2)
    ]
    outs = await asyncio.wait_for(asyncio.gather(*(p.communicate() for p in procs)), 60)
    assert [p.returncode for p in procs] == [0, 0]
    held = sorted(
        (float(start), float(end), int(token))
        for token, start, end in (out.decode().split() for out, _ in outs)
    )
    (_, first_end, first_token), (second_start, _, second_token) = held
    assert first_end <= second_start and second_token > first_token
    assert await _row("contended") is None


class _NoKeeper:
    """The ClickHouse side of the sweep, which this test does not cover."""

    async def execute(self, sql: str, **_: Any) -> None:
        return None


async def test_the_sweep_deletes_a_dead_holders_row_only(dsn: str) -> None:
    live = await leases.take("live", ttl_s=30, row=True)
    assert live is not None
    await pg.execute(
        "INSERT INTO loom.leases (name, holder, token, acquired_at, renewed_at, ttl_s) "
        "VALUES ('dead', 'gone', nextval('loom.lease_tokens'), now() - interval '2 hours', "
        "now() - interval '2 hours', 60), ('recent', 'gone', nextval('loom.lease_tokens'), "
        "now() - interval '10 minutes', now() - interval '10 minutes', 60)"
    )
    assert await leases.sweep_dead_keys(_NoKeeper()) == len(leases.DEAD_KEYS) + 1
    names = await pg.fetch("SELECT name FROM loom.leases ORDER BY name")
    assert [r["name"] for r in names] == ["live", "recent"]


async def test_the_restore_step_empties_the_table_and_tokens_continue_above(dsn: str) -> None:
    held = await leases.take("held", ttl_s=30, row=True)
    assert held is not None and held.token is not None
    # A restore to an earlier point: the sequence has gone back below the token drawn.
    await pg.fetchrow("SELECT setval('loom.lease_tokens', 1)")
    before = int(time.time() * 1_000_000)
    await leases.forget_rows_after_restore()
    assert await pg.fetch("SELECT name FROM loom.leases") == []
    after = await leases.take("held", ttl_s=30, row=True)
    assert after is not None and after.token is not None
    assert after.token > held.token and after.token > before
