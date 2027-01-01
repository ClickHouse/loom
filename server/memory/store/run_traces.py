"""loom.search_trace_log by run: the distinct hits the searches under a run served, each a
key with the row it came from, a page at a time, for a read that judges them before it cuts
them (`key_holders.run_keys_served`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.search_types import TraceHit


async def run_trace_keys(
    org: str,
    namespace: str,
    run_id: str,
    after: TraceHit,
    limit: int,
    *,
    since: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[TraceHit]:
    """The distinct hits memory.search returned under `run_id` in `namespace`, each a key
    with the row its trace row names for it (`returned_rows`; none for a row logged before
    the log named rows), in key, namespace and id order, at most `limit` after `after`
    (`TraceHit('')` first). The table is sorted by (org, namespace, ts) with no index on
    the run, so a read with `since` skips the parts and granules of the rows logged before
    it, and one without reads every row the namespace's log keeps (its TTL) to find the
    run's. `since` is cut to the second, as `ts` stores it."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "rid": run_id,
        "after": after.memory_key,
        "after_ns": after.namespace,
        "after_id": after.memory_id,
        "lim": limit,
    }
    logged = ""
    if since is not None:
        logged = " AND ts >= {since:DateTime}"
        params["since"] = since.replace(microsecond=0, tzinfo=None)
    # A row logged before the log named rows holds none: each of its keys pairs with an
    # empty row, as it would with rows of another count. No alias is named `namespace`,
    # which would hide the column.
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT k AS memory_key, r.1 AS row_namespace, r.2 AS row_id
        FROM loom.search_trace_log
        ARRAY JOIN returned_keys AS k,
                   if(length(returned_rows) = length(returned_keys), returned_rows,
                      arrayResize(arrayResize(returned_rows, 0), length(returned_keys))) AS r
        WHERE org = {{org:String}} AND namespace = {{ns:String}}{logged}
          AND run_id = {{rid:String}}
          AND (k, r.1, r.2) > ({{after:String}}, {{after_ns:String}}, {{after_id:String}})
        ORDER BY memory_key, row_namespace, row_id
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [
        TraceHit(str(r["memory_key"]), str(r["row_namespace"] or ""), str(r["row_id"] or ""))
        for r in rows
        if r.get("memory_key")
    ]
