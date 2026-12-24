"""One process's copy of a small table that every call reads, refreshed when a call finds it due.

The copy reads the whole table when a read is due: `refresh_s` after the last read ended,
or at once after a change made in this process (`note_change`). While a read runs, a call is
served the copy in hand if that copy is young enough and no change made here waits;
otherwise it waits for the read. `get` answers None when the copy is older than
`max_stale_s` or was never read: a security check refuses then, and a best-effort reader
such as the memory webhook registry treats it as empty.

The call that finds a read due waits for it. The copy in hand may stand in for that read
when it holds every change made here, `max_stale_s` is finite, and the copy is still
inside `max_stale_s` once the read after this one is due. The read's ClickHouse
statements then run under `STAND_IN_READ_S` (`stand_in_deadline`), and a read cut there is
a failed read: the copy is served, and the next read is due `refresh_s` later, or when the
copy lapses if that is sooner. Any other read keeps its statements' own deadlines. So the
last read before a copy lapses has the full one, and so has every read of a copy with no
stale bound, which has no such last read.

A ClickHouse store that answers no read within `STAND_IN_READ_S` costs such a call that
long instead of the read class's deadline, and a change made in another process then
reaches this one with the last read before the copy lapses. A read from Postgres keeps
that client's statement timeout: the scope reaches ClickHouse statements only.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext

from server.core.diagnostics import public_diagnostics

# The deadline of a ClickHouse statement of a read a copy in hand may stand in for.
# not a setting: the wait for an answer the call can do without; a read the call needs
# keeps its class's deadline (`ch_timeout_read_s`)
STAND_IN_READ_S = 5.0


def stand_in_deadline() -> AbstractContextManager[None]:
    """The statement deadline scope of a read whose caller is served a copy in hand if the
    read fails: `STAND_IN_READ_S`, or the scope the call is already in when that is
    shorter."""
    from server.core.ch import statement_timeout, statement_timeout_var

    outer = statement_timeout_var.get()
    return statement_timeout(min(outer, STAND_IN_READ_S) if outer > 0 else STAND_IN_READ_S)


class PolledCopy[T]:
    def __init__(self, name: str, read: Callable[[], Awaitable[T]], log: logging.Logger) -> None:
        self._name = name
        self._read = read
        self._log = log
        self._value: T | None = None
        # When the copy was read (monotonic, from the start of its query; None =
        # never) and when the next read is due.
        # _changes counts changes made here; _changes_read is its value when the
        # last finished read (failed or not) began, _changes_held its value when the
        # read that brought the copy began.
        self._read_at: float | None = None
        self._next_read = 0.0
        self._changes = 0
        self._changes_read = 0
        self._changes_held = 0
        self._warn_hidden = False
        self._lock = asyncio.Lock()

    def _fresh(self, now: float, max_stale_s: float) -> bool:
        return self._read_at is not None and now - self._read_at <= max_stale_s

    def _change_waiting(self) -> bool:
        return self._changes != self._changes_read

    def _may_stand_in(self, now: float, refresh_s: float, max_stale_s: float) -> bool:
        """Whether the copy in hand may stand in for a read that starts at `now`: it holds
        every change made here, one whose read failed included, and it is inside
        `max_stale_s` until the read after one cut at `STAND_IN_READ_S` is due. Never
        under an infinite `max_stale_s`: no read would then have the full deadline, and a
        store that answers after the short one would not refresh the copy."""
        return (
            self._changes == self._changes_held
            and math.isfinite(max_stale_s)
            and self._fresh(now + STAND_IN_READ_S + refresh_s, max_stale_s)
        )

    def _due(self, now: float) -> bool:
        return (
            now >= self._next_read
            or self._change_waiting()
            or (self._warn_hidden and public_diagnostics())
        )

    async def get(self, *, refresh_s: float, max_stale_s: float) -> T | None:
        """The copy, read first when a read is due (unless one is running and the
        copy in hand is fresh with no change waiting); None when the copy is older
        than `max_stale_s`, counted from the start of the read that brought it
        (or it was never read)."""
        now = time.monotonic()
        serve_in_hand = (
            self._lock.locked() and self._fresh(now, max_stale_s) and not self._change_waiting()
        )
        if self._due(now) and not serve_in_hand:
            async with self._lock:
                if self._due(time.monotonic()):  # the read we waited for may have done it
                    await self._refresh(refresh_s, max_stale_s)
        if not self._fresh(time.monotonic(), max_stale_s):
            return None
        return self._value

    async def _refresh(self, refresh_s: float, max_stale_s: float) -> None:
        started = time.monotonic()
        changes = self._changes
        short = self._may_stand_in(started, refresh_s, max_stale_s)
        try:
            with stand_in_deadline() if short else nullcontext():
                value = await self._read()
        except Exception as e:  # noqa: BLE001 — a failed read must not fail the call; the copy's age decides what is served
            self._log.warning("%s: read failed (%s)", self._name, e)
            # If the warning was suppressed, let the next public caller re-read once.
            self._warn_hidden = not public_diagnostics()
        else:
            self._value = value
            self._read_at = started
            self._changes_held = changes
            self._warn_hidden = False
        # Reached by a failed read too, so waiters do not each read in turn; a cancelled
        # read skips it, so the next call reads.
        self._changes_read = changes
        due = time.monotonic() + refresh_s
        if short and self._read_at is not None:
            # A cut read can end later than its deadline after it began (a wait for a
            # slot, a second attempt): the next read is due no later than the copy lapses.
            due = min(due, self._read_at + max_stale_s)
        self._next_read = due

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
        next read due `due_in_s` from now (0: due now); a fresh lock, since a
        test's event loop is not the last one's."""
        now = time.monotonic()
        self._value = value
        self._read_at = None if read_age_s is None else now - read_age_s
        self._next_read = now + due_in_s
        self._changes = self._changes_read = self._changes_held = 0
        self._warn_hidden = False
        self._lock = asyncio.Lock()
