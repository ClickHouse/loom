"""Each org's live memory heads and live knowledge sources under the Postgres authority
(docs/architecture/org-quotas.md, "Usage under the Postgres authority").

A commit that changes how many live heads an org holds adds its net change to one of
`USAGE_SHARDS` rows of loom.org_usage_counts in its own transaction (`apply`), and that
statement is the limit's check: a commit that would take a counted org past its limit
writes nothing and raises QUOTA_EXCEEDED. An org is counted once the `org_usage_recount`
worker has counted its live heads (`recount`), which sets `counted_at` on shard 0; until
then its commits apply their deltas and check nothing, as during a rolling upgrade.
"""

from __future__ import annotations

import zlib
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from server.core import instances, org_quota, pg
from server.core.errors import QuotaExceededError

# The ClickHouse marker migration of the first build whose commits apply deltas: the
# recount waits until no live process runs an older one (182_org_usage_counts_gate.sql).
GATE_MIGRATION = 182
# not a setting: the rows each check sums, over which an org's commits spread their locks
USAGE_SHARDS = 16

# One statement, the commit's last: the org's sum and whether it is counted, read from
# the same rows, and the delta applied unless it would take a counted org past its limit
# ($5, NULL for none) net of the heads the op retires next ($6). A pair's first delta goes
# to shard 0, so every pair has the row `_DUE` reads.
_APPLY = """
WITH cur AS (
    SELECT coalesce(sum(n), 0)::bigint AS n, max(counted_at) AS counted_at, count(*) AS rows
    FROM loom.org_usage_counts WHERE org = $1 AND unit = $2
), up AS (
    INSERT INTO loom.org_usage_counts AS u (org, unit, shard, n)
    SELECT $1, $2, CASE WHEN cur.rows = 0 THEN 0 ELSE $3::smallint END, $4::bigint FROM cur
    WHERE $5::bigint IS NULL OR $4::bigint - $6::bigint <= 0 OR cur.counted_at IS NULL
       OR cur.n + $4::bigint - $6::bigint <= $5::bigint
    ON CONFLICT (org, unit, shard) DO UPDATE SET n = u.n + EXCLUDED.n
    RETURNING 1
)
SELECT cur.n, cur.counted_at, EXISTS (SELECT 1 FROM up) AS applied FROM cur
"""
# The live heads of one org, as each store serves them. The memories count reads each of the
# org's heads (org-quotas.md): liveness is not a filter, which would let the planner read
# the partial index memory_current_newest_live, whose key reads `row`.
_LIVE = {
    org_quota.MEMORIES: (
        "SELECT count(*) FILTER (WHERE (row->>'tombstoned_at') IS NULL) "
        "FROM loom.memory_current WHERE org = $1"
    ),
    org_quota.DOCUMENTS: "SELECT count(*) FROM loom.knowledge_heads WHERE org = $1 AND NOT deleted",
}
# Commutes with every delta committed after the recount's snapshot.
_CORRECT = (
    "INSERT INTO loom.org_usage_counts AS u (org, unit, shard, n, counted_at) "
    "VALUES ($1, $2, 0, $3, now()) "
    "ON CONFLICT (org, unit, shard) DO UPDATE SET n = u.n + EXCLUDED.n, counted_at = now()"
)
_RECOUNT_LOCK = (
    "SELECT pg_try_advisory_lock("
    "hashtextextended('loom.org_usage_recount/' || $1::text || '/' || $2::text, 0))"
)
# What the recount takes next: never counted first, then the oldest count past the interval,
# leaving out the pairs in $3/$4. Each branch is a range of the shard-0 index
# org_usage_counts_due that stops at its LIMIT, so a pass with nothing due reads no pair.
_DUE = """
(SELECT org, unit, counted_at FROM loom.org_usage_counts
 WHERE shard = 0 AND counted_at IS NULL
   AND (org, unit) NOT IN (SELECT * FROM unnest($3::text[], $4::text[]))
 ORDER BY counted_at NULLS FIRST, org, unit LIMIT $2)
UNION ALL
(SELECT org, unit, counted_at FROM loom.org_usage_counts
 WHERE shard = 0 AND counted_at < now() - make_interval(secs => $1)
   AND (org, unit) NOT IN (SELECT * FROM unnest($3::text[], $4::text[]))
 ORDER BY counted_at NULLS FIRST, org, unit LIMIT $2)
LIMIT $2
"""
# An older build's commits change heads uncounted: no sum counted before its last commit
# is checked.
_UNCOUNT = (
    "UPDATE loom.org_usage_counts SET counted_at = NULL "
    "WHERE shard = 0 AND counted_at < now() - make_interval(secs => $1)"
)


async def older_build(ch: Any) -> float:
    """The seconds since a process of a build whose commits keep no counts last beat,
    read afresh from `ch` (`instances.read_below`, which keeps that beat after the
    process is gone). A live process beat within the live window, so this age alone
    tells whether one may still commit."""
    age_ms, _live = await instances.read_below(ch, GATE_MIGRATION)
    return age_ms / 1000


def older_build_margin_s() -> float:
    """How long after its last beat an older build may still commit: a live window while
    its beats fail, then the shutdown drains that run after its stop beat."""
    return instances.live_window_s() + instances.SHUTDOWN_DRAIN_BUDGET_S


def shard(key: str) -> int:
    return zlib.crc32(key.encode("utf-8", "surrogatepass")) % USAGE_SHARDS


async def apply(conn: Any, org: str, unit: str, delta: int, *, key: str) -> None:
    """Add `delta` live heads of `unit` to `org`'s count, in the transaction `conn` holds,
    after its head locks: the counter row is the last lock a commit takes. `key` (the
    commit's first key) picks the shard. A commit that would take a counted org past its
    limit raises QUOTA_EXCEEDED, so the transaction rolls back with nothing written; one
    made inside `org_quota.retiring(k)` counts k against what it adds."""
    if not delta:
        return
    cap = org_quota.limit(org, unit)
    offset = org_quota.retiring_heads()
    row = await conn.fetchrow(_APPLY, org, unit, shard(key), delta, cap or None, offset)
    n = int(row["n"])
    if not row["applied"]:
        org_quota.hold(org, unit)
        raise QuotaExceededError(unit, cap, n, delta - offset, datetime.now(UTC).isoformat())
    if cap and row["counted_at"] is not None and n + delta >= cap:
        org_quota.hold(org, unit)


async def due(
    interval_s: int, limit: int, skip: Iterable[tuple[str, str]] = ()
) -> list[tuple[str, str, bool]]:
    """Up to `limit` (org, unit, counted before) pairs to recount, none of `skip`: every
    pair never counted, then those counted longer than `interval_s` ago, oldest first.
    An org that committed no change of its live heads has no row and needs no count."""
    orgs, units = [o for o, _ in skip], [u for _, u in skip]
    rows = await pg.fetch(_DUE, float(interval_s), limit, orgs, units)
    return [(r["org"], r["unit"], r["counted_at"] is not None) for r in rows]


async def uncount(older_than_s: float) -> int:
    """Mark not counted every org counted more than `older_than_s` seconds ago (all of
    them when it is negative), so its limit is not checked until it is counted again;
    the number of orgs and units marked."""
    return int((await pg.execute(_UNCOUNT, float(older_than_s))).split()[-1])


async def recount(org: str, unit: str, *, timeout_s: float) -> int | None:
    """Count `org`'s live heads of `unit` and its counter sum at one snapshot, then add the
    difference to shard 0 and mark the org counted; the difference (0 when every commit
    applied its delta), or None when another recount of the pair runs, whose correction
    this one would add twice. `timeout_s` bounds the count (0: none), whose snapshot holds
    back the vacuum horizon of every table while it runs."""
    async with pg.dedicated(
        statement_timeout_ms=int(timeout_s * 1000), session_class="long"
    ) as conn:
        # Held by the session, so released when it closes.
        if not await conn.fetchval(_RECOUNT_LOCK, org, unit):
            return None
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            live = int(await conn.fetchval(_LIVE[unit], org))
            summed = int(await conn.fetchval(org_quota.COUNT_SQL, org, unit))
        drift = live - summed
        await conn.execute(_CORRECT, org, unit, drift)
    return drift
