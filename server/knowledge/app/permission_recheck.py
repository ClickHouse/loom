"""A search's live recheck of the caller's access to its top per-item hits.

`recheck_permissions: n` on `knowledge.search` and `search.query` asks the source, for
the first `n` hits of the served page whose access is checked per item (a hit served
from a mirror row, `_SearchHit._stored_at`), whether the caller may still read the item
now. The check is the live access re-read of a fresh read (`fresh.verify`), a round's
checks at once, ending before the deadline of the section that renders the page
(`deadline`).

A hit the caller can no longer read, as the item's current access list shows, leaves
the page without a count, with every other hit of its item and every copy of the item
folded into a kept hit (`alternates`), and so does every later hit of an item the
request's rechecks already found revoked (`revoked`); the next per-item hit on the page
takes its place and is rechecked in one more round, and the page is not refilled past
its own hits, so a render asks its sources about at most `2n` items in two rounds. A
search can render a page more than once (a widened, renewed or fallback render), and a
later render's places move past the items an earlier one found revoked, so the op counts
the items one page asks about over all its renders (`one_page`): at most `2n` in all. A
hit whose recheck gives no answer (an upstream rate limit, a source credential the upstream
refused, for every item or for this one, a deadline, the page's `2n` asks spent, a shared
source's copy of a kind whose reader reads no access list, a connected source's copy for
anyone but its owner, an observed source's copy, which no credential of the source reads
as its presenters, an item gone or moved upstream, a list the source withheld or access
evidence that cannot be read) is served as last synced and named in
`coverage.recheck_unavailable`, as is a hit that holds one of the first `n` places
without a recheck of the request that admitted its item: one that takes the place of a
hit the second round revoked, or one a later step of the answer moved there
(`served_notes`). `coverage.rechecked` is the served `n`, never the number of rechecks
that ran, so it says nothing of a drop. Namespace-wide copies and the copies folded into
a hit are never rechecked. On a page ordered by date, whose copies fold within its own
rows, a row folded into a hit left out that is of no revoked item is served again in its
own place (`readable_copies`).

A recheck makes no metric call: every per-item hit is rendered in private work. Its
`live.leg` audit row is filed under the copy's mirror, which no token reads, so a reader
of the collection cannot set its request's rechecks against the hits it was served.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final

from server.auth.jwt import AuthInfo
from server.core import cut_deadline, request_work
from server.core.fresh import Fresh, FreshItem, RecheckOutcome
from server.core.read_envelope import Applied, CoverageNotes
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import hit_documents
from server.knowledge.app.marks_read import Key
from server.knowledge.store.documents import PageDocument
from server.live.app import broker, fresh
from server.settings import settings
from server.settings.catalog import RECHECK_CEILING

# not a setting: what a section keeps after its rechecks to finish the render before its cut
RECHECK_TAIL_S: Final = 0.1
# not a setting: a page's first `n` places, then the hits that take a revoked one's place,
# so a render that loses every per-item hit upstream asks `2n` items in two round trips;
# `2n` is also the most a page asks about over all its renders (`one_page`)
_ROUNDS: Final = 2
# A fresh read's state as a recheck's outcome: `present` once the item's current list
# admitted the caller, `no_access` once the source showed the caller lost it. An item gone
# or moved upstream had no list read, so it gives no answer.
_OUTCOMES: Final[Mapping[str, RecheckOutcome]] = {"present": "admits", "no_access": "denies"}


@dataclasses.dataclass
class _Asked:
    """How many items the rechecks of one served page asked their sources about, over
    every render of the page (`one_page`)."""

    items: int = 0


_asked: ContextVar[_Asked | None] = ContextVar("loom_recheck_asked", default=None)


@contextmanager
def one_page() -> Iterator[None]:
    """Serve one page inside: its rechecks, in every render of it and in the tasks started
    inside, count the items they ask their sources about together, so `recheck_page` asks
    about at most `2n` for the page however many times it renders. A task copies the
    context, and the count is one object."""
    token = _asked.set(_Asked())
    try:
        yield
    finally:
        _asked.reset(token)


@dataclasses.dataclass
class Deferred:
    """Whether a recheck inside `deferring` left a copy unasked that it would have asked
    its source about (`recheck`)."""

    due: bool = False


_deferred: ContextVar[Deferred | None] = ContextVar("loom_recheck_deferred", default=None)


@contextmanager
def deferring() -> Iterator[Deferred]:
    """Inside the block, in this task and the tasks it starts, a recheck asks no source
    and keeps nothing for the request: each copy the request holds no outcome for is
    `unavailable`, as when the deadline is too close to ask, and the record the block
    yields notes that a source was due to be asked. For a read whose answer the request
    may not serve (`document_reads._marks_apart`): asking would run a leg, file its
    `live.leg` audit row and keep its outcome for the request whatever the answer serves,
    so a read whose answer is served and that left a source unasked is read again."""
    held = Deferred()
    token = _deferred.set(held)
    try:
        yield held
    finally:
        _deferred.reset(token)


def _take_ask(most: int) -> bool:
    """Whether the page served inside `one_page` may ask its source about one more item,
    which is then counted: not once it asked about `most`. True outside a page, where
    nothing is counted."""
    asked = _asked.get()
    if asked is None:
        return True
    if asked.items >= most:
        return False
    asked.items += 1
    return True


def clamp(requested: int) -> tuple[int, Applied | None]:
    """The `recheck_permissions` a search serves, at most
    `knowledge_search_recheck_max_items`, and the `applied` entry that names a lower one."""
    cap = settings.knowledge_search_recheck_max_items
    if requested <= cap:
        return requested, None
    return cap, Applied(
        field="recheck_permissions",
        requested=requested,
        served=cap,
        setting="knowledge_search_recheck_max_items",
    )


def deadline(*, waited: float = 0.0) -> float:
    """The monotonic instant a recheck started now must end by: at most
    `knowledge_live_search_timeout_s` less `waited` from now, as a fresh read, and inside a
    `search.query` section `RECHECK_TAIL_S` before the section is cut, so a hanging
    upstream costs the hit its recheck and never the section. The op's latency budget
    does not bound it: the upstream wait is a provider wait, which the budget leaves out.
    `waited` is what the read's earlier rechecks waited, so that together they wait at
    most the live timeout; a section's cut already counts that time."""
    left = cut_deadline.left_s() - RECHECK_TAIL_S
    timeout = settings.knowledge_live_search_timeout_s - waited
    return time.monotonic() + max(0.0, min(timeout, left))


def asks(auth: AuthInfo | None) -> bool:
    """Whether a recheck for the caller `auth` names asks any source: not under a bound
    audience, where `recheck` answers every target `unavailable`."""
    return not broker.request_reach(auth).audience


async def recheck(
    org: str,
    targets: Sequence[tuple[str, PageDocument]],
    *,
    auth: AuthInfo | None,
    deadline: float,
    most: int | None = None,
) -> list[RecheckOutcome]:
    """Whether the caller `auth` names may still read each of `targets`, each the
    namespace the caller addressed and the stored row of a hit the stored check admitted,
    as its source answers now: `denies` when the item's current access list leaves the
    caller out, `admits` when that list admits the caller, and `unavailable` when the
    source gave no answer by `deadline`, no list or evidence was read that shows either,
    the item is gone or moved upstream, or the row is no copy a reader re-reads in a
    mirror. Never raises but for the caller's own cancellation; writes no copy and serves
    no text.

    Each outcome is kept for the request (`request_work.recheck_outcomes`) by whom the
    item's list is checked for (`LiveReach.list_reader`) and the stored address, so a
    widened or renewed render of the same request asks no
    upstream twice, and two hits of one document make one recheck. Under a bound
    audience every target is `unavailable` and nothing is kept: the audience's admission
    checked more readers than a live re-read checks. A `deadline` too close for a leg to
    reach its upstream (`broker.reaches_upstream`) asks nothing: each target not yet
    kept is `unavailable`, and none is kept, so a render with more time left asks. With
    `most`, a target the page served inside `one_page` would ask about past the `most`
    items its renders asked about is `unavailable` with no call, and is not kept, so
    another page of the request asks. At most `RECHECK_CEILING` rechecks are in flight at
    once, the most a round of one search's `recheck_permissions` asks about, so a read
    that asks about many copies holds no more upstream calls open. Inside `deferring` it
    asks nothing and keeps nothing, and notes there when a copy it would ask about is
    due."""
    reach = broker.request_reach(auth)
    if reach.audience:
        return ["unavailable"] * len(targets)
    outcomes = request_work.recheck_outcomes()
    done = outcomes if outcomes is not None else {}
    reader, bot = reach.list_reader()
    slots = asyncio.Semaphore(RECHECK_CEILING)

    def at(row: PageDocument) -> tuple[str, str, str, str]:
        return reader, bot, row["namespace"], row["source_uri"]

    async def one(namespace: str, row: PageDocument) -> RecheckOutcome | None:
        item = _asked_item(org, namespace, row)
        if item is None:
            return "unavailable"
        # Counted before the first await, so concurrent asks never pass `most`; one past it
        # is not kept, so another page of the request asks.
        if most is not None and not _take_ask(most):
            return None
        async with slots:
            got = await fresh.verify(
                item, reach, deadline=deadline, audit_namespace=item.copy_namespace
            )
        return _OUTCOMES.get(got.state, "unavailable") if isinstance(got, Fresh) else "unavailable"

    todo = {key: (namespace, row) for namespace, row in targets if (key := at(row)) not in done}
    # A leg cut before its upstream call would still file a failed row under the mirror,
    # which the alert counts against the source.
    if todo and broker.reaches_upstream(deadline):
        if (deferred := _deferred.get()) is not None:
            deferred.due |= any(
                _asked_item(org, namespace, row) is not None for namespace, row in todo.values()
            )
            return [done.get(at(row), "unavailable") for _, row in targets]
        got = await asyncio.gather(*(one(namespace, row) for namespace, row in todo.values()))
        done.update(
            (key, outcome) for key, outcome in zip(todo, got, strict=True) if outcome is not None
        )
    return [done.get(at(row), "unavailable") for _, row in targets]


def _asked_item(org: str, namespace: str, row: PageDocument) -> FreshItem | None:
    """The copy `row` as `recheck` asks its source about it: one a reader re-reads in a
    mirror. None for a kind with no reader, or a copy outside a mirror, whose audit row
    would be filed under the collection: never asked."""
    item = fresh.item_of(org, namespace, row)
    return item if item is not None and item.mirrored else None


def revoked(auth: AuthInfo | None) -> set[Key]:
    """The stored addresses this request's rechecks found the caller `auth` names can no
    longer read. Every page the request serves leaves their hits out, one that rechecks
    nothing included, and so under an audience: the caller's own loss of an item leaves
    it out of what the caller and the audience may read."""
    return _answered(auth, "denies")


def _answered(auth: AuthInfo | None, outcome: RecheckOutcome) -> set[Key]:
    """The stored addresses this request's rechecks for the caller `auth` names answered
    with `outcome`; no admit under a bound audience, whose admission checked more readers
    than the caller's recheck did (`recheck`)."""
    outcomes = request_work.recheck_outcomes()
    if not outcomes:
        return set()
    reach = broker.request_reach(auth)
    if outcome == "admits" and reach.audience:
        return set()
    who = reach.list_reader()
    return {
        (namespace, uri)
        for (reader, bot, namespace, uri), got in outcomes.items()
        if (reader, bot) == who and got == outcome
    }


async def rows_to_recheck(
    org: str, hits: Sequence[_SearchHit], *, n: int, auth: AuthInfo | None
) -> dict[Key, PageDocument]:
    """The stored rows `recheck_page` may recheck on a page whose rows were not read for
    its hit fields, by stored address: of the per-item hits' addresses in served order,
    less those the request found revoked (`revoked`), the first `2n`, the most its two
    rounds ask about. One keyed read, no document text."""
    known = revoked(auth)
    keys = [
        key
        for key in dict.fromkeys(hit._stored_at for hit in hits if hit._stored_at is not None)
        if key not in known
    ][: _ROUNDS * n]
    if not keys:
        return {}
    rows = await hit_documents.page_rows(org, keys)
    return {(row["namespace"], row["source_uri"]): row for row in rows}


async def recheck_page(
    org: str,
    hits: list[_SearchHit],
    rows: Mapping[Key, PageDocument],
    *,
    n: int,
    auth: AuthInfo | None,
    deadline: float,
) -> list[_SearchHit]:
    """`hits`, in served order, less every hit of an item the caller can no longer read:
    one this request's rechecks found revoked before (`revoked`), wherever it ranks, or
    one these rechecks find. The first `n` per-item hits are rechecked at once, then in
    one more round the per-item hits that take the places of those that left. The page
    is not refilled past its own hits, and a place the second round frees goes to a hit
    no recheck asked. Inside `one_page` the page's renders ask about at most `2n` items
    together, and a hit past them gets no answer. A kept hit loses each copy of such an
    item folded into it (`alternates`). Each per-item hit of an item a recheck admitted
    is marked `_recheck_admitted`; one whose recheck gave no answer, whose row `rows`
    does not hold, or that no round reached, is not."""
    per_item = [(key, hit) for hit in hits if (key := hit._stored_at) is not None]
    known = revoked(auth)
    outcomes: dict[Key, RecheckOutcome] = {key: "denies" for key, _ in per_item if key in known}
    for _ in range(_ROUNDS):
        places = [(key, hit) for key, hit in per_item if outcomes.get(key) != "denies"][:n]
        todo = {key: hit for key, hit in places if key not in outcomes}
        if not todo:
            break
        readable = {
            key: (hit.namespace, row)
            for key, hit in todo.items()
            if (row := rows.get(key)) is not None
        }
        got = await recheck(
            org, list(readable.values()), auth=auth, deadline=deadline, most=_ROUNDS * n
        )
        outcomes.update(zip(readable, got, strict=True))
        for key in todo.keys() - readable.keys():
            outcomes[key] = "unavailable"
    for key, hit in per_item:
        hit._recheck_admitted = outcomes.get(key) == "admits"
    # A document keeps a hit per section: its hits past the first `n` leave with it, or
    # the page would serve text the source just refused, and so do its copies folded into
    # a kept hit (`dedupe`), which name its address.
    denied = known | {key for key, outcome in outcomes.items() if outcome == "denies"}
    kept = [hit for hit in hits if hit._stored_at not in denied]
    without_copies(kept, denied)
    return kept


def without_copies(hits: Iterable[_SearchHit], denied: AbstractSet[Key]) -> None:
    """Take each copy of an item at a stored address in `denied` off the `alternates`
    of `hits`: a copy names its item's address and title, and is counted in
    `dedupe_collapsed`."""
    if not denied:
        return
    for hit in hits:
        if any(alt._stored_at in denied for alt in hit.alternates):
            hit.alternates = [alt for alt in hit.alternates if alt._stored_at not in denied]


def left_out(
    page: Sequence[_SearchHit], rechecked: Sequence[_SearchHit], auth: AuthInfo | None
) -> tuple[list[_SearchHit], set[Key]]:
    """The hits of `page` that its recheck left out of `rechecked`, and the stored
    addresses of the items the caller `auth` names can no longer read: theirs, since a
    recheck leaves out only the hits of such an item, and those this request found
    revoked (`revoked`)."""
    kept_ids = {id(hit) for hit in rechecked}
    gone = [hit for hit in page if id(hit) not in kept_ids]
    return gone, revoked(auth) | {key for hit in gone if (key := hit._stored_at) is not None}


def readable_copies(
    cut: Sequence[_SearchHit], gone: Sequence[_SearchHit], denied: AbstractSet[Key]
) -> list[_SearchHit]:
    """The hits of `cut`, a page ordered by date as cut before its copies fold, that were
    folded into `gone`, the hits its recheck left out, and are of no item at a stored
    address in `denied` (`left_out`): rows of the page itself, which no later page reads,
    so the page serves them again in those hits' stead."""
    copies = {alt.ref for hit in gone for alt in hit.alternates}
    return [hit for hit in cut if hit.ref in copies and hit._stored_at not in denied]


def kept_of(cut: Sequence[_SearchHit], denied: AbstractSet[Key]) -> list[_SearchHit] | None:
    """The hits of `cut`, a page as cut before its copies fold, that the page serves once
    its recheck left out the items at the stored addresses in `denied` (`left_out`): every
    hit but theirs, the readable copies of the hits it left out being served again
    (`readable_copies`); None when every hit of `cut` is kept."""
    if not denied:
        return None
    kept = [hit for hit in cut if hit._stored_at not in denied]
    return None if len(kept) == len(cut) else kept


def page_notes(n: int, hits: Sequence[_SearchHit], auth: AuthInfo | None) -> CoverageNotes:
    """The coverage notes of a page rendered with `recheck_permissions: n`: `rechecked`
    the served `n`, the refs of its per-item hits and of those whose item a recheck
    admitted the caller `auth` names to (`item_notes`), and in `recheck_unavailable` those
    of the first `n` that none admitted."""
    notes = item_notes(hits, auth)
    notes.rechecked = n
    notes.recheck_unavailable = _unadmitted([hit.ref for hit in hits], n, notes)
    return notes


def item_notes(hits: Sequence[_SearchHit], auth: AuthInfo | None) -> CoverageNotes:
    """The coverage notes of `hits`: the refs of its per-item hits and of those whose item
    a recheck admitted the caller `auth` names to, this page's (`_recheck_admitted`) or
    another of the request's, so `served_notes` names each other one an answer serves in
    one of its first `rechecked` per-item places. A hit of an item the request admitted
    live is never named: one no round of its page reached, a copy a page ordered by date
    serves again, or a passage the glossary pass, which rechecks none, adds."""
    admitted = _answered(auth, "admits")
    per_item = [hit for hit in hits if hit._stored_at is not None]
    return CoverageNotes(
        per_item_refs={hit.ref for hit in per_item},
        admitted_refs={
            hit.ref for hit in per_item if hit._recheck_admitted or hit._stored_at in admitted
        },
    )


def served_notes(notes: CoverageNotes, refs: Sequence[str]) -> CoverageNotes:
    """`notes` naming in `recheck_unavailable` exactly the hits an answer serves, whose
    refs are `refs` in served order, that a recheck gave no answer for or that hold one
    of the first `rechecked` per-item places unadmitted: a hit the answer left out after
    its render is not named, and one a later step moved into its place is."""
    if not notes.rechecked and not notes.recheck_unavailable:
        return notes
    named = set(notes.recheck_unavailable).union(_unadmitted(refs, notes.rechecked or 0, notes))
    return dataclasses.replace(notes, recheck_unavailable=[ref for ref in refs if ref in named])


def _unadmitted(refs: Sequence[str], n: int, notes: CoverageNotes) -> list[str]:
    """The refs among `refs` that hold one of the first `n` per-item places (`notes`'
    `per_item_refs`) without a recheck that admitted their item."""
    places = [ref for ref in refs if ref in notes.per_item_refs][:n]
    return [ref for ref in places if ref not in notes.admitted_refs]


__all__ = [
    "RECHECK_TAIL_S",
    "Deferred",
    "asks",
    "clamp",
    "deadline",
    "deferring",
    "item_notes",
    "kept_of",
    "left_out",
    "one_page",
    "page_notes",
    "readable_copies",
    "recheck",
    "recheck_page",
    "revoked",
    "rows_to_recheck",
    "served_notes",
    "without_copies",
]
