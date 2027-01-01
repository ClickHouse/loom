"""BM25 statistics and the lexical leg's plan on content shards
(docs/architecture/content-shards.md#the-lexical-leg).

A search scope's term statistics come from the cell's rollup
(docs/architecture/content-shards.md#term-statistics) in one statement before the shard
statements: the corpus rows of the scope's slices and the rows of the query's terms. A
process keeps each scope's statistics, each term's merged over each namespace's slices,
with the stamp it read, the write times of the slices' corpus rows, and serves them for
`knowledge_bm25_corpus_ttl_s` after that read, whatever the rollup wrote since: an entry is
at most that much older than the rollup. A read that finds the same stamp adds its terms to
the entry while the entry stays within the cache's bound, and otherwise, or when it finds
another stamp, replaces it; an entry past the bound alone is not kept. The cache only spares
reads: a miss reads the rollup, and the misses of one scope and terms share that read while
it is younger than the bound each names; it runs to its end and fills the entry even when
every search waiting for it stopped, and counts on no search's scan slots. ClickHouse-only
and Loom Lite never call this module: only content shards feed the rollup."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.core import background, bm25
from server.core.content_directory import Entry
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain.content_postings import (
    CORPUS_TERM,
    LexicalPlan,
    QueryPair,
    ScopeStats,
    TermStats,
)
from server.knowledge.store import content_term_stats as rollup
from server.settings import settings

# A namespace's rows on one shard: (ns_id, shard).
Slice = tuple[int, int]


@dataclass(frozen=True)
class _Scope:
    # When (monotonic) the read that found `stamp` was sent.
    checked: float
    # (ns_id, shard, write time in ms) of each slice's corpus row, 0 for a slice the rollup
    # holds no corpus row of.
    stamp: frozenset[tuple[int, int, int]]
    chunks: int
    length: int
    # Each term read, by namespace, merged over the namespace's slices; empty for a term no
    # slice holds.
    terms: Mapping[int, Mapping[int, TermStats]]
    # Each slice's counted chunks, of those the rollup holds a corpus row of.
    counted: Mapping[Slice, int]


def _weight(entry: _Scope) -> int:
    """In units of about 150 bytes: a merged level takes one, a slice two, for its place in
    the key and in the stamp."""
    terms = sum(1 + len(s.crossings) for held in entry.terms.values() for s in held.values())
    return 1 + 2 * len(entry.stamp) + terms


# The units (`_weight`) one process keeps, so about 40 MB.
# not a setting: a guard on process memory; a scope dropped from it is only read again
_UNITS_KEPT = 250_000
# (org_id, the scope's slices in order) -> its statistics. The setting is live, so a reader
# checks the age too, as the cell's caches do.
_SCOPES: TtlCache[tuple[int, tuple[Slice, ...]], _Scope] = TtlCache(
    lambda: settings.knowledge_bm25_corpus_ttl_s,
    name="knowledge.content_scope_stats",
    maxsize=10_000,
    weigh=_weight,
    maxweight=_UNITS_KEPT,
)
# The rollup reads running, by (the cache's generation, org_id, the scope's slices, the
# terms read). A read started before a clear fills nothing, so later misses start another.
_READS: SingleFlight[tuple[int, int, tuple[Slice, ...], frozenset[int]], _Scope] = SingleFlight()


def query_terms(text: str) -> list[int]:
    """The ids of the query's terms, in query order, as the cell's leg tokenizes a query."""
    return [postings.term_id(t) for t in bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN)]


def query_pairs(text: str) -> list[QueryPair]:
    """The query's kept-term pairs, each once, in query order: its words split and paired as
    a writer pairs a chunk's (`content_postings.posting_rows`), so each id is the one
    `pair_postings` holds."""
    found = dict.fromkeys(postings.kept_pairs(postings.words(bm25.query_text(text))))
    return [
        QueryPair(
            postings.term_id(postings.pair_text(a, b)), postings.term_id(a), postings.term_id(b)
        )
        for a, b in found
    ]


def slices(entries: Iterable[Entry]) -> list[Slice]:
    """The slices of the namespaces of `entries`: each on every shard that holds its writer
    buckets."""
    return sorted({(e.ns_id, shard) for e in entries for shard in e.shard_ids()})


def _read(
    rows: Sequence[Mapping[str, Any]], scope: Sequence[Slice], terms: Sequence[int], checked: float
) -> _Scope:
    """A scope's statistics from its rollup rows."""
    written: dict[Slice, int] = {}
    counted: dict[Slice, int] = {}
    chunks = length = 0
    by_term: dict[int, dict[int, list[TermStats]]] = {t: {} for t in terms}
    for r in rows:
        term = int(r["term"])
        if term == CORPUS_TERM:
            at = int(r["ns_id"]), int(r["shard"])
            written[at] = int(r["refreshed_ms"])
            counted[at] = max(int(r["chunks"]), 0)
            chunks += counted[at]
            length += max(int(r["postings"]), 0)
        elif term in by_term:
            stats = postings.term_stats(r["chunks"], r["crossings"])
            by_term[term].setdefault(int(r["ns_id"]), []).append(stats)
    stamp = frozenset((ns, shard, written.get((ns, shard), 0)) for ns, shard in scope)
    merged = {
        t: {ns: postings.merged(found) for ns, found in held.items()} for t, held in by_term.items()
    }
    return _Scope(checked, stamp, chunks, length, merged, counted)


async def scope_stats(
    org_id: int, scope: Sequence[Slice], terms: Sequence[int], *, max_age_s: float
) -> ScopeStats:
    """The statistics of the slices `scope` of org `org_id` for `terms`: the process's entry
    while it is younger than `knowledge_bm25_corpus_ttl_s` and holds every term, and
    otherwise one read of the rollup, shared with the other misses of the same scope and
    terms while it runs and started less than `max_age_s` ago."""
    key = (org_id, tuple(sorted(set(scope))))
    terms = list(dict.fromkeys(t for t in terms if t != CORPUS_TERM))
    kept = _SCOPES.get(key)
    fresh = (
        kept is not None and time.monotonic() - kept.checked < settings.knowledge_bm25_corpus_ttl_s
    )
    if kept is None or not fresh or any(t not in kept.terms for t in terms):
        reading = (_SCOPES.generation, *key, frozenset(terms))
        fill = functools.partial(_fill, key, terms)
        kept = await _READS.run(
            reading, fill, context=background.shared_load_context(), max_age_s=max_age_s
        )
    found = {t: held for t in terms if (held := kept.terms.get(t))}
    namespaces = tuple(sorted({ns for ns, _ in key[1]}))
    slices = {s: kept.counted.get(s, 0) for s in key[1]}
    return ScopeStats(kept.chunks, kept.length, found, namespaces, slices)


async def _fill(key: tuple[int, tuple[Slice, ...]], terms: Sequence[int]) -> _Scope:
    """One read of the rollup for the scope `key` and `terms`, kept as its entry. The merge
    runs off the event loop: a whole org's slices take it tens of milliseconds a term."""
    started, generation = time.monotonic(), _SCOPES.generation
    rows = await rollup.scope_rows(key[0], key[1], [CORPUS_TERM, *terms])
    read = await asyncio.to_thread(_read, rows, key[1], terms, started)
    kept = _SCOPES.get(key)
    if kept is not None and kept.stamp == read.stamp:
        both = dataclasses.replace(read, terms={**kept.terms, **read.terms})
        # A whole org's entry weighs its namespaces times its terms: it stops growing at the
        # cache's bound.
        if _weight(both) <= _UNITS_KEPT:
            read = both
    if _weight(read) <= _UNITS_KEPT:
        _SCOPES.put(key, read, started=started, generation=generation)
    return read


def lexical_plan(
    scope: ScopeStats,
    terms: Sequence[int],
    shares: Mapping[int, float],
    pairs: Sequence[QueryPair] = (),
    *,
    withholding: Collection[int] = (),
    only: Collection[int] | None = None,
) -> LexicalPlan:
    """The leg's plan for a reader of `shares[ns]` of each namespace `ns` (missing: not
    estimated), reading the query's `pairs` too as `knowledge_content_lexical_pair_reads`
    allows, within each shard's statement's syntax budget, the namespaces of `withholding`
    subtracting a withheld source there, and reading only the terms of `only` when given."""
    return postings.plan(
        scope,
        terms,
        shares,
        budget=settings.knowledge_content_lexical_postings_per_term,
        margin=settings.knowledge_content_lexical_read_margin,
        cap=settings.knowledge_content_lexical_df_share_cap,
        widen_below=settings.knowledge_content_lexical_widen_below_share,
        widen_max=settings.knowledge_content_lexical_widen_max,
        query_pairs=pairs,
        max_pair_reads=settings.knowledge_content_lexical_pair_reads,
        cut_ranges=settings.knowledge_content_lexical_cut_ranges,
        withholding=withholding,
        only=only,
    )


def reset_cache() -> None:
    _SCOPES.clear()


__all__ = [
    "Slice",
    "lexical_plan",
    "query_pairs",
    "query_terms",
    "reset_cache",
    "scope_stats",
    "slices",
]
