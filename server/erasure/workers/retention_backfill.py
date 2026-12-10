"""Retention backfill worker: sets every row's retention stamps from the directory before
a table's TTL reads them, then lets the reconcile pass switch that table to the clause
that reads them.

It starts once no live process runs a build older than this release, and walks each
(table, stamp) the table's clause would read that has no finished marker, one range at
a time: it submits the range's ALTER UPDATE, finds it by its tag at a later pass, then
records each namespace and org default of the range whose change the statement covered
in the restamp ledger and moves the marker's resume point past the range. A change the
statement may not have seen stays pending, for the restamp worker. A leader change, a
crash or a rerun resumes at the marker, and a range sent twice writes the same values.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from server.core.ch import get_client, statement_timeout
from server.core.datetimes import naive_utc_now
from server.core.retention_stamps import EPOCH
from server.erasure.domain.retention_restamp import Entry
from server.erasure.store import retention_backfill as store
from server.erasure.store import retention_restamp as restamp_store
from server.erasure.store.mutations import (
    MutationFailed,
    kill_mutation,
    latest_mutation,
    submit_mutation,
)
from server.erasure.workers.retention_recalc import ledger_turn
from server.settings import settings
from server.storage import retention_overrides, retention_state
from server.workers.status import record_pass

log = logging.getLogger(__name__)


async def run_pass() -> dict[str, Any]:
    """One pass over every (table, stamp) whose backfill has not finished. The
    supervisor runs it only in the lease holder; on a ClickHouse-only deployment it
    does nothing (`retention_state.stamped_clauses`)."""
    async with ledger_turn:
        return await _run_pass()


async def _run_pass() -> dict[str, Any]:
    with record_pass("retention_backfill") as rec:
        if not retention_state.stamped_clauses():
            rec.outcome = {"skipped": "the TTL clauses name each namespace"}
            return rec.outcome
        ch = get_client()
        if await retention_state.older_build_live(ch):
            rec.outcome = {"waiting": "a live process runs an older build"}
            return rec.outcome
        warm = await retention_overrides.warm_volume_tables(ch, settings)
        markers = await store.markers(ch=ch)
        wanted = {
            (t.table, stamp)
            for t in retention_overrides.TARGETS
            for stamp in retention_overrides.stamp_targets(t.table, warm)
        }
        outcome: dict[str, Any] = {}
        failed: Exception | None = None
        for key, marker in markers.items():
            if key not in wanted and marker.started_at > EPOCH:
                # Restamps stop keeping this stamp current: a later re-entry backfills it
                # again.
                await store.write_marker(store.Marker(*key), ch=ch)
        for table, stamp in sorted(wanted):
            marker = markers.get((table, stamp)) or store.Marker(table, stamp)
            if marker.finished:
                continue
            try:
                outcome[f"{table}:{stamp}"] = await backfill_step(ch, marker)
            except Exception as e:  # one table must not stop the others
                log.exception("retention_backfill: %s %s", table, stamp)
                outcome[f"{table}:{stamp}"] = "failed"
                failed = failed or e
        pending = len([k for k in wanted if not markers.get(k, store.Marker(*k)).finished])
        retention_state.publish(
            "retention_backfill", "backfill_pending_tables", {(): float(pending)}
        )
        rec.outcome = outcome
        if failed is not None:
            raise failed
    return outcome


def _tag(marker: store.Marker, r: store.Range) -> str:
    raw = f"{marker.table}|{marker.stamp}|{r.lo}|{r.hi}".encode()
    return f"retention-backfill:{hashlib.sha256(raw).hexdigest()[:32]}"


async def backfill_step(ch: Any, marker: store.Marker) -> str:
    """Advance one (table, stamp): record the range whose statement finished and submit
    the next one, or leave a running one be."""
    if marker.started_at == EPOCH:
        marker = replace(marker, started_at=naive_utc_now())
        await store.write_marker(marker, ch=ch)
    since = marker.started_at - timedelta(seconds=retention_state.CLOCK_MARGIN_S)
    while True:
        r = await store.next_range(marker.stamp, (marker.next_org, marker.next_namespace), ch=ch)
        tag = _tag(marker, r)
        row = await latest_mutation(marker.table, tag, since=since, ch=ch)
        if row is None:
            set_clause, where, params = store.range_sql(marker.stamp, r)
            with statement_timeout(settings.ch_timeout_ddl_s):
                await submit_mutation(
                    marker.table,
                    mutation=f"UPDATE {set_clause}",
                    where=where,
                    params=params,
                    tag=tag,
                    ch=ch,
                )
            return "submitted"
        if not int(row.get("is_done") or 0):
            reason = str(row.get("latest_fail_reason") or "")
            if reason:
                await kill_mutation(marker.table, str(row.get("mutation_id") or ""), ch=ch)
                raise MutationFailed(f"{tag} on {marker.table} failed: {reason}")
            return "running"
        await _cover(ch, marker.table, r, row["create_time"])
        if r.hi is None:
            await store.write_marker(
                replace(marker, finished_at=naive_utc_now(), next_org="", next_namespace=""),
                ch=ch,
            )
            log.info("retention_backfill: %s %s finished", marker.table, marker.stamp)
            return "finished"
        marker = replace(marker, next_org=r.hi[0], next_namespace=r.hi[1])
        await store.write_marker(marker, ch=ch)


async def _cover(ch: Any, table: str, r: store.Range, created: datetime) -> None:
    """Record in the ledger each change of the range the statement wrote: every one made
    an eligibility delay before it was submitted, so no row stamped from an older value
    can land after it. A later one stays pending."""
    cutoff = _naive(created) - timedelta(seconds=retention_state.eligibility_delay_s())
    changed = [i for i in (*r.pairs, *r.orgs) if EPOCH < i.changed_at <= cutoff]
    if not changed:
        return
    found = await store.ledger_rows(table, [(i.org, i.namespace) for i in changed], ch=ch)
    entries = []
    for i in changed:
        entry = found.get((i.org, i.namespace)) or Entry(
            org=i.org, namespace=i.namespace, changed_at=i.changed_at, days=i.days
        )
        entries.append(store.covered(entry, i.changed_at))
    await restamp_store.record(table, entries, ch=ch)


def _naive(value: Any) -> datetime:
    return value.replace(tzinfo=None) if isinstance(value, datetime) else EPOCH
