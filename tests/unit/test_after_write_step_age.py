"""The age of the steps a process runs after an answer (`after_write.schedule`), which
`LoomAfterWriteStepBehind` reads: each step's oldest unfinished task, from its queueing."""

from __future__ import annotations

import asyncio

import pytest

from server.memory.app import after_write
from server.observability import metrics_gauges
from tests.unit.clock_fake import ManualClock


def _ages() -> dict[str, float]:
    return {obs.attributes["step"]: obs.value for obs in metrics_gauges._oldest_steps(None)}


def test_each_step_reports_its_oldest_unfinished_task(monkeypatch) -> None:
    """Two tasks of one step report the older one's age, another step its own, and a step
    whose tasks all ended reports nothing."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(metrics_gauges.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(metrics_gauges, "_steps_running", {})
    first, second, other = object(), object(), object()
    metrics_gauges.note_step_queued(first, "loom-set-verdict")
    clock.advance(30)
    metrics_gauges.note_step_queued(second, "loom-set-verdict")
    metrics_gauges.note_step_queued(other, "loom-conversation-embed")
    clock.advance(10)
    assert _ages() == {"loom-set-verdict": 40.0, "loom-conversation-embed": 10.0}
    metrics_gauges.note_step_ended(first)
    assert _ages() == {"loom-set-verdict": 10.0, "loom-conversation-embed": 10.0}
    metrics_gauges.note_step_ended(second)
    metrics_gauges.note_step_ended(other)
    assert _ages() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
async def test_a_scheduled_step_is_reported_until_it_ends(monkeypatch, fails: bool) -> None:
    monkeypatch.setattr(metrics_gauges, "_steps_running", {})
    release = asyncio.Event()

    async def step() -> None:
        await release.wait()
        if fails:
            raise RuntimeError("the step's insert failed")

    assert after_write.schedule(step(), name="loom-set-verdict") is not None
    assert list(_ages()) == ["loom-set-verdict"]
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert _ages() == {}
