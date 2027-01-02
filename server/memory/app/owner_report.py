"""The owner's view of their memory.

The owner of a memory should be able to see how it is stored, who reads it and what it is
worth. Loom already has every table that answers this — `loom.memory` (rows carry
`user_id`), `loom.memory_exposures` (one row per read, the returned keys, the token and
agent that read them) and `loom.memory_usage_totals` (recall / used / harm counts per
memory) — but they are keyed for an operator. This module turns them the other way round:
given a user, what do they own, who read it, how was it used.

Pure SQL over existing tables; no new column, no model call. The caller's
identity is bound by `identity/domain/read_scope` before this runs, so `user_id`
here is already the owner the token may see. The scope is a labelled one
(`OrgScopeFilter.label`): each `loom.memory` read takes the label scope's condition
(`OrgScopeFilter.where`), and the ledger, which holds no label column, the names alone
(`OrgScopeFilter.names_where`).

A ledger row names the keys a read returned, not the rows: a key is unique only per
identity, and a key of the namespace can also name a kept version in its derived shadow,
which a search files under the target's name. So a read counts toward the owner's
`reads` only for a key whose every row, of any status, in the target and in its shadow is
one of the owner's rows the scope admits (`_owned_keys_sql`). A key another user's row,
a row the owner's labels leave out or a shadow row the scope does not read also holds is
counted for no one, since the read may have returned that row.
"""

from __future__ import annotations

from typing import Any

from server.auth.context import OrgScopeFilter
from server.core.naming import MEMORY_FINAL_SKIPS_RESERVED, SHADOW_SUFFIX, target_sql


def _rows_sql(ns: str) -> str:
    """The owner's live rows per namespace and type, under `ns` (` AND <condition>`)."""
    return f"""
SELECT namespace, memory_type, count() AS n
FROM loom.memory FINAL
WHERE org = {{org:String}} AND user_id = {{uid:String}}
  AND status = 'active' AND tombstoned_at IS NULL{ns}
GROUP BY namespace, memory_type
ORDER BY namespace, memory_type
"""


def _reads_sql(names: str, ns: str) -> str:
    """Who read the owner's live rows: the ledger under `names` (` AND <names alone>`),
    each key of a ledger row taken where `_owned_keys_sql` names it under the row's
    target. `namespace` in the outer WHERE is `e.namespace`, by the SELECT alias."""
    return f"""
SELECT e.namespace AS namespace, e.agent AS agent, e.actor AS actor,
       count() AS calls, uniq(k) AS distinct_keys, max(e.ts) AS last_read
FROM loom.memory_exposures AS e
ARRAY JOIN e.returned_keys AS k
WHERE e.org = {{org:String}}
  AND e.ts > now() - INTERVAL {{hours:UInt32}} HOUR{names}
  AND ({target_sql("e.namespace")}, k) IN ({_owned_keys_sql(names, ns)})
GROUP BY e.namespace, e.agent, e.actor
ORDER BY calls DESC, distinct_keys DESC
LIMIT {{lim:UInt32}}
"""


def _owned_keys_sql(names: str, ns: str) -> str:
    """The (target, key) pairs of the owner's keys whose every row, of any status, in the
    target and in its derived shadow is the owner's and admitted under `ns`, and one of
    them live. The rows read are those of the (name, key) pairs the owner holds under
    `names`, each under its target's name and its shadow's: a kept version another person
    holds of the owner's row, or another user's row of the key, lies beside them."""
    target = target_sql()
    return f"""
    SELECT {target} AS target, memory_key FROM loom.memory FINAL
    WHERE org = {{org:String}} AND (namespace, memory_key) IN (
        SELECT arrayJoin([{target}, concat({target}, '{SHADOW_SUFFIX}')]), memory_key
        FROM loom.memory
        WHERE org = {{org:String}} AND user_id = {{uid:String}}{names}
    )
    GROUP BY target, memory_key
    HAVING min(user_id = {{uid:String}}{ns}) = 1
       AND max(status = 'active' AND tombstoned_at IS NULL) = 1
"""


def _usage_sql(names: str, ns: str) -> str:
    """The usage of the owner's live rows per namespace: the totals under `names`
    (` AND <names alone>`), joined to the rows under `ns` by name and id together, since
    one id can be live under a target and in its shadow under labels the reader does not
    hold."""
    return f"""
SELECT m.namespace AS namespace,
       sum(u.recall_count) AS recalls, sum(u.used_count) AS used,
       sum(u.harm_count) AS harm, max(u.last_recalled_at) AS last_recalled
FROM (
    SELECT namespace, memory_id, recall_count, used_count, harm_count, last_recalled_at
    FROM loom.memory_usage_totals
    WHERE org = {{org:String}}{names}
) AS u
INNER JOIN (
    SELECT memory_id, namespace FROM loom.memory FINAL
    WHERE org = {{org:String}} AND user_id = {{uid:String}}
      AND status = 'active' AND tombstoned_at IS NULL{ns}
) AS m ON u.namespace = m.namespace AND u.memory_id = m.memory_id
GROUP BY m.namespace
ORDER BY m.namespace
"""


def build_queries(
    *, org: str, user_id: str, scope: OrgScopeFilter, since_hours: int, limit: int
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    """The three statements and their shared parameters, around `scope`, a labelled
    filter (`context.labelled_scope`, `every_namespace_scope(labelled=True)`). Pure."""
    params: dict[str, Any] = {
        "org": org,
        "uid": user_id,
        "hours": max(1, int(since_hours)),
        "lim": max(1, int(limit)),
        **scope.params,
    }
    ns = scope.where
    return (
        [
            (_rows_sql(ns), params),
            (_reads_sql(scope.names_where, ns), params),
            (_usage_sql(scope.names_where, ns), params),
        ],
        params,
    )


async def owner_report(
    *,
    org: str,
    user_id: str,
    scope: OrgScopeFilter,
    since_hours: int = 720,
    limit: int = 50,
    ch: Any | None = None,
) -> dict[str, Any]:
    """{rows: [...], reads: [...], usage: [...]} for one owner. Each list is a
    list of plain dicts; empty lists when the user owns nothing, and no
    statement runs when `scope` reaches no namespace."""
    from server.core.ch import get_client

    if not scope.accessible:
        return {"rows": [], "reads": [], "usage": []}
    ch = ch or get_client()
    (rows_q, reads_q, usage_q), _ = build_queries(
        org=org, user_id=user_id, scope=scope, since_hours=since_hours, limit=limit
    )
    # Each reads `loom.memory` under FINAL; an org-wide scope skips the reserved names'
    # granules by the table's index.
    rows = [dict(r) for r in await ch.query_all(*rows_q, settings=MEMORY_FINAL_SKIPS_RESERVED)]
    reads = [dict(r) for r in await ch.query_all(*reads_q, settings=MEMORY_FINAL_SKIPS_RESERVED)]
    usage = [dict(r) for r in await ch.query_all(*usage_q, settings=MEMORY_FINAL_SKIPS_RESERVED)]
    return {"rows": rows, "reads": reads, "usage": usage}


__all__ = ["build_queries", "owner_report"]
