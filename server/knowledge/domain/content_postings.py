"""The postings and term counts of a content namespace, as a writer's batch, a restore and a
move's rebuild build them (docs/architecture/content-shards.md#postings-and-term-counts).

A posting's level depends on its own chunk alone, so it never changes after the write. Each
chunk with a term also has a posting of `CORPUS_TERM`, which carries its length into the
corpus row, so every `term_df` row, the corpus row among them, is a count of postings.

Pure: no I/O."""

from __future__ import annotations

import hashlib
import itertools
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.core import bm25
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.hidden_text import HELD, ChunkMark

# The term of a namespace's corpus row in `term_df` and of each chunk's corpus posting;
# `term_id` never returns it.
CORPUS_TERM = 0
# Impact levels of a term's postings, 10 bits, 0 the heaviest.
# not a setting: stored levels use it
LEVELS = 1024
# The chunk length, in words, a posting's level weight is computed at, in place of the
# namespace's average, which changes.
# not a setting: stored levels use it
REFERENCE_LENGTH = 200
# The share of a level's postings the cut-off reads past what the remaining read needs:
# document keys are uniform, so the cut-off leaves about that many, and the margin covers
# the spread.
CUTOFF_MARGIN = 1.25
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
    """A `postings` row, its fields named as the table's columns."""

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


def postings(
    *,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
    group_index: int,
    chunks: Iterable[Chunk],
) -> list[Posting]:
    """The postings of one version's chunks under its access group's index, the version's
    16-byte `doc_key` cut to its posting key: a posting a distinct term, and a `CORPUS_TERM`
    posting, at level 0 with a count of 0, for each chunk that has a term. A chunk that
    holds a held value's placeholder writes none, as the cell never embeds or indexes it,
    and so does one with no text."""
    key = doc_key8(doc_key)
    rows: list[Posting] = []
    for c in chunks:
        if c.mark.reason == HELD or not c.content:
            continue
        found = [*words(c.context), *words(c.content)]
        length = len(found)
        counts = Counter(w for w in found if is_term(w))
        if not counts:
            continue
        hidden, passage = int(c.mark.hidden), passage_id(c.mark.passage)
        terms = [(CORPUS_TERM, 0, 0)] + [
            (term_id(token), level(n, length), min(n, _TERM_COUNT_MAX))
            for token, n in counts.items()
        ]
        for term, lv, count in terms:
            rows.append(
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
            )
    return rows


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


@dataclass(frozen=True)
class TermStats:
    """A term's counts in one namespace: its counted chunks over every level (its document
    frequency), and its crossings, best level first: (level, postings in the levels before
    it, postings in it) for each level where the running count of postings reaches a power
    of two, and for the last level. Only levels whose count is above 0 hold postings. A term
    keeps at most 65 levels, however many hold postings."""

    chunks: int
    crossings: tuple[tuple[int, int, int], ...]


@dataclass(frozen=True)
class NamespaceStats:
    """A namespace's corpus row and the terms asked of it. A term it does not hold is
    absent."""

    chunks: int
    length: int
    terms: Mapping[int, TermStats]


def namespace_stats(rows: Iterable[Mapping[str, Any]]) -> dict[int, NamespaceStats]:
    """The statistics of each namespace from `term_df`'s rows summed a (namespace, term):
    ns_id, term, chunks, postings and crossings."""
    corpus: dict[int, tuple[int, int]] = {}
    terms: dict[int, dict[int, TermStats]] = {}
    for r in rows:
        ns, term = int(r["ns_id"]), int(r["term"])
        if term == CORPUS_TERM:
            corpus[ns] = (int(r["chunks"]), int(r["postings"]))
            continue
        crossings = tuple((int(lv), int(before), int(n)) for lv, before, n in r["crossings"])
        terms.setdefault(ns, {})[term] = TermStats(int(r["chunks"]), crossings)
    return {
        ns: NamespaceStats(*corpus.get(ns, (0, 0)), terms.get(ns, {}))
        for ns in corpus.keys() | terms.keys()
    }


@dataclass(frozen=True)
class Summed:
    """BM25's corpus statistics summed over the namespaces a search reads: N, the average
    chunk length and each query term's IDF."""

    n: int
    avgdl: float
    idfs: Mapping[int, float]


def summed(stats: Iterable[NamespaceStats], terms: Sequence[int]) -> Summed:
    """The namespaces' statistics summed, as the cell sums each namespace's
    (`bm25.lexical_stats`). Each namespace counts only its namespace-wide documents' visible
    chunks, so the sum depends on no document a reader of those namespaces cannot see."""
    held = list(stats)
    n = sum(max(s.chunks, 0) for s in held)
    length = sum(max(s.length, 0) for s in held)
    df = {t: sum(max(s.terms[t].chunks, 0) for s in held if t in s.terms) for t in terms}
    return Summed(n, length / n if n else 0.0, {t: bm25.idf(df[t], n) for t in terms})


# -- the lexical leg's read ---------------------------------------------------------------


def widening(share: float | None, *, below: float, most: float) -> float:
    """How many times the leg's read a narrow reader reads: 1 at a readable share of at
    least `below`, `below / share` under it, at most `most`. A share that could not be
    estimated widens to the most."""
    if share is None or share <= 0:
        return most
    return 1.0 if share >= below else min(below / share, most)


@dataclass(frozen=True)
class TermRange:
    """One (namespace, term)'s key range: levels 0 to `last_level`, and in that level the
    posting keys up to `cutoff` (inclusive), or all of them when None."""

    ns_id: int
    term: int
    last_level: int
    cutoff: int | None


def _key_at(share: float) -> int:
    """The posting key at `share` of the key space."""
    return min(int(share * _KEY_SPACE), _KEY_SPACE - 1)


def term_range(
    ns_id: int, term: int, crossings: Sequence[tuple[int, int, int]], read: int
) -> TermRange | None:
    """The range that reads about `read` postings of `term` (`read` at least 1) from its
    `TermStats.crossings`, at the first kept level where the running count reaches `read`.
    When the levels before it hold fewer, the range reads them and, in this level, up to the
    cut-off the rest needs, a quarter more as margin. When they hold `read` or more, the
    count reached `read` in a level not kept, and the range reads every level before this
    one: the count at the kept level before was below `read`, and no power of two lies
    between it and the count before this level, so that is fewer than twice `read`. A term
    with fewer postings reads them all; one with none reads nothing (None). Stale counts
    change only what the range reads."""
    for lv, before, n in crossings:
        if before + n < read:
            continue
        if before >= read:
            return TermRange(ns_id, term, lv - 1, None)
        share = (read - before) * CUTOFF_MARGIN / n
        return TermRange(ns_id, term, lv, None if share >= 1 else _key_at(share))
    return TermRange(ns_id, term, crossings[-1][0], None) if crossings else None


def ranges(
    stats: Mapping[int, NamespaceStats],
    terms: Sequence[int],
    shares: Mapping[int, float | None],
    *,
    per_term: int,
    widen_below: float,
    widen_max: float,
) -> list[TermRange]:
    """Each (namespace, term) range of a search over `stats`' namespaces, its read widened
    by the namespace's readable share in `shares` (None or missing: not estimated)."""
    out: list[TermRange] = []
    for ns, found in sorted(stats.items()):
        read = per_term * widening(shares.get(ns), below=widen_below, most=widen_max)
        for t in dict.fromkeys(terms):
            held = found.terms.get(t)
            r = term_range(ns, t, held.crossings, math.ceil(read)) if held else None
            if r is not None:
                out.append(r)
    return out


class Hit(NamedTuple):
    """A row of the lexical leg: a chunk version, named by its posting key (`doc_key8`), its
    content version and its chunk, under one access-group index, with its BM25 score over
    the terms read."""

    ns_id: int
    doc_key8: int
    content_version: int
    chunk: int
    group_index: int
    hidden: int
    hidden_passage: int
    score: float


def one_per_chunk(hits: Iterable[Hit]) -> list[Hit]:
    """The leg's rows with one per chunk version, the first of each, in order. Between a
    permission change and the deletion of the old group's postings a chunk holds postings
    under both indexes, and a caller who reads both groups gets its row twice with one
    score; the page's head check then refuses a row whose group is not the head's."""
    seen: set[tuple[int, int, int, int]] = set()
    out: list[Hit] = []
    for h in hits:
        key = (h.ns_id, h.doc_key8, h.content_version, h.chunk)
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out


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
    "CUTOFF_MARGIN",
    "LAST_TERM",
    "LEVELS",
    "REFERENCE_LENGTH",
    "Chunk",
    "Hit",
    "NamespaceStats",
    "Posting",
    "RecountStep",
    "Summed",
    "TermCount",
    "TermRange",
    "TermStats",
    "dedup_token",
    "doc_key8",
    "full_keys",
    "is_term",
    "key_slices",
    "level",
    "namespace_stats",
    "one_per_chunk",
    "passage_id",
    "postings",
    "ranges",
    "recount_steps",
    "summed",
    "term_counts",
    "term_id",
    "term_range",
    "widening",
    "words",
]
