"""When a namespace's entity graph last moved, and whether a projection of it is in flight.

`facts.traverse` remembers a walk for a minute. A walk read before a graph write must not
be served after it, and a walk should not start while a projection a `memory.set` left
running is still landing. The write and the walk rarely land on the same Loom process, so
both are recorded in every store `graph_projections.stores()` names, read by every
process: `loom.graph_projections`, stamped by the ClickHouse server's clock, and under the
Postgres authority `loom.graph_inflight` and `loom.graph_writes` beside it, stamped by the
Postgres clock (server/memory/store/graph_projections.py):

- each projection in flight: recorded before the `memory.set` that starts it answers.
  Its end records the namespace's write first and then clears it, in each store, so a
  walk that sees it cleared also sees the write.
- any other graph write (a graph mutation, an insert into a graph table): recorded
  within `_FLUSH_S`, one flush at a time, the writes of a burst together.

A walk takes its stamp from the ClickHouse server's clock in its first read, before it
reads the graph, and each store's stamps are compared only with that store's clock, so
no two clocks are compared. What must count as a write at the walk (a write of this
process not recorded yet, a projection still in flight after the wait or waited out
before) is `LastWrite.write_now`, never a stamp.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.background import TaskSet
from server.memory.store import graph_projections

log = logging.getLogger("loom.graph_write_marks")

STALE_PENDING_S = 15.0
_POLL_S = 0.1
# How soon a graph write is recorded, and how soon again after a failed flush, seconds.
_FLUSH_S = 0.02
_RETRY_S = 1.0
FLUSH_QUERY_TAG = "graph_write_marks.flush"
END_QUERY_TAG = "graph_write_marks.end"
_ends = TaskSet()
_flushes = TaskSet()

_unrecorded: set[tuple[str, str]] = set()
_recording: set[tuple[str, str]] = set()
_timer: asyncio.TimerHandle | None = None
# Projections a walk here waited out in full (their process most likely died):
# later walks do not wait on them again but count them as a write at the walk,
# so no walk is served or remembered while they are recorded. `store:token` ->
# monotonic expiry.
_waited_out: dict[str, float] = {}
# Namespaces with a tracked projection running in this process, and how many: the
# projection's end records the write, so its inserts are not recorded one by one.
_projecting: dict[tuple[str, str], int] = {}


@dataclass(frozen=True)
class Mark:
    """A projection's record in one store: its token (None: nothing recorded there) and
    whether its begin is known to have committed."""

    store: graph_projections.Store
    token: str | None
    certain: bool = True


@dataclass(frozen=True)
class LastWrite:
    """What a walk checks its memo against. The KeeperMap's last write (`keeper_written`)
    and the ClickHouse server's clock at the walk's first read (`started`, the walk's
    stamp); under the Postgres authority the namespace's write generation, its last write
    and the Postgres clock (all None otherwise). `write_now`: count as a graph write at
    this walk."""

    keeper_written: datetime | None
    started: datetime
    generation: int | None = None
    pg_written: datetime | None = None
    pg_now: datetime | None = None
    write_now: bool = False


def note_write(org: str, namespace: str) -> None:
    """A graph write to (org, namespace) landed now. Never raises."""
    if org and namespace and (org, namespace) not in _projecting:
        _unrecorded.add((org, namespace))
        _arm(_FLUSH_S)


def _arm(delay_s: float) -> None:
    global _timer
    if _timer is not None or _recording:
        return  # the flush in flight arms the next one
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop (sync caller): recorded by an explicit flush_now()
    _timer = loop.call_later(delay_s, _fire)


def _fire() -> None:
    global _timer
    _timer = None
    try:
        _flushes.spawn(_timed_flush(), name="loom-graph-marks-flush", detached=True)
    except RuntimeError:
        return


async def _timed_flush() -> None:
    from server.core.ch import set_query_tag

    set_query_tag(FLUSH_QUERY_TAG)
    await flush_now()


async def flush_now() -> bool:
    """Record the writes noted so far; False when that failed (they are retried)
    or another flush is in flight."""
    if _recording:
        return False
    _recording.update(_unrecorded)
    _unrecorded.clear()
    ok = True
    if _recording:
        try:
            await _note_writes(sorted(_recording))
        except Exception as e:  # noqa: BLE001 — the writes stay unrecorded and are retried
            log.warning("graph writes not recorded (non-fatal, %d): %s", len(_recording), e)
            _unrecorded.update(_recording)
            ok = False
        _recording.clear()
    if _unrecorded:
        _arm(_FLUSH_S if ok else _RETRY_S)
    return ok


def track(
    org: str, namespace: str, projection: asyncio.Task[Any] | None
) -> Coroutine[Any, Any, None]:
    """The coroutine a write awaits before it answers: it records `projection` in
    flight for every process, and ends the record once `projection` is done (at
    once without one). Never raises."""
    if projection is not None:
        key = (org, namespace)
        _projecting[key] = _projecting.get(key, 0) + 1
        # Registered before the end's callback, so the end's write is recorded.
        projection.add_done_callback(lambda _t: _projected(key))

    async def _begin() -> None:
        begun = time.monotonic()
        marks = await asyncio.gather(
            *(_begin_in(store, org, namespace) for store in graph_projections.stores())
        )
        if any(m.token is None or not m.certain for m in marks):
            # A walk that reads that store may not wait on it: it counts as a write now
            # in every store, and again at its end.
            await _record_write(org, namespace)
        if projection is None:
            end_pending(org, namespace, marks, begun)
        else:
            projection.add_done_callback(lambda _t: end_pending(org, namespace, marks, begun))

    return _begin()


async def _begin_in(store: graph_projections.Store, org: str, namespace: str) -> Mark:
    try:
        token = await graph_projections.begin(org, namespace, stale_s=STALE_PENDING_S, store=store)
    except graph_projections.BeginUncertain as e:
        log.warning("graph projection begin uncertain in %s (non-fatal): %s", store, e)
        # It may have committed: ended all the same.
        return Mark(store, e.token, certain=False)
    except Exception as e:  # noqa: BLE001 — the write never fails on its in-flight mark
        log.warning("graph projection mark not written in %s (non-fatal): %s", store, e)
        return Mark(store, None)
    return Mark(store, token)


async def _note_writes(keys: list[tuple[str, str]]) -> None:
    """Record `keys` in every store at once; raises when any store failed, after all
    answered (a write recorded twice only retires a walk more)."""
    results = await asyncio.gather(
        *(graph_projections.note_writes(keys, store=s) for s in graph_projections.stores()),
        return_exceptions=True,
    )
    for r in results:
        if isinstance(r, BaseException):
            raise r


def _projected(key: tuple[str, str]) -> None:
    left = _projecting.pop(key, 1) - 1
    if left:
        _projecting[key] = left


async def _record_write(org: str, namespace: str) -> None:
    try:
        await _note_writes([(org, namespace)])
    except Exception as e:  # noqa: BLE001 — retried by the flush
        log.warning("graph write not recorded (non-fatal): %s", e)
        note_write(org, namespace)


def end_pending(org: str, namespace: str, marks: list[Mark], begun: float) -> None:
    for mark in marks:
        if mark.token is None:
            note_write(org, namespace)  # counted as a write at its begin, and again now
            continue
        end = _end(org, namespace, mark.store, mark.token, mark.certain, begun)
        try:
            _ends.spawn(end, name="loom-graph-end", detached=True)
        except RuntimeError:
            # No loop: the record goes stale after STALE_PENDING_S.
            note_write(org, namespace)


async def _end(
    org: str,
    namespace: str,
    store: graph_projections.Store,
    token: str,
    certain: bool,
    begun: float,
) -> None:
    from server.core.ch import set_query_tag

    set_query_tag(END_QUERY_TAG)  # a detached task: its own context
    try:
        # The write first: a walk that sees the projection ended sees its write.
        await graph_projections.note_writes([(org, namespace)], store=store)
        await graph_projections.end(
            org,
            namespace,
            token,
            held_s=time.monotonic() - begun,
            stale_s=STALE_PENDING_S,
            certain=certain,
            store=store,
        )
    except Exception as e:  # noqa: BLE001 — detached; the record goes stale after STALE_PENDING_S
        log.warning("graph projection end not written in %s (non-fatal): %s", store, e)
        note_write(org, namespace)  # the flush retries the write


async def drain(timeout_s: float) -> int:
    """Shutdown: the ends and writes still being recorded land (at most
    `timeout_s`), so no walk on another process waits on a projection this one
    finished."""
    await asyncio.sleep(0)  # the done callbacks of a projection just drained spawn its end
    live = [t for t in (*_ends, *_flushes) if not t.done()]
    if _unrecorded:
        live.append(asyncio.ensure_future(flush_now()))
    if live:
        await asyncio.wait(live, timeout=timeout_s)
    return len(live)


async def _snapshots(
    org: str, namespace: str
) -> dict[graph_projections.Store, graph_projections.Snapshot]:
    stores = graph_projections.stores()
    snaps = await asyncio.gather(
        *(
            graph_projections.snapshot(org, namespace, stale_s=STALE_PENDING_S, store=s)
            for s in stores
        )
    )
    return dict(zip(stores, snaps, strict=True))


def _busy(snaps: dict[graph_projections.Store, graph_projections.Snapshot]) -> set[str]:
    return {f"{store}:{token}" for store, snap in snaps.items() for token in snap.busy}


async def last_write(org: str, namespace: str, *, wait_s: float) -> LastWrite:
    """The graph writes to (org, namespace) any process recorded, read in every store
    after waiting at most `wait_s` for the projections of it in flight in any process
    when this is called. One still in flight after the wait, one a walk here already
    waited out, or a write of this process not recorded yet sets `write_now`."""
    deadline = time.monotonic() + wait_s
    own = (org, namespace) in _unrecorded or (org, namespace) in _recording
    snaps = await _snapshots(org, namespace)
    started = snaps[graph_projections.KEEPER].now
    # Only the projections that began before this walk: later ones are after it.
    busy = _busy(snaps)
    now = time.monotonic()
    if any(_waited_out.get(t, 0.0) > now for t in busy):
        # Waited out once already: not waited on again, still a write.
        return _last(snaps, started, write_now=True)
    while busy and (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(_POLL_S, left))
        snaps = await _snapshots(org, namespace)
        busy &= _busy(snaps)
    if busy:
        _remember_waited_out(busy)
    return _last(snaps, started, write_now=own or bool(busy))


def _last(
    snaps: dict[graph_projections.Store, graph_projections.Snapshot],
    started: datetime,
    *,
    write_now: bool,
) -> LastWrite:
    keeper = snaps[graph_projections.KEEPER]
    pg = snaps.get(graph_projections.POSTGRES)
    return LastWrite(
        keeper_written=keeper.written,
        started=started,
        generation=pg.generation if pg else None,
        pg_written=pg.written if pg else None,
        pg_now=pg.now if pg else None,
        write_now=write_now,
    )


def _remember_waited_out(tokens: set[str]) -> None:
    now = time.monotonic()
    if len(_waited_out) > 1024:
        for t in [t for t, until in _waited_out.items() if until <= now]:
            del _waited_out[t]
    for t in tokens:
        _waited_out[t] = now + STALE_PENDING_S


def _reset_for_tests() -> None:
    global _timer
    _unrecorded.clear()
    _recording.clear()
    _waited_out.clear()
    _projecting.clear()
    if _timer is not None:
        _timer.cancel()
        _timer = None


__all__ = [
    "STALE_PENDING_S",
    "LastWrite",
    "drain",
    "end_pending",
    "flush_now",
    "last_write",
    "note_write",
    "track",
]
