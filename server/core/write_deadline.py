"""A request's write deadline: the last moment a write the request starts may begin.

The op gate draws it as it admits a call (`server.transport.gates.authorize`): this
process's monotonic clock plus `request_write_deadline_s`. It lives in a context variable,
so every task the handler spawns carries it. A ClickHouse insert, a Postgres write and the
post-handler rows check it before they start; past it they raise 504 REQUEST_DEADLINE,
and a write that started in time lands within the insert bound. Nothing else is cut: the
handler and its reads, a stream's included, run as long as they like. So once an org is
stopped, the last write of a call admitted before lands within the stale bound, the
deadline and the insert bound (docs/architecture/failure-and-recovery.md).

A worker pass, the boot and a CLI command draw no deadline: their own bounds apply. A
task started with `background.detached_task` belongs to no request and carries none.
"""

from __future__ import annotations

import time
from contextvars import ContextVar

from server.core.errors import RequestDeadlineError
from server.settings import settings

_deadline: ContextVar[float | None] = ContextVar("loom_write_deadline", default=None)


def start() -> None:
    """Draw the deadline of the call being admitted: now plus `request_write_deadline_s`."""
    _deadline.set(time.monotonic() + settings.request_write_deadline_s)


def clear() -> None:
    """No deadline, for the next call a task serves (an MCP batch runs its calls in one)."""
    _deadline.set(None)


def passed() -> bool:
    deadline = _deadline.get()
    return deadline is not None and time.monotonic() >= deadline


def check(what: str) -> None:
    """Refuse `what`, a write about to start, once the request's deadline has passed."""
    if passed():
        raise RequestDeadlineError(
            f"{what} was not started: the request ran past its write deadline; retry it"
        )
