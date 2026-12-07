"""A pass at its deadline logs where each of its tasks waits."""

from __future__ import annotations

import asyncio
import logging

import pytest

from server.workers import pass_context, supervisor
from server.workers.pass_waits import pass_waits


async def _stuck_read(gate: asyncio.Event) -> None:
    await gate.wait()


async def _lane(gate: asyncio.Event) -> None:
    await _stuck_read(gate)


async def _run_pass(gate: asyncio.Event, bound: asyncio.Future[pass_context.PassContext]) -> None:
    ctx = pass_context.begin("demo")
    bound.set_result(ctx)
    async with asyncio.TaskGroup() as tg:
        tg.create_task(_lane(gate), name="lane-1")
        tg.create_task(asyncio.sleep(3600), name="lane-2")


async def test_the_waits_name_every_task_the_pass_started_and_where_it_is_suspended(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = asyncio.Event()
    bound: asyncio.Future[pass_context.PassContext] = asyncio.get_running_loop().create_future()
    other = asyncio.create_task(asyncio.sleep(3600), name="not-the-pass")
    runner = asyncio.create_task(_run_pass(gate, bound), name="supervisor")
    ctx = await bound
    await asyncio.sleep(0)

    lines = pass_waits(ctx)
    by_task = {line.split(":", 1)[0]: line for line in lines}
    assert set(by_task) == {"supervisor", "lane-1", "lane-2"}
    # outermost first, down to the primitive the innermost coroutine waits on
    chain = by_task["lane-1"].split(" -> ")
    assert [c.rsplit(" ", 1)[-1] for c in chain] == [
        "_lane",
        "_stuck_read",
        "Event.wait",
        "FutureIter",
    ]
    assert "_run_pass" in by_task["supervisor"]
    assert pass_waits(None) == []

    with caplog.at_level(logging.ERROR, logger=supervisor.log.name):
        supervisor._log_waits("demo", ctx)
    assert any("pass at its deadline waits in lane-1:" in r.getMessage() for r in caplog.records)

    gate.set()
    runner.cancel()
    other.cancel()
    await asyncio.gather(runner, other, return_exceptions=True)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=supervisor.log.name):
        supervisor._log_waits("demo", ctx)
    assert [r.getMessage() for r in caplog.records] == [
        "demo: pass at its deadline waits in no running task"
    ]
