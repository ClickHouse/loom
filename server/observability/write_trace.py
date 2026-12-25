"""loom.write_trace: where a write's time goes, and how long its later steps lag.

A request's traced spans (`otel.traced`) and its fences' admission and release charge their
wall to the request's work bag (`request_work.timed`). The first durable write of a memory
or its shared copy, a record, a working memory entry or a conversation message stamps when
it returned (`request_work.note_accepted`). When the request's ledger row is emitted
(`ledger.emit_agent_event`), a request that stamped one gets a row here (`record_answer`).
Each step such a request runs after its answer (`after_write.schedule`) gets one more, with
the request row's org, namespace, operation and request id, once both the step and the
request row are done (`timed_step`): its run, its lag from its queueing to its end, its own
spans and statements, and whether it raised. A worker pass's writes and steps get none, nor
does a request filed under no org or whose diagnostics are private
(`diagnostics.public_diagnostics`).

Rows hold the org, the namespace, the operation, the request id and numbers, never content,
a key or the caller. They are fire-and-forget async inserts in tasks of their own, started
once the request's ledger row is built, and none is written with LOOM_WRITE_TRACE_ENABLED
off.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any

from server.core import request_work
from server.core.background import create_deferred_task
from server.core.ch_writes import unawaited_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.diagnostics import public_diagnostics
from server.core.errors import SchemaPendingError
from server.core.log_every import LogEvery
from server.core.naming import SENTINEL
from server.settings import settings

log = logging.getLogger(__name__)

_UINT32_MAX = 4_294_967_295  # not a setting: the columns' type
# The columns a request row or a step row leaves at their default. The client takes an
# insert's columns from its first row, so every row names them all.
_UNSET = {"step": "", "accepted_ms": 0, "lag_ms": 0}
# Once trace inserts fail, every write's fails too: one line a minute counts them.
_UNWRITTEN = LogEvery(60.0)


def _uint32(value: float) -> int:
    return max(0, min(round(value), _UINT32_MAX))


def _spans(span_ms: dict[str, float]) -> dict[str, int]:
    return {name: _uint32(ms) for name, ms in span_ms.items()}


def record_answer(
    *,
    operation: str,
    org: str,
    namespace: str,
    request_id: str,
    latency_ms: int,
    success: bool,
) -> None:
    """Send the request's row, with the rows of its steps that already ended, once its
    ledger row is filed; its statements leave out those its steps sent."""
    bag = request_work.current()
    if bag is None or bag.trace_steps is None:
        return
    ended, bag.trace_steps = bag.trace_steps, None
    if (
        bag.accepted_at is None
        or org == SENTINEL
        or not request_work.in_request()
        or not settings.write_trace_enabled
        or not public_diagnostics()
    ):
        return
    scope = {
        "org": org,
        "namespace": namespace,
        "operation": operation,
        "request_id": request_id,
    }
    bag.trace_scope = scope
    request_row = {
        "latency_ms": _uint32(latency_ms),
        # Truncated as the ledger row's `latency_ms` is (`request_work.ms_since`), so an
        # acceptance in the request's last millisecond never reads after its end.
        "accepted_ms": _uint32(int((bag.accepted_at - request_work.request_began()) * 1000)),
        "span_ms": _spans(bag.span_ms),
        "ch_statements": _uint32(bag.ch_statements - bag.step_statements),
        "provider_ms": _uint32(bag.provider_wait_ms),
        "failed": not success,
    }
    _send([{**row, **scope} for row in (request_row, *ended)])


def timed_step(coro: Coroutine[Any, Any, Any], *, step: str) -> Coroutine[Any, Any, Any]:
    """`coro` run as a step of the request that queued it (`request_work.begin_step`),
    recording its row when it ends; with no bag bound (`private_work` hides it, or no
    request) or no request clock (a worker pass), `coro` is returned unchanged."""
    bag = request_work.current()
    if bag is None or not request_work.in_request():
        return coro
    queued = time.perf_counter()

    async def run() -> Any:
        work = request_work.begin_step()
        started = time.perf_counter()
        cancelled = failed = False
        try:
            return await coro
        except asyncio.CancelledError:
            # Cut short by the process stopping: its run is incomplete, so it records none.
            cancelled = True
            raise
        except Exception:
            failed = True
            raise
        finally:
            if not cancelled:
                ended = time.perf_counter()
                _step_ended(
                    bag,
                    {
                        "step": step,
                        "latency_ms": _uint32((ended - started) * 1000.0),
                        "lag_ms": _uint32((ended - queued) * 1000.0),
                        "span_ms": _spans(work.span_ms),
                        "ch_statements": _uint32(work.ch_statements),
                        "provider_ms": _uint32(work.provider_wait_ms),
                        "failed": failed,
                    },
                )

    return run()


def _step_ended(bag: request_work.RequestWork, row: dict[str, Any]) -> None:
    """Keep `row` for the request's own row when the request has not answered yet; send it
    with that row's identity when the request recorded one."""
    if bag.trace_steps is not None:
        bag.trace_steps.append(row)
    elif bag.trace_scope is not None and settings.write_trace_enabled:
        _send([{**row, **bag.trace_scope}])


def _send(rows: list[dict[str, Any]]) -> None:
    """Insert `rows` in a task of its own; nothing outside a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    async def write() -> None:
        from server.core.ch import get_client, set_query_tag, without_quota_key

        # The rows' insert is none of the request's or step's work, so it is neither counted
        # nor logged under their tag, and it shares one async-insert buffer with every
        # caller's. The context keeps the request's write deadline.
        request_work.leave_work()
        set_query_tag("write_trace.insert")
        now = naive_utc_now()
        try:
            with without_quota_key():
                await get_client().insert(
                    "loom.write_trace",
                    [{"ts": now, **_UNSET, **row} for row in rows],
                    settings=unawaited_insert_settings(),
                )
        except SchemaPendingError:
            pass  # a build ahead of its migration, during a rolling upgrade
        except Exception as e:  # noqa: BLE001 — a trace row never fails the write it times
            since = _UNWRITTEN.count()
            if since is not None:
                log.warning(
                    "loom.write_trace rows not written (%d since the last line): %s",
                    since[""],
                    e,
                )

    create_deferred_task(write(), name="loom-write-trace")
