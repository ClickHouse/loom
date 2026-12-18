"""The admin check's reads of a tracker source: statements that judge its
configuration against its data, run inside `tracker.source.check` and the
operator CLI under the check's deadline, never on a read path.
"""

from __future__ import annotations

from typing import Any

from server.tracker.domain.contract import ContractReport
from server.tracker.domain.scope import AUDIENCE_MAX, CONTAINER_TABLES, ITEM_TABLES
from server.tracker.store.source import qa_intel


def _legs(report: ContractReport, database: str) -> list[str]:
    """One leg per item table (its private rows) and per restricted table the
    source provides, each listing the declared containers it holds."""
    c = "splitByChar('#', source_id)[1]"
    legs = [
        f"SELECT DISTINCT {c} AS c FROM {database}.{table}"
        f" WHERE is_private = 1 AND {c} IN {{containers:Array(String)}}"
        for table in sorted(ITEM_TABLES)
    ]
    legs += [
        f"SELECT DISTINCT {c} AS c FROM {database}.{table}"
        f" WHERE {c} IN {{containers:Array(String)}}"
        for table in sorted(CONTAINER_TABLES)
        if report.provides(table)
    ]
    return legs


async def containers_present(
    credential: str,
    database: str,
    report: ContractReport,
    containers: list[str],
    *,
    max_execution_s: float,
) -> set[str]:
    """Which of `containers` hold a private item row or a restricted row in the
    source: one statement over every table that can hold one, in the source's own
    spelling (`report.rewrite`). Raises what the client raises."""
    if not containers:
        return set()
    sql = report.rewrite(
        f"SELECT c FROM ({' UNION DISTINCT '.join(_legs(report, database))}) LIMIT {AUDIENCE_MAX}",
        database,
    )
    rows: list[dict[str, Any]] = await qa_intel.query_rows(
        sql,
        {"containers": list(containers)},
        credential=credential,
        max_execution_s=max_execution_s,
    )
    return {str(r.get("c") or "") for r in rows} & set(containers)


__all__ = ["containers_present"]
