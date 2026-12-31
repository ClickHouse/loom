"""loom.search_trace_log by run: the distinct keys the searches under a run served, a page
at a time, for a read that judges them before it cuts them (`key_holders.run_keys_served`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client


async def run_trace_keys(
    org: str,
    namespace: str,
    run_id: str,
    after: str,
    limit: int,
    *,
    since: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[str]:
    """The distinct keys memory.search returned under `run_id` in `namespace`, in key
    order, at most `limit` after `after` ('' first). The table is sorted by
    (org, namespace, ts) with no index on the run, so a read with `since` skips the parts
    and granules of the rows logged before it, and one without reads every row the
    namespace's log keeps (its TTL) to find the run's. `since` is cut to the second, as
    `ts` stores it."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "rid": run_id,
        "after": after,
        "lim": limit,
    }
    logged = ""
    if since is not None:
        logged = " AND ts >= {since:DateTime}"
        params["since"] = since.replace(microsecond=0, tzinfo=None)
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT k AS memory_key
        FROM loom.search_trace_log ARRAY JOIN returned_keys AS k
        WHERE org = {{org:String}} AND namespace = {{ns:String}}{logged}
          AND run_id = {{rid:String}} AND k > {{after:String}}
        ORDER BY memory_key
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [str(r["memory_key"]) for r in rows if r.get("memory_key")]
