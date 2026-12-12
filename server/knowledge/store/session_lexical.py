"""The statements of session search over past-session turns, from two sources: the recorded
conversations (`loom.conversations`) and the turns extraction keeps as evidence
(`loom.memory_evidence`, written by `memory.set_from_messages`). Each function builds one
statement from its arguments and returns rows; the ranking logic is
`server.knowledge.app.session_search`, and `memory.recall` pages the evidence through
`evidence_page` and `evidence_count`.

Only user and assistant turns are searched. Each source's text index is on one expression,
and every predicate spells that expression exactly (`TurnTable.text`): any other spelling reads
every granule. The conversations index is on `lowerUTF8(content)`, the evidence index on the
stored column `content_lc`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from server.core import bm25
from server.core.ch import caller_shaped
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_where
from server.knowledge.domain.session_reach import Reach, reach_sql
from server.knowledge.store.lexical import text_index_settings


@dataclass(frozen=True, slots=True)
class TurnTable:
    """A table session search reads turns from, and the names its statements use."""

    name: str
    # The text index's expression: the only spelling the index answers.
    text: str
    # When the turn was said.
    time: str
    # The session id column.
    session: str


CONVERSATIONS = TurnTable("loom.conversations", "lowerUTF8(content)", "ts", "thread_id")
EVIDENCE = TurnTable("loom.memory_evidence", "content_lc", "observed_at", "session_id")
# How many of the counted tokens a turn holds (`words` is the turn's split text).
_MATCHED = "arraySum(t -> has(words, t), {counted:Array(String)})"
_SCORE = bm25.bm25_sum_sql(
    bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
    "{idfs:Array(Float32)}",
    dl="dl",
    avgdl="{avgdl:Float32}",
)


def _words(table: TurnTable) -> str:
    """A turn's words for its score, its length and its counted tokens, split once."""
    return (
        f"WITH splitByNonAlpha({table.text}) AS words, "
        f"length(arrayFilter(t -> length(t) >= {bm25.MIN_TERM_LEN}, words)) AS dl"
    )


@dataclass(frozen=True, slots=True)
class TurnFilter:
    """Which past-session turns one statement reads."""

    org: str
    namespaces: list[str]
    # The caller's reach in `namespaces`: whose turns it reads, and the retention window.
    reach: Reach
    # Only the caller's own sessions, in every namespace.
    mine: bool = False
    # The words that narrow the read through the text index: a turn holding any of them,
    # all of them, or no narrowing (a phrase or the other filters narrow).
    narrow: Literal["any", "all", "none"] = "none"
    narrow_tokens: list[str] = field(default_factory=list)
    # An exact phrase: every one of its tokens, any length, for the index, and the
    # word-bounded RE2 pattern a turn's lower-cased text must match; '' for no phrase.
    phrase_tokens: list[str] = field(default_factory=list)
    phrase_re: str = ""
    since: datetime | None = None
    until: datetime | None = None
    # One agent's turns; None reads every agent's.
    agent: str | None = None
    # One session's turns, and the turns of every session but one.
    thread_id: str | None = None
    exclude_thread: str | None = None
    role: str | None = None
    run_id: str | None = None
    user_id: str | None = None
    # Only the turns whose metadata names this repository id.
    repo: str | None = None
    # Only the turns a user saved through conversation.save_message (conversations only).
    saved_only: bool = False
    # The token's read ceiling.
    scope: ReadFilters = WHOLE_NAMESPACE
    # The oldest partition id read; '' reads every one. Set past the candidate cap.
    partition_floor: str = ""
    # Only the rows of a named session: '' and '-' name none.
    named_session: bool = False


@dataclass(frozen=True, slots=True)
class Scoring:
    """What the words ranking scores with: the query's rarest tokens with their IDFs, and
    the average turn length, all from the namespaces' word statistics."""

    tokens: list[str]
    idfs: list[float]
    avgdl: float


def ms_text(at: datetime) -> str:
    """`at` as the DateTime64(3) text ClickHouse parses: the driver binds a datetime
    parameter to the second, which would drop the end of an `until` window. A naive `at`
    is UTC, never the host's local time."""
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def where(
    f: TurnFilter,
    params: dict[str, Any],
    *,
    table: TurnTable = CONVERSATIONS,
    count_only: bool = False,
) -> list[str]:
    """The predicates of a statement over `f` in `table`, their values bound into `params`.
    `count_only` (the partition count) leaves out the phrase's pattern and the partition
    floor, so the count is answered from the text index alone."""
    params.update(org=f.org, nss=list(f.namespaces))
    terms = [
        "org = {org:String}",
        "namespace IN {nss:Array(String)}",
        "role IN ('user', 'assistant')",
        "tombstoned_at IS NULL",
        reach_sql(f.reach, params, time_column=table.time, mine=f.mine),
    ]
    if table is EVIDENCE:
        # Evidence also holds documents; only the messages are turns.
        terms.append("source_type = 'message'")
    if f.named_session:
        terms.append(f"{table.session} NOT IN ('', '-')")
    if f.narrow != "none" and f.narrow_tokens:
        function = "hasAnyTokens" if f.narrow == "any" else "hasAllTokens"
        terms.append(f"{function}({table.text}, {{narrow:Array(String)}})")
        params["narrow"] = list(f.narrow_tokens)
    if f.phrase_tokens:
        terms.append(f"hasAllTokens({table.text}, {{ptoks:Array(String)}})")
        params["ptoks"] = list(f.phrase_tokens)
    if f.phrase_re and not count_only:
        terms.append(f"match({table.text}, {{pre:String}})")
        params["pre"] = f.phrase_re
    if f.since is not None:
        terms.append(f"{table.time} >= {{since:DateTime64(3, 'UTC')}}")
        params["since"] = ms_text(f.since)
    if f.until is not None:
        terms.append(f"{table.time} <= {{until:DateTime64(3, 'UTC')}}")
        params["until"] = ms_text(f.until)
    equalities = {
        "agent": f.agent,
        table.session: f.thread_id,
        "role": f.role,
        "run_id": f.run_id,
        "user_id": f.user_id,
    }
    for column, value in equalities.items():
        if value is not None:
            terms.append(f"{column} = {{eq_{column}:String}}")
            params[f"eq_{column}"] = value
    if f.exclude_thread is not None:
        terms.append(f"{table.session} != {{not_session:String}}")
        params["not_session"] = f.exclude_thread
    if f.repo is not None:
        terms.append("JSONExtractString(metadata, 'repo') = {repo:String}")
        params["repo"] = f.repo
    terms.extend(scope_where(f.scope, params))
    if f.saved_only:
        terms.append("is_saved")
    if f.partition_floor and not count_only:
        terms.append("_partition_id >= {pfloor:String}")
        params["pfloor"] = f.partition_floor
    return terms


def _ranked_columns(
    table: TurnTable, scoring: Scoring | None, counted: Sequence[str], params: dict[str, Any]
) -> tuple[str, str, str]:
    """(the WITH clause, the score, the matched count) of a ranking statement over
    `table`, their values bound into `params`. Without `scoring` every score is 0, and
    without `counted` every count is 0; the turn's text is split only when one needs it."""
    score, matched = "toFloat32(0)", "toUInt32(0)"
    if scoring is not None:
        score = _SCORE
        params.update(toks=scoring.tokens, idfs=scoring.idfs, avgdl=max(scoring.avgdl, 1.0))
    if counted:
        matched = _MATCHED
        params["counted"] = list(counted)
    split = scoring is not None or bool(counted)
    return (_words(table) if split else ""), score, matched


async def rank_conversations(
    f: TurnFilter,
    scoring: Scoring | None,
    *,
    window: int,
    order: Literal["relevance", "recent"],
    counted: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """S1: the first `window` recorded turns under `f`, best BM25 score first (`relevance`)
    or newest first (`recent`); without `scoring` every score is 0. One row per turn however
    many agents logged it, keyed (namespace, thread_id, msg_id, h), `h` the hash of its
    text. `matched` is how many of `counted` the turn holds. A row carries keys and the
    score, never the text: the page reads that for its own turns."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"window": int(window)}
    terms = where(f, params)
    words, score, matched = _ranked_columns(CONVERSATIONS, scoring, counted, params)
    order_by = "lexical DESC, ts DESC" if order == "relevance" else "ts DESC"
    with caller_shaped():
        return await ch.query_all(
            f"""
            {words}
            SELECT namespace, thread_id AS session_id, msg_id, cityHash64(content) AS h,
                   toString(role) AS said, ts, writer, {score} AS lexical, {matched} AS matched
            FROM loom.conversations
            WHERE {" AND ".join(terms)}
            ORDER BY {order_by}
            LIMIT 1 BY namespace, thread_id, msg_id, h
            LIMIT {{window:UInt32}}
            """,
            params=params,
            **text_index_settings(terms),
        )


async def rank_evidence(
    f: TurnFilter,
    scoring: Scoring | None,
    *,
    window: int,
    order: Literal["relevance", "recent"],
    counted: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """S2: the first `window` evidence turns under `f`, ranked as `rank_conversations`
    ranks recorded ones. One row per turn however many extraction windows kept it, keyed
    (namespace, session_id, said, sha), `sha` its text's content_sha256. No FINAL: an
    evidence row is written once and never updated, so no id has two versions."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"window": int(window)}
    terms = where(f, params, table=EVIDENCE)
    words, score, matched = _ranked_columns(EVIDENCE, scoring, counted, params)
    order_by = "lexical DESC, observed_at DESC" if order == "relevance" else "observed_at DESC"
    with caller_shaped():
        return await ch.query_all(
            f"""
            {words}
            SELECT namespace, session_id, toString(role) AS said,
                   toString(content_sha256) AS sha, toTimeZone(observed_at, 'UTC') AS ts,
                   writer, {score} AS lexical, {matched} AS matched
            FROM loom.memory_evidence
            WHERE {" AND ".join(terms)}
            ORDER BY {order_by}
            LIMIT 1 BY namespace, session_id, role, content_sha256
            LIMIT {{window:UInt32}}
            """,
            params=params,
            **text_index_settings(terms),
        )


async def candidate_partitions(
    f: TurnFilter, *, table: TurnTable = CONVERSATIONS, ch: _CHClient | None = None
) -> list[tuple[str, int]]:
    """S3: (partition, turns) under `f` in `table`, newest partition first: what the
    candidate cap walks when the statistics estimate more candidates than it scores. The
    phrase's pattern is left out so the count is read from the text index, an
    overestimate."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    terms = where(f, params, table=table, count_only=True)
    rows = await ch.query_all(
        f"""
        SELECT _partition_id AS p, count() AS n
        FROM {table.name}
        WHERE {" AND ".join(terms)}
        GROUP BY p
        ORDER BY p DESC
        """,
        params=params,
        settings={"query_plan_direct_read_from_text_index": 1},
    )
    return [(str(r["p"]), int(r["n"])) for r in rows]


async def sessions_with_conversations(
    org: str, pairs: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """S4: those of `pairs` (namespace, session id) that have recorded conversation rows,
    live or deleted: an evidence hit of such a session is left out, so a session is found
    in one source only."""
    if not pairs:
        return set()
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT DISTINCT namespace, thread_id
        FROM loom.conversations
        WHERE org = {org:String}
          AND (namespace, thread_id) IN {pairs:Array(Tuple(String, String))}
        """,
        params={"org": org, "pairs": sorted(set(pairs))},
    )
    return {(str(r["namespace"]), str(r["thread_id"])) for r in rows}


async def conversation_turn_numbers(
    org: str, keys: list[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """S5: each live turn of `keys` (namespace, thread_id, msg_id), with its place in its
    session (`n`, from 1), the hash of its text (`h`), its text (`turn_text`, a name
    that does not shadow the `content` the hash reads) and the writers of its live rows
    (`writers`). Every user and assistant turn of those sessions is numbered, in the order
    said; a deleted turn keeps its number, so deleting one does not renumber the rest. Only
    the turns of `keys` carry their text through the numbering. A msg_id two agents gave
    to different turns returns each."""
    if not keys:
        return []
    ch = ch or _default_client()
    pairs = sorted({(ns, sid) for ns, sid, _ in keys})
    return await ch.query_all(
        """
        SELECT namespace, thread_id, msg_id, h, n, turn_text, writers
        FROM (
            SELECT namespace, thread_id, msg_id, h, turn_text, writers, live,
                   row_number() OVER (PARTITION BY namespace, thread_id
                                      ORDER BY first_ts, msg_id, h) AS n
            FROM (
                WITH (namespace, thread_id, msg_id)
                         IN {keys:Array(Tuple(String, String, String))} AS on_page
                SELECT namespace, thread_id, msg_id, cityHash64(content) AS h,
                       min(ts) AS first_ts, anyIf(content, on_page) AS turn_text,
                       groupUniqArrayIf(writer, on_page AND tombstoned_at IS NULL) AS writers,
                       countIf(tombstoned_at IS NULL) > 0 AS live
                FROM loom.conversations
                WHERE org = {org:String}
                  AND (namespace, thread_id) IN {pairs:Array(Tuple(String, String))}
                  AND role IN ('user', 'assistant')
                GROUP BY namespace, thread_id, msg_id, h
            )
        )
        WHERE (namespace, thread_id, msg_id) IN {keys:Array(Tuple(String, String, String))}
          AND live
        """,
        params={"org": org, "pairs": pairs, "keys": sorted(set(keys))},
    )


async def evidence_turn_numbers(
    org: str, keys: list[tuple[str, str, str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """S6: each evidence turn of `keys` (namespace, session_id, said, sha), with its place
    in its session (`n`, from 1) and its text (`turn_text`). Every user and assistant turn
    kept for those sessions is numbered once, by its first copy written, in the order said:
    windows in the order written (`created_at`), then each message's place in its window
    (`metadata.index`). A later window that repeats a turn never moves it. Only the turns
    of `keys` carry their text."""
    if not keys:
        return []
    ch = ch or _default_client()
    pairs = sorted({(ns, sid) for ns, sid, _, _ in keys})
    return await ch.query_all(
        """
        SELECT namespace, session_id, said, sha, n, turn_text
        FROM (
            SELECT namespace, session_id, said, sha, turn_text,
                   row_number() OVER (PARTITION BY namespace, session_id
                                      ORDER BY created_at, idx, evidence_id) AS n
            FROM (
                WITH (namespace, session_id, toString(role), toString(content_sha256))
                         IN {keys:Array(Tuple(String, String, String, String))} AS on_page
                SELECT namespace, session_id, role, content_sha256, toString(role) AS said,
                       toString(content_sha256) AS sha, created_at, evidence_id,
                       JSONExtractUInt(metadata, 'index') AS idx,
                       if(on_page, content, '') AS turn_text
                FROM loom.memory_evidence
                WHERE org = {org:String}
                  AND (namespace, session_id) IN {pairs:Array(Tuple(String, String))}
                  AND role IN ('user', 'assistant') AND source_type = 'message'
                  AND tombstoned_at IS NULL
                ORDER BY created_at, idx, evidence_id
                LIMIT 1 BY namespace, session_id, role, content_sha256
            )
        )
        WHERE (namespace, session_id, said, sha)
              IN {keys:Array(Tuple(String, String, String, String))}
        """,
        params={"org": org, "pairs": pairs, "keys": sorted(set(keys))},
    )


async def evidence_page(
    f: TurnFilter,
    scoring: Scoring | None,
    *,
    counted: Sequence[str],
    order: Literal["relevance", "recent"],
    limit: int,
    offset: int = 0,
    cursor: tuple[datetime, str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """`memory.recall`'s page: `limit` evidence turns under `f` with their text, best BM25
    score first then newest (`relevance`, paged by `offset`), or newest first (`recent`,
    paged by the keyset `cursor`, the last row's (observed_at, evidence_id)). Each turn is
    one row however many extraction windows kept it: its first copy written, chosen before
    the page is cut, so a turn never shows on two pages. `matched` is how many of `counted`
    it holds. The copies are collapsed over every candidate, so the sort is not a top-N."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"lim": int(limit), "off": int(offset) if order == "relevance" else 0}
    terms = where(f, params, table=EVIDENCE)
    words, score, matched = _ranked_columns(EVIDENCE, scoring, counted, params)
    after = ""
    if order == "recent" and cursor is not None:
        after = "WHERE (observed_at, evidence_id) < ({cur_ts:DateTime}, {cur_id:UUID})"
        params["cur_ts"], params["cur_id"] = cursor
    order_by = "observed_at DESC, evidence_id DESC"
    if order == "relevance":
        order_by = "lexical DESC, " + order_by
    # The projected copies are aliased away from the column names the keyset compares.
    return await ch.query_all(
        f"""
        SELECT toString(evidence_id) AS eid, session_id, said, actor,
               toString(observed_at) AS observed, content, matched
        FROM (
            {words}
            SELECT evidence_id, namespace, session_id, role, content_sha256,
                   toString(role) AS said, actor, observed_at, content,
                   {score} AS lexical, {matched} AS matched
            FROM loom.memory_evidence
            WHERE {" AND ".join(terms)}
            ORDER BY created_at, evidence_id
            LIMIT 1 BY namespace, session_id, role, content_sha256
        )
        {after}
        ORDER BY {order_by}
        LIMIT {{lim:UInt32}} OFFSET {{off:UInt32}}
        """,
        params=params,
        **text_index_settings(terms),
    )


async def evidence_count(f: TurnFilter, *, ch: _CHClient | None = None) -> int:
    """S12: how many evidence turns `f` matches, each counted once however many extraction
    windows kept it: `memory.recall`'s `total_matched`."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    terms = where(f, params, table=EVIDENCE)
    rows = await ch.query_all(
        f"""
        SELECT uniqExact(namespace, session_id, role, content_sha256) AS n
        FROM loom.memory_evidence
        WHERE {" AND ".join(terms)}
        """,
        params=params,
        **text_index_settings(terms),
    )
    return int(rows[0]["n"]) if rows else 0


async def thread_titles(
    org: str, pairs: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], str]:
    """S7: (namespace, thread_id) -> the thread's latest title, for the threads that have
    one, across namespaces in one statement."""
    if not pairs:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT namespace, thread_id, argMax(title, updated_at) AS title
        FROM loom.conversation_threads
        WHERE org = {org:String}
          AND (namespace, thread_id) IN {pairs:Array(Tuple(String, String))}
        GROUP BY namespace, thread_id
        """,
        params={"org": org, "pairs": sorted(set(pairs))},
    )
    return {(str(r["namespace"]), str(r["thread_id"])): str(r["title"] or "") for r in rows}
