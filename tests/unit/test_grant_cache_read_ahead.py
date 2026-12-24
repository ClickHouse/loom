"""A request served a grant-cache entry in the second half of its TTL starts the entry's
next read without waiting for it (server/core/grant_cache.py, `_read_ahead`)."""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import pytest

from server.core import ch, grant_cache
from server.settings import settings
from tests.unit.clock_fake import ManualClock

ORG = "acme"


class _Reads:
    """A grant read that counts its calls and answers each with the next rank, holding
    each answer until `go` is set; it raises while `fail` is set. `tags`: each call's
    query tag."""

    def __init__(self) -> None:
        self.calls = 0
        self.go = asyncio.Event()
        self.go.set()
        self.fail = False
        self.tags: list[str] = []

    async def __call__(self, org: str, subject: str) -> grant_cache.GrantMap:
        self.calls += 1
        self.tags.append(ch.current_query_tag())
        rank = self.calls
        await self.go.wait()
        if self.fail:
            raise ConnectionResetError("the read failed")
        return grant_cache.GrantMap(ranks={"team": rank}, spellings=frozenset({subject}))


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The cache's monotonic clock, moved by the test, and a TTL of 10 s."""
    now = ManualClock(t=1000.0)
    monkeypatch.setattr(grant_cache, "time", now)
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 10.0)
    return now


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    read = _Reads()
    monkeypatch.setattr(grant_cache, "_read", read)
    return read


async def _rank() -> int | None:
    return (await grant_cache.grant_map(ORG, "alice")).rank("team")


async def _settled() -> None:
    """Let the reads started in the background finish, a failed one too."""
    await asyncio.gather(*list(grant_cache._running), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_entry_in_its_ttls_first_half_starts_no_read(
    reads: _Reads, clock: ManualClock
) -> None:
    assert await _rank() == 1
    clock.advance(4.9)
    assert await _rank() == 1
    await _settled()
    assert reads.calls == 1


@pytest.mark.asyncio
async def test_an_entry_in_its_ttls_second_half_is_read_again_behind_the_request(
    reads: _Reads, clock: ManualClock
) -> None:
    assert await _rank() == 1
    clock.advance(5.0)
    reads.go.clear()
    # Served the cached entry while its next read waits.
    assert await _rank() == 1
    await asyncio.sleep(0)
    assert reads.calls == 2
    # A request while that read is in flight starts no other.
    assert await _rank() == 1
    assert reads.calls == 2
    clock.advance(1.0)
    reads.go.set()
    await _settled()
    # The read replaced the entry at 1006, whose TTL starts again: past the old entry's
    # TTL and in the new one's first half, it is served without a read.
    clock.advance(4.5)
    assert await _rank() == 2
    await _settled()
    assert reads.calls == 2


@pytest.mark.asyncio
async def test_a_read_ahead_that_ran_across_a_grant_change_is_not_kept(
    reads: _Reads, clock: ManualClock
) -> None:
    assert await _rank() == 1
    clock.advance(5.0)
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


@pytest.mark.parametrize(
    "max_stale",
    [60.0, 1.0],
    ids=["falls-back-to-the-entry", "raises"],
)
@pytest.mark.asyncio
async def test_a_failed_read_ahead_keeps_nothing(
    reads: _Reads,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    max_stale: float,
) -> None:
    """Whether the failed read falls back to the served entry or raises, the request is
    served, the entry is not read ahead again nor its TTL extended, and nothing is logged as
    never retrieved."""
    monkeypatch.setattr(settings, "jwt_revocation_max_stale_seconds", max_stale)
    assert await _rank() == 1
    clock.advance(5.0)
    reads.fail = True
    assert await _rank() == 1
    # Waited for without reading its outcome, which `_loaded` reads.
    await asyncio.wait(list(grant_cache._running))
    gc.collect()
    assert "never retrieved" not in caplog.text
    assert reads.calls == 2
    clock.advance(1.0)
    assert await _rank() == 1
    assert not grant_cache._running
    # The entry read at 1000 ages out at 1010, and the next request reads in the foreground.
    reads.fail = False
    clock.advance(4.0)
    assert await _rank() == 3
    assert reads.calls == 3


@pytest.mark.asyncio
async def test_a_read_ahead_that_ran_across_a_watermark_move_is_not_served(
    reads: _Reads, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = {(ORG, grant_cache.GRANTS): 7}
    monkeypatch.setattr(grant_cache, "_watching", True)
    monkeypatch.setattr(grant_cache, "_polled_at", clock.t)
    monkeypatch.setattr(grant_cache, "_marks", marks)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 60.0)
    assert await _rank() == 1
    clock.advance(5.0)
    reads.go.clear()
    assert await _rank() == 1
    await asyncio.sleep(0)  # the read began at mark 7
    marks[(ORG, grant_cache.GRANTS)] = 8
    reads.go.set()
    await _settled()
    # Kept at mark 7, which mark 8 superseded: the next request reads at mark 8.
    assert await _rank() == 3
    assert reads.calls == 3


@pytest.mark.asyncio
async def test_a_request_past_the_ttl_joins_the_read_ahead_in_flight(
    reads: _Reads, clock: ManualClock
) -> None:
    assert await _rank() == 1
    clock.advance(5.0)
    reads.go.clear()
    assert await _rank() == 1
    await asyncio.sleep(0)
    clock.advance(5.0)
    waiting: asyncio.Task[Any] = asyncio.create_task(_rank())
    await asyncio.sleep(0)
    assert not waiting.done()
    reads.go.set()
    assert await waiting == 2
    assert reads.calls == 2


@pytest.mark.asyncio
async def test_no_read_ahead_starts_while_the_pool_has_no_free_slot(
    reads: _Reads, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ch, "pool_has_room", lambda slots: False)
    assert await _rank() == 1
    clock.advance(5.0)
    assert await _rank() == 1
    assert not grant_cache._running
    assert reads.calls == 1


@pytest.mark.asyncio
async def test_a_read_ahead_carries_its_step_after_the_requests_tag(
    reads: _Reads, clock: ManualClock
) -> None:
    with ch.query_tag("memory.get req-1"):
        assert await _rank() == 1
        clock.advance(5.0)
        assert await _rank() == 1
    await _settled()
    assert reads.tags == ["memory.get req-1", "memory.get req-1 grant_cache.read_ahead"]


@pytest.mark.asyncio
async def test_no_entry_is_served_past_its_ttl(reads: _Reads, clock: ManualClock) -> None:
    assert await _rank() == 1
    clock.advance(10.0)
    reads.go.clear()
    waiting: asyncio.Task[Any] = asyncio.create_task(_rank())
    await asyncio.sleep(0)
    assert not waiting.done()
    reads.go.set()
    assert await waiting == 2


@pytest.mark.asyncio
async def test_the_org_values_are_read_ahead_the_same_way(clock: ManualClock) -> None:
    loads: list[str] = []

    async def load(org: str) -> int:
        loads.append(org)
        return len(loads)

    assert await grant_cache.org_value(grant_cache.COLLECTIONS, ORG, load) == 1
    clock.advance(5.0)
    assert await grant_cache.org_value(grant_cache.COLLECTIONS, ORG, load) == 1
    await _settled()
    assert await grant_cache.org_value(grant_cache.COLLECTIONS, ORG, load) == 2
    assert loads == [ORG, ORG]


@pytest.mark.asyncio
async def test_a_principals_groups_are_read_ahead_the_same_way(clock: ManualClock) -> None:
    loads: list[tuple[str, str]] = []

    async def load(org: str, principal: str) -> int:
        loads.append((org, principal))
        return len(loads)

    assert await grant_cache.member_value(ORG, "alice", load) == 1
    clock.advance(5.0)
    assert await grant_cache.member_value(ORG, "alice", load) == 1
    await _settled()
    assert await grant_cache.member_value(ORG, "alice", load) == 2
    assert loads == [(ORG, "alice"), (ORG, "alice")]
