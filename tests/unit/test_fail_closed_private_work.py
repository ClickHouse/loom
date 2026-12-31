"""A check run inside a block that keeps the marks of what it could not verify
(`fail_closed.keeping_unverified`, `noting_unverified_private`) marks the request's answer
the server's whatever private work surrounds the block, as a listing runs its selection
and the plan's checks inside it; a mark noted under plain private work alone stays
dropped, and one inside a `noting_unverified` held `apart` reaches no request."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.auth import fail_closed
from server.core import request_work
from server.core.diagnostics import private_work


@pytest.fixture
def work() -> Iterator[request_work.RequestWork]:
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        yield bag


async def _check() -> None:
    """A check that refused because a read it needed failed."""
    fail_closed.note_answered_unverified()


async def _kept() -> None:
    """A check that runs its reads as private work and keeps its mark."""
    with fail_closed.keeping_unverified(private_work()):
        await _check()


@pytest.mark.parametrize("kept", ["block", "coroutine"])
async def test_a_kept_mark_reaches_the_request_through_the_private_work_around_it(
    work: request_work.RequestWork, kept: str
) -> None:
    """Fails when the private work a listing runs its selection in, around the plan's own
    check, drops the mark that check keeps: the answer left a row out unverified."""
    with private_work():
        if kept == "block":
            await _kept()
        else:
            await fail_closed.noting_unverified_private(_check(), private_work())
    assert work.answered_unverified


async def test_a_kept_mark_reaches_the_request_when_its_block_raises(
    work: request_work.RequestWork,
) -> None:
    async def failing() -> None:
        await _check()
        raise RuntimeError("read failed")

    with private_work(), pytest.raises(RuntimeError):
        with fail_closed.keeping_unverified(private_work()):
            await failing()
    assert work.answered_unverified


async def test_a_mark_under_plain_private_work_alone_is_dropped(
    work: request_work.RequestWork,
) -> None:
    with private_work():
        await _check()
    assert not work.answered_unverified


async def test_a_kept_mark_inside_an_apart_read_reaches_that_read_alone(
    work: request_work.RequestWork,
) -> None:
    async def read() -> None:
        with private_work():
            await _kept()

    _, heard = await fail_closed.noting_unverified(read(), apart=True)
    assert heard and not work.answered_unverified


async def test_a_kept_mark_is_told_to_the_read_that_hears_it_and_to_the_request(
    work: request_work.RequestWork,
) -> None:
    async def read() -> None:
        with private_work():
            await _kept()

    _, heard = await fail_closed.noting_unverified(read())
    assert heard and work.answered_unverified


async def test_no_bag_bound_takes_no_mark() -> None:
    with request_work.bind(None), private_work():
        await _kept()
    assert request_work.current() is None
