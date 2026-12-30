"""The usage counters a read of `loom.memory` serves.

A `loom.memory` row's `evidence_count`, `recall_count` and `last_recalled_at` are what
its write left there: the defaults, what a revision carried from the row before it, or
what a bulk import seeded. The usage since lives in `loom.memory_usage_totals`, which the
usage events' materialized view sums per (org, namespace, memory_id); a memory keeps its
id across revisions, so the totals cover every version of it. Every read serves each
counter as the greater of the two, the rule the usage fold applies to Postgres's counter
rows: evidence counts the first write plus each evidence event, recall each recall
credit, and the last recall is the later time. Under the Postgres authority
`memory.get`, `memory.bulk_get` and `memory.list` by score serve those counter rows
instead, one fold pass behind. A statement takes the rule as SQL (`COUNTERS` with
`usage_join`), a read that has the rows already as Python (`raised` over the totals
`totals_of_rows` reads).

The ledger keys a credit by the name it was recorded under. Every writer records a row's
credit under the name the row is stored in, a labelled row's under its target's derived
shadow. A build before that recorded a labelled row's credits under the target's name, and
the ledger keeps them: `credit_owners` says which row each credit counts for.

`loom.memory_usage_totals` is keyed by memory_id, so one writer's memories spread over
every granule of the namespace's totals. A statement that orders one writer's rows by
how much they helped (`usage_score.helped_sql`: `memory.list` by score, the stack's recent
section) joins `folded_join` instead, the score the usage fold last wrote into
`loom.memory_reinforcement`, whose key leads with the writer, and raises the rows it
serves to the totals by id. Under the Postgres authority the score list serves its
heads' counter rows instead, in the same order.

The statement reads `loom.memory` without a table alias and joins `usage_join(...)`; the
expressions below name the row's own columns through the table (`memory.`), so a select
list that renames a column, such as `toString(memory_id) AS memory_id`, cannot capture
them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

from server.core.datetimes import to_naive_utc
from server.core.label_scope import holds_kept_sql
from server.core.naming import SHADOW_SUFFIX, is_shadow, shadow_name_sql, target_of, target_sql

_EPOCH = "toDateTime(0)"

# Each counter's expression, by column name.
COUNTER_COLUMNS = {
    "evidence_count": "greatest(memory.evidence_count, 1 + ifNull(usage_evidence, 0))",
    "recall_count": "greatest(memory.recall_count, ifNull(usage_recalls, 0))",
    # The totals hold the epoch for a memory never recalled; the column holds NULL.
    "last_recalled_at": (
        f"nullIf(greatest(ifNull(memory.last_recalled_at, {_EPOCH}), "
        f"ifNull(usage_last_recalled, {_EPOCH})), {_EPOCH})"
    ),
}
RECALL_COUNT = COUNTER_COLUMNS["recall_count"]
# The three under their column names, for a select list.
COUNTERS = ", ".join(f"{expr} AS {name}" for name, expr in COUNTER_COLUMNS.items())

# The totals a statement joins, by the parameters it already binds: `org` (and `ns`).
_SCOPES = {
    "namespace": "org = {org:String} AND namespace = {ns:String}",
    "org": "org = {org:String}",
    "all": "1",
}


def usage_join(scope: Literal["namespace", "org", "all"]) -> str:
    """LEFT JOIN each `loom.memory` row to its memory's summed usage, reading the totals
    of the statement's namespace, its org, or every org. The totals' columns come out as
    `usage_*`, so none shadows a `loom.memory` column."""
    where = _SCOPES[scope]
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


def folded_join(writer: str = "") -> str:
    """LEFT JOIN each `loom.memory` row of the statement's namespace `ns` and of its derived
    shadow to the score the fold last wrote for its memory into `loom.memory_reinforcement`,
    as `usage_helped` (`usage_score.helped`). `writer`, a predicate over `agent` and
    `user_id` in the statement's own parameters, keeps the read to that writer's rows of the
    table, a prefix of its key.

    The score is that of the memory's last fold, so it lags usage since then. The table
    holds one row per (namespace, agent, user_id, memory_key), in the namespace the memory
    is stored in: of a key the writer holds in two sessions, only the memory the fold wrote
    last takes its score here. The other is ordered by its own row's count, its write's. A
    row joins a folded row of its own name and memory id, so a person's kept version, which
    keeps the shared version's id under the shadow, never takes the shared version's score,
    nor the shared version the kept one's. A folded row that names no memory joins none."""
    where = (
        "org = {org:String} AND namespace IN "
        f"({{ns:String}}, concat({{ns:String}}, '{SHADOW_SUFFIX}'))"
    ) + (f" AND {writer}" if writer else "")
    return f"""
        LEFT JOIN (
            SELECT namespace AS usage_namespace, agent AS usage_agent, user_id AS usage_user,
                   memory_key AS usage_key,
                   argMax(memory_id, version) AS usage_mid,
                   argMax(reinforcement_count, version) AS usage_helped
            FROM loom.memory_reinforcement
            WHERE {where}
            GROUP BY namespace, agent, user_id, memory_key
        ) AS usage
          ON usage.usage_namespace = memory.namespace AND usage.usage_agent = memory.agent
         AND usage.usage_user = memory.user_id AND usage.usage_key = memory.memory_key
         AND usage.usage_mid = memory.memory_id"""


# The summed usage of every memory of one namespace.
SCOPE_TOTALS = """
    SELECT memory_id,
           sum(evidence_count) AS evidence_count,
           sum(recall_count) AS recall_count,
           -- Events other than recalls carry the epoch here.
           nullIf(max(last_recalled_at), toDateTime(0)) AS last_recalled_at
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace = {ns:String}
    GROUP BY memory_id
"""
# The same for some memories, by the name each credit was recorded under, a primary-key
# read: what `owned_totals` takes for rows read without the join.
TOTALS_BY_NAME = """
    SELECT namespace, toString(memory_id) AS mid,
           sum(evidence_count) AS evidence_count,
           sum(recall_count) AS recall_count,
           nullIf(max(last_recalled_at), toDateTime(0)) AS last_recalled_at
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace IN {nss:Array(String)}
      AND memory_id IN {ids:Array(UUID)}
    GROUP BY namespace, memory_id
"""


def credit_names(namespaces: Iterable[str]) -> list[str]:
    """The names the credits of rows stored under `namespaces` are recorded under, each
    once and sorted: each name and, for a derived shadow, its target (`credit_owners`)."""
    return sorted({name for ns in namespaces for name in (ns, target_of(ns))})


def row_credit_names(namespace: str, *, kept: bool) -> list[str]:
    """The names the credits of one row stored under `namespace` are recorded under
    (`credit_owners`): its own and, for a derived shadow's row that is no kept version, its
    target's."""
    return [namespace] if kept or not is_shadow(namespace) else [namespace, target_of(namespace)]


def credit_owners[O](rows: Iterable[tuple[str, str, bool, O]]) -> dict[tuple[str, str], O]:
    """The row each ledger credit counts for, by the (namespace, memory id) the credit was
    recorded under, over `rows` given as (stored namespace, memory id, kept, owner). A
    credit counts for the row of its id stored under its name. A build before every writer
    recorded a row's credit under the name the row is stored in recorded a labelled row's
    under its target's name, so a credit under a target's name also counts for a row of
    the target's derived shadow when no row of `rows` under the target holds that id,
    unless the shadow row is a kept version (`kept`, `label_scope.holds_kept`): stored
    under the identity of the shared row, it keeps the shared row's id, so such a credit is
    the shared row's, and a reader who does not read that row is served none of it."""
    listed = list(rows)
    owners = {(ns, mid): owner for ns, mid, _kept, owner in listed}
    for ns, mid, kept, owner in listed:
        if is_shadow(ns) and not kept:
            owners.setdefault((target_of(ns), mid), owner)
    return owners


# `credit_owners` over the live rows a statement lists, as a ClickHouse expression for its
# select list over `loom.memory`: the name an earlier build's credits of the row are under,
# its target's, for a derived shadow's row that is no kept version and whose id no listed
# row under that target holds, else '', which no credit names. The window spans the rows
# the statement's WHERE keeps.
EARLIER_NAME = (
    f"if({shadow_name_sql()} AND NOT {holds_kept_sql()}"
    f" AND countIf(NOT {shadow_name_sql()}) OVER (PARTITION BY memory_id, {target_sql()}) = 0,"
    f" {target_sql()}, '')"
)


def owned_totals[O](
    totals: Iterable[Mapping[str, Any]], owners: Mapping[tuple[str, str], O]
) -> dict[O, dict[str, Any]]:
    """`TOTALS_BY_NAME`'s rows summed for the row each counts for (`credit_owners`), as
    `raised` takes them: the counts added, the later last recall."""
    summed: dict[O, dict[str, Any]] = {}
    for t in totals:
        owner = owners.get((str(t["namespace"]), str(t["mid"])))
        if owner is None:
            continue
        acc = summed.setdefault(
            owner, {"evidence_count": 0, "recall_count": 0, "last_recalled_at": None}
        )
        acc["evidence_count"] += int(t.get("evidence_count") or 0)
        acc["recall_count"] += int(t.get("recall_count") or 0)
        last, at = acc["last_recalled_at"], t.get("last_recalled_at")
        if at is not None and (last is None or to_naive_utc(at) > to_naive_utc(last)):
            acc["last_recalled_at"] = at
    return summed


def raised(row: Mapping[str, Any], totals: Mapping[str, Any] | None) -> dict[str, Any]:
    """`row`'s three counters as `COUNTERS` serves them, from its `owned_totals` (None when
    it has none)."""
    totals = totals or {}
    last = row.get("last_recalled_at")
    used = totals.get("last_recalled_at")
    if used is not None and (last is None or to_naive_utc(used) > to_naive_utc(last)):
        last = used
    return {
        "evidence_count": max(
            int(row.get("evidence_count") or 0), 1 + int(totals.get("evidence_count") or 0)
        ),
        "recall_count": max(
            int(row.get("recall_count") or 0), int(totals.get("recall_count") or 0)
        ),
        "last_recalled_at": last,
    }
