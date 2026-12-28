"""The Postgres runner's pools: one per (org, source id, generation, host) and process,
built once however many calls ask at once and kept while its host still resolves to its
address; a newer generation, or an address the host no longer resolves to, retires the
older pool, which closes once the calls on it end, as does the least recently used past
the bound; a build that fails keeps nothing; and a check borrows a connection only of a
pool that logs in as it would, at an address the host still resolves to, and has one
idle."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Any

import pytest

from server.live.app import checklist
from server.live.app.engines import postgres
from server.live.app.registrations import Pinned
from server.live.domain.model import SourceRow
from tests.fixtures.live.postgres import pg_source_row, postgres_registration

ROW = pg_source_row(postgres_registration())
HERE = Pinned("pg.example.com", "203.0.113.9", "", ("203.0.113.9", "203.0.113.10"))
# A resolver that rotates its answer: the same addresses, another first.
ROTATED = Pinned("pg.example.com", "203.0.113.10", "", ("203.0.113.10", "203.0.113.9"))
# The host moved: it no longer resolves to the pool's address.
MOVED = Pinned("pg.example.com", "203.0.113.11", "", ("203.0.113.11",))


@dataclass(eq=False)
class FakePool:
    """A built pool: the arguments it was built with, its idle connections, and whether
    it was closed."""

    kw: dict[str, Any]
    idle: int = 0
    closed: bool = False

    async def close(self) -> None:
        self.closed = True

    def terminate(self) -> None:
        raise AssertionError("a pool that closes in time is not terminated")

    def get_idle_size(self) -> int:
        return self.idle


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[FakePool]:
    pools: list[FakePool] = []

    async def create_pool(**kw: Any) -> FakePool:
        await asyncio.sleep(0)  # a build takes a turn of the loop, as a connection does
        pools.append(FakePool(kw))
        return pools[-1]

    monkeypatch.setattr(postgres, "unseal", lambda purpose, sealed: "secret")
    monkeypatch.setattr(postgres.asyncpg, "create_pool", create_pool)
    return pools


async def _get(pools: postgres._Pools, row: SourceRow, pinned: Pinned) -> FakePool:
    """The pool a call at `pinned` runs on, given back as the call ends."""
    held = await pools.get(row, pinned)
    pools.release(held)
    return held.client.pool


async def _closed(pools: postgres._Pools) -> None:
    """Wait for the closes the pools spawned."""
    await asyncio.gather(*pools._closing)


async def test_one_pool_per_key_built_once_for_calls_at_once(built: list[FakePool]) -> None:
    pools = postgres._Pools()
    first, second = await asyncio.gather(pools.get(ROW, HERE), pools.get(ROW, HERE))
    assert first is second and first.users == 2 and len(built) == 1
    pools.release(first)
    pools.release(second)
    assert await _get(pools, ROW, HERE) is first.client.pool and len(built) == 1
    kw = built[0].kw
    assert (kw["host"], kw["password"], kw["max_size"], kw["min_size"]) == (
        "203.0.113.9",
        "secret",
        ROW.limits.max_in_flight,
        0,
    )
    assert (kw["max_inactive_connection_lifetime"], kw["statement_cache_size"]) == (60.0, 0)


async def test_a_rotated_answer_keeps_the_pool(built: list[FakePool]) -> None:
    pools = postgres._Pools()
    first = await _get(pools, ROW, HERE)
    assert await _get(pools, ROW, ROTATED) is first and len(built) == 1
    await _closed(pools)
    assert not first.closed


async def test_a_newer_generation_retires_the_older_pool(built: list[FakePool]) -> None:
    pools = postgres._Pools()
    older = await _get(pools, ROW, HERE)
    newer = await _get(pools, replace(ROW, generation=ROW.generation + 1), HERE)
    await _closed(pools)
    assert newer is not older and older.closed and not newer.closed
    assert list(pools._held) == [(ROW.org, ROW.source_id, ROW.generation + 1, ROW.host)]


async def test_a_call_in_flight_on_a_retired_pool_finishes(
    built: list[FakePool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host moved while a call ran: the next call builds a pool at the new address,
    and the old one closes only once the call on it ends."""
    pools = postgres._Pools()
    monkeypatch.setattr(postgres, "_POOLS", pools)
    async with postgres._pool(ROW, HERE) as old:
        moved = await _get(pools, ROW, MOVED)
        await _closed(pools)
        assert not old.closed and moved.kw["host"] == "203.0.113.11"
    await _closed(pools)
    assert old.closed and not moved.closed


async def test_a_build_for_an_older_generation_serves_its_callers_alone(
    built: list[FakePool],
) -> None:
    pools = postgres._Pools()
    newer = await _get(pools, replace(ROW, generation=ROW.generation + 1), HERE)
    held = await pools.get(ROW, HERE)
    assert held.client.pool is not newer and held.stale
    assert list(pools._held) == [(ROW.org, ROW.source_id, ROW.generation + 1, ROW.host)]
    pools.release(held)
    await _closed(pools)
    assert held.client.pool.closed and not newer.closed


async def test_past_the_bound_the_least_recently_used_pool_closes_after_its_call(
    built: list[FakePool],
) -> None:
    pools = postgres._Pools(max_pools=2)

    def source(n: int) -> SourceRow:
        return replace(ROW, source_id=f"src-{n}")

    a = await _get(pools, source(1), HERE)
    running = await pools.get(source(2), HERE)
    assert await _get(pools, source(1), HERE) is a  # used again: now the most recent
    c = await _get(pools, source(3), HERE)
    await _closed(pools)
    assert [k[1] for k in pools._held] == ["src-1", "src-3"]
    assert not running.client.pool.closed and not a.closed and not c.closed
    pools.release(running)
    await _closed(pools)
    assert running.client.pool.closed


async def test_a_build_that_fails_keeps_nothing(
    built: list[FakePool], monkeypatch: pytest.MonkeyPatch
) -> None:
    pools = postgres._Pools()

    async def refused(**_: Any) -> FakePool:
        raise OSError("connection refused")

    monkeypatch.setattr(postgres.asyncpg, "create_pool", refused)
    with pytest.raises(OSError):
        await pools.get(ROW, HERE)
    assert not pools._held and not pools._building._running


async def test_a_check_borrows_only_from_a_pool_of_its_login_with_an_idle_connection(
    built: list[FakePool],
) -> None:
    pools = postgres._Pools()
    pool = await _get(pools, ROW, HERE)
    target = checklist.candidate_of(ROW)
    # Every connection of the pool is in use.
    assert pools.lend(target, "secret", HERE) is None
    pool.idle = 1
    for other, password, pinned in (
        (target, "another", HERE),
        (replace(target, database="reports"), "secret", HERE),
        (replace(target, login="someone_else"), "secret", HERE),
        (replace(target, org="globex"), "secret", HERE),
        # The host no longer resolves to the pool's address.
        (target, "secret", MOVED),
    ):
        assert pools.lend(other, password, pinned) is None
    # A resolver that rotates its answer still admits the pool's address, as for a call.
    for pinned in (HERE, ROTATED):
        held = pools.lend(target, "secret", pinned)
        assert held is not None and held.client.pool is pool and held.users == 1
        pools.release(held)
