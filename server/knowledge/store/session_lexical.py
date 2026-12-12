"""The statements of session search over recorded turns (`loom.conversations`): the words
ranking, the per-partition count the candidate cap reads, the turn numbers with the page's
text, and the thread titles. Each builds one statement from its arguments and returns rows;
the ranking logic is `server.knowledge.app.session_search`.

Only user and assistant turns are searched. The text index `content_text` is on the
expression `lowerUTF8(content)`, so every predicate spells that expression exactly: any
other spelling reads every granule.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from server.core import bm25
from server.core.ch import caller_shaped
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_where
from server.knowledge.domain.session_reach import Reach, reach_sql
from server.knowledge.store.lexical import text_index_settings

# The text index's expression. Spelled the same in every predicate so the index is used.
TEXT = "lowerUTF8(content)"
# A turn's words for its score and its length, split once.
_WORDS = (
    f"WITH splitByNonAlpha({TEXT}) AS words, "
    f"length(arrayFilter(t -> length(t) >= {bm25.MIN_TERM_LEN}, words)) AS dl"
)
_SCORE = bm25.bm25_sum_sql(
    bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
    "{idfs:Array(Float32)}",
    dl="dl",
    avgdl="{avgdl:Float32}",
)


@dataclass(frozen=True, slots=True)
class TurnFilter:
    """Which recorded turns one statement reads."""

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
    thread_id: str | None = None
    role: str | None = None
    run_id: str | None = None
    user_id: str | None = None
    # Only the turns a user saved through conversation.save_message.
    saved_only: bool = False
    # The token's read ceiling.
    scope: ReadFilters = WHOLE_NAMESPACE
    # The oldest partition (toYYYYMM) read; '' reads every one. Set past the candidate cap.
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
    parameter to the second, which would drop the end of an `until` window."""
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def where(f: TurnFilter, params: dict[str, Any], *, count_only: bool = False) -> list[str]:
    """The predicates of a statement over `f`, their values bound into `params`.
    `count_only` (the partition count) leaves out the phrase's pattern and the partition
    floor, so the count is answered from the text index alone."""
    params.update(org=f.org, nss=list(f.namespaces))
    terms = [
        "org = {org:String}",
        "namespace IN {nss:Array(String)}",
        "role IN ('user', 'assistant')",
        "tombstoned_at IS NULL",
        reach_sql(f.reach, params, time_column="ts", mine=f.mine),
    ]
    if f.named_session:
        terms.append("thread_id NOT IN ('', '-')")
    if f.narrow != "none" and f.narrow_tokens:
        function = "hasAnyTokens" if f.narrow == "any" else "hasAllTokens"
        terms.append(f"{function}({TEXT}, {{narrow:Array(String)}})")
        params["narrow"] = list(f.narrow_tokens)
    if f.phrase_tokens:
        terms.append(f"hasAllTokens({TEXT}, {{ptoks:Array(String)}})")
        params["ptoks"] = list(f.phrase_tokens)
    if f.phrase_re and not count_only:
        terms.append(f"match({TEXT}, {{pre:String}})")
        params["pre"] = f.phrase_re
    if f.since is not None:
        terms.append("ts >= {since:DateTime64(3, 'UTC')}")
        params["since"] = ms_text(f.since)
    if f.until is not None:
        terms.append("ts <= {until:DateTime64(3, 'UTC')}")
        params["until"] = ms_text(f.until)
    equalities = {
        "agent": f.agent,
        "thread_id": f.thread_id,
        "role": f.role,
        "run_id": f.run_id,
        "user_id": f.user_id,
    }
    for column, value in equalities.items():
        if value is not None:
            terms.append(f"{column} = {{eq_{column}:String}}")
            params[f"eq_{column}"] = value
    terms.extend(scope_where(f.scope, params))
    if f.saved_only:
        terms.append("is_saved")
    if f.partition_floor and not count_only:
        terms.append("_partition_id >= {pfloor:String}")
        params["pfloor"] = f.partition_floor
    return terms


async def rank_conversations(
    f: TurnFilter,
    scoring: Scoring | None,
    *,
    window: int,
    order: Literal["relevance", "recent"],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """S1: the first `window` turns under `f`, best BM25 score first (`relevance`) or
    newest first (`recent`); without `scoring` every score is 0. One row per turn however
    many agents logged it, keyed (namespace, thread_id, msg_id, h), `h` the hash of its
    text. A row carries keys and the score, never the text: the page reads that for its
    own turns."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"window": int(window)}
    terms = where(f, params)
    score = "toFloat32(0)"
    if scoring is not None:
        score = _SCORE
        params.update(toks=scoring.tokens, idfs=scoring.idfs, avgdl=max(scoring.avgdl, 1.0))
    order_by = "lexical DESC, ts DESC" if order == "relevance" else "ts DESC"
    with caller_shaped():
        return await ch.query_all(
            f"""
            {_WORDS if scoring is not None else ""}
            SELECT namespace, thread_id AS session_id, msg_id, cityHash64(content) AS h,
                   toString(role) AS said, ts, writer, {score} AS lexical
            FROM loom.conversations
            WHERE {" AND ".join(terms)}
            ORDER BY {order_by}
            LIMIT 1 BY namespace, thread_id, msg_id, h
            LIMIT {{window:UInt32}}
            """,
            params=params,
            **text_index_settings(terms),
        )


async def candidate_partitions(
    f: TurnFilter, *, ch: _CHClient | None = None
) -> list[tuple[str, int]]:
    """S3: (partition, turns) under `f`, newest partition first: what the candidate cap
    walks when the statistics estimate more candidates than it scores. The phrase's
    pattern is left out so the count is read from the text index, an overestimate."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    terms = where(f, params, count_only=True)
    rows = await ch.query_all(
        f"""
        SELECT _partition_id AS p, count() AS n
        FROM loom.conversations
        WHERE {" AND ".join(terms)}
        GROUP BY p
        ORDER BY p DESC
        """,
        params=params,
        settings={"query_plan_direct_read_from_text_index": 1},
    )
    return [(str(r["p"]), int(r["n"])) for r in rows]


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
