"""The term statistics, the lexical ranking and the postings report of content namespaces,
read from their shards under the Postgres authority
(docs/architecture/content-shards.md#the-twins-of-mains-other-reads): the twins of what
`knowledge.app.bm25` (corpus size, average length, document frequencies),
`chunk_terms.ranked` with `chunk_terms.keys` (the postings ranking) and
`chunk_terms.postings` (a namespace's postings report) read of the cell's chunks, for the
content tier's switch to point their readers at. No op, worker, boot step or CLI command
calls it yet; ClickHouse-only and Loom Lite never do.

`term_df` holds the signed deltas each version's postings write, a chunk counted while its
version is live, namespace-wide and visible, so a version an erasure, a delete or a later
version ended is not counted. Its postings and pairs stay until the daily step deletes them,
so the ranking keeps a posting only where its version is its document's newest landed head
and that head is live: a masked or erased version is never counted and never returned.
Each statement goes to every shard holding a namespace read, beside its `placement` rows,
over the key range each owns of a spread namespace (`shard_tables.read`); a restoring
namespace refuses with 503, one an erasure is dropping with ERASURE_RUNNING (409), as its
writer refuses it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import bm25
from server.knowledge.domain.chunk_terms import COMPLETE
from server.knowledge.domain.content_postings import CORPUS_TERM, term_id
from server.knowledge.store import shard_reads
from server.knowledge.store.content_postings import DOC_KEY8
from server.knowledge.store.shard_tables import read

STATS: Final = "/* content:term_stats */"
RANKED: Final = "/* content:term_ranked */"
REPORT: Final = "/* content:postings_report */"

# Each term's counted chunks and postings in the namespaces of a shard, summed over levels.
COUNTS = (
    "SELECT 1 AS found, ns_id, term, sum(chunks) AS chunks, sum(postings) AS postings "
    "FROM term_df WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND term IN {terms:Array(UInt64)} GROUP BY ns_id, term"
)


async def _counts(
    org: str, namespaces: Sequence[str], terms: Sequence[int]
) -> dict[tuple[str, int], tuple[int, int]]:
    """Each (namespace, term)'s counted chunks and postings, summed over the namespace's
    slices; a slice that counts below zero for a while counts as zero, as the search's
    rollup reads it (`content_bm25`)."""
    answer = await read(org, namespaces, f"{STATS} {COUNTS}", {"terms": sorted(set(terms))})
    names = {e.ns_id: n for n, e in answer.entries.items()}
    out: dict[tuple[str, int], tuple[int, int]] = {}
    for r in answer.all_rows():
        key = (names[int(r["ns_id"])], int(r["term"]))
        chunks, postings = out.get(key, (0, 0))
        out[key] = (chunks + max(int(r["chunks"]), 0), postings + max(int(r["postings"]), 0))
    return out


async def corpus_stats(org: str, namespaces: Sequence[str]) -> tuple[int, float]:
    """`bm25.corpus_stats` over the content namespaces `namespaces`: (N, avgdl), N the
    chunks `term_df` counts and avgdl their summed length over N, in the words a posting
    counts its chunk's length in."""
    found = await _counts(org, namespaces, [CORPUS_TERM])
    n = sum(chunks for chunks, _ in found.values())
    length = sum(postings for _, postings in found.values())
    return n, (length / n if n else 0.0)


async def dfs(
    org: str, namespaces: Sequence[str], tokens: Sequence[str]
) -> dict[tuple[str, str], int]:
    """`bm25.dfs` over the content namespaces `namespaces`: each token's document
    frequency in each namespace, by (namespace, token), the chunks `term_df` counts that
    hold it; 0 for a token a namespace holds none of."""
    terms = {t: term_id(t) for t in dict.fromkeys(tokens)}
    found = await _counts(org, namespaces, list(terms.values()))
    return {
        (ns, t): found.get((ns, term), (0, 0))[0] for ns in namespaces for t, term in terms.items()
    }


async def idfs_for(
    org: str, namespaces: Sequence[str], tokens: Sequence[str], n_docs: int
) -> list[float]:
    """`bm25.idfs_for` over the content namespaces `namespaces`: each token's IDF,
    aligned with `tokens`, its document frequency summed over them."""
    found = await dfs(org, namespaces, tokens)
    return [bm25.idf(sum(found[ns, t] for ns in namespaces), n_docs) for t in tokens]


async def lexical_stats(
    org: str, namespaces: Sequence[str], tokens: Sequence[str]
) -> tuple[float, list[float]]:
    """`bm25.lexical_stats` over the content namespaces `namespaces`: (avgdl, the IDFs
    aligned with `tokens`), (avgdl, []) on an empty corpus. A failed read raises: the
    caller decides whether its lexical leg may run without statistics."""
    n, avgdl = await corpus_stats(org, namespaces)
    if n <= 0:
        return avgdl, []
    return avgdl, await idfs_for(org, namespaces, tokens, n)


# -- the ranking --------------------------------------------------------------------------


@dataclass(frozen=True)
class RankedChunk:
    """A chunk the postings ranking found: its key as main's chunk key names it
    (`chunk_terms.keys`), and its BM25 score with the score's bits, which order as it
    does."""

    namespace: str
    source_uri: str
    chunk_idx: int
    doc_version: int
    lexical: float
    lexical_bits: int


def _score(tokens: int) -> str:
    """Okapi BM25 of one chunk over its postings of the query's `tokens` terms, the
    expression main's postings ranking computes (`chunk_terms.score_sql`) over each
    posting's count and its chunk's length, of the same types, so the two are equal bit for
    bit; `maxIf` and `any` read a posting a replay stored twice as one."""
    counts = ", ".join(
        f"toUInt64(maxIf(term_count, term = {{r_t{i}:UInt64}}))" for i in range(tokens)
    )
    return bm25.bm25_sum_sql(
        f"[{counts}]",
        "{idfs:Array(Float32)}",
        dl="toUInt64(any(chunk_length))",
        avgdl="{avgdl:Float32}",
    )


def ranked_sql(tokens: int, *, shared_only: bool, include_hidden: bool) -> str:
    """The first `window` chunks of a shard's namespaces by score, then by key: the
    postings of the query's terms, the hidden ones only with `include_hidden`, grouped by
    chunk; each kept where its version is its document's newest landed head and that head
    is live (and shared, for `shared_only`), read by the candidates' document keys."""
    hidden = "" if include_hidden else " AND hidden = 0"
    shared = " AND h.user_id = '-'" if shared_only else ""
    key8 = DOC_KEY8.format("doc_key")
    return f"""
WITH c AS (
    SELECT ns_id, doc_key8, content_version, chunk, {_score(tokens)} AS lexical
    FROM postings
    PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
        AND term IN {{terms:Array(UInt64)}}
    WHERE 1{hidden}{{owned}}
    GROUP BY ns_id, doc_key8, content_version, chunk
),
h AS (
    SELECT ns_id, {key8} AS doc_key8,
        argMax(content_version, {shard_reads.NEWEST}) AS version,
        toString(argMax(state, {shard_reads.NEWEST})) AS state,
        argMax(source_uri, {shard_reads.NEWEST}) AS source_uri,
        argMax(user_id, {shard_reads.NEWEST}) AS user_id
    FROM heads
    PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
        AND (ns_id, {key8}) IN (SELECT ns_id, doc_key8 FROM c)
    WHERE heads.state != 'withdrawn'
    GROUP BY ns_id, doc_key
)
SELECT 1 AS found, c.ns_id AS ns_id, h.source_uri AS source_uri, c.chunk AS chunk,
    c.content_version AS content_version, c.lexical AS lexical,
    reinterpretAsUInt64(c.lexical) AS lexical_bits
FROM c INNER JOIN h ON h.ns_id = c.ns_id AND h.doc_key8 = c.doc_key8
    AND h.version = c.content_version
WHERE h.state = 'live'{shared}
ORDER BY lexical DESC, ns_id, c.doc_key8, chunk
LIMIT {{window:UInt32}}
"""


async def ranked(
    org: str,
    namespaces: Sequence[str],
    tokens: Sequence[str],
    *,
    idfs: Sequence[float],
    avgdl: float,
    window: int,
    shared_only: bool = False,
    include_hidden: bool = False,
) -> list[RankedChunk]:
    """`chunk_terms.ranked` with `chunk_terms.keys` over the content namespaces
    `namespaces`: the first `window` chunks by their BM25 score over the postings of
    `tokens`, IDFs `idfs` aligned with them and the corpus' average length `avgdl`, each
    with its key. A shared-only read keeps shared documents alone, and a hidden chunk is a
    candidate only with `include_hidden`, as main's candidates (`chunk_terms._candidates`).
    The scores are main's for the same postings and statistics; ties go in key order, not
    main's version-id order; main's pruning returns the same rows and has no twin."""
    if not tokens or window <= 0:
        return []
    terms = [term_id(t) for t in tokens]
    params: dict[str, Any] = {
        "terms": sorted(set(terms)),
        "idfs": [float(x) for x in idfs],
        "avgdl": float(avgdl),
        "window": int(window),
        **{f"r_t{i}": term for i, term in enumerate(terms)},
    }
    sql = ranked_sql(len(terms), shared_only=shared_only, include_hidden=include_hidden)
    answer = await read(org, namespaces, f"{RANKED} {sql}", params)
    names = {e.ns_id: n for n, e in answer.entries.items()}
    found = [
        RankedChunk(
            names[int(r["ns_id"])],
            str(r["source_uri"]),
            int(r["chunk"]),
            int(r["content_version"]),
            float(r["lexical"]),
            int(r["lexical_bits"]),
        )
        for r in answer.all_rows()
    ]
    found.sort(key=lambda c: (-c.lexical, c.namespace, c.source_uri, c.chunk_idx))
    return found[:window]


# -- the postings report ------------------------------------------------------------------

# Each namespace's chunk rows of live versions in `chunk_terms` and the live chunks of its
# heads that hold text and a vector of record under the served model, as `chunk_terms`'
# report counts them on the cell.
_REPORT = f"""
WITH h AS (
    SELECT ns_id, doc_key, argMax(content_version, {shard_reads.NEWEST}) AS content_version,
        toString(argMax(state, {shard_reads.NEWEST})) AS state
    FROM heads PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
    WHERE heads.state != 'withdrawn'
    GROUP BY ns_id, doc_key
    HAVING state = 'live'
)
SELECT 1 AS found, ns_id,
    (SELECT count() FROM chunk_terms WHERE org_id = {{org_id:UInt64}}
        AND (content_version, ns_id, doc_key) IN (SELECT content_version, ns_id, doc_key FROM h)
        AND ns_id = n.ns_id) AS chunk_rows,
    (SELECT uniqExact(doc_key, content_version, chunk) FROM vectors
        WHERE org_id = {{org_id:UInt64}} AND model = {{model:String}}
        AND (content_version, ns_id, doc_key) IN (SELECT content_version, ns_id, doc_key FROM h)
        AND ns_id = n.ns_id) AS rankable_chunks
FROM (SELECT arrayJoin({{ns:Array(UInt64)}}) AS ns_id) AS n
"""


async def postings(org: str, namespace: str, *, model: str) -> list[dict[str, Any]]:
    """`chunk_terms.postings` of one content namespace, in the row main's Postgres-mode
    report answers: its live versions' chunk rows and its rankable chunks, those with a
    vector of record under `model` (a chunk with no text has no segment with postings, and
    none is written a vector), state `complete`, since a batch writes a version's postings
    with its chunks, and no check or reset, which a shard never runs. No row for a
    namespace that holds neither."""
    answer = await read(org, [namespace], f"{REPORT} {_REPORT}", {"model": model})
    chunk_rows = rankable = 0
    for r in answer.all_rows():
        chunk_rows += int(r["chunk_rows"])
        rankable += int(r["rankable_chunks"])
    if not (chunk_rows or rankable):
        return []
    return [
        {
            "namespace": namespace,
            "state": COMPLETE,
            "chunk_rows": chunk_rows,
            "rankable_chunks": rankable,
            "checked_at": None,
            "filled_by_last_check": 0,
            "orphans_found_by_last_check": 0,
            "reset_requested_at": None,
        }
    ]


__all__ = [
    "RANKED",
    "REPORT",
    "STATS",
    "RankedChunk",
    "corpus_stats",
    "dfs",
    "idfs_for",
    "lexical_stats",
    "postings",
    "ranked",
    "ranked_sql",
]
