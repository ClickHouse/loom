"""A pass still running a second before its deadline logs where each of its tasks waits."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator

import pytest

from server.knowledge.app import private_sync
from server.workers import pass_context, supervisor
from server.workers.pass_waits import pass_waits
from server.workers.registry import WorkerSpec

WAIT_LINE = "pass a second before its deadline waits in"
LEAD = 0.1  # the lead before the deadline, shortened from a second for the test


@pytest.fixture(autouse=True)
def _short_lead(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(supervisor, "_WAITS_LEAD_S", LEAD)
    yield
    pass_context.clear()


async def _stuck_read(gate: asyncio.Event) -> None:
    await gate.wait()


async def _lane(gate: asyncio.Event) -> None:
    await _stuck_read(gate)


def _stuck_pass(gate: asyncio.Event, private: bool = False) -> WorkerSpec:
    async def private_lane() -> None:
        with private_sync.scope():
            await _lane(gate)

    async def run() -> None:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(private_lane() if private else _lane(gate), name="lane-1")
            tg.create_task(asyncio.sleep(3600), name="lane-2")

    return WorkerSpec("demo", 3600, run)


async def _run(spec: WorkerSpec, deadline: float) -> None:
    ctx = pass_context.begin(spec.name)
    await supervisor._bounded_pass(spec, ctx, deadline)


def _waits(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if WAIT_LINE in r.getMessage()]


async def test_a_pass_at_its_deadline_logs_each_task_and_its_await_chain(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = asyncio.Event()
    other = asyncio.create_task(asyncio.sleep(3600), name="not-the-pass")
    caplog.set_level(logging.ERROR, logger=supervisor.log.name)
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(_stuck_pass(gate), 0.3), name="supervisor")
    other.cancel()
    lines = _waits(caplog)
    tasks = [line.split(WAIT_LINE, 1)[1].split(":", 1)[0].strip() for line in lines]
    # the supervisor's task first, then the pass's others by name; none outside the pass
    assert tasks == ["supervisor", "lane-1", "lane-2"]
    # outermost first, down to the coroutine that awaits the primitive
    chain = lines[1].split(" -> ")
    assert [c.rsplit(" ", 1)[-1] for c in chain] == ["_lane", "_stuck_read", "Event.wait"]
    assert "_stuck_pass.<locals>.run" in lines[0]


async def test_a_pass_that_ends_in_time_or_is_private_logs_no_waits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger=supervisor.log.name)

    async def quick() -> None:
        return None

    await asyncio.create_task(_run(WorkerSpec("demo", 3600, quick), 0.3))
    await asyncio.sleep(0.3)  # past the instant the hook was due
    # a lane in a private scope makes the whole pass private
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(_stuck_pass(asyncio.Event(), private=True), 0.3))
    # a deadline within the lead logs nothing either
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(_stuck_pass(asyncio.Event()), LEAD / 2))
    assert _waits(caplog) == []


async def test_a_deep_chain_keeps_its_innermost_frames() -> None:
    gate = asyncio.Event()

    async def nest(n: int) -> None:
        if n:
            await nest(n - 1)
        else:
            await gate.wait()

    async def run() -> None:
        await nest(100)

    async def pass_() -> None:
        ctx = pass_context.begin("demo")
        task = asyncio.create_task(run(), name="deep")
        await asyncio.sleep(0)
        lines, more = pass_waits(ctx, task)
        assert more == 0 and lines[0].startswith("deep: ")
        chain = lines[0].split(" -> ")
        # 1 + 101 + Event.wait frames: the outermost 39 are left out, named by a marker
        assert chain[0] == "deep: ... 39 outer frames" and len(chain) == 65
        assert chain[-1].endswith("Event.wait")
        gate.set()
        await task

    await asyncio.create_task(pass_())
