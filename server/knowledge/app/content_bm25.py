"""BM25 statistics and the lexical leg's read on content shards
(docs/architecture/content-shards.md#postings-and-term-counts).

As in the cell's knowledge search (`server/knowledge/app/bm25.py`), each namespace's corpus
size and summed length and each of its terms' counts are cached in this process for
`knowledge_bm25_corpus_ttl_s`, keyed by the shard and the org and namespace ids, and summed
over the namespaces a search reads and the shards that hold them
(`content_postings.summed`). A miss reads `term_df` on the shard: one statement a shard for
every namespace of the search it holds. Each namespace counts only its namespace-wide
documents' visible chunks, so no sum depends on a document its reader cannot see. A term's
posting counts by bucket, cached with the rest, size the leg's read of it
(`content_postings.term_range`); a stale count changes only how many postings it reads.

ClickHouse-only and Loom Lite never call this module: it reads content shards only."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from server.core import bm25, ch
from server.core.ttl_cache import TtlCache
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain.content_postings import NamespaceStats, Summed, TermRange, TermStats
from server.knowledge.store import content_postings as store
from server.settings import settings

# Each entry holds the wall-clock time it was read: the setting is live, so a reader checks
# the age too, as the cell's caches do.
# (shard, org_id, ns_id) -> (read at, counted chunks, their summed length): a namespace
# split over shards has a corpus row on each
_CORPUS: TtlCache[tuple[int, int, int], tuple[float, int, int]] = TtlCache(
    lambda: settings.knowledge_bm25_corpus_ttl_s, name="knowledge.content_corpus", maxsize=50_000
)
# (shard, org_id, ns_id, term) -> (read at, its counts); None for a term the shard's part of
# the namespace does not hold
_TERMS: TtlCache[tuple[int, int, int, int], tuple[float, TermStats | None]] = TtlCache(
    lambda: settings.knowledge_bm25_corpus_ttl_s, name="knowledge.content_terms", maxsize=50_000
)


def query_terms(text: str) -> list[int]:
    """The ids of the query's terms, in query order, as the cell's leg tokenizes a query."""
    return [postings.term_id(t) for t in bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN)]


async def namespace_stats(
    c: ch.ContentShardClient,
    *,
    shard: int,
    org_id: int,
    ns_ids: Sequence[int],
    terms: Sequence[int],
) -> dict[int, NamespaceStats]:
    """The statistics of `ns_ids`, namespaces of org `org_id`, on shard `shard` (its client
    `c`) for `terms`: the entries read less than `knowledge_bm25_corpus_ttl_s` ago, and one
    read of the namespaces and terms that have none. A namespace whose `term_df` holds
    nothing asked is not cached, so the search after its first write reads it again."""
    terms = list(dict.fromkeys(terms))
    now = time.time()
    ttl = settings.knowledge_bm25_corpus_ttl_s
    corpus: dict[int, tuple[int, int]] = {}
    held: dict[tuple[int, int], TermStats | None] = {}
    for ns in ns_ids:
        kept = _CORPUS.get((shard, org_id, ns))
        if kept is not None and now - kept[0] < ttl:
            corpus[ns] = kept[1:]
        for t in terms:
            entry = _TERMS.get((shard, org_id, ns, t))
            if entry is not None and now - entry[0] < ttl:
                held[ns, t] = entry[1]
    missing = [ns for ns in ns_ids if ns not in corpus or any((ns, t) not in held for t in terms)]
    if missing:
        wanted = [t for t in terms if any((ns, t) not in held for ns in missing)]
        rows = await store.term_rows(c, org_id, missing, [postings.CORPUS_TERM, *wanted])
        read = postings.namespace_stats(rows)
        for ns in missing:
            stats = read.get(ns)
            if stats is None:
                corpus[ns] = (0, 0)
                held.update({(ns, t): None for t in wanted})
                continue
            corpus[ns] = (stats.chunks, stats.length)
            _CORPUS.put((shard, org_id, ns), (now, *corpus[ns]))
            for t in wanted:
                held[ns, t] = stats.terms.get(t)
                _TERMS.put((shard, org_id, ns, t), (now, held[ns, t]))
    out: dict[int, NamespaceStats] = {}
    for ns in ns_ids:
        found_terms: dict[int, TermStats] = {}
        for t in terms:
            counts = held[ns, t]
            if counts is not None:
                found_terms[t] = counts
        out[ns] = NamespaceStats(*corpus[ns], found_terms)
    return out


def leg_ranges(
    stats: Mapping[int, NamespaceStats], terms: Sequence[int], shares: Mapping[int, float | None]
) -> list[TermRange]:
    """The leg's key ranges for `stats`' namespaces on one shard, each widened by its
    readable share in `shares` (missing: not estimated, which widens to the most)."""
    return postings.ranges(
        stats,
        terms,
        shares,
        per_term=settings.knowledge_content_lexical_postings_per_term,
        widen_below=settings.knowledge_content_lexical_widen_below_share,
        widen_max=settings.knowledge_content_lexical_widen_max,
    )


def leg_statement(
    org_id: int,
    ranges: Sequence[TermRange],
    summed: Summed,
    readable: tuple[str, Mapping[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """The leg's statement for one shard: its ranges scored with the statistics summed over
    every namespace the search reads, the shard's best
    `knowledge_content_lexical_candidates` kept."""
    return store.leg_sql(
        org_id,
        ranges,
        summed.idfs,
        summed.avgdl,
        readable,
        settings.knowledge_content_lexical_candidates,
    )


def reset_cache() -> None:
    _CORPUS.clear()
    _TERMS.clear()


__all__ = ["leg_ranges", "leg_statement", "namespace_stats", "query_terms", "reset_cache"]
