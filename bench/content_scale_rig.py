"""Offline measures of a content slice's vector leg and of exact hybrid search, for the
content scale ladder (`bench/content_scale.py`). Pure: no I/O; numpy.

The IVF path's records use the server's own training and assignment (`vector_lists.train`,
`vector_lists.assign`, the recompute's unit means for the fine centres and their weighted
means for the coarse ones) at the catalog's list size, minimum list rows and training
sample, so a slice's lists are the ones a writer and a training would give it. A query picks
its best coarse lists, as many as `content_probe_table` names, and ranks the fine lists
under them by its dot product with their centres as stored (int8 values times scale), as the
candidate statement does (`probe_orders`); after each list probed it records the rows
scanned so far, every row of each probed list whether the caller reads it or not, and its
recall: the share of the exact int8 top 10 over the rows it reads that the probed lists hold
(`ivf_records`). The records of a slice too large to hold here are made the same way from
its lists and truth as its shard gives them (`probe_records`, `content_scale_slices`). The
codes' records are the share of that top 10 within the best N rows by the server's sign-code
score (`code_records`).

The exact hybrid truth (`hybrid_truth`) scores every row a caller reads in a scope by both
legs exactly: the int8 dot product, and BM25 over every query term with the scope's term
statistics as the server keeps them, which count a namespace-wide document's chunks alone,
then fuses them as the search does for a page of `TOP`. The catalog supplies k and the
weights, with the lexical weight scaled by `LEXICAL_WEIGHT`. Ties break by key in each leg
and in the fusion. It streams the corpus in batches and keeps each case's best rows, so
the corpus never sits in memory whole.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from bench.content_scale_fit import CODE_TOPS
from server.core import bm25
from server.core.vectors.index import ivf
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app.search_legs import fused_rows, read_fusion
from server.knowledge.domain import content_postings, content_vectors, vector_lists
from server.knowledge.domain import content_search as search_domain
from server.settings import settings
from server.settings.catalog import parse_probe_table

TOP = 10
# The lexical weight `knowledge.search` serves when its caller names none: the ladder's
# searches and their exact truth fuse the legs as the op does.
LEXICAL_WEIGHT = KnowledgeSearchInput.model_fields["lexical_weight"].default
BLOCK = 16_384  # rows converted to float32 at a time


@dataclass(frozen=True)
class Lists:
    """A slice's trained lists: each fine list's id, stored centre and coarse list, each
    coarse list's stored centre, and each row's fine list."""

    ids: np.ndarray  # uint32, ascending
    centres: np.ndarray  # float32, the stored int8 centres times their scales
    parents: np.ndarray  # int64, each fine list's coarse list, an index into `coarse`
    coarse: np.ndarray  # float32, the stored coarse centres
    rows: np.ndarray  # uint32, each row's list id


def _stored(vectors: np.ndarray) -> np.ndarray:
    """Centres as a search scores them: their stored int8 values times their scales."""
    return np.asarray(
        [np.asarray(v, dtype=np.float32) * s for v, s in vector_lists.quantized(vectors)],
        dtype=np.float32,
    )


def record_settings() -> dict[str, int | str]:
    """The settings the IVF records read (`train_lists`, `ivf_records`): records made under
    other values are other records."""
    return {
        "content_list_rows": settings.content_list_rows,
        "content_list_min_rows": settings.content_list_min_rows,
        "content_training_sample_rows": settings.content_training_sample_rows,
        "content_probe_table": settings.content_probe_table,
    }


def train_lists(values: np.ndarray, *, seed: int = 1) -> Lists:
    """A training of the slice whose int8 vectors are `values`, as `vector_training` runs
    one: its list count and sample from the catalog, spherical k-means on the sample with
    its coarse level, every row assigned to its nearest centre, then each fine centre
    recomputed as its rows' unit mean and each coarse one as its fine centres' mean
    weighted by their rows, all stored as int8."""
    n = len(values)
    count = vector_lists.lists_for(
        n, list_rows=settings.content_list_rows, sample_rows=settings.content_training_sample_rows
    )
    take = min(n, settings.content_training_sample_rows, count * ivf.SAMPLE_PER_CLUSTER)
    rng = np.random.default_rng(seed)
    sample = values[np.sort(rng.choice(n, size=take, replace=False))].astype(np.float32)
    trained = vector_lists.train(sample, count, min_rows=settings.content_list_min_rows, seed=seed)
    stored = vector_lists.quantized(trained.fine)
    centres = vector_lists.centres_of(
        1, [(vector_lists.list_id(1, i), v, s) for i, (v, s) in enumerate(stored)]
    )
    assigned = np.asarray(vector_lists.assign(centres, values), dtype=np.uint32)
    sums = np.zeros((len(centres.lists), values.shape[1]), dtype=np.float64)
    counts = np.zeros(len(centres.lists), dtype=np.int64)
    for start in range(0, n, BLOCK):  # a page at a time, as the recompute adds them
        page = slice(start, start + BLOCK)
        vector_lists.add_rows(sums, counts, centres.lists, assigned[page], values[page])
    fine = vector_lists.unit_means(sums)
    coarse = vector_lists.coarse_centres(fine, counts, trained.parents, len(trained.coarse))
    return Lists(centres.lists, _stored(fine), trained.parents, _stored(coarse), assigned)


def top_k(
    values: np.ndarray,
    scales: np.ndarray,
    queries: np.ndarray,
    k: int = TOP,
    readable: np.ndarray | None = None,
) -> np.ndarray:
    """Each query's best `k` readable rows by the int8 dot product, best first, equal scores
    by row; -1 pads a query with fewer readable rows. Scored `BLOCK` rows at a time."""
    q = np.asarray(queries, dtype=np.float32)
    best_s = np.full((len(q), 0), -np.inf, dtype=np.float32)
    best_i = np.zeros((len(q), 0), dtype=np.int64)
    for start in range(0, len(values), BLOCK):
        block = values[start : start + BLOCK].astype(np.float32)
        scores = (q @ block.T) * scales[start : start + BLOCK][None, :]
        if readable is not None:
            scores[:, ~readable[start : start + BLOCK]] = -np.inf
        idx = np.broadcast_to(np.arange(start, start + len(block)), scores.shape)
        best_s = np.concatenate([best_s, scores], axis=1)
        best_i = np.concatenate([best_i, idx], axis=1)
        order = np.lexsort((best_i, -best_s), axis=1)[:, :k]
        best_s = np.take_along_axis(best_s, order, axis=1)
        best_i = np.take_along_axis(best_i, order, axis=1)
    best_i = np.where(np.isfinite(best_s), best_i, -1)
    if best_i.shape[1] < k:
        best_i = np.pad(best_i, ((0, 0), (0, k - best_i.shape[1])), constant_values=-1)
    return best_i


def _best(scores: np.ndarray) -> np.ndarray:
    """Indexes by score, best first, equal scores by index, as the statement ranks centres
    (`ORDER BY score DESC, list`)."""
    return np.lexsort((np.arange(len(scores)), -scores))


def ivf_records(
    values: np.ndarray,
    scales: np.ndarray,
    lists: Lists,
    queries: np.ndarray,
    readable: np.ndarray | None = None,
    *,
    coarse: int | None = None,
) -> np.ndarray:
    """Records shaped (queries, 2, lists): each query's recall of its exact top 10 over the
    rows it reads, and the rows scanned, after each list it probes in its order. A query
    probes only the fine lists under its best `coarse` coarse lists (`content_probe_table`'s
    by default); past them its records stay at their last value
    (`content_scale_fit.rows_for_recall` reads them)."""
    if coarse is None:
        coarse = parse_probe_table(settings.content_probe_table).coarse
    truth = top_k(values, scales, queries, TOP, readable)
    position = np.searchsorted(lists.ids, lists.rows)
    sizes = np.bincount(position, minlength=len(lists.ids)).astype(np.float64)
    orders = probe_orders(lists.centres, queries, lists.parents, lists.coarse, coarse)
    return probe_records(orders, sizes, [position[t[t >= 0]] for t in truth])


def probe_orders(
    centres: np.ndarray,
    queries: np.ndarray,
    parents: np.ndarray,
    coarse_centres: np.ndarray,
    coarse: int,
) -> list[np.ndarray]:
    """Each query's probe order: the positions of the fine lists under its best `coarse`
    coarse lists, best centre first, equal scores by position. `centres` and
    `coarse_centres` are float32, one row a list, and `parents` each fine list's coarse
    list, an index into `coarse_centres`."""
    out = []
    for q in np.asarray(queries, dtype=np.float32):
        under = np.flatnonzero(np.isin(parents, _best(coarse_centres @ q)[:coarse]))
        out.append(under[_best(centres[under] @ q)])
    return out


def probe_records(
    orders: Sequence[np.ndarray],
    sizes: np.ndarray,
    truth: Sequence[np.ndarray],
    reach: float | None = None,
) -> np.ndarray:
    """Records shaped (queries, 2, probes) from each query's probe order (`probe_orders`),
    each list's rows (`sizes`) and each query's truth as the positions of its rows' lists:
    after each list a query probes, its recall and the rows scanned; past its last probe its
    records stay at their last value. With `reach`, they stop at the first probe count whose
    mean recall over the queries reaches it (every list when none does)."""
    count = len(sizes)
    recalls, scanned = [], []
    for i, (order, found) in enumerate(zip(orders, truth, strict=True)):
        found = np.asarray(found, dtype=np.int64)
        if not len(found):
            raise ValueError(f"query {i} reads no row")
        rank = np.full(count, count, dtype=np.int64)  # a list never probed holds no hit
        rank[order] = np.arange(len(order))
        hits = np.bincount(rank[found], minlength=count + 1)[:count]
        rows = np.zeros(count, dtype=np.float64)
        rows[: len(order)] = sizes[order]
        recalls.append(np.cumsum(hits) / len(found))
        scanned.append(np.cumsum(rows))
    probes = count
    if reach is not None:
        reached = np.flatnonzero(np.mean(recalls, axis=0) >= reach - 1e-12)
        probes = int(reached[0]) + 1 if len(reached) else count
    out = np.zeros((len(recalls), 2, probes), dtype=np.float32)
    out[:, 0] = np.asarray(recalls)[:, :probes]
    out[:, 1] = np.asarray(scanned)[:, :probes]
    return out


def code_scores(values: np.ndarray, queries: np.ndarray) -> np.ndarray:
    """Each query's sign-code score of each row, shaped (queries, rows): its 4-bit levels'
    dot product with the row's sign bits, the sum `content_vectors.code_scores` counts a
    code word at a time, as one matrix product `BLOCK` rows at a time. Exact in float32:
    each sum is an integer of at most 7 times the width."""
    levels = np.asarray([content_vectors.query_levels(q).levels for q in queries], dtype=np.float32)
    out = np.empty((len(levels), len(values)), dtype=np.float32)
    for start in range(0, len(values), BLOCK):
        bits = (values[start : start + BLOCK] > 0).astype(np.float32)
        out[:, start : start + len(bits)] = levels @ bits.T
    return out


def code_records(
    values: np.ndarray,
    scales: np.ndarray,
    queries: np.ndarray,
    tops: Sequence[int] = CODE_TOPS,
    readable: np.ndarray | None = None,
) -> np.ndarray:
    """Records shaped (queries, len(tops)): the share of each query's exact top 10 among
    the best N readable rows by sign-code score, equal scores by row, for each N."""
    truth = top_k(values, scales, queries, TOP, readable)
    scores = code_scores(values, queries)
    if readable is not None:
        scores[:, ~readable] = -np.inf
    out = np.zeros((len(queries), len(tops)), dtype=np.float32)
    for i, row in enumerate(scores):
        found = truth[i][truth[i] >= 0]
        # A row's place in the code order: the rows scored above it, and the equal ones
        # before it.
        places = np.asarray(
            [np.count_nonzero(row > row[r]) + np.count_nonzero(row[:r] == row[r]) for r in found]
        )
        out[i] = [np.count_nonzero(places < n) / len(found) for n in tops]
    return out


# --- exact hybrid search ------------------------------------------------------------------


@dataclass(frozen=True)
class Chunk:
    """A chunk as the truth reads it: an id unique in the corpus; its namespace and access
    group, None for a namespace-wide document's, which every reader reads and the term
    statistics count alone; its vector and text; and the key the legs order equal scores
    by, (ns_id, doc_key, content version, chunk)."""

    id: int
    namespace: str
    group: int | None
    vector: np.ndarray  # float32 unit
    text: str
    key: search_domain.ChunkKey


@dataclass(frozen=True)
class Case:
    """One reader of one scope: the scope's name and the groups the reader reads (None:
    every group)."""

    name: str
    scope: str
    groups: frozenset[int] | None


def query_terms(text: str) -> list[str]:
    """The query's distinct terms as the lexical leg takes them."""
    return list(dict.fromkeys(bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN)))


def term_counts(text: str) -> tuple[Counter[str], int]:
    """A chunk's term counts and its length, as `content_postings.posting_rows` counts them."""
    found = content_postings.words(text)
    return Counter(w for w in found if content_postings.is_term(w)), len(found)


def weights(tf: np.ndarray, length: np.ndarray, avgdl: float, idf: float = 1.0) -> np.ndarray:
    """`bm25.term`'s weight of each term count at its row's chunk length, in numpy, its
    operations in the server's order (`bm25.bm25_term_sql`), so an equal score is equal
    here too."""
    norm = tf + bm25.K1 * (1.0 - bm25.B + bm25.B * length / avgdl)
    out: np.ndarray = idf * tf * (bm25.K1 + 1.0) / np.maximum(norm, 1.0)
    return out


@dataclass(frozen=True)
class Frequencies:
    """A scope's term statistics as the lexical leg reads them from the rollup: its counted
    chunks with a term, their summed length, and each query term's counted chunks."""

    chunks: int
    length: int
    df: Mapping[str, int]

    @property
    def avgdl(self) -> float:
        """The average length the leg scores with: 1 where no chunk counts
        (`content_search.lexical_sql`)."""
        return self.length / self.chunks if self.chunks else 1.0


def frequencies(
    batches: Iterable[Sequence[Chunk]],
    scopes: Mapping[str, frozenset[str]],
    terms: Iterable[str],
) -> dict[str, Frequencies]:
    """Each scope's term statistics over its namespaces' namespace-wide chunks, every
    reader's alike; `batches` may hold those alone."""
    wanted = set(terms)
    n = dict.fromkeys(scopes, 0)
    lengths = dict.fromkeys(scopes, 0)
    df: dict[str, Counter[str]] = {s: Counter() for s in scopes}
    for batch in batches:
        for c in batch:
            if c.group is not None:
                continue
            counts, length = term_counts(c.text)
            for scope, namespaces in scopes.items():
                if c.namespace in namespaces and counts:
                    n[scope] += 1
                    lengths[scope] += length
                    df[scope].update(t for t in counts if t in wanted)
    return {s: Frequencies(n[s], lengths[s], dict(df[s])) for s in scopes}


class _Top:
    """Each query's best `depth` rows by score, kept as a batch arrives: equal scores keep
    the rows of the least keys, as a leg orders equal scores by key. A row's key is its
    (ns_id, the first 8 bytes of its doc_key, chunk), and its id travels with it. An
    unscored row (-inf) is never kept."""

    def __init__(self, queries: int, depth: int) -> None:
        self.depth = depth
        self.scores = np.full((queries, 0), -np.inf, dtype=np.float64)
        self.cols = np.zeros((4, queries, 0), dtype=np.int64)  # id, ns_id, key8, chunk

    def add(self, scores: np.ndarray, cols: np.ndarray) -> None:
        """`scores` (queries, rows) of the rows whose id, ns_id, key8 and chunk are the
        columns of `cols` (4, rows)."""
        s = np.concatenate([self.scores, scores.astype(np.float64)], axis=1)
        c = np.concatenate([self.cols, np.broadcast_to(cols[:, None, :], (4, *scores.shape))], 2)
        if s.shape[1] > self.depth:
            # Each query's depth-th best score: the rows at or above it are the candidates.
            cut = -np.partition(-s, self.depth - 1, axis=1)[:, self.depth - 1]
            kept_s = np.full((len(s), self.depth), -np.inf, dtype=np.float64)
            kept_c = np.zeros((4, len(s), self.depth), dtype=np.int64)
            for q in range(len(s)):
                rows = np.flatnonzero(np.isfinite(s[q]) & (s[q] >= cut[q]))
                order = np.lexsort((c[3, q, rows], c[2, q, rows], c[1, q, rows], -s[q, rows]))
                rows = rows[order[: self.depth]]
                kept_s[q, : len(rows)] = s[q, rows]
                kept_c[:, q, : len(rows)] = c[:, q, rows]
            s, c = kept_s, kept_c
        self.scores, self.cols = s, c

    def ranked(self, q: int) -> list[tuple[int, search_domain.Ranked]]:
        """Query `q`'s rows as (id, the row ranked by its key and score). The key holds the
        doc_key's first 8 bytes, which order rows as the whole doc_key does, at content
        version 0, as a ladder document's chunks all are."""
        return [
            (int(i), _ranked((int(ns), _key8(int(k8)), 0, int(chunk)), float(s)))
            for i, ns, k8, chunk, s in zip(*self.cols[:, q], self.scores[q], strict=True)
            if np.isfinite(s)
        ]


def _key8(signed: int) -> bytes:
    """The first 8 bytes of a doc_key from their signed int64 form (`_columns`)."""
    return (signed + (1 << 63)).to_bytes(8, "big")


def _columns(batch: Sequence[Chunk]) -> np.ndarray:
    """(4, rows): each chunk's id, ns_id, its doc_key's first 8 bytes as a signed int64
    whose order is theirs, and its chunk."""
    out = np.zeros((4, len(batch)), dtype=np.int64)
    for r, c in enumerate(batch):
        ns_id, doc_key, _, chunk = c.key
        out[:, r] = (c.id, ns_id, int.from_bytes(doc_key[:8], "big") - (1 << 63), chunk)
    return out


def hybrid_truth(
    batches: Iterable[Sequence[Chunk]],
    queries: Sequence[tuple[np.ndarray, str]],
    cases: Sequence[Case],
    scopes: Mapping[str, frozenset[str]],
    stats: Mapping[str, Frequencies],
) -> dict[str, list[list[int]]]:
    """Each case's exact hybrid top 10 chunk ids for each query: on every row the case
    reads in its scope, the int8 dot product and BM25 over every query term with the
    scope's `stats`, each leg's best `content_search.fusion_depth(TOP)`, the rule applied
    inline, fused as the search fuses them, equal scores by key. `batches` streams the
    chunks; only each case's leg tops are kept, each row with its id and key."""
    depth = max(settings.knowledge_content_fusion_depth, fused_rows(TOP))
    fusion = read_fusion(LEXICAL_WEIGHT)
    qv = np.asarray([q for q, _ in queries], dtype=np.float32)
    terms = [query_terms(t) for _, t in queries]
    vocabulary = {t: j for j, t in enumerate(dict.fromkeys(t for ts in terms for t in ts))}
    vector = {c.name: _Top(len(queries), depth) for c in cases}
    lexical = {c.name: _Top(len(queries), depth) for c in cases}
    for batch in batches:
        cols = _columns(batch)
        values, scales = _int8([c.vector for c in batch])
        vscores = (values.astype(np.float32) @ qv.T) * scales[:, None]
        tf, lengths = _term_matrix(batch, vocabulary)
        lex = {
            scope: _lexical(tf, lengths, terms, vocabulary, stats[scope])
            for scope in {c.scope for c in cases}
        }
        for case in cases:
            rows = _rows(batch, scopes[case.scope], case.groups)
            if not len(rows):
                continue
            vector[case.name].add(vscores[rows].T, cols[:, rows])
            scores = lex[case.scope][:, rows]
            lexical[case.name].add(np.where(scores > 0, scores, -np.inf), cols[:, rows])
    out: dict[str, list[list[int]]] = {}
    for case in cases:
        tops = []
        for q in range(len(queries)):
            by_vector, by_text = vector[case.name].ranked(q), lexical[case.name].ranked(q)
            ids = {r.key: i for i, r in (*by_vector, *by_text)}
            fused = search_domain.fuse(
                [r for _, r in by_vector],
                [r for _, r in by_text],
                depth=depth,
                k=fusion.k,
                weights=fusion.weights,
            )
            tops.append([ids[f.key] for f in fused[:TOP]])
        out[case.name] = tops
    return out


def _lexical(
    tf: np.ndarray,
    lengths: np.ndarray,
    terms: Sequence[Sequence[str]],
    vocabulary: Mapping[str, int],
    stats: Frequencies,
) -> np.ndarray:
    """(queries, rows): each row's BM25 for each query, its terms' weights summed in the
    query's order."""
    out = np.zeros((len(terms), len(tf)), dtype=np.float64)
    for q, ts in enumerate(terms):
        for t in ts:
            idf = bm25.idf(stats.df.get(t, 0), stats.chunks)
            out[q] += weights(tf[:, vocabulary[t]], lengths, stats.avgdl, idf)
    return out


def _term_matrix(
    batch: Sequence[Chunk], vocabulary: Mapping[str, int]
) -> tuple[np.ndarray, np.ndarray]:
    """(rows, terms) of each chunk's count of each query term, and each chunk's length."""
    tf = np.zeros((len(batch), len(vocabulary)), dtype=np.float64)
    lengths = np.zeros(len(batch), dtype=np.float64)
    for r, c in enumerate(batch):
        counts, lengths[r] = term_counts(c.text)
        for t, n in counts.items():
            j = vocabulary.get(t)
            if j is not None:
                tf[r, j] = n
    return tf, lengths


def _rows(
    batch: Sequence[Chunk], namespaces: frozenset[str], groups: frozenset[int] | None
) -> np.ndarray:
    return np.asarray(
        [
            r
            for r, c in enumerate(batch)
            if c.namespace in namespaces
            and (groups is None or c.group is None or c.group in groups)
        ],
        dtype=np.int64,
    )


def _int8(vectors: Sequence[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    rows = [content_vectors.int8_of(v) for v in vectors]
    return np.asarray([r.values for r in rows]), np.asarray([r.scale for r in rows], np.float32)


def _ranked(key: search_domain.ChunkKey, score: float) -> search_domain.Ranked:
    return search_domain.Ranked(0, key, score, False, 0)


def recall_at(found: Sequence[int], truth: Sequence[int], k: int = TOP) -> float:
    """The share of the truth's top `k` that a page's first `k` hold."""
    want = set(truth[:k])
    return len(want & set(found[:k])) / len(want) if want else 1.0
