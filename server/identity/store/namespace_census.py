"""Namespace registry census — who holds live memory without an owner row,
whether a name is in use with or without one, and which registered bench
namespaces have gone idle.

The SQL lives here so the `namespace_gc` worker, `loom namespaces-gc` and
`loom namespaces-adopt` read the same statements. The invariants census in
`server.observability.otel_probes` counts unregistered names in its own pass, and an
integration test holds it equal to `UNREGISTERED_LIVE_SQL`. The in-use lookup for a
name registered as new lives here beside them.
"""

from __future__ import annotations

from typing import Any

from server.core.grant_sql import LIVE_GRANT
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.census import BenchGcCandidate, UnregisteredNamespace

# Every (org, namespace) holding a live memory row and no loom.namespaces row
# of any version. The registry is small (about a thousand rows); the memory
# side is one GROUP BY over the live rows (0.1 s at 830k rows).
UNREGISTERED_LIVE_SQL = """
SELECT m.org AS org, m.namespace AS namespace, count() AS live_rows,
       max(m.created_at) AS last_write
FROM loom.memory AS m FINAL
LEFT ANTI JOIN (SELECT org, namespace FROM loom.namespaces) AS n
  ON m.org = n.org AND m.namespace = n.namespace
WHERE m.tombstoned_at IS NULL
GROUP BY m.org, m.namespace
"""

# Registered `kind = 'bench'` namespaces whose registry row is older than
# {idle:UInt32} hours, so a namespace registered ahead of its first write is never a
# candidate. An empty {org:String} or {nss:Array(String)} narrows nothing. The registry
# is read in its own statement so a pass opens its per-org partitions once.
BENCH_NAMES_SQL = """
SELECT org, namespace, owner_email
FROM loom.namespaces FINAL
WHERE kind = 'bench' AND created_at < now() - INTERVAL {idle:UInt32} HOUR
  AND ({org:String} = '' OR org = {org:String})
  AND (empty({nss:Array(String)}) OR has({nss:Array(String)}, namespace))"""

# Of the bench names in {names}, those that still hold live memory and have not been
# written to for {idle:UInt32} hours: both the newest write mark and the newest live
# memory row must be older than the window. `unmarked` drops the names with a recent
# write mark first, so the memory read covers only names that can still qualify.
# `unmarked` is evaluated twice, a bounded cost: one slice of names and their marks.
BENCH_GC_CANDIDATES_SQL = """
WITH unmarked AS (
    SELECT b.org AS org, b.namespace AS namespace,
           ifNull(w.last_write, toDateTime64(0, 3)) AS last_mark
    FROM (SELECT n.1 AS org, n.2 AS namespace
          FROM (SELECT arrayJoin({names:Array(Tuple(String, String))}) AS n)) AS b
    LEFT JOIN (SELECT org, namespace, max(last_write) AS last_write
               FROM loom.namespace_write_marks
               WHERE (org, namespace) IN {names:Array(Tuple(String, String))}
               GROUP BY org, namespace) AS w
      ON b.org = w.org AND b.namespace = w.namespace
    WHERE last_mark < now64(3) - INTERVAL {idle:UInt32} HOUR
)
SELECT u.org AS org, u.namespace AS namespace, live.live_rows AS live_rows,
       greatest(u.last_mark, toDateTime64(live.last_created, 3)) AS last_write
FROM unmarked AS u
INNER JOIN (SELECT org, namespace, count() AS live_rows, max(created_at) AS last_created
            FROM loom.memory FINAL
            WHERE (org, namespace) IN (SELECT org, namespace FROM unmarked)
              AND tombstoned_at IS NULL
            GROUP BY org, namespace) AS live
  ON u.org = live.org AND u.namespace = live.namespace
WHERE toDateTime64(live.last_created, 3) < now64(3) - INTERVAL {idle:UInt32} HOUR"""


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


# ClickHouse refuses a bound parameter longer than `http_max_field_value_size` (128 KiB
# by default), and the registry keeps every bench name a pass has already purged, so the
# names are bound in slices of at most half that.
_SLICE_BYTES = 64 * 1024


def _slices(names: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    """`names` cut into consecutive runs that each bind under `_SLICE_BYTES`."""
    out: list[list[tuple[str, str]]] = [[]]
    size = 0
    for org, ns in names:
        cost = len(org.encode()) + len(ns.encode()) + 8  # quotes, comma, parentheses
        if out[-1] and size + cost > _SLICE_BYTES:
            out.append([])
            size = 0
        out[-1].append((org, ns))
        size += cost
    return out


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
    bench = await ch.query_all(
        BENCH_NAMES_SQL, {"idle": int(idle_hours), "org": org or "", "nss": list(namespaces)}
    )
    if not bench:
        return []
    owners = {(r["org"], r["namespace"]): r["owner_email"] for r in bench}
    lim = "LIMIT {lim:UInt32}" if limit > 0 else ""
    rows: list[dict[str, Any]] = []
    for names in _slices(list(owners)):
        params: dict[str, Any] = {"idle": int(idle_hours), "names": names}
        if lim:
            params["lim"] = int(limit)
        rows += await ch.query_all(
            f"{BENCH_GC_CANDIDATES_SQL} ORDER BY last_write ASC, namespace {lim}", params
        )
    rows.sort(key=lambda r: (r["last_write"], r["namespace"]))
    if lim:
        rows = rows[:limit]
    return [
        BenchGcCandidate.from_row({**r, "owner_email": owners[(r["org"], r["namespace"])]})
        for r in rows
    ]
