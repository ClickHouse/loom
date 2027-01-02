"""The measures `cost.summary` reads beside the ledger: each namespace's bytes on disk
(one replica's `system.parts`, apportioned by row share) and the ClickHouse CPU of the
calls and source turns a summary's rows record (every replica's `system.query_log`,
joined to the ledger by operation and the call tag the server minted for the call).
Index memory is the vector index build rows'
(`server.core.vectors.index.build.graph_bytes_by_namespace`). The handler decides scope
and folds the rows (`server.insights.domain.usage_measures`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Final

from clickhouse_connect.driver.external import ExternalData

from server.core import ch_names, ch_params, pg_mirrors, shard_replaced_tables
from server.core.event_source import ROW_LABELS, STORE_PARTS_WITHHELD, event_source, served_sql
from server.core.replicas import CPU_SQL, on_every_replica
from server.core.repo_base import _CHClient
from server.core.request_ids import CALL_TAG_CHARS
from server.insights.store.cost import MODEL_ENTRY_SQL, scan_source, select_dims

# The schema's tables keyed by org and namespace whose sort key starts with org, so one
# org's rows are a key range. The others hold no namespace's rows to apportion; the
# reference page names what is left out.
STORAGE_TABLES_SQL: Final = """
SELECT name
FROM system.tables
WHERE database = {db:String} AND engine LIKE '%MergeTree'
  AND (sorting_key = 'org' OR startsWith(sorting_key, 'org,'))
  AND total_rows > 0
  AND name IN (SELECT table FROM system.columns WHERE database = {db:String} AND name = 'org')
  AND name IN (
      SELECT table FROM system.columns WHERE database = {db:String} AND name = 'namespace'
  )
ORDER BY name
"""

# The ledger streams with the tag the server minted for each row's call
# (`request_ids.bind_request`, a source turn's `source_context.for_source`), and the labels
# a row carries (`ROW_LABELS`): a call filed through a row the caller may not read counts
# only for a caller that row is served to (`served_sql`, bound by the summary).
_CALL_EVENTS: Final = event_source(extra=("call_tag", ROW_LABELS))

# The CPU of each call tag a statement carries, the third word of its `log_comment`
# (`<op> <request id> <call tag>`, a source turn's `worker.<name>[.turn] st_<hex> <call
# tag>`), over the window, on every replica. The server mints the tag for one call and no
# caller chooses it, so a call's statements join the rows that call filed and no other,
# whatever request id the caller sent. A statement keyed to another org is left out; an
# unkeyed one (auth off, or a worker turn without the Postgres authority's org key) joins by
# its tag alone. Private work sends no call tag (an empty tag, or the op alone under
# `ch.op_named`), nor does a build that mints none, so the length filter drops it and it
# counts nothing. The tag's 32 hex digits are read as the `UUID` the ledger stores it as.
_CALL_CPU_SQL: Final = f"""
    SELECT splitByChar(' ', log_comment)[1] AS operation,
           toUUIDOrZero(splitByChar(' ', log_comment)[3]) AS call_tag,
           sum({CPU_SQL}) AS cpu_us
    FROM {{source}}
    WHERE event_date >= {{from_d:Date}} AND event_date <= {{to_d:Date}}
      AND type != 'QueryStart'
      AND (quota_key = '' OR startsWith(quota_key, {{org_key:String}}))
      AND length(splitByChar(' ', log_comment)[3]) = {CALL_TAG_CHARS}
    GROUP BY operation, call_tag
"""

# The first day of the window each replica's query log holds, the latest of them: compute
# before it is missing on at least one replica.
COMPUTE_FROM_SQL: Final = """
SELECT maxOrNull(first) AS first
FROM (
    SELECT hostName() AS host, min(event_date) AS first
    FROM {source}
    WHERE event_date >= {from_d:Date} AND event_date <= {to_d:Date}
    GROUP BY host
)
"""


async def storage_by_namespace(
    org: str, scope_where: str, scope_params: dict[str, Any], *, ch: _CHClient
) -> dict[str, int]:
    """Each namespace's bytes on disk in `STORAGE_TABLES_SQL`'s tables, in one statement:
    per table, each active part's `bytes_on_disk` times the share of its rows that are the
    namespace's, so the namespaces of a part sum to its bytes. `scope_where` is the
    summary's own fragment on `namespace`. One replica's copy (the one that answers); rows
    a lightweight delete masked count in the part but in no namespace until it merges. A
    mirror's rows are counted as they stand, with no barrier: a stale row holds as many
    bytes."""
    db = ch_names.database()
    # A table content shards replace holds no namespace's rows under the Postgres authority.
    guarded = shard_replaced_tables.guarded()
    listed = await ch.query_all(STORAGE_TABLES_SQL, {"db": db})
    tables = [str(r["name"]) for r in listed if f"{ch_names.SCHEMA}.{r['name']}" not in guarded]
    if not tables:
        return {}
    params: dict[str, Any] = {**scope_params, "org": org, "db": db}
    branches = []
    for i, table in enumerate(tables):
        params[f"t{i}"] = table
        branches.append(
            f"""
            SELECT toString(c.namespace) AS namespace, sum(c.n * p.bytes_on_disk / p.rows) AS bytes
            FROM (
                SELECT _part AS part, namespace, count() AS n
                FROM {ch_names.quote(db)}.{ch_names.quote(table)}
                WHERE org = {{org:String}}{scope_where}
                GROUP BY part, namespace
            ) AS c
            INNER JOIN (
                SELECT name AS part, rows, bytes_on_disk
                FROM system.parts
                WHERE database = {{db:String}} AND table = {{t{i}:String}} AND active AND rows > 0
            ) AS p USING part
            GROUP BY namespace"""
        )
    sql = (
        "SELECT namespace, toInt64(round(sum(bytes))) AS bytes FROM ("
        + " UNION ALL ".join(branches)
        + ") GROUP BY namespace"
    )
    with pg_mirrors.source_read():
        rows = await ch.query_all(sql, params)
    return {str(r["namespace"]): int(r["bytes"]) for r in rows}


def compute_sql(where: str, *, dims: Sequence[str], keys: str, org_admin: bool) -> str:
    """CPU seconds per `dims` of the window's ledger rows `where` admits, each row joined to
    the statements tagged with its operation and call tag. Grouped, it answers only the
    tuples the term `keys` admits (the summary's rows, as `compute_rows` binds them) and
    the total, the row with `whole` 1. `compute_cpu_s` counts a call in each row its ledger
    rows fall in: like `ops`, in each `idp_group` or `model` row it belongs to. The total
    counts it once. Unless the read is an org admin's (`org_admin`), a row that is marked
    or says its call held its store parts back (`STORE_PARTS_WITHHELD`) joins no statement:
    a marked call's work goes to no reader but an org admin and a platform admin, and what
    a held call's statements read depends on rows its caller may not be admitted to. A
    call files its row as it ends, so the row says so itself, and no other call's
    statements carry its tag: the row alone decides, whichever of the org's rows retention
    kept."""
    keyed = select_dims([d for d in dims if d not in ("model", "operation")])
    if "model" in dims:
        model = f"arrayJoin(arrayMap(x -> tupleElement(x, 'model'), {MODEL_ENTRY_SQL})) AS model"
        keyed = ", ".join(filter(None, [keyed, model]))
    grouped = ", ".join(dims)
    named = "".join(f", {d}" for d in dims if d != "operation")
    # Ungrouped, each call is one row of the join already.
    once = "row_number() OVER (PARTITION BY call_tag, operation) = 1" if dims else "true"
    cpu = "toFloat64(sum(c.cpu_us)) / 1e6"
    if dims:
        # `grouping` is 1 on the row aggregated over every dimension: the total.
        selected = (
            f"{grouped}, grouping({dims[0]}) AS whole, "
            f"if(whole = 1, toFloat64(sumIf(c.cpu_us, r.once)) / 1e6, {cpu}) AS compute_cpu_s"
        )
        grouping = f"GROUP BY GROUPING SETS (({grouped}), ()) HAVING whole = 1 OR {keys}"
    else:
        selected, grouping = f"1 AS whole, {cpu} AS compute_cpu_s", ""
    # It reads the keys of `args` alone (`args.keys`), not its values.
    left_out = (
        ""
        if org_admin
        else f"AND mirror_marked = 0 AND NOT has(args.keys, '{STORE_PARTS_WITHHELD}')"
    )
    # The scope's rows build the join's table: they are fewer than the log's statements.
    # `notEmpty(call_tag)` keeps out a row of no call: it stores the zero UUID, which a
    # statement's word of 32 zeros parses to as well.
    return f"""
        SELECT {selected}
        FROM ({_CALL_CPU_SQL}) AS c
        INNER JOIN (
            SELECT call_tag, operation{named}, {once} AS once
            FROM (
                SELECT DISTINCT call_tag, operation{", " + keyed if keyed else ""}
                FROM {scan_source(dims, _CALL_EVENTS)}
                WHERE org = {{org:String}}
                  AND toDate(ts) BETWEEN {{from_d:Date}} AND {{to_d:Date}}
                  AND notEmpty(call_tag)
                  {left_out}
                  {where}
                  AND {served_sql()}
            )
        ) AS r USING (call_tag, operation)
        {grouping}
    """


# ClickHouse's `Date` range: a server reads a parameter outside it as the nearer end, or
# wraps it past the other.
_DATE_FIRST: Final = date(1970, 1, 1)
_DATE_LAST: Final = date(2149, 6, 6)


def _in_date_range(day: date) -> date:
    return min(max(day, _DATE_FIRST), _DATE_LAST)


async def compute_rows(
    where: str,
    params: dict[str, Any],
    *,
    dims: Sequence[str],
    of_rows: Sequence[Mapping[str, Any]],
    org_admin: bool,
    groups: ExternalData | None,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], float]:
    """`compute_sql`'s rows of the dimension tuples `of_rows` hold, so the read returns no
    more rows than the summary did, and its total, each call counted once; `params` are the
    summary's, `org` among them, and `groups` the table its scan sent (`cost.scan_table`).
    The tuples, each as text, are bound in as many parameters as they need, each within one
    form field (`ch_params.one_of`). The window's days are bound within `Date`'s range, so
    no read rests on how the server reads a caller's date outside it."""
    bound = {
        **params,
        "from_d": _in_date_range(params["from_d"]),
        "to_d": _in_date_range(params["to_d"]),
        "org_key": f"{params['org']}:",
    }
    keys = ""
    if dims:
        texts = ", ".join(f"toString({d})" for d in dims)
        tuples = [[str(r[d]) for d in dims] for r in of_rows]
        keys, key_params = ch_params.one_of(f"[{texts}]", tuples, "keys", of="Array(String)")
        bound.update(key_params)
    sql = compute_sql(where, dims=dims, keys=keys, org_admin=org_admin)
    found = await on_every_replica(ch, sql, "system.query_log", bound, external_data=groups)
    rows = [r for r in found if not dims or not r["whole"]]
    total = sum(float(r["compute_cpu_s"]) for r in found if r["whole"])
    return rows, round(total, 6)


async def compute_from(from_date: date, to_date: date, *, ch: _CHClient) -> date | None:
    """`COMPUTE_FROM_SQL`'s day, or None when no replica's log holds a day of the window,
    bound within `Date`'s range."""
    rows = await on_every_replica(
        ch,
        COMPUTE_FROM_SQL,
        "system.query_log",
        {"from_d": _in_date_range(from_date), "to_d": _in_date_range(to_date)},
    )
    first = rows[0]["first"] if rows else None
    return first if isinstance(first, date) else None
