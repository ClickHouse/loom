"""A page store source's id pass (`kinds.notion.UnsharePass`): what stops a page unshared
from the integration being served past the source's unshare bound.

Each turn of a source that holds its own token goes on with the pass once it is due, half
a bound after the last one started (`kinds.notion.unshare_due`), after the turn's own
listing and within the pass's budget. The pass lists the page ids the search returns,
fetching no page, then looks up each stored page the search did not return, at most
`kinds.notion.lookup_cap` of them a pass, the rest left to a later pass. A page the store
answers not found, in the trash or archived is retired, recorded as decided by `lookup`;
one it answers otherwise is kept, since the store documents its search as incomplete:
absence alone retires nothing. A page stored at more than one address is decided once
each of its copies is. A page whose retirement already waits on a legal hold is decided,
and no pass looks it up again. A lookup that fails decides nothing: its page joins
`UnsharePass.failing` and is asked again by the pass's next turns, after the pages not yet
asked, until the next pass is due; once only such pages are left then, the pass ends and
leaves them to a later one, so pages the store keeps failing hold back no other. The
search cursor, the stored pages listed so far (`kinds.notion.UNSHARE_SEEN`) and the pages
left to look up live in the sync state, so a rate limit, a refused token or the end of the
pass's time stops the pass and the next turn resumes it. A rate limit or the end of the
time stops the pass alone: the turn keeps what its own reading completed (its stamp, a
full listing's retirement), and a leg after the pass waits out the budget's pause or meets
the time's end itself. A refused token ends the turn.

Pages a pass leaves to a later one are looked up in rounds, each pass starting after the
page the last one reached: a round ends in the pass whose lookups reach the page it
started after, and that pass starts the next. Every turn measures the source against its
bound, whether or not the pass ran: a page unshared after a pass listed it is left to the
next pass, so a source is overdue once more than the bound has passed since its last pass
started, or, while pages wait, since the start of the first pass of the last round to end
(before one has, of the pass before the first that left pages), or for a page whose
lookup failed, since what the bound counted from when it first failed. A page retired more
than the bound after that time may have been served past it. Each logs a WARNING naming
the source, never a page, which `loom.knowledge.unshare_pass_overdue_seconds` and
`loom.knowledge.unshare_bound_missed` cannot name.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from server.clients import notion
from server.clients._checked_access import Credential
from server.core.datetimes import parse_iso_aware
from server.knowledge.app import document_removals, source_draw
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.kinds.notion import UNSHARE, UNSHARE_SEEN, UnsharePass
from server.knowledge.domain.sources import KnowledgeSource, home
from server.observability import metrics

log = logging.getLogger("loom.knowledge.source_sync")

Answer = Literal["gone", "kept", "failed"]


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.replace(microsecond=0).isoformat()


def _runs(src: KnowledgeSource) -> bool:
    """Whether the source keeps an id pass: one that holds its own token."""
    return src.credential_mode == "shared"


async def id_pass(
    src: KnowledgeSource,
    token: Credential,
    detail: Mapping[str, Any],
    run: sync.Pass,
    result: sync.TurnResult,
) -> set[str]:
    """Go on with the source's id pass when it is due and the turn has not stopped, as far
    as the pass's budget lets it, then measure the source against its bound; the pass's
    state goes into `result.kind_state`. Answers the stored pages its lookups found gone
    this turn. Needs the turn's read of every copy."""
    if not _runs(src) or result.copies is None:
        return set()
    bound = int(kinds.option(src, kind.UNSHARE_BOUND.key))
    p = UnsharePass.of(detail.get(UNSHARE))
    stored = {d["file_id"] for d in result.copies}
    p.pages = len(stored)
    p.smallest_bound_s = kind.unshare_min_bound(
        p.pages, p.listed, source_draw.default_rps(src, notion.DOCUMENTED)
    )
    now = _now()
    gone: set[str] = set()
    if _fit(result) and kind.unshare_due(p, bound, now):
        t = _PassTurn(src, token, run, result, p, bound, seen=_seen(detail.get(UNSHARE_SEEN)))
        if await _advance_pass(t, stored, now):
            _done(p)
        result.kind_state[UNSHARE_SEEN] = dict.fromkeys(sorted(t.seen), 1)
        gone = {i for i, answer in t.answers.items() if answer == "gone"}
    _record(src, p, bound, result)
    return gone


def _seen(raw: Any) -> set[str]:
    """The stored pages the pass's search listed in earlier turns, as the state keeps them."""
    return {str(k) for k in raw} if isinstance(raw, Mapping) else set()


def measure(src: KnowledgeSource, detail: Mapping[str, Any], result: sync.TurnResult) -> None:
    """Measure a source whose turn stopped before its id pass against its bound, its pass
    as stored: a source that never ran one has nothing to measure."""
    if not _runs(src) or UNSHARE in result.kind_state or UNSHARE not in detail:
        return
    bound = int(kinds.option(src, kind.UNSHARE_BOUND.key))
    _record(src, UnsharePass.of(detail.get(UNSHARE)), bound, result)


async def _advance_pass(t: _PassTurn, stored: set[str], now: datetime) -> bool:
    """The pass as far as this turn takes it, from its stored step; True once it is done. A
    source that stores no page has nothing to look up, and asks nothing."""
    p = t.p
    if p.step == "done":
        p.step, p.started_at, p.cursor, p.listing = "pages", _iso(now), "", 0
    if not stored:
        p.missing, p.deferred, p.failing, t.seen = [], 0, {}, set()
        return True
    if p.step == "pages":
        if not await _list(t, stored):
            return False
        _to_look_up(t, stored, await _waiting(t))
    return await _look_up(t, now)


def _done(p: UnsharePass) -> None:
    """The pass is done, and every page unshared before it started is retired but those it
    left undecided (`UnsharePass.failing`): with pages left to a later pass, the one that
    starts a round counts the bound from the round it ends (`UnsharePass.round_since`), or
    when it starts the first, from the pass before; one that leaves none counts it from its
    own start."""
    if not p.deferred:
        p.deferred_since = p.round_from = p.round_since = ""
    elif p.starts_round:
        before = p.decided_since()
        p.deferred_since = p.round_since or (_iso(before) if before else "")
        p.round_since = p.started_at
    p.starts_round = False
    p.step, p.covered_from, p.done_at = "done", p.started_at, _iso(_now())
    p.cursor, p.missing = "", []


def _fit(result: sync.TurnResult) -> bool:
    """Whether the turn may go on with the pass: only while its status is `ok` or `failed`.
    A rate limit, a refused token or a dependency hold that stops the turn sets another."""
    return result.status in ("ok", "failed")


def _record(src: KnowledgeSource, p: UnsharePass, bound: int, result: sync.TurnResult) -> None:
    """The pass into the turn's state, with when the source passes its bound; and the
    WARNING of a source past it."""
    since = p.since()
    p.due_by = _iso(since + timedelta(seconds=bound)) if since is not None else ""
    if (over := kind.unshare_overdue_s(p, bound, _now())) > 0:
        log.warning(
            "unshare pass of %s/%s/%s overdue: %d s past the bound",
            src.org,
            src.namespace,
            src.name,
            over,
        )
    result.kind_state[UNSHARE] = p.state()


@dataclass
class _PassTurn:
    """The id pass in one turn: what the turn gives it and what its requests found."""

    src: KnowledgeSource
    token: Credential
    run: sync.Pass
    result: sync.TurnResult
    p: UnsharePass
    bound: int
    # The stored pages the pass's search has listed, this turn and the earlier ones.
    seen: set[str] = field(default_factory=set)
    # Each looked-up page's answer, by id.
    answers: dict[str, Answer] = field(default_factory=dict)


async def _list(t: _PassTurn, stored: set[str]) -> bool:
    """The search's page ids from the stored cursor, a request at a time while the pass's
    time lasts, those of `stored` pages into `seen`: only a stored page's absence is looked
    up. True once the search has no page left. A cursor the store refuses (400) starts the
    listing over, once a turn; a failure leaves the pass for the next turn (`_stop`)."""
    p = t.p
    restarted = False
    while True:
        if t.run.budget.exhausted():
            return False
        try:
            found = await notion.search(t.token, object_type="page", cursor=p.cursor)
        except notion.VendorError as e:
            if e.status == 400 and p.cursor and not restarted:
                # An expired cursor: the listing starts over, its ids kept, its count not.
                # Once: a store that refuses every cursor would spend the turn's time.
                p.cursor, p.listing, restarted = "", 0, True
                continue
            _stop(t, e)
            return False
        t.seen.update(i for o in found.results if (i := str(o.get("id") or "")) in stored)
        p.listing += len(found.results)
        p.cursor = found.next_cursor
        if not p.cursor:
            return True


async def _waiting(t: _PassTurn) -> set[str]:
    """The stored pages each of whose copies already waits on a legal hold to be retired:
    decided, so they take none of a pass's lookups (`sync.retire_absent` settles them
    unasked) and none waits for one."""
    waiting = await document_removals.deferred_uris(
        t.src.org, home(t.src)[0], source_name=t.src.name
    )
    if not waiting:
        return set()
    held: set[str] = set()
    free: set[str] = set()
    for d in t.result.copies or ():
        (held if d["source_uri"] in waiting else free).add(d["file_id"])
    return held - free


def _to_look_up(t: _PassTurn, stored: set[str], waiting: set[str]) -> None:
    """The listing is done: the stored pages it did not list, but those `waiting` on a hold,
    become the pass's lookups, those after the page the last pass reached first,
    `lookup_cap` of them at most; the rest are left to a later pass. A page a pass left
    undecided that is listed again, no longer stored or waiting is decided. A pass that
    leaves pages other than those starts a round of lookups when none is under way, or
    when its lookups reach the page the one under way started after."""
    p = t.p
    left = stored - t.seen - waiting
    p.failing = {i: at for i, at in p.failing.items() if i in left}
    absent = sorted(left)
    after = [i for i in absent if i > p.looked_up_to]
    ordered = after + absent[: len(absent) - len(after)]
    cap = kind.lookup_cap(len(stored))
    # A page a pass left undecided counts from its own time, outside the rounds.
    p.missing, p.deferred = ordered[:cap], sum(i not in p.failing for i in ordered[cap:])
    if p.deferred and (not p.round_since or _reaches(p.round_from, p.looked_up_to, ordered[cap])):
        p.round_from, p.starts_round = p.looked_up_to, True
    # The pass is not done until each of them is decided or left, so the next one starts
    # after the last.
    p.looked_up_to = p.missing[-1] if p.missing else p.looked_up_to
    p.step, p.cursor, t.seen = "lookup", "", set()
    p.listed, p.listing = p.listing, 0


def _reaches(mark: str, after: str, left: str) -> bool:
    """Whether `mark` lies strictly inside the circular id range from `after` to `left`:
    the span a pass's lookups covered, wrapping past the last id to the first."""
    return after < mark < left if after < left else mark > after or mark < left


async def _look_up(t: _PassTurn, now: datetime) -> bool:
    """Look up the pass's missing pages in order and retire the gone ones
    (`sync.retire_absent`, each recorded as decided by `lookup`), as many copies as the
    turn's document budget takes; True once each page is decided or left to a later pass.
    A page is decided once each of its copies is: one with a copy the turn did not reach,
    and every one when unread holds retired nothing, stays. A page whose lookup failed
    joins `UnsharePass.failing` and is asked again by the pass's next turns, after the
    pages not yet asked, until the next pass is due, half a bound after this one started;
    once only such pages are left then, the pass leaves them to a later one and ends. The
    end of the pass's time stops the lookups and leaves the turn uncut, as it leaves the
    listing: the pass keeps its place, and the turn what its own reading completed."""
    p, result = t.p, t.result
    if not p.missing:
        return True
    rank = {i: n for n, i in enumerate(p.missing)}
    copies = sorted(
        (d for d in result.copies or () if d["file_id"] in rank), key=lambda d: rank[d["file_id"]]
    )
    still_stored = {d["file_id"] for d in copies}
    # No more than the turn's remaining documents; a page with a copy past them waits for
    # a later turn. The time budget can still stop the lookups, and when they spend the
    # documents left, a retirement later in the turn is cut.
    judged = [] if t.run.budget.exhausted() else copies[: max(t.run.left, 0)]
    undecided = {d["file_id"] for d in copies[len(judged) :]}
    # A judged address the turn has not touched joins its addresses once retired.
    untouched = {d["source_uri"] for d in judged} - result.addresses_touched
    if judged:
        retired = await sync.retire_absent(
            t.src,
            {},
            lambda file_id: _gone(t, file_id),
            t.run,
            result,
            copies=judged,
            mechanism_of=lambda _file_id: "lookup",
            mark_cut=False,
        )
        undecided |= retired.undecided
    decided = {
        i
        for i in p.missing
        if i not in still_stored or (i not in undecided and t.answers.get(i) != "failed")
    }
    gone = [d for d in judged if t.answers.get(d["file_id"]) == "gone"]
    # A page this turn retired counts once, in the turn that decides it.
    _count_missed(
        t,
        {
            d["file_id"]
            for d in gone
            if d["file_id"] in decided
            and d["source_uri"] in untouched
            and d["source_uri"] in result.addresses_touched
        },
    )
    # The turn's own retirement leaves the gone pages' copies, those a hold keeps too.
    result.addresses_touched.update(d["source_uri"] for d in gone)
    for i in decided:
        p.failing.pop(i, None)
    p.missing = [i for i in p.missing if i not in decided]
    # The bound counts for a page whose lookup failed from what it counts from now, which
    # no turn of this pass moves, until a lookup or a listing decides it; an earlier
    # failure keeps its time.
    left_at = _iso(p.decided_since() or now)
    p.failing = {i: left_at for i in p.missing if t.answers.get(i) == "failed"} | p.failing
    # The pages not yet asked first, then those a lookup failed on, this turn's last.
    p.missing.sort(key=lambda i: (i in p.failing, t.answers.get(i) == "failed"))
    if p.missing and all(i in p.failing for i in p.missing) and _next_due(p, t.bound, now):
        p.missing = []  # left to a later pass
    if t.answers:
        log.info(
            "knowledge_source_sync: notion source %s id pass lookups: %s",
            t.src.source_id,
            " ".join(f"{k}={v}" for k, v in sorted(Counter(t.answers.values()).items())),
        )
    return not p.missing


def _next_due(p: UnsharePass, bound: int, now: datetime) -> bool:
    """Whether the pass after this one is due at `now`: half a bound after this one started."""
    began = parse_iso_aware(p.started_at)
    return began is None or now >= began + timedelta(seconds=bound / 2)


async def _gone(t: _PassTurn, file_id: str) -> bool | None:
    """Whether a stored page the search did not list is gone, by its own lookup, as
    `sync.retire_absent` asks: not found, in the trash or archived. A refusal keeps it; a
    failure keeps it and is asked again; a rate limit or a refused token ends the lookups,
    which would all meet it (`_stop`)."""
    if (known := t.answers.get(file_id)) is not None:
        return known == "gone"
    if not notion.valid_id(file_id):
        t.answers[file_id] = "kept"
        return False
    try:
        page = await notion.page(t.token, file_id)
    except notion.NotFound:
        t.answers[file_id] = "gone"
        return True
    except notion.VendorError as e:
        if notion.ends_turn(e):
            _stop(t, e)
            return None
        t.answers[file_id] = "kept" if e.refused else "failed"
        return False
    gone = bool(page.get("in_trash") or page.get("archived"))
    t.answers[file_id] = "gone" if gone else "kept"
    return gone


def _stop(t: _PassTurn, e: notion.VendorError) -> None:
    """A request of the pass failed on `e`: the pass stops, and the next turn resumes it. A
    refused token ends the turn. Any other failure, a rate limit among them, is the pass's
    alone, named in the turn's note: the turn keeps what its own reading completed (its
    stamp, its retirement), and a leg after the pass waits out the budget's pause itself."""
    if e.status == 401:
        t.result.fail("credential_invalid", sync.client_error(e))
    else:
        t.result.note = t.result.note or f"unshare id pass: {sync.client_error(e)}"


def _count_missed(t: _PassTurn, retired: set[str]) -> None:
    """The pages this turn retired, each once, more than the bound after what it counts
    from for them, which may have been served past it: counted, and logged naming the
    source. A page whose lookup failed counts from its own time (`UnsharePass.failing`),
    any other from `UnsharePass.decided_since` (the start of the last pass to end, or
    while pages wait, the start of the first pass of the last round to end). A source's
    first pass counts none."""
    p = t.p
    since = p.decided_since()
    if not retired or since is None or not p.covered_from:
        return
    now = _now()
    late: list[int] = []
    for i in retired:
        counted_from = parse_iso_aware(p.failing.get(i)) or since
        if (over := int((now - counted_from).total_seconds()) - t.bound) > 0:
            late.append(over)
    if not late:
        return
    p.missed += len(late)
    metrics.record_unshare_bound_missed(len(late))
    log.warning(
        "unshare pass of %s/%s/%s retired %d pages up to %d s past the bound",
        t.src.org,
        t.src.namespace,
        t.src.name,
        len(late),
        max(late),
    )


__all__ = ["id_pass", "measure"]
