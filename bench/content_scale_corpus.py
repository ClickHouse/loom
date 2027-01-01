"""The content scale ladder's corpus (`bench/content_scale.py`): synthetic documents for
content namespaces, and the draws the ladder's measurements read. Pure: no I/O.

A document belongs to one of `topics` topics, drawn with a Zipf skew. Its centre is its
topic's centre moved by `doc_spread`, and each of its chunks is the document's centre moved
by `chunk_spread`, every vector a unit vector of `dims` dimensions. A chunk's text is
`words` words of `bench/documents_scale.py`'s Zipf vocabulary with its topic's word among
them, so the lexical leg and the vector leg find the same topics. Each document is drawn
from a generator seeded by (seed, its index), so a stream cut into batches of any size gives
the same documents, and the corpus at a size is the first documents of the one at a larger
size: the sizes are nested, as the real vectors' random prefixes are.

Queries are drawn from a stream of their own. With no `query_anchors`, a query is a chunk
of a document that is not in the corpus: its true top 10 is a near-tie among one topic's
chunks. With M anchors, it is drawn apart from the documents: M distinct documents among
those the first `ANCHOR_ROWS` chunks hold whole, so every size the rig measures holds them,
their centres summed and the unit sum moved by `query_spread`, with its anchors' topic
words in its text, so the lexical leg finds the same documents.

The generator's topics, spreads and query model are calibrated on the real vectors' sizes
below the held-out size (`calibrate`, over the grid `rig` gives it);
`content_scale_fit.generator_check` then decides whether its figures at the held-out size
count as evidence.

The corpus's documents are dealt (`Layout`): one in `WIDE_EVERY` is namespace-wide, which
every reader of its namespace reads and the term statistics count, and the rest go into a
fixed number of access groups, as the rigs dealt them, or one a `PER_GROUP` documents
(`proportional_layout`), each document's group drawn from its index, or from its directory
(`directory_layout`), so a directory's documents share a group as a team's files do. A
generated document's directory is its topic. A reader of share f reads the namespace-wide
documents and is granted whole groups until the rows it reads are within `SHARE_TOLERANCE`
of f of the namespaces' (`grant`).
"""

from __future__ import annotations

import functools
import hashlib
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

import numpy as np

from bench.documents_scale import VOCABULARY, word

# The streams a generator is seeded by, beside the corpus's seed.
_TOPIC, _DOCUMENT, _QUERY = 1, 2, 3
INT8_LEVELS = 127  # as content_vectors.int8_of
QUERY_WORDS = 6
# A query's anchors are among the documents the first ANCHOR_ROWS chunks hold whole: the
# smallest real size the rig calibrates at (content_scale.REAL_SIZES).
ANCHOR_ROWS = 22_703
# A share draw grants groups until the rows it reads are this close to f, as a fraction of
# f, in at most GRANT_ATTEMPTS orders.
SHARE_TOLERANCE = 0.05
GRANT_ATTEMPTS = 100
# One document in WIDE_EVERY is namespace-wide: half the narrowest share the ladder reads at
# (0.001), so every reader holds them and still has groups to grant, and the term
# statistics, which count namespace-wide documents alone, are not empty.
WIDE_EVERY = 2000
PER_GROUP = 10  # documents a group, in the proportional layout


@dataclass(frozen=True)
class Spec:
    """The generator: its seed, width, topics and their skew, the two spreads, the mean
    chunks a document, the words a chunk, and its queries' anchors and spread (none: a
    query is a chunk of a new document)."""

    seed: int = 0
    dims: int = 1024
    topics: int = 4096
    zipf: float = 1.0
    doc_spread: float = 0.6
    chunk_spread: float = 0.4
    chunks_mean: float = 8.6
    words: int = 230
    query_anchors: int = 0
    query_spread: float = 0.0


@dataclass(frozen=True)
class Document:
    index: int
    topic: int
    vectors: np.ndarray  # float32, one unit row a chunk
    texts: tuple[str, ...]
    contexts: tuple[str, ...] = ()  # each chunk's context; none for the generator's
    # The directory a directory layout deals it by: a real text's path's parent, a generated
    # document's topic. None where its source names none.
    directory: str | None = None

    @property
    def uri(self) -> str:
        return uri_of(self.index)


def uri_of(index: int) -> str:
    """Document `index`'s address, known without drawing it."""
    return f"ladder://doc/{index}"


@dataclass(frozen=True)
class Query:
    index: int
    topic: int  # its first anchor's, with anchors
    vector: np.ndarray  # float32 unit
    text: str
    anchors: tuple[int, ...] = ()  # the documents it was drawn from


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


@functools.cache
def _vocabulary() -> list[str]:
    return [word(i) for i in range(VOCABULARY)]


def _words(rng: np.random.Generator, n: int) -> list[str]:
    ranks = np.floor((VOCABULARY + 1) ** rng.random(n)).astype(np.int64) - 1
    vocabulary = _vocabulary()
    return [vocabulary[r] for r in ranks.tolist()]


class _Head(NamedTuple):
    """What a document draws before its chunks, and the stream that draws them."""

    rng: np.random.Generator
    topic: int
    centre: np.ndarray
    chunks: int


def _head(spec: Spec, index: int) -> _Head:
    """Document `index`'s stream, topic, centre and chunk count, drawn before its chunks."""
    rng = np.random.default_rng([spec.seed, _DOCUMENT, index])
    t, centre = _topic(spec, rng)
    doc_centre = _moved(rng, centre, spec.doc_spread, 1)[0]
    return _Head(rng, t, doc_centre, 1 + int(rng.poisson(spec.chunks_mean - 1)))


def _drawn(spec: Spec, index: int) -> tuple[np.random.Generator, int, np.ndarray]:
    """Document `index`'s stream, topic and chunk vectors, drawn before its texts."""
    rng, t, doc_centre, chunks = _head(spec, index)
    return rng, t, _moved(rng, doc_centre, spec.chunk_spread, chunks)


def document_vectors(spec: Spec, index: int) -> np.ndarray:
    """Document `index`'s chunk vectors alone, as `document` draws them: the vector leg's
    rig reads no text."""
    return _drawn(spec, index)[2]


def document_shape(spec: Spec, index: int) -> tuple[int, int]:
    """Document `index`'s topic and chunk count, as `document` draws them, with no chunk
    vector drawn."""
    head = _head(spec, index)
    return head.topic, head.chunks


def document(spec: Spec, index: int) -> Document:
    """Document `index` of the corpus: the same whatever batch it is drawn in."""
    rng, t, vectors = _drawn(spec, index)
    chunks = len(vectors)
    texts = []
    for _ in range(chunks):
        body = _words(rng, spec.words)
        body[int(rng.integers(0, len(body)))] = topic_word(t)
        texts.append(" ".join(body))
    return Document(index, t, vectors, tuple(texts), directory=str(t))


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


@functools.lru_cache(maxsize=16)
def _anchor_documents(seed: int, dims: int, chunks_mean: float, rows: int) -> int:
    """How many documents the first `rows` chunks hold whole. A document's chunk count reads
    no other field of its spec, so every spec that shares these shares the answer."""
    spec = Spec(seed=seed, dims=dims, chunks_mean=chunks_mean)
    held, d = 0, 0
    while True:
        held += _head(spec, d).chunks
        if held > rows:
            return d
        d += 1


def query(spec: Spec, index: int) -> Query:
    rng = np.random.default_rng([spec.seed, _QUERY, index])
    if not spec.query_anchors:
        t, centre = _topic(spec, rng)
        doc_centre = _moved(rng, centre, spec.doc_spread, 1)[0]
        vector = _moved(rng, doc_centre, spec.chunk_spread, 1)[0]
        text = " ".join([topic_word(t), *_words(rng, QUERY_WORDS - 1)])
        return Query(index, t, vector, text)
    pool = _anchor_documents(spec.seed, spec.dims, spec.chunks_mean, ANCHOR_ROWS)
    if spec.query_anchors > pool:
        raise ValueError(f"{spec.query_anchors} anchors among {pool} documents")
    anchors = [int(d) for d in rng.choice(pool, size=spec.query_anchors, replace=False)]
    heads = [_head(spec, d) for d in anchors]
    total = unit(np.sum([head.centre for head in heads], axis=0))
    vector = _moved(rng, total, spec.query_spread, 1)[0]
    words = list(dict.fromkeys(topic_word(head.topic) for head in heads))
    text = " ".join([*words, *_words(rng, max(0, QUERY_WORDS - len(words)))])
    return Query(index, heads[0].topic, vector, text, tuple(anchors))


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
    on. The held-out size is never read: the generator is then judged on predicting it.

    A spec's sizes are measured smallest first, and a spec is dropped once its loss so far
    passes the best whole loss: a sum of squares only grows, so the pick is the grid's
    exact minimum, the first of equal ones."""
    sizes = sorted(n for n in real if n < held_out)
    if not sizes:
        raise ValueError(f"no real size below the held-out {held_out:g}")
    if not grid:
        raise ValueError("an empty grid")
    best, best_loss = grid[0], math.inf
    for spec in grid:
        total = 0.0
        for n in sizes:
            got = measure(spec, n)
            total += sum((math.log(got[k]) - math.log(v)) ** 2 for k, v in real[n].items())
            if total > best_loss:
                break
        if total < best_loss:
            best, best_loss = spec, total
    return best, sizes


# --- access groups and share draws --------------------------------------------------------
@dataclass(frozen=True)
class Layout:
    """How the corpus's `documents` are dealt: one in `wide_every` namespace-wide, the rest
    into `fixed_groups` access groups (fewer when there are fewer documents), by their
    index or, `by_directory`, by their directory."""

    documents: int
    fixed_groups: int = 4096
    wide_every: int = WIDE_EVERY
    by_directory: bool = False

    @property
    def groups(self) -> int:
        return min(self.fixed_groups, self.documents)

    def group_of(self, d: int, directory: str | None = None) -> int | None:
        """Document `d`'s group, None for a namespace-wide one: a 64-bit mix of its index,
        so documents are dealt as at random, none of a group's is a run written together,
        and a group spreads over every namespace. Its high half picks the namespace-wide
        documents and its low half the group, so the two are independent. By directory,
        the index still picks the namespace-wide documents, so both deals hold the same
        ones, and a digest of `directory` picks the group, so a directory's documents share
        it. ValueError for a document with no directory."""
        mixed = _mix(d)
        if (mixed >> 32) % self.wide_every == 0:
            return None
        if not self.by_directory:
            return mixed % self.groups
        if directory is None:
            raise ValueError(f"document {d} names no directory to be dealt by")
        return _digest(directory) % self.groups


def proportional_layout(documents: int) -> Layout:
    """`documents` dealt into one group a `PER_GROUP` of them, as rung H1's last namespace
    deals them."""
    return Layout(documents, fixed_groups=max(1, -(-documents // PER_GROUP)))


def directory_layout(documents: int) -> Layout:
    """`documents` dealt by directory into as many groups as `proportional_layout` deals
    them into."""
    return Layout(documents, fixed_groups=proportional_layout(documents).groups, by_directory=True)


_MASK = (1 << 64) - 1


def _digest(directory: str) -> int:
    """A digest of `directory` the same in every process, as Python's `hash` is not."""
    return int.from_bytes(hashlib.blake2b(directory.encode(), digest_size=8).digest(), "big")


def _mix(x: int) -> int:
    """SplitMix64's output function of `x`."""
    x = (x + 0x9E3779B97F4A7C15) & _MASK
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & _MASK
    return x ^ (x >> 31)


def group_rows(layout: Layout, chunks: Sequence[int]) -> tuple[dict[int, int], int]:
    """Each group's chunk rows, and the namespace-wide documents' rows, from each
    document's chunk count."""
    groups: dict[int, int] = {}
    wide = 0
    for d, n in enumerate(chunks):
        g = layout.group_of(d)
        if g is None:
            wide += n
        else:
            groups[g] = groups.get(g, 0) + n
    return groups, wide


def grant(
    rows: Mapping[int, int],
    f: float,
    rng: np.random.Generator,
    *,
    held: int = 0,
    tolerance: float = SHARE_TOLERANCE,
    attempts: int = GRANT_ATTEMPTS,
) -> list[int] | None:
    """Groups, in a random order, granted to a reader who already reads `held` rows (the
    namespace-wide ones) until the rows it reads are within `tolerance` of `f` of all rows:
    a group that would carry the share past it is skipped, and an order that never reaches
    it is drawn again, up to `attempts` orders. None when none does."""
    total = sum(rows.values()) + held
    lo, hi = f * total * (1 - tolerance), f * total * (1 + tolerance)
    if held > hi:
        return None
    if held >= lo:
        return []
    for _ in range(attempts):
        granted, read = [], held
        for g in rng.permutation(sorted(rows)):
            n = rows[int(g)]
            if read + n > hi:
                continue
            granted.append(int(g))
            read += n
            if read >= lo:
                return sorted(granted)
    return None
