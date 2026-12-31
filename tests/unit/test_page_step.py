"""`server.clients.page_step.fetch_stepping`: a listing page that fails as its client says is
transient is asked again at half the size before, never below the floor, a set number of
times with a growing pause and never past the caller's deadline, then declared stuck; any
other failure raises at once. The pause and the clock go through the module's seams
(`tests.unit.clock_fake.ManualClock`)."""

from __future__ import annotations

import math

import pytest

from server.clients import page_step
from server.clients.page_step import PageStuck, StepPolicy
from server.settings import settings
from tests.unit.clock_fake import ManualClock


class Flaky(RuntimeError):
    """A failure the tests' `transient` asks again for, with an HTTP status."""

    def __init__(self, status: int = 502) -> None:
        super().__init__(f"http_{status}")
        self.status = status


class Refused(RuntimeError):
    """A failure no smaller page gets past."""


def _transient(e: BaseException) -> bool:
    return isinstance(e, Flaky)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    found = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", found.async_sleep)
    monkeypatch.setattr(page_step, "_clock", found.monotonic)
    return found


class Page:
    """A page that fails while asked at more than `answers_at` entries (never answers for
    0), recording each size asked."""

    def __init__(self, answers_at: int = 0, failure: BaseException | None = None) -> None:
        self.answers_at = answers_at
        self.failure = failure or Flaky()
        self.sizes: list[int] = []

    async def __call__(self, size: int) -> str:
        self.sizes.append(size)
        if not self.answers_at or size > self.answers_at:
            raise self.failure
        return f"{size} entries"


async def _step(
    page: Page, *, size: int = 100, floor: int = 1, retries: int = 6, until: float = math.inf
) -> tuple[str, int]:
    return await page_step.fetch_stepping(
        page,
        size=size,
        policy=StepPolicy(floor, retries, until),
        position="page 8",
        transient=_transient,
    )


async def test_a_page_that_keeps_failing_halves_down_to_one_then_is_stuck(
    clock: ManualClock,
) -> None:
    page = Page()
    with pytest.raises(PageStuck) as stuck:
        await _step(page)
    # Six retries after the first try: six halvings from 100 land on 1.
    assert page.sizes == [100, 50, 25, 12, 6, 3, 1]
    e = stuck.value
    assert (e.position, e.size, e.tries, e.status) == ("page 8", 1, 7, 502)
    assert str(e) == "page 8 at size 1 after 7 tries (http_502)"
    assert e.__cause__ is None and e.__suppress_context__


async def test_the_pauses_double_from_one_second_up_to_the_bound(clock: ManualClock) -> None:
    with pytest.raises(PageStuck):
        await _step(Page(), size=100, retries=6)
    assert clock.sleeps == [1, 2, 4, 8, 16, 16]


async def test_no_retries_is_stuck_at_the_first_failure(clock: ManualClock) -> None:
    page = Page()
    with pytest.raises(PageStuck) as stuck:
        await _step(page, retries=0)
    assert page.sizes == [100] and clock.sleeps == []
    assert (stuck.value.size, stuck.value.tries) == (100, 1)


async def test_a_page_at_the_floor_is_asked_again_at_the_same_size(clock: ManualClock) -> None:
    page = Page()
    with pytest.raises(PageStuck) as stuck:
        await _step(page, floor=25)
    assert page.sizes == [100, 50, 25, 25, 25, 25, 25]
    assert stuck.value.size == 25


async def test_a_page_smaller_than_the_floor_keeps_its_size(clock: ManualClock) -> None:
    page = Page()
    with pytest.raises(PageStuck):
        await _step(page, size=5, floor=25, retries=2)
    assert page.sizes == [5, 5, 5]


@pytest.mark.parametrize(
    ("until", "sizes", "sleeps"), [(7, [100, 50, 25, 12], [1, 2, 4]), (6, [100, 50, 25], [1, 2])]
)
async def test_no_try_starts_past_the_deadline(
    clock: ManualClock, until: float, sizes: list[int], sleeps: list[int]
) -> None:
    # Each try takes 0 s here: the tries start at 0, 1, 3 and 7 s.
    page = Page()
    with pytest.raises(PageStuck) as stuck:
        await _step(page, until=until)
    assert page.sizes == sizes and clock.sleeps == sleeps
    assert (stuck.value.size, stuck.value.tries) == (sizes[-1], len(sizes))


async def test_a_try_that_runs_into_the_deadline_is_the_last(clock: ManualClock) -> None:
    # Each try takes 15 s, a request's timeout: the second starts at 16 s and fails at 31 s,
    # past a deadline at 30 s, so no third starts.
    async def slow(size: int) -> str:
        clock.advance(15)
        raise Flaky(504)

    with pytest.raises(PageStuck) as stuck:
        await page_step.fetch_stepping(
            slow,
            size=100,
            policy=StepPolicy(1, 6, until=30),
            position="page 2",
            transient=_transient,
        )
    assert (stuck.value.size, stuck.value.tries, stuck.value.status) == (50, 2, 504)
    assert clock.sleeps == [1]


async def test_a_page_that_answers_smaller_returns_that_size(clock: ManualClock) -> None:
    page = Page(answers_at=30)
    assert await _step(page) == ("25 entries", 25)
    assert page.sizes == [100, 50, 25] and clock.sleeps == [1, 2]


async def test_a_page_that_answers_at_once_keeps_its_size(clock: ManualClock) -> None:
    assert await _step(Page(answers_at=100)) == ("100 entries", 100)
    assert clock.sleeps == []


async def test_any_other_failure_is_raised_at_once(clock: ManualClock) -> None:
    page = Page(failure=Refused("http_403"))
    with pytest.raises(Refused):
        await _step(page)
    assert page.sizes == [100] and clock.sleeps == []


async def test_a_failure_after_a_retry_that_is_not_transient_is_raised_as_it_is(
    clock: ManualClock,
) -> None:
    failures: list[BaseException] = [Flaky(503), Refused("rate_limited")]

    async def fetch(size: int) -> str:
        raise failures.pop(0)

    with pytest.raises(Refused):
        await page_step.fetch_stepping(
            fetch, size=100, policy=StepPolicy(1, 6), position="page 1", transient=_transient
        )
    assert clock.sleeps == [1]


async def test_a_failure_with_no_status_is_stuck_as_unreachable(clock: ManualClock) -> None:
    with pytest.raises(PageStuck) as stuck:
        await _step(Page(failure=Flaky(0)), retries=1)
    assert stuck.value.status == 0 and str(stuck.value).endswith("(unreachable)")


def test_the_policy_is_the_operator_s_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert page_step.policy_from_settings() == StepPolicy(1, 6, math.inf)
    monkeypatch.setattr(settings, "knowledge_page_size_floor", 10)
    monkeypatch.setattr(settings, "knowledge_page_retries", 0)
    assert page_step.policy_from_settings(until=42.0) == StepPolicy(10, 0, 42.0)


def test_a_last_status_is_named_as_a_reason() -> None:
    assert page_step.reason_of(502) == "http_502"
    # A success whose body could not be read, such as one that is not JSON.
    assert page_step.reason_of(200) == "bad_answer"
    assert page_step.reason_of(0) == "unreachable"
