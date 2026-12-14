"""Under the Postgres authority, meters each org's share of the cell's ClickHouse work and
of each store's bytes. It reads the stores' own records and writes the usage meter
(docs/operations/billing.md, "Cost per org").

Hour H is rolled up from H + 1 h 10 min (`usage_cost.DUE_AFTER`): one read of
`system.query_log` and one of `system.part_log` on every replica, allocated per org
(`usage_cost.allocate`), whose meters (`ch.cpu_us`, `ch.read_mib`, `ch.reads`,
`ch.inserts`, `ch.worker_cpu_us`) are written under the process key
`usage_cost.hour_key(H)`. The publication lanes' statements carry no org, so their share
goes by each org's `pub.rows` of the day so far, which the lanes count. A pass rolls up
the oldest due hours not yet marked, within `LOOKBACK`; a rerun of an hour replaces its
rows, so two leaders for a moment write the same values twice and no lease is needed.

The first pass of each UTC day writes its byte gauges instead (`held.ch_bytes`,
`held.pg_bytes`, `held.bucket_bytes`), once a process a day: a Postgres scan that fails
or times out is logged and left for the next day, so it is not repeated each pass.
ClickHouse-only runs none of it: `usage.month` there reads the request and spend meters.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta

from server.core.ch import get_client
from server.core.repo_base import _CHClient
from server.insights.domain import usage_cost
from server.insights.store import usage
from server.memory.app import pg_lanes
from server.observability import usage_meter
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "usage_cost_rollup"
# not a setting: how far back a missed hour is still rolled up, inside the 30 days the
# shipped ClickHouse configuration keeps query_log and part_log
LOOKBACK = timedelta(days=7)
# not a setting: bounds one pass's reads while it catches up
HOURS_PER_PASS = 24
# The pass deadline, which bounds the day's Postgres scan with room for its writes.
MAX_PASS_S = 900.0
HELD_SCAN_S = 600.0  # not a setting: inside MAX_PASS_S

# The last day this process tried the byte gauges for.
_held_tried: date | None = None


def _now() -> datetime:
    return datetime.now(UTC)


async def run_pass() -> int:
    """The number of hours rolled up, or 1 for a pass that wrote the day's gauges."""
    global _held_tried
    with record_pass(WORKER) as rec:
        ch = get_client()
        now = _now()
        hours = usage_cost.due_hours(now - LOOKBACK, now)
        marked = await usage.marks(ch, (now - LOOKBACK).date())
        today = now.date()
        if (usage_cost.HELD_CH, usage_cost.held_key(today)) not in marked and _held_tried != today:
            _held_tried = today
            await _held(ch, today)
            rec.outcome = {"held": today.isoformat()}
            return 1
        todo = [h for h in hours if (usage_cost.CPU, usage_cost.hour_key(h)) not in marked]
        if not todo:
            pass_context.mark_idle()
        for hour in todo[:HOURS_PER_PASS]:
            await _roll_up(ch, hour)
        if len(todo) > HOURS_PER_PASS:
            pass_context.mark_behind()
        done = min(len(todo), HOURS_PER_PASS)
        rec.outcome = {"hours": done, "left": len(todo) - done}
    return done


async def _roll_up(ch: _CHClient, hour: datetime) -> None:
    end = hour + timedelta(hours=1)
    rows = await usage.read_log(ch, hour, end, lane=pg_lanes.TAG)
    merges = await usage.read_merges(ch, hour, end)
    published = await usage.day_meter(ch, hour.date(), usage_meter.PUB_ROWS)
    meters = usage_cost.allocate(rows, merges, published)
    await usage.write(ch, hour.date(), usage_cost.hour_key(hour), meters)


async def _held(ch: _CHClient, day: date) -> None:
    pg_bytes = await usage.held_pg_bytes(HELD_SCAN_S)
    ch_bytes = await usage.held_ch_bytes(ch)
    bucket = await usage.held_bucket_bytes(ch)
    meters: dict[str, dict[str, int]] = {}
    for meter, held in (
        (usage_cost.HELD_PG, pg_bytes),
        (usage_cost.HELD_CH, ch_bytes),
        (usage_cost.HELD_BUCKET, bucket),
    ):
        for org, n in held.items():
            if n > 0:
                meters.setdefault(org, {})[meter] = n
    # The day's mark, written even when nothing of no org is held.
    meters.setdefault(usage_cost.UNATTRIBUTED, {}).setdefault(usage_cost.HELD_CH, 0)
    await usage.write(ch, day, usage_cost.held_key(day), meters)
