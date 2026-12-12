"""A request's write deadline: the last moment a write the request starts may begin.

The check that admits a call for an org draws it (`server.auth.tenancy.acted_for_and_held`,
which the op gate, the tenancy middleware and the routes outside the op registry run): this
process's monotonic clock plus `request_write_deadline_s`. It lives in a context variable,
so every task the handler spawns carries it. Each attempt of a ClickHouse insert, a
Postgres statement that adds rows, a Postgres commit and the post-handler rows check it
before they start; past it they raise 504 REQUEST_DEADLINE, and a write that started in
time lands within the insert bound. Nothing else is cut: the handler and its reads, a
stream's included, run as long as they like. So once an org is stopped, the last write of
a call admitted before lands within the stale bound, the deadline and the insert bound
(docs/architecture/failure-and-recovery.md).

A worker pass, the boot and a CLI command draw no deadline: their own bounds apply. A
task started with `background.detached_task` belongs to no request and carries none.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from server.core.errors import RequestDeadlineError
from server.settings import settings

_deadline: ContextVar[float | None] = ContextVar("loom_write_deadline", default=None)


def start() -> None:
    """Draw the deadline of the call being admitted: now plus `request_write_deadline_s`.
    A call that already has one keeps it, so a second check in its handler never moves
    it later."""
    if _deadline.get() is None:
        _deadline.set(time.monotonic() + settings.request_write_deadline_s)


def clear() -> None:
    """No deadline, for the next call a task serves (an MCP batch runs its calls in one)."""
    _deadline.set(None)


@contextmanager
def lifted() -> Iterator[None]:
    """No deadline inside the block, for the writes that record or undo what calls do
    rather than add to it: an erasure's saga, a marked call's ledger row and this
    process's carry acknowledgement."""
    token = _deadline.set(None)
    try:
        yield
    finally:
        _deadline.reset(token)


def passed() -> bool:
    deadline = _deadline.get()
    return deadline is not None and time.monotonic() >= deadline


def refusal(what: str) -> RequestDeadlineError:
    """The error for `what`, a write that was not started past the deadline."""
    return RequestDeadlineError(
        f"{what} was not started: the request ran past its write deadline; retry it"
    )


def check(what: str) -> None:
    """Refuse `what`, a write about to start, once the request's deadline has passed."""
    if passed():
        raise refusal(what)
