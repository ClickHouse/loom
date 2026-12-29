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
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import numpy as np

from server.core.vectors.index import ivf
from server.knowledge.domain.content_batch import WITHDRAWN, StoredHead, version_of
from server.knowledge.domain.content_vectors import int8_of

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


def newest_complete(found: Iterable[Generation], model: str) -> Generation | None:
    """The generation of `model`'s space a batch assigns against and a search reads: the
    newest complete one, None for none. An incomplete one is never read."""
    best: Generation | None = None
    for g in found:
        if g.model != model or not g.complete:
            continue
        if best is None or newer(g.generation, best.generation):
            best = g
    return best


def training(found: Iterable[Generation], model: str) -> Generation | None:
    """The generation of `model`'s space a training builds, which a batch codes into beside
    the newest complete one: the newest incomplete one newer than it, None for none. A
    stopped training's generation counts until the next training deletes it."""
    found = list(found)
    done = newest_complete(found, model)
    best: Generation | None = None
    for g in found:
        if g.model != model or g.complete:
            continue
        if done is not None and not newer(g.generation, done.generation):
            continue
        if best is None or newer(g.generation, best.generation):
            best = g
    return best


def next_generation(done: Generation | None) -> int:
    """The generation a training builds after `done`, the newest complete one. Generation 0
    is the untrained slice's, whose one list is `UNTRAINED_LIST`, so a training never builds
    it: trained generations run from 1 to 255, then wrap to 1."""
    return 1 if done is None else done.generation % (GENERATIONS - 1) + 1


def due(
    rows: int,
    done: Generation | None,
    *,
    exhaustive_rows: int,
    growth: float,
    probes_raised: bool,
) -> bool:
    """Whether a slice whose current generation holds `rows` code rows trains: one with no
    complete generation once it passes `exhaustive_rows`; a trained one once it holds
    `growth` times the rows its generation was trained on, which keeps its rows per list
    within that many times the trained size, or once the recall check raised its probes."""
    if done is None:
        return rows > exhaustive_rows
    return probes_raised or rows >= growth * max(done.rows, 1)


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


__all__ = [
    "COARSE",
    "COMPLETE",
    "FINE",
    "GENERATIONS",
    "GENERATION_SHIFT",
    "LISTS_PER_GENERATION",
    "UNTRAINED",
    "UNTRAINED_LIST",
    "Centres",
    "ChunkVector",
    "Generation",
    "Trained",
    "add_rows",
    "assign",
    "centres_of",
    "coarse_centres",
    "coarse_count",
    "due",
    "generation_of",
    "group_of",
    "groups_before",
    "list_id",
    "lists_for",
    "miscoded",
    "newer",
    "newest_complete",
    "next_generation",
    "quantized",
    "recoded",
    "train",
    "training",
    "unit_means",
]
