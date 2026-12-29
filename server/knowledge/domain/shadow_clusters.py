"""The clusters of a derived shadow's coded copy, trained within its label sets.

A shadow's copy rows (`loom.chunk_ivf`, `namespace` the shadow) carry their chunk's label
set in `set_id`, the column after the model in the copy's sort key, and their cluster in
`cid`, the column after it: so a label set is a key range of the copy, and each of its
clusters a key range inside it. A label set that holds at least the class's scan
threshold of rows takes clusters of its own (`plan`), trained on its own rows and given
one run of the generation's cluster ids, each set's run after the one before; every
other set, and set 0, which holds the rows no writer stamped, takes none, and a read
takes it whole. A row moves only into a cluster of its own set's run, so no cluster
holds rows of two sets.

A read routes the query within each label set the reader holds (`ranges`): the set's
fresh tier (`cid` 0, where every writer puts a shadow's rows), the ids a training left
empty and the set's clusters nearest the query, clamped as a namespace's are
(`ivf.probe_ids`); the sets it does not hold are read in no range. The recall check
reads a sampled vector of a set the same way, beside an exact scan of set 0 and that set,
the rows the label predicate gives a reader of that set (`reader_of`).

The documents build (`server/knowledge/app/shadow_clusters.py`) and the memory build
(`server/memory/app/shadow_clusters.py`) share what follows: the plan, the routing, the
record of a training (`Trained`) and of a recall check (`Recall`), the sets a check
below the floor reads again (`widened`), the sets the hourly look begins again for
(`outgrown_sets`), and each set's fresh tier as their rows hold it (`fresh_rows`).

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np

from server.core.vectors.index import ivf

# The key of a `generation` or `build` row's detail that holds each clustered set's run
# of cluster ids, as [set id, first id, last id] triples in set order.
SETS: Final = "sets"
# The key of a `generation` and a `build` row's detail that holds each clustered set's
# fresh tier, as [set id, rows] pairs, which a read clamps its probes by (`fresh_rows`).
FRESH: Final = "fresh_rows"


@dataclass(frozen=True)
class SetRun:
    """The cluster ids of one label set's clusters: `first` to `last`, both held."""

    set_id: int
    first: int
    last: int

    @property
    def clusters(self) -> int:
        return self.last - self.first + 1

    def holds(self, cid: int) -> bool:
        return self.first <= cid <= self.last


def plan(
    sizes: Mapping[int, int], *, min_rows: int, target_rows: int, dim: int, first: int
) -> list[SetRun]:
    """The run of cluster ids each label set of `sizes` (rows by set id) takes, in set
    order from the id `first`: a set of at least `min_rows` rows, the class's scan
    threshold, takes as many clusters as `ivf.clusters_for` gives its rows, at least
    two; set 0, every smaller set and one of one cluster take none."""
    runs: list[SetRun] = []
    at = first
    for set_id in sorted(sizes):
        rows = sizes[set_id]
        if not set_id or rows < min_rows:
            continue
        k = ivf.clusters_for(rows, target_rows, dim)[0]
        if k < 2:
            continue
        runs.append(SetRun(set_id, at, at + k - 1))
        at += k
    return runs


def probes_cut(sizes: Mapping[int, int], probes: int, scan_rows: int, checked: int) -> bool:
    """Whether a clustered set's fresh tier costs a read probes: routed to the set's
    largest clusters (`sizes`, rows by cluster id, its fresh tier at 0), the clamp keeps
    fewer of `probes` beside the fresh tier now than beside the `checked` rows the recall
    check's read found there (`ivf.clamp`), so the read drops probes that read kept."""
    largest = sorted((c for c in sizes if c), key=lambda c: -sizes[c])[:probes]
    kept, _ = ivf.clamp(largest, sizes, scan_rows)
    passed, _ = ivf.clamp(largest, {**sizes, 0: checked}, scan_rows)
    return len(kept) < len(passed)


def outgrown_sets(
    planned: Iterable[SetRun],
    clustered: Collection[int],
    sizes: Mapping[int, Mapping[int, int]],
    rows: Mapping[int, int],
    checked: Mapping[int, int],
    *,
    probes: int,
    scan_rows: int,
) -> tuple[list[int], list[int]]:
    """The label sets a ready shadow's hourly look begins again for, each sorted: those
    the plan of its rows now (`planned`) clusters that no cluster takes, then the
    `clustered` sets whose fresh tier (`sizes`, rows by set, then cluster) holds more
    rows than their clusters (of the set's `rows`) or costs a read probes the clamp kept
    for the set's recall check, which found `checked` rows there (`probes_cut`)."""
    grown = sorted({r.set_id for r in planned}.difference(clustered))
    outgrown = sorted(
        s
        for s in clustered
        if 2 * (sizes.get(s) or {}).get(0, 0) > rows.get(s, 0)
        or probes_cut(sizes.get(s) or {}, probes, scan_rows, checked.get(s, 0))
    )
    return grown, outgrown


def rows_by_set(sizes: Mapping[int, Mapping[int, int]]) -> dict[int, int]:
    """Each label set's rows of every cluster, of `sizes` (rows by set, then cluster)."""
    return {set_id: sum(by.values()) for set_id, by in sizes.items()}


def clustered_rows(runs: Iterable[SetRun], rows: Mapping[int, int]) -> int:
    """The rows of the label sets `runs` cluster, of each set's `rows`: what a build's
    rewrite moves, and so what its progress is a share of. Set 0 and every set read
    whole hold rows no rewrite moves."""
    return sum(rows.get(run.set_id, 0) for run in runs)


def runs_of(held: object) -> list[SetRun]:
    """The runs a row's detail holds under `SETS`; none for a detail that holds none, or
    holds what is not one."""
    if not isinstance(held, list):
        return []
    try:
        return [SetRun(int(s), int(a), int(b)) for s, a, b in held]
    except (TypeError, ValueError):
        return []


def detail_of(runs: Iterable[SetRun]) -> list[list[int]]:
    """`runs` as a row's detail holds them under `SETS`."""
    return [[r.set_id, r.first, r.last] for r in runs]


@dataclass(frozen=True)
class Trained:
    """A generation of every clustered set's centroids, not yet written: the ids of its
    runs in order, a row of `matrix` each, and each cluster's rows estimated from its
    set's sample."""

    runs: list[SetRun]
    ids: np.ndarray
    matrix: np.ndarray
    rows: list[int]
    sample_rows: int


@dataclass(frozen=True)
class Recall:
    """What a recall check settled on: the probes it reads with, the recall@10 it
    measured last (None before the first), its verdict (`passed`, `failed`, or `spent`
    when the budget ran out first) and, for a check that raises it, the codes multiplier
    it reads with (0 for one that reads at the setting's)."""

    probes: int
    recall: float | None
    verdict: str
    multiplier: int = 0


@dataclass(frozen=True)
class ShadowClusters:
    """One serving generation of a shadow's clusters, as a read routes by it: each
    clustered label set's centroids, and the probes the build's check settled on (0 for
    the setting's)."""

    generation: int
    by_set: Mapping[int, ivf.Centroids]
    probes: int = 0


def by_set(
    generation: int,
    ids: np.ndarray,
    matrix: np.ndarray,
    rows: Mapping[int, int],
    runs: Sequence[SetRun],
    *,
    fresh: Mapping[int, int] | None = None,
    codes_multiplier: int = 0,
) -> dict[int, ivf.Centroids]:
    """Each run's centroids out of one generation (`ids` ascending, a row of `matrix`
    each), with the rows each cluster held when it was trained (`rows`), the set's fresh
    tier (`fresh`, rows by set id) and the codes multiplier the build's check settled on
    (0 for the setting's): the centroids a read and an assignment of that set route by.
    A run the generation holds no id of is left out."""
    ids = np.asarray(ids, dtype=np.uint32)
    out: dict[int, ivf.Centroids] = {}
    for run in runs:
        lo, hi = np.searchsorted(ids, [run.first, run.last + 1])
        if lo == hi:
            continue
        held_ids, held = ids[lo:hi], np.asarray(matrix)[lo:hi]
        sizes = {int(c): int(rows.get(int(c), 0)) for c in held_ids}
        out[run.set_id] = ivf.Centroids(
            generation=generation,
            matrix=held,
            ids=held_ids,
            sizes={**sizes, 0: int((fresh or {}).get(run.set_id, 0))},
            band=0,
            empty=ivf.empty_ids(held_ids, held),
            codes_multiplier=codes_multiplier,
        )
    return out


def ranges(
    pairs: Sequence[tuple[str, int]],
    clusters: Mapping[str, ShadowClusters],
    vector: Sequence[float],
    *,
    probes: int,
    scan_rows: int,
) -> tuple[list[tuple[str, int]], list[tuple[str, int, int]]]:
    """The key ranges a read of the (shadow, set id) `pairs` reads where `clusters`
    holds a shadow's serving clusters: a pair of a clustered set becomes the (shadow, set,
    cluster) ranges of the clusters `vector` routes to within that set
    (`ivf.probe_ids`, at the larger of `probes` and the probes the build settled on, cut
    at `scan_rows`); every other pair, set 0 among them, stays whole."""
    whole: list[tuple[str, int]] = []
    probed: list[tuple[str, int, int]] = []
    for shadow, set_id in pairs:
        held = clusters.get(shadow)
        cents = held.by_set.get(int(set_id)) if held is not None else None
        if held is None or cents is None:
            whole.append((shadow, set_id))
            continue
        cids, _cut = ivf.probe_ids(vector, cents, max(probes, held.probes), scan_rows)
        probed += [(shadow, int(set_id), int(c)) for c in cids]
    return whole, probed


def reader_of(shadow: str, set_id: int) -> list[tuple[str, int]]:
    """The key ranges the label predicate gives a reader of `set_id` alone: set 0 and
    the set."""
    return [(shadow, 0), (shadow, set_id)]


def widened(clusters: ShadowClusters, sets: Iterable[int], probes: int, scan_rows: int) -> set[int]:
    """The clustered `sets` of `clusters` whose read twice the `probes` widens short of
    the clamp at `scan_rows` (`ivf.widens`): those whose samples a recall check below the
    floor reads again at the doubled probes. None left fails the check."""
    return {
        s
        for s in sets
        if (cents := clusters.by_set.get(s)) is not None and ivf.widens(cents, probes, scan_rows)
    }


def fresh_rows(
    record: Mapping[str, Any], built: Mapping[str, Any], generation: int
) -> dict[int, int]:
    """Each clustered set's fresh tier in the serving `generation`, by set id: as the
    build row's detail (`built`) counted it last, at the serve or the hourly look, while
    that row is of the generation; else as the `generation` row's `record` holds it
    from the serve, such as while a rebuild waits `queued`."""
    of_build = int(built.get("generation") or 0) == generation and FRESH in built
    return {int(s): int(n) for s, n in (built if of_build else record).get(FRESH) or ()}


def fresh_detail(fresh: Mapping[int, int]) -> list[list[int]]:
    """Each set's fresh tier as a row's detail holds it under `FRESH`."""
    return sorted([s, n] for s, n in fresh.items())


def sample_shares(runs: Sequence[SetRun], sizes: Mapping[int, int], total: int) -> dict[int, int]:
    """How many of a recall check's `total` sampled vectors each clustered set gives, by
    its rows in `sizes`, at least one each, so a small set is checked as well as a large
    one is. Of more sets than `total`, the `total` largest give one each (the lower set
    id on a tie): the check reads `total` vectors at most, each an exact scan."""
    held = sorted(
        ((r.set_id, int(sizes.get(r.set_id, 0))) for r in runs if sizes.get(r.set_id, 0)),
        key=lambda sn: (-sn[1], sn[0]),
    )[: max(total, 0)]
    if not held:
        return {}
    rows = sum(n for _, n in held)
    shares = {s: max(1, total * n // rows) for s, n in held}
    while sum(shares.values()) > total:
        largest = max(shares, key=lambda s: shares[s])
        shares[largest] -= 1
    return dict(sorted(shares.items()))
