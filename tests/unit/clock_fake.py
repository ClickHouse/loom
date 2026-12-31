"""A manual clock for code that reads time through a seam.

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(mod.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(mod.asyncio, "sleep", clock.async_sleep)
    ...
    assert clock.sleeps == [0.5, 1.0]

Time moves only when the test or the code under test says so: `advance`,
`sleep` and `async_sleep` add to it, and the sleeps are recorded. A backoff,
deadline or TTL test then asserts exact values instead of racing the wall
clock.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest
import pytest_asyncio


@dataclass
class ManualClock:
    t: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def __call__(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("a clock does not run backwards")
        self.t += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(max(0.0, seconds))

    async def async_sleep(self, seconds: float) -> None:
        """Advances without waiting, then yields once so other tasks run."""
        self.sleep(seconds)
        await asyncio.sleep(0)


@contextlib.contextmanager
def idle_time(loop: asyncio.AbstractEventLoop, clock: ManualClock) -> Iterator[ManualClock]:
    """Runs `loop` on `clock`: a wait with a timer pending advances the clock to that timer
    at once, and CPU work, such as an import on a loaded host, spends none of it. A deadline
    then expires only while every task waits."""
    selector = loop._selector  # type: ignore[attr-defined]
    real_select = selector.select

    def select(timeout: float | None = None) -> object:
        if timeout is not None:
            clock.advance(max(0.0, timeout))
            timeout = 0
        return real_select(timeout)

    loop.time = clock.monotonic  # type: ignore[method-assign]
    selector.select = select
    try:
        yield clock
    finally:
        del loop.time
        del selector.select


def needs_function_loop(request: pytest.FixtureRequest) -> None:
    """Fails the case unless it is a coroutine function under
    `pytest.mark.asyncio(loop_scope="function")`, in the name of the fixture `request` is for:
    the first line of a fixture that runs the case's own loop on a manual clock (`idle_time`).
    On the session loop, or in a plain function under that mark, the fixture's loop is not
    the one the case waits on: the clock never moves there, and a wait for a timer or for a
    deadline read from it never ends."""
    marker = request.node.get_closest_marker("asyncio")
    if marker is None or marker.kwargs.get("loop_scope") != "function":
        pytest.fail(f"{request.fixturename} needs pytest.mark.asyncio(loop_scope='function')")
    if not pytest_asyncio.is_async_test(request.node):
        pytest.fail(
            f"{request.fixturename} needs an async test function, not a plain one under the mark"
        )
