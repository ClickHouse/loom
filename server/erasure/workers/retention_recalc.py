"""Retention recalculation worker: the partitions holding a lowered namespace's rows
recalculate the expiry their parts record.

It acts once the reconcile pass has put the lowering in the table's TTL. A metadata-only
MODIFY TTL leaves each part's recorded expiry as it was, so automatic TTL merges would not
pick the rows until the part merged for another reason (docs/architecture/clickhouse.md,
"Retention stamps"). Nothing in a pass waits on ClickHouse: it submits what is missing
and looks again at the next pass.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any

from server.core.ch import get_client
from server.erasure.store import retention_recalc as store
from server.settings import settings
from server.storage import retention_overrides
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# A round's start and a mutation's create_time can come from two replicas' clocks.
_CLOCK_MARGIN_S = 5  # not a setting: a bound on clock skew between replicas, not a policy


async def recalculate_table(ch: Any, table: str, rows: list[store.Entry]) -> dict[str, int]:
    """One table's step over its due `rows`: start a recalculation of the lowerings its
    TTL now carries, or check the one in flight. Its counts for the pass outcome."""
    if not rows:
        return {}
    started = [e for e in rows if e.in_flight]
    if not started:
        # Read after the lowerings, and as consistently, so the planned clause holds
        # every one of them.
        planned = (await retention_overrides.planned_alters(settings, ch)).get(table)
        if planned is None:
            return await _covered(ch, table, rows)  # no TTL to recalculate under
        if not await retention_overrides.current_ttl_matches(ch, table, planned):
            return {"recalc_waiting": len(rows)}  # the reconcile pass has not altered it yet
        at = await store.server_now(ch=ch)
        started = [
            replace(e, recalc_issued_lowered_at=e.lowered_at, recalc_issued_at=at) for e in rows
        ]
        await store.record(table, started, ch=ch)
    elif not await retention_overrides.current_ttl(ch, table):
        # The TTL was removed since the round started: a recalculation would fail.
        return await _covered(ch, table, started)
    # Only a recalculation created after the lowering was on the table covers it.
    since = min(e.recalc_issued_at for e in started) - timedelta(seconds=_CLOCK_MARGIN_S)
    running = 0
    for partition in await store.partitions(table, started, ch=ch):
        if not await store.check_or_submit_recalculation(table, partition, since=since, ch=ch):
            running += 1
    if running:
        return {"recalc_running": running}
    return await _covered(ch, table, started)


async def _covered(ch: Any, table: str, rows: list[store.Entry]) -> dict[str, int]:
    """Record the lowerings of `rows` as recalculated on `table`. A namespace lowered
    again since its round started stays due for the next round."""
    done = [
        replace(e, recalc_lowered_at=e.recalc_issued_lowered_at if e.in_flight else e.lowered_at)
        for e in rows
    ]
    await store.record(table, done, ch=ch)
    return {"recalculated": len(done)}


async def run_pass() -> dict[str, Any]:
    """One pass over every table under namespace retention. The supervisor runs it only
    in the lease holder. A table that fails is recorded and the others still run; the
    pass then raises its first error."""
    with record_pass("retention_recalc") as rec:
        ch = get_client()
        tables = [
            t.table
            for t in retention_overrides.TARGETS
            if retention_overrides.namespace_retention_applies(t.table)
        ]
        due = await store.due(tables, ch=ch)
        outcome: dict[str, Any] = {}
        failed: Exception | None = None
        for table in tables:
            try:
                outcome[table] = await recalculate_table(ch, table, due.get(table, []))
            except Exception as e:  # one table must not stop the others
                log.exception("retention_recalc: %s", table)
                outcome[table] = {"failed": 1}
                failed = failed or e
        rec.outcome = outcome
        if failed is not None:
            raise failed
    return outcome
