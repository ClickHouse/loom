"""A request served a grant-cache entry in the second half of its TTL starts the entry's
next read without waiting for it (server/core/grant_cache.py, `_read_ahead`)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import grant_cache
from server.settings import settings

ORG = "acme"


class _Reads:
    """A grant read that counts its calls and answers each with the next rank, holding
    each answer until `go` is set."""

    def __init__(self) -> None:
        self.calls = 0
        self.go = asyncio.Event()
        self.go.set()

    async def __call__(self, org: str, subject: str) -> grant_cache.GrantMap:
        self.calls += 1
        rank = self.calls
        await self.go.wait()
        return grant_cache.GrantMap(ranks={"team": rank}, spellings=frozenset({subject}))


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    read = _Reads()
    monkeypatch.setattr(grant_cache, "_read", read)
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 10.0)
    return read


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The cache's monotonic clock, moved by the test."""
    now = [1000.0]
    monkeypatch.setattr(grant_cache, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


async def _rank() -> int | None:
    return (await grant_cache.grant_map(ORG, "alice")).rank("team")


async def _settled() -> None:
    """Let the reads started in the background finish."""
    await asyncio.gather(*list(grant_cache._running))


@pytest.mark.asyncio
async def test_an_entry_in_its_ttls_first_half_starts_no_read(
    reads: _Reads, clock: list[float]
) -> None:
    assert await _rank() == 1
    clock[0] += 4.9
    assert await _rank() == 1
    await _settled()
    assert reads.calls == 1


@pytest.mark.asyncio
async def test_an_entry_in_its_ttls_second_half_is_read_again_behind_the_request(
    reads: _Reads, clock: list[float]
) -> None:
    assert await _rank() == 1
    clock[0] += 5.0
    reads.go.clear()
    # Served the cached entry while its next read waits.
    assert await _rank() == 1
    await asyncio.sleep(0)
    assert reads.calls == 2
    # A request while that read is in flight starts no other.
    assert await _rank() == 1
    assert reads.calls == 2
    reads.go.set()
    await _settled()
    # The read replaced the entry, whose TTL starts again: past the old entry's TTL it is
    # served without a read.
    clock[0] += 6.0
    assert await _rank() == 2
    assert reads.calls == 2


@pytest.mark.asyncio
async def test_a_read_ahead_that_ran_across_a_grant_change_is_not_kept(
    reads: _Reads, clock: list[float]
) -> None:
    assert await _rank() == 1
    clock[0] += 5.0
    reads.go.clear()
    assert await _rank() == 1
    await asyncio.sleep(0)  # the read has begun
    grant_cache.invalidate(ORG, ["alice"])
    reads.go.set()
    await _settled()
    # The change dropped the entry, and the read begun before it kept nothing: the next
    # request reads again.
    assert await _rank() == 3
    assert reads.calls == 3


@pytest.mark.asyncio
async def test_no_entry_is_served_past_its_ttl(reads: _Reads, clock: list[float]) -> None:
    assert await _rank() == 1
    clock[0] += 10.0
    reads.go.clear()
    waiting: asyncio.Task[Any] = asyncio.create_task(_rank())
    await asyncio.sleep(0)
    assert not waiting.done()
    reads.go.set()
    assert await waiting == 2


@pytest.mark.asyncio
async def test_the_org_values_are_read_ahead_the_same_way(clock: list[float]) -> None:
    loads: list[str] = []

    async def load(org: str) -> int:
        loads.append(org)
        return len(loads)

    assert await grant_cache.org_value(grant_cache.COLLECTIONS, ORG, load) == 1
    clock[0] += 5.0
    assert await grant_cache.org_value(grant_cache.COLLECTIONS, ORG, load) == 1
    await _settled()
    assert await grant_cache.org_value(grant_cache.COLLECTIONS, ORG, load) == 2
    assert loads == [ORG, ORG]
