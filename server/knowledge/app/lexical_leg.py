"""knowledge.search's ranked lexical leg: rank first, read rows second.

A ranking statement orders the candidates by BM25 and returns keys; it reads no vector
and no stored text. The page rule (`domain.ranked_page`) then says which keys make the
page, and their hit columns and exact distances are read at those keys
(`source_candidates.chunks_at`). Two rows of one score are ordered by distance, so
only a tie group the page's cut splits needs distances to pick its rows.

Two statements rank, and a namespace takes one of them (`bm25.postings_namespaces`):

- A namespace whose postings are complete is ranked from `loom.chunk_terms`
  (`store.chunk_terms.ranked`): the statement reads the rows of the query's terms and
  returns version ids, whose keys one read of the chunk rows gives. The postings only
  rank: `loom.chunks` decides what is returned, so an id whose row the request's scope
  does not hold is skipped and, when that leaves the page short, the ranking's next
  window is read. A query that holds both a token in more than half the chunks and a
  rarer one is ranked first among the chunks its rarer tokens rank best
  (`store.chunk_terms.ranked_pruned`), and that window is kept only when its bound
  proves it the ranking's own.
- Every other namespace is ranked over the two lower-case text columns of its chunks
  (`store.lexical.ranked`).

Both score a chunk by the same expression over the same counts and length, so a request
that reads namespaces of both kinds merges the two pages in the leg's order."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import math
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from server.core.repo_base import _default_client
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import copy_freshness, search
from server.knowledge.domain import ranked_page
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.store import chunk_terms, lexical, source_candidates
from server.observability import degradations

# The ranking returns this many times the page: a tie group that ends inside it is
# ordered by exact distance, and it bounds the row read at that many keys.
_PAGES_RANKED = 2
# The windows a postings ranking reads at most, each twice the one before: 62 times
# the page in all. Past them the page is returned short. The postings worker removes
# the ids whose chunks are gone, at most 500 versions of a namespace every two minutes.
_WINDOWS = 5  # not a setting: bounds the statements of one search
# A token whose weight is below this is in more than half the chunks the statistics
# count, `df > N / 2`: the weight is `ln((N + 1) / (df + 0.5))`. The first window
# aggregates such a token only at the candidates' ids (`chunk_terms.ranked_pruned`).
_SKIPPED_BELOW = math.log(2)  # not a setting: set with `CANDIDATES` from one measurement
# What the row read returns beside a hit's columns.
_FIELDS = (
    source_candidates.HIT_FIELDS + ", cosineDistance(embedding, {q:Array(Float32)}) AS distance"
)

# A ranked chunk of the postings: its version id and its position in the version.
_Id = tuple[int, int]


@dataclass(frozen=True)
class LexicalPage:
    hits: list[search.ChunkHit]
    # The tie group at the page's cut ran past the ranked rows and was ordered through
    # the compact-code read's short list: exact when the group fits in it.
    shortlisted: bool = False
    # What ranked the page's namespaces: `postings`, `text` or both, in that order; none
    # when no ranking statement ran.
    methods: tuple[str, ...] = ()


@dataclass
class Report:
    """The pages the lexical legs of one request returned, by the namespaces each
    ranked. A later leg over the same namespaces replaces the earlier one: a search
    that fetches a deeper page serves that page alone."""

    pages: dict[tuple[str, ...], LexicalPage] = field(default_factory=dict)

    def lexical_methods(self) -> list[str]:
        return sorted({method for page in self.pages.values() for method in page.methods})

    def tie_shortlisted_legs(self) -> list[str]:
        """The legs whose tie group at the page's cut was ordered through the short list."""
        return ["lexical"] if any(page.shortlisted for page in self.pages.values()) else []


_report: contextvars.ContextVar[Report | None] = contextvars.ContextVar(
    "loom_lexical_leg_report", default=None
)


@contextmanager
def reporting() -> Iterator[Report]:
    """Record the page of every lexical leg run inside the block, in the report it
    yields. Outside such a block a leg records nothing."""
    report = Report()
    token = _report.set(report)
    try:
        yield report
    finally:
        _report.reset(token)


def _key(row: dict[str, Any]) -> source_candidates.VersionKey:
    return (row["namespace"], row["source_uri"], int(row["chunk_idx"]), int(row["doc_version"]))


def _order(hit: search.ChunkHit) -> tuple[float, float, str, str, int, int]:
    """The leg's order: score descending, then distance, then key."""
    return (
        -hit.lexical_score,
        hit.distance,
        hit.namespace,
        hit.source_uri,
        hit.chunk_idx,
        hit.doc_version,
    )


async def rank(q: search.HybridSearchQuery, *, ch: search._CHClient | None = None) -> LexicalPage:
    """The `q.top_k` best chunks by `(BM25 DESC, distance ASC, key)` among those in
    which a query token has a positive count. A query token above `TERM_MAX_BYTES` is
    dropped: the postings hold no such term, so neither statement counts it. Nothing
    without tokens, corpus statistics or a namespace, before any statement.

    The namespaces whose postings are complete are ranked from them and the others from
    their text; with both kinds, each gives its page and the two merge in the leg's
    order. A search at a past record time ranks from text alone: the postings name the
    versions retired now. The page says what ranked it (`methods`) and, inside
    `reporting()`, is recorded for the answer."""
    if not q.tokens or not q.idfs or len(q.idfs) != len(q.tokens) or q.avgdl <= 0:
        return LexicalPage([])
    scored = [
        (token, idf)
        for token, idf in zip(q.tokens, q.idfs, strict=True)
        if len(token.encode()) <= TERM_MAX_BYTES
    ]
    if not scored or not q.namespaces:
        return LexicalPage([])
    q = dataclasses.replace(
        q, tokens=[token for token, _ in scored], idfs=[idf for _, idf in scored]
    )
    ch = ch or _default_client()
    posted: frozenset[str] = frozenset()
    if q.record_ns is None:
        posted = await knowledge_bm25.postings_namespaces(
            ch, org=q.org, namespaces=list(q.namespaces), embedding_model=q.embedding_model
        )
    from_postings = tuple(ns for ns in q.namespaces if ns in posted)
    from_text = tuple(ns for ns in q.namespaces if ns not in posted)
    _count_ranked("postings", len(from_postings))
    _count_ranked("text", len(from_text))
    if not from_postings:
        page = await _text_page(q, ch)
    elif not from_text:
        page = await _postings_page(q, ch)
    else:
        parts = await asyncio.gather(
            _postings_page(dataclasses.replace(q, namespaces=from_postings), ch),
            _text_page(dataclasses.replace(q, namespaces=from_text), ch),
        )
        hits = sorted([hit for part in parts for hit in part.hits], key=_order)[: q.top_k]
        page = LexicalPage(
            hits,
            shortlisted=any(_group_served(part, hits) for part in parts),
            methods=tuple(method for part in parts for method in part.methods),
        )
    report = _report.get()
    if report is not None:
        report.pages[tuple(q.namespaces)] = page
    return page


def _group_served(part: LexicalPage, served: list[search.ChunkHit]) -> bool:
    """Whether the short list chose a row of `served`, the merged page: `part`'s tie
    group was ordered through it, and a chunk of the group, which holds the lowest
    score of the part's page, is among `served`."""
    if not part.shortlisted or not part.hits:
        return False
    tied = part.hits[-1].lexical_score
    group = {id(hit) for hit in part.hits if hit.lexical_score == tied}
    return any(id(hit) in group for hit in served)


async def _text_page(q: search.HybridSearchQuery, ch: search._CHClient) -> LexicalPage:
    """The page of namespaces ranked over their chunks' text. One ranking statement and
    one row read when the cut splits no tie group; a group that runs past the ranked
    rows adds one statement that orders it by distance. A key the ranking returned that
    the row read does not (a chunk retired between the two) is dropped.

    A key that holds several rows is one hit: the ranking keeps one row of a key, with
    the best of its scores, and the row read returns one row of it. The group
    statement returns rows, so a key repeated among a group's nearest rows fills its
    places once and the page is shorter by the repeats."""
    where, common = await search._where(q, ch)
    scored = {
        **common,
        "toks": q.tokens,
        "idfs": [float(x) for x in q.idfs],
        "avgdl": float(q.avgdl),
    }
    window = _PAGES_RANKED * int(q.top_k)
    ranking = await lexical.ranked(ch, where, scored, window=window)
    plan = ranked_page.plan(
        [int(r["lexical_bits"]) for r in ranking], top_k=int(q.top_k), window=window
    )
    _count(plan.resolution)

    async def group() -> list[dict[str, Any]]:
        return await lexical.tie_group(ch, where, scored, bits=plan.bits, places=plan.places)

    return await _page(
        ch,
        plan,
        method="text",
        head=[_key(r) for r in ranking[: plan.head]],
        tied=[_key(r) for r in ranking[plan.start : plan.end]],
        # A key the ranking returned keeps the score it has there: the best of its
        # rows, which is above the group's when another row of it is in the group.
        scores={_key(r): float(r["lexical"]) for r in ranking},
        group_score=float(ranking[plan.start]["lexical"]) if plan.places else 0.0,
        group=group,
        rows={},
        scope=(where, common),
    )


@dataclass
class _Postings:
    """One request's reads behind a postings ranking: the windows of the ranking, the
    key of each ranked id and the rows of loom.chunks at those keys."""

    q: search.HybridSearchQuery
    ch: search._CHClient
    # The request's WHERE over loom.chunks and its parameters, and those of the ranking.
    where: list[str]
    common: dict[str, Any]
    params: dict[str, Any]
    # The WHERE holds a term the postings do not carry: the ranking takes it as a key set.
    narrowed: bool
    # The size of the next window, and whether the last one was full: rows may follow it.
    window: int = 0
    windows: int = 0
    full: bool = True
    after: chunk_terms.RankedRow | None = None
    keys: dict[_Id, source_candidates.VersionKey] = field(default_factory=dict)
    rows: dict[source_candidates.VersionKey, dict[str, Any]] = field(default_factory=dict)

    def more(self) -> bool:
        """Whether the ranking may hold rows after the last window and may be asked."""
        return self.full and self.windows < _WINDOWS

    async def next(self) -> list[dict[str, Any]]:
        """The ranking's next window: twice the page first, then twice the one before,
        after the last row of that one."""
        self.window = 2 * self.window or _PAGES_RANKED * int(self.q.top_k)
        scope: dict[str, Any] = {
            "tokens": len(self.q.tokens),
            "window": self.window,
            "shared_only": self.q.shared_only,
            "key_set": self.where if self.narrowed else (),
        }
        rows = None if self.windows else await self._pruned(scope)
        if rows is None:
            rows = await chunk_terms.ranked(self.ch, self.params, after=self.after, **scope)
        self.windows += 1
        self.full = len(rows) == self.window
        if rows:
            last = rows[-1]
            self.after = (int(last["lexical_bits"]), *_id(last))
        return rows

    async def _pruned(self, scope: dict[str, Any]) -> list[dict[str, Any]] | None:
        """The ranking's first window, read from the candidates of the query's essential
        tokens: those that are not skipped. None when no token is skipped, when every
        one is, when the window is larger than the candidates, or when the bound does
        not prove the window: the full statement then ranks, in the same request.

        The window is the ranking's own when it is full and its last row scores above
        `outside`, the most a chunk that is not a candidate can score: no such chunk
        reaches the window or ties its last row. Counted by outcome."""
        skipped = [i for i, idf in enumerate(self.q.idfs) if idf < _SKIPPED_BELOW]
        split = 0 < len(skipped) < len(self.q.idfs) and self.window <= chunk_terms.CANDIDATES
        if not split:
            _count_pruned("full")
            return None
        rows = await chunk_terms.ranked_pruned(self.ch, self.params, skipped=skipped, **scope)
        proven = len(rows) == self.window and float(rows[-1]["lexical"]) > float(
            rows[-1]["outside"]
        )
        _count_pruned("pruned" if proven else "fallback")
        return rows if proven else None

    async def read(self, ranked: list[dict[str, Any]]) -> None:
        """Read the key of each of `ranked` not read yet, then the rows at those keys
        under the request's scope."""
        ids = [_id(r) for r in ranked if _id(r) not in self.keys]
        found = await chunk_terms.keys(self.ch, self.q.org, self.q.namespaces, ids)
        # An id with no chunk row is asked once.
        self.keys |= dict.fromkeys(ids, ("", "", 0, 0)) | found
        self.rows |= await _rows(self.ch, list(found.values()), self.where, self.common)

    def live(self, ranked: dict[str, Any]) -> bool:
        """Whether the request's scope holds the row of a ranked id that was read."""
        return self.keys[_id(ranked)] in self.rows

    def key(self, ranked: dict[str, Any]) -> source_candidates.VersionKey:
        return self.keys[_id(ranked)]


def _id(ranked: dict[str, Any]) -> _Id:
    return int(ranked["version_id"]), int(ranked["chunk_idx"])


async def _narrowed(q: search.HybridSearchQuery, ch: search._CHClient) -> bool:
    """Whether the request's WHERE over loom.chunks holds a term beside its scope's and
    `shared_only`'s, which the postings carry: a filter of the request, whichever
    `search._filters` renders, or the copies of a source that are withheld."""
    filters, _ = search._filters(dataclasses.replace(q, shared_only=False))
    if filters:
        return True
    return bool((await copy_freshness.withheld(q.org, q.namespaces, ch=ch)).sql({}))


def _plan(ranked: list[dict[str, Any]], top_k: int, *, full: bool) -> ranked_page.Plan:
    """The page rule over `ranked`; rows may follow them when the last window was `full`."""
    bits = [int(r["lexical_bits"]) for r in ranked]
    return ranked_page.plan(bits, top_k=top_k, window=len(bits) + (0 if full else 1))


async def _postings_page(q: search.HybridSearchQuery, ch: search._CHClient) -> LexicalPage:
    """The page of namespaces ranked from their postings. One ranking statement, one
    key read and one row read when every id the page needs has its row; a tie group
    that runs past the ranked ids adds the statement that orders it by distance, and a
    first window whose pruned read the bound does not prove adds the full ranking.

    An id the row read does not return (a chunk under another model, a version retired
    since, a posting whose chunk is gone) is skipped: every id of the window is then
    read, and while the rows found do not decide a full page and the last window was
    full, the next window is read after it, `_WINDOWS` at most. Past that the page is
    returned short, counted and named in the answer's `degraded`
    (`knowledge: lexical_page_short`). The text statement is never sent for these
    namespaces."""
    where, common = await search._where(q, ch)
    params = (
        common
        | chunk_terms.token_params(q.tokens)
        | {"idfs": [float(x) for x in q.idfs], "avgdl": float(q.avgdl)}
    )
    reads = _Postings(q, ch, where, common, params, await _narrowed(q, ch))
    top_k = int(q.top_k)

    async def group(plan: ranked_page.Plan) -> list[dict[str, Any]]:
        return await chunk_terms.group_nearest(
            ch,
            where,
            params,
            tokens=len(q.tokens),
            bits=plan.bits,
            places=plan.places,
            shared_only=q.shared_only,
        )

    ranked = await reads.next()
    plan = _plan(ranked, top_k, full=reads.full)
    needed = ranked[: plan.head]
    if plan.resolution == "rows":
        needed = needed + ranked[plan.start : plan.end]
    await reads.read(needed)
    decided = all(reads.live(r) for r in needed)
    nearest: list[dict[str, Any]] | None = None
    if decided and plan.resolution == "shortlist":
        # Fewer rows than the group's places: ids of the group have no row.
        nearest = await group(plan)
        decided = len(nearest) >= plan.places
    if not decided:
        nearest = None
        await reads.read(ranked)
        ranked = [r for r in ranked if reads.live(r)]
        while len(ranked) <= top_k and reads.more():
            window = await reads.next()
            await reads.read(window)
            ranked += [r for r in window if reads.live(r)]
        plan = _plan(ranked, top_k, full=reads.full)
        if len(ranked) < top_k and reads.full:
            _count_short()
            # A state of the namespace's postings, no provider's failure.
            degradations.partial("knowledge", "lexical_page_short")
    _count(plan.resolution)

    async def tie_group() -> list[dict[str, Any]]:
        return nearest if nearest is not None else await group(plan)

    tied = ranked[plan.start : plan.end] if plan.resolution == "rows" else []
    return await _page(
        ch,
        plan,
        method="postings",
        head=[reads.key(r) for r in ranked[: plan.head]],
        tied=[reads.key(r) for r in tied],
        scores={reads.key(r): float(r["lexical"]) for r in [*ranked[: plan.head], *tied]},
        group_score=float(ranked[plan.start]["lexical"]) if plan.places else 0.0,
        group=tie_group,
        rows=reads.rows,
        scope=(where, common),
    )


async def _page(
    ch: search._CHClient,
    plan: ranked_page.Plan,
    *,
    method: str,
    head: list[source_candidates.VersionKey],
    tied: list[source_candidates.VersionKey],
    scores: dict[source_candidates.VersionKey, float],
    group_score: float,
    group: Callable[[], Awaitable[list[dict[str, Any]]]],
    rows: dict[source_candidates.VersionKey, dict[str, Any]],
    scope: tuple[list[str], dict[str, Any]],
) -> LexicalPage:
    """The hits of a page `method` ranked: the keys of `head`, and the tie group's places
    filled from `tied` (the group's ranked keys) by exact distance, or from the rows
    the `group` statement returns when the group ran past the ranked keys. `rows` are
    the rows already read; the others are read at their keys under `scope`."""
    if plan.resolution == "shortlist":
        tied = [_key(r) for r in await group()]
        scores = dict.fromkeys(tied, group_score) | scores
    wanted = [key for key in dict.fromkeys([*head, *tied]) if key not in rows]
    rows = rows | await _rows(ch, wanted, *scope)
    if plan.resolution == "rows":
        # The whole group was read: its nearest rows fill its places.
        distances = [(float(rows[key]["distance"]), key) for key in tied if key in rows]
        tied = ranked_page.nearest(distances, plan.places)
    hits = [
        _hit(key, rows[key], scores[key]) for key in dict.fromkeys([*head, *tied]) if key in rows
    ]
    hits.sort(key=_order)
    return LexicalPage(hits, shortlisted=plan.resolution == "shortlist", methods=(method,))


async def _rows(
    ch: search._CHClient,
    keys: list[source_candidates.VersionKey],
    where: list[str],
    common: dict[str, Any],
) -> dict[source_candidates.VersionKey, dict[str, Any]]:
    """The hit columns and the exact distance of each of `keys` the leg's scope still
    holds, 64 keys a statement."""
    params = {name: value for name, value in common.items() if name != "top_k"}
    rows: dict[source_candidates.VersionKey, dict[str, Any]] = {}
    for at in range(0, len(keys), 64):
        batch = keys[at : at + 64]
        for row in await source_candidates.chunks_at(batch, _FIELDS, where, params, ch=ch):
            rows.setdefault(_key(row), row)
    return rows


def _hit(key: source_candidates.VersionKey, row: dict[str, Any], score: float) -> search.ChunkHit:
    return search.ChunkHit(
        namespace=key[0],
        source_uri=key[1],
        chunk_idx=key[2],
        doc_version=key[3],
        content=row["content"],
        context=row["context"],
        tags=list(row["tags"] or []),
        distance=float(row["distance"]),
        **search._structure(row.get("chunk_metadata")),
        lexical_score=score,
        ingested_at=row.get("ingested_at"),
        score=score,
        **search._provenance(row),
    )


_COUNTERS: dict[str, Any] = {}
_DESCRIPTIONS = {
    "lexical_tie_group": "Ranked lexical pages of knowledge.search, by how the tie "
    "group at the page's cut was ordered (none|rows|shortlist)",
    "lexical_rank": "Namespaces the lexical leg of knowledge.search ranked, by what "
    "ranked them (postings|text)",
    "lexical_page_short": "Lexical pages of knowledge.search returned short: the "
    "postings ranked more ids without a row than the windows of one search read",
    "lexical_prune": "Postings rankings of knowledge.search, by how the first window "
    "was read (pruned|fallback|full)",
}


def _add(name: str, n: int, attributes: dict[str, str] | None = None) -> None:
    """Add `n` to the counter `loom.knowledge.<name>`. Never raises."""
    try:
        if name not in _COUNTERS:
            from opentelemetry import metrics as _metrics

            _COUNTERS[name] = _metrics.get_meter("loom.knowledge").create_counter(
                name=f"loom.knowledge.{name}", description=_DESCRIPTIONS[name], unit="1"
            )
        _COUNTERS[name].add(n, attributes=attributes)
    except Exception:  # noqa: BLE001 — telemetry must never fail the search
        pass


def _count(resolution: ranked_page.Resolution) -> None:
    """One `loom.knowledge.lexical_tie_group` count for a ranked page, by how the tie
    group at its cut was ordered."""
    _add("lexical_tie_group", 1, {"resolution": resolution})


def _count_ranked(method: str, namespaces: int) -> None:
    """`loom.knowledge.lexical_rank`: the namespaces of one request `method` ranked."""
    if namespaces:
        _add("lexical_rank", namespaces, {"method": method})


def _count_short() -> None:
    """One `loom.knowledge.lexical_page_short` count."""
    _add("lexical_page_short", 1)


def _count_pruned(outcome: str) -> None:
    """One `loom.knowledge.lexical_prune` count for a postings ranking: `pruned` when
    the candidates' window was kept, `fallback` when the full statement ran after it,
    `full` when the query was not split."""
    _add("lexical_prune", 1, {"outcome": outcome})
