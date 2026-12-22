"""The Postgres runner's pools: one per (org, source id, generation, pinned address) and
process, built once however many calls ask at once; a newer generation or another
address of the same source closes the older pool, the least recently used goes past the
bound, and a build that fails keeps nothing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Any

import pytest

from server.live.app.engines import postgres
from server.live.app.registrations import Pinned
from server.live.domain.model import SourceRow
from tests.fixtures.live.postgres import pg_source_row, postgres_registration

ROW = pg_source_row(postgres_registration())
HERE = Pinned("pg.example.com", "203.0.113.9", "")


@dataclass(eq=False)
class FakePool:
    """A built pool: the arguments it was built with, and whether it was closed."""

    kw: dict[str, Any]
    closed: bool = False

    async def close(self) -> None:
        self.closed = True

    def terminate(self) -> None:
        raise AssertionError("a pool that closes in time is not terminated")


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


async def _closed(pools: postgres._Pools) -> None:
    """Wait for the closes the pools spawned."""
    await asyncio.gather(*pools._closing)


async def test_one_pool_per_key_built_once_for_calls_at_once(built: list[FakePool]) -> None:
    pools = postgres._Pools()
    first, second = await asyncio.gather(pools.get(ROW, HERE), pools.get(ROW, HERE))
    assert first is second and len(built) == 1
    assert await pools.get(ROW, HERE) is first and len(built) == 1
    kw = built[0].kw
    assert (kw["host"], kw["password"], kw["max_size"], kw["min_size"]) == (
        "203.0.113.9",
        "secret",
        ROW.limits.max_in_flight,
        0,
    )
    assert (kw["max_inactive_connection_lifetime"], kw["statement_cache_size"]) == (60.0, 0)


async def test_a_newer_generation_retires_the_older_pool(built: list[FakePool]) -> None:
    pools = postgres._Pools()
    older = await pools.get(ROW, HERE)
    newer = await pools.get(replace(ROW, generation=ROW.generation + 1), HERE)
    await _closed(pools)
    assert newer is not older and older.closed and not newer.closed
    assert list(pools._held) == [(ROW.org, ROW.source_id, ROW.generation + 1, HERE.address)]


async def test_another_address_of_the_same_generation_retires_the_old_pool(
    built: list[FakePool],
) -> None:
    pools = postgres._Pools()
    old = await pools.get(ROW, HERE)
    moved = await pools.get(ROW, Pinned("pg.example.com", "203.0.113.10", ""))
    await _closed(pools)
    assert old.closed and not moved.closed and moved.kw["host"] == "203.0.113.10"


async def test_past_the_bound_the_least_recently_used_pool_is_closed(
    built: list[FakePool],
) -> None:
    pools = postgres._Pools(max_pools=2)

    def source(n: int) -> SourceRow:
        return replace(ROW, source_id=f"src-{n}")

    a = await pools.get(source(1), HERE)
    b = await pools.get(source(2), HERE)
    assert await pools.get(source(1), HERE) is a  # used again: now the most recent
    c = await pools.get(source(3), HERE)
    await _closed(pools)
    assert b.closed and not a.closed and not c.closed
    assert [k[1] for k in pools._held] == ["src-1", "src-3"]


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
