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

from server.auth.revocation import CLOCK_SKEW_S
from server.core.ch import get_client
from server.erasure.store import retention_restamps as store
from server.erasure.store.mutations import MutationFailed
from server.settings import settings
from server.storage import retention_overrides
from server.workers.status import record_pass

log = logging.getLogger(__name__)


async def recalculate_table(ch: Any, table: str) -> dict[str, int]:
    """One table's step: start a recalculation of the lowerings its TTL now carries, or
    check the one in flight. Its counts for the pass outcome."""
    rows = await store.due(table, ch=ch)
    if not rows:
        return {}
    started = [e for e in rows if e.in_flight]
    if not started:
        # Read after the lowerings, so the planned clause holds every one of them.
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
    since = min(e.recalc_issued_at for e in started) - timedelta(seconds=CLOCK_SKEW_S)
    running = 0
    for partition in await store.partitions(table, started, ch=ch):
        if not await store.recalculated(table, partition, since=since, ch=ch):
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
    in the lease holder."""
    with record_pass("retention_recalc") as rec:
        ch = get_client()
        outcome: dict[str, Any] = {}
        for target in retention_overrides.TARGETS:
            if not retention_overrides.namespace_retention_applies(target.table):
                continue
            try:
                outcome[target.table] = await recalculate_table(ch, target.table)
            except MutationFailed as e:
                log.error("retention_recalc: %s: %s", target.table, e)
                outcome[target.table] = {"failed": 1}
        rec.outcome = outcome
    return outcome
