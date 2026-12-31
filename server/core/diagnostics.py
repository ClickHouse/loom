"""Scoped restrictions on diagnostics derived from private source work."""

from __future__ import annotations

import functools
import logging
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar

from opentelemetry.instrumentation.utils import suppress_instrumentation

_codes_only: ContextVar[bool] = ContextVar("loom_codes_only_diagnostics", default=False)
# Inside `private_work(logs_after=True)` or `private_work(logs_apart=True)`, outside any
# private work nested in it: the records `public_log` dropped there, logged once that block
# ends (with `logs_apart`, from an empty context).
_held: ContextVar[list[logging.LogRecord] | None] = ContextVar(
    "loom_logs_after_private_work", default=None
)
# Inside `private_work(logs_apart=True)` entered where the diagnostics allowed lines, outside
# any private work nested in it: the block logs its own lines apart once it ends.
_apart: ContextVar[bool] = ContextVar("loom_logs_apart_private_work", default=False)


def codes_only() -> bool:
    return _codes_only.get()


def public_diagnostics() -> bool:
    """Allow a sink only while both the logical scope and HTTP owner are ordinary."""
    return not codes_only() and _owner_unmarked()


def _owner_unmarked() -> bool:
    try:
        from server.core.request_work import http_mirror_marked

        return not http_mirror_marked()
    except Exception:  # noqa: BLE001 — an unavailable privacy decision drops diagnostics
        return False


@contextmanager
def private_work(*, logs_after: bool = False, logs_apart: bool = False) -> Iterator[None]:
    """Inside the block, a log record, a metric or a span is dropped, and the request's bag
    is hidden (`request_work.current`). With `logs_after`, for work run private for what it
    would leave on the request rather than for what it reads (an audit page's reads past
    the rows it leaves out), the records logged inside are logged once the block ends, where
    the diagnostics around it allow: those of private work nested in it stay dropped. With
    `logs_apart`, for work the request's caller may not learn of (the removal of rows it is
    not served), they are logged once the block ends from an empty context: lines of the
    process, with no request id, for the operator. That holds only where the diagnostics
    allowed lines on entry (`public_diagnostics`). Inside other private work or a marked
    request they stay dropped, as the diagnostics around the block drop them, since an
    empty context would let them through. A failure line sent through `log_apart` is not
    held, and is logged in full only where the block's own lines would be."""
    for handler in (*logging.getLogger().handlers, logging.lastResort):
        if handler is not None and public_log not in handler.filters:
            handler.addFilter(public_log)
    apart = logs_apart and public_diagnostics()
    held: list[logging.LogRecord] | None = [] if logs_after or apart else None
    token, held_token, apart_token = _codes_only.set(True), _held.set(held), _apart.set(apart)
    try:
        with suppress_instrumentation():
            yield
    finally:
        _apart.reset(apart_token)
        _held.reset(held_token)
        _codes_only.reset(token)
        for record in held or ():
            handle = logging.getLogger(record.name).handle
            if apart:
                Context().run(handle, record)
            else:
                handle(record)


# What `log_apart` logs where the diagnostics around it withhold lines, with the type name
# of the exception being handled: nothing of the op, the rows or the error's text.
_WITHHELD_APART = (
    "a removal of rows a request is not served failed, and they stay for the key's next "
    "write or delete: %s"
)


def log_apart(logger: logging.Logger, level: int, msg: str, *args: object) -> None:
    """Log `msg` from an empty context (`Context`), as a line of the process and of no
    request: it carries no request id and no trace id, whatever request logs it. For an
    operator's line, logged while handling the failure, about work a request's caller may
    not learn of, such as a failed removal of a row it is not served. The empty context
    drops nothing, so `msg` goes out only where the diagnostics around the call allow lines
    (`public_diagnostics`), or inside private work that logs its own lines apart, entered
    where they allowed them (`private_work` with `logs_apart`), while the request is
    unmarked. Elsewhere, inside other private work or in a request a mirror leg marked, it
    logs one fixed line, from an empty context too: that a removal of rows a request is not
    served failed and they stay, with the type name of the exception being handled and
    nothing of `msg` or `args`."""
    if (not codes_only() or _apart.get()) and _owner_unmarked():
        Context().run(logger.log, level, msg, *args)
        return
    Context().run(logger.log, level, _WITHHELD_APART, type(sys.exception()).__name__)


def public_only[**P](function: Callable[P, None]) -> Callable[P, None]:
    """Drop a metric call derived from private work."""

    @functools.wraps(function)
    def emit(*args: P.args, **kwargs: P.kwargs) -> None:
        if public_diagnostics():
            function(*args, **kwargs)

    return emit


def public_log(record: logging.LogRecord) -> bool:
    """Handler filter: descendants propagate to handlers without root logger filters. A
    record dropped inside `private_work(logs_after=True)` or `private_work(logs_apart=True)`
    is held for that block to log when it ends, once however many handlers drop it."""
    try:
        from server.core.request_errors import marked_error

        if marked_error(sys.exception()):
            return False
        if record.exc_info:
            if not isinstance(record.exc_info, tuple) or len(record.exc_info) != 3:
                return False
            if marked_error(record.exc_info[1]):
                return False
        if public_diagnostics():
            return True
        held = _held.get()
        if held is not None and all(r is not record for r in held):
            held.append(record)
        return False
    except Exception:  # noqa: BLE001 — classification failure drops the record before formatting
        return False
