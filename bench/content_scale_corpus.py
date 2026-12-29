"""The content scale ladder's corpus (`bench/content_scale.py`): synthetic documents for
content namespaces, and the draws the ladder's measurements read. Pure: no I/O.

A document belongs to one of `topics` topics, drawn with a Zipf skew. Its centre is its
topic's centre moved by `doc_spread`, and each of its chunks is the document's centre moved
by `chunk_spread`, every vector a unit vector of `dims` dimensions. A chunk's text is
`words` words of `bench/documents_scale.py`'s Zipf vocabulary with its topic's word among
them, so the lexical leg and the vector leg find the same topics. Each document is drawn
from a generator seeded by (seed, its index), so a stream cut into batches of any size gives
the same documents, and the corpus at a size is the first documents of the one at a larger
size: the sizes are nested, as the real vectors' random prefixes are. Queries are drawn the
same way from a stream of their own: each is a chunk of a document that is not in the
corpus.

The generator's four parameters are calibrated on the real vectors' sizes below the
held-out size (`calibrate`); `content_scale_fit.generator_check` then decides whether its
figures at the held-out size count as evidence.

A namespace's documents are dealt into access groups (`Layout`): a fixed number of groups,
or one group a `PER_GROUP` documents. A reader of share f is granted whole groups until the
rows it reads are within `SHARE_TOLERANCE` of f of the namespace's (`grant`). A slice is a
namespace's rows on one shard; the slice sampler (`sample_slices`) draws slices by size and
by age, each read at every readable share.
"""

from __future__ import annotations

import functools
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from bench.documents_scale import VOCABULARY, word

# The streams a generator is seeded by, beside the corpus's seed.
_TOPIC, _DOCUMENT, _QUERY = 1, 2, 3
INT8_LEVELS = 127  # as content_vectors.int8_of
QUERY_WORDS = 6
# Readable shares the ladder measures at, and the queries each slice draw is read with.
SHARES = (1.0, 0.3, 0.1, 0.03, 0.01, 0.001)
SLICE_QUERIES = 400
# A share draw grants groups until the rows it reads are this close to f, as a fraction of
# f, in at most GRANT_ATTEMPTS orders; and its mean's standard error stays under SE_MAX with
# at least MIN_DRAWS draws a share.
SHARE_TOLERANCE = 0.05
GRANT_ATTEMPTS = 100
SE_MAX = 0.08
MIN_DRAWS = 4
PER_GROUP = 10  # documents a group, in the proportional layout


@dataclass(frozen=True)
class Spec:
    """The generator: its seed, width, topics and their skew, the two spreads, the mean
    chunks a document and the words a chunk."""

    seed: int = 0
    dims: int = 1024
    topics: int = 4096
    zipf: float = 1.0
    doc_spread: float = 0.6
    chunk_spread: float = 0.4
    chunks_mean: float = 8.6
    words: int = 230


@dataclass(frozen=True)
class Document:
    index: int
    topic: int
    vectors: np.ndarray  # float32, one unit row a chunk
    texts: tuple[str, ...]

    @property
    def uri(self) -> str:
        return f"ladder://doc/{self.index}"


@dataclass(frozen=True)
class Query:
    index: int
    topic: int
    vector: np.ndarray  # float32 unit
    text: str


def unit(rows: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(rows, axis=-1, keepdims=True)
    out: np.ndarray = (rows / np.where(norms == 0, 1, norms)).astype(np.float32)
    return out


def int8_rows(rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Each row as a vector of record, as `content_vectors.int8_of` makes one: int8 values
    and a float32 scale, the largest magnitude over 127."""
    x = np.asarray(rows, dtype=np.float32)
    scales = (np.abs(x).max(axis=1) / np.float32(INT8_LEVELS)).astype(np.float32)
    safe = np.where(scales == 0, np.float32(1), scales)
    values = np.clip(np.rint(x / safe[:, None]), -INT8_LEVELS, INT8_LEVELS).astype(np.int8)
    values[scales == 0] = 0
    return values, scales


@functools.lru_cache(maxsize=4)
def _topic_table(seed: int, topics: int, dims: int, zipf: float) -> tuple[np.ndarray, np.ndarray]:
    """The topics' unit centres and the cumulative weights their draw inverts."""
    centres = unit(np.random.default_rng([seed, _TOPIC]).standard_normal((topics, dims)))
    weights = 1.0 / np.arange(1, topics + 1, dtype=np.float64) ** zipf
    return centres, np.cumsum(weights / weights.sum())


def _topic(spec: Spec, rng: np.random.Generator) -> tuple[int, np.ndarray]:
    centres, cumulative = _topic_table(spec.seed, spec.topics, spec.dims, spec.zipf)
    t = min(int(np.searchsorted(cumulative, rng.random())), spec.topics - 1)
    return t, centres[t]


def _moved(rng: np.random.Generator, centre: np.ndarray, spread: float, count: int) -> np.ndarray:
    """`count` unit rows, each `centre` plus Gaussian noise of norm about `spread`."""
    noise = rng.standard_normal((count, centre.shape[0])) * (spread / math.sqrt(centre.shape[0]))
    return unit(centre[None, :] + noise)


def topic_word(t: int) -> str:
    return "topic" + word(t)


def _words(rng: np.random.Generator, n: int) -> list[str]:
    ranks = np.floor((VOCABULARY + 1) ** rng.random(n)).astype(np.int64) - 1
    return [word(int(r)) for r in ranks]


def _drawn(spec: Spec, index: int) -> tuple[np.random.Generator, int, np.ndarray]:
    """Document `index`'s stream, topic and chunk vectors, drawn before its texts."""
    rng = np.random.default_rng([spec.seed, _DOCUMENT, index])
    t, centre = _topic(spec, rng)
    doc_centre = _moved(rng, centre, spec.doc_spread, 1)[0]
    chunks = 1 + int(rng.poisson(spec.chunks_mean - 1))
    return rng, t, _moved(rng, doc_centre, spec.chunk_spread, chunks)


def document_vectors(spec: Spec, index: int) -> np.ndarray:
    """Document `index`'s chunk vectors alone, as `document` draws them: the vector leg's
    rig reads no text."""
    return _drawn(spec, index)[2]


def document(spec: Spec, index: int) -> Document:
    """Document `index` of the corpus: the same whatever batch it is drawn in."""
    rng, t, vectors = _drawn(spec, index)
    chunks = len(vectors)
    texts = []
    for _ in range(chunks):
        body = _words(rng, spec.words)
        body[int(rng.integers(0, len(body)))] = topic_word(t)
        texts.append(" ".join(body))
    return Document(index, t, vectors, tuple(texts))


def documents(spec: Spec, start: int, count: int) -> Iterator[Document]:
    for d in range(start, start + count):
        yield document(spec, d)


def batches(spec: Spec, total: int, batch_documents: int) -> Iterator[list[Document]]:
    """The first `total` documents in batches of `batch_documents`, the last one shorter:
    the loader holds one batch of vectors at a time."""
    if batch_documents < 1:
        raise ValueError("a batch holds a document")
    for start in range(0, total, batch_documents):
        yield list(documents(spec, start, min(batch_documents, total - start)))


def query(spec: Spec, index: int) -> Query:
    rng = np.random.default_rng([spec.seed, _QUERY, index])
    t, centre = _topic(spec, rng)
    doc_centre = _moved(rng, centre, spec.doc_spread, 1)[0]
    vector = _moved(rng, doc_centre, spec.chunk_spread, 1)[0]
    text = " ".join([topic_word(t), *_words(rng, QUERY_WORDS - 1)])
    return Query(index, t, vector, text)


def queries(spec: Spec, count: int) -> list[Query]:
    return [query(spec, q) for q in range(count)]


# --- calibration --------------------------------------------------------------------------
Measure = Callable[[Spec, float], Mapping[str, float]]


def calibrate(
    measure: Measure,
    real: Mapping[float, Mapping[str, float]],
    grid: Sequence[Spec],
    held_out: float,
) -> tuple[Spec, list[float]]:
    """The spec of `grid` whose figures, measured at each real size below `held_out`, are
    nearest the real ones (least squares of their logs), and the sizes it was calibrated
    on. The held-out size is never read: the generator is then judged on predicting it."""
    sizes = sorted(n for n in real if n < held_out)
    if not sizes:
        raise ValueError(f"no real size below the held-out {held_out:g}")
    if not grid:
        raise ValueError("an empty grid")

    def loss(spec: Spec) -> float:
        total = 0.0
        for n in sizes:
            got = measure(spec, n)
            for name, value in real[n].items():
                total += (math.log(got[name]) - math.log(value)) ** 2
        return total

    return min(grid, key=loss), sizes


# --- access groups and share draws --------------------------------------------------------
LayoutKind = Literal["fixed", "proportional"]


@dataclass(frozen=True)
class Layout:
    """How a namespace's `documents` are dealt into groups: `fixed`, `groups` of them, as
    the rigs dealt them; `proportional`, one group a `PER_GROUP` documents."""

    kind: LayoutKind
    documents: int
    fixed_groups: int = 4096

    @property
    def groups(self) -> int:
        if self.kind == "fixed":
            return min(self.fixed_groups, self.documents)
        return max(1, -(-self.documents // PER_GROUP))

    def group_of(self, d: int) -> int:
        """Document `d`'s group: a 64-bit mix of its index, so documents are dealt as at
        random, none of a group's is a run written together, and a group's spread over every
        namespace (the loader deals documents by index modulo the namespaces)."""
        return _mix(d) % self.groups


_MASK = (1 << 64) - 1


def _mix(x: int) -> int:
    """SplitMix64's output function of `x`."""
    x = (x + 0x9E3779B97F4A7C15) & _MASK
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & _MASK
    return x ^ (x >> 31)


def group_rows(layout: Layout, chunks: Sequence[int]) -> dict[int, int]:
    """Each group's chunk rows, from each document's chunk count."""
    out: dict[int, int] = {}
    for d, n in enumerate(chunks):
        g = layout.group_of(d)
        out[g] = out.get(g, 0) + n
    return out


def grant(
    rows: Mapping[int, int],
    f: float,
    rng: np.random.Generator,
    tolerance: float = SHARE_TOLERANCE,
    attempts: int = GRANT_ATTEMPTS,
) -> list[int] | None:
    """Groups, in a random order, granted until the rows they hold are within `tolerance`
    of `f` of all rows: a group that would carry the share past it is skipped, and an order
    that never reaches it is drawn again, up to `attempts` orders. None when none does."""
    total = sum(rows.values())
    lo, hi = f * total * (1 - tolerance), f * total * (1 + tolerance)
    for _ in range(attempts):
        granted, held = [], 0
        for g in rng.permutation(sorted(rows)):
            n = rows[int(g)]
            if held + n > hi:
                continue
            granted.append(int(g))
            held += n
            if held >= lo:
                return sorted(granted)
    return None


def draws_for(cv: float) -> int:
    """The share draws a point needs for its mean's standard error to stay under `SE_MAX`
    at a spread of `cv` between draws, at least `MIN_DRAWS`."""
    return max(MIN_DRAWS, math.ceil((cv / SE_MAX) ** 2))


# --- slices -------------------------------------------------------------------------------
Age = Literal["new", "merged"]


@dataclass(frozen=True)
class Slice:
    """A namespace's code rows on one shard, and how many sit in parts written since its
    partition's last merge."""

    namespace: str
    shard: int
    rows: int
    unmerged_rows: int

    @property
    def age(self) -> Age:
        return "new" if 2 * self.unmerged_rows >= self.rows else "merged"

    @property
    def decade(self) -> int:
        return int(math.floor(math.log10(max(self.rows, 1))))


@dataclass(frozen=True)
class SliceDraw:
    slice: Slice
    share: float


def sample_slices(
    slices: Sequence[Slice],
    per_cell: int,
    rng: np.random.Generator,
    shares: Sequence[float] = SHARES,
) -> list[SliceDraw]:
    """Up to `per_cell` slices from each (size decade, age) cell, each read at every share
    of `shares`: the draws the IVF path's sampled recall is measured on."""
    cells: dict[tuple[int, Age], list[Slice]] = {}
    for s in slices:
        cells.setdefault((s.decade, s.age), []).append(s)
    out: list[SliceDraw] = []
    for key in sorted(cells):
        found = cells[key]
        picked = rng.choice(len(found), size=min(per_cell, len(found)), replace=False)
        for i in sorted(int(x) for x in picked):
            out.extend(SliceDraw(found[i], f) for f in shares)
    return out


def recall_interval(
    per_query: Sequence[float], resamples: int = 2000, seed: int = 0
) -> tuple[float, float, float]:
    """The mean recall@10 over a draw's queries and its 95% interval from a bootstrap over
    them."""
    values = np.asarray(per_query, dtype=np.float64)
    if not len(values):
        raise ValueError("a draw is read with queries")
    rng = np.random.default_rng(seed)
    means = values[rng.integers(0, len(values), (resamples, len(values)))].mean(axis=1)
    lo, hi = np.quantile(means, [0.025, 0.975])
    return float(values.mean()), float(lo), float(hi)
