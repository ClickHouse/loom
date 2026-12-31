"""loom.memory_served_daily: how often an agent read returned a memory.

One row per key an agent read op returned, on the newest live row of the key inside
the reader's scope and label condition (`usage.newest_key_ids`); the SummingMergeTree
folds them into one row per (memory, agent, day). Apart from `loom.memory_usage_events`,
whose recall credits rank: no retrieval ranks on this table and the usage fold never
reads it. The namespace worklist orders the rows that wait for a decision by it, and
memory.health counts a key's reads in its silent window by it (`by_key_sql`). A read of
the table counts the rows of the memory heads the request's label condition admits, after
FINAL.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from server.core import label_scope, naming, request_work
from server.core.ch_writes import async_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_and
from server.memory.store.usage import newest_key_ids

TABLE = "loom.memory_served_daily"


async def record_served(
    org: str,
    ns_keys: dict[str, list[str]],
    *,
    agent: str,
    scope: ReadFilters = WHOLE_NAMESPACE,
    label: LabelScope | None = None,
    ch: _CHClient | None = None,
) -> int:
    """One served row per (namespace, memory_key) that resolves to a live row inside
    `scope` and, when given, inside `label`, the reader's label condition
    (`newest_key_ids`); a tombstoned or unknown key is skipped. Returns the rows
    written."""
    from server.core.repo_base import _default_client

    ch = ch or _default_client()
    rows = await newest_key_ids(org, ns_keys, scope=scope, label=label, ch=ch)
    if not rows:
        return 0
    now = naive_utc_now().replace(microsecond=0)
    await ch.insert(
        TABLE,
        [
            {
                "org": org,
                "namespace": str(r["namespace"]),
                "memory_id": str(r["memory_id"]),
                "agent": agent,
                "day": now.date(),
                "served": 1,
                "last_at": now,
            }
            for r in rows
        ],
        settings=async_insert_settings(background=True),
    )
    return len(rows)


# A key's served rows per agent, over its live rows inside the reader's scope (an event
# lands on the newest copy inside the scope of the read that served it). Keyed on
# (org, namespace, memory_id) for the few copies of the key: the ledger holds no label
# column, so it takes the condition's names alone, the target and its readable shadow,
# and each row is matched to a copy by its name and id together, since one id can be live
# under both names (a person's kept version beside the shared one) under other labels.
_BY_AGENT_SQL = """
    SELECT agent,
           sum(served) AS n,
           sumIf(served, day > {since:Date}) AS n_30d,
           max(last_at) AS last_at
    FROM loom.memory_served_daily
    WHERE org = {org:String}
      AND /*key*/
      AND (namespace, memory_id) IN (
          SELECT namespace, memory_id FROM loom.memory FINAL
          WHERE org = {org:String} AND /*label*/
            AND memory_key = {key:String} AND tombstoned_at IS NULL{scope}
      )
    GROUP BY agent
"""


async def served_by_agent(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    scope: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Agent reads that returned a key, one row per agent: `n` all time, `n_30d`,
    `last_at`, over the key's live rows inside `scope` (the reader's) that the request's
    label condition admits, as its point lookup admits them (`loom.memory`: the request's
    own rows of a set it reads on those alone, a version an open publication request lets
    it read). `namespace` is the stored row's, its target's or that target's shadow: the
    key is read under the target's condition, since a condition with a shadow as its
    target holds none of that shadow's label sets and would read every row of it."""
    from server.core.repo_base import _default_client

    ch = ch or _default_client()
    # `day` is the UTC date record_served wrote; the 30-day cutoff is bound in it too.
    since = naive_utc_now().date() - timedelta(days=30)
    params: dict[str, Any] = {"org": org, "key": memory_key, "since": since}
    sql = _BY_AGENT_SQL.replace("{scope}", scope_and(scope, params))
    sql = await label_scope.filled(
        sql, params, org=org, targets=[naming.target_of(namespace)], table="loom.memory"
    )
    return await ch.query_all(sql, params=params)


def by_key_sql(
    label: LabelScope, params: dict[str, Any], scope: str, *, by_name: bool = False
) -> str:
    """Served reads per key on the days after `since`: `served`, the distinct `agents` among
    them and the newest read's `last_at`, over every live copy of the key that `label`'s
    namespace condition keeps inside `scope`, a `scope_and` term (a read lands on one copy
    only, the newest inside its reader's scope). With `by_name`, per key and the name its
    copies are stored under (`namespace`), so the copies in a target and those in its
    derived shadow are summed apart: a person's kept version there shares the shared row's
    key, identity and id. The condition is rendered for `loom.memory`, as the point lookup
    serves it: the caller's own rows, and the versions an open publication request lets it
    read unless its caller leaves them out of `label` (`label_scope.without_requested`, as
    memory.health and namespace.worklist do). Its values are bound in `params` under
    prefixes of its own (`bs`, `bk`), apart from a statement's `ls` terms beside it. The
    ledger holds no label column, so it takes the namespace names alone, and joins a copy
    by its name and id together: one id can be live under both names under other labels,
    and a reader of both copies counts each read once. The inner id list keeps the FINAL
    read to the rows served in the window."""
    names = label_scope.namespaces_sql(label, params, table="loom.memory", prefix="bs")
    keys = label_scope.key_sql(label, params, table="loom.memory", prefix="bk")
    served_keys = label_scope.key_sql(label, params, alias="d", table="loom.memory", prefix="bk")
    named, grouped = ("c.namespace AS namespace, ", "c.namespace, ") if by_name else ("", "")
    return f"""
    SELECT {named}c.memory_key AS memory_key, sum(d.served) AS served,
           uniqExact(d.agent) AS agents, CAST(max(d.last_at) AS DateTime) AS last_at
    FROM loom.memory_served_daily AS d
    INNER JOIN (
        SELECT namespace, memory_id, memory_key FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names} AND tombstoned_at IS NULL{scope}
          AND memory_id IN (
              SELECT memory_id FROM loom.memory_served_daily
              WHERE org = {{org:String}} AND {keys} AND day > {{since:Date}}
          )
    ) AS c ON c.namespace = d.namespace AND c.memory_id = d.memory_id
    WHERE d.org = {{org:String}} AND {served_keys} AND d.day > {{since:Date}}
    GROUP BY {grouped}c.memory_key
"""


async def sum_scope(org: str, namespace: str) -> LabelScope:
    """The label condition `read_sum` reads `namespace` under: the request's, with no
    version an open publication request lets in. A plain one sums the ledger alone."""
    return label_scope.without_requested(await label_scope.scope(org, [namespace]))


async def read_sum(org: str, namespace: str, since: date, *, ch: _CHClient | None = None) -> int:
    """The served rows recorded on the days after `since` of the rows of `namespace` and
    its derived shadow that the request may read, deleted ones included: one for each
    memory an agent's read returned. The ledger holds no label column, so a row is matched
    to its read by its name and id, under the request's label condition rendered for
    `loom.memory` with no version an open publication request lets in
    (`label_scope.without_requested`), as a report on the namespace reads it: a read of a
    row the caller may not read is not summed. Its one reader, `namespace.worklist`, takes
    no narrowed token, so the sum is a whole namespace's. A request that reads every row of
    the namespace and none of its shadow (`LabelScope.plain`) sums the ledger's rows of the
    namespace alone, with no read of `loom.memory`: the reads of a row since erased or
    purged are summed too. A sum over the SummingMergeTree is the same before and after a
    merge, so the ledger is read without FINAL. Either form scans by the names alone, so
    it holds the request's store figures back under that condition before it reads
    (`request_work.withhold_store_parts_under`)."""
    from server.core.repo_base import _default_client

    params: dict[str, Any] = {"org": org, "since": since}
    label = await sum_scope(org, namespace)
    await request_work.withhold_store_parts_under(org, label)
    keys = label_scope.key_sql(label, params, table="loom.memory")
    ledger = (
        "FROM loom.memory_served_daily "
        f"WHERE org = {{org:String}} AND {keys} AND day > {{since:Date}}"
    )
    if label.plain:
        sql = f"SELECT sum(served) AS served {ledger} SETTINGS max_execution_time = 2"
    else:
        names = label_scope.namespaces_sql(label, params, table="loom.memory")
        sql = f"""
        SELECT sum(served) AS served
        {ledger}
          AND (namespace, memory_id) IN (
              SELECT namespace, memory_id FROM loom.memory FINAL
              WHERE org = {{org:String}} AND {names}
                AND memory_id IN (SELECT memory_id {ledger})
          )
        SETTINGS max_execution_time = 2
        """
    row = await (ch or _default_client()).query_one(sql, params=params)
    return int((row or {}).get("served") or 0)


async def served_sum(org: str, namespace: str, since: date, *, ch: _CHClient | None = None) -> int:
    """The served rows the namespace recorded on the days after `since`: one for each
    memory an agent's read returned. A sum over the SummingMergeTree is the same before
    and after a merge, so the read takes no FINAL. The table has no user or session
    column, so the answer is the namespace's under any read scope."""
    from server.core.repo_base import _default_client

    row = await (ch or _default_client()).query_one(
        """
        SELECT sum(served) AS served
        FROM loom.memory_served_daily
        WHERE org = {org:String} AND namespace = {ns:String} AND day > {since:Date}
        SETTINGS max_execution_time = 2
        """,
        params={"org": org, "ns": namespace, "since": since},
    )
    return int((row or {}).get("served") or 0)


async def served_sums(
    org: str, namespaces: list[str], since: date, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """`served_sum` for each of `namespaces` in one read. A namespace with no served row
    in the window is absent; an empty list is no statement."""
    from server.core.repo_base import _default_client

    if not namespaces:
        return {}
    rows = await (ch or _default_client()).query_all(
        """
        SELECT namespace, sum(served) AS served
        FROM loom.memory_served_daily
        WHERE org = {org:String} AND namespace IN {names:Array(String)} AND day > {since:Date}
        GROUP BY namespace
        SETTINGS max_execution_time = 2
        """,
        params={"org": org, "names": namespaces, "since": since},
    )
    return {str(r["namespace"]): int(r["served"]) for r in rows}
