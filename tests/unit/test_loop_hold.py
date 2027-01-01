"""A step that holds the workers' event loop long enough to cut a lease renewal is named:
the watch writes the hold to the pass the holding task belongs to, logs one WARNING with the
task, its pass and the loop thread's stack, and keeps every hold, one it finds only once it
is over included, for the cut that follows it."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.workers import loop_hold, pass_context

BOUND = 0.05


@pytest.fixture(autouse=True)
def _no_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop_hold, "_watching", None)
    monkeypatch.setattr(loop_hold, "_held_at", None)


@pytest.fixture
async def watched() -> AsyncIterator[None]:
    """The running loop watched at BOUND, its first beats run; the watch ends with the
    test."""
    stop = loop_hold.watch(asyncio.get_running_loop(), BOUND)
    await asyncio.sleep(2 * BOUND)
    yield
    stop.set()


async def _until(cond: Callable[[], bool]) -> None:
    for _ in range(400):
        if cond():
            return
        await asyncio.sleep(0.005)
    assert cond()


def _holds(caplog: pytest.LogCaptureFixture, who: str) -> list[str]:
    """The hold WARNINGs that name `who`: a busy host can hold the loop elsewhere too."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == loop_hold.__name__
        and r.levelno == logging.WARNING
        and r.getMessage().startswith(who)
        and " held the event loop " in r.getMessage()
    ]


def _frames(line: str) -> list[str]:
    return line.split("for it: ", 1)[1].split(" -> ")


def _sleep_on_the_loop() -> None:
    time.sleep(0.3)  # the step under test holds the event loop


async def _holder() -> None:
    _sleep_on_the_loop()


async def _pass_that_holds(worker: str, *, in_a_child: bool) -> pass_context.PassContext:
    ctx = pass_context.begin(worker)
    if in_a_child:
        await asyncio.gather(_holder())
    else:
        await _holder()
    return ctx


@pytest.mark.parametrize("in_a_child", [False, True], ids=["its-task", "a-task-it-started"])
async def test_a_pass_that_holds_the_loop_is_named_with_its_hold_and_stack(
    watched: None, caplog: pytest.LogCaptureFixture, in_a_child: bool
) -> None:
    """Fails when a hold past the bound is not written to the pass whose task, or a task it
    started, held the loop, when its WARNING does not name the worker, the task, the hold
    and the step that held the loop, or when the stack carries the loop's own frames."""
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)
    ended = time.monotonic()
    ctx = await asyncio.create_task(
        _pass_that_holds("holder", in_a_child=in_a_child), name="the-pass"
    )
    await _until(lambda: bool(_holds(caplog, "worker holder (task ")))
    assert ctx.loop_hold_s > BOUND
    assert ctx.loop_hold_at is not None and ctx.loop_hold_at >= ended
    (line,) = _holds(caplog, "worker holder (task ")
    # A task the pass started has a name of its own.
    assert line.startswith("worker holder (task the-pass) ") == (not in_a_child)
    frames = _frames(line)
    assert frames[0].endswith("_holder" if in_a_child else "_pass_that_holds")
    assert frames[-1].endswith("_sleep_on_the_loop")
    assert loop_hold.may_have_held(1.0)


async def _deep(depth: int) -> None:
    if depth:
        await _deep(depth - 1)
    else:
        _sleep_on_the_loop()


async def _deep_pass() -> None:
    pass_context.begin("deep")
    await _deep(40)


# A server process runs uvloop when `LOOM_UVICORN_LOOP` is `uvloop` or `auto`.
@pytest.mark.parametrize("kind", ["asyncio", "uvloop"])
def test_a_deep_stack_keeps_both_ends_around_a_marker(
    caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """Fails when a stack past the cap drops the step that held the loop or the frames that
    name the pass, or leaves them out without saying so; under uvloop, which runs a task in
    no Python frame, also when the stack starts at the thread's own frames."""
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)

    async def case() -> None:
        stop = loop_hold.watch(asyncio.get_running_loop(), BOUND)
        try:
            await asyncio.sleep(2 * BOUND)
            await asyncio.create_task(_deep_pass())
            await _until(lambda: bool(_holds(caplog, "worker deep (task ")))
        finally:
            stop.set()

    factory: Callable[[], asyncio.AbstractEventLoop] = asyncio.new_event_loop
    if kind == "uvloop":
        factory = pytest.importorskip("uvloop").new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(case())
    (line,) = _holds(caplog, "worker deep (task ")
    frames = _frames(line)
    assert len(frames) == 25
    assert frames[0].endswith("_deep_pass") and frames[-1].endswith("_sleep_on_the_loop")
    assert frames[8] == "... 19 frames"  # 43: the pass, 41 recursive calls and the step


async def test_a_hold_outside_any_pass_names_the_task_and_is_kept(
    watched: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a hold no pass is named for touches a pass, names no task, or is not
    kept for the cut that follows it."""
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)
    done = asyncio.Event()

    async def _waiting_pass() -> pass_context.PassContext:
        ctx = pass_context.begin("bystander")
        await done.wait()
        return ctx

    bystander = asyncio.create_task(_waiting_pass())
    await asyncio.create_task(_holder(), name="request-handler")
    await _until(lambda: bool(_holds(caplog, "task request-handler")))
    done.set()
    ctx = await bystander
    assert loop_hold.may_have_held(1.0)
    assert (ctx.loop_hold_s, ctx.loop_hold_at) == (0.0, None)


async def test_a_private_pass_that_holds_the_loop_logs_nothing(
    watched: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)

    async def _private() -> pass_context.PassContext:
        ctx = pass_context.begin("private")
        ctx.private_work = True
        _sleep_on_the_loop()
        return ctx

    ctx = await asyncio.create_task(_private())
    await asyncio.sleep(4 * BOUND)  # the watch's report, had it one, is past
    assert ctx.loop_hold_s > BOUND and _holds(caplog, "worker private") == []


def _watch_threads() -> int:
    return sum(t.name == loop_hold.THREAD_NAME for t in threading.enumerate())


async def test_a_loop_that_keeps_its_beat_logs_nothing_and_the_event_ends_the_watch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a steady loop is read as held, or when the event leaves the thread
    running. With no watch nothing rules a hold out; a watch that ended still answers for
    the holds it saw, and this one saw none."""
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)

    async def _steady() -> pass_context.PassContext:
        ctx = pass_context.begin("steady")
        for _ in range(10):
            await asyncio.sleep(0.05)
        return ctx

    assert loop_hold.may_have_held(1.0)
    before = _watch_threads()
    # A wider bound than the other cases: a busy host's pauses stay under it.
    stop = loop_hold.watch(asyncio.get_running_loop(), 1.0)
    ctx = await asyncio.create_task(_steady())
    assert _watch_threads() == before + 1
    assert not loop_hold.may_have_held(1.0)
    stop.set()
    await _until(lambda: _watch_threads() == before)
    assert _holds(caplog, "worker steady") == [] and ctx.loop_hold_at is None
    assert not loop_hold.may_have_held(1.0)


async def test_a_hold_the_watch_saw_answers_after_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shutdown judges a lapse where the watch ends, so only the holds before its end
    count. Fails when a hold the watch saw stops answering once it ends, or when an ended
    watch answers for a window the hold is not in."""
    before = _watch_threads()
    stop = loop_hold.watch(asyncio.get_running_loop(), BOUND)
    await asyncio.sleep(2 * BOUND)
    await asyncio.create_task(_holder())  # holds the loop 6 * BOUND
    await _until(lambda: loop_hold._held_at is not None)
    stop.set()
    await _until(lambda: _watch_threads() == before)
    assert loop_hold.may_have_held(1.0)
    later = time.monotonic() + 2.0
    monkeypatch.setattr(loop_hold, "time", SimpleNamespace(monotonic=lambda: later))
    assert not loop_hold.may_have_held(1.0)


def test_a_cut_reads_the_hold_only_within_its_window() -> None:
    ctx = pass_context.PassContext(worker="w")
    assert loop_hold.hold_before_cut(ctx, 15.0) is None
    ctx.loop_hold_s, ctx.loop_hold_at = 3.04, time.monotonic() - 10.0
    held = loop_hold.hold_before_cut(ctx, 15.0)
    assert isinstance(held, loop_hold.LoopHeld)
    assert (
        str(held) == "the pass held the event loop for at least 3.0s before a lapsed lease cut it"
    )
    ctx.loop_hold_at = time.monotonic() - 16.0
    assert loop_hold.hold_before_cut(ctx, 15.0) is None


class _Scripted:
    """The loop, the clock and the stop event `_watch` sees, run in the test's thread on a
    clock of its own. The loop is held over each (start, end) of `holds`; with `starved` the
    watch's thread cannot run during a hold either, as when the step keeps the GIL."""

    def __init__(self, holds: list[tuple[float, float]], *, starved: bool = False) -> None:
        self.now = 0.0
        self.holds = holds
        self.starved = starved
        self.until = max(end for _, end in holds) + 2.0
        self.posted: list[tuple[float, Callable[[], None]]] = []

    def monotonic(self) -> float:
        return self.now

    def call_soon_threadsafe(self, callback: Callable[[], None]) -> None:
        self.posted.append((self.now, callback))

    def free_at(self, at: float) -> float:
        """The first moment from `at` on when the loop is not held."""
        for start, end in self.holds:
            if start <= at < end:
                return end
        return at

    def wait(self, timeout: float) -> bool:
        wake = self.now + timeout
        if self.starved:
            wake = self.free_at(wake)
        for posted, callback in list(self.posted):
            if (ran := self.free_at(posted)) <= wake:
                self.now = ran
                callback()
                self.posted.remove((posted, callback))
        self.now = wake
        return wake >= self.until


def _run_scripted(monkeypatch: pytest.MonkeyPatch, script: _Scripted) -> None:
    monkeypatch.setattr(loop_hold, "time", SimpleNamespace(monotonic=script.monotonic))
    fake: Any = script
    loop_hold._watch(fake, 0, 1.0, fake)


# A bound of 1 s on the script's clock: a beat every 0.25 s, a hold seen at 0.75 s.
@pytest.mark.parametrize("start", [2.0, 2.05, 2.1, 2.15, 2.2, 2.249])
def test_a_hold_as_long_as_the_bound_is_seen_whatever_its_phase(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, start: float
) -> None:
    """A renewal sent as a hold of the bound starts is cut. Fails when the watch misses such
    a hold for any phase of its beats: a cut that follows it would then keep no bound."""
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)
    script = _Scripted([(start, start + 1.0)])
    _run_scripted(monkeypatch, script)
    assert len(_holds(caplog, "a callback outside any task")) == 1
    assert loop_hold._held_at == pytest.approx(start + 1.0)


def test_a_hold_short_of_three_quarters_of_the_bound_is_not_one(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)
    _run_scripted(monkeypatch, _Scripted([(2.0, 2.7)]))
    assert loop_hold._held_at is None
    assert [r for r in caplog.records if r.name == loop_hold.__name__] == []


@pytest.mark.parametrize("start", [2.0, 2.1, 2.2])
def test_a_hold_that_keeps_the_watch_from_running_is_kept_without_a_stack(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, start: float
) -> None:
    """A step that keeps the GIL stops the watch's thread too, so no beat is posted during
    it. Fails when such a hold of 1.2 times the bound is recorded nowhere, or is named for
    whatever runs once it is over."""
    caplog.set_level(logging.WARNING, logger=loop_hold.__name__)
    _run_scripted(monkeypatch, _Scripted([(start, start + 1.2)], starved=True))
    (record,) = [r for r in caplog.records if r.name == loop_hold.__name__]
    assert record.getMessage().startswith("the event loop was held for at least ")
    assert "names no task and no stack" in record.getMessage()
    assert loop_hold._held_at == pytest.approx(start + 1.2)
