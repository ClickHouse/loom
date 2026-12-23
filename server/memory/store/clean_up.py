"""The statements of the clean-up report (`memory.clean_up`): one for each group, the day
since when an org's reads are kept, and the last day each listed memory was served; and the
namespaces the automatic clean-up runs in (`clean_up_namespaces`).

A group's statement reads the head of each key in one pass over narrow columns, with no
FINAL, and answers at most `LISTED_MAX` rows with the count of all it found. The answer is
kept for every reader of the namespace, so a row that carries a removal entry, which some of
them may not read, is in no group."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import org_registry, pg, pg_registry
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.clean_up import (
    CAPTURED,
    KEPT_TYPES,
    MIN_MISLED,
    MIN_SERVED_DAYS,
    Group,
    ReportRow,
)
from server.memory.domain.lock import unlocked_predicate
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.record_kinds import CLEAN_UP_TAKEN
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import read_receipts
from server.memory.store.sql import ROW_KEY, attested_sql
from server.memory.store.usage import (
    LABEL_KEPT,
    MISLED_EVENT,
    USAGE_WINDOW,
    USED_CITED_EVENT,
    USED_EVENT,
    usage_window_params,
)
from server.observability.consumer import INSPECTOR_CONSUMERS

LISTED_MAX: Final = 1000  # not a setting: the rows of a group one report holds

_SCOPE = "org = {org:String} AND namespace = {ns:String}"

# Whether the report may name a head, its removal entries aside (`_heads` tests them):
# `domain.clean_up.cleanable` is its form over a row.
CLEANABLE = (
    f"tombstoned_at IS NULL AND status IN {SERVED_STATUSES} AND pinned = 0"
    f" AND {unlocked_predicate()} AND NOT {attested_sql()}"
    f" AND memory_type NOT IN {KEPT_TYPES} AND sensitivity != 'high'"
    " AND (expires_at IS NULL OR expires_at > now())"
    # A definition's namespace-wide row, which only its own write retires.
    f" AND NOT (memory_type = '{DEFINITION}' AND agent IN ('', '-')"
    " AND user_id IN ('', '-') AND session_id IN ('', '-'))"
)
# What the automatic clean-up may take of those: `domain.clean_up.takeable` is its form over
# a row.
TAKEABLE = (
    f"source_class IN {CAPTURED} AND expires_at IS NULL AND NOT has(tags, '{CLEAN_UP_TAKEN}')"
)


def _heads(narrow: str) -> str:
    """The newest version of each key that `narrow`, a condition on the key, keeps, where
    the report may name it. `written_on` is the day the key was first written."""
    return f"""
        SELECT {ROW_KEY}, head.1 AS memory_id, head.2 AS sha, head.3 AS written_on,
               head.4 AS has_files
        FROM (
            SELECT {ROW_KEY},
                   argMax(tuple(memory_id, toStringCutToZero(content_sha256),
                                toDate(created_at), notEmpty(files),
                                {CLEANABLE} AND empty(reach_removed)),
                          version) AS head
            FROM loom.memory
            WHERE {_SCOPE} AND {narrow}
            GROUP BY {ROW_KEY}
        )
        WHERE head.5"""


# Ends a statement that leaves out most keys of the namespace: looked up in the index they
# skip nothing, and the lookup outlasts the read.
_NO_KEY_LOOKUP = "SETTINGS use_index_for_in_with_subqueries = 0"

# The columns every group answers, each named again: past a join a column would answer as
# `h.<name>`.
_ROW = (
    "h.agent AS agent, h.user_id AS user_id, h.session_id AS session_id,"
    " h.memory_key AS memory_key, toString(h.memory_id) AS mid, h.sha AS sha,"
    " h.written_on AS written_on, count() OVER () AS total"
)


def _credits(narrow: str) -> str:
    """What is left of each credit whose events `narrow` keeps, as `include_usage` counts
    it: nothing once its label is gone, and at least zero."""
    return f"""
        SELECT memory_id, event_type, credited_at, greatest(sum(event_count), 0) AS credit
        FROM loom.memory_usage_events
        WHERE {_SCOPE} AND {narrow} AND {USAGE_WINDOW}
        GROUP BY memory_id, event_type, credited_at
        HAVING {LABEL_KEPT}"""


_MISLED_CREDITS = _credits(f"event_type = '{MISLED_EVENT}'")
_REPORTED_CREDITS = _credits(
    "memory_id IN (SELECT memory_id FROM reported)"
    f" AND event_type IN ('{MISLED_EVENT}', '{USED_EVENT}', '{USED_CITED_EVENT}')"
)
_REPORTED_HEADS = _heads(
    f"({ROW_KEY}) IN (SELECT {ROW_KEY} FROM loom.memory"
    f" WHERE {_SCOPE} AND memory_id IN (SELECT memory_id FROM reported))"
)
# Labels are counted since the memory's text last changed, so a corrected memory is not
# listed for its old mistakes. `other` is the last version that held a different text.
_MISLEADING_SQL = f"""
    WITH reported AS (
        SELECT memory_id FROM ({_MISLED_CREDITS}
        )
        GROUP BY memory_id HAVING sum(credit) >= {MIN_MISLED}
    ),
    heads AS ({_REPORTED_HEADS}
    ),
    texts AS (
        SELECT memory_id, minIf(updated_at, version > other) AS since
        FROM (
            SELECT v.memory_id AS memory_id, v.updated_at AS updated_at, v.version AS version,
                   maxIf(v.version, toStringCutToZero(v.content_sha256) != h.sha)
                       OVER (PARTITION BY v.memory_id) AS other
            FROM (
                SELECT memory_id, updated_at, version, content_sha256 FROM loom.memory_versions
                WHERE {_SCOPE} AND ({ROW_KEY}) IN (SELECT {ROW_KEY} FROM heads)
            ) AS v
            INNER JOIN heads AS h ON h.memory_id = v.memory_id
        )
        GROUP BY memory_id
    )
    SELECT {_ROW}, c.misled AS misled, c.used AS used
    FROM heads AS h
    INNER JOIN (
        SELECT e.memory_id AS memory_id,
               sumIf(e.credit, e.event_type = '{MISLED_EVENT}') AS misled,
               sumIf(e.credit, e.event_type != '{MISLED_EVENT}') AS used
        FROM ({_REPORTED_CREDITS}
        ) AS e
        INNER JOIN texts AS t ON t.memory_id = e.memory_id
        WHERE e.credited_at >= t.since
        GROUP BY e.memory_id
        HAVING misled >= {MIN_MISLED} AND misled > used
    ) AS c ON c.memory_id = h.memory_id
    ORDER BY used - misled, mid
    LIMIT {LISTED_MAX}
"""

# A day counts when a run that reported what it used was served the text the memory holds
# now, by the run the receipt names or by its session, and the memory has a daily count,
# which a read writes on the newest copy of the key in its reader's scope: a receipt names a
# key and a text, which several writers can hold. A run's use is credited to the newest copy
# of a key, so the use of any copy keeps all of them. The totals hold uses and evidence of
# any age; an answer's citation is in the events alone. An answer recorded whole in the
# private store is not read here: a missed day only keeps a memory off the list.
_UNUSED_SQL = f"""
    WITH reporting AS (
        SELECT run_id, any(session_id) AS session FROM loom.agent_runs
        WHERE {_SCOPE} AND started_at >= {{since:DateTime}}
        GROUP BY run_id
        HAVING argMax(notEmpty(memories_used)
                      OR notEmpty(JSONExtractArrayRaw(metadata, 'memories_misled')), version)
    )
    SELECT {_ROW}, length(arrayIntersect(s.days, d.days)) AS served_days
    FROM ({_heads("1")}
    ) AS h
    INNER JOIN (
        SELECT item_key, content_sha256 AS sha, groupUniqArray(toDate(ts)) AS days
        FROM {read_receipts.TABLE}
        WHERE {_SCOPE} AND kind = 'memory' AND ts >= {{since:DateTime}}
          AND operation IN {{operations:Array(String)}}
          AND consumer NOT IN {{inspectors:Array(String)}}
          AND (run_id IN (SELECT run_id FROM reporting)
               OR (session_id != '-' AND session_id IN (SELECT session FROM reporting)))
        GROUP BY item_key, sha HAVING length(days) >= {MIN_SERVED_DAYS}
    ) AS s ON s.item_key = h.memory_key AND s.sha = h.sha
    INNER JOIN (
        SELECT memory_id, groupUniqArray(day) AS days FROM loom.memory_served_daily
        WHERE {_SCOPE} AND day >= toDate({{since:DateTime}})
        GROUP BY memory_id HAVING length(days) >= {MIN_SERVED_DAYS}
    ) AS d ON d.memory_id = h.memory_id
    WHERE served_days >= {MIN_SERVED_DAYS} AND NOT h.has_files AND h.memory_key NOT IN (
        SELECT memory_key FROM loom.memory
        WHERE {_SCOPE} AND memory_id IN (
            SELECT memory_id FROM loom.memory_usage_totals
            WHERE {_SCOPE}
            GROUP BY memory_id HAVING sum(used_count) > 0 OR sum(evidence_count) > 0
            UNION ALL
            SELECT memory_id FROM loom.memory_usage_events
            WHERE {_SCOPE} AND event_type = '{USED_CITED_EVENT}' AND {USAGE_WINDOW}
            GROUP BY memory_id HAVING sum(event_count) > 0
        )
    )
    ORDER BY served_days DESC, mid
    LIMIT {LISTED_MAX}
    {_NO_KEY_LOOKUP}
"""


def _served_keys(table: str) -> str:
    return (
        f"SELECT item_key FROM {table} WHERE {_SCOPE} AND kind = 'memory'"
        " AND ts >= {since:DateTime} AND consumer NOT IN {inspectors:Array(String)}"
    )


# An answer that held one private item is recorded whole in the private store, so a key in
# either table, or in the daily counts, was served.
_UNRECEIPTED_HEADS = _heads(
    f"memory_key NOT IN ({_served_keys(read_receipts.TABLE)}"
    f" UNION ALL {_served_keys(read_receipts.PRIVATE_TABLE)})"
)
_NOT_SERVED_SQL = f"""
    SELECT {_ROW}
    FROM ({_UNRECEIPTED_HEADS}
    ) AS h
    WHERE NOT h.has_files AND h.written_on < toDate({{since:DateTime}}) AND h.memory_id NOT IN (
        SELECT memory_id FROM loom.memory_served_daily
        WHERE {_SCOPE} AND day >= toDate({{since:DateTime}})
    )
    ORDER BY written_on, mid
    LIMIT {LISTED_MAX}
    {_NO_KEY_LOOKUP}
"""

_GROUP_SQL: dict[Group, str] = {
    "misleading": _MISLEADING_SQL,
    "unused": _UNUSED_SQL,
    "not_served": _NOT_SERVED_SQL,
}

_LAST_SERVED_SQL = f"""
    SELECT toString(memory_id) AS mid, toString(max(day)) AS last_day
    FROM loom.memory_served_daily
    WHERE {_SCOPE} AND memory_id IN {{ids:Array(UUID)}}
    GROUP BY memory_id
"""

_KEPT_SINCE_SQL = f"""
    SELECT minOrNull(ts) AS since FROM (
        SELECT ts FROM {read_receipts.TABLE} WHERE org = {{org:String}}
        UNION ALL
        SELECT ts FROM {read_receipts.PRIVATE_TABLE} WHERE org = {{org:String}}
    )
"""


async def kept_since(org: str, *, limit_s: float, ch: _CHClient | None = None) -> datetime | None:
    """When the first read still kept for the org was made; None when none is."""
    rows = await (ch or _default_client()).query_all(
        _KEPT_SINCE_SQL, {"org": org}, settings={"max_execution_time": limit_s}
    )
    since: datetime | None = rows[0]["since"]
    return since


async def group_rows(
    org: str,
    namespace: str,
    group: Group,
    *,
    since: datetime,
    operations: Sequence[str],
    limit_s: float,
    only_takeable: bool = False,
    ch: _CHClient | None = None,
) -> tuple[list[ReportRow], int]:
    """The rows of one group in its order (`domain.clean_up.position`), at most
    `LISTED_MAX`, and how many it has; `only_takeable` counts and lists only those the
    automatic clean-up may take. `since` opens the window of the two groups that read
    receipts, and `operations` are the recalls a served day counts. Each of the two
    statements stops at `limit_s`."""
    ch = ch or _default_client()
    limits = {"max_execution_time": limit_s}
    params: dict[str, Any] = {"org": org, "ns": namespace, **usage_window_params()}
    if group != "misleading":
        params |= {"since": since, "inspectors": list(INSPECTOR_CONSUMERS)}
    if group == "unused":
        params["operations"] = list(operations)
    sql = _GROUP_SQL[group]
    if only_takeable:  # before the LIMIT, which what it may not take could fill
        sql = sql.replace(CLEANABLE, f"{CLEANABLE} AND {TAKEABLE}")
    found = await ch.query_all(sql, params, settings=limits)
    if not found:
        return [], 0
    ids = [r["mid"] for r in found]
    served = await ch.query_all(
        _LAST_SERVED_SQL, {"org": org, "ns": namespace, "ids": ids}, settings=limits
    )
    last = {r["mid"]: r["last_day"] for r in served}
    rows = [
        ReportRow(
            memory_key=r["memory_key"],
            memory_id=r["mid"],
            agent=r["agent"],
            user_id=r["user_id"],
            session_id=r["session_id"],
            sha=r["sha"],
            written_on=str(r["written_on"]),
            last_served_on=last.get(r["mid"], ""),
            misled=int(r.get("misled", 0)),
            used=int(r.get("used", 0)),
            served_days=int(r.get("served_days", 0)),
        )
        for r in found
    ]
    return rows, int(found[0]["total"])


# Valid in both dialects.
_TURNED_ON = "active AND kind = 'memory' AND clean_up_auto != ''"


async def clean_up_namespaces(
    after: tuple[str, str],
    *,
    limit: int,
    refused: Collection[str],
    ch: _CHClient | None = None,
) -> list[tuple[str, str, str]]:
    """Up to `limit` namespaces with the automatic clean-up on, in every org, after the pair
    `after`, by org and name: each as (org, namespace, the stored `clean_up_auto`). The
    `refused` orgs' namespaces take no slot, nor under Postgres a deleted org's."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("org", "namespace", "clean_up_auto"),
            f"{_TURNED_ON} AND (org, namespace) > ($1, $2)"
            f" AND {org_registry.pg_refused_sql('namespaces.org', 3)}",
            *after,
            sorted(refused),
            order=("org", "namespace"),
            limit=limit,
        )
    else:
        params: dict[str, Any] = {"o": after[0], "n": after[1], "lim": limit}
        left_out = org_registry.ch_refused_sql("org", refused, params)
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT org, namespace, clean_up_auto
            FROM loom.namespaces FINAL
            WHERE {_TURNED_ON} AND (org, namespace) > ({{o:String}}, {{n:String}}){left_out}
            ORDER BY org, namespace
            LIMIT {{lim:UInt32}}
            """,
            params=params,
        )
    return [(str(r["org"]), str(r["namespace"]), str(r["clean_up_auto"])) for r in rows]


__all__ = ["CLEANABLE", "LISTED_MAX", "clean_up_namespaces", "group_rows", "kept_since"]
