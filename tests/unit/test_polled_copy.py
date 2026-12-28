"""PolledCopy: when a copy is read, who waits for the read, and what is served."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from server.core import pg, polled_copy
from server.core.ch import (
    current_query_tag,
    query_tag,
    quota_key_var,
    set_quota_key,
    statement_timeout,
    statement_timeout_var,
)
from server.core.diagnostics import private_work, public_diagnostics
from server.core.errors import BackendTimeoutError
from server.core.polled_copy import STAND_IN_WAIT_S, PolledCopy
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time

_LOG = logging.getLogger(__name__)
# What the timed cases pass `get`: a read due 10 s after the last one ended, and a copy
# served until it is 60 s old.
_BOUNDS = {"refresh_s": 10.0, "max_stale_s": 60.0}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    c = ManualClock(t=1000.0)
    monkeypatch.setattr(polled_copy.time, "monotonic", c.monotonic)
    return c


async def _served(copy: PolledCopy[str], clock: ManualClock) -> tuple[str | None, float]:
    """What a call is served, and how long it waited on `clock`. Inside `idle_time` the
    clock moves only while every task waits, so a call served at once waited 0 s."""
    began = clock.t
    return await copy.get(**_BOUNDS), clock.t - began


async def test_a_read_slower_than_the_refresh_is_not_repeated_by_each_waiter(
    clock: ManualClock,
) -> None:
    """A change here asked for a read, three calls arrive for it, two queue behind the one that
    reads, and the read fails after longer than `refresh_s`: the next read is counted from its
    end, so the waiters behind it are served the last copy instead of each reading."""
    reads = 0

    async def failing() -> str:
        nonlocal reads
        reads += 1
        clock.advance(0.05)
        await asyncio.sleep(0)  # the other calls wait for this read meanwhile
        raise ConnectionError("clickhouse away")

    copy = PolledCopy("t", failing, _LOG)
    copy._reset_for_tests("last", read_age_s=0.0, due_in_s=10)
    copy.note_change()  # what makes the read due
    got = await asyncio.gather(*(copy.get(refresh_s=0.01, max_stale_s=60) for _ in range(3)))
    assert got == ["last"] * 3
    assert reads == 1


async def test_the_copy_is_aged_from_the_start_of_its_read(clock: ManualClock) -> None:
    """A read that takes 0.05 s leaves a copy already 0.05 s old: with a 0.04 s
    bound it is not served, with a 0.06 s bound it is."""

    async def slow() -> str:
        clock.advance(0.05)
        return "new"

    copy = PolledCopy("t", slow, _LOG)
    assert await copy.get(refresh_s=10, max_stale_s=0.04) is None
    assert copy._read_at == 1000.0
    assert await copy.get(refresh_s=10, max_stale_s=0.06) == "new"


async def test_a_change_made_here_is_waited_for_even_with_a_young_copy(
    clock: ManualClock,
) -> None:
    """After `note_change`, a call made while a read runs waits for it: the read in
    progress may be the one that sees the change."""
    reading, release = asyncio.Event(), asyncio.Event()

    async def read() -> str:
        reading.set()
        await release.wait()
        return "changed"

    copy = PolledCopy("t", read, _LOG)
    copy._reset_for_tests("old", read_age_s=0.0, due_in_s=10)
    copy.note_change()
    first = asyncio.create_task(copy.get(refresh_s=10, max_stale_s=60))
    await reading.wait()
    second = asyncio.create_task(copy.get(refresh_s=10, max_stale_s=60))
    await asyncio.sleep(0)
    assert not second.done()
    release.set()
    assert await first == "changed"
    assert await second == "changed"


async def test_a_failed_read_logs_on_the_callers_logger(caplog, clock: ManualClock) -> None:
    async def failing() -> str:
        raise ConnectionError("clickhouse away")

    owner = logging.getLogger("server.llm.customer")
    copy = PolledCopy("model-call switch", failing, owner)
    with caplog.at_level(logging.WARNING, logger="server.llm.customer"):
        assert await copy.get(refresh_s=10, max_stale_s=60) is None
    assert [r.name for r in caplog.records] == ["server.llm.customer"]
    assert caplog.records[0].getMessage() == "model-call switch: read failed (clickhouse away)"


async def test_a_cancelled_call_leaves_its_read_to_the_calls_queued_behind_it(
    clock: ManualClock,
) -> None:
    """The call that started the read is cancelled. The read is every call's, so it goes
    on: the queued calls are served it, and none starts a second one."""
    reading, release = asyncio.Event(), asyncio.Event()
    reads = 0

    async def read() -> str:
        nonlocal reads
        reads += 1
        reading.set()
        await release.wait()
        return "fresh"

    copy = PolledCopy("t", read, _LOG)
    first = asyncio.create_task(copy.get(refresh_s=10, max_stale_s=60))
    await reading.wait()
    queued = [asyncio.create_task(copy.get(refresh_s=10, max_stale_s=60)) for _ in range(2)]
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await asyncio.gather(*queued) == ["fresh", "fresh"]
    assert reads == 1


@pytest.mark.parametrize("had_copy", [False, True], ids=["cold", "stale"])
@pytest.mark.parametrize("failed", [False, True], ids=["success", "failure"])
async def test_slow_refresh_waits_a_full_interval_before_reading_again(
    clock: ManualClock, had_copy: bool, failed: bool
) -> None:
    """With no copy worth serving, a call made during a slow read waits for it; the next read is
    due a full `refresh_s` after that read ended, whether it failed or not."""
    entered, release = asyncio.Event(), asyncio.Event()
    reads = 0

    async def read() -> frozenset[str]:
        nonlocal reads
        reads += 1
        entered.set()
        await release.wait()
        clock.advance(6)
        if failed:
            raise ConnectionError("policy store unavailable")
        return frozenset({"disabled"})

    copy = PolledCopy("policy", read, _LOG)
    copy._reset_for_tests(
        frozenset({"old"}) if had_copy else None,
        read_age_s=61 if had_copy else None,
        due_in_s=0.0,
    )
    first = asyncio.create_task(copy.get(refresh_s=5, max_stale_s=60))
    await entered.wait()
    second = asyncio.create_task(copy.get(refresh_s=5, max_stale_s=60))
    await asyncio.sleep(0)
    release.set()
    expected = None if failed else frozenset({"disabled"})
    assert await asyncio.gather(first, second) == [expected, expected]
    assert await copy.get(refresh_s=5, max_stale_s=60) == expected
    assert reads == 1
    clock.advance(5)
    assert await copy.get(refresh_s=5, max_stale_s=60) == expected
    assert reads == 2


async def test_a_read_that_fails_for_a_call_under_private_work_is_logged_and_waits_its_interval(
    caplog: pytest.LogCaptureFixture, clock: ManualClock
) -> None:
    """The read runs in no call's context, so its warning is logged when the call that
    started it is under private work, which drops that call's own records. No later call
    has a warning to bring back: the next read is due `refresh_s` later, as after any
    failed read."""
    reads = 0

    async def failing() -> str:
        nonlocal reads
        reads += 1
        raise ConnectionError("clickhouse away")

    copy = PolledCopy("t", failing, _LOG)
    copy._reset_for_tests("last", read_age_s=61.0, due_in_s=0.0)
    with caplog.at_level(logging.WARNING, logger=_LOG.name), private_work():
        _LOG.warning("the call's own record")
        assert await copy.get(refresh_s=10, max_stale_s=120) == "last"
    assert [r.getMessage() for r in caplog.records] == ["t: read failed (clickhouse away)"]
    assert await copy.get(refresh_s=10, max_stale_s=120) == "last"
    assert reads == 1


async def test_the_read_takes_nothing_from_the_call_that_starts_it(clock: ManualClock) -> None:
    """The read is every call's, so it runs in an empty context: the statement deadline,
    the query tag, the quota key, the private work and the request's wait for a Postgres
    connection of the call that found it due do not reach it, and its statements carry
    the copy's own tag."""
    seen: dict[str, Any] = {}

    async def read() -> str:
        seen.update(
            deadline=statement_timeout_var.get(),
            tag=current_query_tag(),
            public=public_diagnostics(),
            quota_key=quota_key_var.get(),
            pg_wait_s=pg.acquire_wait_s(),
        )
        return "new"

    copy = PolledCopy("model-call switch", read, _LOG)

    async def request() -> None:
        pg.answer_request()
        set_quota_key("org-1:caller")
        with statement_timeout(0.5), query_tag("memory.set req-1"), private_work():
            assert await copy.get(**_BOUNDS) == "new"
            assert current_query_tag() == "memory.set req-1"
        assert pg.acquire_wait_s() == settings.pg_acquire_wait_ms / 1000

    await asyncio.create_task(request())  # a task of its own: what it marks ends with it
    assert seen == {
        "deadline": 0.0,
        "tag": "polled_copy.model_call_switch",
        "public": True,
        "quota_key": "",
        "pg_wait_s": settings.pg_statement_timeout_ms / 1000,
    }


async def test_a_slow_read_costs_the_call_that_starts_it_the_wait_bound_and_no_other_call(
    clock: ManualClock,
) -> None:
    """A read takes 12 s under a copy that can answer. The call that starts it is served
    the copy in hand after `STAND_IN_WAIT_S`, the calls made meanwhile at once, and a call
    made after the read landed what it brought. The next read is due `refresh_s` after
    that read ended, not after it began."""
    begun: list[float] = []

    async def read() -> str:
        begun.append(clock.t)
        nth = len(begun)
        await asyncio.sleep(12 if nth == 1 else 0)
        return f"read {nth}"

    copy = PolledCopy("t", read, _LOG)
    copy._reset_for_tests("last", read_age_s=20.0, due_in_s=0.0)
    with idle_time(asyncio.get_running_loop(), clock):
        starter = asyncio.create_task(_served(copy, clock))
        await asyncio.sleep(2)
        assert await _served(copy, clock) == ("last", 0.0)  # inside the starter's wait
        assert await starter == ("last", STAND_IN_WAIT_S)
        assert await _served(copy, clock) == ("last", 0.0)  # after it, the read still running
        await asyncio.sleep(8)  # 13 s: the read landed at 12 s
        assert await _served(copy, clock) == ("read 1", 0.0)
        assert begun == [1000.0]
        await asyncio.sleep(8.5)  # 21.5 s: the next read is due at 22 s
        assert await _served(copy, clock) == ("read 1", 0.0)
        assert begun == [1000.0]
        await asyncio.sleep(1)
        assert await _served(copy, clock) == ("read 2", 0.0)
        assert begun == [1000.0, 1022.5]


async def test_a_store_that_does_not_answer_costs_one_call_per_read_the_wait_bound(
    clock: ManualClock,
) -> None:
    """No read is answered: each ends at its statements' deadline, 30 s here. While the
    copy in hand can answer, one call per read waits `STAND_IN_WAIT_S` and every other call
    is served at once. Once the copy is older than `max_stale_s`, a call waits for the
    read under way and is answered None, and after that read failed every call is
    answered None, with no read, until the next one is due."""
    begun: list[float] = []

    async def read() -> str:
        begun.append(clock.t)
        await asyncio.sleep(30)
        raise BackendTimeoutError(
            "ClickHouse read statement exceeded 30 s", statement_class="read", timeout_s=30.0
        )

    copy = PolledCopy("t", read, _LOG)
    copy._reset_for_tests("last", read_age_s=0.0, due_in_s=0.0)
    served: dict[int, tuple[str | None, float]] = {}

    async def call(at: int) -> None:
        await asyncio.sleep(at)
        served[at] = await _served(copy, clock)

    with idle_time(asyncio.get_running_loop(), clock):
        await asyncio.gather(*(call(at) for at in (0, 1, 20, 35, 40, 50, 60, 61, 75, 80)))
    assert served == {
        0: ("last", STAND_IN_WAIT_S),  # starts the first read
        1: ("last", 0.0),
        20: ("last", 0.0),
        35: ("last", 0.0),  # the first read failed at 30 s, so the next is due at 40 s
        40: ("last", STAND_IN_WAIT_S),  # starts the second read
        50: ("last", 0.0),
        60: ("last", 0.0),  # the copy is 60 s old
        61: (None, 9.0),  # too old: waits for the second read, which fails at 70 s
        75: (None, 0.0),  # no read is due before 80 s
        80: (None, 30.0),  # starts the third read and waits for it
    }
    assert begun == [1000.0, 1040.0, 1080.0]


@pytest.mark.parametrize(
    ("in_hand", "read_age_s", "changed", "after_a_failed_read"),
    [
        (None, None, False, None),
        ("last", 61.0, False, None),
        ("last", 58.0, False, None),
        ("last", 0.0, True, "last"),
    ],
    ids=[
        "never read",
        "past max_stale_s",
        "past max_stale_s 2 s into the wait",
        "a change made here waits",
    ],
)
@pytest.mark.parametrize("failed", [False, True], ids=["success", "failure"])
async def test_a_call_the_copy_in_hand_cannot_answer_waits_for_the_read_past_the_wait_bound(
    clock: ManualClock,
    in_hand: str | None,
    read_age_s: float | None,
    changed: bool,
    after_a_failed_read: str | None,
    failed: bool,
) -> None:
    """A call is served the copy in hand before the read ends only while that copy is
    within `max_stale_s` and no change made here waits. With no copy, one past
    `max_stale_s`, one that passes it while the call waits, or a change made here that
    waits, the call waits for the whole read, 12 s here. A read that fails leaves the copy
    as it was: None once it is past `max_stale_s`."""

    async def read() -> str:
        await asyncio.sleep(12)
        if failed:
            raise ConnectionError("clickhouse away")
        return "new"

    copy = PolledCopy("t", read, _LOG)
    copy._reset_for_tests(in_hand, read_age_s=read_age_s, due_in_s=0.0)
    if changed:
        copy.note_change()
    with idle_time(asyncio.get_running_loop(), clock):
        assert await _served(copy, clock) == (after_a_failed_read if failed else "new", 12.0)


@pytest.mark.parametrize("changed_at", [2.0, 6.0], ids=["inside the wait bound", "after it"])
async def test_a_change_made_here_during_a_read_is_served_from_a_read_begun_after_it(
    clock: ManualClock, changed_at: float
) -> None:
    """A read of 12 s is under way when a change is made here, so it may not hold the
    change. A call made after the change waits for that read and for the next one, which
    began after the change. So does the call that started the first read when its
    `STAND_IN_WAIT_S` had not ended at the change; one already served kept the copy it was
    given before the change."""
    store = ["old"]
    begun: list[float] = []

    async def read() -> str:
        begun.append(clock.t)
        value = store[0]
        await asyncio.sleep(12 if len(begun) == 1 else 3)
        return value

    copy = PolledCopy("t", read, _LOG)
    copy._reset_for_tests("old", read_age_s=20.0, due_in_s=0.0)
    with idle_time(asyncio.get_running_loop(), clock):
        starter = asyncio.create_task(_served(copy, clock))
        await asyncio.sleep(changed_at)
        store[0] = "changed"
        copy.note_change()
        assert await _served(copy, clock) == ("changed", 15.0 - changed_at)
        waited_out = changed_at < STAND_IN_WAIT_S
        assert await starter == (("changed", 15.0) if waited_out else ("old", STAND_IN_WAIT_S))
    assert begun == [1000.0, 1012.0]


async def test_a_call_cancelled_inside_its_wait_bound_leaves_the_read_running(
    clock: ManualClock,
) -> None:
    """The call that started a read of 12 s is cancelled 1 s later. The read goes on: the
    next call is served the copy in hand at once and starts no second read, and a call
    made after the read landed is served what it brought."""
    begun: list[float] = []

    async def read() -> str:
        begun.append(clock.t)
        await asyncio.sleep(12)
        return "fresh"

    copy = PolledCopy("t", read, _LOG)
    copy._reset_for_tests("last", read_age_s=20.0, due_in_s=0.0)
    with idle_time(asyncio.get_running_loop(), clock):
        starter = asyncio.create_task(copy.get(**_BOUNDS))
        await asyncio.sleep(1)
        starter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starter
        assert await _served(copy, clock) == ("last", 0.0)
        await asyncio.sleep(12)
        assert await _served(copy, clock) == ("fresh", 0.0)
    assert begun == [1000.0]


async def test_a_reset_forgets_the_read_under_way(clock: ManualClock) -> None:
    """`_reset_for_tests` during a read of 12 s: the read is cancelled and writes nothing,
    the call that waited for it is served the copy the reset set, and the next read starts
    when the reset said one is due."""
    begun: list[float] = []

    async def read() -> str:
        begun.append(clock.t)
        nth = len(begun)
        await asyncio.sleep(12 if nth == 1 else 0)
        return f"read {nth}"

    copy = PolledCopy("t", read, _LOG)
    with idle_time(asyncio.get_running_loop(), clock):
        waiting = asyncio.create_task(_served(copy, clock))  # never read: waits for the read
        await asyncio.sleep(1)
        copy._reset_for_tests("set", read_age_s=0.0, due_in_s=30.0)
        assert await waiting == ("set", 1.0)
        await asyncio.sleep(12)  # 13 s: past the time the forgotten read would have landed
        assert await _served(copy, clock) == ("set", 0.0)
        assert begun == [1000.0]
        await asyncio.sleep(18)  # 31 s: the read the reset set is due
        assert await _served(copy, clock) == ("read 2", 0.0)
    assert begun == [1000.0, 1031.0]


def test_a_reset_forgets_a_read_left_on_a_closed_event_loop() -> None:
    """A test's event loop is not the last one's. A read still running when its loop
    closed cannot be cancelled there: the reset forgets it, and a call on the next loop
    starts a read of its own."""
    reading = asyncio.Event()
    reads = 0

    async def read() -> str:
        nonlocal reads
        reads += 1
        if reads == 1:
            reading.set()
            await asyncio.Event().wait()  # never answered
        return "fresh"

    copy = PolledCopy("t", read, _LOG)
    loop = asyncio.new_event_loop()
    try:
        call = loop.create_task(copy.get(**_BOUNDS))
        loop.run_until_complete(reading.wait())
        call.cancel()
        loop.run_until_complete(asyncio.gather(call, return_exceptions=True))
        [left] = asyncio.all_tasks(loop)
        assert left.get_name() == "polled-copy:t" and not left.done()
        # asyncio logs a pending task when it is collected, which would be inside a later test.
        left._log_destroy_pending = False
    finally:
        loop.close()
    copy._reset_for_tests(None, read_age_s=None, due_in_s=0.0)
    assert asyncio.run(copy.get(**_BOUNDS)) == "fresh"
    assert reads == 2
