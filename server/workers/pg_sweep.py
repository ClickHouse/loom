"""The loop of the Postgres retention workers (`pg_retention_sweep`,
`knowledge_pg_retention_sweep`): keyset batches of deletes, one per sweep in turn.

Each sweep deletes rows past their retention in the order of an indexed time
(`delete(limit, after)`, in the store module that owns its SQL) and starts at the
largest key it has deleted, its cursor, not at the head of its index: the entries of
rows already deleted stay in the index until vacuum removes them, which a held
transaction horizon stops, and a walk from the head reads every one of them again.

The cursor is the pass's (`pass_context.set_cursor`, kept in `loom.worker_status`), so a
restarted process or another replica resumes it. It is one JSON object keyed by sweep
name, each value `[c, done, tried]`: the cursor in microseconds since the epoch, the
wall time (epoch seconds) of the last completed rescan and that of the last rescan
attempt, each null when unknown. It only moves forward.

Rows can arrive below a cursor (one a concurrent sweep held under SKIP LOCKED, a job
saved with an older time, a delivery settled after its lease), so once every
LOOM_PG_SWEEP_RESCAN_SECONDS a sweep walks from the head again, until a batch comes
back short or reaches its cursor. A rescan batch that fails is a noted failure, not a
failed pass: the sweep goes on from its cursor, and tries again after the interval. With
no cursor and no completed rescan the sweep's position is unknown, and it waits for that
next rescan. Any other batch that fails fails the pass.

A pass runs batches until each sweep comes back short or half the pass deadline has
gone, so it ends with its result rather than in the supervisor's cancellation.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import pg
from server.core.error_summary import error_summary
from server.observability import pg_pipeline
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# Seams for the tests: the budget's clock and the wall clock of the rescan times.
_clock = time.monotonic
_now = time.time

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


@dataclass(frozen=True)
class Sweep:
    # The pass outcome's key for the rows it deleted, and its key in the cursor.
    name: str
    # The swept table, the gauges' label.
    table: str
    # (limit, after) -> (rows deleted, the largest order key deleted, None for none).
    delete: Callable[[int, datetime | None], Awaitable[tuple[int, datetime | None]]]
    # after -> seconds since the first row it would delete became deletable; 0 for none.
    due_age: Callable[[datetime | None], Awaitable[float]]


@dataclass
class SweepRun:
    deleted: dict[str, int] = field(default_factory=dict)
    # Sweeps whose last batch was full when the budget ran out.
    behind: list[str] = field(default_factory=list)
    rescans_failed: int = 0
    # Seconds the loop of batches ran.
    seconds: float = 0.0

    def outcome(self) -> dict[str, Any]:
        return {
            **self.deleted,
            "rescans_failed": self.rescans_failed,
            "sweep_seconds": round(self.seconds, 3),
        }


@dataclass
class _State:
    # The largest order key deleted, in microseconds since the epoch.
    c: int | None = None
    # Wall times (epoch seconds) of the last completed rescan and the last attempt.
    done: int | None = None
    tried: int | None = None


@dataclass
class _Walk:
    after: datetime | None
    # A rescan from the head: it completes when a batch comes back short or reaches
    # `until` (the cursor when it started).
    rescan: bool = False
    until: int | None = None


def _micros(t: datetime) -> int:
    return (t - _EPOCH) // _MICROSECOND


def _time(micros: int | None) -> datetime | None:
    return None if micros is None else _EPOCH + micros * _MICROSECOND


def _int_or_none(v: Any) -> int | None:
    if v is None:
        return None
    if type(v) is not int:
        raise ValueError(v)
    return v


def decode(text: str, names: Sequence[str]) -> dict[str, _State]:
    """Each sweep's state from a stored cursor; a missing key, an empty cursor or one this
    build cannot read gives all null."""
    try:
        saved = json.loads(text) if text else {}
    except ValueError:
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    states = {}
    for name in names:
        try:
            c, done, tried = saved[name]
            states[name] = _State(_int_or_none(c), _int_or_none(done), _int_or_none(tried))
        except (KeyError, TypeError, ValueError):
            states[name] = _State()
    return states


def encode(states: dict[str, _State]) -> str:
    return json.dumps(
        {name: [s.c, s.done, s.tried] for name, s in states.items()}, separators=(",", ":")
    )


def budget_end(worker: str) -> float:
    """When a pass of `worker` that starts now starts no more batches: half its deadline
    on, on `_clock`."""
    from server.workers.registry import pass_deadline_seconds

    return _clock() + pass_deadline_seconds(worker) / 2


def _plan(state: _State, now: int) -> _Walk | None:
    """Where the sweep walks this pass; None: its position is unknown until its next
    rescan."""
    if state.tried is None or now - state.tried >= settings.pg_sweep_rescan_seconds:
        state.tried = now
        return _Walk(None, rescan=True, until=state.c)
    if state.c is not None:
        return _Walk(_time(state.c))
    if state.done is not None and state.done >= state.tried:
        # The last walk from the head came back short and nothing was deleted since.
        return _Walk(None)
    return None


async def run(worker: str, sweeps: Sequence[Sweep], batch: int, until: float) -> SweepRun:
    """One pass of `worker`'s sweeps, batches of `batch` rows until each is caught up or
    the clock passes `until`. Leaves each sweep's state as the pass's cursor after every
    batch, so a pass that fails or is cut keeps what it did."""
    now = int(_now())
    states = decode(pass_context.resume_cursor(), [s.name for s in sweeps])
    walks = {}
    for s in sweeps:
        state = states[s.name]
        if state.done is not None:
            pg_pipeline.set_sweep_rescan(s.table, state.done)
        walk = _plan(state, now)
        if walk is not None:
            walks[s.name] = walk
    pass_context.set_cursor(encode(states))
    for s in sweeps:
        if s.name in walks:
            await _read_due_age(worker, s, _time(states[s.name].c))

    result = SweepRun(deleted={s.name: 0 for s in sweeps})
    started = _clock()
    turn = [s for s in sweeps if s.name in walks]
    while turn and _clock() < until:
        for s in list(turn):
            if _clock() >= until:
                break
            pass_context.check_stop()
            more = await _batch(worker, s, states[s.name], walks[s.name], batch, result)
            pass_context.set_cursor(encode(states))
            if not more:
                turn.remove(s)
    result.behind = [s.name for s in turn]
    result.seconds = _clock() - started
    return result


async def _batch(
    worker: str, s: Sweep, state: _State, walk: _Walk, batch: int, result: SweepRun
) -> bool:
    """One batch of `s`; False when the sweep is done for this pass."""
    try:
        n, last = await s.delete(batch, walk.after)
    except Exception as e:
        if not walk.rescan:
            raise
        # The walk from the head crosses every dead entry a held horizon keeps: go on
        # from the cursor, and try again after the interval.
        pass_context.note_failure(e, f"{s.name} rescan")
        result.rescans_failed += 1
        log.warning("%s: rescan of %s failed: %s", worker, s.table, error_summary(e))
        walk.rescan = False
        walk.after = _time(state.c)
        return state.c is not None
    result.deleted[s.name] += n
    key = None if last is None else _micros(last)
    if key is not None:
        state.c = key if state.c is None else max(state.c, key)
    short = n < batch
    if walk.rescan:
        walk.after = last
        if short or (walk.until is not None and key is not None and key >= walk.until):
            state.done = int(_now())
            walk.rescan = False
    if not walk.rescan:
        walk.after = _time(state.c)
    return not short


async def _read_due_age(worker: str, s: Sweep, after: datetime | None) -> None:
    try:
        pg_pipeline.set_sweep_backlog(s.table, await s.due_age(after))
    except Exception as e:  # noqa: BLE001 — the pass's deletes must not wait on a gauge
        log.warning("%s: backlog of %s not read: %s", worker, s.table, error_summary(e))


async def read_stats(worker: str, tables: Sequence[str], *, database: bool = False) -> None:
    """The vacuum statistics of `tables`, and with `database` the database's ages and
    horizon, for the gauges; first in the pass, before any delete."""
    try:
        tables_read = [
            (str(row["table"]), pg_pipeline.table_stats_from(row))
            for row in await pg.table_stats(tables)
        ]
        db = pg_pipeline.database_stats_from(await pg.database_stats()) if database else None
    except Exception as e:  # noqa: BLE001 — the pass's deletes must not wait on a gauge
        log.warning("%s: vacuum statistics not read: %s", worker, error_summary(e))
        return
    for table, stats in tables_read:
        pg_pipeline.set_table_stats(table, stats)
    if db is not None:
        pg_pipeline.set_database_stats(db)
    pg_pipeline.stats_read(worker)
