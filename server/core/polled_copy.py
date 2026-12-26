"""One process's copy of a small table that every call reads, refreshed when a call finds it due.

The copy reads the whole table when a read is due: `refresh_s` after the last read ended,
or at once after a change made in this process (`note_change`). `get` answers None when the
copy is older than `max_stale_s` or was never read: a security check refuses then, and a
best-effort reader such as the memory webhook registry treats it as empty.

The read belongs to the process, not to the call that finds it due. It is one task at a
time, started in an empty context (`server.core.background.detached_task`): no call's
deadline, cancellation, query tag, quota key or private work reaches it, and its
statements keep their own deadlines. A call that finds a read due starts it, or finds the
one running, and then the copy in hand decides how long the call waits:

- The copy cannot answer the call (it was never read, it is older than `max_stale_s`, or a
  change made here waits). The call waits for the read. If a read is still due when that
  one ends, because a change was made here after it began, the call waits for the next
  one too.
- The copy can answer, and the call started the read. The call waits for the read at most
  `STAND_IN_WAIT_S` and is then served the copy in hand while the read goes on. If the
  copy can no longer answer by then, the call waits as in the first case.
- The copy can answer, and a read was already running. The call is served the copy in
  hand at once.

A store that answers slowly, or not at all, costs one call per read `STAND_IN_WAIT_S`.
The bound delays no change: a change made in another process is served here once the
first read that began after it has ended, and that read begins `refresh_s` after the one
before it ended, however long either takes. A read that fails is logged, and the next one
is due `refresh_s` after it ended.

A call that is cancelled, or served before the read ends, leaves the read running. The
read ends by itself, on its answer or at its statements' deadlines, and then writes the
copy and the time of the next read. Until then no call starts a second one.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable

from server.core.background import detached_task

# How long the call that starts a read waits for it while the copy in hand can answer.
# The wait serves a call in a quiet process a copy about `refresh_s` old while the store
# answers, not one up to `max_stale_s` old. The read of an org's namespace classifications
# counts it from the read's start for every call (`namespace_classification._young`).
# not a setting: it bounds one call's wait and delays no change, since the read keeps
# its statements' own deadlines
STAND_IN_WAIT_S = 5.0


class PolledCopy[T]:
    def __init__(self, name: str, read: Callable[[], Awaitable[T]], log: logging.Logger) -> None:
        self._name = name
        # The query tag of its reads. One word: the text after a space in a tag is read
        # as a request id.
        self._tag = "polled_copy." + re.sub(r"\W+", "_", name).lower()
        self._read = read
        self._log = log
        self._value: T | None = None
        # When the copy was read (monotonic, from the start of its query; None =
        # never) and when the next read is due.
        # _changes counts changes made here; _changes_read is its value when the
        # last finished read (failed or not) began.
        self._read_at: float | None = None
        self._next_read = 0.0
        self._changes = 0
        self._changes_read = 0
        # The last read started, held here because the event loop keeps only a weak
        # reference to a task.
        self._reading: asyncio.Task[None] | None = None

    def _fresh(self, now: float, max_stale_s: float) -> bool:
        return self._read_at is not None and now - self._read_at <= max_stale_s

    def _change_waiting(self) -> bool:
        return self._changes != self._changes_read

    def _due(self, now: float) -> bool:
        return now >= self._next_read or self._change_waiting()

    def _answers(self, now: float, max_stale_s: float) -> bool:
        """Whether the copy in hand can answer a call while a read is due."""
        return self._fresh(now, max_stale_s) and not self._change_waiting()

    def _running(self) -> asyncio.Task[None] | None:
        reading = self._reading
        return None if reading is None or reading.done() else reading

    def _start(self, refresh_s: float) -> asyncio.Task[None]:
        # Shared by every call: no call's context, so no call's deadline or cancellation.
        self._reading = detached_task(self._refresh(refresh_s), name=f"polled-copy:{self._name}")
        return self._reading

    async def get(self, *, refresh_s: float, max_stale_s: float) -> T | None:
        """The copy, after the wait the module docstring gives a call that finds a read
        due; None when the copy is older than `max_stale_s`, counted from the start of
        the read that brought it (or it was never read)."""
        now = time.monotonic()
        if self._due(now):
            if not self._answers(now, max_stale_s):
                await self._wait_for_read(refresh_s)
            elif self._running() is None:
                # `wait` leaves the read running at the timeout and when this call is
                # cancelled.
                ended, _ = await asyncio.wait({self._start(refresh_s)}, timeout=STAND_IN_WAIT_S)
                if not ended and not self._answers(time.monotonic(), max_stale_s):
                    await self._wait_for_read(refresh_s)
        if not self._fresh(time.monotonic(), max_stale_s):
            return None
        return self._value

    async def _wait_for_read(self, refresh_s: float) -> None:
        """Wait for the read running, then for one more if a read is still due: the first
        may have begun before a change made here. A cancelled call leaves both running."""
        reading = self._running()
        if reading is not None:
            await asyncio.wait({reading})
        if self._due(time.monotonic()):  # the read we waited for may have done it
            await asyncio.wait({self._running() or self._start(refresh_s)})

    async def _refresh(self, refresh_s: float) -> None:
        from server.core.ch import set_query_tag

        set_query_tag(self._tag)
        started = time.monotonic()
        changes = self._changes
        try:
            value = await self._read()
        except Exception as e:  # noqa: BLE001 — a failed read fails no call; the copy's age decides what is served
            self._log.warning("%s: read failed (%s)", self._name, e)
        else:
            self._value = value
            self._read_at = started
        # Reached by a failed read too, so waiters do not each read in turn; a cancelled
        # read skips it, so the next call reads.
        self._changes_read = changes
        self._next_read = time.monotonic() + refresh_s

    def in_hand(self) -> T | None:
        """The copy the last read brought, however old; None before the first read."""
        return self._value

    def note_change(self) -> None:
        """A change was made here: the next call reads, and calls during a read
        wait for it."""
        self._changes += 1

    def _reset_for_tests(
        self, value: T | None, *, read_age_s: float | None, due_in_s: float
    ) -> None:
        """The copy `value`, read `read_age_s` ago (None: never read), with the
        next read due `due_in_s` from now (0: due now) and no read running. A read
        under way is forgotten, and cancelled unless its event loop is closed: a
        test's event loop is not the last one's."""
        now = time.monotonic()
        self._value = value
        self._read_at = None if read_age_s is None else now - read_age_s
        self._next_read = now + due_in_s
        self._changes = self._changes_read = 0
        reading, self._reading = self._reading, None
        if reading is not None and not reading.get_loop().is_closed():
            reading.cancel()
