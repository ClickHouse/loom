"""Refusals made because what decides them could not be read.

A check that cannot read a grant, an account or a namespace classification
refuses (fail closed). The caller still gets its refusal, but the ledger
counts it as the server's failure (`server.observability.sli.status_class`),
or an outage of those reads would leave the SLOs green.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

from server.core import request_work
from server.core.background import bounded_gather, close_unstarted
from server.core.diagnostics import codes_only, private_work

# `note_unreadable` and its flag live in `request_work`, so a read below the auth layer notes a
# failure too (`public_grants.serves`); the flag is read there at each call, never by a second name.
from server.core.request_work import note_unreadable as note_unreadable


class _Heard:
    """Whether the read a `noting_unverified` awaits answered as if refused because a read
    its check needed failed, and whether the note stays with that read (`apart`)."""

    __slots__ = ("apart", "noted")

    def __init__(self, *, apart: bool = False) -> None:
        self.apart = apart
        self.noted = False


# The innermost `noting_unverified` running. A mutable value, so the tasks its read gathers,
# which copy the context, report to it too.
_heard: ContextVar[_Heard | None] = ContextVar("authz_answered_unverified_heard", default=None)


def note_answered_unverified() -> None:
    """The request answered as if refused because a read the check needed
    failed (`row_in_scope`'s found=False): its row is the server's. Kept on
    the request's work bag, which the tasks a handler gathers share, rather
    than in a ContextVar they would copy, and told to the `noting_unverified`
    read running; inside one `apart`, told to that read alone. Under private work,
    which hides the bag, a block that keeps the mark carries it to the request
    (`keeping_unverified`)."""
    if _told_apart():
        return
    bag = request_work.current()
    if bag is not None:
        bag.answered_unverified = True


def _told_apart() -> bool:
    """Tell the `noting_unverified` read running, if any, that a check could not verify:
    True when it is `apart`, so the mark goes no further."""
    heard = _heard.get()
    if heard is None:
        return False
    heard.noted = True
    return heard.apart


def answered_unverified() -> bool:
    bag = request_work.current()
    return bag is not None and bag.answered_unverified


async def noting_unverified[T](read: Awaitable[T], *, apart: bool = False) -> tuple[T, bool]:
    """`read`'s answer, and whether it answered as if refused because a read the check
    needed failed (`note_answered_unverified`), there or in a task it gathered, whether or
    not a request bag is bound: for a caller that must not pass such an answer on as whole.
    An enclosing `noting_unverified` hears it too. With `apart`, neither it nor the request
    hears it, from `read` or any read nested in it: for a read that answers none of the
    request's rows (a count), whose caller refuses its answer for itself, or a check whose
    refusal only narrows the answer, whose caller decides what the request's answer says
    of it."""
    with _hearing(apart=apart) as own:
        return await read, own.noted


async def unkept_in_private_work[T](read: Awaitable[T]) -> T:
    """`read`'s answer, for a check whose mark private work drops by design: under private
    work, which hides the request's bag, a check it could not verify marks nothing, inside
    a block that keeps its checks' marks too (`private_answer`); outside private work it
    marks the request as any check does."""
    if not codes_only():
        return await read
    answer, _ = await noting_unverified(read, apart=True)
    return answer


async def noting_unverified_private[T](
    work: Coroutine[Any, Any, T], *private: AbstractContextManager[object]
) -> T:
    """`work`'s answer, awaited inside the `private` blocks, which run it as private work
    and so hide the request's bag from `note_answered_unverified`. A check it could not
    verify still marks the answer the server's once the blocks have exited, whether `work`
    answers or raises and whatever private work surrounds the call (`keeping_unverified`):
    a caller that swallows the error answers with less. `work` is an unstarted coroutine,
    awaited inside the blocks: an awaitable already running, such as a task, would run
    outside them."""
    with keeping_unverified(*private):
        return await work


@contextmanager
def keeping_unverified(*private: AbstractContextManager[object]) -> Iterator[None]:
    """The block run inside the `private` blocks, if any, which may hide the request's bag
    from `note_answered_unverified`: a check it could not verify still marks the answer
    the server's once they have exited, whether the block ends or raises, and whatever
    private work surrounds the block, such as a listing's around the checks of its
    selection: the mark goes to the bag bound to the context
    (`request_work.mark_answered_unverified`). An enclosing `noting_unverified` hears it
    first, and one `apart` keeps it."""
    heard: _Heard | None = None
    try:
        with ExitStack() as blocks:
            for block in private:
                blocks.enter_context(block)
            with _hearing() as heard:
                yield
    finally:
        if heard is not None and heard.noted and not _told_apart():
            request_work.mark_answered_unverified()


def private_answer(private: bool = True) -> AbstractContextManager[None]:
    """The block a request runs its own answer in as private work, when `private`: a
    request whose read plan binds a mirror, or one that acts on a mirrored source. Private
    work keeps the block's reads off the request's figures and diagnostics, while a check
    inside that could not verify still marks the answer the server's once the block exits
    (`keeping_unverified`), as the same check does outside private work. No block when
    `private` is False."""
    return keeping_unverified(private_work()) if private else nullcontext()


@contextmanager
def _hearing(*, apart: bool = False) -> Iterator[_Heard]:
    """The innermost `noting_unverified` for the block: it hears what a read awaited
    inside notes, and an enclosing one hears it too unless `apart`."""
    outer = _heard.get()
    own = _Heard(apart=apart or (outer is not None and outer.apart))
    token = _heard.set(own)
    try:
        yield own
    finally:
        _heard.reset(token)
        if own.noted and outer is not None and not apart:
            outer.noted = True


def reset() -> None:
    """Forget any failed read noted so far: at a request's start (a batch's
    earlier entry may have left one set) and before one access decision."""
    request_work.unreadable_read.set(False)


def unreadable() -> bool:
    return request_work.unreadable_read.get()


async def noting_failures[T](read: Coroutine[Any, Any, T]) -> tuple[T, bool]:
    """`read`'s answer, and whether a read it needs failed and was noted
    (`note_unreadable`) while it ran, so that it answered with less than it would
    have. A failure noted earlier in the request neither counts against `read` nor
    is forgotten, whether `read` answers or raises. `read` is a coroutine awaited in
    this context: a task or a gather runs in a copy, whose notes never reach it."""
    noted = unreadable()
    reset()
    try:
        return await read, unreadable()
    finally:
        if noted:
            note_unreadable()


async def gather_noted[T](limit: int, aws: Iterable[Awaitable[T]]) -> list[T]:
    """The results of `aws` in order, at most `limit` awaited at once (`bounded_gather`).
    Each runs in a task of its own, which keeps a failed read it notes to itself, so one
    noted by any of them is noted here too. A coroutine of `aws` that never started, as
    after another's failure, is closed, so it does not warn that it was never awaited."""

    async def run(aw: Awaitable[T]) -> tuple[T, bool]:
        return await aw, unreadable()

    pending = list(aws)
    try:
        done = await bounded_gather(limit, map(run, pending))
    finally:
        close_unstarted(pending)
    if any(noted for _, noted in done):
        note_unreadable()
    return [result for result, _ in done]


def marks_unverified[**P, R](check: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """A PermissionError `check` raises after `note_unreadable` gets
    `unverified = True`. A failed read stays noted for the enclosing check,
    which may refuse on its own account after this one returned."""

    @functools.wraps(check)
    async def checked(*args: P.args, **kwargs: P.kwargs) -> R:
        token = request_work.unreadable_read.set(False)
        try:
            return await check(*args, **kwargs)
        except PermissionError as e:
            if request_work.unreadable_read.get():
                setattr(e, "unverified", True)  # noqa: B010 — PermissionError declares no field
            raise
        finally:
            if not request_work.unreadable_read.get():
                request_work.unreadable_read.reset(token)

    return checked


def refused_unverified() -> None:
    """For a check that refused: if a read it needed failed since the last
    `reset()`, the request is marked the server's."""
    if unreadable():
        note_answered_unverified()
