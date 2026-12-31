"""memory.health — is the knowledge base earning its keep?

Reports coverage by type, top recalled entries, silent entries (no recall credit, and not
served to an agent in the last `silent_after_days`) and the staleness of live rows, so a
namespace where most rows are never read shows it. One query over loom.memory FINAL joined
to the summed loom.memory_usage_totals and to loom.memory_served_daily's last
`silent_after_days` days, scoped to the org and the request's namespace condition
(`label_scope`); the served side maps the rows served in that window to their keys. A row
counts as read on its own recall credit or a served row in that window on any live copy of
its key: a read lands on one copy of the key only (the newest inside the reader's scope),
which may not be an active one.

Beside the scan it counts the out-of-date memories, those naming a PR or issue as
unfinished that merged or closed since, and the coverage of the repositories they name
(`staleness.event_*`, `event_ref_reads.event_staleness`), and where the coding agents
saved over the runs closed in the same window (`store_writes`, `health_store_writes`);
`events_only` reports the out-of-date memories alone. It also reports the conflicted
rows in the caller's read scope (`conflicted`): the count the session primer's conflicts
line reads, and `total` beside the Review queue's `open_conflicts`, cached per read
scope for `settings.memory_conflicts_count_ttl_s`, and the weekly rate of user corrections
(`user_corrections`, `user_corrections_ops.user_corrections_rate`), and, under
`events_only` too, the memories resting on a memory that changed after they were written
or last confirmed (`staleness.upstream_*`, `upstream_worklist.count_upstream_flagged`): one
statement where the namespace holds no edge that raises such a note, else a count bounded
by what is left of the op's budget.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from server.core import label_scope, request_work
from server.core.ch import get_client, statement_timeout
from server.core.datetimes import naive_utc_now
from server.core.label_scope import LabelScope
from server.identity.app.request_scope import request_scope
from server.memory.api.models_admin import (
    MemoryHealthIdentity,
    MemoryHealthInput,
    MemoryHealthOutput,
    MemoryHealthStoreWrites,
    UserCorrectionRate,
)
from server.memory.app.conflicts_ops import conflicted_count
from server.memory.app.event_ref_reads import event_staleness
from server.memory.app.health_store_writes import store_write_health
from server.memory.app.upstream_worklist import count_upstream_flagged
from server.memory.app.user_corrections_ops import user_corrections_rate
from server.memory.domain.entity_redecide import WORKER as IDENTITY_PASS
from server.memory.domain.entity_redecide import Cursor, Summary, furthest
from server.memory.domain.request_repo import current_request_repo
from server.memory.store import entity_identity, served
from server.observability import degradations
from server.settings import settings
from server.workers import status_store

log = logging.getLogger(__name__)

# not a setting: seconds of the op's budget the pass state may take, before the latency multiplier
HEALTH_IDENTITY_S: Final = 0.05


def _live_sql(label: LabelScope, params: dict[str, Any]) -> str:
    """The namespace's live rows the request may read (`label`'s namespace condition,
    rendered for `loom.memory`, so the caller's own rows count, its values bound in
    `params`) joined to their usage and to their key's served reads (`served.by_key_sql`).
    The ledgers hold no label column, so they take the namespace names alone, and the usage
    joins a row by its name and id together: one id can be live under the target and in its
    shadow, under labels the reader does not hold."""
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    keys = label_scope.key_sql(label, params, table="loom.memory")
    # per key, over every live copy: a read lands on the newest copy, which may be one the
    # active rows leave out (rejected, a duplicate)
    served_per_key = served.by_key_sql(label, params, "")
    return f"""
    SELECT m.memory_id AS memory_id, m.memory_key AS memory_key,
           m.memory_type AS memory_type, m.created_at AS created_at,
           m.expires_at AS expires_at, m.valid_to AS valid_to,
           m.invalid_at AS invalid_at, m.pinned AS pinned,
           m.last_reinforced_at AS last_reinforced_at,
           m.value_chars AS value_chars,
           coalesce(u.recall_count, 0) AS recall_count,
           coalesce(u.used_count, 0) AS used_count,
           coalesce(u.harm_count, 0) AS harm_count,
           u.last_recalled_at AS last_recalled_at,
           coalesce(s.served, 0) AS served_count
    FROM (
        SELECT namespace, memory_id, memory_key, memory_type, created_at,
               expires_at, valid_to, invalid_at, pinned, last_reinforced_at,
               length(value) AS value_chars
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names}
          AND tombstoned_at IS NULL AND status = 'active'
    ) AS m
    LEFT JOIN (
        SELECT namespace, memory_id, sum(recall_count) AS recall_count,
               sum(used_count) AS used_count, sum(harm_count) AS harm_count,
               max(last_recalled_at) AS last_recalled_at
        FROM loom.memory_usage_totals
        WHERE org = {{org:String}} AND {keys}
        GROUP BY namespace, memory_id
    ) AS u ON u.namespace = m.namespace AND u.memory_id = m.memory_id
    LEFT JOIN ({served_per_key}) AS s ON s.memory_key = m.memory_key
"""


def footprint(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure: how much the live rows hold. `value_chars` is the summed length of every
    stored value; `value_tokens_est` is chars/4, an estimate (named so), never a tokenizer
    count. A bench reads the memory footprint back from here instead of paging
    memory.list, which is scoped to one identity tuple."""
    chars = sum(int(r.get("value_chars") or 0) for r in rows)
    return {
        "value_chars": chars,
        "value_tokens_est": chars // 4,
        "tokens_per_row_est": round(chars / 4 / len(rows), 1) if rows else 0.0,
    }


def summarise(rows: list[dict[str, Any]], *, silent_after_days: int, top_k: int) -> dict[str, Any]:
    """Pure: the health figures from joined (memory × usage) rows."""
    cutoff = naive_utc_now() - timedelta(days=silent_after_days)
    live = len(rows)

    def _read(r: dict[str, Any]) -> bool:
        """The row's own recall credit, or a served row on any live copy of its
        key (`served_count` is the key's: a read lands on one copy only)."""
        return int(r.get("recall_count") or 0) > 0 or int(r.get("served_count") or 0) > 0

    recalled = [r for r in rows if int(r.get("recall_count") or 0) > 0]
    used = sum(1 for r in rows if int(r.get("used_count") or 0) > 0)
    # Relied on in a run that ended badly. A row both used and harmed is a candidate for
    # review, not deletion.
    harmed = sum(1 for r in rows if int(r.get("harm_count") or 0) > 0)
    silent_rows = [r for r in rows if not _read(r)]
    silent_older = sum(
        1
        for r in silent_rows
        if isinstance(r.get("created_at"), datetime)
        and r["created_at"].replace(tzinfo=None) < cutoff
    )
    by_type: dict[str, dict[str, int]] = {}
    for r in rows:
        t = str(r.get("memory_type") or "")
        d = by_type.setdefault(t, {"live": 0, "recalled": 0})
        d["live"] += 1
        if _read(r):
            d["recalled"] += 1
    top = sorted(recalled, key=lambda r: (-int(r["recall_count"]), -int(r.get("used_count") or 0)))
    return {
        "staleness": staleness(rows),
        "footprint": footprint(rows),
        "live": live,
        "recalled_ever": sum(1 for r in rows if _read(r)),
        "used_ever": used,
        "harmed_ever": harmed,
        "silent": len(silent_rows),
        "silent_older": silent_older,
        "silent_share": round(len(silent_rows) / live, 4) if live else 0.0,
        "silent_after_days": silent_after_days,
        "by_type": [
            {"memory_type": t, **v}
            for t, v in sorted(by_type.items(), key=lambda kv: (-kv[1]["live"], kv[0]))
        ],
        "top_recalled": [
            {
                "memory_key": str(r.get("memory_key") or ""),
                "memory_type": str(r.get("memory_type") or ""),
                "recall_count": int(r["recall_count"]),
                "used_count": int(r.get("used_count") or 0),
                "harm_count": int(r.get("harm_count") or 0),
                "last_recalled_at": r.get("last_recalled_at"),
            }
            for r in top[:top_k]
        ],
    }


# Age buckets for the staleness distribution (days since created_at).
_AGE_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("lt7d", 0, 7),
    ("d7_30", 7, 30),
    ("d30_90", 30, 90),
    ("gt90d", 90, None),
)


def staleness(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure: the staleness distribution of live rows: age buckets, and how many carry a
    validity end, an expiry or a pin. When almost no row has a validity end, an `as_of`
    read over active rows answers the same as latest; this makes that visible."""
    now = naive_utc_now()
    live = len(rows)

    def _dt(v: Any) -> datetime | None:
        return v.replace(tzinfo=None) if isinstance(v, datetime) else None

    ages = [(now - c).days for r in rows if (c := _dt(r.get("created_at"))) is not None]
    by_age = {name: 0 for name, _lo, _hi in _AGE_BUCKETS}
    for a in ages:
        for name, lo, hi in _AGE_BUCKETS:
            if a >= lo and (hi is None or a < hi):
                by_age[name] += 1
                break
    with_validity_end = sum(
        1
        for r in rows
        if _dt(r.get("valid_to")) is not None or _dt(r.get("invalid_at")) is not None
    )
    with_expiry = sum(1 for r in rows if _dt(r.get("expires_at")) is not None)
    expiring_7d = sum(
        1
        for r in rows
        if (e := _dt(r.get("expires_at"))) is not None and e <= now + timedelta(days=7)
    )
    pinned = sum(1 for r in rows if bool(r.get("pinned")))
    # Days since the row was last reinforced (write-time counts as reinforced);
    # the reinforcement half-life in ranking decays from this moment.
    since_reinforced = [
        (now - lr).days
        for r in rows
        if (lr := _dt(r.get("last_reinforced_at"))) is not None and lr.year > 1971
    ]
    since_reinforced.sort()

    def _pct(xs: list[int], q: float) -> int:
        return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0

    def _share(n: int) -> float:
        return round(n / live, 4) if live else 0.0

    return {
        "by_age": by_age,
        "with_validity_end": with_validity_end,
        "with_validity_end_share": _share(with_validity_end),
        "with_expiry": with_expiry,
        "expiring_7d": expiring_7d,
        "pinned": pinned,
        "days_since_reinforced_p50": _pct(since_reinforced, 0.5),
        "days_since_reinforced_p90": _pct(since_reinforced, 0.9),
    }


async def _live_rows(input: MemoryHealthInput, since: date) -> list[dict[str, Any]]:
    """The live rows joined to their usage, served since the UTC date `since`; none with
    `events_only`."""
    if input.events_only:
        return []
    params: dict[str, Any] = {"org": input.org, "since": since}
    # A version an open publication request lets the caller read is no live row of the
    # namespace for its holder: the request asks that it be shown, not that it be counted.
    label = label_scope.without_requested(await label_scope.scope(input.org, [input.namespace]))
    rows = await get_client().query_all(_live_sql(label, params), params)
    return [dict(r) for r in rows]


async def _store_writes(input: MemoryHealthInput, since: date) -> MemoryHealthStoreWrites | None:
    """Where the coding agents saved, over the runs closed since `since` at 00:00 UTC;
    none with `events_only`."""
    if input.events_only:
        return None
    return await store_write_health(input.org, input.namespace, datetime.combine(since, time.min))


async def _correction_rate(input: MemoryHealthInput) -> UserCorrectionRate | None:
    """The weekly user-correction rate over `correction_weeks`; none with `events_only`."""
    if input.events_only:
        return None
    return await user_corrections_rate(input.org, input.namespace, input.correction_weeks)


async def _event_fields(org: str, namespace: str) -> dict[str, Any]:
    """The `staleness.event_*` fields: the out-of-date memories and the coverage of the
    repositories they name, the request's X-Loom-Repo repository first. {} (every field
    at its default) when they cannot be read, noted as `events_unread`."""
    repo = current_request_repo()
    try:
        found = await event_staleness(org, namespace, repo_tag=f"repo:{repo}" if repo else "")
    except Exception as e:  # noqa: BLE001 — the event fields are one part of the report
        degradations.partial("memory.health", "events_unread", e)
        log.debug("out-of-date memories unread: %s", e)
        return {}
    return found._asdict()


async def _identity(org: str, namespace: str) -> MemoryHealthIdentity | None:
    """The one-time identity pass in the namespace: its summary row when it wrote one,
    else whether its cursor may still reach the namespace. None, noted as
    `identity_unread`, when either read fails or runs past `HEALTH_IDENTITY_S`."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(HEALTH_IDENTITY_S * settings.latency_budget_multiplier) as cut:
            left = (cut.when() or 0.0) - loop.time()
            with statement_timeout(left):
                row = await entity_identity.pass_summary(get_client(), org=org, namespace=namespace)
            if row is not None:
                counts = Summary.parse(row.reason)
                return MemoryHealthIdentity(
                    pass_state="swept" if counts.swept_at else "pending", **asdict(counts)
                )
            left = max((cut.when() or 0.0) - loop.time(), 0.001)
            texts = await status_store.read_resume_cursors(IDENTITY_PASS, timeout_s=left)
    except Exception as e:  # noqa: BLE001 — the pass state is one part of the report
        degradations.partial("memory.health", "identity_unread", e)
        log.debug("identity pass state unread: %s", e)
        return None
    visits = Cursor.parse(furthest(texts)).may_visit(org)
    return MemoryHealthIdentity(pass_state="pending" if visits else "not_needed")


async def handle_memory_health(input: MemoryHealthInput) -> MemoryHealthOutput:
    # The live rows and the event refs take the namespace by its names, the upstream count
    # reads its edges before the walk holds, and the conflicted count may come from the
    # cache: the request decides once, under the scope its reads take, before any part
    # starts, so a scope that cannot be loaded refuses the call before its first statement.
    await request_work.withhold_store_parts_under(
        input.org, await label_scope.scope(input.org, [input.namespace])
    )
    # The served rows' `day` is the UTC date the server wrote; the cutoff is bound in it
    # too, whatever the ClickHouse server's own zone.
    since = naive_utc_now().date() - timedelta(days=input.silent_after_days)
    # Never raises and is cut at its slice; beside the parts below, which may raise.
    identity = asyncio.ensure_future(_identity(input.org, input.namespace))
    try:
        rows, events, conflicted, store_writes, corrections, upstream = await asyncio.gather(
            _live_rows(input, since),
            _event_fields(input.org, input.namespace),
            conflicted_count(input.org, input.namespace),
            _store_writes(input, since),
            _correction_rate(input),
            count_upstream_flagged(input.org, input.namespace, scope=request_scope()),
        )
    except BaseException:
        identity.cancel()
        raise
    report = summarise(rows, silent_after_days=input.silent_after_days, top_k=input.top_k)
    report["staleness"].update(
        events,
        upstream_flagged=upstream.flagged,
        upstream_flagged_lower_bound=upstream.lower_bound,
        upstream_edges=upstream.edges,
    )
    return MemoryHealthOutput(
        **report,
        conflicted=conflicted,
        store_writes=store_writes,
        user_corrections=corrections,
        identity=await identity,
    )
