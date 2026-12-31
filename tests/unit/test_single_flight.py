"""Callers that ask for a key while its task runs share that task's answer, and one that
stops waiting does not cancel the task the others share (`server.core.single_flight`). A
caller that asks for a task younger than its `max_age_s` starts its own when the running
one is older, and the callers after it join that one. A task is as old as its start, or
as the earlier reading its starter dated it at."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from server.core.single_flight import SingleFlight
from tests.unit.clock_fake import ManualClock


def test_concurrent_callers_of_one_key_share_one_task() -> None:
    calls: list[str] = []
    flights: SingleFlight[str, str] = SingleFlight()

    async def make() -> str:
        calls.append("x")
        await asyncio.sleep(0.01)
        return "answer"

    async def run() -> list[str]:
        return list(await asyncio.gather(*(flights.run("k", make) for _ in range(5))))

    assert asyncio.run(run()) == ["answer"] * 5 and calls == ["x"]
    asyncio.run(run())
    assert calls == ["x", "x"], "nothing is kept past the task"


def test_a_cancelled_first_caller_does_not_cancel_the_task_the_others_share() -> None:
    """A caller whose deadline passed is cancelled mid-task; a caller sharing that task must
    still get the answer, not a CancelledError."""
    flights: SingleFlight[str, str] = SingleFlight()

    async def make() -> str:
        await asyncio.sleep(0.02)
        return "answer"

    async def run() -> str:
        first = asyncio.ensure_future(flights.run("k", make))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(flights.run("k", make))
        await asyncio.sleep(0)
        first.cancel()
        got = await second
        assert first.cancelled()
        assert not flights._running and not flights._began, "the finished task leaves both tables"
        return got

    assert asyncio.run(run()) == "answer"


def test_a_started_task_runs_without_its_starter_waiting_and_is_shared() -> None:
    calls: list[str] = []
    flights: SingleFlight[str, str] = SingleFlight()

    async def make() -> str:
        calls.append("x")
        return "answer"

    async def run() -> str:
        assert not flights.running("k")
        started = flights.start("k", make)
        assert flights.running("k")
        assert flights.start("k", make) is started  # running: the same task
        answer = await flights.run("k", make)
        assert not flights.running("k")
        return answer

    assert asyncio.run(run()) == "answer" and calls == ["x"]


def test_a_task_too_old_to_join_runs_on_beside_the_new_one() -> None:
    clock = ManualClock(t=100.0)
    flights: SingleFlight[str, str] = SingleFlight(clock)
    gates = {"old": asyncio.Event(), "new": asyncio.Event()}

    def maker(name: str) -> Callable[[], Coroutine[Any, Any, str]]:
        async def make() -> str:
            await gates[name].wait()
            return name

        return make

    async def run() -> None:
        old = flights.start("k", maker("old"))
        clock.advance(5)
        assert flights.running("k", max_age_s=6) is old
        assert flights.start("k", maker("new"), max_age_s=6) is old
        assert flights.running("k", max_age_s=5) is None
        new = flights.start("k", maker("new"), max_age_s=5)
        assert new is not old
        assert flights.start("k", maker("other")) is new, "later callers join the new task"
        gates["old"].set()
        assert await old == "old"
        assert flights.running("k") is new, "the old task's end leaves the new one in place"
        gates["new"].set()
        assert await new == "new"
        assert flights.running("k") is None

    asyncio.run(run())


def _gated(
    calls: list[str], gate: asyncio.Event, name: str
) -> Callable[[], Coroutine[Any, Any, str]]:
    async def make() -> str:
        calls.append(name)
        await gate.wait()
        return name

    return make


def test_a_caller_on_another_loop_starts_a_task_of_its_own_beside_the_recorded_one() -> None:
    """A task belongs to the event loop it started on, and a caller on another loop cannot
    wait for it: that caller starts its own, which is the key's task from then on, and the
    end of the older one on its own loop leaves it recorded."""
    flights: SingleFlight[str, str] = SingleFlight()
    calls: list[str] = []
    gates = {"first": asyncio.Event(), "second": asyncio.Event()}
    loops = {"first": asyncio.new_event_loop(), "second": asyncio.new_event_loop()}

    async def started(name: str) -> asyncio.Future[str]:
        task = flights.start("k", _gated(calls, gates[name], name))
        await asyncio.sleep(0)  # its task runs to its gate
        return task

    async def ended(name: str, task: asyncio.Future[str]) -> str:
        gates[name].set()
        return await task

    async def recorded() -> asyncio.Future[str] | None:
        return flights.running("k")

    try:
        old = loops["first"].run_until_complete(started("first"))
        new = loops["second"].run_until_complete(started("second"))
        assert new is not old, "the second loop was handed the first loop's task"
        assert calls == ["first", "second"] and not old.done()
        assert loops["first"].run_until_complete(ended("first", old)) == "first"
        assert loops["second"].run_until_complete(recorded()) is new
        assert loops["second"].run_until_complete(ended("second", new)) == "second"
        assert loops["second"].run_until_complete(recorded()) is None
    finally:
        for loop in loops.values():
            loop.close()


def test_a_waiting_caller_joins_a_task_only_while_it_is_younger_than_max_age() -> None:
    """`run` takes the caller's `max_age_s` as `start` does: a caller waits for the
    running task while it is younger than that, and one that asks later waits for a task
    of its own."""
    clock = ManualClock(t=100.0)
    flights: SingleFlight[str, str] = SingleFlight(clock)
    calls: list[str] = []

    async def run() -> list[str]:
        gate = asyncio.Event()

        async def asking(name: str) -> asyncio.Future[str]:
            call = asyncio.ensure_future(flights.run("k", _gated(calls, gate, name), max_age_s=6))
            for _ in range(3):  # its task has started before the clock moves again
                await asyncio.sleep(0)
            return call

        first = await asking("old")
        clock.advance(5)
        inside = await asking("new")
        assert calls == ["old"]
        clock.advance(1)
        late = await asking("new")
        assert calls == ["old", "new"]
        gate.set()
        return [await call for call in (first, inside, late)]

    assert asyncio.run(run()) == ["old", "old", "new"]


def test_a_task_dated_by_its_starter_is_as_old_as_that_reading() -> None:
    """A starter that made a read before the task names the clock reading it took before
    that read (`began`), and the task is as old as that reading: a caller that accepts 6 s
    joins a task started 4 s ago and dated 2 s before its start only until that date is
    6 s old."""
    clock = ManualClock(t=100.0)
    flights: SingleFlight[str, str] = SingleFlight(clock)
    calls: list[str] = []

    async def run() -> list[str]:
        gate = asyncio.Event()

        async def asking(name: str, began: float | None = None) -> asyncio.Future[str]:
            call = asyncio.ensure_future(
                flights.run("k", _gated(calls, gate, name), max_age_s=6, began=began)
            )
            for _ in range(3):  # its task has started before the clock moves again
                await asyncio.sleep(0)
            return call

        first = await asking("old", began=98.0)
        clock.advance(3)
        inside = await asking("new")
        assert calls == ["old"]
        clock.advance(1)  # 4 s after its start, 6 s after its date
        late = await asking("new")
        assert calls == ["old", "new"]
        gate.set()
        return [await call for call in (first, inside, late)]

    assert asyncio.run(run()) == ["old", "old", "new"]
