"""The worker counts affected scopes. A signed-in administrator sees only its own org."""

from __future__ import annotations

from typing import Any

from server.core.event_source import served_sql
from server.core.naming import not_reserved_sql
from server.core.repo_base import _CHClient, _default_client

LIMITS = {"max_threads": 2, "max_execution_time": 5, "max_memory_usage": 128 * 1024 * 1024}

# Sum the requests before applying either floor. Several quiet namespaces can
# cross a threshold together even when none of them crosses it on its own.
_WINDOW = "WITH now() AS checked, checked - INTERVAL 15 MINUTE AS since"
_COUNTS = f"""
    SELECT grouping(namespace) = 1 AS whole_org, namespace,
           count() AS requests, countIf(status_class = 'server') AS faults,
           countIf(status_class = 'ok') AS ok,
           countIf(status_class = 'ok' AND latency_ms > budget_ms) AS over_budget,
           requests >= 20 AND faults * 10 > requests AS failing,
           ok >= 20 AND over_budget * 10 > ok AS slow
    FROM loom.agent_events
    WHERE ingested_at >= since AND ts >= since AND ts < checked
      AND kind = 'request' AND slo_class != '' AND mirror_marked = 0
      AND org NOT IN ('', '-', '*') AND namespace NOT IN ('', '-') AND {not_reserved_sql()}
      AND traffic_class NOT IN ('bench', 'background')
"""
_GROUPS = "GROUP BY GROUPING SETS ((org, namespace), (org))"

FLEET_SQL = f"""
    {_WINDOW}
    SELECT countIf(NOT whole_org AND failing) AS failing_namespaces,
           countIf(NOT whole_org AND slow) AS slow_namespaces,
           countIf(whole_org AND failing) AS failing_orgs,
           countIf(whole_org AND slow) AS slow_orgs,
           toUnixTimestamp(checked) AS checked_at
    FROM ({_COUNTS} {_GROUPS})
"""


# Put the org predicate on the ledger read, before grouping. Only the org row
# can have a null namespace. Keep it even when the namespace list fills up. A request filed
# through a row the caller may not read counts only when the caller is served it
# (`event_reads.served_labels`).
def org_sql(scope_where: str) -> str:
    return f"""
    {_WINDOW}
    SELECT if(whole_org, NULL, namespace) AS alert_namespace, requests, faults, ok,
           over_budget, failing, slow
    FROM ({_COUNTS} AND org = {{org:String}} {scope_where} AND {served_sql()} {_GROUPS})
    WHERE failing OR slow
    ORDER BY whole_org DESC, faults DESC, over_budget DESC, namespace
    LIMIT 21
"""


async def org_alerts(
    org: str, scope_where: str, scope_params: dict[str, Any], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The caller checks authority to read the org whole before this read."""
    from server.observability.store.event_reads import served_labels

    ch = ch or _default_client()
    params = {**scope_params, "org": org}
    labels = await served_labels(
        org,
        f"org = {{org:String}} AND ts >= now() - INTERVAL 15 MINUTE {scope_where}",
        params,
        ch=ch,
    )
    return await ch.query_all(org_sql(scope_where), params={**params, **labels}, settings=LIMITS)
