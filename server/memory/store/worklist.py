"""The ranking read of a namespace's worklist: the live rows that wait for a person's
decision, each under its kind, most served key first.

One statement per call. It reads `loom.memory` under FINAL without the value column,
tags each row with the kinds whose predicate it meets, joins the key's served reads over
the window (`served.BY_KEY_SQL`) and keeps `lim` rows of each kind after the order, with
the kind's whole count beside every row.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.trust import STALE_SQL
from server.memory.store.served import BY_KEY_SQL

# Kind → the predicate over a live `loom.memory` row that puts it in the kind. The names
# and their order are those of the `row` kinds of `server.memory.domain.worklist.KINDS`.
# The conflict and proposal predicates are the Review queue badge's
# (`conflicts.count_review`). A proposed row is never a stale verification; a conflicted
# one can be, and is then a row of each kind.
KIND_SQL: dict[str, str] = {
    "conflict": "status = 'conflicted'",
    "stale_verification": "status IN ('active', 'conflicted') AND " + STALE_SQL,
    "proposal": "status = 'proposed'",
}

# The limit binds as `lim`: the oldest supported native client refuses a parameter named
# `limit`. The id is selected as `id`: an alias named memory_id would shadow the column.
_RANKED_SQL = """
    SELECT w.kind AS kind, toString(w.memory_id) AS id, w.memory_key AS memory_key,
           w.agent AS agent, w.user_id AS user_id, w.session_id AS session_id,
           w.version AS version, w.redacted_at AS redacted_at,
           w.source_class AS source_class, w.sensitivity AS sensitivity,
           w.updated_at AS updated_at,
           w.verified_by AS verified_by, w.verified_at AS verified_at,
           ifNull(s.served, 0) AS served_count, ifNull(s.agents, 0) AS served_agents,
           if(s.served > 0, s.last_at, NULL) AS last_served_at,
           count() OVER (PARTITION BY w.kind) AS total
    FROM (
        SELECT memory_id, memory_key, agent, user_id, session_id, version, redacted_at,
               source_class, sensitivity, updated_at, verified_by, verified_at,
               arrayJoin(arrayFilter(k -> k != '', [{kinds}])) AS kind
        FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
          AND ({waiting}){scope}
    ) AS w
    LEFT JOIN ({served}) AS s ON s.memory_key = w.memory_key
    ORDER BY served_count DESC, updated_at ASC, w.memory_id ASC
    LIMIT {lim:UInt32} BY kind
"""


def _statement(scope_sql: str) -> str:
    kinds = ", ".join(f"if({predicate}, '{kind}', '')" for kind, predicate in KIND_SQL.items())
    return (
        _RANKED_SQL.replace("{kinds}", kinds)
        # Each predicate in its own parentheses: one may hold an OR of its own.
        .replace("{waiting}", " OR ".join(f"({predicate})" for predicate in KIND_SQL.values()))
        .replace("{served}", BY_KEY_SQL)
        .replace("{scope}", scope_sql)
    )


async def ranked(
    org: str,
    namespace: str,
    since: date,
    limit: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """At most `limit` waiting rows of each kind, ordered by the key's served reads on
    the days after `since` (most first), then the oldest write, then the id. Each row
    carries its kind's whole count (`total`), its attestation (`verified_by`,
    `verified_at`) and the columns `lifecycle.served_rows` reads: the identity tuple,
    `version` and `redacted_at`. `scope` bounds both reads of
    `loom.memory`: the waiting rows and the copies whose served reads are summed."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "since": since, "lim": int(limit)}
    rows = await (ch or _default_client()).query_all(
        _statement(scope_and(scope, params)), params=params
    )
    return [{**r, "org": org, "namespace": namespace} for r in rows]
