"""Whether a retention lengthening fits the hold lists, and when a change reaches the rows
written before it.

A lengthening on a table whose TTL reads the stamps takes an entry in that table's hold
list until its restamp: at most `HOLD_PAIRS_CAP` namespace entries, of them at most
`retention_hold_pairs_per_org` of one org, and at most `HOLD_ORGS_CAP` org entries, so the
clause stays under the statement bound whatever the names. A lengthening that finds a
list full answers 503 with a Retry-After of the time to that table's next hold restamp.
An org that lengthens more namespaces at once sets its org default instead.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.datetimes import naive_utc_now
from server.core.errors import OverloadedError
from server.settings import settings
from server.storage import retention_overrides, retention_state
from server.storage.retention_state import HOLD_ORGS_CAP, HOLD_PAIRS_CAP, RETENTION

# The earliest a hold run starts after the last one when the hold list fills.
_EARLY_HOLD_S = 3_600  # not a setting: the floor of retention_hold_restamp_interval_s


async def held_tables(ch: Any) -> list[str]:
    """The tables whose TTL reads the retention stamps, and so holds lengthenings."""
    stamped = await retention_overrides.reading_stamps(settings, ch, fresh=True)
    return sorted(t for t, stamps in stamped.items() if RETENTION in stamps)


async def admit(ch: Any, org: str, namespace: str | None) -> None:
    """Refuse a lengthening of `namespace`'s own retention (None: of `org`'s default)
    that a full hold list cannot take, with a Retry-After of the time to the next hold
    restamp of the table that takes longest. A namespace or org already held keeps its
    entry."""
    tables = await held_tables(ch)
    if not tables:
        return  # every clause still names each namespace: a change applies at once
    holds = await retention_state.holds(ch, tables)
    full = []
    for table in tables:
        hold = holds[table]
        if namespace is None:
            if org not in {o.org for o in hold.orgs} and len(hold.orgs) >= HOLD_ORGS_CAP:
                full.append(table)
            continue
        if (org, namespace) in {(p.org, p.namespace) for p in hold.pairs}:
            continue
        of_org = sum(p.org == org for p in hold.pairs)
        if len(hold.pairs) >= HOLD_PAIRS_CAP or of_org >= settings.retention_hold_pairs_per_org:
            full.append(table)
    if not full:
        return
    waits = await _next_hold_restamps(ch, full)
    raise OverloadedError(
        "the retention hold list is full until the next hold restamp; retry then, or set "
        "the org's default retention to lengthen many namespaces at once",
        retry_after_s=max(waits.values()),
    )


async def _next_hold_restamps(ch: Any, tables: list[str]) -> dict[str, int]:
    """Seconds until each table's next hold restamp may start: on the lightweight path
    an hour after the last one (a full list starts it early), else its rewrite run."""
    states = await retention_state.table_states(ch)
    lightweight = await retention_state.lightweight_updates(ch)
    now = naive_utc_now()
    out = {}
    for table in tables:
        state = states.get(table, retention_state.TableState(table))
        if retention_state.rewrite_path(table, lightweight):
            due = state.daily_at + timedelta(seconds=settings.retention_restamp_rewrite_interval_s)
        else:
            due = state.hold_at + timedelta(seconds=_EARLY_HOLD_S)
        # The run starts at the first pass at or after `due`; a past one, at the next.
        wait = max(0.0, (due - now).total_seconds()) + settings.retention_reconcile_interval_seconds
        out[table] = math.ceil(wait)
    return out


async def applies_by(ch: Any, org: str, *, lowers: bool, lengthens: bool) -> datetime | None:
    """When a retention change of `org` (a namespace's own value or the org's default)
    reaches the rows written before it on its slowest table, as an estimate; None for no
    change. A lengthening holds the rows at the next reconcile pass. A lowering reaches
    them after the eligibility delay, the table's next restamp run plus one run per
    share of the org's backlog, and the TTL merge its recalculation schedules."""
    if not (lowers or lengthens):
        return None
    now = naive_utc_now()
    interval = timedelta(seconds=settings.retention_reconcile_interval_seconds)
    if not lowers:
        return (now + interval).replace(tzinfo=UTC)
    merge = timedelta(seconds=await _merge_with_ttl_timeout_s(ch))
    tables = await held_tables(ch)
    if not tables:
        # The next reconcile pass puts it in the clause, its recalculation follows.
        return (now + 2 * interval + merge).replace(tzinfo=UTC)
    states = await retention_state.table_states(ch)
    lightweight = await retention_state.lightweight_updates(ch)
    backlog = await _org_backlog(ch, org, tables)
    delay = timedelta(seconds=retention_state.eligibility_delay_s())
    latest = now
    for table in tables:
        state = states.get(table, retention_state.TableState(table))
        rewrite = retention_state.rewrite_path(table, lightweight)
        every = timedelta(
            seconds=settings.retention_restamp_rewrite_interval_s
            if rewrite
            else settings.retention_restamp_interval_s
        )
        first = max(now + delay, state.daily_at + every)
        share = settings.retention_restamp_pairs_per_org
        extra_runs = max(0, math.ceil(backlog.get(table, 1) / share) - 1)
        latest = max(latest, first + extra_runs * every + interval + merge)
    return latest.replace(tzinfo=UTC)


async def _merge_with_ttl_timeout_s(ch: Any) -> int:
    row = await ch.query_one(
        "SELECT value FROM system.merge_tree_settings WHERE name = 'merge_with_ttl_timeout'"
    )
    return int((row or {}).get("value") or 14_400)


async def _org_backlog(ch: Any, org: str, tables: list[str]) -> dict[str, int]:
    """Per table, the org's changes that the table has not restamped yet."""
    rows = await ch.query_all(
        """
        SELECT n.table_name AS table_name, count() AS n
        FROM (
            SELECT namespace, retention_changed_at AS changed_at,
                   arrayJoin({tables:Array(String)}) AS table_name
            FROM loom.namespaces FINAL
            WHERE org = {org:String} AND retention_changed_at > 0
        ) AS n
        LEFT JOIN (
            SELECT namespace, table_name, done_changed_at
            FROM loom.retention_restamps FINAL
            WHERE org = {org:String}
        ) AS r ON r.namespace = n.namespace AND r.table_name = n.table_name
        WHERE n.changed_at > r.done_changed_at
        GROUP BY table_name
        SETTINGS join_use_nulls = 0
        """,
        params={"org": org, "tables": tables},
    )
    return {str(r["table_name"]): int(r["n"]) for r in rows}
