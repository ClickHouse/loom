"""A content search's own steps that touch no store: the completion of the lexical
candidates from `chunk_terms`, the fusion of the two legs, the page's walk of the fused
order, the rolling answer times a hedge waits out, and each stage's cut-off
(docs/architecture/content-shards.md#a-content-search).

Pure: no I/O."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, NamedTuple

from server.core import bm25
from server.knowledge.domain.content_glossary import Synonyms
from server.knowledge.domain.content_postings import Hit

# A chunk version as every leg names it: (ns_id, doc_key, content_version, chunk).
ChunkKey = tuple[int, bytes, int, int]

# The low bits of a term id `chunk_terms` keeps.
_TERM_BITS = 0xFFFFFFFF


def completion_count(namespaces: int, *, one: int, more: int) -> int:
    """C, the lexical candidates a shard returns and completion reads: `one` when the scope
    is one namespace, `more` when it spans more."""
    return one if namespaces <= 1 else more


@dataclass(frozen=True)
class Completed:
    """A lexical candidate scored over every query term from its `chunk_terms` row, and
    whether the glossary leg's names alone found it (`named`)."""

    shard: int
    key: ChunkKey
    score: float
    hidden: bool
    hidden_passage: int
    named: bool = False


def complete(
    hit: Hit,
    shard: int,
    doc_key: bytes,
    terms: Sequence[int],
    tfs: Sequence[int],
    chunk_length: int,
    *,
    idfs: Mapping[int, float],
    avgdl: float,
    synonyms: Synonyms | None = None,
) -> Completed:
    """`hit` scored by BM25 over each query term of `idfs` its row holds: `terms`, the low
    32 bits of the chunk's term ids, with their counts `tfs`. Two query terms that share
    those bits both take the count. With the glossary leg's `synonyms`, each of their names'
    occurrences counts as one of each of the term's words, and a candidate the names alone
    found scores 0 unless it holds a whole name the query does not."""
    counts = dict(zip(terms, tfs, strict=True))

    def tf(term: int) -> int:
        return counts.get(term & _TERM_BITS, 0)

    words: tuple[int, ...] = ()
    extra, named, counted = 0, False, True
    if synonyms is not None:
        extra, words, named = synonyms.occurrences(tf), synonyms.words, synonyms.only(tf)
        counted = not named or synonyms.holds_sought(tf)
    score = 0.0
    if counted:
        for term, idf in idfs.items():
            count = tf(term) + (extra if term in words else 0)
            if count:
                score += bm25.term(float(count), idf, dl=chunk_length, avgdl=avgdl or 1.0)
    key = (hit.ns_id, doc_key, hit.content_version, hit.chunk)
    return Completed(shard, key, score, bool(hit.hidden), hit.hidden_passage, named)


def by_read_score(hits: Iterable[tuple[int, Hit]]) -> list[tuple[int, Hit]]:
    """The shards' lexical candidates, each chunk version once, best score from the ranges
    read first, equal scores by key."""
    seen: dict[tuple[int, int, int, int], tuple[int, Hit]] = {}
    for shard, h in hits:
        seen.setdefault((h.ns_id, h.doc_key8, h.content_version, h.chunk), (shard, h))
    return sorted(
        seen.values(),
        key=lambda sh: (
            -sh[1].score,
            sh[1].ns_id,
            sh[1].doc_key8,
            sh[1].content_version,
            sh[1].chunk,
        ),
    )


def named_at_most(hits: Sequence[tuple[int, Hit]], most: int) -> list[tuple[int, Hit]]:
    """`hits` in order, less the rows the glossary leg's names alone found (`named`) past
    the first `most`."""
    out = []
    named = 0
    for shard, h in hits:
        if h.named:
            named += 1
            if named > most:
                continue
        out.append((shard, h))
    return out


@dataclass(frozen=True)
class Fused:
    """A chunk version on the fused list: its shard, its reciprocal-rank score, its rank in
    each leg that holds it (None for none), its `hidden` flag and passage, and whether only
    the glossary leg's names found it (`glossary`): no vector rank, and a lexical row the
    names alone found."""

    shard: int
    key: ChunkKey
    score: float
    vector_rank: int | None
    lexical_rank: int | None
    hidden: bool
    hidden_passage: int
    glossary: bool = False


class Ranked(NamedTuple):
    """One leg's row for fusion; a lexical row the glossary leg's names alone found is
    `named`."""

    shard: int
    key: ChunkKey
    score: float
    hidden: bool
    hidden_passage: int
    named: bool = False


def fuse(
    vector: Sequence[Ranked],
    lexical: Sequence[Ranked],
    *,
    depth: int,
    k: float,
    weights: Mapping[str, float],
) -> list[Fused]:
    """Reciprocal-rank fusion over each leg's best `depth`, ranked by score with equal scores
    by key: a leg's rank r adds its weight / (k + r), as the cell's knowledge search adds it,
    `weights` keyed `semantic` and `lexical` (`search_legs.read_fusion`). The depth is
    given for the whole search (the app's `content_search.fusion_depth`), so a rescoring
    round that rescores more never lengthens the list. As in the cell's, a lexical row
    scoring 0 holds no rank. Equal fused scores break by key."""
    first: dict[ChunkKey, Ranked] = {}
    ranks: dict[ChunkKey, dict[str, int]] = {}
    named = {r.key for r in lexical if r.named}
    for leg, rows in (("semantic", vector), ("lexical", [r for r in lexical if r.score > 0])):
        ordered = sorted(rows, key=lambda r: (-r.score, r.key))[:depth]
        for rank, r in enumerate(ordered, start=1):
            first.setdefault(r.key, r)
            ranks.setdefault(r.key, {})[leg] = rank
    out = [
        Fused(
            r.shard,
            key,
            sum(weights.get(leg, 1.0) / (k + rank) for leg, rank in ranks[key].items()),
            ranks[key].get("semantic"),
            ranks[key].get("lexical"),
            r.hidden,
            r.hidden_passage,
            key in named and "semantic" not in ranks[key],
        )
        for key, r in first.items()
    ]
    return sorted(out, key=lambda f: (-f.score, f.key))


@dataclass(frozen=True)
class Walk:
    """Where the page stands after a head-check round: the passing candidates of the page,
    in fused order; the candidates of the fused list checked so far; and whether the page
    is short while the fused list holds unchecked candidates (a refill round's)."""

    page: list[Fused]
    checked: int
    short: bool


def walk(
    fused: Sequence[Fused],
    passed: Iterable[ChunkKey],
    *,
    checked: int,
    size: int,
    room: int | None = None,
) -> Walk:
    """The page from the first `checked` candidates of `fused` that the head check passed
    (`passed`), in fused order, at most `size`, of which at most `room` glossary-only ones:
    past it, the next glossary-only candidate is skipped."""
    ok = set(passed)
    page: list[Fused] = []
    glossary = 0
    for f in fused[:checked]:
        if len(page) == size:
            break
        if f.key not in ok or (f.glossary and room is not None and glossary >= room):
            continue
        glossary += f.glossary
        page.append(f)
    return Walk(page, checked, len(page) < size and checked < len(fused))


# The percentile of a shard's recent answer times a hedge waits out, and the one a stage's
# cut-off sets aside for each later stage.
# not settings: the design's percentiles
HEDGE_AT: Final = 0.95
SET_ASIDE_AT: Final = 0.99


class AnswerTimes:
    """One process's recent times of one (shard, statement kind), or of one stage of a
    search class, in arrival order, and their percentiles. The window is read at each call,
    so a change to it applies at once. Kept per process, never shared: a hedge or a cut-off
    rests on what this process saw."""

    def __init__(self) -> None:
        self._times: deque[float] = deque()

    def add(self, seconds: float, window: int) -> None:
        """Keep `seconds`, and the last `window` times with it."""
        self._times.append(seconds)
        while len(self._times) > max(window, 1):
            self._times.popleft()

    def percentile(self, q: float, *, window: int, least: int) -> float | None:
        """The `q` percentile of the last `window` times, None while fewer than `least`
        are kept."""
        kept = list(self._times)[-max(window, 1) :]
        if len(kept) < max(least, 1):
            return None
        ordered = sorted(kept)
        return ordered[min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1)]


def cut_off(now: float, deadline: float, later: Sequence[float | None], *, floor: float) -> float:
    """A stage's own cut-off, set at `now`: the search's deadline less the later stages'
    times set aside (`later`), but never sooner than `floor` of the time left. The later
    stages' times come only from stages that ran, so without the floor a slow spell of them
    would leave the stage no time, no later stage would run, and their times would never
    fall again. A later stage not timed yet (None) may need any of the time left, so the
    stage keeps its floor alone."""
    least = now + floor * max(deadline - now, 0.0)
    known = [t for t in later if t is not None]
    if len(known) < len(later):
        return least
    return max(deadline - sum(known), least)


__all__ = [
    "HEDGE_AT",
    "SET_ASIDE_AT",
    "AnswerTimes",
    "ChunkKey",
    "Completed",
    "Fused",
    "Ranked",
    "Walk",
    "by_read_score",
    "complete",
    "completion_count",
    "cut_off",
    "fuse",
    "named_at_most",
    "walk",
]
