"""Name a pass that holds the workers' event loop long enough to cut a lease renewal.

Under the Postgres authority the workers lease renews on the serving loop, each call cut at
T/12 with its wait for the loop included (`leader.row_call_timeout_s`). A workers pod runs
its passes on that loop, so a step that holds it that long at two renewals lapses the lease,
and every worker stops. `watch` starts a thread that posts a beat to the loop every quarter
of that bound and reads a beat still pending after three quarters of it as a hold: a beat
goes out within a quarter of the bound after any hold starts, so the first beat posted
during a hold as long as the bound waits at least three quarters of it.

The thread writes the hold to the pass the running task belongs to (`PassContext.loop_hold_s`
and `loop_hold_at`; a task the pass started shares its context), takes the loop thread's
stack once, and when the beat runs logs one WARNING naming the task, its pass and that
stack. A hold the thread finds only once it is over (a step that keeps the GIL stops the
thread too) is logged with no stack. Every hold is kept for `may_have_held`. The supervisor
reads both when a lapsed lease cuts a pass (`supervisor._record_cancelled`).
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from dataclasses import dataclass
from types import FrameType

from server.workers import pass_context

log = logging.getLogger(__name__)

THREAD_NAME = "workers-loop-hold"
# not a setting: the outer frames name the pass, the inner ones the step that holds the loop
_STACK_FRAMES = 24
_OUTER_FRAMES = 8
# The frame an asyncio loop runs each callback in: the frames that call it are the loop's
# own. uvloop runs callbacks in no Python frame.
_HANDLE_RUN = asyncio.events.Handle._run.__code__

# The stop event of this process's watch; None before one starts.
_watching: threading.Event | None = None
# When (monotonic) the latest hold ended or was last seen; None before the first.
_held_at: float | None = None


class LoopHeld(Exception):
    """The error on the row of a pass a lapsed lease cut after it held the event loop."""


def watch(loop: asyncio.AbstractEventLoop, bound_s: float) -> threading.Event:
    """Watch `loop`, from whose thread this is called, for holds that can cut a call bounded
    at `bound_s`, on a daemon thread until the returned event is set."""
    global _watching
    stop = threading.Event()
    _watching = stop
    threading.Thread(
        target=_watch,
        args=(loop, threading.get_ident(), bound_s, stop),
        name=THREAD_NAME,
        daemon=True,
    ).start()
    return stop


def may_have_held(seconds: float) -> bool:
    """Whether a step may have held the loop long enough to cut a renewal within the last
    `seconds`: the watch saw such a hold, or no watch ran to tell, as under ClickHouse-only,
    where a step that keeps the GIL starves the Keeper renewal thread. A watch that ended
    (`leader.keep_lease`'s end, where a shutdown's lapse is judged) still answers for the
    holds it saw: only those before its end count, and it saw them."""
    if _watching is None:
        return True
    at = _held_at
    return at is not None and time.monotonic() - at <= seconds


def hold_before_cut(ctx: pass_context.PassContext, seconds: float) -> LoopHeld | None:
    """The error of a pass whose latest hold ended within the last `seconds`, else None."""
    at = ctx.loop_hold_at
    if at is None or time.monotonic() - at > seconds:
        return None
    return LoopHeld(
        f"the pass held the event loop for at least {ctx.loop_hold_s:.1f}s "
        "before a lapsed lease cut it"
    )


@dataclass
class _Beat:
    """A callback posted to the loop: when it was posted, and when it ran."""

    posted: float
    ran: float | None = None

    def run(self) -> None:
        self.ran = time.monotonic()


def _post_beat(loop: asyncio.AbstractEventLoop) -> _Beat:
    beat = _Beat(time.monotonic())
    loop.call_soon_threadsafe(beat.run)
    return beat


@dataclass
class _Hold:
    """A hold seen while it lasts: what held the loop, its pass, and the stack taken once."""

    who: str
    ctx: pass_context.PassContext | None
    stack: str


def _watch(
    loop: asyncio.AbstractEventLoop, thread: int, bound_s: float, stop: threading.Event
) -> None:
    period = bound_s / 4
    late = bound_s - period
    hold: _Hold | None = None
    try:
        beat = _post_beat(loop)
        woke = beat.posted
        while not stop.wait(period):
            now = time.monotonic()
            stalled, woke = now - woke - period, now
            if hold is None and stalled >= late:
                # This thread was held too (a step kept the GIL, or the process paused): the
                # hold is over, its task and stack are gone, and the beat may predate it.
                _note_hold(None, stalled, now)
                _log_hold(None, stalled, bound_s)
                beat = _post_beat(loop)
                continue
            if beat.ran is None:
                if now - beat.posted >= late:
                    hold = hold or _inspect_hold(loop, thread)
                    _note_hold(hold.ctx, now - beat.posted, now)
                continue
            held_s = beat.ran - beat.posted
            if held_s >= late:
                _note_hold(hold.ctx if hold is not None else None, held_s, beat.ran)
                _log_hold(hold, held_s, bound_s)
            hold = None
            beat = _post_beat(loop)
    except RuntimeError:  # the loop closed
        return


def _note_hold(ctx: pass_context.PassContext | None, held_s: float, at: float) -> None:
    """Keep a hold for `may_have_held`, and on the pass it is written to."""
    global _held_at
    _held_at = at
    if ctx is not None:
        ctx.loop_hold_s = held_s
        ctx.loop_hold_at = at


def _log_hold(hold: _Hold | None, held_s: float, bound_s: float) -> None:
    if hold is None:
        log.warning(
            "the event loop was held for at least %.1fs; a lease renewal waits %.2gs for it. "
            "The hold was over before the watch saw it (a step that keeps the GIL stops the "
            "watch's thread too), so it names no task and no stack",
            held_s,
            bound_s,
        )
        return
    # A private pass logs nothing: its work stays out of shared diagnostics.
    if hold.ctx is not None and hold.ctx.private_work:
        return
    log.warning(
        "%s held the event loop for at least %.1fs; a lease renewal waits %.2gs for it: %s",
        hold.who,
        held_s,
        bound_s,
        hold.stack or "no stack",
    )


def _inspect_hold(loop: asyncio.AbstractEventLoop, thread: int) -> _Hold:
    """The task that holds `loop`, its pass, and the loop thread's stack."""
    task = asyncio.current_task(loop)
    ctx = pass_context.of(task.get_context()) if task is not None else None
    top = getattr(task.get_coro(), "cr_frame", None) if task is not None else None
    if task is None:
        who = "a callback outside any task"
    elif ctx is None:
        who = f"task {task.get_name()}"
    else:
        # The task name tells a pass's own task from one it started that outlived it.
        who = f"worker {ctx.worker} (task {task.get_name()})"
    return _Hold(who, ctx, _stack(sys._current_frames().get(thread), top))


def _stack(frame: FrameType | None, top: FrameType | None) -> str:
    """`path:line function` of each frame of the loop's running callback, outermost first:
    up to `top`, the running task's outermost coroutine frame, else up to the loop's
    `Handle._run`. A stack longer than `_STACK_FRAMES` keeps its `_OUTER_FRAMES` outermost
    frames and the innermost rest, around a marker of how many it leaves out."""
    out: list[str] = []
    while frame is not None and frame.f_code is not _HANDLE_RUN:
        code = frame.f_code
        out.append(f"{code.co_filename}:{frame.f_lineno} {code.co_qualname}")
        if frame is top:
            break
        frame = frame.f_back
    out.reverse()
    if len(out) > _STACK_FRAMES:
        inner = _STACK_FRAMES - _OUTER_FRAMES
        out = [*out[:_OUTER_FRAMES], f"... {len(out) - _STACK_FRAMES} frames", *out[-inner:]]
    return " -> ".join(out)
