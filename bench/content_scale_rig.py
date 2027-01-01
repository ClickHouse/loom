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

A transition's figures (`transitions`) are list coverage of the exact top 10 on real rows: a
slice trained on some rows, its probes calibrated for the recall target there, then holding
others, each row added since on its nearest list as the writer lists it, at those probes
and at the probes the recall check raises them to. Which rows each transition trains on and
holds is `transitions`'. The vector-growth section's other two figures are measured the
same way: a slice whose rows are dealt over shards, each shard's trained on its own, against
the slice trained lone (`across_shards`), and a slice after 30 days of inserts against fresh
centres (`drift`).
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

import numpy as np

from bench import content_scale_fit as fits
from bench.content_scale_gates import RECALL, TRANSITIONS
from server.core import bm25, content_directory
from server.core.vectors.index import ivf
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app.search_legs import fused_rows, read_fusion
from server.knowledge.domain import content_postings, content_vectors, vector_lists
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain.content_seal import doc_address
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
    tops: Sequence[int] = fits.CODE_TOPS,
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


# --- transitions --------------------------------------------------------------------------
(
    NEW_TOPIC,
    TENFOLD,
    NEW_TERMS,
    HALF_DELETED,
    MODEL_UPGRADE,
    LANGUAGES,
    FIRST_HOUR,
) = TRANSITIONS
# The topics a corpus's documents are clustered into, and the share of its rows the topic
# held out of a training holds, the nearest of any.
TOPICS = 40
HELD_TOPIC_SHARE = 0.03
# A growing slice trains at a sixteenth of the rows and grows tenfold before it retrains.
SEED_SHARE = 16
GROWTH = 10


@dataclass(frozen=True)
class Slice:
    """A slice's rows as vectors of record: int8 values, a row each, and their scales."""

    values: np.ndarray
    scales: np.ndarray

    def rows(self, at: np.ndarray) -> Slice:
        return Slice(self.values[at], self.scales[at])


@dataclass(frozen=True)
class Transition:
    """A slice's list coverage of the exact top 10 through a transition, on the rows it
    holds now, each row added since its last training on its nearest list: `before`, at the
    probes calibrated for the recall target right after that training (`p_calibrated`), and
    `after`, at the probes the recall check raises those to (`raised`); and the rows
    `p_calibrated` probes scan now over those they scanned after the training."""

    before: float
    after: float
    p_calibrated: int
    rows_scanned_over_trained: float


def calibrated(records: np.ndarray) -> int:
    """The fewest lists probed whose mean coverage over the queries of `records`
    (`ivf_records`) reaches the recall target; every list when none does."""
    reached = np.flatnonzero(records[:, 0].mean(axis=0) >= RECALL - 1e-12)
    return int(reached[0]) + 1 if len(reached) else int(records.shape[2])


def _at(records: np.ndarray, probes: int) -> tuple[float, float]:
    """The mean coverage and rows scanned once `probes` lists are probed."""
    return float(records[:, 0, probes - 1].mean()), float(records[:, 1, probes - 1].mean())


def raised(probes: int, lists: int) -> int:
    """The probes the recall check raises a slice that probed `probes` of its `lists` to
    once its recall is below the floor (`vector_lists.raised_probes`); `probes` when they
    are every list."""
    window = vector_lists.RecallWindow(
        org_id=0,
        ns_id=0,
        org="",
        namespace="",
        model="",
        samples=1,
        wanted=1,
        hits=0,
        probes=probes,
        lists=lists,
    )
    found = vector_lists.raised_probes(
        window,
        floor=settings.content_recall_floor,
        min_samples=1,
        growth=settings.content_recall_probe_growth,
    )
    return probes if found is None else found


def fresh(slice_: Slice, queries: np.ndarray, *, seed: int) -> float:
    """The slice's list coverage of the exact top 10 on centres trained on all its rows, at
    the probes calibrated there."""
    records = ivf_records(
        slice_.values, slice_.scales, train_lists(slice_.values, seed=seed), queries
    )
    return _at(records, calibrated(records))[0]


def listed(lists: Lists, values: np.ndarray) -> np.ndarray:
    """Each row of int8 `values` on its nearest of `lists`' stored centres, as the writer
    lists a row added after a training (`vector_lists.assign`)."""
    stored = vector_lists.quantized(lists.centres)
    centres = vector_lists.centres_of(
        1, [(int(i), v, s) for i, (v, s) in zip(lists.ids, stored, strict=True)]
    )
    return np.asarray(vector_lists.assign(centres, values), dtype=np.uint32)


def transition(
    trained: Slice, now: Slice, kept: np.ndarray, queries: np.ndarray, *, seed: int
) -> Transition:
    """A slice trained on `trained`'s rows (`train_lists`), its probes calibrated there with
    `queries`, that now holds `now`'s rows: each keeps the list of the row of `trained`
    that `kept` names, or, at -1, a row added since, joins its nearest list."""
    lists = train_lists(trained.values, seed=seed)
    then = ivf_records(trained.values, trained.scales, lists, queries)
    probes = calibrated(then)
    added = kept < 0
    rows = np.empty(len(kept), dtype=np.uint32)
    rows[~added] = lists.rows[kept[~added]]
    if added.any():
        rows[added] = listed(lists, now.values[added])
    stale = ivf_records(now.values, now.scales, replace(lists, rows=rows), queries)
    before, scanned = _at(stale, probes)
    after, _ = _at(stale, raised(probes, len(lists.ids)))
    return Transition(before, after, probes, scanned / _at(then, probes)[1])


def _kept(trained: np.ndarray, now: np.ndarray) -> np.ndarray:
    """Each of `now`'s rows' place among `trained`'s, both ascending row numbers, or -1 for
    one `trained` does not hold."""
    at = np.minimum(np.searchsorted(trained, now), len(trained) - 1)
    return np.where(trained[at] == now, at, -1)


def topics(slice_: Slice, documents: np.ndarray, *, seed: int) -> np.ndarray:
    """Each row's topic: its document's nearest of `TOPICS` centres, trained as a slice's
    lists are (`vector_lists.train`) on the documents' mean vectors, so a topic's documents
    are about one subject, as a directory's are."""
    found, inverse = np.unique(documents, return_inverse=True)
    sums = np.zeros((len(found), slice_.values.shape[1]), dtype=np.float64)
    for start in range(0, len(inverse), BLOCK):
        page = slice(start, start + BLOCK)
        rows = slice_.values[page].astype(np.float64) * slice_.scales[page, None]
        np.add.at(sums, inverse[page], rows)
    means = ivf.unit_rows(sums)
    centres = vector_lists.train(means, TOPICS, min_rows=1, seed=seed).fine
    nearest = ivf.assign(means, centres, np.arange(len(centres), dtype=np.uint32))
    return np.asarray(nearest, dtype=np.int64)[inverse]


def _worst(found: Sequence[Transition]) -> Transition:
    """The way with the lowest `after`. `after` is read at the raised probes, so it is never
    below `before`, and the gate's verdict on a way comes down to it."""
    return min(found, key=lambda t: (t.after, t.before))


def transitions(
    real: Slice,
    queries: np.ndarray,
    *,
    seed: int,
    documents: np.ndarray | None = None,
    languages: np.ndarray | None = None,
    wide: tuple[Slice, np.ndarray] | None = None,
    renamed: tuple[np.ndarray, Slice] | None = None,
) -> dict[str, Transition]:
    """Each transition of `TRANSITIONS` whose input is given (`transition`), on `real`'s
    rows in write order, the order they are held in, read with `queries`; of several ways
    one goes, the worst. `documents` is each row's document, `languages` a label a row,
    `wide` the rows and the queries in the upgraded model's space, and `renamed` row numbers
    with their renamed chunks' vectors."""
    n = len(real.values)
    every = np.arange(n)
    rng = np.random.default_rng(seed)
    shuffled = rng.permutation(n)

    def case(
        trained: np.ndarray, now: np.ndarray, space: Slice = real, asked: np.ndarray = queries
    ) -> Transition:
        return transition(
            space.rows(trained), space.rows(now), _kept(trained, now), asked, seed=seed
        )

    start = max(1, n // SEED_SHARE)
    out = {
        # A sixteenth grown tenfold, in write order and in random order.
        TENFOLD: _worst(
            [
                case(every[:start], every[: GROWTH * start]),
                case(np.sort(shuffled[:start]), np.sort(shuffled[: GROWTH * start])),
            ]
        ),
        # Trained at the exhaustive threshold, a sixteenth when that is smaller, then grown.
        FIRST_HOUR: case(every[: min(settings.content_exhaustive_rows, start)], every),
    }
    if documents is not None:
        # One topic absent at training; and half deleted: the older, a random or half the
        # topics.
        topic = topics(real, documents, seed=seed)
        named, count = np.unique(topic, return_counts=True)
        held = named[np.argmin(np.abs(count / n - HELD_TOPIC_SHARE))]
        out[NEW_TOPIC] = case(np.flatnonzero(topic != held), every)
        half = rng.permutation(named)[: len(named) // 2]
        halves = (
            every[n // 2 :],
            np.sort(shuffled[: n // 2]),
            np.flatnonzero(np.isin(topic, half)),
        )
        out[HALF_DELETED] = _worst([case(every, kept) for kept in halves])
    if languages is not None:
        # Every row but the most common label's absent at training.
        labels, count = np.unique(languages, return_counts=True)
        out[LANGUAGES] = case(np.flatnonzero(languages == labels[count.argmax()]), every)
    if wide is not None:
        # The new space trained at a quarter of its rows in backfill order, the write order.
        space, asked = wide
        out[MODEL_UPGRADE] = case(every[: max(1, n // 4)], every, space, asked)
    if renamed is not None:
        # Trained on every row, then the renamed rows' new vectors listed against it.
        rows, embedded = renamed
        values, scales = real.values.copy(), real.scales.copy()
        values[rows], scales[rows] = embedded.values, embedded.scales
        kept = every.copy()
        kept[rows] = -1
        out[NEW_TERMS] = transition(real, Slice(values, scales), kept, queries, seed=seed)
    return {name: out[name] for name in TRANSITIONS if name in out}


# --- a namespace over shards, and drift ---------------------------------------------------
# The shards a spread namespace's rows are dealt over: rung H2's first namespace would fill
# about 2.6 full shards (`content_scale_hosted`).
SPREAD_SHARDS = 3
DRIFT_DAYS = 30


@dataclass(frozen=True)
class AcrossShards:
    """A slice's list coverage of the exact top 10 with its rows dealt over shards
    (`recall`), a lone slice's (`lone`), and the 95% interval of their difference."""

    recall: float
    lone: float
    interval: tuple[float, float]


@dataclass(frozen=True)
class Drift:
    """A slice's list coverage of the exact top 10 once inserts joined its lists
    (`after_30_days`), against the same rows' on centres trained on them all (`fresh`)."""

    fresh: float
    after_30_days: float


def placed(documents: np.ndarray, shards: int) -> np.ndarray:
    """Each row's shard when its namespace spans `shards` shards, from its document's key
    (`content_seal.doc_address` of the document's name). Each shard holds an equal range of
    the writer buckets, so a document's shard is its bucket at a count of `shards`."""
    names, inverse = np.unique(documents, return_inverse=True)
    found = [content_directory.doc_bucket(doc_address(str(d)), shards) for d in names]
    return np.asarray(found, dtype=np.int64)[inverse]


def across_shards(
    slice_: Slice, shards: np.ndarray, queries: np.ndarray, *, seed: int
) -> AcrossShards:
    """The slice's rows dealt over shards by `shards`, a shard a row, each shard's rows
    trained as a slice of their own and each query's top 10 merged over them, against the
    slice trained lone. The lone slice probes the lists calibrated for the recall target on
    it; a shard's slice probes those as the probe table scales a slice's probes for its
    lists and the scope's slices (`vector_lists.probes`), as a search probes a spread
    namespace. A row of the exact top 10 that its shard's probed lists hold is in that
    shard's top 10, so the merged top 10 holds it. The interval comes from a bootstrap
    over the queries."""
    lists = train_lists(slice_.values, seed=seed)
    records = ivf_records(slice_.values, slice_.scales, lists, queries)
    probes = calibrated(records)
    table = parse_probe_table(settings.content_probe_table)
    named = np.unique(shards)

    def scaled(count: int, slices: int) -> int:
        return vector_lists.probes(table, lists=count, slice_count=slices, share=1.0)

    truth = top_k(slice_.values, slice_.scales, queries)
    held = np.zeros(len(queries))
    for shard in named:
        rows = np.flatnonzero(shards == shard)
        part = train_lists(slice_.values[rows], seed=seed)
        count = len(part.ids)
        take = probes * scaled(count, len(named)) / scaled(len(lists.ids), 1)
        take = min(count, math.ceil(take))
        position = np.full(len(shards), -1)
        position[rows] = np.searchsorted(part.ids, part.rows)
        orders = probe_orders(part.centres, queries, part.parents, part.coarse, table.coarse)
        for i, order in enumerate(orders):
            found = position[truth[i][truth[i] >= 0]]
            held[i] += np.isin(found[found >= 0], order[:take]).sum()
    recall = held / (truth >= 0).sum(axis=1)
    lone = records[:, 0, probes - 1]
    spread = fits.interval((recall - lone)[:, None], fits.column_mean(0), seed=seed)
    return AcrossShards(float(recall.mean()), float(lone.mean()), spread)


def drift(slice_: Slice, queries: np.ndarray, inserted: float, *, seed: int) -> Drift:
    """The slice trained on its rows but its last ones, which then join their nearest lists
    as the writer lists them (`transition`): `inserted` rows, at most as many as keep the
    slice short of the growth that makes a training due (`content_retrain_growth`). Its
    coverage at the probes calibrated after the training, against the same rows' on centres
    trained on them all (`fresh`)."""
    n = len(slice_.values)
    # A training is due once the rows reach the growth times the trained ones.
    short = math.ceil(n * (1 - 1 / settings.content_retrain_growth)) - 1
    trained = np.arange(n - max(0, min(int(inserted), short)))
    every = np.arange(n)
    found = transition(slice_.rows(trained), slice_, _kept(trained, every), queries, seed=seed)
    return Drift(fresh(slice_, queries, seed=seed), found.before)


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
