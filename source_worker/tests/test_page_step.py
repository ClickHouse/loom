"""A failing listing page asked again smaller: the sizes, the pauses, the failures a
smaller page may answer, the deadline no try passes, and the step a claim names."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from loom_source_worker.page_step import (
    MAX_PAUSE_S,
    NO_STEP,
    STEP_CODES,
    PageStep,
    call_stepping,
    pause_s,
    smaller,
)
from loom_source_worker.sync_types import ReaderError, StepSpent

# A step of three retries down to a page of one.
_STEP = PageStep(1, 3)


class _Upstream:
    """A page that fails with `codes`, one a try, then answers the size it was asked
    at; with no code left it answers. `sizes` are the sizes it was asked at."""

    def __init__(self, *codes: str) -> None:
        self.codes = list(codes)
        self.sizes: list[int] = []

    async def __call__(self, size: int) -> str:
        self.sizes.append(size)
        if self.codes:
            raise ReaderError(self.codes.pop(0))
        return f"page of {size}"


class _Time:
    """The turn's clock and its wait: a wait moves the clock on at once."""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


async def _step(
    upstream: _Upstream,
    time: _Time,
    *,
    size: int = 8,
    step: PageStep = _STEP,
    deadline: float = 1_000.0,
    resizable: bool = True,
    tries: int = 0,
) -> tuple[str, int, int]:
    return await call_stepping(
        upstream,
        size=size,
        step=step,
        deadline=deadline,
        clock=time.clock,
        sleep=time.sleep,
        resizable=resizable,
        tries=tries,
    )


def test_a_size_halves_down_to_the_floor() -> None:
    sizes = [100]
    while len(sizes) < 8:
        sizes.append(smaller(sizes[-1], 1))
    assert sizes == [100, 50, 25, 12, 6, 3, 1, 1]
    assert [smaller(size, 12) for size in (100, 25, 24, 13, 12, 5)] == [50, 12, 12, 12, 12, 5]


def test_the_pauses_double_up_to_their_bound() -> None:
    assert [pause_s(tries) for tries in range(7)] == [1, 2, 4, 8, 16, 16, 16]
    assert pause_s(10) == MAX_PAUSE_S


async def test_a_page_that_answers_is_asked_once() -> None:
    upstream, time = _Upstream(), _Time()
    assert await _step(upstream, time) == ("page of 8", 8, 0)
    assert upstream.sizes == [8] and time.waits == []


@pytest.mark.parametrize("code", sorted(STEP_CODES))
async def test_a_failing_page_is_asked_again_smaller_after_a_pause(code: str) -> None:
    upstream, time = _Upstream(code, code), _Time()
    assert await _step(upstream, time) == ("page of 2", 2, 2)
    assert upstream.sizes == [8, 4, 2] and time.waits == [1, 2]


async def test_a_page_still_failing_raises_its_last_error() -> None:
    """Fails when a page is asked more than once past its retries, below its floor, or
    raises anything but the error its last try answered."""
    upstream, time = _Upstream(*["too_large"] * 9), _Time()
    with pytest.raises(ReaderError, match="^too_large$"):
        await _step(upstream, time, step=PageStep(floor=2, retries=4))
    assert upstream.sizes == [8, 4, 2, 2, 2] and time.waits == [1, 2, 4, 8]


@pytest.mark.parametrize(
    "code", ["rate_limited", "denied", "protocol", "reconnect_required", "not_found"]
)
async def test_a_failure_a_smaller_page_does_not_answer_raises_at_once(code: str) -> None:
    upstream, time = _Upstream(code), _Time()
    with pytest.raises(ReaderError, match=f"^{code}$"):
        await _step(upstream, time)
    assert upstream.sizes == [8] and time.waits == []


async def test_a_try_the_pace_did_not_send_raises_at_once() -> None:
    """Fails when a try the turn's pace would start only past the deadline is asked
    again: it sent nothing, its code is `timeout`, and the turn reads it as its time
    spent."""
    sizes: list[int] = []
    time = _Time()

    async def unsent(size: int) -> str:
        sizes.append(size)
        raise StepSpent(5.0, 30.0)

    with pytest.raises(StepSpent):
        await call_stepping(
            unsent, size=8, step=_STEP, deadline=1e9, clock=time.clock, sleep=time.sleep
        )
    assert sizes == [8] and time.waits == []


async def test_an_error_that_is_no_reader_error_raises_at_once() -> None:
    sizes: list[int] = []

    async def broken(size: int) -> str:
        sizes.append(size)
        raise ValueError("unreadable")

    with pytest.raises(ValueError, match="unreadable"):
        await call_stepping(broken, size=8, step=_STEP, deadline=1e9, clock=lambda: 0)
    assert sizes == [8]


@pytest.mark.parametrize(
    ("deadline", "tries", "stuck"),
    [
        (1.0, 1, []),
        (2.5, 2, ["listing page stuck: code=timeout size=4 tries=2"]),
        (3.0, 2, ["listing page stuck: code=timeout size=4 tries=2"]),
        (3.5, 3, ["listing page stuck: code=timeout size=2 tries=3"]),
    ],
)
async def test_no_try_starts_at_or_past_the_deadline(
    caplog: Any, deadline: float, tries: int, stuck: list[str]
) -> None:
    """Fails when a pause would end at or past the step's deadline and the page is
    still asked again: that try could not end before it. Also when a page the deadline
    cut at its first try is logged stuck: that is a turn's end, not a stuck page."""
    upstream, time = _Upstream(*["timeout"] * 5), _Time()
    with caplog.at_level(logging.WARNING, logger="loom_source_worker.page_step"):
        with pytest.raises(ReaderError, match="^timeout$"):
            await _step(upstream, time, deadline=deadline)
    assert len(upstream.sizes) == tries and time.now < deadline
    assert [record.getMessage() for record in caplog.records] == stuck


async def test_a_page_its_position_sizes_is_asked_again_at_that_size() -> None:
    upstream, time = _Upstream("upstream_unavailable", "timeout"), _Time()
    assert await _step(upstream, time, resizable=False) == ("page of 8", 8, 2)
    assert upstream.sizes == [8, 8, 8] and time.waits == [1, 2]


async def test_a_page_goes_on_from_the_tries_its_earlier_parts_spent(caplog: Any) -> None:
    """Fails when a part of a page starts its retries or its pauses again: the page's
    retries and pauses bound it whole, so a part after two retries has one left, waited
    after the third pause, and the next has none."""
    upstream, time = _Upstream("timeout"), _Time()
    assert await _step(upstream, time, tries=2) == ("page of 4", 4, 3)
    assert upstream.sizes == [8, 4] and time.waits == [4]
    upstream = _Upstream("timeout")
    # The part above logged its retry where a run keeps INFO records.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="loom_source_worker.page_step"):
        with pytest.raises(ReaderError, match="^timeout$"):
            await _step(upstream, time, tries=3)
    assert upstream.sizes == [8] and time.waits == [4]
    assert [record.getMessage() for record in caplog.records] == [
        "listing page stuck: code=timeout size=8 tries=4"
    ]


async def test_the_default_step_asks_a_failing_page_once(caplog: Any) -> None:
    upstream, time = _Upstream("upstream_unavailable"), _Time()
    with caplog.at_level(logging.INFO, logger="loom_source_worker.page_step"):
        with pytest.raises(ReaderError):
            await _step(upstream, time, step=NO_STEP)
    assert upstream.sizes == [8] and time.waits == []
    assert caplog.records == []


async def test_the_log_names_codes_sizes_and_tries_alone(caplog: Any) -> None:
    """Fails when a line holds more than codes, sizes and counts, or a retry's line names
    a size other than the one the retry is sent at."""
    upstream, time = _Upstream("timeout", "too_large", "timeout"), _Time()
    with caplog.at_level(logging.INFO, logger="loom_source_worker.page_step"):
        with pytest.raises(ReaderError):
            await _step(upstream, time, step=PageStep(1, 2))
    assert upstream.sizes == [8, 4, 2]
    assert [record.getMessage() for record in caplog.records] == [
        "listing page asked again: code=timeout size=4",
        "listing page asked again: code=too_large size=2",
        "listing page stuck: code=timeout size=2 tries=3",
    ]
    assert [record.levelno for record in caplog.records] == [
        logging.INFO,
        logging.INFO,
        logging.WARNING,
    ]


@pytest.mark.parametrize(
    ("source", "step"),
    [
        ({"page_size_floor": 5, "page_retries": 3}, PageStep(5, 3)),
        ({"page_size_floor": 1, "page_retries": 10}, PageStep(1, 10)),
        ({}, NO_STEP),
        ({"page_retries": 3}, NO_STEP),
        ({"page_size_floor": 0, "page_retries": 3}, NO_STEP),
        ({"page_size_floor": 5, "page_retries": 11}, NO_STEP),
        ({"page_size_floor": False, "page_retries": 3}, NO_STEP),
        ({"page_size_floor": 5, "page_retries": None}, NO_STEP),
    ],
)
def test_a_claim_names_its_step_or_none(source: dict[str, Any], step: PageStep) -> None:
    assert PageStep.from_claim(source) == step
