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
  window is read.
- Every other namespace is ranked over the two lower-case text columns of its chunks
  (`store.lexical.ranked`).

Both score a chunk by the same expression over the same counts and length, so a request
that reads namespaces of both kinds merges the two pages in the leg's order.

Under the ClickHouse authority a page holds one version of an address: the newest of
which the request's scope holds a chunk (`live_chunks.newest_version_sql`). A replacing
write inserts its chunks before it retires the older version's, so for that moment both
are live. The text ranking and the statements that order a tie group take the term in
their WHERE; the row read takes it at the addresses of its keys, so an id of an older
version that the postings ranked is skipped as a retired one is. Under the Postgres
authority the heads say which version is served (`pg_serving`), and the leg returns
every live one.

Each statement decides the newest version when it runs, and a search sends several. A
version stored between two of them leaves the page without its address (the ranking
held keys of the older version alone, and the row read returns no row of them) or with
both versions (a later statement returns the newer). Under the ClickHouse authority
the leg then builds the page once more (`_served`): when a row read returns no row of
a key the pass asked for, when the page holds two versions of an address, and when the
first window of a postings ranking, ranked again because one of its ids has no row,
holds other ids. The second pass's page is served as it is built."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from server.core import pg
from server.core.repo_base import _default_client
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import copy_freshness, search
from server.knowledge.domain import ranked_page
from server.knowledge.domain.chunk_terms import TERM_MAX_BYTES
from server.knowledge.domain.live_chunks import newest_version_sql
from server.knowledge.store import chunk_terms, lexical, source_candidates
from server.observability import degradations

# The ranking returns this many times the page: a tie group that ends inside it is
# ordered by exact distance, and it bounds the row read at that many keys.
_PAGES_RANKED = 2
# The windows a postings ranking reads at most, each twice the one before: 62 times
# the page in all. Past them the page is returned short. The postings worker removes
# the ids whose chunks are gone, at most 500 versions of a namespace every two minutes.
_WINDOWS = 5  # not a setting: bounds the statements of one search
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


@dataclass(frozen=True)
class _Pass:
    """One pass over the statements of a page: the page it built, how the tie group at
    its cut was ordered, and whether the windows of a postings ranking left it short.
    `settled` says its statements agreed: each key the pass asked for returned its row
    and no address is on the page at two versions."""

    page: LexicalPage
    resolution: ranked_page.Resolution = "none"
    short: bool = False
    settled: bool = True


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


def _newest(where: list[str]) -> list[str]:
    """`where` and, under the ClickHouse authority, the term that keeps each address's
    newest version. Under the Postgres authority a write's chunks are stored before its
    head is committed, so the newest stored version can be one the head does not serve
    yet: the term would leave out the version that is served."""
    return where if pg.enabled() else [*where, newest_version_sql(where)]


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


def _two_versions(hits: list[search.ChunkHit]) -> bool:
    """Whether `hits` hold chunks of more than one version of an address."""
    versions = {(hit.namespace, hit.source_uri, hit.doc_version) for hit in hits}
    return len(versions) > len({(namespace, uri) for namespace, uri, _version in versions})


async def _served(build: Callable[[bool], Awaitable[_Pass]]) -> LexicalPage:
    """The page of one pass of `build`, or of a second one. Under the ClickHouse
    authority each statement keeps the newest version stored when it runs, so the
    statements of a pass disagree only when a write landed between two of them: that
    pass is run once more and the second one's page is served, whatever a further
    write does to it. `build` takes whether its pass may ask for another. The pass
    served is the one counted and, when short, noted in the answer."""
    again = not pg.enabled()
    built = await build(again)
    if again and not built.settled:
        built = await build(False)
    _count(built.resolution)
    if built.short:
        _count_short()
        # A state of the namespace's postings, no provider's failure.
        degradations.partial("knowledge", "lexical_page_short")
    return built.page


async def _text_page(q: search.HybridSearchQuery, ch: search._CHClient) -> LexicalPage:
    """The page of namespaces ranked over their chunks' text. One ranking statement and
    one row read when the cut splits no tie group; a group that runs past the ranked
    rows adds one statement that orders it by distance. A key the ranking returned that
    the row read does not (a chunk retired between the two, or of a version older than
    one stored between them) is dropped, and under the ClickHouse authority the pass
    runs once more (`_served`).

    A key that holds several rows is one hit: the ranking keeps one row of a key, with
    the best of its scores, and the row read returns one row of it. The group
    statement returns rows, so a key repeated among a group's nearest rows fills its
    places once and the page is shorter by the repeats."""
    where, common = await search._where(q, ch)

    async def build(_again: bool) -> _Pass:
        return await _text_pass(q, ch, where, common)

    return await _served(build)


async def _text_pass(
    q: search.HybridSearchQuery, ch: search._CHClient, where: list[str], common: dict[str, Any]
) -> _Pass:
    """One pass of `_text_page` under the request's WHERE and its parameters."""
    # The ranking and the group statement keep each address's newest version: a row
    # the row read would drop takes no place of the window.
    newest = _newest(where)
    scored = {
        **common,
        "toks": q.tokens,
        "idfs": [float(x) for x in q.idfs],
        "avgdl": float(q.avgdl),
    }
    window = _PAGES_RANKED * int(q.top_k)
    ranking = await lexical.ranked(ch, newest, scored, window=window)
    plan = ranked_page.plan(
        [int(r["lexical_bits"]) for r in ranking], top_k=int(q.top_k), window=window
    )

    async def group() -> list[dict[str, Any]]:
        return await lexical.tie_group(ch, newest, scored, bits=plan.bits, places=plan.places)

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

    async def _ranking(self, after: chunk_terms.RankedRow | None) -> list[dict[str, Any]]:
        return await chunk_terms.ranked(
            self.ch,
            self.params,
            tokens=len(self.q.tokens),
            window=self.window,
            shared_only=self.q.shared_only,
            key_set=self.where if self.narrowed else (),
            after=after,
        )

    async def next(self) -> list[dict[str, Any]]:
        """The ranking's next window: twice the page first, then twice the one before,
        after the last row of that one."""
        self.window = 2 * self.window or _PAGES_RANKED * int(self.q.top_k)
        rows = await self._ranking(self.after)
        self.windows += 1
        self.full = len(rows) == self.window
        if rows:
            last = rows[-1]
            self.after = (int(last["lexical_bits"]), *_id(last))
        return rows

    async def moved(self, first: list[dict[str, Any]]) -> bool:
        """Whether the first window, ranked again before a second one is read, holds
        other ids than `first`, the rows it held: a write landed since."""
        return [_id(r) for r in await self._ranking(None)] != [_id(r) for r in first]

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
    that runs past the ranked ids adds the statement that orders it by distance.

    An id the row read does not return (a chunk under another model, a version retired
    since, a version older than the newest its address holds, a posting whose chunk is
    gone) is skipped: every id of the window is then read, and while the rows found do
    not decide a full page and the last window was full, the next window is read after
    it, `_WINDOWS` at most. Past that the page is returned short, counted and named in
    the answer's `degraded` (`knowledge: lexical_page_short`). The text statement is
    never sent for these namespaces.

    Under the ClickHouse authority an id without a row can also be of a version a write
    replaced after the ranking, whose newer version the ranking did not hold. So before
    the pass reads further it ranks the first window again, once: with the same ids it
    goes on, and with other ids the page is built once more (`_served`)."""
    where, common = await search._where(q, ch)
    params = (
        common
        | chunk_terms.token_params(q.tokens)
        | {"idfs": [float(x) for x in q.idfs], "avgdl": float(q.avgdl)}
    )
    narrowed = await _narrowed(q, ch)

    async def build(again: bool) -> _Pass:
        return await _postings_pass(_Postings(q, ch, where, common, params, narrowed), again)

    return await _served(build)


async def _postings_pass(reads: _Postings, again: bool) -> _Pass:
    """One pass of `_postings_page` over `reads`, which holds no window yet. With
    `again`, a pass whose first window changed while it read rows stops there,
    unsettled."""
    q, ch, where, params = reads.q, reads.ch, reads.where, reads.params
    top_k = int(q.top_k)

    async def group(plan: ranked_page.Plan) -> list[dict[str, Any]]:
        return await chunk_terms.group_nearest(
            ch,
            _newest(where),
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
    short = False
    if not decided:
        if again and await reads.moved(ranked):
            return _Pass(LexicalPage([]), settled=False)
        nearest = None
        await reads.read(ranked)
        ranked = [r for r in ranked if reads.live(r)]
        while len(ranked) <= top_k and reads.more():
            window = await reads.next()
            await reads.read(window)
            ranked += [r for r in window if reads.live(r)]
        plan = _plan(ranked, top_k, full=reads.full)
        short = len(ranked) < top_k and reads.full

    async def tie_group() -> list[dict[str, Any]]:
        return nearest if nearest is not None else await group(plan)

    tied = ranked[plan.start : plan.end] if plan.resolution == "rows" else []
    built = await _page(
        ch,
        plan,
        method="postings",
        head=[reads.key(r) for r in ranked[: plan.head]],
        tied=[reads.key(r) for r in tied],
        scores={reads.key(r): float(r["lexical"]) for r in [*ranked[: plan.head], *tied]},
        group_score=float(ranked[plan.start]["lexical"]) if plan.places else 0.0,
        group=tie_group,
        rows=reads.rows,
        scope=(reads.where, reads.common),
    )
    return dataclasses.replace(built, short=short)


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
) -> _Pass:
    """The hits of a page `method` ranked: the keys of `head`, and the tie group's places
    filled from `tied` (the group's ranked keys) by exact distance, or from the rows
    the `group` statement returns when the group ran past the ranked keys. `rows` are
    the rows already read; the others are read at their keys under `scope`. The pass
    is settled when each of those keys has its row and the hits hold one version of
    each address."""
    if plan.resolution == "shortlist":
        tied = [_key(r) for r in await group()]
        scores = dict.fromkeys(tied, group_score) | scores
    asked = list(dict.fromkeys([*head, *tied]))
    rows = rows | await _rows(ch, [key for key in asked if key not in rows], *scope)
    if plan.resolution == "rows":
        # The whole group was read: its nearest rows fill its places.
        distances = [(float(rows[key]["distance"]), key) for key in tied if key in rows]
        tied = ranked_page.nearest(distances, plan.places)
    hits = [
        _hit(key, rows[key], scores[key]) for key in dict.fromkeys([*head, *tied]) if key in rows
    ]
    hits.sort(key=_order)
    page = LexicalPage(hits, shortlisted=plan.resolution == "shortlist", methods=(method,))
    settled = all(key in rows for key in asked) and not _two_versions(hits)
    return _Pass(page, plan.resolution, settled=settled)


async def _rows(
    ch: search._CHClient,
    keys: list[source_candidates.VersionKey],
    where: list[str],
    common: dict[str, Any],
) -> dict[source_candidates.VersionKey, dict[str, Any]]:
    """The hit columns and the exact distance of each of `keys` the leg's scope still
    holds at the newest version of its address, 64 keys a statement. Under the
    ClickHouse authority each statement takes the newest-version term at the addresses
    of its own keys, which are key ranges of loom.chunks."""
    params = {name: value for name, value in common.items() if name != "top_k"}
    rows: dict[source_candidates.VersionKey, dict[str, Any]] = {}
    for at in range(0, len(keys), 64):
        batch = keys[at : at + 64]
        scope, bound = where, params
        if not pg.enabled():
            scope = [*where, newest_version_sql(where, sources="sources")]
            bound = params | {"sources": sorted({(key[0], key[1]) for key in batch})}
        for row in await source_candidates.chunks_at(batch, _FIELDS, scope, bound, ch=ch):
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
