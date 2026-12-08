"""BM25 corpus statistics for knowledge.search.

The knowledge plane's lexical leg mirrors memory's: per-token inverse document
frequency from the term-frequency materialized views (`loom.chunk_term_freq`,
uniqExact over the chunk key, fed from each chunk's text and its context),
corpus size and average chunk length in words (context and text) from the
stored length of `loom.chunks` (`doc_len`), Okapi BM25 (`server.core.bm25`)
scored in SQL over the query tokens, fused with the vector leg by reciprocal
rank. Each namespace's corpus size and average length, and each of its terms'
document frequency, is cached in this process for `knowledge_bm25_corpus_ttl_s`
and summed over the namespaces a search reads; a search with more (namespace,
term) pairs than the cache keeps sums them in ClickHouse and stores none.
Tokenisation here must match the views: lower-cased `splitByNonAlpha` runs,
digits included, of at least `bm25.MIN_TERM_LEN` bytes.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Protocol

from server.core import bm25
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.observability import degradations
from server.settings import settings


class _StatsClient(Protocol):
    async def query_one(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> dict[str, Any] | None: ...

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> list[dict[str, Any]]: ...


MIN_TOKEN_LEN = bm25.MIN_TERM_LEN
# (org, namespace, embedding model) -> (read at, N, average length)
_CORPUS_CACHE: OrderedDict[tuple[str, str, str], tuple[float, int, float]] = OrderedDict()
# (org, namespace, term) -> (read at, document frequency)
_DF_CACHE: OrderedDict[tuple[str, str, str], tuple[float, int]] = OrderedDict()
# Entries each cache keeps; the oldest go past this many.
_CACHE_MAX = 50_000  # not a setting: an in-process cache's memory bound
# Characters of a term a frequency key holds, at most; a longer term is read on each search.
_CACHED_TERM_CHARS = 64  # not a setting: bounds the bytes one cache key holds


def _remember[V](
    cache: OrderedDict[tuple[str, str, str], V], key: tuple[str, str, str], value: V
) -> None:
    """Store `value` as the cache's newest entry and drop the oldest past the bound."""
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _CACHE_MAX:
        cache.popitem(last=False)


def tokenize(text: str) -> list[str]:
    """Query-side tokens as `loom.chunk_term_freq` writes them: the shared
    BM25 tokenizer at this plane's minimum length."""
    return bm25.query_tokens(text, min_len=MIN_TOKEN_LEN)


async def corpus_stats(
    ch: _StatsClient, *, org: str, namespaces: list[str], embedding_model: str
) -> tuple[int, float]:
    """(N, avgdl) over the live chunks of `namespaces`, each namespace's pair
    cached for `knowledge_bm25_corpus_ttl_s` and the ones missing read in one statement.
    avgdl is the mean of the stored `doc_len`, the words of the split the lexical leg
    counts tf and dl in. A namespace with no chunk is not cached, so the search after
    its first upload reads it again."""
    now = time.time()
    stats: dict[str, tuple[int, float]] = {}
    missing: list[str] = []
    for ns in namespaces:
        cached = _CORPUS_CACHE.get((org, ns, embedding_model))
        if cached and now - cached[0] < settings.knowledge_bm25_corpus_ttl_s:
            stats[ns] = (cached[1], cached[2])
        else:
            missing.append(ns)
    if missing:
        rows = await ch.query_all(
            """
            SELECT namespace, count() AS n, toFloat32(avg(doc_len)) AS avgdl
            FROM loom.chunks
            WHERE org = {org:String} AND namespace IN {nss:Array(String)}
              AND embedding_model = {model:String}
              AND """
            + live_chunk_sql(namespaces="nss", model="model")
            + """ AND content != ''
            GROUP BY namespace
            """,
            params={"org": org, "nss": missing, "model": embedding_model},
        )
        for r in rows:
            ns = str(r["namespace"])
            stats[ns] = (int(r["n"] or 0), float(r["avgdl"] or 0.0))
            _remember(_CORPUS_CACHE, (org, ns, embedding_model), (now, *stats[ns]))
    n = sum(count for count, _ in stats.values())
    words = sum(count * avgdl for count, avgdl in stats.values())
    return n, (words / n if n else 0.0)


async def idfs_for(
    ch: _StatsClient, *, org: str, namespaces: list[str], tokens: list[str], n_docs: int
) -> list[float]:
    """Per-token IDF aligned with `tokens`, its document frequency summed over
    `namespaces`; a token absent from the view has df 0 and gets the maximum
    IDF (rare term, if it matches at all). Each (namespace, term) frequency is cached
    for `knowledge_bm25_corpus_ttl_s`, 0 included, and the ones missing are read in one
    statement. A term over `_CACHED_TERM_CHARS` is read on each search. A search with
    more (namespace, term) pairs than the cache keeps would evict its own entries: its
    frequencies are summed in ClickHouse, one row a term, and none is stored."""
    terms = list(dict.fromkeys(tokens))
    if len(namespaces) * len(terms) > _CACHE_MAX:
        rows = await ch.query_all(
            """
            SELECT term, sum(df) AS df
            FROM (
                SELECT term, namespace, uniqExactMerge(df_state) AS df
                FROM loom.chunk_term_freq
                WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                  AND term IN {terms:Array(String)}
                GROUP BY term, namespace
            )
            GROUP BY term
            """,
            params={"org": org, "nss": namespaces, "terms": terms},
        )
        summed = {str(r["term"]): int(r["df"] or 0) for r in rows}
        return [bm25.idf(summed.get(t, 0), n_docs) for t in tokens]
    now = time.time()
    dfs: dict[tuple[str, str], int] = {}
    for ns in namespaces:
        for term in terms:
            cached = _DF_CACHE.get((org, ns, term))
            if cached and now - cached[0] < settings.knowledge_bm25_corpus_ttl_s:
                dfs[ns, term] = cached[1]
    missing_nss = [ns for ns in namespaces if any((ns, t) not in dfs for t in terms)]
    missing_terms = [t for t in terms if any((ns, t) not in dfs for ns in namespaces)]
    if missing_nss:
        rows = await ch.query_all(
            """
            SELECT namespace, term, uniqExactMerge(df_state) AS df
            FROM loom.chunk_term_freq
            WHERE org = {org:String} AND namespace IN {nss:Array(String)}
              AND term IN {terms:Array(String)}
            GROUP BY namespace, term
            """,
            params={"org": org, "nss": missing_nss, "terms": missing_terms},
        )
        read = {(str(r["namespace"]), str(r["term"])): int(r["df"] or 0) for r in rows}
        for ns in missing_nss:
            for term in missing_terms:
                dfs[ns, term] = read.get((ns, term), 0)
                if len(term) <= _CACHED_TERM_CHARS:
                    _remember(_DF_CACHE, (org, ns, term), (now, dfs[ns, term]))
    return [bm25.idf(sum(dfs[ns, t] for ns in namespaces), n_docs) for t in tokens]


async def lexical_stats(
    ch: _StatsClient,
    *,
    org: str,
    namespaces: list[str],
    embedding_model: str,
    tokens: list[str],
) -> tuple[float, list[float]]:
    """(avgdl, idfs aligned with `tokens`) for the lexical leg over
    `namespaces`; (0.0, []) on a cold corpus or a failed read, which leaves the
    vector leg (and, in hybrid mode, the exact-key leg)."""
    try:
        n_docs, avgdl = await corpus_stats(
            ch, org=org, namespaces=namespaces, embedding_model=embedding_model
        )
        if n_docs <= 0:
            return avgdl, []
        return avgdl, await idfs_for(
            ch, org=org, namespaces=namespaces, tokens=tokens, n_docs=n_docs
        )
    except Exception as e:  # noqa: BLE001 — stats are an optimisation of ranking
        degradations.partial("knowledge", "lexical_leg_dropped", e)
        bm25.record_stats_failure("knowledge", e)
        return 0.0, []


def reset_cache() -> None:
    _CORPUS_CACHE.clear()
    _DF_CACHE.clear()


__all__: list[str] = [
    "MIN_TOKEN_LEN",
    "tokenize",
    "corpus_stats",
    "idfs_for",
    "lexical_stats",
    "reset_cache",
]
