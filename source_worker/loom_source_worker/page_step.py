"""A listing page that fails is asked again smaller before the listing ends on it.

An upstream that times out, answers a server error or sends more than a call may hold on
a page of large entries can still serve a smaller page. `call_stepping` asks such a page
again up to the claim's number of times (`PageStep.retries`), each at half the size
before and never below the claim's floor (`PageStep.floor`), with a growing pause
between tries. A page still failing raises the last error as it came, so the turn ends
the listing there as it does for any failed page. Any other failure, such as a refusal
or a rate limit, raises at once: a smaller page does not answer it. So does a try the
turn's pace would start only past the step's deadline (`sync_types.StepSpent`): it sent
nothing, and the turn reads it as its time spent. No try starts at or past the step's
deadline. A page read in parts goes on from the tries its earlier parts spent (`tries`),
so the retries and the pauses bound the whole page.

Every try is the caller's own call, so it waits for the turn's share of its upstream
budget as any call does (`sync_types.CallsPerStep`). The share never refuses a try: it
holds the try until its next step, and at the turn's deadline it ends the turn, not the
page. Only the upstream's own rate limit answers `rate_limited`, which is never stepped.

The server pages its own source listings the same way (`server/clients/page_step.py`);
the worker holds its copy, and a unit test runs both over one table of sizes and pauses.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from .sync_types import ReaderCode, ReaderError, StepSpent

log = logging.getLogger(__name__)

# The longest pause between two tries; the pauses run 1, 2, 4, 8, then 16 s.
MAX_PAUSE_S: Final = 16
# The failures a smaller page may answer: no answer in time, an upstream error, and an
# answer larger than a call may hold.
STEP_CODES: Final[frozenset[ReaderCode]] = frozenset(
    {"upstream_unavailable", "timeout", "too_large"}
)
# The bounds of the claim's two values, as the server's settings bound them.
_FLOOR_MAX: Final = 100
_RETRIES_MAX: Final = 10


@dataclass(frozen=True, slots=True)
class PageStep:
    """How a failing page is asked again: never below `floor` entries, and `retries`
    times at most after the first failure. The default asks no page again."""

    floor: int = 1
    retries: int = 0

    @classmethod
    def from_claim(cls, source: Mapping[str, Any]) -> PageStep:
        """The step a claimed source names (`page_size_floor`, `page_retries`); the
        default for a claim without them, from a server that sends neither, or with a
        value out of their bounds."""
        floor, retries = source.get("page_size_floor"), source.get("page_retries")
        if type(floor) is not int or type(retries) is not int:
            return cls()
        if not (1 <= floor <= _FLOOR_MAX and 0 <= retries <= _RETRIES_MAX):
            return cls()
        return cls(floor, retries)


# A page asked once: the step of a reader whose turn names none.
NO_STEP: Final = PageStep()


def smaller(size: int, floor: int) -> int:
    """The size a page is asked at after a failure at `size`: half of it, never below
    `floor`; a page at or below the floor is asked at the same size."""
    return max(floor, size // 2) if size > floor else size


def pause_s(tries: int) -> int:
    """The pause before the next try after `tries` tries asked again: 1 s, doubling up to
    MAX_PAUSE_S."""
    return min(1 << tries, MAX_PAUSE_S)


async def call_stepping[T](
    call: Callable[[int], Awaitable[T]],
    *,
    size: int,
    step: PageStep,
    deadline: float,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    resizable: bool = True,
    tries: int = 0,
) -> tuple[T, int, int]:
    """`call(size)`'s answer, the size it answered at and the page's retries so far: the
    `tries` its earlier parts spent and this call's. A `ReaderError` whose code is in
    STEP_CODES is asked again while the page has retries left of `step.retries`, each at
    the next smaller size, after the pause `pause_s` gives; a page whose position fixes
    its size (not `resizable`) is asked again at the same size. The last error raises
    when the retries are spent or the next try would start at or past `deadline` (on
    `clock`). Any other failure raises as it is, `StepSpent` included."""
    current = size
    while True:
        try:
            return await call(current), current, tries
        except ReaderError as e:
            wait = pause_s(tries)
            if e.code not in STEP_CODES or isinstance(e, StepSpent):
                raise
            if tries >= step.retries or clock() + wait >= deadline:
                # Only a page asked again is stuck: one asked once had no retry to spend,
                # or the deadline cut its first try.
                if tries:
                    log.warning(
                        "listing page stuck: code=%s size=%d tries=%d", e.code, current, tries + 1
                    )
                raise
            tries += 1
            if resizable:
                current = smaller(current, step.floor)
            log.info("listing page asked again: code=%s size=%d", e.code, current)
        await sleep(wait)
