"""Namespace registry census — who holds live memory without an owner row,
whether a name is in use with or without one, and which registered bench
namespaces have gone idle.

The SQL lives here so the `namespace_gc` worker, `loom namespaces-gc --worker-pass`
and `loom namespaces-adopt` read the same statements. The invariants census in
`server.observability.otel_probes` counts unregistered names in its own pass, and an
integration test holds it equal to `UNREGISTERED_LIVE_SQL`. The in-use lookup for a
name registered as new lives here beside them.
"""

from __future__ import annotations

from typing import Any

from server.core.grant_sql import LIVE_GRANT
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.census import BenchGcCandidate, UnregisteredNamespace

# Every (org, namespace) holding a live memory row and no loom.namespaces row of any
# version: a FINAL scan of every tenant's memory, run by hand from `loom namespaces-adopt`.
UNREGISTERED_LIVE_SQL = """
SELECT m.org AS org, m.namespace AS namespace, count() AS live_rows,
       max(m.created_at) AS last_write
FROM loom.memory AS m FINAL
LEFT ANTI JOIN (SELECT org, namespace FROM loom.namespaces) AS n
  ON m.org = n.org AND m.namespace = n.namespace
WHERE m.tombstoned_at IS NULL
GROUP BY m.org, m.namespace
"""

# Each `IN bench` builds its own set and `marks` is inlined at both references, so a pass
# reads the registry three times and the bench names' write marks twice. The NOT IN drops
# names with a recent mark before the memory read.
BENCH_GC_CANDIDATES_SQL = """
WITH bench AS (
    SELECT org, namespace FROM loom.namespaces FINAL
    WHERE kind = 'bench' AND created_at < now() - INTERVAL {idle:UInt32} HOUR
      AND ({org:String} = '' OR org = {org:String})
      AND (empty({nss:Array(String)}) OR has({nss:Array(String)}, namespace))
),
marks AS (
    SELECT org, namespace, max(last_write) AS last_mark
    FROM loom.namespace_write_marks
    WHERE (org, namespace) IN bench
    GROUP BY org, namespace
)
SELECT live.org AS org, live.namespace AS namespace, live.live_rows AS live_rows,
       greatest(ifNull(m.last_mark, toDateTime64(0, 3)),
                toDateTime64(live.last_created, 3)) AS last_write
FROM (SELECT org, namespace, count() AS live_rows, max(created_at) AS last_created
      FROM loom.memory FINAL
      WHERE (org, namespace) IN bench
        AND (org, namespace) NOT IN (
            SELECT org, namespace FROM marks
            WHERE last_mark >= now64(3) - INTERVAL {idle:UInt32} HOUR)
        AND tombstoned_at IS NULL
      GROUP BY org, namespace
      HAVING max(created_at) < now() - INTERVAL {idle:UInt32} HOUR) AS live
LEFT JOIN marks AS m ON live.org = m.org AND live.namespace = m.namespace
ORDER BY last_write, namespace"""


async def unregistered_live(
    *, org: str | None = None, ch: _CHClient | None = None
) -> list[UnregisteredNamespace]:
    """One row per unregistered live namespace, largest first."""
    ch = ch or _default_client()
    where = "WHERE org = {org:String}" if org else ""
    params = {"org": org} if org else {}
    rows = await ch.query_all(
        f"SELECT org, namespace, live_rows, last_write FROM ({UNREGISTERED_LIVE_SQL}) "
        f"{where} ORDER BY live_rows DESC, namespace",
        params,
    )
    return [UnregisteredNamespace.from_row(r) for r in rows]


_AT = "org = {org:String} AND namespace = {ns:String}"
# Tables outside the erasure census whose live rows a later owner of the name would
# inherit (a grant, an outside target, a source, a mirror, a tree node, an identity
# link, an open erasure), each with the condition that makes its row live. Every other
# table keyed by namespace is counted by the census or exempt with a reason
# (tests/unit/test_in_use_coverage.py).
STATE_TABLES: dict[str, str] = {
    "loom.namespace_grants": f"FINAL WHERE {_AT} AND {LIVE_GRANT}",
    "loom.memory_webhooks": f"FINAL WHERE {_AT} AND is_deleted = 0",
    "loom.task_inboxes": "FINAL WHERE org = {org:String} AND owner_namespace = {ns:String}"
    " AND is_deleted = 0",
    "loom.knowledge_sources": f"FINAL WHERE {_AT} AND active",
    "loom.query_history_sources": f"FINAL WHERE {_AT} AND tombstoned_at IS NULL",
    # A mirror outlives a deleted name until a namespace erasure: a new owner of the name
    # would inherit its mirrored documents.
    "loom.knowledge_mirrors": f"FINAL WHERE {_AT} AND NOT deleted",
    "loom.code_repos": f"FINAL WHERE {_AT} AND active",
    "loom.qa_sources": "FINAL WHERE org = {org:String} AND active"
    " AND JSONHas(namespaces_json, {ns:String})",
    "loom.collections": f"FINAL WHERE {_AT} AND NOT deleted",
    "loom.sso_links": f"FINAL WHERE {_AT} AND linked = 1",
    # A SQL user granted the name would read a new owner's rows through the SQL surface.
    "loom.sql_access": f"FINAL WHERE {_AT} AND granted",
    # An open erasure of the name, alone or in a list (an array or {"namespaces": [...]}),
    # would sweep a new owner's rows as its own.
    "loom.erasure_requests": "FINAL WHERE org = {org:String} AND status != 'completed'"
    " AND ((scope_type = 'namespace' AND scope_value = {ns:String})"
    " OR (scope_type = 'namespace_list' AND has(if(JSONType(scope_value) = 'Array',"
    " JSONExtract(scope_value, 'Array(String)'),"
    " JSONExtract(scope_value, 'namespaces', 'Array(String)')), {ns:String})))",
}

# The census tables a request writes a row about itself in, under the name it names,
# registered or not: a latency reading, an exposure, a search's trace. They record that
# a request ran, not what the namespace holds, so a workload trust makes an agent's
# namespace over them.
REQUEST_TRACES: frozenset[str] = frozenset(
    {
        "loom.events",
        "loom.memory_exposures",
        "loom.read_receipts",
        "loom.search_trace_log",
        "loom.code_search_trace",
        "loom.code_search_outcome",
    }
)


async def in_use(
    org: str, namespace: str, tables: list[str], *, ch: _CHClient | None = None
) -> bool:
    """Whether (org, namespace) holds a row in any of `tables` or a live row in
    `STATE_TABLES`, registered or not. One statement, each branch stopping at one row: a
    census branch filters on (org, namespace), a state branch on its own live condition
    (the few not keyed by (org, namespace) are listed in the sort-key test). A data row
    counts whether or not it is tombstoned, as a stored row of the name."""
    ch = ch or _default_client()
    branches = [f"(SELECT 1 FROM {t} {cond} LIMIT 1)" for t, cond in STATE_TABLES.items()]
    # The table names come from the erasure registry (census.namespace_tables), never
    # from a request.
    branches += [f"(SELECT 1 FROM {table} WHERE {_AT} LIMIT 1)" for table in tables]
    row = await ch.query_one(
        f"SELECT 1 AS in_use FROM ({' UNION ALL '.join(branches)}) LIMIT 1",
        params={"org": org, "ns": namespace},
    )
    return row is not None


async def bench_gc_candidates(
    *,
    idle_hours: int,
    org: str | None = None,
    namespaces: tuple[str, ...] = (),
    limit: int = 0,
    ch: _CHClient | None = None,
) -> list[BenchGcCandidate]:
    """Registered bench namespaces idle past `idle_hours` that still hold
    live memory, oldest write first. `org` / `namespaces` narrow the scan
    (the CLI's one-off run); `limit` bounds a pass."""
    ch = ch or _default_client()
    sql = BENCH_GC_CANDIDATES_SQL
    params: dict[str, Any] = {"idle": idle_hours, "org": org or "", "nss": list(namespaces)}
    if limit > 0:
        sql += "\nLIMIT {lim:UInt32}"
        params["lim"] = limit
    rows = await ch.query_all(sql, params)
    return [BenchGcCandidate.from_row(r) for r in rows]
