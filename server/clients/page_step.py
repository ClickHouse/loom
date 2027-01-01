"""A listing page that fails is asked again smaller before its listing is declared stuck.

A page a server error, a missing answer or a body that is not JSON kept from being read may
answer when asked for fewer entries: an upstream that times out on a page of large entries
can still serve a smaller one. `fetch_stepping` asks the page again up to the operator's
number of times (`knowledge_page_retries`), each at half the size before and never below the
floor (`knowledge_page_size_floor`), with a growing pause between tries. A page still
failing raises `PageStuck`, which says where, at which size, after how many tries and with
which last status, and holds no response text; the caller keeps what it read before the
page. Which failures are worth a smaller try is the client's to say (`transient`): a
refusal, a rate limit or a bound passed is not, and raises at once. A caller with a deadline
gives it (`StepPolicy.until`): no try starts past it, so the steps never outlast the work
around them, and the page is stuck there with the tries it had.

Every try goes through the caller's `fetch`, so it draws from the upstream budget as any
request does; a budget that refuses one raises the client's rate-limit error, which no
client counts as transient.

The source worker keeps a copy (`source_worker/loom_source_worker/page_step.py`), and
`tests/unit/test_page_step_copies.py` holds the two to the same sizes and pauses.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from server.settings import settings

# not a setting: the longest pause between two tries; the pauses run 1, 2, 4, 8, then 16 s
MAX_PAUSE_S = 16
# The wait and the clock `StepPolicy.until` is read on (time.monotonic()); a test replaces both.
_sleep = asyncio.sleep
_clock = time.monotonic


@dataclass(frozen=True, slots=True)
class StepPolicy:
    """How a failing page is asked again: never below `floor` entries, `retries` times at
    most after the first failure, and never by a try that would start past `until`
    (time.monotonic())."""

    floor: int
    retries: int
    until: float = math.inf


# A failing page is stuck at once: for a caller that answers a request within its bound.
ONCE = StepPolicy(floor=1, retries=0)


def policy_from_settings(*, until: float = math.inf) -> StepPolicy:
    """The operator's step-down, read at each call (both settings are live), with no try
    starting past `until`: a caller that asks for a policy before each page takes a change
    from its next page."""
    return StepPolicy(
        settings.knowledge_page_size_floor, settings.knowledge_page_retries, until=until
    )


def reason_of(status: int) -> str:
    """A last status as a reason names it: `http_<status>` for an error status,
    `bad_answer` for a success whose body could not be read (one that is not JSON), and
    `unreachable` for none."""
    if not status:
        return "unreachable"
    return "bad_answer" if status < 300 else f"http_{status}"


class PageStuck(RuntimeError):
    """A listing page that kept failing: where (`position`), the size it failed at last, how
    many times it was asked and its last HTTP status (0 when no answer came back). It holds
    no response text."""

    def __init__(self, position: str, size: int, tries: int, status: int) -> None:
        super().__init__(f"{position} at size {size} after {tries} tries ({reason_of(status)})")
        self.position = position
        self.size = size
        self.tries = tries
        self.status = status


async def fetch_stepping[T](
    fetch: Callable[[int], Awaitable[T]],
    *,
    size: int,
    policy: StepPolicy,
    position: str,
    transient: Callable[[BaseException], bool],
) -> tuple[T, int]:
    """`fetch(size)`'s page and the size it answered at. A failure `transient` accepts is
    asked again `policy.retries` times at most, each at half the size before, never below
    `policy.floor` (a page at the floor is asked at the same size), after a pause of 1 s
    doubling up to MAX_PAUSE_S; one still failing, or whose next try would start past
    `policy.until`, raises PageStuck. With size 100, floor 1 and 6 retries the sizes run
    100, 50, 25, 12, 6, 3, 1. Any other failure raises as it is."""
    tries, current = 0, size
    while True:
        try:
            return await fetch(current), current
        except Exception as e:
            if not transient(e):
                raise
            pause = min(2**tries, MAX_PAUSE_S)
            if tries >= policy.retries or _clock() + pause > policy.until:
                status = getattr(e, "status", 0)
                raise PageStuck(
                    position, current, tries + 1, status if type(status) is int else 0
                ) from None
        tries += 1
        if current > policy.floor:
            current = max(policy.floor, current // 2)
        await _sleep(pause)


__all__ = [
    "MAX_PAUSE_S",
    "ONCE",
    "PageStuck",
    "StepPolicy",
    "fetch_stepping",
    "policy_from_settings",
    "reason_of",
]
