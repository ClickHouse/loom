"""A pass still running a second before its deadline logs where each of its tasks waits."""

from __future__ import annotations

import asyncio
import logging

import pytest

from server.workers import pass_context, supervisor
from server.workers.pass_waits import pass_waits
from server.workers.registry import WorkerSpec

WAIT_LINE = "pass a second before its deadline waits in"


async def _stuck_read(gate: asyncio.Event) -> None:
    await gate.wait()


async def _lane(gate: asyncio.Event) -> None:
    await _stuck_read(gate)


def _stuck_pass(gate: asyncio.Event, private: bool = False) -> WorkerSpec:
    async def run() -> None:
        ctx = pass_context.current()
        assert ctx is not None
        ctx.private_work = private
        async with asyncio.TaskGroup() as tg:
            tg.create_task(_lane(gate), name="lane-1")
            tg.create_task(asyncio.sleep(3600), name="lane-2")

    return WorkerSpec("demo", 3600, run)


async def _run(spec: WorkerSpec, deadline: float) -> pass_context.PassContext:
    ctx = pass_context.begin(spec.name)
    await supervisor._bounded_pass(spec, ctx, deadline)
    return ctx


async def test_a_pass_at_its_deadline_logs_each_task_and_its_await_chain(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = asyncio.Event()
    other = asyncio.create_task(asyncio.sleep(3600), name="not-the-pass")
    caplog.set_level(logging.ERROR, logger=supervisor.log.name)
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(_stuck_pass(gate), 1.2), name="supervisor")
    other.cancel()
    lines = [r.getMessage() for r in caplog.records if WAIT_LINE in r.getMessage()]
    tasks = [line.split(WAIT_LINE, 1)[1].split(":", 1)[0].strip() for line in lines]
    # the supervisor's task first, then the pass's others by name; none outside the pass
    assert tasks == ["supervisor", "lane-1", "lane-2"]
    # outermost first, down to the primitive the innermost coroutine waits on
    chain = lines[1].split(" -> ")
    assert [c.rsplit(" ", 1)[-1] for c in chain] == [
        "_lane",
        "_stuck_read",
        "Event.wait",
        "FutureIter",
    ]
    assert "_bounded_pass" in lines[0] and "run" in lines[0]


async def test_a_pass_that_ends_in_time_or_is_private_logs_no_waits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger=supervisor.log.name)

    async def quick() -> None:
        return None

    await _run(WorkerSpec("demo", 3600, quick), 1.2)
    await asyncio.sleep(0.4)  # past the instant the hook was due
    with pytest.raises(TimeoutError):
        await _run(_stuck_pass(asyncio.Event(), private=True), 1.2)
    # a deadline within the lead logs nothing either
    with pytest.raises(TimeoutError):
        await _run(_stuck_pass(asyncio.Event()), 0.5)
    assert [r for r in caplog.records if WAIT_LINE in r.getMessage()] == []


async def test_a_deep_chain_keeps_its_innermost_frames() -> None:
    gate = asyncio.Event()

    async def nest(n: int) -> None:
        if n:
            await nest(n - 1)
        else:
            await gate.wait()

    async def run() -> None:
        await nest(100)

    ctx = pass_context.begin("demo")
    task = asyncio.create_task(run(), name="deep")
    await asyncio.sleep(0)
    line = pass_waits(ctx, task)[0]  # the test task is bound to the pass too
    chain = line.split(" -> ")
    assert len(chain) == 64 and chain[-1] == "awaits FutureIter" and "Event.wait" in chain[-2]
    gate.set()
    await task
