"""The term statistics, the lexical ranking and the postings report of content namespaces,
read from their shards under the Postgres authority
(docs/architecture/content-shards.md#the-twins-of-mains-other-reads): the twins of what
`knowledge.app.bm25` (corpus size, average length, document frequencies),
`chunk_terms.ranked` with `chunk_terms.keys` (the postings ranking) and
`chunk_terms.postings` (the postings report) read of the cell's chunks, for the content
tier's switch to point their readers at. No op, worker, boot step or CLI command calls it
yet; ClickHouse-only and Loom Lite never do.

`term_df` holds the signed deltas each version's postings write, a chunk counted while its
version is live, namespace-wide and visible and its document carries no label, so a version
an erasure, a delete or a later version ended is not counted. The statistics are of those
chunks alone, where main's count every live chunk with text: a namespace that holds hidden
chunks, documents of a group that is not namespace-wide or labelled documents answers
another corpus size, average length and document frequencies than main's, as a content
search's statistics do. Postings and pairs stay until the daily step deletes them, so the
ranking keeps a posting only where its version is its document's newest landed head and
that head is live: a masked or erased version is never counted and never returned. Each
statement goes to every shard holding a namespace read, beside its `placement` rows, over
the key range each owns of a spread namespace (`shard_tables.read`); a restoring namespace
refuses with 503, one an erasure is dropping with ERASURE_RUNNING (409), as its writer
refuses it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import bm25, content_directory
from server.core.vectors.prefix import parse_prefix_label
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
    chunks `term_df` counts (those a namespace-wide, unlabelled search reads, not every
    live chunk main counts) and avgdl their summed length over N, in the words a posting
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
    hold it (as `corpus_stats` counts them); 0 for a token a namespace holds none of."""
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
    is live (and shared, for `shared_only`), the heads read by the candidates' document
    keys."""
    hidden = "" if include_hidden else " AND hidden = 0"
    shared = " AND h.user_id = '-'" if shared_only else ""
    key8 = DOC_KEY8.format("doc_key")
    candidates = (
        "FROM postings PREWHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
        f"AND term IN {{terms:Array(UInt64)}} WHERE 1{hidden}{{owned8}}"
    )
    return f"""
WITH h AS (
    SELECT ns_id, {key8} AS doc_key8,
        argMax(content_version, {shard_reads.NEWEST}) AS version,
        toString(argMax(state, {shard_reads.NEWEST})) AS state,
        argMax(source_uri, {shard_reads.NEWEST}) AS source_uri,
        argMax(user_id, {shard_reads.NEWEST}) AS user_id
    FROM heads
    PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
        AND (ns_id, {key8}) IN (SELECT DISTINCT ns_id, doc_key8 {candidates})
    WHERE heads.state != 'withdrawn'
    GROUP BY ns_id, doc_key
)
SELECT 1 AS found, c.ns_id AS ns_id, h.source_uri AS source_uri, c.chunk AS chunk,
    c.content_version AS content_version, c.lexical AS lexical,
    reinterpretAsUInt64(c.lexical) AS lexical_bits
FROM (
    SELECT ns_id, doc_key8, content_version, chunk, {_score(tokens)} AS lexical
    {candidates}
    GROUP BY ns_id, doc_key8, content_version, chunk
) AS c
INNER JOIN h ON h.ns_id = c.ns_id AND h.doc_key8 = c.doc_key8 AND h.version = c.content_version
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

# Each namespace's chunk rows of live versions in `chunk_terms` that hold a term and the
# live chunks of its heads that hold text and a vector of record under the served model
# (`served`, each namespace's serving model when it is that model cut to the content
# width), as `chunk_terms`' report counts them on the cell, which keeps no row of a chunk
# with no term; 0 for none (`placed`'s join_use_nulls 0).
REPORT_SQL = f"""
WITH h AS (
    SELECT ns_id, doc_key, argMax(content_version, {shard_reads.NEWEST}) AS content_version,
        toString(argMax(state, {shard_reads.NEWEST})) AS state
    FROM heads PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{{owned}}
    WHERE heads.state != 'withdrawn'
    GROUP BY ns_id, doc_key
    HAVING state = 'live'
)
SELECT 1 AS found, n.ns_id AS ns_id, t.chunk_rows AS chunk_rows,
    v.rankable_chunks AS rankable_chunks
FROM (SELECT arrayJoin({{ns:Array(UInt64)}}) AS ns_id) AS n
LEFT JOIN (
    SELECT ns_id, countIf(notEmpty(terms)) AS chunk_rows FROM chunk_terms
    WHERE org_id = {{org_id:UInt64}}
        AND (content_version, ns_id, doc_key) IN (SELECT content_version, ns_id, doc_key FROM h)
    GROUP BY ns_id
) AS t ON t.ns_id = n.ns_id
LEFT JOIN (
    SELECT ns_id, uniqExact(doc_key, content_version, chunk) AS rankable_chunks FROM vectors
    WHERE org_id = {{org_id:UInt64}} AND (ns_id, model) IN {{served:Array(Tuple(UInt64, String))}}
        AND (content_version, ns_id, doc_key) IN (SELECT content_version, ns_id, doc_key FROM h)
    GROUP BY ns_id
) AS v ON v.ns_id = n.ns_id
"""


async def postings(org: str, namespace: str | None, *, model: str) -> list[dict[str, Any]]:
    """`chunk_terms.postings` of one content namespace, or of every one of the org for None,
    the largest first, in the row main's Postgres-mode report answers: its live versions'
    chunk rows that hold a term (a keyed chunk with no term keeps a row for its keys alone)
    and its rankable chunks, those with a vector of record under `model`, the served model's
    label, which a shard holds cut to the content width under the namespace's serving model
    (`Entry.models[0]`, `prefix:<dims>:<model>`), so a namespace serving another model has
    none (a chunk with no text has no segment with postings, and none is written a vector);
    state `complete`, since a batch writes a version's postings with its chunks, and no
    check or reset, which a shard never runs. An access list's namespace is counted as any
    other, since a shard keeps its postings, where main's report counts none of its chunks.
    No row for a namespace that holds neither. A namespace left out (restoring, or one an
    erasure is dropping) refuses the report of it alone, and the org's report answers
    without it."""
    entries = await content_directory.org_entries(org, None if namespace is None else [namespace])
    served = [
        (e.ns_id, e.models[0])
        for e in entries
        if e.models and (parse_prefix_label(e.models[0]) or (0, ""))[1] == model
    ]
    names = [e.namespace for e in entries]
    needed = () if namespace is None else None
    answer = await read(org, names, f"{REPORT} {REPORT_SQL}", {"served": served}, needed=needed)
    found = {n: [0, 0] for n in answer.entries}
    by_id = {e.ns_id: n for n, e in answer.entries.items()}
    for r in answer.all_rows():
        counts = found[by_id[int(r["ns_id"])]]
        counts[0] += int(r["chunk_rows"])
        counts[1] += int(r["rankable_chunks"])
    rows = [
        {
            "namespace": name,
            "state": COMPLETE,
            "chunk_rows": chunk_rows,
            "rankable_chunks": rankable,
            "checked_at": None,
            "filled_by_last_check": 0,
            "orphans_found_by_last_check": 0,
            "reset_requested_at": None,
        }
        for name, (chunk_rows, rankable) in found.items()
        if chunk_rows or rankable
    ]
    return sorted(rows, key=lambda r: (-r["rankable_chunks"], r["namespace"]))


__all__ = [
    "RANKED",
    "REPORT",
    "REPORT_SQL",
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
