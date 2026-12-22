"""Patch fold worker: keeps every table's lightweight-update patch parts folded into their
parts within one backup interval.

`BACKUP` copies no patch part, so a value that lives in a patch part alone is lost to a
native backup. Every 60 s a pass reads the partitions holding a patch part that no finished
fold covers (`patch_parts.unfolded`), and submits a fold (`APPLY PATCHES`, per partition)
for each one whose oldest such patch is older than FOLD_AGE, or of a table whose patch
bytes pass half of `max_uncompressed_bytes_in_patches`, oldest first, at most
PARTITIONS_PER_PASS a pass. Nothing waits on a mutation: a pass submits and looks again at
the next pass, and the mutation log holds the state, so two copies find each other's folds.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Final

from server.core import patch_parts, replicas
from server.core.backup_groups import FOLD_AGE
from server.core.ch import get_client
from server.core.replicas import REPLICA_SKEW_S
from server.erasure.store import patch_fold as store
from server.erasure.store import retention_recalc as recalc_store
from server.erasure.store import retention_restamp as rr_store
from server.erasure.store.mutations import MutationFailed
from server.storage import retention_state
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "patch_fold"
# The gauges read as current for three passes.
PASS_S: Final = 60  # not a setting: the registry's fixed interval for this worker
PARTITIONS_PER_PASS: Final = 50  # not a setting: one pass's submissions, oldest first

# Every table this process has seen a patch row of: once folded it reads 0, so its series
# falls instead of ending. Bounded by the schema's tables.
_seen: set[str] = set()


async def run_pass() -> dict[str, int]:
    with record_pass(WORKER) as rec:
        rec.outcome = await fold_pass(get_client())
        return rec.outcome


async def fold_pass(ch: Any) -> dict[str, int]:
    rows = await patch_parts.unfolded(cluster=await replicas.cluster(ch), ch=ch)
    now = await recalc_store.server_now(ch=ch)
    full = set()
    for table in sorted({r.table for r in rows}):
        used, _ = await rr_store.patch_bytes(table, ch=ch)
        if used > await rr_store.patch_limit(table, ch=ch) // 2:
            full.add(table)
    due = sorted(
        (r for r in rows if now - r.oldest >= FOLD_AGE or r.table in full), key=lambda r: r.oldest
    )
    waiting = failed = 0
    for r in due[:PARTITIONS_PER_PASS]:
        # Only a fold created more than the clock margin after the oldest unfolded patch
        # covers it, as `unfolded` reads it: APPLY PATCHES skips a patch written after the
        # fold was created. A fold within the margin costs one more, never a partition
        # left unfolded.
        since = r.oldest + timedelta(seconds=REPLICA_SKEW_S + 1)
        try:
            folded = await store.check_or_submit_fold(r.table, r.partition_id, since=since, ch=ch)
        except MutationFailed as e:
            log.warning("patch_fold: %s", e)
            failed += 1
            continue
        waiting += not folded
    _publish(rows, now)
    return {
        "partitions_unfolded": len(rows),
        "due": len(due),
        "folds_waiting": waiting,
        "folds_failed": failed,
    }


def _publish(rows: list[patch_parts.Unfolded], now: datetime) -> None:
    """The patch gauges per table; a table with nothing left unfolded reads 0."""
    unfolded: dict[str, int] = defaultdict(int)
    oldest: dict[str, datetime] = {}
    for r in rows:
        unfolded[r.table] += r.rows
        oldest[r.table] = min(r.oldest, oldest.get(r.table, r.oldest))
    _seen.update(unfolded)
    tables = sorted(_seen)

    def key(table: str) -> tuple[tuple[str, str], ...]:
        return (("table", table),)

    retention_state.publish(
        WORKER,
        "patch_rows_unfolded",
        {key(t): float(unfolded.get(t, 0)) for t in tables},
        period_s=PASS_S,
    )
    retention_state.publish(
        WORKER,
        "patch_oldest_unfolded_age_seconds",
        {
            key(t): max(0.0, (now - oldest[t]).total_seconds()) if t in oldest else 0.0
            for t in tables
        },
        period_s=PASS_S,
    )
