"""Named document sets resolved under the caller's reach: the documents of one namespace,
and the mirrored copies of its sources the caller may read, that each set's fields keep,
as a `knowledge.search` with `order: "recent"` keeps them paged to its end.

A set holds no text. Each member is its address, title, tags, link and dates
(`DocSetRow`), read from its document row and kept as the set's form sends it
(`Encode`). Two passes fill a set, newest first in each:
the namespace's own documents (`search.recent_order`, `_PAGE` versions a read, each one
its source's head serves), then the mirrored copies a mirror pass admits for the caller
(`source_search.discover`). A document reachable both ways is counted once, as the
namespace's own, and a member whose document row is gone by the second read is left out.
A set stops at its document cap or its share of bytes (`Collected.more`), and a deadline
that cancels it keeps what it collected (`Collected.cut_off`). Every read runs as the
service user; the answer counts only what the caller may read. Under the Postgres
authority a call's reads count on one scan slot claim.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from server.core import pg, scan_slots
from server.core.datetimes import parse_iso_dt
from server.core.diagnostics import private_work
from server.core.errors import DocSetRefusedError, ValidationError
from server.core.evidence import clean_datetime, clean_time
from server.core.read_envelope import (
    Coverage,
    LegCoverage,
    LegState,
    WithheldReason,
    present_coverage,
)
from server.embedding import get_embedder
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import (
    copy_freshness,
    coverage_sources,
    coverage_tally,
    facet_reads,
    key_outputs,
    pg_serving,
    search,
    source_access,
    source_filter,
    source_search,
)
from server.knowledge.app.coverage_sources import Sources, SourcesUnread
from server.knowledge.app.knowledge_search import (
    by_creation,
    docset_of,
    kind_keys_of,
    query_words,
    scoped_query,
)
from server.knowledge.app.source_access import Admitted, ReadPlan
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.domain.date_range import date_range
from server.knowledge.domain.docset import DocSetRow, FacetPredicate
from server.knowledge.domain.document_access import public_tags
from server.knowledge.domain.documents import check_search_limits
from server.knowledge.domain.search_match import check_every_token
from server.knowledge.domain.source_fields import display_link
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents
from server.knowledge.store.source_candidates import Leg

# The most versions one read of the order statement returns; a set whose cap is lower
# reads one more than its cap. A deadline keeps every page read before it.
_PAGE = 1_000  # not a setting: a statement's page, its members read in one statement
# The longest title a member carries, in characters: at the largest cap a set stays near
# ten megabytes.
TITLE_CHARS = 512  # not a setting: the set's table holds no text, only what names it

# A member as its set's form sends it: its size in bytes and the value sent, encoded once.
Encode = Callable[[DocSetRow], tuple[int, Any]]


class Checked(NamedTuple):
    """A set's fields as a search ordered by date reads them, the words it matches
    (`knowledge_search.query_words`), the sources its `sources` and `kinds` select (None
    when it sends neither), the keys of its query's terms under the key kinds among its
    `kinds`, one of which each member's chunk holds (`kind_keys_of`), and its facet
    conditions as predicates over the stored values (`facet_reads.predicates`)."""

    asked: KnowledgeSearchInput
    words: list[str]
    chosen: SourceSelection | None
    kind_keys: tuple[str, ...] = ()
    facets: tuple[FacetPredicate, ...] = ()


@dataclass
class Collected:
    """What one set holds so far, by the address each member is served at, in the order
    it was kept. A cancelled set keeps what it held."""

    # Each member as the set's form sends it (`Encode`).
    rows: dict[str, Any] = field(default_factory=dict)
    # Of `rows`, the members only a mirror holds.
    from_mirrors: int = 0
    # The addresses left out for recording no creation time under `date: "created"`.
    no_created_at: set[str] = field(default_factory=set)
    # The size of `rows` in bytes, as `Encode` measures each.
    bytes: int = 0
    # More documents matched than the set holds: its cap or its share of bytes stopped it.
    more: bool = False
    # The deadline cancelled the set before it finished.
    cut_off: bool = False
    # How long the set took to resolve, in milliseconds.
    ms: int = 0
    # Every address read so far, kept or left out: another version of one is not read.
    seen: set[str] = field(default_factory=set, repr=False)


@dataclass(frozen=True)
class Resolved:
    """A request's sets and what its coverage reports of their reads."""

    sets: dict[str, Collected]
    # The sources of the namespace with their sync states, those the sets select when
    # every set filters by source, or `SourcesUnread`.
    sources: Sources
    # The copies the reads left out for their state, by reason (`coverage_tally`).
    withheld: dict[WithheldReason, int]
    # A mirror pass could not be read: its copies are in no set.
    mirror_unread: bool

    def coverage(self) -> Coverage:
        """The coverage of the sets' reads, as one documents leg: cut off when the
        deadline cut a set; partly searched when the mirror pass could not be read
        (`reach_unverified`), when a set stopped at its cap (`hits`) or when the source
        states could not be read (`sources_unread`), the first that holds; else searched.
        Its hits count the documents the sets hold, and its trimmed count the documents
        they left out for recording no creation time, each once."""
        sets = self.sets.values()
        documents = len({uri for s in sets for uri in s.rows})
        state: LegState = "partial"
        reason: str | None
        if any(s.cut_off for s in sets):
            state, reason = "cut_off", "deadline"
        elif self.mirror_unread:
            reason = "reach_unverified"
        elif any(s.more for s in sets):
            reason = "hits"
        elif isinstance(self.sources, SourcesUnread):
            reason = "sources_unread"
        else:
            state, reason = "searched", None
        leg = LegCoverage(leg="knowledge", state=state, reason=reason, hits=documents)
        no_created_at = len(set().union(*(s.no_created_at for s in sets)))
        return present_coverage(
            [leg],
            sources=[] if isinstance(self.sources, SourcesUnread) else self.sources,
            withheld=self.withheld,
            trimmed={"no_created_at": no_created_at} if no_created_at else None,
            empty=documents == 0,
            view="summary",
        )


async def check(org: str, namespace: str, specs: Mapping[str, DocSetSpec]) -> dict[str, Checked]:
    """Each set of `specs` as `resolve` reads it. What a search refuses of a set's fields
    is refused first, before any document is read, and the refusal names the set
    (`name`): an `until` earlier than `since`, a `match: "all"` over too many words, more
    `sources` or `kinds` than `search_sources_max`, and a source name the caller cannot
    read in `namespace` (`errors.unknown_source`), a key kind beside a query with no term
    (`key_kind_needs_query`), a facet condition as `knowledge.search` refuses it against
    the fields the namespace's sources declare, those the set selects when it filters by
    source (`facet_reads.predicates`); and a `query` with no letter or digit, which a
    search ordered by date reads as no query, so the set would hold every document. The
    namespace's sources, with the mirror a mirrored one keeps its copies in
    (`source_filter.selectable`), are read once, for every set that names any, the key
    kinds their profiles declare once, for every set whose `kinds` may name one
    (`source_filter.reads_key_kinds`), and the declared facet fields once for each
    selection of sources the sets with facets make."""
    found: tuple[KnowledgeSource, ...] | None = None
    declared: Mapping[tuple[str, str], frozenset[str]] | None = None
    facet_fields: dict[frozenset[tuple[str, str]] | None, facet_reads.DeclaredFields] = {}
    checked: dict[str, Checked] = {}
    for name, spec in specs.items():
        try:
            date_range(spec.since, spec.until)
            asked = _asked(org, namespace, spec)
            words = query_words(asked)
            if spec.query is not None and not words:
                raise DocSetRefusedError(
                    f"doc_sets names {name!r} with a query that holds no letter or digit, so "
                    "no word to match: send contains to match that text as a string, or "
                    "leave query out",
                    reason="doc_set_no_word",
                    name=name,
                )
            if spec.match == "all":
                check_every_token(words)
            chosen = None
            if spec.sources or spec.kinds:
                # top_k 0: a set names no page size of its own.
                check_search_limits(top_k=0, sources=spec.sources, kinds=spec.kinds)
                if found is None:
                    found = await source_filter.selectable(org, [namespace])
                if declared is None and source_filter.reads_key_kinds(spec.kinds):
                    declared = await key_outputs.declared_key_kinds(org, found)
                chosen = source_filter.select(
                    found, sources=spec.sources, kinds=spec.kinds, declared=declared
                )
            kind_keys = kind_keys_of(asked.query, chosen)
            facets: tuple[FacetPredicate, ...] = ()
            if spec.facets:
                pairs = None if chosen is None else chosen.named()
                if pairs not in facet_fields:
                    facet_fields[pairs] = await facet_reads.declared(
                        org, [namespace], sources=pairs
                    )
                facets = facet_reads.predicates(spec.facets, facet_fields[pairs])
        except ValidationError as e:
            e.extra["name"] = name
            raise
        checked[name] = Checked(asked, words, chosen, kind_keys, facets)
    return checked


async def resolve(
    org: str,
    namespace: str,
    checked: Mapping[str, Checked],
    *,
    cap: int,
    byte_cap: int,
    encode: Encode,
    timeout_s: float,
) -> Resolved:
    """Every set of `checked` (from `check`), read at once, each up to `cap` documents
    and `byte_cap` bytes as `encode` sends them. A set still reading after `timeout_s` is
    cancelled and keeps what it holds, `cut_off`; a set that raised fails the call with
    its error, and the others are cancelled. The namespace's source states are read
    beside the sets: when every set filters by source, those of the sources they select
    alone, as a search filtered by source lists them."""
    plan = await source_access.prepare(org, [namespace], keeps_stale=True)
    sets = {name: Collected() for name in checked}
    reads = {
        name: one
        for name, fields in checked.items()
        if (one := _reads(org, namespace, fields, plan, cap, byte_cap, encode))
    }
    with coverage_tally.collect() as tally:
        _, sources = await coverage_sources.beside(
            _read_all(org, plan, reads, sets, timeout_s),
            org,
            [namespace],
            mirrors=plan.searched_sources,
            selection=_selected(checked),
        )
    return Resolved(sets, sources, tally.counts(), plan.failed or plan.unread)


def _selected(checked: Mapping[str, Checked]) -> SourceSelection | None:
    """The sources the sets select, whose states alone judge them when every set filters
    by source; None when one does not."""
    chosen: list[KnowledgeSource] = []
    for fields in checked.values():
        if fields.chosen is None:
            return None
        chosen.extend(fields.chosen.sources)
    return SourceSelection.of(chosen)


async def _read_all(
    org: str,
    plan: ReadPlan,
    reads: Mapping[str, _Reads],
    sets: Mapping[str, Collected],
    timeout_s: float,
) -> None:
    """Every set's reads, one task a set, waited for as `_within` says. Under the Postgres
    authority they all count on one scan slot claim, and under a marked plan they run as
    private work: each task takes both from this block."""
    with private_work() if plan.marked else nullcontext(), scan_slots.counting(org):
        tasks = {
            name: asyncio.create_task(_timed(one, sets[name]), name="insights.doc_set")
            for name, one in reads.items()
        }
        await _within(tasks, sets, timeout_s)


async def _timed(reads: _Reads, out: Collected) -> None:
    started = time.monotonic()
    try:
        await reads.fill(out)
    finally:
        out.ms = int((time.monotonic() - started) * 1000)


async def _within(
    tasks: Mapping[str, asyncio.Task[None]], sets: Mapping[str, Collected], timeout_s: float
) -> None:
    """Wait for `tasks` until `timeout_s` or the first that raises; cancel the rest and
    wait for them, so no read outlives the call. A set cancelled at the deadline is
    `cut_off`; the first error, in set order, of the sets that raised is raised, each
    one's error read."""
    if not tasks:
        return
    try:
        done, pending = await asyncio.wait(
            tasks.values(), timeout=timeout_s, return_when=asyncio.FIRST_EXCEPTION
        )
    finally:
        running = [t for t in tasks.values() if not t.done()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
    errors = [
        error
        for task in tasks.values()
        if task in done and not task.cancelled() and (error := task.exception()) is not None
    ]
    for name, task in tasks.items():
        if task in pending:
            sets[name].cut_off = True
    if errors:
        raise errors[0]


class _Member(NamedTuple):
    """A version an order read returned, as `pg_serving` judges it, with the address it
    is served at (`source_uri`) and the row that stores it (`stored`)."""

    namespace: str
    source_uri: str
    revision: int
    doc_version: int
    dated_at: datetime | None
    stored: tuple[str, str]


@dataclass(frozen=True)
class _Reads:
    """One set's reads: its query, the plan its mirror pass reads under, and its caps."""

    org: str
    query: search.HybridSearchQuery
    plan: ReadPlan
    cap: int
    byte_cap: int
    encode: Encode
    # `since` or `until` compare creation times: a document that records none is left out.
    by_creation: bool

    async def fill(self, out: Collected) -> None:
        if await self._own(out) and self.plan.discovery_sources:
            await self._mirrored(out)

    async def _own(self, out: Collected) -> bool:
        """The namespace's own documents, page by page; whether the set has room left."""
        after = None
        while True:
            order = await search.recent_order(dataclasses.replace(self.query, after=after))
            versions = [
                _Member(
                    r["namespace"],
                    r["source_uri"],
                    int(r["revision"]),
                    int(r["doc_version"]),
                    parse_iso_dt(r["dated_at"]),
                    (r["namespace"], r["source_uri"]),
                )
                for r in order.rows
            ]
            if pg.enabled():
                # A search ordered by date serves the versions the heads serve, and under
                # the ClickHouse authority each document's row dated latest.
                versions, _ = await pg_serving.keep_served(self.org, versions)
            if not await self._keep(versions, out, mirrored=False):
                return False
            if order.cut_at is None:
                return True
            after = order.cut_at

    async def _mirrored(self, out: Collected) -> None:
        """The mirrored copies the caller may read of documents the set has not read. The
        pool counts copies, not documents, so one that fills may stop short of more: the
        set is then flagged as cut."""
        namespace = self.query.namespaces[0]
        filled: dict[Leg, Admitted] = {}
        pools = await source_search.discover(
            self.plan,
            self.query,
            legs=("recent",),
            limit=self.cap - len(out.rows) + 1,
            ordinary={(namespace, uri) for uri in out.seen},
            filled=filled,
        )
        copies = [
            _Member(
                *source_search.served_family(item),
                0,
                0,
                parse_iso_dt(item.candidate.get("dated_at")),
                (item.candidate["namespace"], item.candidate["source_uri"]),
            )
            for item in pools.get("recent", [])
        ]
        if await self._keep(copies, out, mirrored=True) and filled:
            out.more = True

    async def _keep(self, versions: Sequence[_Member], out: Collected, *, mirrored: bool) -> bool:
        """Keep, in order, the first version of each document the set has not read, with
        what its document row says, until the set is full; whether it has room left. A
        document a read has left out since the order read (`copy_freshness.kept_at`) is
        left out, as a search hit is."""
        fresh: dict[str, _Member] = {}
        for v in versions:
            if v.source_uri not in out.seen:
                fresh.setdefault(v.source_uri, v)
        if not fresh:
            return True
        served = set(await copy_freshness.kept_at(self.org, [v.stored for v in fresh.values()]))
        kept = [v for v in fresh.values() if v.stored in served]
        found = {
            (r["namespace"], r["source_uri"]): r
            for r in await documents.set_members(self.org, [v.stored for v in kept])
        }
        for v in kept:
            out.seen.add(v.source_uri)
            row = found.get(v.stored)
            if row is None:
                continue  # retired since the order read: fail closed
            created = _epoch(clean_datetime(row["created"]))
            if created is None and self.by_creation:
                out.no_created_at.add(v.source_uri)
                continue
            member = DocSetRow(
                source_uri=v.source_uri,
                title=str(row["title"])[:TITLE_CHARS],
                tags=tuple(public_tags([str(t) for t in row["tags"] or ()])),
                source_link=display_link(str(row["source_link"] or "")) or "",
                dated_at=_epoch(v.dated_at),
                created_at=created,
            )
            size, sent = self.encode(member)
            if len(out.rows) >= self.cap or out.bytes + size > self.byte_cap:
                out.more = True
                return False
            out.rows[v.source_uri] = sent
            out.bytes += size
            out.from_mirrors += int(mirrored)
        return True


def _reads(
    org: str,
    namespace: str,
    checked: Checked,
    plan: ReadPlan,
    cap: int,
    byte_cap: int,
    encode: Encode,
) -> _Reads | None:
    """The reads of one set; None when its source filter selects no source here."""
    if checked.chosen is not None and not checked.chosen.homes:
        return None
    # A page holds no more than the set keeps, and one version more, which tells it is full.
    query = _query(namespace, checked, top_k=min(_PAGE, cap + 1))
    return _Reads(org, query, plan, cap, byte_cap, encode, by_creation(checked.asked))


def _asked(org: str, namespace: str, spec: DocSetSpec) -> KnowledgeSearchInput:
    """`spec` as the `knowledge.search` of `namespace` ordered by date that lists it."""
    return KnowledgeSearchInput(
        org=org,
        namespace=namespace,
        query=spec.query or "",
        match=spec.match,
        contains=spec.contains,
        contains_whole=spec.contains_whole,
        tags=spec.tags,
        tags_every=spec.tags_every,
        uri_prefix=spec.uri_prefix,
        since=spec.since,
        until=spec.until,
        date=spec.date,
        order="recent",
        search_mode="lexical",
    )


def _query(namespace: str, checked: Checked, *, top_k: int) -> search.HybridSearchQuery:
    """The query the search of `checked.asked` reads its order statement with, `top_k`
    versions a page."""
    chosen = checked.chosen
    return scoped_query(
        checked.asked,
        [namespace],
        model=get_embedder().model_name,
        query_vec=[],
        top_k=top_k,
        words=checked.words,
        docset=dataclasses.replace(docset_of(checked.asked), facets=checked.facets),
        tokens=checked.words,
        recent=True,
        source_homes=chosen.homes if chosen is not None else (),
        kind_keys=checked.kind_keys,
    )


def _epoch(value: datetime | None) -> int | None:
    """`value` as UTC epoch seconds (`clean_time`); None for none and for a time before
    1971."""
    at = clean_time(value)
    return int(at.timestamp()) if at is not None else None


__all__ = ["TITLE_CHARS", "Checked", "Collected", "Encode", "Resolved", "check", "resolve"]
