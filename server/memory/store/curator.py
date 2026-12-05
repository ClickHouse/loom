"""The reads behind `curator.status`: a namespace's proposal queue in counts, its facts
with a harm report, the keys its failed graded runs relied on, its facts under a tag,
its pinned facts, the facts served on several days and the `used` labels of its pins.
Every statement names one (org, namespace) and reads no value column or content hash,
only a value's stored length: the handler reads the hash a finding cites with
`finding_evidence.revisions_for`."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient, _default_client, query_all_sliced

# not a setting: bounds one read; a section whose read reaches it answers `too_large`
SCAN_CAP = 2000

_PENDING_SQL = """
    SELECT count() AS pending,
           if(count() = 0, 0, dateDiff('day', min(created_at), now())) AS oldest_days
    FROM loom.memory FINAL
    WHERE org = {org:String} AND namespace = {ns:String}
      AND tombstoned_at IS NULL AND status = 'proposed'
"""

# A fact keeps its `created_at` through every version, so a version written as a proposal
# with a `created_at` inside the window is a proposal filed inside it, whatever its row
# says now. The history holds every version; the distinct count folds them.
_FILED_SQL = """
    SELECT uniqExact(memory_id) AS filed
    FROM loom.memory_versions
    WHERE org = {org:String} AND namespace = {ns:String}
      AND status = 'proposed'
      AND created_at >= now() - INTERVAL 7 DAY
"""

# The audit log's sort key is (org, namespace, event_type, ts): the two decision events
# of the window are two key ranges.
_DECIDED_SQL = """
    SELECT count() AS decided
    FROM loom.audit_log
    WHERE org = {org:String} AND namespace = {ns:String}
      AND event_type IN ('memory.proposal_accept', 'memory.proposal_reject')
      AND ts >= now64(3) - INTERVAL 7 DAY
"""

# `AS id`, not `AS memory_id`: a same-name alias shadows the column the GROUP BY reads.
# Every recall, use and evidence event writes a total with no harm, which cannot change
# the sum: only the totals that hold a report or a retraction are grouped.
_HARMED_SQL = """
    SELECT toString(memory_id) AS id, sum(harm_count) AS harm
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace = {ns:String}
      AND harm_count != 0
    GROUP BY memory_id
    HAVING harm > 0
    ORDER BY harm DESC, memory_id
    LIMIT {lim:UInt32}
"""

# A run counts once for each key it relied on, as `memory.proposals` counts graded runs.
# The empty key is dropped where the keys are unrolled, so the WHERE names no alias.
_FAILED_KEYS_SQL = """
    SELECT key AS memory_key, count() AS fails
    FROM loom.agent_runs FINAL
    ARRAY JOIN arrayFilter(k -> k != '', arrayDistinct(memories_used)) AS key
    WHERE org = {org:String} AND namespace = {ns:String}
      AND grade = 'fail'
    GROUP BY key
    ORDER BY fails DESC, key
    LIMIT {lim:UInt32}
"""

# `AS id`, not `AS memory_id`: a same-name alias shadows the column in every clause.
_ROW = "toString(memory_id) AS id, memory_key"
_LIVE = (
    "FROM loom.memory FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND tombstoned_at IS NULL AND status IN {statuses:Array(String)}"
)

# The table holds one row for a memory, an agent label and a day. A caller chooses its
# agent label, so the days are counted over the memory alone. The sort key bounds the
# read to the namespace, and the month partitions to the window.
_SERVED_DAYS_SQL = """
    SELECT toString(memory_id) AS id, uniqExact(day) AS days
    FROM loom.memory_served_daily
    WHERE org = {org:String} AND namespace = {ns:String}
      AND day > {since:Date}
    GROUP BY memory_id
    HAVING days >= {min_days:UInt32}
    ORDER BY days DESC, memory_id
    LIMIT {lim:UInt32}
"""

# The totals hold one row a memory, so the probe is bounded by the namespace's memories
# and not by its events.
_USAGE_LABELLED_SQL = """
    SELECT 1 AS labelled
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace = {ns:String}
      AND used_count != 0
    LIMIT 1
"""

# A range of the sort key (org, namespace, memory_id, ts) for each id. The table has no
# TTL, so the time bound is what keeps the read from the whole history of a pin. A
# retracted label subtracts its count.
_USED_SQL = """
    SELECT toString(memory_id) AS id, sum(event_count) AS used
    FROM loom.memory_usage_events
    WHERE org = {org:String} AND namespace = {ns:String}
      AND memory_id IN {ids:Array(UUID)}
      AND ts >= now() - toIntervalDay({days:UInt32})
      AND event_type = 'used'
    GROUP BY memory_id
    HAVING used > 0
    LIMIT {lim:UInt32}
"""


async def proposal_queue(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The namespace's pending proposals: how many (`pending`) and the days the oldest
    has waited (`oldest_days`, 0 when none)."""
    row = await (ch or _default_client()).query_one(
        _PENDING_SQL, params={"org": org, "ns": namespace}
    )
    return {k: int((row or {}).get(k) or 0) for k in ("pending", "oldest_days")}


async def proposals_filed(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """Facts first written as a proposal in the last 7 days, decided since or not."""
    row = await (ch or _default_client()).query_one(
        _FILED_SQL, params={"org": org, "ns": namespace}
    )
    return int((row or {}).get("filed") or 0)


async def proposals_decided(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """Proposal decisions (accept or reject) the audit log holds for the last 7 days."""
    row = await (ch or _default_client()).query_one(
        _DECIDED_SQL, params={"org": org, "ns": namespace}
    )
    return int((row or {}).get("decided") or 0)


async def harmed(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory ids with a harm report left after
    retractions, most reports first: each with its `id` and `harm` count."""
    return await (ch or _default_client()).query_all(
        _HARMED_SQL, params={"org": org, "ns": namespace, "lim": int(limit)}
    )


async def failed_keys(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` of the keys the namespace's runs graded `fail` relied on, the key of
    the most runs first: each with its `memory_key` and `fails`, the number of those runs."""
    return await (ch or _default_client()).query_all(
        _FAILED_KEYS_SQL, params={"org": org, "ns": namespace, "lim": int(limit)}
    )


async def rows_by_key(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's live rows under `keys` whose status is one of `statuses`, every
    identity holding one: each with its `id` and `memory_key`. A key is held once by each
    agent, user and session that wrote it, so the read stops at `limit` rows for each
    slice of `keys` it sends."""
    if not keys:
        return []
    return await query_all_sliced(
        ch or _default_client(),
        f"SELECT {_ROW} {_LIVE} AND memory_key IN {{keys:Array(String)}} LIMIT {{lim:UInt32}}",
        {
            "org": org,
            "ns": namespace,
            "statuses": list(statuses),
            "keys": sorted(set(keys)),
            "lim": int(limit),
        },
        "keys",
    )


async def rows_tagged(
    org: str,
    namespace: str,
    tag: str,
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's live rows carrying `tag` whose status is one of
    `statuses`, the last written first: each with its `id` and `memory_key`."""
    return await (ch or _default_client()).query_all(
        f"SELECT {_ROW} {_LIVE} AND has(tags, {{tag:String}}) "
        "ORDER BY version DESC, memory_key LIMIT {lim:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "statuses": list(statuses),
            "tag": tag,
            "lim": int(limit),
        },
    )


async def pinned_rows(
    org: str,
    namespace: str,
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's live pinned rows whose status is one of
    `statuses`, in key order: each with its `id` and `chars`, the stored length of its
    value."""
    return await (ch or _default_client()).query_all(
        f"SELECT toString(memory_id) AS id, value_len AS chars {_LIVE} AND pinned = 1 "
        "ORDER BY memory_key, memory_id LIMIT {lim:UInt32}",
        params={"org": org, "ns": namespace, "statuses": list(statuses), "lim": int(limit)},
    )


async def unpinned_ids(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    statuses: Sequence[str],
    ch: _CHClient | None = None,
) -> set[str]:
    """Those of `ids` that are live rows of the namespace, not pinned, with a status of
    `statuses`."""
    if not ids:
        return set()
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT toString(memory_id) AS id {_LIVE} AND pinned = 0 "
        "AND memory_id IN {ids:Array(UUID)} LIMIT {lim:UInt32}",
        {
            "org": org,
            "ns": namespace,
            "statuses": list(statuses),
            "ids": sorted(set(ids)),
            "lim": len(ids),
        },
        "ids",
    )
    return {str(r["id"]) for r in rows}


async def served_days(
    org: str,
    namespace: str,
    *,
    window_days: int,
    min_days: int,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory ids served on at least `min_days` of the
    last `window_days` days, today among them, the id of the most days first: each with
    its `id` and `days`. Whatever the row is now: the caller keeps the live ones."""
    # `day` is the UTC date a served row is written with; the cutoff is bound in it too.
    since = naive_utc_now().date() - timedelta(days=window_days)
    return await (ch or _default_client()).query_all(
        _SERVED_DAYS_SQL,
        params={
            "org": org,
            "ns": namespace,
            "since": since,
            "min_days": int(min_days),
            "lim": int(limit),
        },
    )


async def usage_labelled(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether any memory of the namespace has a `used` label: false where no caller
    labels what it used."""
    row = await (ch or _default_client()).query_one(
        _USAGE_LABELLED_SQL, params={"org": org, "ns": namespace}
    )
    return row is not None


async def used_since(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    days: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The `used` labels each of `ids` got in the last `days` days, retractions
    subtracted: an id with none left has no entry."""
    if not ids:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        _USED_SQL,
        {"org": org, "ns": namespace, "ids": sorted(set(ids)), "days": int(days), "lim": len(ids)},
        "ids",
    )
    return {str(r["id"]): int(r["used"]) for r in rows}
