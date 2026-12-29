"""The `ivf` method's clusters: training, assignment, routing, the probe clamp and the
partitions a clustered coded copy may take.

A scope's coded copy is clustered once its live rows reach the class's scan threshold
(`thresholds.scan_rows`). Training is mini-batch spherical k-means on a sample of the
scope's vectors: unit centroids, nearest by cosine. A cluster id is 1 or more; 0 is the
fresh tier, the rows a writer stored with no centroids to assign them, which every read
probes. A generation of centroids is written whole and never changed. A first training
numbers its clusters above every id the copy holds (`next_cid`), and a retrain of a
clustered scope keeps the ids of its clusters, so a writer that still assigns by the
generation before finds its rows under the same ids. An erasure's re-centre keeps them
too (`recentred`): each cluster that held an erased row moves to the mean of the rows
left in it. A split of an oversized cluster (`split_centres`) keeps the cluster's id for
the rows nearer its first centre and numbers the new one with `next_cid`.

A copy row's partition is its table's `part_key` default: the namespace's one of 64
shared buckets, or `band + cid % 8` for a scope that holds a band. A band is allocated
only within the part budget (`budget.allocate_band`), so the table's partitions are
bounded by the budget, never by the number of namespaces.

Training, assignment and routing are numpy, which releases the GIL in its matrix
products: callers on the event loop run them in `asyncio.to_thread`.

Pure: no I/O.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, NamedTuple

import numpy as np

# The migration that adds `loom.vector_centroids` (schemas/migrations/363_vector_centroids.sql).
# A process below it neither assigns clusters nor erases centroids, so no `ivf` build
# runs, and no class default of `ivf` is set, while one is live.
CENTROIDS_MIGRATION: Final = 363
# The router is a flat scan of every centroid.
# not a setting: it bounds a route's cost.
MAX_CLUSTERS: Final = 32_768
# The fewest training rows per centroid.
# not a setting: it bounds a centroid's noise.
SAMPLE_PER_CLUSTER: Final = 76
# The training sample, read off its response into float16 rows; training, the retrain's
# means and the assignment convert BATCH rows of it at a time.
# not a setting: a worker's memory bound.
TRAIN_SAMPLE_BYTES: Final = 1 << 30
# Rows per mini-batch step and per assignment chunk, and the steps of one training.
# not a setting: they bound a step's memory and a training's time.
BATCH: Final = 4096
ITERATIONS: Final = 50
# Rows of floats converted to an array in one step, which holds the GIL: about 2 ms at
# 1,024 dimensions.
# not a setting: it bounds how long a writer's assignment keeps the event loop waiting.
CONVERT_ROWS: Final = 64
# k-means++ seeds from at most this many rows per centroid.
_SEED_ROWS_PER_CLUSTER: Final = 4

# The copy tables' partitions: every unbanded scope shares buckets 0 to 63, and band b
# holds partitions b to b + 7. not settings: the tables' `part_key` default fixes both.
SHARED_BUCKETS: Final = 64
BAND_PARTITIONS: Final = 8

CAPPED_ROUTER: Final = "router"
CAPPED_SAMPLE: Final = "sample_memory"


@dataclass(frozen=True)
class Centroids:
    """One serving generation of a scope's centroids."""

    generation: int
    # float32, one unit row per cluster.
    matrix: np.ndarray
    # The cluster id of each row of `matrix`.
    ids: np.ndarray
    # Rows per cluster id when the generation was written; 0 is the fresh tier.
    sizes: Mapping[int, int]
    # The scope's band base; 0 = its shared bucket.
    band: int
    # The ids whose centroid is a zero row: a retrain found no row left in them. A
    # writer that assigned by the generation before may still put a row there, so every
    # read probes them, as it does the fresh tier, and no route spends a probe on one.
    empty: tuple[int, ...] = ()
    # The probes and the codes multiplier the build's recall check settled on for the
    # scope; 0 for the settings'. A read takes the larger of the two.
    probes: int = 0
    codes_multiplier: int = 0


def empty_ids(ids: np.ndarray, matrix: np.ndarray) -> tuple[int, ...]:
    """The ids whose centroid is a zero row (`Centroids.empty`)."""
    return tuple(int(c) for c in np.asarray(ids)[~np.asarray(matrix).any(axis=1)])


@dataclass(frozen=True)
class Assigned:
    """The cluster ids a chunk write computed for one namespace's rows that carry a
    vector, in their order, and the band they are stored under."""

    cids: Sequence[int]
    band: int


def wants_clusters(rows: int, *, scan_rows: int) -> bool:
    """Whether a graph scope whose coded copy holds `rows` live rows has that copy
    clustered: once it reaches `scan_rows`, the class's scan threshold, so a search its
    graph cannot serve reads the probed clusters rather than every row."""
    return rows >= scan_rows


def clusters_for(rows: int, target: int, dim: int) -> tuple[int, str | None]:
    """Clusters to train for `rows` vectors of `dim` dimensions at `target` rows a
    cluster, and what capped them: `router` at MAX_CLUSTERS, `sample_memory` where the
    sample of SAMPLE_PER_CLUSTER rows a cluster would pass TRAIN_SAMPLE_BYTES; None
    when nothing did."""
    wanted = max(1, rows // target)
    by_memory = max(1, TRAIN_SAMPLE_BYTES // (2 * dim) // SAMPLE_PER_CLUSTER)
    k = min(wanted, MAX_CLUSTERS, by_memory)
    if k == wanted:
        return k, None
    return k, CAPPED_ROUTER if k == MAX_CLUSTERS else CAPPED_SAMPLE


def sample_rows_for(clusters: int) -> int:
    """The training sample's rows for `clusters` clusters."""
    return clusters * SAMPLE_PER_CLUSTER


def next_cid(present: Collection[int]) -> int:
    """The first id a newly numbered generation takes: above every id present in the
    scope's copy rows or centroids (0, the fresh tier, among them)."""
    return max(present, default=0) + 1


def unit_rows(vectors: np.ndarray) -> np.ndarray:
    """`vectors` as float32 rows of length 1; a zero row stays zero."""
    out = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    return out / np.where(norms > 0, norms, 1.0)


def going_on() -> None:
    """The `stop` of a training no caller can stop."""


def _seed(
    sample: np.ndarray,
    clusters: int,
    rng: np.random.Generator,
    deadline: float,
    stop: Callable[[], None],
) -> np.ndarray:
    """k-means++ seeds from a random subset of `sample`; once `deadline` passes, the
    seeds still missing are random rows of the subset."""
    n = len(sample)
    pool = sample[rng.choice(n, size=min(n, _SEED_ROWS_PER_CLUSTER * clusters), replace=False)]
    pool = unit_rows(pool)
    chosen = [int(rng.integers(len(pool)))]
    # Squared distance of unit rows: 2 - 2 cos.
    nearest = np.maximum(0.0, 2.0 - 2.0 * (pool @ pool[chosen[0]]))
    while len(chosen) < min(clusters, len(pool)) and time.monotonic() < deadline:
        stop()
        total = float(nearest.sum())
        pick = (
            int(rng.choice(len(pool), p=nearest / total))
            if total > 0
            else int(rng.integers(len(pool)))
        )
        chosen.append(pick)
        nearest = np.minimum(nearest, np.maximum(0.0, 2.0 - 2.0 * (pool @ pool[pick])))
    if len(chosen) < clusters:
        rest = np.setdiff1d(np.arange(len(pool)), chosen)
        chosen += [int(i) for i in rng.permutation(rest)[: clusters - len(chosen)]]
    seeds = pool[chosen]
    if len(seeds) < clusters:  # fewer distinct rows than clusters: repeat some
        seeds = seeds[rng.integers(len(seeds), size=clusters)]
    return seeds.copy()


def _nearest(batch: np.ndarray, centroids: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Each row's nearest centroid index and its cosine to it (rows of `batch` unit)."""
    dots = batch @ centroids.T
    labels = dots.argmax(axis=1)
    return labels, dots[np.arange(len(batch)), labels]


def _sums(batch: np.ndarray, labels: np.ndarray, clusters: int) -> tuple[np.ndarray, np.ndarray]:
    """The sum of `batch`'s rows per label, and how many each label has."""
    counts = np.bincount(labels, minlength=clusters)
    order = np.argsort(labels, kind="stable")
    present = np.flatnonzero(counts)
    starts = np.concatenate(([0], np.cumsum(counts[present])[:-1]))
    sums = np.zeros((clusters, batch.shape[1]), dtype=np.float32)
    sums[present] = np.add.reduceat(batch[order], starts, axis=0)
    return sums, counts


class Trained(NamedTuple):
    """What a training gave: unit centroids (float32, one row per cluster), the sample
    rows each one holds, and the mini-batch steps run."""

    centroids: np.ndarray
    # The sample rows nearest each centroid, by the last exact step; without one, the
    # batch rows each centroid took over the steps, in the same proportions.
    counts: np.ndarray
    steps: int


def train(
    sample: np.ndarray,
    clusters: int,
    *,
    seed: int,
    deadline: float,
    batch: int = BATCH,
    iters: int = ITERATIONS,
    stop: Callable[[], None] = going_on,
) -> Trained:
    """Unit centroids of `sample` (float16 or float32 rows), by k-means++ seeds picked
    within half the time left before `deadline` (`time.monotonic()`), then mini-batch
    steps until `iters` or `deadline`; a cluster no step has reached yet is reseeded
    from that step's row farthest from its centroid. The first step runs whatever the
    time, so a training always gives centroids: a step's cost is bounded, BATCH rows
    against at most TRAIN_SAMPLE_BYTES' worth of centroids. When the steps leave time
    for it before `deadline`, at their own pace, a last exact step makes each centroid
    the mean of the sample rows nearest it. `stop` runs before each seed, step and
    batch of the exact step, and raises to end the training: a worker's pass stopping.
    Deterministic for a seed, the seeds picked, the steps run and whether the exact step
    ran."""
    if clusters < 1 or len(sample) == 0:
        raise ValueError("training needs a cluster and a row")
    rng = np.random.default_rng(seed)
    began = time.monotonic()
    centroids = _seed(sample, clusters, rng, began + max(0.0, deadline - began) / 2, stop)
    counts = np.zeros(clusters, dtype=np.int64)
    steps = 0
    n = len(sample)
    stepped = time.monotonic()
    while steps < iters and (not steps or time.monotonic() < deadline):
        stop()
        rows = unit_rows(sample[rng.choice(n, size=min(batch, n), replace=False)])
        labels, cosines = _nearest(rows, centroids)
        sums, taken = _sums(rows, labels, clusters)
        hit = taken > 0
        counts[hit] += taken[hit]
        # The mean of every row a centroid took so far, its first value counted once.
        centroids[hit] += (sums[hit] - taken[hit, None] * centroids[hit]) / counts[hit, None]
        empty = np.flatnonzero(counts == 0)
        if len(empty):
            far = np.argsort(cosines)[: len(empty)]
            centroids[empty[: len(far)]] = rows[far]
        centroids = unit_rows(centroids)
        steps += 1
    # The exact step costs about one step a `batch` rows of the sample.
    pace = (time.monotonic() - stepped) / steps
    if time.monotonic() + pace * -(-n // batch) > deadline:
        return Trained(centroids, counts, steps)
    return Trained(*_exact_means(sample, centroids, stop), steps)


def _exact_means(
    sample: np.ndarray, centroids: np.ndarray, stop: Callable[[], None]
) -> tuple[np.ndarray, np.ndarray]:
    """Each centroid moved to the mean of the sample rows nearest it, as unit rows, and
    how many rows that is; a centroid no row is nearest keeps its place."""
    totals = np.zeros_like(centroids)
    counts = np.zeros(len(centroids), dtype=np.int64)
    for at in range(0, len(sample), BATCH):
        stop()
        rows = unit_rows(sample[at : at + BATCH])
        labels, _ = _nearest(rows, centroids)
        sums, taken = _sums(rows, labels, len(centroids))
        totals += sums
        counts += taken
    moved = counts > 0
    out = centroids.copy()
    out[moved] = totals[moved]
    return unit_rows(out), counts


def recentre(sample: np.ndarray, cids: np.ndarray, ids: np.ndarray) -> np.ndarray:
    """The centroids of a retrain that keeps a generation's ids (`ids`, ascending): the
    unit mean of the sampled rows each id holds (`cids`, the id of each row of
    `sample`), and a zero row for an id that holds none. A row of no such id counts for
    none. Summed BATCH rows at a time."""
    ids = np.asarray(ids, dtype=np.uint32)
    cids = np.asarray(cids, dtype=np.uint32)
    at = np.searchsorted(ids, cids)
    held = at < len(ids)
    held[held] = ids[at[held]] == cids[held]
    sums = np.zeros((len(ids), sample.shape[1]), dtype=np.float32)
    for start in range(0, len(sample), BATCH):
        some = held[start : start + BATCH]
        if some.any():
            rows = unit_rows(sample[start : start + BATCH][some])
            sums += _sums(rows, at[start : start + BATCH][some], len(ids))[0]
    return unit_rows(sums)


def recentred(
    ids: np.ndarray, matrix: np.ndarray, means: Mapping[int, np.ndarray | None]
) -> np.ndarray:
    """A generation's centroids (`matrix`, one row per id of `ids`) with each id of
    `means` moved to its unit mean, or to a zero row for None: a cluster with no row
    left, which every read probes, since a writer that assigns by the generation before
    may still put a row there. Every other centroid, and every id, stays, so no row
    moves. An id the generation does not hold is passed over."""
    out = np.array(matrix, dtype=np.float32, copy=True)
    at = {int(c): i for i, c in enumerate(np.asarray(ids))}
    for cid, mean in means.items():
        row = at.get(int(cid))
        if row is None:
            continue
        out[row] = 0.0 if mean is None else unit_rows(np.asarray(mean, dtype=np.float32)[None])[0]
    return out


def split_centres(
    sample: np.ndarray, *, seed: int, deadline: float
) -> tuple[np.ndarray, np.ndarray]:
    """Two unit centres of one cluster's `sample` (2-means, as `train`): the cluster
    keeps the rows nearer the first, and the rows nearer the second move to a new
    cluster. A sample of one distinct row gives one centre twice, which moves none."""
    matrix = train(sample, 2, seed=seed, deadline=deadline).centroids
    return matrix[0], matrix[1]


def assign(vectors: np.ndarray, centroids: np.ndarray, ids: np.ndarray | None = None) -> np.ndarray:
    """Each row's cluster id by cosine: `ids[i]` of its nearest centroid `i`, or 1 + `i`
    without `ids` (0 is the fresh tier). Chunked by BATCH rows, each converted to float32
    on its own, so a chunk holds rows x clusters x 4 bytes and a float16 sample is never
    copied whole. The rows need no unit length: one row's norm scales every cosine of it
    alike."""
    vectors = np.asarray(vectors)
    out = np.empty(len(vectors), dtype=np.uint32)
    for at in range(0, len(vectors), BATCH):
        chunk = vectors[at : at + BATCH].astype(np.float32, copy=False)
        out[at : at + BATCH] = (chunk @ centroids.T).argmax(axis=1)
    return out + 1 if ids is None else np.asarray(ids, dtype=np.uint32)[out]


def assign_rows(vectors: Sequence[Sequence[float]], centroids: Centroids) -> list[int]:
    """The cluster id of each vector, given as a row of floats, under `centroids`. A
    caller on the event loop runs it in `asyncio.to_thread`: the products release the
    GIL, and the rows are converted CONVERT_ROWS at a time, each step short enough that
    the loop takes the GIL back between two."""
    held = np.empty((len(vectors), centroids.matrix.shape[1]), dtype=np.float32)
    for at in range(0, len(vectors), CONVERT_ROWS):
        held[at : at + CONVERT_ROWS] = vectors[at : at + CONVERT_ROWS]
    return [int(c) for c in assign(held, centroids.matrix, centroids.ids)]


def route(
    query: np.ndarray,
    centroids: np.ndarray,
    probes: int,
    ids: np.ndarray | None = None,
    *,
    skip: Collection[int] = (),
) -> list[int]:
    """The `probes` cluster ids nearest `query` by cosine, nearest first, of those not
    in `skip`."""
    dots = centroids @ np.asarray(query, dtype=np.float32)
    named = np.arange(1, len(dots) + 1) if ids is None else np.asarray(ids)
    if skip:
        ranked = ~np.isin(named, list(skip))
        dots, named = dots[ranked], named[ranked]
    take = min(probes, len(dots))
    if take <= 0:
        return []
    top = np.argpartition(-dots, take - 1)[:take]
    top = top[np.argsort(-dots[top], kind="stable")]
    return [int(c) for c in named[top]]


def clamp(
    probes: Sequence[int], sizes: Mapping[int, int], scan_threshold: int
) -> tuple[list[int], bool]:
    """The probes kept, nearest first, while the fresh tier plus their rows stay within
    `scan_threshold`; the nearest is always kept. True when any was dropped."""
    total = sizes.get(0, 0)
    kept: list[int] = []
    for cid in probes:
        if kept and total + sizes.get(cid, 0) > scan_threshold:
            return kept, True
        kept.append(cid)
        total += sizes.get(cid, 0)
    return kept, False


def widens(centroids: Centroids, probes: int, scan_threshold: int) -> bool:
    """Whether twice the probes are more clusters that the clamp would not cut: the
    fresh tier and the largest clusters of that many stay within `scan_threshold`.
    Probes that cover every cluster a route takes already widen nothing: an emptied one
    is read whatever the probes (`probe_ids`). A build's recall check doubles its probes
    while they widen the read."""
    empty = set(centroids.empty)
    routed = [int(c) for c in centroids.ids if int(c) not in empty]
    wider = min(len(routed), probes * 2)
    if wider == min(len(routed), probes):
        return False
    largest = sorted((centroids.sizes.get(c, 0) for c in routed), reverse=True)[:wider]
    return centroids.sizes.get(0, 0) + sum(largest) <= scan_threshold


def probe_ids(
    query: Sequence[float], centroids: Centroids, probes: int, scan_threshold: int
) -> tuple[list[int], tuple[int, int] | None]:
    """The cluster ids a clustered read of `query` reads: the fresh tier, the emptied
    ids and the `probes` other clusters nearest it, cut to `scan_threshold` by their
    rows in `centroids.sizes` (`clamp`); and, when the clamp cut them, the probes routed
    and kept. The search read and the build's recall check both read through it, so the
    check measures the read that serves."""
    routed = route(
        np.asarray(query, dtype=np.float32),
        centroids.matrix,
        probes,
        centroids.ids,
        skip=centroids.empty,
    )
    kept, cut = clamp(routed, centroids.sizes, scan_threshold)
    return [0, *centroids.empty, *kept], (len(routed), len(kept)) if cut else None
