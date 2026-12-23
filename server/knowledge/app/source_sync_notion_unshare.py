"""A page store source's id pass (`kinds.notion.UnsharePass`): what stops a page unshared
from the integration being served past the source's unshare bound.

Each turn of a source that holds its own token goes on with the pass once it is due, half
a bound after the last one started (`kinds.notion.unshare_due`), after the turn's own
listing and within the pass's budget. The pass lists the page ids the search returns,
fetching no page, then looks up each stored page the search did not return, at most
`kinds.notion.lookup_cap` of them a pass, the rest left to a later pass. A page the store
answers not found, in the trash or archived is retired, recorded as decided by `lookup`;
one it answers otherwise is kept, since the store documents its search as incomplete:
absence alone retires nothing. A lookup that fails decides nothing and is asked again by
the next turn, and the pass is not done until every one is decided. The search cursor, the
stored pages listed so far (`kinds.notion.UNSHARE_SEEN`) and the pages left to look up
live in the sync state, so a rate limit, a refused token or the end of the pass's time
stops the pass and the next turn resumes it. A rate limit or the end of the time stops the
pass alone: the turn keeps what its own reading completed (its stamp, a full listing's
retirement), and a leg after the pass waits out the budget's pause or meets the time's end
itself. A refused token ends the turn.

Pages a pass leaves to a later one are looked up in rounds, each pass starting after the
page the last one reached: a round ends in the pass whose lookups reach the page it
started after, and that pass starts the next. Every turn measures the source against its
bound, whether or not the pass ran: a page unshared after a pass listed it is left to the
next pass, so a source is overdue once more than the bound has passed since its last pass
started, or, while pages wait, since the start of the first pass of the last round to end
(before one has, of the pass before the first that left pages). A page retired more than
the bound after that time may have been served past it. Each logs a WARNING naming the
source, never a page, which `loom.knowledge.unshare_pass_overdue_seconds` and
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
from server.knowledge.app import source_draw
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.kinds.notion import UNSHARE, UNSHARE_SEEN, UnsharePass
from server.knowledge.domain.sources import KnowledgeSource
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
        p.missing, p.deferred, t.seen = [], 0, set()
        return True
    if p.step == "pages":
        if not await _list(t, stored):
            return False
        _to_look_up(t, stored)
    return await _look_up(t)


def _done(p: UnsharePass) -> None:
    """The pass is done, and every page unshared before it started is retired: with pages
    left to a later pass, the one that starts a round counts the bound from the round it
    ends (`UnsharePass.round_since`), or when it starts the first, from the pass before;
    one that leaves none counts it from its own start."""
    if not p.deferred:
        p.deferred_since = p.round_from = p.round_since = ""
    elif p.starts_round:
        before = p.since()
        p.deferred_since = p.round_since or (_iso(before) if before else "")
        p.round_since = p.started_at
    p.starts_round = False
    p.step, p.covered_from, p.done_at = "done", p.started_at, _iso(_now())
    p.cursor, p.missing = "", []


def _fit(result: sync.TurnResult) -> bool:
    """Whether the turn may go on with the pass: nothing stopped it (a rate limit, a refused
    token, a dependency hold)."""
    return result.status in ("ok", "failed") and not result.hold_stops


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


def _to_look_up(t: _PassTurn, stored: set[str]) -> None:
    """The listing is done: the stored pages it did not list become the pass's lookups,
    those after the page the last pass reached first, `lookup_cap` of them at most; the
    rest are left to a later pass. A pass that leaves some starts a round of lookups when
    none is under way, or when its lookups reach the page the one under way started after."""
    p = t.p
    absent = sorted(stored - t.seen)
    after = [i for i in absent if i > p.looked_up_to]
    ordered = after + absent[: len(absent) - len(after)]
    cap = kind.lookup_cap(len(stored))
    p.missing, p.deferred = ordered[:cap], max(0, len(ordered) - cap)
    if p.deferred and (not p.round_since or _reaches(p.round_from, p.looked_up_to, ordered[cap])):
        p.round_from, p.starts_round = p.looked_up_to, True
    # The pass is not done until each of them is decided, so the next one starts after.
    p.looked_up_to = p.missing[-1] if p.missing else p.looked_up_to
    p.step, p.cursor, t.seen = "lookup", "", set()
    p.listed, p.listing = p.listing, 0


def _reaches(mark: str, after: str, left: str) -> bool:
    """Whether `mark` lies strictly inside the circular id range from `after` to `left`:
    the span a pass's lookups covered, wrapping past the last id to the first."""
    return after < mark < left if after < left else mark > after or mark < left


async def _look_up(t: _PassTurn) -> bool:
    """Look up the pass's missing pages in order and retire the gone ones
    (`sync.retire_absent`, each recorded as decided by `lookup`), as many as the turn's
    document budget takes; True once each is decided. A page whose lookup failed, one not
    reached and every one when unread holds retired nothing stay. The end of the pass's
    time stops the lookups and leaves the turn uncut, as it leaves the listing: the pass
    keeps its place, and the turn what its own reading completed."""
    p, result = t.p, t.result
    if not p.missing:
        return True
    rank = {i: n for n, i in enumerate(p.missing)}
    copies = sorted(
        (d for d in result.copies or () if d["file_id"] in rank), key=lambda d: rank[d["file_id"]]
    )
    still_stored = {d["file_id"] for d in copies}
    # No more than the turn's remaining documents. The time budget can still stop the
    # lookups, and when they spend the documents left, a retirement later in the turn is cut.
    judged = [] if t.run.budget.exhausted() else copies[: max(t.run.left, 0)]
    settled: set[str] = set()
    removed = result.removed
    if judged:
        _, settled = await sync.retire_absent(
            t.src,
            {},
            lambda file_id: _gone(t, file_id),
            t.run,
            result,
            copies=judged,
            mechanism_of=lambda _file_id: "lookup",
            mark_cut=False,
        )
    p.missing = [
        i
        for i in p.missing
        if i in still_stored and i not in settled and t.answers.get(i) not in ("gone", "kept")
    ]
    gone = [d["source_uri"] for d in judged if t.answers.get(d["file_id"]) == "gone"]
    # The turn's own retirement leaves them: they are decided.
    result.addresses_touched.update(gone)
    _count_missed(t, result.removed - removed)
    if t.answers:
        log.info(
            "knowledge_source_sync: notion source %s id pass lookups: %s",
            t.src.source_id,
            " ".join(f"{k}={v}" for k, v in sorted(Counter(t.answers.values()).items())),
        )
    return not p.missing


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


def _count_missed(t: _PassTurn, retired: int) -> None:
    """The pages this turn retired more than the bound after what it is counted from
    (`UnsharePass.since`: the start of the last pass to end, or while pages wait, the start
    of the first pass of the last round to end), which may have been served past it:
    counted, and logged naming the source. A source's first pass counts none."""
    since = t.p.since() if t.p.covered_from else None
    if not retired or since is None:
        return
    late = int((_now() - since).total_seconds()) - t.bound
    if late <= 0:
        return
    t.p.missed += retired
    metrics.record_unshare_bound_missed(retired)
    log.warning(
        "unshare pass of %s/%s/%s retired %d pages up to %d s past the bound",
        t.src.org,
        t.src.namespace,
        t.src.name,
        retired,
        late,
    )


__all__ = ["id_pass", "measure"]
