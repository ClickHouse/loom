"""The store sweep: one pass per multi-branch repository's store, hourly
(`server/code/app/index/store_sweep.py`). It reclaims the store rows no member names
that the previous pass marked, checks each member's eligibility, records the store's
scan factor against its marks and recomputes the store's statistics when they are due.
A deployment with no multi-branch repository runs an empty pass."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from server.workers import pass_context
from server.workers.status import record_pass

logger = logging.getLogger("loom.workers.code_store_sweep")


@dataclass
class CodeStoreSweepResult:
    stores: int = 0
    swept: int = 0
    rows_reclaimed: int = 0
    stats_recomputed: int = 0
    ineligible: int = 0
    retired: int = 0
    evictions_due: int = 0
    errors: list[str] = field(default_factory=list)


async def due_now(repo: Any, *, now: datetime | None = None) -> bool:
    """Whether the store line is owed a pass at a supervisor start.

    Two shapes, both invisible to the stagger: a move under way (`store_move` holds a
    phase), whose `_finish` lands on the pass after the one that switched it, so a
    restart inside the stagger leaves the member rows and the store's unshared rows
    pinned for a whole interval; and a line older than the interval, which is every
    case where this process starts after a gap — the sweep is the only writer of the
    mark and the statistics it reads its own clock from."""
    from server.code.app.index.store_control import code_store_control
    from server.settings import settings

    if await code_store_control(repo).pending_moves():
        logger.info("code_store_sweep: first pass due — a store move is under way")
        return True
    at = await repo.sweep_written_at()
    if at is None:
        logger.info("code_store_sweep: first pass due — no store mark on the line yet")
        return True
    now = now or datetime.now(UTC).replace(tzinfo=None)
    age = (now - at).total_seconds()
    interval = float(settings.code_store_sweep_interval_seconds)
    if age >= interval:
        logger.info("code_store_sweep: first pass due — the line is %.0fs old", age)
        return True
    return False


async def first_pass_due() -> bool:
    """The supervisor's boot check: run now instead of after `crc32(name) % interval`,
    which for this worker is up to a full hour on a deployment whose processes live a
    few hours (`server/workers/first_pass.py`)."""
    from server.code.store.index import CodeRepo

    return await due_now(CodeRepo())


async def run_pass() -> CodeStoreSweepResult:
    from server.code.app.index.store_sweep import sweep_all

    result = CodeStoreSweepResult()
    with record_pass("code_store_sweep") as rec:
        swept = await sweep_all()
        for s in swept:
            result.stores += 1
            if s.skipped:
                if s.skipped == "failed":
                    result.errors.append(s.store)
                continue
            result.swept += 1
            result.rows_reclaimed += sum(s.reclaimed.values())
            result.stats_recomputed += s.stats_n is not None
            result.ineligible += len(s.ineligible)
            result.retired += len(s.retired)
            result.evictions_due += bool(s.evict)
        if not result.stores:
            pass_context.mark_idle()
        rec.outcome = {
            "items_planned": result.stores,
            "items_done": result.swept,
            "rows_written": result.rows_reclaimed,
            "stats_recomputed": result.stats_recomputed,
            "ineligible": result.ineligible,
            "retired": result.retired,
            "evictions_due": result.evictions_due,
            "errors": len(result.errors),
        }
    return result
