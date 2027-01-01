"""The postings, pairs and term counts of a content namespace, as a writer's batch, a
restore and the cutover copy build them
(docs/architecture/content-shards.md#postings-and-term-counts), and the lexical leg's plan
from a scope's term statistics (docs/architecture/content-shards.md#the-lexical-leg).

A posting's level depends on its own chunk alone, so it never changes after the write. Each
chunk with a term also has a posting of `CORPUS_TERM`, which carries its length into the
corpus row, so every `term_df` row, the corpus row among them, is a count of postings. A
pair is a posting of two adjacent terms, with no corpus row and no count in `term_df`.

Pure: no I/O."""

from __future__ import annotations

import bisect
import dataclasses
import hashlib
import itertools
import math
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

import numpy as np
import numpy.typing as npt

from server.core import bm25
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.hidden_text import HELD, ChunkMark

# The term of a namespace's corpus row in `term_df` and of each chunk's corpus posting;
# `term_id` never returns it.
CORPUS_TERM = 0
# The tables of a chunk's postings, of its words and of its kept-term pairs, which share a
# key: keyed by term, they carry no insert time, so a move copies them by ranges of their
# key and replays their logged rows, and they name a document by `doc_key8`.
POSTING_TABLES = ("postings", "pair_postings")
# Impact levels of a term's postings, 10 bits, 0 the heaviest.
# not a setting: stored levels use it
LEVELS = 1024
# The chunk length, in words, a posting's level weight is computed at, in place of the
# namespace's average, which changes.
# not a setting: stored levels use it
REFERENCE_LENGTH = 200
# The values of a posting's document key, the first 8 bytes of the 16-byte key.
_KEY_SPACE = 1 << 64
# The largest values the posting columns hold.
_TERM_COUNT_MAX = (1 << 16) - 1  # not a setting: the column is UInt16


def words(text: str) -> list[str]:
    """Every word of `text` as the cell's BM25 splits it, short ones included."""
    out: list[str] = []
    buf: list[str] = []
    for ch in (text or "").lower():
        if bm25.is_separator(ch):
            if buf:
                out.append("".join(buf))
                buf.clear()
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def is_term(word: str) -> bool:
    return bm25.MIN_TERM_LEN <= len(word.encode()) <= TERM_MAX_BYTES


def kept_pairs(found: Iterable[str]) -> list[tuple[str, str]]:
    """The kept-term pairs of the words `found`, in order: each two adjacent terms once the
    words that are no term are dropped."""
    return list(itertools.pairwise(w for w in found if is_term(w)))


def pair_text(first: str, second: str) -> str:
    """A pair's text, whose `term_id` is its id: its terms joined by one space, which no
    word holds, so no pair's id is a word's."""
    return f"{first} {second}"


def term_id(token: str) -> int:
    """The 64-bit id of a term: the first 8 bytes of BLAKE2b over its UTF-8, big-endian;
    never `CORPUS_TERM`."""
    return int.from_bytes(hashlib.blake2b(token.encode()).digest()[:8], "big") or 1


def passage_id(passage_sha256: str) -> int:
    """A hidden passage's id as content shards store it: the first 8 bytes of the cell's
    SHA-256 of the passage (hex), big-endian; 0 for none."""
    return int.from_bytes(bytes.fromhex(passage_sha256)[:8], "big") if passage_sha256 else 0


def weight(term_count: int, chunk_length: int) -> float:
    """BM25's term-frequency weight of a posting at `REFERENCE_LENGTH`: from 0 to k1 + 1."""
    return bm25.term(float(term_count), 1.0, dl=chunk_length, avgdl=REFERENCE_LENGTH)


def level(term_count: int, chunk_length: int) -> int:
    """A posting's impact level: `LEVELS` - 1 less its weight quantized to `LEVELS` even
    steps of the weight's range, so ascending order is heaviest first."""
    step = int(weight(term_count, chunk_length) * LEVELS / (bm25.K1 + 1.0))
    return LEVELS - 1 - min(LEVELS - 1, step)


def doc_key8(doc_key: bytes) -> int:
    """A posting's document key: the first 8 bytes of the version's 16-byte key, read
    big-endian, so integer order is the keys' byte order."""
    return int.from_bytes(doc_key[:8], "big")


def full_keys(key8: int) -> tuple[bytes, bytes]:
    """The first and last 16-byte document keys that start with posting key `key8`: the
    range a table keyed by the full key reads for a posting's document."""
    prefix = key8.to_bytes(8, "big")
    return prefix + bytes(8), prefix + b"\xff" * 8


@dataclass(frozen=True)
class Chunk:
    """A chunk of a version: its index, its text and context, and its hidden mark as the
    cell computes it from the original's spans with no passage shown
    (`hidden_text.chunk_marks`); a passage a person shows later is a head change and
    rewrites no posting."""

    index: int
    content: str
    context: str = ""
    mark: ChunkMark = ChunkMark()


class Posting(NamedTuple):
    """A `postings` or `pair_postings` row, its fields named as the tables' columns."""

    org_id: int
    ns_id: int
    term: int
    level: int
    doc_key8: int
    content_version: int
    chunk: int
    term_count: int
    chunk_length: int
    group_index: int
    hidden: int
    hidden_passage: int


class TermCount(NamedTuple):
    """A `term_df` row, its fields named as the table's columns."""

    org_id: int
    ns_id: int
    term: int
    level: int
    chunks: int
    postings: int


def posting_rows(
    *,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
    group_index: int,
    chunks: Iterable[Chunk],
) -> tuple[list[Posting], list[Posting]]:
    """The `postings` and the `pair_postings` rows of one version's chunks under its access
    group's index, the version's 16-byte `doc_key` cut to its posting key.

    A posting is a distinct term, and each chunk that has a term also has a `CORPUS_TERM`
    posting, at level 0 with a count of 0. A pair row is a distinct pair of adjacent terms,
    context then text, with the words that are no term dropped first; its id is the
    `term_id` of its two terms joined by one space, which no word holds, so no pair's id is
    a word's, and no corpus row goes with it. A row's level comes from its count in the
    chunk and the chunk's length. A chunk that holds a held value's placeholder writes
    neither, as the cell never embeds or indexes it, and so does one with no text."""
    key = doc_key8(doc_key)
    postings: list[Posting] = []
    pairs: list[Posting] = []
    for c in chunks:
        if c.mark.reason == HELD or not c.content:
            continue
        every = [*words(c.context), *words(c.content)]
        terms = [w for w in every if is_term(w)]
        if not terms:
            continue
        length = len(every)
        hidden, passage = int(c.mark.hidden), passage_id(c.mark.passage)
        adjacent = [pair_text(a, b) for a, b in itertools.pairwise(terms)]
        for out, counted in (
            (postings, [(CORPUS_TERM, 0, 0), *_counted(terms, length)]),
            (pairs, _counted(adjacent, length)),
        ):
            out.extend(
                Posting(
                    org_id,
                    ns_id,
                    term,
                    lv,
                    key,
                    content_version,
                    c.index,
                    count,
                    length,
                    group_index,
                    hidden,
                    passage,
                )
                for term, lv, count in counted
            )
    return postings, pairs


def _counted(tokens: list[str], length: int) -> list[tuple[int, int, int]]:
    """Each distinct token of a chunk of `length` words as its id, its level and its count,
    capped at the column's largest."""
    return [
        (term_id(token), level(n, length), min(n, _TERM_COUNT_MAX))
        for token, n in Counter(tokens).items()
    ]


def term_counts(rows: Iterable[Posting], *, chunk_sign: int, posting_sign: int) -> list[TermCount]:
    """The `term_df` deltas of one version's postings, a row a (term, level).

    `chunk_sign`: +1 when the version starts counting (a new version of a namespace-wide
    document with no label restriction, or a document that a head change moves into that
    set), -1 when it stops counting (it ends, or a head change moves it out), 0 when it
    counts neither before nor after (a mirrored, access-listed or labelled document). Only
    chunks with `hidden = 0` count. The corpus row moves with the chunks: its `postings`
    holds their summed length.

    `posting_sign`: +1 for a new version's postings, -1 for an ended version's, 0 for a head
    change that keeps them, under a new group index too."""
    chunks: Counter[tuple[int, int]] = Counter()
    found: Counter[tuple[int, int]] = Counter()
    org_id = ns_id = 0
    for p in rows:
        org_id, ns_id, key = p.org_id, p.ns_id, (p.term, p.level)
        chunks[key] += not p.hidden
        if p.term != CORPUS_TERM:
            found[key] += 1
        elif not p.hidden:
            found[key] += p.chunk_length
    out = []
    for key in chunks:
        sign = chunk_sign if key[0] == CORPUS_TERM else posting_sign
        out.append(TermCount(org_id, ns_id, *key, chunk_sign * chunks[key], sign * found[key]))
    return [r for r in out if r.chunks or r.postings]


def dedup_token(
    org_id: int, ns_id: int, doc_key: bytes, content_version: int, operation: str
) -> str:
    """The insert deduplication token of one `term_df` delta: a retry of the same delta
    within the table's deduplication window adds nothing. The table has one partition, so
    the token names the namespace. `operation` names what the batch does to the version and
    the head version that does it, so a later change of the same version (a restore after a
    deletion) is a new token."""
    return f"term_df:{org_id}:{ns_id}:{doc_key.hex()}:{content_version}:{operation}"


# -- statistics ---------------------------------------------------------------------------


Crossings = tuple[tuple[int, float, float], ...]


@dataclass(frozen=True)
class TermStats:
    """A term's counts in a slice (a namespace's rows on one shard) or summed over a
    namespace's slices: its counted chunks over every level (its document frequency), and
    its crossings, best level first: (level, postings in the levels before it, postings in
    it) for each level where the running count of postings reaches a power of two, and for
    the last level. A slice's counts are whole numbers, read from its `term_df`; a
    namespace's are its slices' estimates summed (`merged`). A term keeps at most 65 levels,
    however many hold postings."""

    chunks: int
    crossings: Crossings


def term_stats(chunks: int, crossings: Iterable[Sequence[Any]]) -> TermStats:
    """A `TermStats` from a statistics row's `chunks` and `crossings`."""
    return TermStats(int(chunks), tuple((int(lv), b, n) for lv, b, n in crossings))


def through(crossings: Crossings, level: int) -> float:
    """The postings at `level` or before it, estimated from `crossings`: exact at each
    kept level and just before it, and between two kept levels log-linear from the count
    at the first to the count just before the second, which differ by less than twice."""
    if not crossings or level < crossings[0][0]:
        return 0.0
    i = bisect.bisect_right(crossings, level, key=lambda c: c[0]) - 1
    lv, before, n = crossings[i]
    upto = before + n
    if lv == level or i == len(crossings) - 1:
        return float(upto)
    following, ahead, _ = crossings[i + 1]
    end = following - 1
    if level >= end:
        return float(ahead)
    return float(upto * (ahead / upto) ** ((level - lv) / (end - lv)))


_LEVEL_AXIS = np.arange(LEVELS, dtype=np.float64)


def _dense(crossings: Crossings) -> npt.NDArray[np.float64]:
    """`through` at every level."""
    xs: list[int] = []
    ys: list[float] = []
    for lv, before, n in crossings:
        if before > 0 and (not xs or xs[-1] < lv - 1):
            xs.append(lv - 1)
            ys.append(before)
        xs.append(lv)
        ys.append(before + n)
    out = np.exp(np.interp(_LEVEL_AXIS, xs, np.log(ys)))
    out[: crossings[0][0]] = 0.0
    return out


def _power(counts: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """The power of two each count has reached, -1 for a count below 1."""
    return np.floor(np.log2(np.maximum(counts, 0.5)))


def merged(slices: Sequence[TermStats]) -> TermStats:
    """A term's counts summed over slices, a namespace's on its shards: the chunks added,
    and the crossings of the slices' estimates (`through`) summed at every level, so the
    namespace reads its term from one curve. A slice's negative chunk count, a delta not yet
    corrected, adds nothing."""
    chunks = sum(max(s.chunks, 0) for s in slices)
    held = [s for s in slices if s.crossings]
    if not held:
        return TermStats(chunks, ())
    if len(held) == 1:
        return TermStats(chunks, held[0].crossings)
    total = np.zeros(LEVELS)
    for s in held:
        total += _dense(s.crossings)
    before = np.concatenate(([0.0], total[:-1]))
    levels = np.flatnonzero(total > before)
    kept = {int(lv) for lv in levels[_power(total[levels]) > _power(before[levels])]}
    kept.add(int(levels[-1]))
    return TermStats(
        chunks,
        tuple((lv, float(before[lv]), float(total[lv] - before[lv])) for lv in sorted(kept)),
    )


@dataclass(frozen=True)
class ScopeStats:
    """A search scope's statistics: the corpus rows' counted chunks and their summed length,
    summed over its slices; each term asked of it, by namespace, summed over the
    namespace's slices (`merged`), in each namespace a slice of which holds it; the scope's
    namespaces; and each of its slices, (namespace, shard), with the slice's counted
    chunks."""

    chunks: int
    length: int
    terms: Mapping[int, Mapping[int, TermStats]]
    namespaces: tuple[int, ...]
    slices: Mapping[tuple[int, int], int]


@dataclass(frozen=True)
class Summed:
    """BM25's corpus statistics of the namespaces a search reads: N, the average chunk
    length and each query term's IDF."""

    n: int
    avgdl: float
    idfs: Mapping[int, float]


def chunks_of(scope: ScopeStats, term: int) -> int:
    """The scope's counted chunks that hold `term`: its document frequency."""
    return sum(s.chunks for s in scope.terms.get(term, {}).values())


def summed(scope: ScopeStats, terms: Sequence[int]) -> Summed:
    """The scope's statistics as the cell sums each namespace's (`bm25.lexical_stats`).
    Each namespace counts only its namespace-wide documents' visible chunks, so the sum
    depends on no document a reader of those namespaces cannot see."""
    n = max(scope.chunks, 0)
    avgdl = max(scope.length, 0) / n if n else 0.0
    return Summed(n, avgdl, {t: bm25.idf(chunks_of(scope, t), n) for t in terms})


# -- the lexical leg's read ---------------------------------------------------------------


def widening(share: float | None, *, below: float, most: float) -> float:
    """How many times the leg's read a narrow reader reads: 1 at a readable share of at
    least `below`, `below / share` under it, at most `most`. A share that could not be
    estimated widens to the most."""
    if share is None or share <= 0:
        return most
    return 1.0 if share >= below else min(below / share, most)


@dataclass(frozen=True)
class TermRead:
    """One query term's read in one namespace, on every shard that holds the namespace:
    with a `level`, the term's postings there at levels before it and, at it, those whose
    posting key is below `key`; with a `limit`, at most that many of its best on each shard,
    in (level, key) order; with neither, all of them."""

    ns_id: int
    term: int
    level: int | None = None
    key: int = 0
    limit: int | None = None


def term_read(ns_id: int, term: int, stats: TermStats, target: float) -> TermRead:
    """The read of about `target` postings of a term whose counts in namespace `ns_id` are
    `stats`, which hold postings: the first level τ at which the estimated running count
    reaches `target`, and the share q of τ's postings that the postings before τ leave to
    read, as the posting key `floor(q·2^64)`; a q of one reads all of τ, as the levels
    before τ + 1. Posting keys are uniform hashes, so every slice of the namespace reads a q
    share of its postings at τ, and the shards' reads together are the namespace's best
    postings in (level, key) order (docs/architecture/content-shards.md#the-lexical-leg). A
    list of at most `target` postings is read whole, what was written since the counts
    too."""
    crossings = stats.crossings
    last, before, n = crossings[-1]
    if before + n <= target:
        return TermRead(ns_id, term)
    lo, hi = crossings[0][0], last
    while lo < hi:
        mid = (lo + hi) // 2
        if through(crossings, mid) >= target:
            hi = mid
        else:
            lo = mid + 1
    above = through(crossings, lo - 1)
    key = int((target - above) / (through(crossings, lo) - above) * _KEY_SPACE)
    if key >= _KEY_SPACE:
        return TermRead(ns_id, term, lo + 1)
    return TermRead(ns_id, term, lo, key)


class QueryPair(NamedTuple):
    """A pair of adjacent terms of a query, as `pair_postings` holds it: its id and the ids
    of its two terms."""

    term: int
    first: int
    second: int


class PairRead(NamedTuple):
    """One query pair's read in one namespace: its best `limit` rows of `pair_postings` on
    each shard that holds the namespace, in (level, key) order."""

    ns_id: int
    term: int
    limit: int


@dataclass(frozen=True)
class LexicalPlan:
    """What the planner sends the shards of a scope: the scope's BM25 statistics of the
    query's words, the read of each word and each pair the leg draws candidates from in each
    namespace, the IDF of each pair's rarer word, and on each shard each pair's counted
    chunks of the namespaces there that read it, against which the pair read whole on the
    shard is weighed (`content_search.lexical_sql`). Beside them: the words it reads, rarest
    first, and their reads at their own targets, before the pair reads take a share of them;
    how many words a statement's limits dropped and the limit that bound first, `ast` or one
    the search measures on the statement it builds, '' for none, and for words left out by
    its caller (`plan(only=...)`, `unpaired`) until the caller names it; and the shards sent
    none: those whose vector leg alone passes `STATEMENT_NODES`, and, once the plan reads a
    word, those that cannot hold the lexical leg beside it."""

    summed: Summed
    reads: tuple[TermRead, ...]
    pair_reads: tuple[PairRead, ...]
    rarer_idfs: Mapping[int, float]
    pair_chunks: Mapping[int, Mapping[int, int]]
    kept: tuple[int, ...] = ()
    word_reads: tuple[TermRead, ...] = ()
    dropped: int = 0
    bound: str = ""
    lost: frozenset[int] = frozenset()

    @property
    def cut(self) -> frozenset[int]:
        """The namespaces whose read of a term stops at a boundary: their list of it runs
        past the target."""
        return frozenset(r.ns_id for r in self.reads if r.level is not None)


def unpaired(plan: LexicalPlan, words: Collection[int]) -> LexicalPlan:
    """`plan` reading those of its words in `words` alone, each at its own target, and no
    pair: the others count as dropped, the limit that did it the caller's to name."""
    kept = tuple(t for t in plan.kept if t in words)
    chosen = set(kept)
    return dataclasses.replace(
        plan,
        reads=tuple(r for r in plan.word_reads if r.term in chosen),
        pair_reads=(),
        rarer_idfs={},
        pair_chunks={},
        kept=kept,
        dropped=plan.dropped + len(plan.kept) - len(kept),
    )


# -- the candidate statement's syntax tree ------------------------------------------------

# The nodes a shard's candidate statement's syntax tree may hold: 90% of ClickHouse's
# default `max_ast_elements`, 50,000. The search measures the statement's other limits on
# the statement it builds (`content_search.statement_sizes`).
# not a setting: the server's default sets it
STATEMENT_NODES = 45_000
# What each part of a shard's candidate statement adds to its syntax tree, its nodes as
# ClickHouse 26.9's EXPLAIN AST counts them once its values are bound, each measured at its
# widest and rounded up: the statement of one model's vector leg with the keys a shard owns
# of a namespace spread over shards, and each namespace's bitmap and its arms there, more
# for one whose bitmap subtracts a withheld source; the lexical leg with the glossary's
# scoring, which a plan that reads no word leaves out, and each namespace's arm in it; a
# range of cut reads, and more for one that several namespaces share; a condition of the
# words read whole in one set of namespaces; the branch of reads to a limit and its arm for
# each of their namespaces; the pair reads' branch and each scan.
# not a setting: the statement's syntax sets them, and the grid tests pin them
_VECTOR = 1_040
_VECTOR_NAMESPACE = 89
_WITHHOLDING = 40
_LEXICAL = 520
_LEXICAL_NAMESPACE = 11
_RUN = 50
_SHARED_RUN = 36
_GROUP = 16
_LIMITED = 125  # not a setting: the statement's syntax sets it
_LIMITED_NAMESPACE = 11  # not a setting: the statement's syntax sets it
_PAIRS = 290
_PAIR = 63


@dataclass(frozen=True)
class _Statement:
    """A shard's candidate statement as the plan counts its syntax tree (`nodes`): its
    namespaces, how many of them subtract a withheld source, and what its words' reads add:
    the words cut there and their cut reads, the sets of namespaces a word is read whole in,
    and the namespaces a word is read to a limit in."""

    namespaces: frozenset[int]
    withholding: int
    cut_terms: int = 0
    cut_reads: int = 0
    groups: frozenset[frozenset[int]] = frozenset()
    limited: frozenset[int] = frozenset()

    def grown(self, reads: Iterable[TermRead]) -> _Statement:
        """The statement with one word's `reads` too, those of other namespaces left out."""
        whole: set[int] = set()
        limited: set[int] = set()
        cut = 0
        for r in reads:
            if r.ns_id not in self.namespaces:
                continue
            if r.limit is not None:
                limited.add(r.ns_id)
            elif r.level is None:
                whole.add(r.ns_id)
            else:
                cut += 1
        return dataclasses.replace(
            self,
            cut_terms=self.cut_terms + (cut > 0),
            cut_reads=self.cut_reads + cut,
            groups=(self.groups | {frozenset(whole)}) if whole else self.groups,
            limited=self.limited | limited,
        )

    def vector(self) -> int:
        """The nodes of the statement's syntax tree when the plan reads no word: its vector
        leg alone (`content_search.candidate_sql`)."""
        return _VECTOR + _VECTOR_NAMESPACE * len(self.namespaces) + _WITHHOLDING * self.withholding

    def nodes(self, ranges: int, pairs: int = 0) -> int:
        """The nodes of the statement's syntax tree with its lexical leg, which each shard's
        statement holds once the plan reads a word, its cut reads in at most `ranges` ranges
        (`content_search._runs`) and `pairs` pair reads."""
        runs = max(self.cut_terms, min(ranges, self.cut_reads))
        # As many ranges as can hold two reads or more count as shared.
        n = (
            self.vector()
            + _LEXICAL
            + _LEXICAL_NAMESPACE * len(self.namespaces)
            + _RUN * runs
            + _SHARED_RUN * min(runs, self.cut_reads - runs)
            + _GROUP * len(self.groups)
        )
        if self.limited:
            n += _LIMITED + _LIMITED_NAMESPACE * len(self.limited)
        if pairs:
            n += _PAIRS + _PAIR * pairs
        return n

    def pairs(self, reads: Iterable[PairRead]) -> int:
        """How many of the pair `reads` the statement holds."""
        return sum(1 for p in reads if p.ns_id in self.namespaces)


def _statements(
    scope: ScopeStats, withholding: Collection[int], reads: Iterable[TermRead] = ()
) -> dict[int, _Statement]:
    """Each shard's candidate statement of `scope` with `reads`, by shard: its namespaces,
    of which those of `withholding` subtract a withheld source."""
    held: dict[int, set[int]] = {}
    for ns, shard in scope.slices:
        held.setdefault(shard, set()).add(ns)
    out = {
        shard: _Statement(frozenset(found), sum(1 for ns in found if ns in withholding))
        for shard, found in sorted(held.items())
    }
    for shard, mine in _by_shard(_shards_of(scope), reads).items():
        by_term: dict[int, list[TermRead]] = {}
        for r in mine:
            by_term.setdefault(r.term, []).append(r)
        for found in by_term.values():
            out[shard] = out[shard].grown(found)
    return out


def _shards_of(scope: ScopeStats) -> dict[int, list[int]]:
    """The shards that hold each namespace of `scope`, by namespace."""
    out: dict[int, list[int]] = {}
    for ns, shard in scope.slices:
        out.setdefault(ns, []).append(shard)
    return out


def _by_shard(
    shards: Mapping[int, Sequence[int]], reads: Iterable[TermRead]
) -> dict[int, list[TermRead]]:
    """`reads` by each shard that holds their namespace (`shards`, by namespace)."""
    out: dict[int, list[TermRead]] = {}
    for r in reads:
        for shard in shards.get(r.ns_id, ()):
            out.setdefault(shard, []).append(r)
    return out


def statement_nodes(
    scope: ScopeStats,
    reads: Sequence[TermRead],
    pair_reads: Sequence[PairRead],
    *,
    ranges: int,
    withholding: Collection[int],
) -> dict[int, int]:
    """The nodes the plan counts in each shard's candidate statement of `scope` with `reads`
    and `pair_reads`, its cut reads in at most `ranges` ranges and the namespaces of
    `withholding` subtracting a withheld source, by shard: its vector leg alone with no read
    (`_Statement.nodes`)."""
    found = _statements(scope, withholding, reads)
    if not reads:
        return {s: st.vector() for s, st in found.items()}
    return {s: st.nodes(ranges, st.pairs(pair_reads)) for s, st in found.items()}


def plan(
    scope: ScopeStats,
    terms: Sequence[int],
    shares: Mapping[int, float],
    *,
    budget: int,
    margin: float,
    cap: float,
    widen_below: float,
    widen_max: float,
    cut_ranges: int,
    withholding: Collection[int],
    query_pairs: Sequence[QueryPair] = (),
    max_pair_reads: int = 0,
    only: Collection[int] | None = None,
) -> LexicalPlan:
    """The leg's plan over `scope` for the query's `terms`, for a reader of `shares[ns]` of
    each namespace `ns` (missing: not estimated). A term in more than `cap` of the scope's
    counted chunks draws no candidates, though its IDF stays in the statistics. Each other
    term is read in each namespace of the scope to `margin` × `budget` postings, widened for
    a narrow reader of the namespace (`widening`), at that namespace's own boundary
    (`term_read`): a namespace's read depends on its own counts and share alone. In a
    namespace whose statistics hold no postings of the term, written since its slices' last
    refresh or in none of them, the term is read to that many postings on each shard.

    The terms are read rarest first, the query's order between equals, while each shard's
    statement stays within `STATEMENT_NODES`
    (docs/architecture/content-shards.md#the-statements-size), its cut reads in at most
    `cut_ranges` ranges and the namespaces of `withholding` subtracting a withheld source: a
    term that would pass it is dropped as a term past `cap` is, and the commoner ones are
    still tried. So is each term not in `only`, when given: those the statement's other
    limits left out (`content_search._fitted`), whose limit the caller names (`bound`). A
    shard whose vector leg alone passes the budget is lost, and so is one whose statement
    cannot hold the lexical leg with no term read, once the plan reads a term; with no other
    shard, it reads none. A namespace where a term's read is cut shares its target with the
    `query_pairs` it reads, at most `max_pair_reads` reads in a shard's statement and fewer
    when its terms leave less room (`_paired`,
    docs/architecture/content-shards.md#the-lexical-leg)."""
    terms = list(dict.fromkeys(terms))
    drawn = [t for t in terms if scope.chunks <= 0 or chunks_of(scope, t) <= cap * scope.chunks]
    targets = {
        ns: margin * budget * widening(shares.get(ns), below=widen_below, most=widen_max)
        for ns in scope.namespaces
    }
    words = summed(scope, terms)
    statements = _statements(scope, withholding)
    # A shard whose vector leg alone passes the budget stays past it whatever the plan drops.
    lost = frozenset(s for s, st in statements.items() if st.vector() > STATEMENT_NODES)
    # One whose vector leg fits but not beside the lexical leg bounds no word: it is lost
    # once the plan reads one, and with no other shard the plan reads none.
    crowded = {
        s
        for s, st in statements.items()
        if s not in lost and st.nodes(cut_ranges) > STATEMENT_NODES
    }
    statements = {s: st for s, st in statements.items() if s not in lost | crowded}
    any_holds = bool(statements) or not crowded
    shards = _shards_of(scope)
    admitted: dict[int, list[TermRead]] = {}
    bound = ""
    for t in sorted(drawn, key=lambda t: chunks_of(scope, t)):
        if only is not None and t not in only:
            continue
        reads = [_word_read(scope, ns, t, targets[ns]) for ns in targets]
        held = _by_shard(shards, reads)
        grown = {s: st.grown(held.get(s, ())) for s, st in statements.items()}
        if any_holds and all(st.nodes(cut_ranges) <= STATEMENT_NODES for st in grown.values()):
            statements, admitted[t] = grown, reads
        else:
            bound = "ast"
    if admitted:
        lost |= crowded
    # The reads in the query's order; `admitted` holds the words rarest first.
    word_reads = [r for t in drawn if t in admitted for r in admitted[t]]
    # Each pair's words' document frequencies, the rarer first.
    dfs = {
        p.term: sorted((chunks_of(scope, p.first), chunks_of(scope, p.second))) for p in query_pairs
    }
    # The pairs whose rarer word is rarest first, then whose commoner word is, in query
    # order between equals.
    ranked = sorted({p.term: p for p in query_pairs}.values(), key=lambda p: dfs[p.term])
    taken: dict[int, int] = {}
    final: list[TermRead] = word_reads
    pair_reads: tuple[PairRead, ...] = ()
    # The pair reads take the room the words leave, as many as the fullest statement has
    # room for, and fewer when the words' smaller targets there cut more of their reads.
    room = _pair_room(statements.values(), cut_ranges)
    for most in range(min(max_pair_reads, room), 0, -1):
        paired = _paired(scope, word_reads, len(ranked), most)
        if not paired:
            break
        reads, pairs = _with_pairs(scope, word_reads, paired, targets, len(admitted), ranked)
        found = _statements(scope, withholding, reads)
        nodes = [found[s].nodes(cut_ranges, found[s].pairs(pairs)) for s in statements]
        if all(n <= STATEMENT_NODES for n in nodes):
            taken, final, pair_reads = paired, reads, pairs
            break
    # Each namespace reads a prefix of the ranked pairs: the longest holds every pair read.
    read_pairs = ranked[: max(taken.values(), default=0)]
    rarer = {p.term: bm25.idf(dfs[p.term][0], words.n) for p in read_pairs}
    # On each shard, each pair's counted chunks of the namespaces there that read it: a pair
    # read whole weighs its count against them.
    chunks: dict[int, Counter[int]] = {}
    for (ns, shard), counted in scope.slices.items():
        for p in ranked[: taken.get(ns, 0)]:
            chunks.setdefault(shard, Counter())[p.term] += counted
    return LexicalPlan(
        words,
        tuple(final),
        pair_reads,
        rarer,
        chunks,
        kept=tuple(admitted),
        word_reads=tuple(word_reads),
        dropped=len(drawn) - len(admitted),
        bound=bound,
        lost=lost,
    )


def _pair_room(statements: Iterable[_Statement], ranges: int) -> int:
    """The pair reads every one of `statements` has room for beside its words' reads, their
    cut reads in at most `ranges` ranges."""
    room = [(STATEMENT_NODES - st.nodes(ranges) - _PAIRS) // _PAIR for st in statements]
    return max(min(room, default=0), 0)


def _with_pairs(
    scope: ScopeStats,
    reads: Sequence[TermRead],
    taken: Mapping[int, int],
    targets: Mapping[int, float],
    words: int,
    ranked: Sequence[QueryPair],
) -> tuple[list[TermRead], tuple[PairRead, ...]]:
    """The words' `reads` and the pair reads when each namespace of `taken` reads its first
    `taken[ns]` of the `ranked` pairs: there every target, a word's or a pair's, is `words`
    / (`words` + the pairs) of the words' own, so the targets sum to the words' alone."""
    shared = {ns: targets[ns] * words / (words + k) for ns, k in taken.items()}
    out = [
        r if r.ns_id not in taken else _word_read(scope, r.ns_id, r.term, shared[r.ns_id])
        for r in reads
    ]
    # A pair read's limit holds on each shard, so each takes its share of the target.
    spread = Counter(ns for ns, _ in scope.slices)
    pair_reads = tuple(
        PairRead(ns, p.term, math.ceil(shared[ns] / spread[ns]))
        for ns, k in taken.items()
        for p in ranked[:k]
    )
    return out, pair_reads


def _word_read(scope: ScopeStats, ns_id: int, term: int, target: float) -> TermRead:
    """The read of `term` in namespace `ns_id` to about `target` postings: at its boundary
    there (`term_read`), or, with no postings of it in the statistics, to a limit of that
    many on each shard."""
    stats = scope.terms.get(term, {}).get(ns_id)
    if stats is None or not stats.crossings:
        return TermRead(ns_id, term, limit=math.ceil(target))
    return term_read(ns_id, term, stats, target)


def _paired(scope: ScopeStats, reads: Sequence[TermRead], count: int, cap: int) -> dict[int, int]:
    """How many of the query's `count` pairs each namespace reads, at most `cap` reads in
    the statement of each shard that holds it. Pairs recover the chunks a cut read of a
    word misses, so they go to the namespaces whose `reads` of the words are cut: the most
    cut reads first, then the most counted chunks, each all its pairs or as many as the
    fullest of its shards has room for. A namespace whose words are read whole reads none."""
    cut = Counter(r.ns_id for r in reads if r.level is not None)
    shards: dict[int, list[int]] = {}
    rows: Counter[int] = Counter()
    for (ns, shard), counted in scope.slices.items():
        shards.setdefault(ns, []).append(shard)
        rows[ns] += counted
    room = dict.fromkeys((s for _, s in scope.slices), cap)
    taken: dict[int, int] = {}
    for ns in sorted(cut, key=lambda ns: (-cut[ns], -rows[ns], ns)):
        held = shards.get(ns, [])
        k = min([count, *(room[s] for s in held)]) if held else 0
        if k > 0:
            taken[ns] = k
            for s in held:
                room[s] -= k
    return taken


class Hit(NamedTuple):
    """A row of the lexical leg: a chunk version, named by its posting key (`doc_key8`), its
    content version and its chunk, under one access-group index, with its BM25 score over
    the terms read, and whether the glossary leg's names alone found it (`named`)."""

    ns_id: int
    doc_key8: int
    content_version: int
    chunk: int
    group_index: int
    hidden: int
    hidden_passage: int
    score: float
    named: int = 0


# -- the daily recount --------------------------------------------------------------------

LAST_TERM = (1 << 64) - 1


class RecountStep(NamedTuple):
    """One step of a namespace's recount: the terms `lo` to `hi` but its heavy terms, read
    in one statement, and each heavy term with the number of document-key slices it is read
    in."""

    lo: int
    hi: int
    heavy: tuple[tuple[int, int], ...]


def recount_steps(
    postings: int, heavy: Mapping[int, int], range_postings: int, start: int, end: int
) -> list[RecountStep]:
    """A namespace's recount of the terms `start` to `end`. The term space is cut into even
    ranges, as many as `range_postings` goes into the `postings` no heavy term holds: term
    ids are uniform hashes, so a range holds about that many. A heavy term, one with more
    postings than `range_postings` (`heavy`: term -> its postings), joins the step whose
    range holds it, read in as many document-key slices as `range_postings` goes into its
    postings."""
    light = postings - sum(n for t, n in heavy.items() if t != CORPUS_TERM)
    parts = max(1, math.ceil(max(light, 0) / range_postings))
    width = -(-(LAST_TERM + 1) // parts)
    steps: list[RecountStep] = []
    lo = start
    while lo <= end:
        hi = min((lo // width + 1) * width - 1, end)
        held = sorted((t, math.ceil(n / range_postings)) for t, n in heavy.items() if lo <= t <= hi)
        steps.append(RecountStep(lo, hi, tuple(held)))
        lo = hi + 1
    return steps


def key_slices(n: int) -> list[tuple[int, int]]:
    """The posting-key space cut into `n` even slices, each as its first and last key."""
    bounds = [i * _KEY_SPACE // n for i in range(n + 1)]
    return [(a, b - 1) for a, b in itertools.pairwise(bounds)]


__all__ = [
    "CORPUS_TERM",
    "LAST_TERM",
    "LEVELS",
    "POSTING_TABLES",
    "REFERENCE_LENGTH",
    "STATEMENT_NODES",
    "Chunk",
    "Crossings",
    "Hit",
    "LexicalPlan",
    "PairRead",
    "Posting",
    "QueryPair",
    "RecountStep",
    "ScopeStats",
    "Summed",
    "TermCount",
    "TermRead",
    "TermStats",
    "chunks_of",
    "dedup_token",
    "doc_key8",
    "full_keys",
    "is_term",
    "kept_pairs",
    "key_slices",
    "level",
    "merged",
    "pair_text",
    "passage_id",
    "plan",
    "posting_rows",
    "recount_steps",
    "statement_nodes",
    "summed",
    "term_counts",
    "term_id",
    "term_read",
    "term_stats",
    "through",
    "unpaired",
    "widening",
    "words",
]
