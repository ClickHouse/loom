"""Statements over loom.code_hook_events: one row per local read or search a coding
agent's code hook checked (`code.hook_events`), and the adoption report's reads of it
beside loom.code_search_trace and loom.code_search_outcome (`code.agent_use`) and its
session list (`code.agent_sessions`). The rows carry no file content.

Every report statement binds the org, the scope's namespaces and a time range, so it
reads a prefix of the sort key; carries a LIMIT; and runs on at most 4 threads, so one
report cannot take a node. Only the statements that count hook events take FINAL, with
the settings that let the skip indexes and PREWHERE work under it: every copy of an event
agrees on the columns they filter (`VERSION_INVARIANT_COLS`). A distinct count, a maximum
and a ranking tolerate a duplicate and skip it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from server.code.domain.agent_use import (
    OUTCOME_WINDOW_S,
    AnswerGroup,
    DirectCalls,
    FunnelRow,
    McpFollows,
    ReportQuery,
    SessionActivity,
    SessionCount,
    TopPath,
    Window,
)
from server.code.domain.hook_events import ANSWER_OPS, CodeHookEvent
from server.code.store.index.base import CodeRepoBase
from server.core.ch_writes import async_insert_settings, encodable_row
from server.core.datetimes import as_aware_utc

HOOK_EVENTS = "loom.code_hook_events"
# Every column a writer sends; `ingested_at` is the DDL's `now()`.
HOOK_EVENT_COLUMNS: tuple[str, ...] = (
    "ts",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "client",
    "actor",
    "event_id",
    "tool",
    "path",
    "start_line",
    "end_line",
    "pattern",
    "decision",
    "reason",
    "tokens",
    "answer_tokens",
    "answer_op",
    "answer_tool",
    "as_of_commit",
    "base_commit",
    "follows_event",
    "follows_trace",
    "follow",
    "trace_run_id",
    "redacted",
    "hook_version",
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_UINT32 = 0xFFFFFFFF


def hook_event_row(
    e: CodeHookEvent,
    *,
    org: str,
    ns: str,
    agent: str,
    user_id: str,
    session_id: str,
    client: str,
    actor: str,
    hook_version: str,
    path: str,
    pattern: str,
    redacted: bool,
) -> dict[str, Any]:
    """The row of one kept event, in `HOOK_EVENT_COLUMNS` order: identity from the
    request, `path` and `pattern` as the handler stores them, the rest from the event.
    The enums go by name, and a line number past UInt32 is held at its top."""
    row = {
        "ts": _EPOCH + timedelta(milliseconds=e.ts_ms),
        "org": org,
        "namespace": ns,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "client": client,
        "actor": actor,
        "event_id": e.event_id,
        "tool": e.tool,
        "path": path,
        "start_line": min(e.start_line, _UINT32),
        "end_line": min(e.end_line, _UINT32),
        "pattern": pattern,
        "decision": e.decision,
        "reason": e.reason,
        "tokens": e.tokens,
        "answer_tokens": e.answer_tokens,
        "answer_op": e.answer_op,
        "answer_tool": e.answer_tool,
        "as_of_commit": e.as_of_commit,
        "base_commit": e.base_commit,
        "follows_event": e.follows_event,
        "follows_trace": e.follows_trace,
        "follow": e.follow,
        "trace_run_id": e.trace_run_id,
        "redacted": int(redacted),
        "hook_version": hook_version,
    }
    return encodable_row(row)


# A report statement's LIMIT; a statement that reaches it answered in part (the handler
# notes `code_index/agent_use_rows_capped`).
# not a setting: the bound of the groups one report folds in memory
ROW_CAP = 50_000
_REPORT = {"max_threads": 4}
_FINAL = {
    **_REPORT,
    "do_not_merge_across_partitions_select_final": 1,
    "use_skip_indexes_if_final_exact_mode": 0,
    "optimize_move_to_prewhere_if_final": 1,
}
# A follow-up or named-tool trace an answer lacks reads as 0 and [] rather than NULL.
_JOINED = {**_FINAL, "join_use_nulls": 0}
# The code.read routes of a directory bundle and of its count.
_PREFIX_ROUTES = ["prefix_bundle", "prefix_count"]
# A namespace's repository label, the arrays bound in one order.
_REPO = "transform(namespace, {ns:Array(String)}, {repos:Array(String)}, '')"
# The trace rows a report reads: not a refused call and not a benchmark
# (`traffic_class.request_hint`). Of those, `_DIRECT` keeps the agent's own calls: not a
# hook's lookups and not the server's workers.
_AGENT_TRACE = "route != 'validation_failed' AND positionCaseInsensitive(consumer, 'bench') = 0"
_DIRECT = "origin NOT IN ('hook', 'worker')"


def _activity_sql(in_scope: str) -> str:
    return f"""
SELECT namespace, sum(events) AS events_n, sum(calls) AS calls_n
FROM
(
    SELECT namespace, count() AS events, toUInt64(0) AS calls
    FROM loom.code_hook_events
    WHERE org = {{org:String}}{in_scope}
      AND ts >= {{since:DateTime64(3)}} AND ts < {{until:DateTime64(3)}}
      AND client IN {{clients:Array(String)}}
    GROUP BY namespace
    UNION ALL
    SELECT namespace, toUInt64(0) AS events, count() AS calls
    FROM loom.code_search_trace
    WHERE org = {{org:String}}{in_scope}
      AND ts >= {{since_s:DateTime}} AND ts < {{until_s:DateTime}}
      AND client IN {{clients:Array(String)}}
    GROUP BY namespace
)
GROUP BY namespace
LIMIT 20000
"""


# Org-wide, and within the scope's namespaces.
_ACTIVITY_SQL = _activity_sql("")
_SCOPE_ACTIVITY_SQL = _activity_sql(" AND namespace IN {ns:Array(String)}")

_FUNNEL_SQL = f"""
SELECT
    {_REPO} AS repo_key,
    client AS client_id,
    toMonday(ts, 'UTC') AS week_start,
    toString(decision) AS decision_name,
    reason AS reason_code,
    count() AS events_n,
    sum(tokens) AS tokens_sum,
    min(ts) AS first_ts
FROM loom.code_hook_events FINAL
WHERE org = {{org:String}}
  AND namespace IN {{ns:Array(String)}}
  AND ts >= {{since:DateTime64(3)}} AND ts < {{until:DateTime64(3)}}
  AND client IN {{clients:Array(String)}}
GROUP BY repo_key, client_id, week_start, decision_name, reason_code
LIMIT {ROW_CAP}
"""

# One row per hook answer in the window: what it replaced, its size, the tokens of the
# reads that followed it up, and its outcome level (an index of FOLLOWS): the highest
# follow-up the hook stamped, else 1 (followed) when the session called the op the answer
# named within the window. The follow-ups count only followed, worked_around and re_ran,
# so a level never reads fell_back, an MCP answer's alone.
_ANSWERS = """
SELECT
    a.namespace AS answer_ns,
    a.client AS answer_client,
    a.ts AS answer_ts,
    a.tool AS answer_tool_name,
    a.path AS answer_path,
    a.redacted AS answer_redacted,
    a.tokens AS replaced_tokens,
    a.answer_tokens AS answer_size,
    f.follow_tokens AS follow_tokens,
    greatest(
        f.follow_level,
        toInt8(a.answer_tool != '' AND arrayExists(
            t -> t >= toDateTime(a.ts) AND t <= toDateTime(a.ts) + {window_s:UInt32},
            n.named_ts))
    ) AS outcome_level
FROM
(
    SELECT namespace, client, session_id, event_id, ts, tool, path, redacted,
           tokens, answer_tokens, answer_tool
    FROM loom.code_hook_events FINAL
    WHERE org = {org:String}
      AND namespace IN {ns:Array(String)}
      AND ts >= {since:DateTime64(3)} AND ts < {until:DateTime64(3)}
      AND decision = 'answered'
      AND client IN {clients:Array(String)}
) AS a
LEFT JOIN
(
    SELECT session_id AS follow_session,
           follows_event AS follow_event,
           max(CAST(follow, 'Int8')) AS follow_level,
           sumIf(tokens, follow IN ('followed', 'worked_around')) AS follow_tokens
    FROM loom.code_hook_events FINAL
    WHERE org = {org:String}
      AND namespace IN {ns:Array(String)}
      AND ts >= {since:DateTime64(3)} AND ts < {follow_until:DateTime64(3)}
      AND follows_event != ''
      AND follow IN ('followed', 'worked_around', 're_ran')
    GROUP BY follow_session, follow_event
) AS f ON f.follow_session = a.session_id AND f.follow_event = a.event_id
LEFT JOIN
(
    SELECT session_id AS named_session, op AS named_op, groupArray(ts) AS named_ts
    FROM loom.code_search_trace
    WHERE org = {org:String}
      AND namespace IN {ns:Array(String)}
      AND ts >= {since_s:DateTime} AND ts < {follow_until_s:DateTime}
      AND session_id != '-'
      AND origin NOT IN ('hook', 'worker')
      AND op IN {answer_ops:Array(String)}
      AND session_id IN (
          SELECT DISTINCT session_id
          FROM loom.code_hook_events
          WHERE org = {org:String}
            AND namespace IN {ns:Array(String)}
            AND ts >= {since:DateTime64(3)} AND ts < {until:DateTime64(3)}
            AND decision = 'answered' AND answer_tool != ''
            AND client IN {clients:Array(String)})
    GROUP BY named_session, named_op
) AS n ON n.named_session = a.session_id AND n.named_op = a.answer_tool
"""

_ANSWER_OUTCOMES_SQL = f"""
SELECT
    transform(answer_ns, {{ns:Array(String)}}, {{repos:Array(String)}}, '') AS repo_key,
    answer_client AS client_id,
    toMonday(answer_ts, 'UTC') AS week_start,
    answer_tool_name AS tool_name,
    outcome_level,
    count() AS answers_n,
    sum(answer_size) AS answer_tokens_sum,
    sum(greatest(
        toInt64(0),
        toInt64(replaced_tokens) - toInt64(answer_size) - toInt64(follow_tokens)
    )) AS floored_gain_sum
FROM ({_ANSWERS})
GROUP BY repo_key, client_id, week_start, tool_name, outcome_level
LIMIT {ROW_CAP}
"""

_TOP_PATHS_SQL = f"""
SELECT
    answer_ns AS path_ns,
    answer_path AS top_path,
    count() AS answers_n,
    countIf(outcome_level = 3) AS re_ran_n,
    countIf(outcome_level = 2) AS worked_around_n
FROM ({_ANSWERS})
WHERE answer_redacted = 0 AND answer_path != ''
GROUP BY path_ns, top_path
HAVING re_ran_n + worked_around_n > 0
ORDER BY re_ran_n + worked_around_n DESC, answers_n DESC, path_ns, top_path
LIMIT 20
"""

# Only the agent's own calls, so a key whose traces are all a hook's or a worker's has no
# row. The second grouping set is the per-client total, its repo_key '': every scope
# namespace has a label, so '' names no repository.
_DIRECT_CALLS_SQL = f"""
SELECT
    {_REPO} AS repo_key,
    client AS client_id,
    toMonday(ts, 'UTC') AS week_start,
    count() AS direct_n,
    countIf(abstain = 1) AS abstained_n,
    countIf(session_id = '-') AS unattributed_n,
    uniqExactIf(session_id, session_id != '-') AS direct_sessions_n,
    countIf(op = 'code.rename_plan') AS rename_plan_n,
    countIf(op = 'code.diagram') AS diagram_n,
    countIf(op = 'code.read' AND route IN {{prefix_routes:Array(String)}}) AS read_prefix_n
FROM loom.code_search_trace
WHERE org = {{org:String}}
  AND namespace IN {{ns:Array(String)}}
  AND ts >= {{since_s:DateTime}} AND ts < {{until_s:DateTime}}
  AND client IN {{clients:Array(String)}}
  AND {_AGENT_TRACE} AND {_DIRECT}
GROUP BY GROUPING SETS ((repo_key, client_id, week_start), (client_id))
LIMIT {ROW_CAP}
"""

# A local read that followed up an MCP answer, credited to the namespace, client and week
# of the first follow-up: the answer's trace row is not joined. No FINAL: a duplicate
# leaves max, argMin and min as they are.
_MCP_FOLLOWS_SQL = f"""
SELECT
    transform(first_ns, {{ns:Array(String)}}, {{repos:Array(String)}}, '') AS repo_key,
    first_client AS client_id,
    toMonday(first_ts, 'UTC') AS week_start,
    countIf(follow_level = 1) AS followed_n,
    countIf(follow_level = 4) AS fell_back_n
FROM
(
    SELECT session_id, follows_trace,
           max(CAST(follow, 'Int8')) AS follow_level,
           argMin(namespace, ts) AS first_ns,
           argMin(client, ts) AS first_client,
           min(ts) AS first_ts
    FROM loom.code_hook_events
    WHERE org = {{org:String}}
      AND namespace IN {{ns:Array(String)}}
      AND ts >= {{since:DateTime64(3)}} AND ts < {{until:DateTime64(3)}}
      AND follows_trace != ''
      AND follow IN ('followed', 'fell_back')
      AND client IN {{clients:Array(String)}}
    GROUP BY session_id, follows_trace
)
GROUP BY repo_key, client_id, week_start
LIMIT {ROW_CAP}
"""

_SESSIONS_SQL = f"""
SELECT repo_key, client_id, week_start, uniqExact(session_id) AS sessions_n
FROM
(
    SELECT {_REPO} AS repo_key, client AS client_id, toMonday(ts, 'UTC') AS week_start, session_id
    FROM loom.code_hook_events
    WHERE org = {{org:String}}
      AND namespace IN {{ns:Array(String)}}
      AND ts >= {{since:DateTime64(3)}} AND ts < {{until:DateTime64(3)}}
      AND session_id != '-'
      AND client IN {{clients:Array(String)}}
    UNION ALL
    SELECT {_REPO} AS repo_key, client AS client_id, toMonday(ts, 'UTC') AS week_start, session_id
    FROM loom.code_search_trace
    WHERE org = {{org:String}}
      AND namespace IN {{ns:Array(String)}}
      AND ts >= {{since_s:DateTime}} AND ts < {{until_s:DateTime}}
      AND session_id != '-'
      AND client IN {{clients:Array(String)}}
      AND {_AGENT_TRACE}
)
GROUP BY GROUPING SETS ((repo_key, client_id, week_start), (client_id))
LIMIT {ROW_CAP}
"""

# The decisions N-1 plugins still post as shunt outcome rows; `ts` prunes by partition.
_LEGACY_SQL = """
SELECT sum(length(targets)) AS decisions_n
FROM loom.code_search_outcome
WHERE org = {org:String}
  AND namespace IN {ns:Array(String)}
  AND ts >= {since_s:DateTime} AND ts < {until_s:DateTime}
  AND action IN ('shunt_hit', 'shunt_pass')
"""

_OWN_ROWS_SQL = """
SELECT
    (SELECT count() FROM (SELECT 1 FROM loom.code_hook_events
        WHERE org = {org:String} AND namespace IN {ns:Array(String)}
          AND ts >= {since:DateTime64(3)} AND ts < {until:DateTime64(3)}
          AND actor IN {own:Array(String)}
        LIMIT 1))
  + (SELECT count() FROM (SELECT 1 FROM loom.code_search_trace
        WHERE org = {org:String} AND namespace IN {ns:Array(String)}
          AND ts >= {since_s:DateTime} AND ts < {until_s:DateTime}
          AND session_id != '-' AND actor IN {own:Array(String)}
        LIMIT 1)) AS own_n
"""

_BEFORE_SQL = """
SELECT count() AS before_n
FROM (SELECT 1 FROM loom.code_hook_events
      WHERE org = {org:String} AND namespace IN {ns:Array(String)}
        AND ts < {since:DateTime64(3)}
      LIMIT 1)
"""


# One row per session with a hook event or an agent's own code call in scope that the
# caller may see: every row on a namespace it maintains, its own rows elsewhere. The
# visibility predicate is part of each branch, so no row of another person's session on
# a namespace the caller does not maintain is read. A row of no session ('-') is left out
# of both branches, as it is of the report's session count. The keyset resumes after the
# last listed (last activity, session id); `checked_n` leaves out tool follows
# (`is_checked`).
_SESSIONS_LIST_SQL = f"""
SELECT
    session_id AS sid,
    argMax(client_v, ts_v) AS session_client,
    argMax(actor_v, ts_v) AS session_actor,
    min(ts_v) AS first_seen,
    max(ts_v) AS last_seen,
    arraySlice(arraySort(groupUniqArray(namespace)), 1, 16) AS shown_ns,
    countIf(kind = 'e' AND NOT (decision_v = 'observed' AND reason_v = 'tool_follow')) AS checked_n,
    countIf(kind = 'e' AND decision_v = 'answered') AS answered_n,
    countIf(kind = 'e' AND follow_v = 're_ran') AS re_ran_n,
    countIf(kind = 'e' AND follow_v = 'worked_around') AS worked_around_n,
    countIf(kind = 't') AS mcp_n
FROM
(
    SELECT session_id, namespace, client AS client_v, actor AS actor_v, ts AS ts_v, 'e' AS kind,
           toString(decision) AS decision_v, reason AS reason_v, toString(follow) AS follow_v
    FROM loom.code_hook_events FINAL
    WHERE org = {{org:String}}
      AND namespace IN {{ns:Array(String)}}
      AND ts >= {{since:DateTime64(3)}} AND ts < {{until:DateTime64(3)}}
      AND session_id != '-'
      AND client IN {{clients:Array(String)}}
      AND (namespace IN {{admin_ns:Array(String)}} OR actor IN {{own:Array(String)}})
    UNION ALL
    SELECT session_id, namespace, client AS client_v, actor AS actor_v,
           toDateTime64(ts, 3) AS ts_v, 't' AS kind, '' AS decision_v, '' AS reason_v,
           '' AS follow_v
    FROM loom.code_search_trace
    WHERE org = {{org:String}}
      AND namespace IN {{ns:Array(String)}}
      AND ts >= {{since_s:DateTime}} AND ts < {{until_s:DateTime}}
      AND session_id != '-'
      AND {_DIRECT}
      AND client IN {{clients:Array(String)}}
      AND {_AGENT_TRACE}
      AND (namespace IN {{admin_ns:Array(String)}} OR actor IN {{own:Array(String)}})
)
GROUP BY sid
HAVING {{has_cursor:UInt8}} = 0
    OR (last_seen, sid) < ({{after_ts:DateTime64(3)}}, {{after_sid:String}})
ORDER BY last_seen DESC, sid DESC
LIMIT {{limit:UInt16}}
"""


def _window(org: str, window: Window, clients: tuple[str, ...]) -> dict[str, Any]:
    """The bounds of a statement: events by their milliseconds, traces by their second
    (the same whole-minute instants)."""
    return {
        "org": org,
        "clients": list(clients),
        "since": window.since,
        "until": window.until,
        "since_s": window.since,
        "until_s": window.until,
    }


def _params(q: ReportQuery) -> dict[str, Any]:
    follow_until = q.window.until + timedelta(seconds=OUTCOME_WINDOW_S)
    return {
        **_window(q.org, q.window, q.clients),
        "ns": list(q.namespaces),
        "repos": list(q.repos),
        "follow_until": follow_until,
        "follow_until_s": follow_until,
        "window_s": OUTCOME_WINDOW_S,
        "prefix_routes": _PREFIX_ROUTES,
        "answer_ops": list(ANSWER_OPS),
    }


class AgentUseMixin(CodeRepoBase):
    """The code hook's event rows and the adoption report's reads (`code.agent_use`)."""

    async def insert_hook_events(self, rows: list[dict[str, Any]], *, token: str) -> None:
        """One batch, answered once its part is written (a waited async insert), so the
        hook may delete what it posted on a 2xx. `token` names the batch's events: a re-post
        of the same events is dropped by insert dedup. Not caught: a failure reaches the
        hook, which may post the batch again."""
        await self._ch.insert(
            HOOK_EVENTS,
            rows,
            settings={**async_insert_settings(), "insert_deduplication_token": token},
        )

    async def scope_activity(
        self,
        org: str,
        window: Window,
        clients: tuple[str, ...],
        *,
        namespaces: list[str] | None = None,
    ) -> dict[str, tuple[int, int]]:
        """(hook events, code calls) per namespace of the org in the window, of the
        clients counted; within `namespaces` when given, else org-wide."""
        params = _window(org, window, clients)
        sql = _ACTIVITY_SQL
        if namespaces is not None:
            params["ns"] = namespaces
            sql = _SCOPE_ACTIVITY_SQL
        rows = await self._ch.query_all(sql, params, settings=_REPORT)
        return {str(r["namespace"]): (int(r["events_n"]), int(r["calls_n"])) for r in rows}

    async def funnel_rows(self, q: ReportQuery) -> list[FunnelRow]:
        """Hook events per repository, client, week, decision and reason."""
        rows = await self._ch.query_all(_FUNNEL_SQL, _params(q), settings=_FINAL)
        return [
            FunnelRow(
                repo=r["repo_key"],
                client=r["client_id"],
                week=r["week_start"],
                decision=r["decision_name"],
                reason=r["reason_code"],
                events=int(r["events_n"]),
                tokens=int(r["tokens_sum"]),
                first_ts=r["first_ts"],
            )
            for r in rows
        ]

    async def answer_outcome_rows(self, q: ReportQuery) -> list[AnswerGroup]:
        """Hook answers per repository, client, week, tool and outcome level."""
        rows = await self._ch.query_all(_ANSWER_OUTCOMES_SQL, _params(q), settings=_JOINED)
        return [
            AnswerGroup(
                repo=r["repo_key"],
                client=r["client_id"],
                week=r["week_start"],
                tool=r["tool_name"],
                outcome_level=int(r["outcome_level"]),
                answers=int(r["answers_n"]),
                answer_tokens=int(r["answer_tokens_sum"]),
                floored_gain=int(r["floored_gain_sum"]),
            )
            for r in rows
        ]

    async def top_answer_paths(self, q: ReportQuery) -> list[TopPath]:
        """The 20 answered paths agents re-ran or worked around most; no restricted
        namespace's path."""
        rows = await self._ch.query_all(_TOP_PATHS_SQL, _params(q), settings=_JOINED)
        return [
            TopPath(
                namespace=r["path_ns"],
                path=r["top_path"],
                answers=int(r["answers_n"]),
                re_ran=int(r["re_ran_n"]),
                worked_around=int(r["worked_around_n"]),
            )
            for r in rows
        ]

    async def direct_call_rows(self, q: ReportQuery) -> list[DirectCalls]:
        """The code ops agents called themselves, per repository, client and week, and per
        client (repo '')."""
        rows = await self._ch.query_all(_DIRECT_CALLS_SQL, _params(q), settings=_REPORT)
        return [
            DirectCalls(
                repo=r["repo_key"],
                client=r["client_id"],
                week=r["week_start"],
                calls=int(r["direct_n"]),
                abstained=int(r["abstained_n"]),
                unattributed=int(r["unattributed_n"]),
                sessions=int(r["direct_sessions_n"]),
                new_ops=(int(r["rename_plan_n"]), int(r["diagram_n"]), int(r["read_prefix_n"])),
            )
            for r in rows
        ]

    async def mcp_follow_rows(self, q: ReportQuery) -> list[McpFollows]:
        """MCP answers a local read followed or a grep fell back from."""
        rows = await self._ch.query_all(_MCP_FOLLOWS_SQL, _params(q), settings=_REPORT)
        return [
            McpFollows(
                repo=r["repo_key"],
                client=r["client_id"],
                week=r["week_start"],
                followed=int(r["followed_n"]),
                fell_back=int(r["fell_back_n"]),
            )
            for r in rows
        ]

    async def session_counts(self, q: ReportQuery) -> list[SessionCount]:
        """Distinct sessions with a hook event or an agent's code call, per repository,
        client and week, and per client (repo '')."""
        rows = await self._ch.query_all(_SESSIONS_SQL, _params(q), settings=_REPORT)
        return [
            SessionCount(
                repo=r["repo_key"],
                client=r["client_id"],
                week=r["week_start"],
                sessions=int(r["sessions_n"]),
            )
            for r in rows
        ]

    async def legacy_shunt_count(self, q: ReportQuery) -> int:
        """Decisions N-1 plugins posted as shunt outcome rows, which name no client."""
        return await self._count(_LEGACY_SQL, _params(q), "decisions_n")

    async def has_own_rows(self, q: ReportQuery, own: list[str]) -> int:
        """Whether any event or session-bound call in scope carries one of the caller's
        actor spellings: 0, 1 or 2."""
        return await self._count(_OWN_ROWS_SQL, {**_params(q), "own": own}, "own_n")

    async def has_rows_before(self, q: ReportQuery) -> int:
        """Whether any event in scope precedes the window: 0 or 1."""
        return await self._count(_BEFORE_SQL, _params(q), "before_n")

    async def session_list(
        self,
        org: str,
        window: Window,
        clients: tuple[str, ...],
        *,
        namespaces: list[str],
        admin_ns: list[str],
        own: list[str],
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> list[SessionActivity]:
        """Up to `limit` sessions on `namespaces` in the window, of the clients counted,
        latest activity first, from after the (last activity, session id) `after`: every
        session's on `admin_ns`, else only rows whose actor is one of `own`."""
        at, sid = after or (_EPOCH, "")
        params = {
            **_window(org, window, clients),
            "ns": namespaces,
            "admin_ns": admin_ns,
            "own": own,
            "has_cursor": int(after is not None),
            "after_ts": at,
            "after_sid": sid,
            "limit": limit,
        }
        rows = await self._ch.query_all(_SESSIONS_LIST_SQL, params, settings=_FINAL)
        return [
            SessionActivity(
                session_id=r["sid"],
                client=r["session_client"],
                actor=r["session_actor"],
                first_ts=as_aware_utc(r["first_seen"]),
                last_ts=as_aware_utc(r["last_seen"]),
                namespaces=list(r["shown_ns"]),
                checked=int(r["checked_n"]),
                answered=int(r["answered_n"]),
                re_ran=int(r["re_ran_n"]),
                worked_around=int(r["worked_around_n"]),
                mcp_calls=int(r["mcp_n"]),
            )
            for r in rows
        ]

    async def _count(self, sql: str, params: dict[str, Any], column: str) -> int:
        rows = await self._ch.query_all(sql, params, settings=_REPORT)
        return int(rows[0][column] or 0) if rows else 0
