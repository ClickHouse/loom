"""The reads behind `curator.status`: a namespace's proposal queue in counts, its facts
with a harm report, the keys its failed graded runs relied on, and its facts under a tag.
Every statement names one (org, namespace) and reads no value column or content hash:
the handler reads the hash a finding cites with `finding_evidence.revisions_for`."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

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
_HARMED_SQL = """
    SELECT toString(memory_id) AS id, sum(harm_count) AS harm
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace = {ns:String}
    GROUP BY memory_id
    HAVING harm > 0
    ORDER BY harm DESC, memory_id
    LIMIT {lim:UInt32}
"""

# A run counts once for each key it relied on, as `memory.proposals` counts graded runs.
_FAILED_KEYS_SQL = """
    SELECT key AS memory_key, count() AS fails
    FROM loom.agent_runs FINAL
    ARRAY JOIN arrayDistinct(memories_used) AS key
    WHERE org = {org:String} AND namespace = {ns:String}
      AND grade = 'fail' AND key != ''
    GROUP BY key
    ORDER BY fails DESC, key
    LIMIT {lim:UInt32}
"""

# `AS id`: an alias named memory_id would shadow the column the WHERE reads.
_ROW = "toString(memory_id) AS id, memory_key"
_LIVE = (
    "FROM loom.memory FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND tombstoned_at IS NULL AND status IN {statuses:Array(String)}"
)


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


async def rows_by_id(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    statuses: Sequence[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's live rows among `ids` whose status is one of `statuses`: each
    with its `id` and `memory_key`."""
    if not ids:
        return []
    return await query_all_sliced(
        ch or _default_client(),
        f"SELECT {_ROW} {_LIVE} AND memory_id IN {{ids:Array(UUID)}}",
        {"org": org, "ns": namespace, "statuses": list(statuses), "ids": sorted(set(ids))},
        "ids",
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
