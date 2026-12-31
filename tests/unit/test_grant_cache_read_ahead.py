"""Under the ClickHouse authority a request served a grant-cache entry in the second half of
its TTL starts the entry's next read without waiting for it (server/core/grant_cache.py,
`_read_ahead`)."""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import pytest

from server.core import ch, grant_cache, pg, request_work, ttl_cache
from server.settings import settings
from tests.unit.clock_fake import ManualClock

ORG = "acme"


class _Reads:
    """A grant read that counts its calls and answers each with the next rank, holding each
    answer until `go` is set; it raises while `fail` is set. `tags`, `comments` and `bags`:
    each call's query tag, the `log_comment` its statement would send and its request work
    bag, on which it notes one statement of 500 rows, as the client notes a summary."""

    def __init__(self) -> None:
        self.calls = 0
        self.go = asyncio.Event()
        self.go.set()
        self.fail = False
        self.tags: list[str] = []
        self.comments: list[str] = []
        self.bags: list[request_work.RequestWork | None] = []

    async def __call__(self, org: str, subject: str) -> grant_cache.GrantMap:
        self.calls += 1
        self.tags.append(ch.current_query_tag())
        self.comments.append(str(ch.query_settings().get("log_comment", "")))
        self.bags.append(request_work.current())
        request_work.note_ch_summary({"read_rows": 500, "read_bytes": 500, "elapsed_ns": 1})
        rank = self.calls
        await self.go.wait()
        if self.fail:
            raise ConnectionResetError("the read failed")
        return grant_cache.GrantMap(ranks={"team": rank}, spellings=frozenset({subject}))


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock of the cache and of its TTL maps, moved by the test, and a TTL of 10 s."""
    now = ManualClock(t=1000.0)
    monkeypatch.setattr(grant_cache, "time", now)
    monkeypatch.setattr(ttl_cache, "time", now)
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 10.0)
    return now


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    read = _Reads()
    monkeypatch.setattr(grant_cache, "_read", read)
    return read


async def _rank(subject: str = "alice") -> int | None:
    return (await grant_cache.grant_map(ORG, subject)).rank("team")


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
async def test_each_entry_is_read_again_behind_a_request_in_its_ttls_second_half(
    reads: _Reads, clock: ManualClock
) -> None:
    assert await _rank() == 1
    clock.advance(5.0)
    reads.go.clear()
    # Served the cached entry while its next read waits.
    assert await _rank() == 1
    await asyncio.sleep(0)
    assert reads.calls == 2
    clock.advance(1.0)
    reads.go.set()
    await _settled()
    # The read replaced the entry at 1006, whose TTL starts again: past the old entry's TTL
    # and in the new one's first half, it is served without a read.
    clock.advance(4.5)
    assert await _rank() == 2
    await asyncio.sleep(0)
    assert reads.calls == 2
    # Once the new entry is in its second half, it is read ahead in turn.
    clock.advance(0.5)
    assert await _rank() == 2
    await _settled()
    assert reads.calls == 3


@pytest.mark.asyncio
async def test_no_read_ahead_starts_while_a_read_of_the_key_is_in_flight(
    reads: _Reads, clock: ManualClock
) -> None:
    assert await _rank() == 1
    clock.advance(5.0)
    reads.go.clear()
    key = (ORG, "alice")
    in_flight = asyncio.create_task(
        grant_cache.shared_load(
            grant_cache._loading, key, None, lambda: grant_cache._load(key, None, None)
        )
    )
    # The request's task starts the read's task, which then begins the read.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert reads.calls == 2
    assert await _rank() == 1
    await asyncio.sleep(0)
    assert reads.calls == 2
    reads.go.set()
    await in_flight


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
    # Served to the end of its TTL with no other read.
    clock.advance(4.9)
    assert await _rank() == 1
    await asyncio.sleep(0)
    assert not grant_cache._running
    # The entry read at 1000 ages out at 1010, and the next request reads in the foreground.
    reads.fail = False
    clock.advance(0.1)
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
async def test_read_aheads_take_the_pool_slots_free_beside_those_running(
    reads: _Reads, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two entries cross half their TTL at once: with one slot free, one of them is read
    ahead."""
    assert await _rank("alice") == 1
    assert await _rank("bob") == 2
    clock.advance(5.0)
    monkeypatch.setattr(ch, "pool_has_room", lambda slots: slots <= 1)
    assert await asyncio.gather(_rank("alice"), _rank("bob")) == [1, 2]
    await _settled()
    assert reads.calls == 3


@pytest.mark.asyncio
async def test_an_entry_passed_over_for_a_full_pool_is_read_ahead_once_a_slot_frees(
    reads: _Reads, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    room = False
    monkeypatch.setattr(ch, "pool_has_room", lambda slots: room)
    assert await _rank() == 1
    clock.advance(5.0)
    assert await _rank() == 1
    await _settled()
    assert reads.calls == 1
    room = True
    assert await _rank() == 1
    await _settled()
    assert reads.calls == 2
    assert await _rank() == 2


@pytest.mark.asyncio
async def test_a_read_ahead_carries_its_step_and_no_requests_work_bag(
    reads: _Reads, clock: ManualClock
) -> None:
    bag = request_work.begin()
    with ch.query_tag("memory.get req-1"):
        assert await _rank() == 1
        clock.advance(5.0)
        assert await _rank() == 1
    await _settled()
    assert reads.tags == ["memory.get req-1", "memory.get req-1 grant_cache.read_ahead"]
    assert reads.bags == [bag, None]


@pytest.mark.asyncio
async def test_inside_a_request_a_read_and_its_read_ahead_send_the_op_alone(
    reads: _Reads, clock: ManualClock
) -> None:
    """Inside a request every read is private work (`grant_cache._uncounted`): the miss's
    statement and the read-ahead's send the op alone as `log_comment`, with no request id
    and no step, and count on no work bag."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag("memory.get req-1"):
        assert await _rank() == 1
        clock.advance(5.0)
        assert await _rank() == 1
    await _settled()
    assert reads.calls == 2
    assert reads.comments == ["memory.get", "memory.get"]
    assert reads.bags == [None, None]
    assert (bag.ch_statements, bag.ch_read_rows) == (0, 0)


@pytest.mark.asyncio
async def test_a_request_that_joins_a_read_another_started_counts_nothing(
    reads: _Reads,
) -> None:
    """Two requests that miss together share one read: neither the one that started it nor
    the one that joined it counts any of it."""
    reads.go.clear()
    first, second = request_work.RequestWork(), request_work.RequestWork()

    async def asks(bag: request_work.RequestWork, request_id: str) -> int | None:
        with (
            request_work.http_owner({}),
            request_work.bind(bag),
            ch.query_tag(f"memory.get {request_id}"),
        ):
            return await _rank()

    started = asyncio.create_task(asks(first, "req-1"))
    await asyncio.sleep(0)
    joined = asyncio.create_task(asks(second, "req-2"))
    await asyncio.sleep(0)
    reads.go.set()
    assert list(await asyncio.gather(started, joined)) == [1, 1]
    assert reads.calls == 1
    assert [(b.ch_statements, b.ch_read_rows) for b in (first, second)] == [(0, 0), (0, 0)]


@pytest.mark.asyncio
async def test_no_read_ahead_under_the_postgres_authority(
    reads: _Reads, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await _rank() == 1
    clock.advance(5.0)
    assert await _rank() == 1
    await asyncio.sleep(0)
    assert not grant_cache._running
    assert reads.calls == 1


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
