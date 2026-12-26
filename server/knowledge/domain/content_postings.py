"""The postings and term counts of a content namespace
(docs/architecture/content-shards.md).

A content shard keeps, for each chunk version of a document, one `postings` row a distinct
term: the term's 64-bit id, its impact bucket, the document key, content version and chunk,
the term's count in the chunk and the chunk's length, the version's access-group index and
the chunk's `hidden` flag and passage. `term_df` keeps, per (term, bucket), two signed
counts: `chunks`, the chunks of namespace-wide documents with `hidden = 0` that hold the
term, which BM25 sums over a term's buckets for its document frequency; and `postings`,
every posting, which only sizes the lexical leg's read and never enters a score. The term
`CORPUS_TERM` is the namespace's corpus row: its `chunks` counts the counted chunks and its
`postings` holds their summed length, so N and the average length come from the same rows.

A term is a word of the chunk as the cell's postings split it (`loom.chunk_terms`):
lower-cased runs between ASCII whitespace and punctuation, of `bm25.MIN_TERM_LEN` to
`chunk_terms.TERM_MAX_BYTES` bytes. A chunk's length counts every word of its context and
text, as the cell's `doc_len` does, and a chunk with no text has no postings. A posting's
bucket is its BM25 term-frequency weight at a fixed reference length, from its own chunk
alone, so it never changes after the write; bucket 0 weighs most.

The lexical leg reads, for each (namespace, term), the postings from the term's best bucket
down to the bucket where `term_df`'s posting counts reach the read's size, and inside that
bucket up to a document-key cut-off: document keys are uniform hashes, so a cut-off at the
share of the key space the remaining postings need, a quarter more as margin, leaves about
that many (`term_range`). A caller who reads a share f of a namespace below `widen_below`
reads `widen_below / f` times as many, at most `widen_max` times.

Pure: no I/O."""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from server.core import bm25
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.hidden_text import HELD, ChunkMark

# The term of a namespace's corpus row in `term_df`; `term_id` never returns it.
CORPUS_TERM = 0
# Impact buckets of a term's postings, 0 the best. not a setting: stored buckets use it
BUCKETS = 16
# The chunk length, in words, a posting's bucket weight is computed at, in place of the
# namespace's average, which changes. not a setting: stored buckets use it
REFERENCE_LENGTH = 200
# The share of a bucket's postings the cut-off reads past what the remaining read needs:
# document keys are uniform, so the cut-off leaves about that many, and the margin covers
# the spread.
CUTOFF_MARGIN = 1.25
_KEY_SPACE = 1 << 128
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


def bucket(term_count: int, chunk_length: int) -> int:
    """A posting's impact bucket: which of `BUCKETS` even steps of the weight's range holds
    its weight, 0 the heaviest."""
    step = int(weight(term_count, chunk_length) * BUCKETS / (bm25.K1 + 1.0))
    return BUCKETS - 1 - min(BUCKETS - 1, step)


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
    bucket: int
    doc_key: bytes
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
    bucket: int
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
    """The postings of one version's chunks under its access group's index. The writer's
    batch, a restore and a move's rebuild all build a version's rows here. A chunk that
    holds a held value's placeholder writes none, as the cell never embeds or indexes it,
    and so does one with no text."""
    rows: list[Posting] = []
    for c in chunks:
        if c.mark.reason == HELD or not c.content:
            continue
        found = [*words(c.context), *words(c.content)]
        length = len(found)
        hidden, passage = int(c.mark.hidden), passage_id(c.mark.passage)
        for token, count in Counter(w for w in found if is_term(w)).items():
            count = min(count, _TERM_COUNT_MAX)
            rows.append(
                Posting(
                    org_id,
                    ns_id,
                    term_id(token),
                    bucket(count, length),
                    doc_key,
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
    """The `term_df` deltas of one version's postings.

    `chunk_sign`: +1 when the version starts counting (a new version of a namespace-wide
    document with no label restriction, or a document that a head change moves into that
    set), -1 when it stops counting (it ends, or a head change moves it out), 0 when it
    counts neither before nor after (a mirrored, access-listed or labelled document). Only
    chunks with `hidden = 0` count, and the corpus row comes with them.

    `posting_sign`: +1 for a new version's postings, -1 for an ended version's, 0 for a head
    change that keeps them, under a new group index too."""
    if not (chunk_sign or posting_sign):
        return []
    counts: Counter[tuple[int, int, int, int]] = Counter()
    by_term: Counter[tuple[int, int, int, int]] = Counter()
    lengths: dict[tuple[int, int, bytes, int, int], int] = {}
    for p in rows:
        key = (p.org_id, p.ns_id, p.term, p.bucket)
        by_term[key] += 1
        if not p.hidden:
            counts[key] += 1
            lengths[(p.org_id, p.ns_id, p.doc_key, p.content_version, p.chunk)] = p.chunk_length
    out = [
        TermCount(*key, chunk_sign * counts[key], posting_sign * n) for key, n in by_term.items()
    ]
    corpus: Counter[tuple[int, int]] = Counter()
    length: Counter[tuple[int, int]] = Counter()
    for (org_id, ns_id, *_), n in lengths.items():
        corpus[org_id, ns_id] += 1
        length[org_id, ns_id] += n
    if chunk_sign:
        out += [
            TermCount(
                org_id, ns_id, CORPUS_TERM, 0, chunk_sign * n, chunk_sign * length[org_id, ns_id]
            )
            for (org_id, ns_id), n in corpus.items()
        ]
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
    """A term's counts in one namespace: its counted chunks over every bucket (its document
    frequency), and its postings in each bucket, index 0 the best."""

    chunks: int
    postings: tuple[int, ...]


@dataclass(frozen=True)
class NamespaceStats:
    """A namespace's corpus row and the terms asked of it. A term it does not hold is
    absent."""

    chunks: int
    length: int
    terms: Mapping[int, TermStats]


def namespace_stats(rows: Iterable[Mapping[str, int]]) -> dict[int, NamespaceStats]:
    """The statistics of each namespace from `term_df`'s summed rows (ns_id, term, bucket,
    chunks, postings)."""
    corpus: dict[int, tuple[int, int]] = {}
    chunks: dict[int, dict[int, int]] = {}
    per_bucket: dict[int, dict[int, list[int]]] = {}
    for r in rows:
        ns, term, b = int(r["ns_id"]), int(r["term"]), int(r["bucket"])
        if term == CORPUS_TERM:
            corpus[ns] = (int(r["chunks"]), int(r["postings"]))
            continue
        chunks.setdefault(ns, {}).setdefault(term, 0)
        chunks[ns][term] += int(r["chunks"])
        counts = per_bucket.setdefault(ns, {}).setdefault(term, [0] * BUCKETS)
        if 0 <= b < BUCKETS:
            counts[b] += int(r["postings"])
    out: dict[int, NamespaceStats] = {}
    for ns in corpus.keys() | chunks.keys():
        n, length = corpus.get(ns, (0, 0))
        terms = {t: TermStats(chunks[ns][t], tuple(per_bucket[ns][t])) for t in chunks.get(ns, {})}
        out[ns] = NamespaceStats(n, length, terms)
    return out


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
    """One (namespace, term)'s key range: buckets 0 to `last_bucket`, and in that bucket the
    document keys up to `cutoff` (16 bytes, inclusive), or all of them when None."""

    ns_id: int
    term: int
    last_bucket: int
    cutoff: bytes | None


def _key_at(share: float) -> bytes:
    """The document key at `share` of the key space."""
    return min(int(share * _KEY_SPACE), _KEY_SPACE - 1).to_bytes(16, "big")


def term_range(ns_id: int, term: int, counts: Sequence[int], read: float) -> TermRange | None:
    """The range that reads about `read` postings of `term` from its posting counts by
    bucket (best first): down to the first bucket where the running count reaches `read`,
    and in it up to the cut-off the rest needs, a quarter more as margin. A term with fewer
    postings reads them all; one with none reads nothing (None). A count of 0 or less is an
    empty bucket: stale counts change only what the range reads."""
    running = 0
    last = None
    for b, n in enumerate(counts):
        if n <= 0:
            continue
        last = b
        if running + n >= read:
            share = (read - running) * CUTOFF_MARGIN / n
            return TermRange(ns_id, term, b, None if share >= 1 else _key_at(share))
        running += n
    return None if last is None else TermRange(ns_id, term, last, None)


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
            r = term_range(ns, t, held.postings, math.ceil(read)) if held else None
            if r is not None:
                out.append(r)
    return out


class Hit(NamedTuple):
    """A row of the lexical leg: a chunk version under one access-group index, with its BM25
    score over the terms read."""

    ns_id: int
    doc_key: bytes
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
    seen: set[tuple[int, bytes, int, int]] = set()
    out: list[Hit] = []
    for h in hits:
        key = (h.ns_id, h.doc_key, h.content_version, h.chunk)
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out


__all__ = [
    "BUCKETS",
    "CORPUS_TERM",
    "CUTOFF_MARGIN",
    "REFERENCE_LENGTH",
    "Chunk",
    "Hit",
    "NamespaceStats",
    "Posting",
    "Summed",
    "TermCount",
    "TermRange",
    "TermStats",
    "bucket",
    "dedup_token",
    "is_term",
    "namespace_stats",
    "one_per_chunk",
    "passage_id",
    "postings",
    "ranges",
    "summed",
    "term_counts",
    "term_id",
    "term_range",
    "widening",
    "words",
]
