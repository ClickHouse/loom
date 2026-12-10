"""The walk the embedding worker's orphan scan and the entity extractor's backlog read take
over `loom.memory`: one org at a time, one slice of its sort key a step, under the
worker's own cursor in `loom.worker_status`.

Orgs come in the table's order (`next_memory_org`), and a step takes one only when the
org registry admits it (`org_registry.lookup`: on a cell an org whose row is active; off
a cell every org with rows); an org it does not admit, or one the caller passes over,
is passed and the cursor moves past it. When no org follows the walk ends, and the step
after `repair_walk_interval_seconds` from its start starts another at the first org: a
walk over a small table ends within a few passes and is not read again at once.

The stored cursor names the walk's org and agent (`repair_walk.cursor_text`); the
process keeps the exact key it reached next to the text it last left, and goes on from
that key while the stored cursor is still that text. A process that resumes from the
stored text (a restart, a lease move) reads the agent's slices again: a repair step is
idempotent, so a key is read twice and never skipped. A text that does not fit the
store is not left, which has the same effect.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import server.memory.store as memory_repo
from server.core import org_registry
from server.memory.domain.repair_walk import (
    Key,
    KeySlice,
    Position,
    cursor_text,
    parse_cursor,
)
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

_now = time.time  # the seam the tests replace


def _carried(resumed: str) -> str:
    """The cursor the next pass resumes from: the one this pass left, else the one it
    resumed from (the supervisor keeps that when a pass leaves none)."""
    ctx = pass_context.current()
    return ctx.cursor if ctx is not None and ctx.cursor else resumed


async def _admits(org: str, passed_over: frozenset[str]) -> bool:
    return org not in passed_over and (await org_registry.lookup(org)).admits


@dataclass(frozen=True)
class Step:
    """The slice one step reads, in the walk that began at `started`."""

    key_slice: KeySlice
    started: int


class Walk:
    """One worker's walk. Module state of that worker, like its other clocks."""

    def __init__(self, worker: str) -> None:
        self.worker = worker
        self._exact: Position | None = None  # the exact key this process reached
        self._left: str | None = None  # the cursor text the next pass resumes from

    def _position(self, resumed: str) -> Position | None:
        text = _carried(resumed)
        if self._left is not None and text == self._left:
            return self._exact
        try:
            return parse_cursor(text)
        except ValueError:
            log.warning(
                "%s: repair walk cursor %r not readable; a new walk starts",
                self.worker,
                text[:80],
            )
            return None

    def _hold(self, position: Position | None, resumed: str, *, store: bool) -> None:
        """Keep `position` as this process's own, and leave it as the cursor when `store`
        and its text fits the status row."""
        text = cursor_text(position)
        if store and len(text) <= pass_context.MAX_CURSOR:
            pass_context.set_cursor(text)
        self._left = _carried(resumed)
        self._exact = position

    async def next_slice(
        self,
        *,
        passed_over: frozenset[str] = frozenset(),
        org_filter: str | None = None,
        namespace_filter: str | None = None,
    ) -> Step | None:
        """The slice this step reads; None when the walk ended at this step. An org in
        `passed_over` is passed as one the registry does not admit."""
        resumed = pass_context.resume_cursor()
        position = self._position(resumed)
        now = int(_now())
        if position is not None and position.org is None:
            # The walk ended: the next starts once the interval since its start has run.
            if now - position.started < settings.repair_walk_interval_seconds:
                metrics_gauges.set_repair_walk_started(self.worker, position.started)
                self._hold(position, resumed, store=False)
                return None
            position = None
        started = position.started if position is not None else now
        metrics_gauges.set_repair_walk_started(self.worker, started)
        self._hold(position, resumed, store=False)
        if position is not None and position.org is not None and position.key is not None:
            if await _admits(position.org, passed_over):
                return await self._slice(position.org, position.key, namespace_filter, started)
            # Suspended (or switched off) since the walk entered it: passed like the rest.
            position = Position(started, position.org)
            self._hold(position, resumed, store=True)
        last = position.org if position is not None and position.org is not None else ""
        while True:
            org = await memory_repo.next_memory_org(
                last, org_filter=org_filter, namespace_filter=namespace_filter
            )
            if org is None:
                self._hold(Position(started, None), resumed, store=True)
                return None
            if await _admits(org, passed_over):
                break
            last = org
            self._hold(Position(started, last), resumed, store=True)
        self._hold(Position(started, last), resumed, store=False)
        return await self._slice(org, None, namespace_filter, started)

    async def _slice(
        self, org: str, after: Key | None, namespace_filter: str | None, started: int
    ) -> Step:
        upto = await memory_repo.slice_end(
            org, after, rows=settings.repair_slice_rows, namespace_filter=namespace_filter
        )
        return Step(KeySlice(org, after, upto), started)

    def finish(self, step: Step, *, stopped_at: Key | None = None) -> None:
        """Move past the step's slice once its repair is done, or only past `stopped_at`
        when the repair read stopped there. Nothing moves when another process moved the
        walk since the step was taken: its cursor wins."""
        resumed = pass_context.resume_cursor()
        if _carried(resumed) != self._left:
            return
        end = stopped_at or step.key_slice.upto
        self._hold(Position(step.started, step.key_slice.org, end), resumed, store=True)
