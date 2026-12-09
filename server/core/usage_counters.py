"""The usage counters a ClickHouse read of `loom.memory` serves.

A `loom.memory` row's `evidence_count`, `recall_count` and `last_recalled_at` are what
its write left there: the defaults, what a revision carried from the row before it, or
what a bulk import seeded. The usage since lives in `loom.memory_usage_totals`, which the
usage events' materialized view sums per (org, namespace, memory_id); a memory keeps its
id across revisions, so the totals cover every version of it. A read serves each counter
as the greater of the two, the rule the usage fold applies to Postgres's counter rows
(`usage_fold._counters`): evidence counts the first write plus each evidence event,
recall each recall credit, and the last recall is the later time.

The statement reads `loom.memory` without a table alias and joins `usage_join(...)`; the
expressions below name the row's own columns through the table (`memory.`), so a select
list that renames a column, such as `toString(memory_id) AS memory_id`, cannot capture
them.
"""

from __future__ import annotations

_EPOCH = "toDateTime(0)"

EVIDENCE_COUNT = "greatest(memory.evidence_count, 1 + ifNull(usage_evidence, 0))"
RECALL_COUNT = "greatest(memory.recall_count, ifNull(usage_recalls, 0))"
# The totals hold the epoch for a memory never recalled; the column holds NULL.
LAST_RECALLED_AT = (
    f"nullIf(greatest(ifNull(memory.last_recalled_at, {_EPOCH}), "
    f"ifNull(usage_last_recalled, {_EPOCH})), {_EPOCH})"
)
# The three under their column names, for a select list.
COUNTERS = (
    f"{EVIDENCE_COUNT} AS evidence_count, {RECALL_COUNT} AS recall_count, "
    f"{LAST_RECALLED_AT} AS last_recalled_at"
)


def usage_join(where: str) -> str:
    """LEFT JOIN each `loom.memory` row to its memory's summed usage. `where` scopes the
    totals read (by org, and by namespace where the statement reads one) with the
    statement's own parameters; the totals' columns come out as `usage_*`, so none
    shadows a `loom.memory` column."""
    return f"""
        LEFT JOIN (
            SELECT org AS usage_org, namespace AS usage_namespace, memory_id AS usage_mid,
                   sum(evidence_count) AS usage_evidence,
                   sum(recall_count) AS usage_recalls,
                   max(last_recalled_at) AS usage_last_recalled
            FROM loom.memory_usage_totals
            WHERE {where}
            GROUP BY org, namespace, memory_id
        ) AS usage
          ON usage.usage_org = memory.org AND usage.usage_namespace = memory.namespace
         AND usage.usage_mid = memory.memory_id"""
