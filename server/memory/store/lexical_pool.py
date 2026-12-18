"""The statements of memory.search's lexical pool over `loom.memory_embeddings`: the
ranking of the rows that hold a query word, the rows at a page's keys, and the nearest
rows of the score at the page's cut.

The word match reads the text indexes on the lowercase, stem and lemma excerpt columns
(`content_excerpt_text`, `content_excerpt_stem_text`, `content_excerpt_lemma_text`),
which yield candidates only: the caller's `where` (`search_sql._build_where`) decides
each row. The ranking reads no vector, so the pool computes a distance only for the
rows its page keeps: those above the cut's score at their keys, and those at it nearest
first, codes first where that read applies.

Under FINAL the skip indexes are read in exact mode, which keeps every granule that
holds a newer version of a kept row, so an older version that held a word never shows
through. The text index's direct read stays off: under FINAL it hands back an empty
block (`server.memory.app.retrieval.retry`).
"""

from __future__ import annotations

from typing import Any

from server.core.vectors.search_settings import vector_search_settings
from server.memory.domain.search_types import _CHClient

# Every pool statement carries these.
POOL_SETTINGS = (
    "query_plan_direct_read_from_text_index = 0, "
    "use_skip_indexes_if_final = 1, "
    "use_skip_indexes_if_final_exact_mode = 1"
)
TOKEN_MATCH = (
    "(hasAnyTokens(e.content_excerpt_lc, {tokens:Array(String)}) "
    "OR hasAnyTokens(e.content_excerpt_stem, {stem_tokens:Array(String)}) "
    "OR hasAnyTokens(e.content_excerpt_lemma, {lemma_tokens:Array(String)}))"
)
# How many of the query's words the lowercase excerpt holds.
LEX_SCORE = (
    "arraySum(arrayMap(t -> if(positionCaseInsensitive(e.content_excerpt_lc, t) > 0, 1.0, 0.0), "
    "{tokens:Array(String)}))"
)
# A row's key under the pool's `where`, which fixes the org, namespace, scope and model.
Key = tuple[str, str, str, str]
_KEY_IN = (
    "(e.agent, e.user_id, e.session_id, e.memory_key)"
    " IN {keys:Array(Tuple(String, String, String, String))}"
)
_ROW_COLUMNS = f"""
            e.memory_key       AS memory_key,
            e.memory_type      AS memory_type,
            e.content_excerpt  AS content_excerpt,
            e.status           AS status,
            e.version          AS version,
            e.content_sha256   AS content_sha256,
            cosineDistance(e.embedding, {{q:Array(Float32)}}) AS distance,
            {LEX_SCORE} AS lex_score,
            toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
            e.temporal_confidence AS temporal_confidence,
            toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
            ifNull(e.source_resource_id, '') AS source_resource_id,
            e.source_class AS source_class,
            e.verified AS verified,
            e.agent AS agent,
            e.user_id AS user_id,
            e.session_id AS session_id,
            e.tags AS tags"""


def key(row: dict[str, Any]) -> Key:
    return (str(row["agent"]), str(row["user_id"]), str(row["session_id"]), str(row["memory_key"]))


async def ranked(
    ch: _CHClient, where: list[str], params: dict[str, Any], *, limit: int
) -> list[dict[str, Any]]:
    """The first `limit` rows under `where` that hold a query word, by how many of the
    words they hold, then by key: each row's key and `lex_score`. It reads no vector and
    no excerpt but the lowercase one, and the query's vector is not sent with it."""
    return await ch.query_all(
        f"""
        SELECT e.agent AS agent, e.user_id AS user_id, e.session_id AS session_id,
               e.memory_key AS memory_key, {LEX_SCORE} AS lex_score
        FROM loom.memory_embeddings AS e FINAL
        WHERE {" AND ".join([*where, TOKEN_MATCH])}
        ORDER BY lex_score DESC, e.memory_key ASC, e.agent, e.user_id, e.session_id
        LIMIT {{limit:UInt32}}
        SETTINGS {POOL_SETTINGS}
        """,
        params={**{k: v for k, v in params.items() if k != "q"}, "limit": int(limit)},
    )


async def rows_at(
    ch: _CHClient, where: list[str], params: dict[str, Any], keys: list[Key]
) -> list[dict[str, Any]]:
    """The rows at `keys` under `where` that still hold a query word, each with its
    distance and `lex_score`, in no order."""
    return await ch.query_all(
        f"""
        SELECT {_ROW_COLUMNS}
        FROM loom.memory_embeddings AS e FINAL
        WHERE {" AND ".join([*where, TOKEN_MATCH, _KEY_IN])}
        SETTINGS {POOL_SETTINGS}
        """,
        params={**params, "keys": keys},
    )


async def level_nearest(
    ch: _CHClient, where: list[str], params: dict[str, Any], *, level: float, places: int
) -> list[dict[str, Any]]:
    """The `places` nearest rows under `where` that hold exactly `level` of the query's
    words: the rows at the page's cut, ordered by distance alone, which is the one order
    the codes-first read serves. The order is exact when those rows are no more than
    that read's short list."""
    vector = vector_search_settings(limit=places, table="loom.memory_embeddings")
    settings_head = f"{vector}," if vector else "SETTINGS"
    return await ch.query_all(
        f"""
        SELECT {_ROW_COLUMNS}
        FROM loom.memory_embeddings AS e FINAL
        WHERE {" AND ".join([*where, TOKEN_MATCH, f"{LEX_SCORE} = {{level:Float64}}"])}
        ORDER BY distance ASC
        LIMIT {{places:UInt32}}
        {settings_head} {POOL_SETTINGS}
        """,
        params={**params, "level": float(level), "places": int(places)},
    )
