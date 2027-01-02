"""What one coding session cost and how its recalls began: the ledger's rows
(`loom.agent_events`) and the client's own turns (`loom.agent_turn_usage`). A call that read
a protected mirror is in `agent_events_private`, a platform admin's table, and in none of
these reads. A call's row that carries labels (`event_source.ROW_LABELS`), filed under the
namespace of a row the call reached through a per-item decision or a labelled row, is read
only when the request is served them (`served_labels`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.datetimes import as_aware_utc
from server.core.event_source import (
    LABEL_HASH,
    ROW_LABELS,
    SERVED_PARAM,
    label_hash_sql,
    labelled_sql,
    served_sql,
    unlabelled_sql,
)
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.session_sql import (
    BY_ANY_RUN,
    BY_RUN,
    BY_SESSION,
    WINDOW,
    SessionRows,
    among_bound,
    labelled,
    own,
    seen,
)
from server.insights.domain.session_receipt import CallFacts, LedgerSum, TurnSum
from server.observability.run_context import RUN_ID_NAMES_RUN_READ
from server.observability.store.event_reads import LABELS_MAX, judged
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL

# The namespaces a session's calls were made in that one read lists; one past it says there
# are more.
NAMESPACES_MAX = 512  # not a setting: what one parameter of names carries
# A call about a session or one of its runs, to look at it, to list by it or to judge it later,
# names it too and is no part of it: counted, a look at an id that does not exist would make
# the next one find it, and a call about another person's run would make its session the
# caller's own. A search filtered by one stays: its embedding is a cost of the session it names.
_LOOKS = (
    "session.receipt",
    "code.session_timeline",
    "conversation.list",
    "memory.changes",
    "memory.digests",
    "memory.export_evidence",
    "memory.search_trace_log",
    "namespace.inventory",
    "run.grade",
    "run.list",
    "run.reliance",
    "run.retract_credit",
    *sorted(RUN_ID_NAMES_RUN_READ),
)
_NOT_A_LOOK = f"operation NOT IN {_LOOKS}"
# A row the request is served: one that carries no labels, or labels `served_labels` judged.
_SERVED = served_sql("")


@dataclass(frozen=True, slots=True)
class LedgerNamespace:
    """A namespace the session's ledger rows name, and the implicit runs of its MCP
    connections there, each with the subject it called as, in lower case."""

    namespace: str
    connections: tuple[tuple[str, str], ...]


async def ledger_namespaces(
    org: str,
    session_id: str,
    runs: Sequence[str],
    *,
    since: datetime,
    until: datetime,
    after: str = "",
    among: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[LedgerNamespace]:
    """The namespaces the session's calls were made in whose names sort after `after`, in
    name order, at most NAMESPACES_MAX + 1: one past the bound says the next page starts
    after the last. In every namespace of the org, or of `among` where it is given, since
    where a session worked is the question: the caller checks each. A namespace or a
    connection is taken from no row that carries labels, which is not yet judged: the reads
    that judge them (`served_labels`) need the namespaces found here, so a session whose
    only call in a namespace was filed there through a row its readers may not all read is
    not found there."""
    bound, bound_params = among_bound(among)
    head = (
        "SELECT namespace AS ns, run_id AS run, lowerUTF8(subject) AS caller"
        " FROM loom.agent_events WHERE org = {org:String} AND namespace > {after:String}"
        f"{bound} AND {WINDOW} AND {_NOT_A_LOOK} AND {unlabelled_sql()}"
    )
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT ns, groupUniqArrayIf(64)((run, caller), match(run, {{session_form:String}}))
                   AS conn_of
        FROM ({head} AND {BY_SESSION} UNION ALL {head} AND {BY_RUN})
        GROUP BY ns
        ORDER BY ns
        LIMIT {NAMESPACES_MAX + 1}
        """,
        params={
            "org": org,
            "sid": session_id,
            "runs": list(runs),
            "since": since,
            "until": until,
            "after": after,
            "session_form": SESSION_RUN_ID_SQL,
            **bound_params,
        },
    )
    return [
        LedgerNamespace(str(r["ns"]), tuple((str(run), str(sub)) for run, sub in r["conn_of"]))
        for r in rows
    ]


async def holds_own_call(
    rows: SessionRows, *, every_run: bool = False, ch: _CHClient | None = None
) -> bool:
    """Whether one of `rows.namespaces` holds a call of the session the caller made: a
    request of its own, as `ledger_cost` counts it, taken, as the namespaces are
    (`ledger_namespaces`), from no row that carries labels. `every_run` matches a call that
    names any run begun in the session in those namespaces, not only one of `rows.runs`."""
    inner = labelled(
        "1 AS one",
        "loom.agent_events",
        f"kind != 'worker' AND {own('subject')} AND {_NOT_A_LOOK} AND {unlabelled_sql()}",
        by_run=BY_ANY_RUN if every_run else BY_RUN,
    )
    found = await (ch or _default_client()).query_all(
        f"SELECT 1 AS own_call FROM ({inner}) LIMIT 1", params=rows.params()
    )
    return bool(found)


async def served_labels(rows: SessionRows, *, ch: _CHClient | None = None) -> dict[str, list[int]]:
    """`{SERVED_PARAM: hashes}` for the reads below: of the distinct labels the session's
    ledger rows carry, at most `LABELS_MAX`, the hashes of those the request is served
    (`event_reads.judged`). A row with labels it is not served counts in no sum, time or
    fact these reads answer."""
    inner = labelled(ROW_LABELS, "loom.agent_events", labelled_sql())
    sql = (
        f"SELECT DISTINCT {ROW_LABELS}, {label_hash_sql()} AS {LABEL_HASH} FROM ({inner}) "
        f"ORDER BY {ROW_LABELS} LIMIT {LABELS_MAX + 1}"
    )
    return {SERVED_PARAM: await judged(rows.org, sql, rows.params(), ch=ch)}


async def shared_connections(
    rows: SessionRows,
    connections: Sequence[str],
    served: Mapping[str, list[int]],
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """The runs among `connections` whose calls named more than one session: what such a
    connection's unnamed work belongs to cannot be told. `served`: `served_labels`."""
    found = await (ch or _default_client()).query_all(
        f"""
        SELECT run_id FROM loom.agent_events
        WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}} AND {WINDOW}
          AND run_id IN {{conns:Array(String)}} AND session_id NOT IN ('', '-', '*')
          AND {_NOT_A_LOOK} AND {_SERVED}
        GROUP BY run_id
        HAVING uniqExact(session_id) > 1
        LIMIT {{lim:UInt32}}
        """,
        params={
            **rows.params(),
            **served,
            "conns": list(connections),
            "lim": len(connections),
        },
    )
    return [str(r["run_id"]) for r in found]


async def ledger_cost(
    rows: SessionRows,
    connections: Sequence[str],
    shared: Sequence[str],
    served: Mapping[str, list[int]],
    *,
    ch: _CHClient | None = None,
) -> list[LedgerSum]:
    """What the session's calls and its background work cost, by namespace: the requests the
    caller may see, and every worker row, which names no person, so the caller keeps those of
    the namespaces where it has a row of its own. `connections` are the implicit runs whose
    unnamed background work is the session's, less those in `shared`. `served`:
    `served_labels`."""
    inner = labelled(
        "namespace AS ns, multiIf(kind != 'worker', 'request',"
        " session_id IN ('', '-') AND run_id IN {shared:Array(String)}, 'unplaced',"
        f" 'worker') AS part, {own('subject')} AS mine, ts AS at,"
        " upstream_cost_usd AS usd, toUInt64(input_tokens) AS t_in,"
        " toUInt64(output_tokens) AS t_out, toUInt64(embedding_tokens) AS t_embed,"
        " toUInt64(unpriced_calls) AS unpriced, args['split'] AS split,"
        " args['out_cost_estimated'] = 'true' AS guessed",
        "loom.agent_events",
        f"(kind = 'worker' OR {seen('subject')}) AND {_NOT_A_LOOK} AND {_SERVED}",
        connections=bool(connections),
    )
    found = await (ch or _default_client()).query_all(
        f"""
        SELECT ns, part, countIf(mine) AS own_n, sum(usd) AS usd_sum, sum(t_in) AS in_sum,
               sum(t_out) AS out_sum, sum(t_embed) AS embed_sum,
               sum(unpriced) + countIf(split = 'estimated_unpriced' AND unpriced = 0)
                   AS unpriced_sum,
               countIf(split != '' OR guessed) AS estimated_n,
               min(at) AS first_at, max(at) AS last_at
        FROM ({inner})
        GROUP BY ns, part
        LIMIT {{lim:UInt32}}
        """,
        params={
            **rows.params(),
            **served,
            "conns": list(connections),
            "shared": list(shared),
            "lim": 3 * len(rows.namespaces),  # a row each part of each namespace
        },
    )
    return [
        LedgerSum(
            namespace=str(r["ns"]),
            part=str(r["part"]),
            own=int(r["own_n"]),
            usd=r["usd_sum"],
            input_tokens=int(r["in_sum"]),
            output_tokens=int(r["out_sum"]),
            embedding_tokens=int(r["embed_sum"]),
            unpriced_calls=int(r["unpriced_sum"]),
            estimated=int(r["estimated_n"]) > 0,
            first_ts=as_aware_utc(r["first_at"]),
            last_ts=as_aware_utc(r["last_at"]),
        )
        for r in found
    ]


async def turn_cost(rows: SessionRows, *, ch: _CHClient | None = None) -> list[TurnSum]:
    """What the client's own model cost in the session, by namespace, from the turns its
    plugin posted."""
    found = await (ch or _default_client()).query_all(
        """
        SELECT namespace AS ns, countIf(NOT priced) AS unpriced, sum(cost_usd) AS usd_sum,
               sum(toUInt64(input_tokens) + cache_read_tokens + cache_creation_5m_tokens
                   + cache_creation_1h_tokens) AS in_sum,
               sum(toUInt64(output_tokens)) AS out_sum, argMax(consumer, turn_at) AS client,
               min(turn_at) AS first_at, max(turn_at) AS last_at
        FROM loom.agent_turn_usage FINAL
        WHERE org = {org:String} AND namespace IN {ns:Array(String)}
          AND session_id = {sid:String}
          AND turn_at >= {since:DateTime} AND turn_at < {until:DateTime}
        GROUP BY ns
        LIMIT {lim:UInt32}
        """,
        params={**rows.params(), "lim": len(rows.namespaces)},
    )
    return [
        TurnSum(
            namespace=str(r["ns"]),
            usd=r["usd_sum"],
            input_tokens=int(r["in_sum"]),
            output_tokens=int(r["out_sum"]),
            unpriced_turns=int(r["unpriced"]),
            client=str(r["client"]),
            first_ts=as_aware_utc(r["first_at"]),
            last_ts=as_aware_utc(r["last_at"]),
        )
        for r in found
    ]


async def call_facts(
    rows: SessionRows,
    request_ids: Sequence[str],
    served: Mapping[str, list[int]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, CallFacts]:
    """How each of `request_ids` was made, for those the caller may see. `served`:
    `served_labels`."""
    inner = labelled(
        "request_id AS rid, transport AS via, args['hook_event'] AS hook,"
        " args['recall_trigger'] AS trig, args['recall_cause'] AS why",
        "loom.agent_events",
        f"request_id IN {{rids:Array(String)}} AND kind != 'worker' AND {seen('subject')}"
        f" AND {_SERVED}",
    )
    params: dict[str, Any] = {**rows.params(), **served, "rids": sorted(set(request_ids))}
    found = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT rid, max(via) AS via_v, max(hook) AS hook_v, max(trig) AS trigger_v,
               max(why) AS cause_v
        FROM ({inner})
        GROUP BY rid
        LIMIT 5001
        """,
        params,
        "rids",
    )
    return {
        str(r["rid"]): CallFacts(
            via=str(r["via_v"]),
            hook_event=str(r["hook_v"]),
            trigger=str(r["trigger_v"]),
            cause=str(r["cause_v"]),
        )
        for r in found
    }
