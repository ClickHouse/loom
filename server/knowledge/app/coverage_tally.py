"""The readable copies one answer's reads left out, counted for its coverage.

An op that answers with coverage opens one tally around its reads (`collect`); every
read under it, in the tasks it starts too, adds the addresses it withheld for a reason
(`add_withheld`), and the answer counts each address once a reason
(`Tally.counts`). Outside an open tally a read counts nothing, and a statement that only
counts is not sent (`counting`). Only what the caller could read is added: a copy whose
access list excludes the caller is counted nowhere.

Under an audience the reads also count, under `audience`, the candidates of the namespaces
the caller reads and the audience does not. A count of them that fails, is not sent beside
the read it counts for, or is still running `COUNT_WAIT_S` after that read's page, leaves
the read served, is named in the answer's `degraded` and marks the tally
(`audience_count_failed`, `count_beside`); cut namespaces past the search's cap, which are
not read, mark it too (`note_audience_uncounted`), and so does what else the audience cost
a read that no count covers, such as the mirrored copies of the namespaces it reads.

Label admission, which runs outside the planes, notes through the request's reach the
labelled rows the audience cost a read under it: the shadows whose label sets the caller
reads and the audience does not (`reach.note_label_withheld`), which a search counts under
`label` and settles (`labels_counted`), and rows no read counts (`reach.note_uncounted`),
which mark the tally. A shadow a read left out and no count settled marks it too
(`Tally.audience_uncounted`). The leg then reports that it lost part of its scope to the
audience. A leg that ranks those candidates beside its page hands them over with the page
(`rank_withheld`); a search of several passes counts them once, after its last pass,
against the page its passes serve together (`passes`).

An assistant answer under an audience reads only its set, and its tool calls are requests
of their own under its token, so no tool read cuts the namespaces the audience cut from
the set: the answer holds them as its cut (`AnswerCut`) around each tool call
(`carrying`), and a read of a request made with that token counts, beside its page, the
candidates of theirs that rank onto that page into the answer's cut alone (`carried`,
`rank_withheld` with `carried`), and beside them, under `label`, the rows of the set
whose label sets name a namespace of the cut beside entries the token holds, which the
token's own label check leaves out and no count of the request sees
(`AnswerCut.labelled`). Such a count runs apart from the request (`apart`): it
serves, pools and notes nothing of the read's own, spends none of its item budget and
leaves its answer verified; and one that fails, is not sent or runs past the wait counts
nothing and marks nothing (`count_beside` with no provider). Only the answer's coverage
holds what it found, never a tool result its model reads.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace

from server.auth import fail_closed, namespace_labels, reach
from server.auth.context import current_auth
from server.core import naming, per_item_scope, request_work
from server.core.ch import pool_has_room
from server.core.read_envelope import WithheldReason
from server.observability import degradations

log = logging.getLogger(__name__)

# A withheld copy: its namespace and address.
Address = tuple[str, str]
# not a setting: how long a read waits, once its page is read, for the count of what the
# request's audience cut that runs beside it; a count still running then is stopped.
COUNT_WAIT_S = 0.25
# A leg's ranking of what an audience withheld (`rank_withheld`), by the leg, the reason
# it counts under, the namespaces its page served and whether it ranked the answer's cut.
_Leg = tuple[str, WithheldReason, tuple[str, ...], bool]


@dataclass
class Tally:
    """The addresses an answer's reads withheld, by reason."""

    withheld: dict[WithheldReason, set[Address]] = field(default_factory=dict)
    # A read marked part of what the request's audience withheld uncounted: how many is
    # unknown.
    uncounted: bool = False
    # The shadows whose rows a read left out for their label (`reach.note_label_withheld`),
    # and those a count read (`labels_counted`).
    labels_taken: set[str] = field(default_factory=set)
    labels_counted: set[str] = field(default_factory=set)
    # The namespaces whose mirrored sources a read for the audience asked about
    # (`mirrors_unasked`): an answer of several searches asks about each once.
    mirrors_asked: set[str] = field(default_factory=set)

    @property
    def audience_uncounted(self) -> bool:
        """Whether part of what the request's audience withheld went uncounted: a read
        marked it, or left out rows of a shadow for their label that no count read."""
        return self.uncounted or not self.labels_taken <= self.labels_counted

    def counts(self) -> dict[WithheldReason, int]:
        """How many distinct addresses were withheld, by reason; a reason with none is
        left out."""
        return {reason: len(held) for reason, held in self.withheld.items() if held}


_tally: ContextVar[Tally | None] = ContextVar("loom_coverage_tally", default=None)


@contextmanager
def collect(tally: Tally | None = None) -> Iterator[Tally]:
    """Count what the reads inside the block withhold into `tally`, a new one when None,
    and yield it: an answer whose reads run apart counts them into one tally. A task
    started inside shares it: a task copies the context, and the tally is one object. The
    labelled rows the audience cost a read inside are noted on it too
    (`reach.counting_uncounted`); a block opened inside counts its own reads alone."""
    tally = Tally() if tally is None else tally
    token = _tally.set(tally)
    try:
        with reach.counting_uncounted(functools.partial(_mark, tally), tally.labels_taken.update):
            yield tally
    finally:
        _tally.reset(token)


def _mark(tally: Tally) -> None:
    """Mark `tally` uncounted."""
    tally.uncounted = True


def counting() -> bool:
    """Whether a tally is open: what a read withholds is counted."""
    return _tally.get() is not None


def add_withheld(reason: WithheldReason, addresses: Iterable[Address]) -> None:
    """Count `addresses` withheld for `reason`; nothing without an open tally."""
    tally = _tally.get()
    if tally is not None:
        tally.withheld.setdefault(reason, set()).update(addresses)


def labels_counted(shadows: Iterable[str]) -> None:
    """Note that a count read the rows the request's audience withheld for their label
    in `shadows` (`label_scope.withheld_scope`), each added under `label`, so a read that
    left them out leaves the answer counted; nothing without an open tally."""
    tally = _tally.get()
    if tally is not None:
        tally.labels_counted.update(shadows)


def withheld() -> dict[WithheldReason, int]:
    """The open tally's counts so far; {} without one."""
    tally = _tally.get()
    return tally.counts() if tally is not None else {}


@dataclass(frozen=True)
class _Ranking:
    """A leg's candidates the request's audience withheld, beside the page it served."""

    # Each candidate's address and rank key, the higher ranked first.
    held: tuple[tuple[Address, float], ...]
    # The rank keys of the page the leg served.
    page: tuple[float, ...]
    top_k: int
    reason: WithheldReason = "audience"
    # The answer's cut the candidates are counted into (`rank_withheld`'s `carried`),
    # never the tally; None for a ranking of the request's own.
    into: AnswerCut | None = None


_passes: ContextVar[dict[_Leg, _Ranking] | None] = ContextVar(
    "loom_coverage_audience_passes", default=None
)


def rank_withheld(
    leg: str,
    namespaces: Iterable[str],
    held: Iterable[tuple[Address, float]],
    page: Iterable[float],
    top_k: int,
    *,
    reason: WithheldReason = "audience",
    carried: bool = False,
) -> None:
    """Count under `reason` each of the `held` candidates the request's audience
    withheld, each given with its rank key (the higher ranked first), that ranks at or
    above the `top_k`-th of the `page` keys the leg served over `namespaces`, or every one
    when the page holds fewer. Inside `passes()` the count waits for the block's end, and
    a later ranking of the same leg for the same reason over the same namespaces, a deeper
    page, replaces this one. `carried`: the candidates are of the answer's cut
    (`carried`), counted into it alone, never into the tally, and apart from the leg's
    own; nothing outside `carrying`."""
    into = _answer_cut.get() if carried else None
    if carried and into is None:
        return
    ranking = _Ranking(tuple(held), tuple(page), top_k, reason, into)
    pending = _passes.get()
    if pending is None:
        _count_ranked([ranking])
    else:
        pending[(leg, reason, tuple(namespaces), carried)] = ranking


@contextmanager
def passes() -> Iterator[None]:
    """Count what the audience withheld from the legs run inside the block once, when it
    ends: the passes of one search, whose pages are served together. Each leg's candidates
    of every pass for one reason are counted against its pages merged, at or above their
    `top_k`-th key for the smallest `top_k` of its passes, so a pass whose own page is
    short counts nothing the merged page outranks. Nothing is counted when the block
    raises."""
    pending: dict[_Leg, _Ranking] = {}
    token = _passes.set(pending)
    try:
        yield
    finally:
        _passes.reset(token)
    by_leg: dict[tuple[str, WithheldReason, bool], list[_Ranking]] = {}
    for (leg, reason, _namespaces, carried), ranking in pending.items():
        by_leg.setdefault((leg, reason, carried), []).append(ranking)
    for rankings in by_leg.values():
        _count_ranked(rankings)


def _count_ranked(rankings: list[_Ranking]) -> None:
    """Count the held candidates of one leg's `rankings` for one reason that rank at or
    above the `top_k`-th key of their pages merged, every one when those hold fewer."""
    top_k = min(ranking.top_k for ranking in rankings)
    page = sorted((key for ranking in rankings for key in ranking.page), reverse=True)
    floor = page[top_k - 1] if 0 < top_k <= len(page) else float("-inf")
    found = {address for ranking in rankings for address, key in ranking.held if key >= floor}
    into = rankings[0].into
    if into is None:
        add_withheld(rankings[0].reason, found)
    elif rankings[0].reason == "label":
        # A shadow row of a namespace the answer reads, labelled with the cut.
        into.labelled.update(found)
    else:
        # A shadow's chunk counts for its target, the namespace the cut names.
        into.found.update(a for a in found if naming.target_of(a[0]) in into.names)


def note_audience_uncounted() -> None:
    """Mark the open tally: part of what the request's audience withheld went uncounted.
    Nothing without an open tally."""
    tally = _tally.get()
    if tally is not None:
        _mark(tally)


def audience_count_failed(provider: str, reason: object) -> None:
    """A count of what the request's audience withheld failed or was not sent: name it in
    the answer's `degraded` (`<provider>: audience_uncounted`) and mark the open tally."""
    degradations.partial(provider, "audience_uncounted", reason)
    note_audience_uncounted()


def audience_uncounted() -> bool:
    """Whether part of what the request's audience withheld went uncounted under the open
    tally; False without one."""
    tally = _tally.get()
    return tally is not None and tally.audience_uncounted


@dataclass
class AnswerCut:
    """The namespaces an assistant answer's audience cut from what it was asked to read,
    each one its asker reads, and the candidates of theirs its tool reads ranked onto their
    pages (`rank_withheld` with `carried`). `labelled`: the shadow rows of the namespaces
    the answer reads that its tool reads ranked onto their pages under `label`, whose label
    sets name a namespace of the cut, so the asker reads them and the audience does not
    (`namespace_labels.judged_for_asker`). `token_id`: the answer token's id, the only
    credential whose requests count them (`carried`)."""

    org: str
    token_id: str
    names: tuple[str, ...]
    found: set[Address] = field(default_factory=set)
    labelled: set[Address] = field(default_factory=set)


# The cut of the answer whose tool call runs inside `carrying`; None elsewhere.
_answer_cut: ContextVar[AnswerCut | None] = ContextVar("loom_coverage_answer_cut", default=None)


@contextmanager
def carrying(cut: AnswerCut | None) -> Iterator[None]:
    """Hold `cut` for the request made inside the block: an answer's tool call, which runs
    in this process in a task that copies the block's context. None holds nothing."""
    token = _answer_cut.set(cut)
    try:
        yield
    finally:
        _answer_cut.reset(token)


def carried(org: str, *, besides: Collection[str], cap: int) -> tuple[str, ...]:
    """The namespaces of the answer's cut a read of this request counts apart, at most
    `cap` of them and none of `besides` (those it reads or counts as its own request's
    cut): those `carrying` holds, for a request in `org` made with the answer's own
    token, under its audience and an open tally; () for every other read."""
    cut = _answer_cut.get()
    if cut is None or cut.org != org or not cut.names or not counting() or not reach.narrowed():
        return ()
    auth = current_auth()
    if auth is None or auth.token_id != cut.token_id:
        return ()
    return tuple(ns for ns in cut.names if ns not in besides)[:cap]


async def apart[T](read: Awaitable[T]) -> T | None:
    """`read`, a count of the answer's cut, run apart from its request in a task of its
    own. Its label scopes are built, their gates checked and their items loaded in memos
    of their own (`namespace_labels.scopes_apart`), with the whole item budget. It reads
    the per-item rows the request serves, under the request's per-item scope, but checks
    their items as a read that serves none of them (`PerItemScope.checks_rows`) and counts
    none it leaves out: no check marks the request a mirrored read, and none runs only to
    fill a per-item entry that no answer carries. It notes no row served
    (`request_work.uncollected`), no namespace on the request's reach
    (`reach.noted_apart`) and nothing on the request's open count, since a tally of its
    own takes it; its degradation notes stay inside it; and a check it could not verify
    leaves the request's answer verified (`fail_closed.noting_unverified`). None when
    `read` raised or such a check could not verify: a count that may have missed rows
    counts nothing."""

    async def isolated() -> T | None:
        scope = replace(per_item_scope.current(), counts=False, checks_rows=True)
        with (
            request_work.uncollected(),
            per_item_scope.bound(scope, carries=False),
            namespace_labels.scopes_apart(),
            reach.noted_apart(),
            collect(),
            degradations.scoped(),
        ):
            try:
                found, unverified = await fail_closed.noting_unverified(read, apart=True)
            except Exception as e:  # noqa: BLE001 — a count of the answer's cut must not fail the request it runs beside
                log.debug("the answer's cut was not counted: %r", e)
                return None
        return None if unverified else found

    # A task copies the context, so what the count sets in it stays there.
    return await asyncio.ensure_future(isolated())


def mirrors_unasked(namespaces: Iterable[str]) -> list[str]:
    """Of `namespaces`, sorted, those whose mirrored sources no read under the open tally
    asked about yet, recorded as asked now; [] without an open tally."""
    tally = _tally.get()
    if tally is None:
        return []
    fresh = sorted(set(namespaces) - tally.mirrors_asked)
    tally.mirrors_asked.update(fresh)
    return fresh


def no_room(provider: str | None, slots: int) -> bool:
    """Whether the ClickHouse pool lacks a free slot for each of the `slots` statements a
    count sends at once (`pool_has_room`), so the count is not sent: named then for
    `provider` (`audience_count_failed`), or with no `provider`, a count of the answer's
    cut, named nowhere."""
    if pool_has_room(slots):
        return False
    if provider is not None:
        audience_count_failed(provider, f"no {slots} free ClickHouse pool slots")
    return True


async def count_beside[P, T](
    page: Awaitable[P],
    count: Callable[[], Awaitable[T]],
    *,
    provider: str | None,
    slots: int | None,
) -> tuple[P, T | None]:
    """`page`, read with `count()`, a count of what the request's audience withheld,
    beside it, and what that count returned: None when it was not sent, failed or ran past
    the wait. It is sent only when the ClickHouse pool has a free slot for each of the
    `slots` statements it sends at once (`no_room`); with `slots` None, `count()` asks the
    pool itself once it knows what it sends (`no_room` too). The page waits for it
    `COUNT_WAIT_S` at most once it is read, then stops it. A count not sent, failed or
    stopped leaves the page served and is named for `provider` (`audience_count_failed`);
    with no `provider`, a count of the answer's cut, it is named nowhere and marks
    nothing. A page that raises stops the count."""
    if slots is not None and no_room(provider, slots):
        return await page, None
    counting = asyncio.ensure_future(count())
    try:
        served = await page
    except BaseException:
        counting.cancel()
        await asyncio.gather(counting, return_exceptions=True)
        raise
    try:
        return served, await asyncio.wait_for(counting, COUNT_WAIT_S)
    except Exception as e:  # noqa: BLE001 — a count that fails must not fail the page it counts for
        if provider is not None:
            audience_count_failed(provider, e)
        return served, None
