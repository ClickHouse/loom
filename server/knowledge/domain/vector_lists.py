"""A content slice's IVF lists: list ids and centre generations, which slice rows a batch
codes, and the list each code row joins (docs/architecture/content-shards.md#code-rows).
Pure: no I/O.

A slice is a namespace's rows on one shard, and each of its models has a space of its own.
A list id carries its centres' generation in its top 8 bits (`list_id`), so the code rows
of two generations never share a list. A generation is complete once its row with
`complete = 1` is stored, and only the newest complete one is read (`newest_complete`):
generation numbers wrap at 256, and a slice keeps at most two at once, so of two the newer
is the one fewer than 128 steps ahead. A slice with no complete generation has one list,
`UNTRAINED_LIST`. A centre is stored under the list id its code rows carry, at level
`FINE`; a vector joins the list of its nearest centre by dot product (`assign`), and a zero
centre, a list a recompute left empty, takes none unless every centre is zero.

A training (docs/architecture/content-shards.md#training) builds the generation after the
newest complete one (`next_generation`), while writers code each new row into both
(`training`): spherical k-means on a sample (`train`), each list of fewer than
`content_list_min_rows` sample rows merged into its nearest, and a coarse level of about
the square root of the lists' number above them. A centre recompute sets each fine centre
to the unit mean of the rows its list keeps (`add_rows`, `unit_means`) and each coarse
centre to its fine centres weighted by their rows (`coarse_centres`).

A search (docs/architecture/content-shards.md#the-vector-leg) reads every code row of one
generation of a slice with no complete generation or few rows, and the code rows of its
`probes` best lists otherwise (`plan`); each shard returns its best `shard_keep`
candidates, and the union is rescored by int8 until `rescoring_done`. The forced merge
merges a codes partition once `merge_due`. The recall check's choices are at the end
(docs/architecture/content-shards.md#the-recall-check).
"""

from __future__ import annotations

import hashlib
import itertools
import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol

import numpy as np

from server.core.vectors.index import ivf
from server.knowledge.domain.content_batch import WITHDRAWN, StoredHead, version_of
from server.knowledge.domain.content_vectors import int8_of
from server.settings.catalog import ProbeTable

GENERATION_SHIFT: Final = 24
GENERATIONS: Final = 1 << 8
LISTS_PER_GENERATION: Final = 1 << GENERATION_SHIFT
# The level of a list's own centre, the coarse level above it, and the level of a
# generation's complete row, whose `list` is the generation's list count and whose `rows`
# the rows it was trained on.
FINE: Final = 0
COARSE: Final = 1
COMPLETE: Final = 2
# The generation of a slice with no complete one, which a training re-lists from, and its
# one list.
UNTRAINED: Final = 0
UNTRAINED_LIST: Final = 0
# Rows and centres `assign` scores at a time: a block's float64 rows, centres and scores
# take 8 MiB each at 1,024 dimensions, whatever the batch and the lists' number.
# not a setting: it bounds a step's memory and never changes a vector's list.
_BLOCK: Final = 1024
# A `DateTime64`'s default, as the driver reads it: naive, in UTC.
_NO_TIME: Final = datetime(1970, 1, 1)


def list_id(generation: int, index: int) -> int:
    """The id of list `index` of generation `generation`."""
    if not 0 <= generation < GENERATIONS or not 0 <= index < LISTS_PER_GENERATION:
        raise ValueError(f"no list {index} of generation {generation}")
    return generation << GENERATION_SHIFT | index


def generation_of(list_: int) -> int:
    return list_ >> GENERATION_SHIFT


def newer(a: int, b: int) -> bool:
    """Whether generation `a` follows generation `b`."""
    return 0 < (a - b) % GENERATIONS < GENERATIONS // 2


@dataclass(frozen=True)
class Generation:
    """One generation of a slice's centres under a model: whether its complete row is
    stored, the newest `ins_time` of its rows, which a recomputed centre moves, and the
    rows and lists its complete row records."""

    model: str
    generation: int
    complete: bool
    newest: datetime
    rows: int = 0
    lists: int = 0
    # The complete row's `ins_time`, a `DateTime64`'s default where none is stored: a raise
    # of the space's probes written after it is one no training has answered.
    completed: datetime = _NO_TIME


class GenerationLike(Protocol):
    """What the generation helpers read of a generation: a slice's (`Generation`) or an
    org's set's (`knowledge.store.org_lists.GenerationState`)."""

    @property
    def model(self) -> str: ...

    @property
    def generation(self) -> int: ...

    @property
    def complete(self) -> bool: ...

    @property
    def rows(self) -> int: ...


def newest_of[T](found: Iterable[T], generation: Callable[[T], int]) -> T | None:
    """The one of `found` of the newest `generation`, None for none."""
    best: T | None = None
    for item in found:
        if best is None or newer(generation(item), generation(best)):
            best = item
    return best


def newest_complete[G: GenerationLike](found: Iterable[G], model: str) -> G | None:
    """The generation of `model`'s space a batch assigns against and a search reads: the
    newest complete one, None for none. An incomplete one is never read."""
    complete = (g for g in found if g.model == model and g.complete)
    return newest_of(complete, lambda g: g.generation)


def newest_lists(complete: Iterable[tuple[int, int]]) -> int:
    """The lists of the newest of a slice's complete generations, given as (generation,
    lists): those a search plans its probes by, 0 for none."""
    newest = newest_of(complete, lambda g: g[0])
    return 0 if newest is None else newest[1]


def training[G: GenerationLike](found: Iterable[G], model: str) -> G | None:
    """The generation of `model`'s space a training builds, which a batch codes into beside
    the newest complete one: the newest incomplete one newer than it, None for none. A
    stopped training's generation counts until the next training deletes it."""
    found = list(found)
    done = newest_complete(found, model)
    building = (
        g
        for g in found
        if g.model == model
        and not g.complete
        and (done is None or newer(g.generation, done.generation))
    )
    return newest_of(building, lambda g: g.generation)


def next_generation(done: GenerationLike | None) -> int:
    """The generation a training builds after `done`, the newest complete one. Generation 0
    is the untrained slice's, whose one list is `UNTRAINED_LIST`, so a training never builds
    it: trained generations run from 1 to 255, then wrap to 1."""
    return 1 if done is None else done.generation % (GENERATIONS - 1) + 1


def due(rows: int, done: GenerationLike | None, *, exhaustive_rows: int, growth: float) -> bool:
    """Whether a slice's space whose current generation holds `rows` code rows has grown
    enough to train: one with no complete generation once it passes `exhaustive_rows`; a
    trained one once it holds `growth` times the rows its generation was trained on, which
    keeps its rows per list within that many times the trained size."""
    if done is None:
        return rows > exhaustive_rows
    return rows >= growth * max(done.rows, 1)


@dataclass(frozen=True)
class Centres:
    """A generation's fine centres: each one's list id, its int8 values and its scale, a
    row each."""

    generation: int
    lists: np.ndarray  # uint32, one a centre
    values: np.ndarray  # int8, one row a centre
    scales: np.ndarray  # float32, one a centre

    @property
    def vectors(self) -> np.ndarray:
        """The centres as float32 vectors: their int8 values times their scales."""
        out: np.ndarray = self.values.astype(np.float32) * self.scales[:, None]
        return out


def centres_of(generation: int, rows: Sequence[tuple[int, Sequence[int], float]]) -> Centres:
    """`generation`'s centres from their stored (list, int8 values, scale) rows."""
    lists = np.asarray([r[0] for r in rows], dtype=np.uint32)
    if any(generation_of(int(x)) != generation for x in lists):
        raise ValueError(f"a centre of generation {generation} names another's list")
    values = np.asarray([r[1] for r in rows], dtype=np.int8).reshape(len(rows), -1)
    scales = np.asarray([r[2] for r in rows], dtype=np.float32)
    return Centres(generation, lists, values, scales)


@dataclass(frozen=True, eq=False)
class ChunkVector:
    """A chunk version's vector of record under a model, as a code row needs it."""

    doc_key: bytes
    content_version: int
    chunk: int
    model: str
    values: np.ndarray  # int8


def assign(centres: Centres | None, values: np.ndarray) -> list[int]:
    """The list of each vector, a row of int8 `values`: its nearest centre's by dot product,
    never a zero centre's, or `UNTRAINED_LIST` for a slice with no complete generation. A
    generation whose centres are all zero, every list emptied by a recompute, gives each
    vector its lowest list. A vector's own scale is the same for every centre, so its int8
    values rank them alike. The writer's batch and every re-list assign with it, so a chunk
    that two of them code against one generation gets one key: the int8 dot products are
    whole numbers far below 2^53, exact in float64 whatever the rows' count or the summing
    order, and each is scaled by one multiplication, so a vector's list never depends on
    its batch. Scored `_BLOCK` rows by `_BLOCK` centres at a time, a tie going to the
    lower centre as in one `argmax`, so its memory does not grow with the lists' number."""
    rows = np.asarray(values).reshape(len(values), -1)
    if centres is None or not len(centres.lists):
        return [UNTRAINED_LIST] * len(rows)
    filled = centres.values.any(axis=1) & (centres.scales != 0)
    if not filled.any():
        return [int(centres.lists.min())] * len(rows)
    scales = centres.scales.astype(np.float64)
    best = np.full(len(rows), -np.inf)
    at = np.zeros(len(rows), dtype=np.int64)
    for r in range(0, len(rows), _BLOCK):
        block = rows[r : r + _BLOCK].astype(np.float64)
        best_here, at_here = best[r : r + _BLOCK], at[r : r + _BLOCK]
        for c in range(0, len(scales), _BLOCK):
            scores = block @ centres.values[c : c + _BLOCK].astype(np.float64).T
            scores *= scales[c : c + _BLOCK]
            scores[:, ~filled[c : c + _BLOCK]] = -np.inf
            top = scores.argmax(axis=1)
            score = scores[np.arange(len(block)), top]
            better = score > best_here
            best_here[better] = score[better]
            at_here[better] = top[better] + c
    return [int(centres.lists[i]) for i in at]


# -- training -------------------------------------------------------------------------------


def lists_for(rows: int, *, list_rows: int, sample_rows: int) -> int:
    """The lists a training gives a slice of `rows` code rows: one per `list_rows`, at most
    one per `ivf.SAMPLE_PER_CLUSTER` rows of a sample of `sample_rows`, and at least one."""
    return max(1, min(rows // list_rows, sample_rows // ivf.SAMPLE_PER_CLUSTER))


def coarse_count(lists: int) -> int:
    """The coarse centres above `lists` fine ones: about the square root of their number."""
    return max(1, round(math.sqrt(lists)))


@dataclass(frozen=True)
class Trained:
    """A training's centres: the fine ones as unit rows with the sample rows each holds, and
    the coarse ones as unit rows with each fine centre's coarse index."""

    fine: np.ndarray  # float32, one unit row a list
    rows: np.ndarray  # int64, the sample rows of each list
    coarse: np.ndarray  # float32, one unit row a coarse centre
    parents: np.ndarray  # int64, each fine centre's coarse index


def _labels(rows: np.ndarray, centres: np.ndarray) -> np.ndarray:
    """Each of `rows`' nearest centre's index by cosine."""
    return ivf.assign(rows, centres, np.arange(len(centres), dtype=np.uint32)).astype(np.int64)


def train(
    sample: np.ndarray,
    lists: int,
    *,
    min_rows: int,
    seed: int,
    stop: Callable[[], None] = ivf.going_on,
) -> Trained:
    """Centres for a slice from `sample`, rows of its int8 vectors: spherical k-means into
    `lists` lists (`ivf.train`), then each list with fewer than `min_rows` sample rows
    merged into its nearest, a round at a time, each round dropping every list below it and
    giving its rows to their nearest remaining centre, until none is below it or one list
    is left. Each fine centre is the unit mean of its sample rows, so it averages at least
    `min_rows` vectors unless one list holds the whole sample. The coarse level is k-means
    of the fine centres into `coarse_count` centres, each fine centre under its nearest,
    and each coarse centre its fine centres' mean weighted by their rows. `stop` runs
    before each step and raises to end the training. Deterministic for a seed."""
    if not len(sample):
        raise ValueError("a training needs a sample row")
    centres = ivf.train(
        sample, max(1, min(lists, len(sample))), seed=seed, deadline=math.inf, stop=stop
    )
    fine = centres.centroids
    labels = _labels(sample, fine)
    rows = np.bincount(labels, minlength=len(fine))
    while len(fine) > 1 and (rows < min_rows).any():
        stop()
        keep = rows >= min_rows
        if not keep.any():
            keep[rows.argmax()] = True
        fine = fine[keep]
        labels = _labels(sample, fine)
        rows = np.bincount(labels, minlength=len(fine))
    ids = np.arange(len(fine), dtype=np.uint32)
    fine = ivf.recentre(sample, labels.astype(np.uint32), ids)
    up = ivf.train(fine, coarse_count(len(fine)), seed=seed, deadline=math.inf, stop=stop)
    parents = _labels(fine, up.centroids)
    coarse = coarse_centres(fine, rows, parents, len(up.centroids))
    return Trained(fine, rows.astype(np.int64), coarse, parents)


def coarse_centres(
    fine: np.ndarray, rows: np.ndarray, parents: np.ndarray, count: int
) -> np.ndarray:
    """`count` coarse centres, each the unit mean of the fine centres under it (`parents`)
    weighted by their rows; a coarse centre with no row under it is zero."""
    sums = np.zeros((count, fine.shape[1]), dtype=np.float64)
    weighted = ivf.unit_rows(fine).astype(np.float64) * np.asarray(rows, dtype=np.float64)[:, None]
    np.add.at(sums, np.asarray(parents, dtype=np.int64), weighted)
    return ivf.unit_rows(sums)


def add_rows(
    sums: np.ndarray, counts: np.ndarray, ids: np.ndarray, lists: np.ndarray, values: np.ndarray
) -> None:
    """Add each row of int8 `values`, as a unit row, to its list's sum in `sums`, and count
    it in `counts`, both by `ids` (ascending list ids); a row of a list `ids` does not
    hold counts for none. A recompute adds a page of a generation's rows at a time."""
    at = np.searchsorted(ids, lists)
    held = at < len(ids)
    held[held] = ids[at[held]] == lists[held]
    np.add.at(sums, at[held], ivf.unit_rows(values[held]).astype(sums.dtype))
    np.add.at(counts, at[held], 1)


def unit_means(sums: np.ndarray) -> np.ndarray:
    """Each list's centre from its rows' sum: their unit mean, zero for a list left empty,
    which no writer assigns to."""
    return ivf.unit_rows(sums)


def quantized(vectors: np.ndarray) -> list[tuple[list[int], float]]:
    """Each centre as it is stored: its int8 values and its scale, as a vector of record
    (`content_vectors.int8_of`); a zero centre keeps scale 0."""
    out = []
    for row in vectors:
        v = int8_of(row)
        out.append(([int(x) for x in v.values], float(v.scale)))
    return out


def _newest(before: Iterable[StoredHead]) -> dict[tuple[bytes, int], StoredHead]:
    """Each version's newest head; a `withdrawn` one closes a batch that did not land."""
    out: dict[tuple[bytes, int], StoredHead] = {}
    for h in before:
        key = (h.doc_key, h.content_version)
        if h.state != WITHDRAWN and (key not in out or h.head_version > out[key].head_version):
            out[key] = h
    return out


def recoded(
    written: Iterable[Mapping[str, Any]], before: Iterable[StoredHead]
) -> set[tuple[bytes, int]]:
    """The versions a batch codes again from their stored vectors: each one it writes a
    `live` head for whose newest head before the batch was not live (a restore) or named
    another access group (a narrowing or a widening). A new version has no head before its
    batch, and its vectors come with it or with a later batch; a head that keeps the state
    and the group (a label, `hidden_visible`, metadata) codes nothing again."""
    return _recoded(written, _newest(before))


def _recoded(
    written: Iterable[Mapping[str, Any]], newest: Mapping[tuple[bytes, int], StoredHead]
) -> set[tuple[bytes, int]]:
    out: set[tuple[bytes, int]] = set()
    for row in written:
        old = newest.get(version_of(row))
        if row["state"] != "live" or old is None:
            continue
        if old.state != "live" or bytes(old.row["access_group"]) != bytes(row["access_group"]):
            out.add(version_of(row))
    return out


def miscoded(
    written: Iterable[Mapping[str, Any]], before: Iterable[StoredHead]
) -> set[tuple[bytes, int]]:
    """The versions whose code rows a batch that did not land, whose head rows were
    `written`, left under a group their heads (`before`) do not name: those it coded again
    (`recoded`) whose newest head is still live. A version whose head is not live keeps
    them, which no head check passes."""
    newest = _newest(before)
    return {v for v in _recoded(written, newest) if newest[v].state == "live"}


def groups_before(before: Iterable[StoredHead]) -> dict[tuple[bytes, int], bytes]:
    """Each version's access group as its newest head in `before` names it."""
    return {v: bytes(h.row["access_group"]) for v, h in _newest(before).items()}


def group_of(
    written: Iterable[Mapping[str, Any]], before: Iterable[StoredHead]
) -> dict[tuple[bytes, int], bytes]:
    """Each version's access group once the batch lands: the group of the head row the batch
    writes for it, else of its newest head before."""
    found = groups_before(before)
    found.update({version_of(row): bytes(row["access_group"]) for row in written})
    return found


# -- the vector leg ----------------------------------------------------------------------------

# not a setting: the top 10 the stopping rule keeps and recall@10 measures, which
# `content_rescore_margin` is calibrated at
RESCORE_DEPTH: Final = 10


@dataclass(frozen=True)
class SliceStats:
    """What a search plans a slice's probes by: the lists of its serving model's newest
    complete generation (0: none), its code rows and the caller's readable rows as the
    bitmaps count them, both upper bounds, and the probes the recall check raised it to
    (0: none). Beside them, kept with them, its chunks without a vector under that model as
    `metering` counts them, which a search's coverage names (0: none)."""

    ns_id: int
    model: str
    lists: int
    rows: int
    readable: int
    raised: int = 0
    unembedded: int = 0

    @property
    def share(self) -> float:
        """The caller's readable share of the slice, estimated: 1 for a slice the bitmaps
        count no row of."""
        return min(1.0, self.readable / self.rows) if self.rows else 1.0


@dataclass(frozen=True)
class Slice:
    """A slice as the leg reads it: the namespace, its serving model, and the lists it
    probes, 0 for every code row of one generation (the exhaustive path)."""

    ns_id: int
    model: str
    probes: int


def _log_along(points: Sequence[tuple[float, float]], x: float) -> float:
    """log y at `x` on `points`, linear between them in log x and log y, held at the ends."""
    xs = [math.log(p[0]) for p in points]
    ys = [math.log(p[1]) for p in points]
    at = math.log(x)
    if at <= xs[0]:
        return ys[0]
    for (x0, y0), (x1, y1) in itertools.pairwise(zip(xs, ys, strict=True)):
        if at <= x1:
            return y0 + (y1 - y0) * (at - x0) / (x1 - x0)
    return ys[-1]


def probes(table: ProbeTable, *, lists: int, slice_count: int, share: float) -> int:
    """The lists a slice of `lists` lists probes when the scope holds `slice_count` slices
    and the caller reads a `share` of it: the table's probes for a lone slice read whole,
    held at its first count's probes below that count and grown at its slope past its
    last, times its factors for the share and the slices, at least 1 and at most every
    list. A share of 0 takes the table's smallest. Worked in log space and held to every
    list there, so no table the setting takes overflows."""
    at = math.log(lists)
    last, most = table.lists[-1]
    if lists > last:
        base = math.log(most) + table.slope * (at - math.log(last))
    else:
        # No probes were measured below the first count: a smaller slice takes its probes
        # rather than fewer, up to every list it holds.
        base = _log_along(table.lists, lists)
    smallest = table.shares[-1][0]
    by_share = _log_along(table.shares[::-1], min(1.0, max(share, smallest)))
    by_slices = _log_along(table.slices, max(1, slice_count))
    found = math.exp(min(base + by_share + by_slices, at))
    return max(1, min(lists, math.ceil(found)))


def plan(
    stats: SliceStats,
    *,
    slice_count: int,
    filter_share: float,
    table: ProbeTable,
    exhaustive_rows: int,
) -> Slice:
    """How the leg reads a slice when the scope holds `slice_count` slices: every code row
    of one generation when it has no complete generation or holds at most `exhaustive_rows`
    rows, else its `probes` lists at the caller's readable share times the request's
    filter's estimated share, raised to the recall check's probes where those are more."""
    if not stats.lists or stats.rows <= exhaustive_rows:
        return Slice(stats.ns_id, stats.model, 0)
    share = stats.share * filter_share
    found = probes(table, lists=stats.lists, slice_count=slice_count, share=share)
    return Slice(stats.ns_id, stats.model, max(found, min(stats.raised, stats.lists)))


def shard_keep(shards: int, *, round_: int, limit: int) -> int:
    """The candidates a shard's statement returns when the scope spans `shards` shards:
    twice the rescoring limit over the shards, at least a round, at most the limit, so a
    one-shard scope can fill every round."""
    return min(limit, max(round_, math.ceil(2 * limit / max(shards, 1))))


# A chunk's key across a scope's slices: (ns_id, doc_key, content_version, chunk).
Key = tuple[int, bytes, int, int]


@dataclass(frozen=True)
class Candidate:
    """A code row the leg returned: its shard, namespace and serving model, its key, and its
    code score."""

    shard: int
    ns_id: int
    model: str
    doc_key: bytes
    content_version: int
    chunk: int
    code: int

    @property
    def key(self) -> Key:
        return (self.ns_id, self.doc_key, self.content_version, self.chunk)


def by_code(c: Candidate) -> tuple[int, Key]:
    """The union's order: the best code score first, equal scores by key."""
    return (-c.code, c.key)


@dataclass(frozen=True)
class Rescored:
    """A candidate with its int8 score, the query's dot product with its vector of record,
    and its chunk's `hidden` flag and passage, which the page's head check applies."""

    candidate: Candidate
    score: float
    hidden: bool
    hidden_passage: int


def rescoring_done(
    codes: Sequence[float],
    scores: Sequence[float],
    best: float | None,
    *,
    margin: float,
    depth: int = RESCORE_DEPTH,
) -> bool:
    """Whether rescoring stops: no candidate is left (`best` None), or the best unrescored
    candidate's code score `best`, through the least-squares line of the rescored rows'
    int8 `scores` on their `codes` plus `margin` times that line's residual standard
    deviation, is below the `depth`th rescored score. A margin in deviations never compares
    a code score with an int8 score."""
    if best is None:
        return True
    if len(scores) < max(depth, 3):
        return False
    x = np.asarray(codes, dtype=np.float64)
    y = np.asarray(scores, dtype=np.float64)
    spread = float(((x - x.mean()) ** 2).sum())
    b = float(((x - x.mean()) * (y - y.mean())).sum()) / spread if spread else 0.0
    a = float(y.mean()) - b * float(x.mean())
    sd = math.sqrt(float(((y - a - b * x) ** 2).sum()) / (len(y) - 2))
    kth = float(np.sort(y)[-depth])
    return a + b * best + margin * sd < kth


def merge_due(rows: int, largest: int, *, share: float) -> bool:
    """Whether a `vector_codes` partition of `rows` rows whose largest part holds `largest`
    is merged into one part: its rows outside that part pass `share` of its rows."""
    return rows > 0 and rows - largest > share * rows


# -- the recall check ------------------------------------------------------------------------


def sampled(request_id: str, share: float, salt: bytes) -> bool:
    """Whether the search of `request_id` is sampled for the recall check: its hash keyed
    by `salt` falls in the lowest `share` of the hash space. Every slice of a sampled search
    is sampled, and a caller who picks its request id cannot pick to be sampled."""
    digest = hashlib.blake2b(request_id.encode(), key=salt, digest_size=8).digest()
    return int.from_bytes(digest, "big") < share * 2**64


def kth_score(scores: Iterable[float], depth: int = RESCORE_DEPTH) -> float | None:
    """The `depth`th best of a search's rescored `scores`, None for fewer."""
    best = sorted(scores, reverse=True)
    return best[depth - 1] if len(best) >= depth else None


def recall_counts(
    truth: Sequence[tuple[Key, float]],
    found: Collection[Key],
    kth: float | None,
    depth: int = RESCORE_DEPTH,
) -> tuple[int, int]:
    """Of a slice's exact top `depth` (`truth`, best first), the rows the search's top
    `depth` should have held, those scoring at least its `depth`th rescored score `kth`
    (all of them where it rescored fewer), and how many of those it rescored (`found`). A
    row another slice's better rows keep out of the search's top is not counted, so a
    slice's share of a search over many slices is judged by what that search needed."""
    wanted = [key for key, score in truth[:depth] if kth is None or score >= kth]
    return len(wanted), sum(key in found for key in wanted)


@dataclass(frozen=True)
class RecallWindow:
    """A slice's recall counts under one model since its last training or raise."""

    org_id: int
    ns_id: int
    org: str
    namespace: str
    model: str
    samples: int
    # The results the samples' searches should have held, and those they held.
    wanted: int
    hits: int
    # The probes the samples read, summed.
    probes: int
    # The lists of the model's newest complete generation, 0 for none.
    lists: int


def raised_probes(w: RecallWindow, *, floor: float, min_samples: int, growth: float) -> int | None:
    """The probes a slice is raised to: its samples' mean probes times `growth`, rounded
    up and at most its lists, once its window holds `min_samples` samples whose recall@10
    is below `floor`; None otherwise. A slice whose samples probed every list is not
    raised: more probes cannot find more there."""
    if w.samples < min_samples or not w.wanted or w.hits >= floor * w.wanted:
        return None
    if w.probes >= w.samples * w.lists:
        return None
    return min(w.lists, math.ceil(w.probes / w.samples * growth))


__all__ = [
    "COARSE",
    "COMPLETE",
    "FINE",
    "GENERATIONS",
    "GENERATION_SHIFT",
    "LISTS_PER_GENERATION",
    "RESCORE_DEPTH",
    "UNTRAINED",
    "UNTRAINED_LIST",
    "Candidate",
    "Centres",
    "ChunkVector",
    "Generation",
    "GenerationLike",
    "Key",
    "RecallWindow",
    "Rescored",
    "Slice",
    "SliceStats",
    "Trained",
    "add_rows",
    "assign",
    "by_code",
    "centres_of",
    "coarse_centres",
    "coarse_count",
    "due",
    "generation_of",
    "group_of",
    "groups_before",
    "kth_score",
    "list_id",
    "lists_for",
    "merge_due",
    "miscoded",
    "newer",
    "newest_complete",
    "newest_lists",
    "newest_of",
    "next_generation",
    "plan",
    "probes",
    "quantized",
    "raised_probes",
    "recall_counts",
    "recoded",
    "rescoring_done",
    "sampled",
    "shard_keep",
    "train",
    "training",
    "unit_means",
]
