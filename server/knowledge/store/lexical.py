"""The statements of knowledge.search's ranked lexical leg over `loom.chunks`: the
ranking, which reads the two lower-case text columns and no vector, and the read that
orders one tie group by distance. The rows of a page are read at their keys
(`source_candidates.chunks_at`)."""

from __future__ import annotations

from typing import Any, Protocol

from server.core import bm25
from server.core.vectors.search_settings import vector_search_settings

# The words a chunk is scored in: its context's and its text's, split once.
WORDS = "arrayConcat(splitByNonAlpha(context_lc), splitByNonAlpha(content_lc))"
# A chunk is a lexical candidate when a query token has a positive count in the words
# the score counts, so no candidate scores 0 and no chunk that scores is left out.
CANDIDATE = "hasAny(words, {toks:Array(String)})"
# A chunk with no text is left out of the corpus statistics and the document
# frequencies, so it is no lexical candidate either, whatever its context.
HAS_TEXT = "content_lc != ''"
KEY = "namespace, source_uri, chunk_idx, doc_version"


class _Reader(Protocol):
    async def query_all(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> list[dict[str, Any]]: ...


def score_sql() -> str:
    """Okapi BM25 of a chunk over `{toks}` and `{idfs}`, tf and the length both counted
    in `words`: the array is split for tf already, so its length costs no second read."""
    return bm25.bm25_sum_sql(
        bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
        "{idfs:Array(Float32)}",
        dl="length(words)",
        avgdl="{avgdl:Float32}",
    )


async def ranked(
    ch: _Reader, where: list[str], params: dict[str, Any], *, window: int
) -> list[dict[str, Any]]:
    """The first `window` candidate keys under `where` by score, then by key: each
    one's key, its score and the score's bits, which say whether two keys tie. The
    table is a plain MergeTree, so one key can hold several rows; the statement keeps
    the best-scored row of each, so a key takes one place of the window. It names
    neither the vector nor `content`, and no text-index function."""
    return await ch.query_all(
        f"""
        WITH {WORDS} AS words
        SELECT {KEY}, {score_sql()} AS lexical,
            reinterpretAsUInt64(lexical) AS lexical_bits
        FROM loom.chunks
        WHERE {" AND ".join([*where, CANDIDATE, HAS_TEXT])}
        ORDER BY lexical DESC, {KEY}
        LIMIT 1 BY {KEY}
        LIMIT {{window:UInt32}}
        """,
        # The ranking names no vector: the query's is not sent with it.
        params={**_without(params, "q", "top_k"), "window": int(window)},
    )


async def tie_group(
    ch: _Reader, where: list[str], params: dict[str, Any], *, bits: int, places: int
) -> list[dict[str, Any]]:
    """The `places` nearest candidates under `where` whose score has exactly `bits`:
    the tie group at a page's cut, ordered by distance alone, which is the one order
    the compact-code read serves. The order is exact when the group is no larger than
    that read's short list, and the vector leg's order otherwise. It returns rows, not
    keys: a `LIMIT 1 BY` the key between the order and the limit is a shape that read
    does not serve, so a key that holds several rows among the nearest is returned
    once a row and its caller keeps the first."""
    tied = f"reinterpretAsUInt64({score_sql()}) = {{bits:UInt64}}"
    return await ch.query_all(
        f"""
        WITH {WORDS} AS words
        SELECT {KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
        FROM loom.chunks
        WHERE {" AND ".join([*where, CANDIDATE, HAS_TEXT, tied])}
        ORDER BY distance ASC
        LIMIT {{places:UInt32}}
        {vector_search_settings(table="loom.chunks")}
        """,
        params={**_without(params, "top_k"), "bits": int(bits), "places": int(places)},
    )


def _without(params: dict[str, Any], *names: str) -> dict[str, Any]:
    return {name: value for name, value in params.items() if name not in names}
