"""A page store source's id pass (`kinds.notion.UnsharePass`): what stops a page unshared
from the integration being served past the source's unshare bound.

Each turn of a source that holds its own token goes on with the pass once it is due,
every half bound (`kinds.notion.unshare_due`), after the turn's own listing and within the
pass's budget. The pass lists the page ids the search returns, fetching no page, then looks
up each stored page the search did not return, at most `kinds.notion.lookup_cap` of them a
pass. A page the store answers not found, in the trash or archived is retired, recorded as
decided by `lookup`; one it answers otherwise is kept, since the store documents its search
as incomplete: absence alone retires nothing. A lookup that fails decides nothing and is
asked again by the next turn, and the pass is not done until every one is decided. The
search cursor, the ids listed so far and the pages left to look up live in the sync state,
so a rate limit, a refused token or the pass's budget stops the pass and the next turn
resumes it.

Every turn measures the source against its bound, whether or not the pass ran: a source
whose last pass ended more than the bound ago is overdue, and a page retired more than the
bound after the pass before it ended may have been served past it. Each logs a WARNING
naming the source, never a page, which `loom.knowledge.unshare_pass_overdue_seconds` and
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
from server.knowledge.app import source_draw
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_notion as pages
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.kinds.notion import UNSHARE, UnsharePass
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
) -> None:
    """Go on with the source's id pass when it is due and the turn has not stopped, as far
    as the pass's budget lets it, then measure the source against its bound; the pass's
    state goes into `result.kind_state`. Needs the turn's read of every copy."""
    if not _runs(src) or result.copies is None:
        return
    bound = int(kinds.option(src, kind.UNSHARE_BOUND.key))
    p = UnsharePass.of(detail.get(UNSHARE))
    stored = {d["file_id"] for d in result.copies}
    p.pages = len(stored)
    p.smallest_bound_s = kind.unshare_min_bound(
        p.pages, source_draw.default_rps(src, notion.DOCUMENTED)
    )
    now = _now()
    if _fit(result) and kind.unshare_due(p, bound, now):
        if await _go_on(_Pass(src, token, run, result, p, bound), stored, now):
            p.step, p.done_at, p.cursor, p.seen, p.missing = "done", _iso(_now()), "", [], []
    _record(src, p, bound, result)


def measure(src: KnowledgeSource, detail: Mapping[str, Any], result: sync.TurnResult) -> None:
    """Measure a source whose turn stopped before its id pass against its bound, its pass
    as stored: a source that never ran one has nothing to measure."""
    if not _runs(src) or UNSHARE in result.kind_state or UNSHARE not in detail:
        return
    bound = int(kinds.option(src, kind.UNSHARE_BOUND.key))
    _record(src, UnsharePass.of(detail.get(UNSHARE)), bound, result)


async def _go_on(t: _Pass, stored: set[str], now: datetime) -> bool:
    """One turn's go at the pass, from its stored step; True once it is done. A source
    that stores no page has nothing to look up, and asks nothing."""
    p = t.p
    if not stored:
        return True
    if p.step == "done":
        p.step, p.started_at, p.cursor = "pages", _iso(now), ""
    if p.step == "pages":
        if not await _list(t):
            return False
        _to_look_up(p, stored)
    return await _look_up(t)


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
class _Pass:
    """One turn's go at the id pass."""

    src: KnowledgeSource
    token: Credential
    run: sync.Pass
    result: sync.TurnResult
    p: UnsharePass
    bound: int
    # Each looked-up page's answer, by id.
    answers: dict[str, Answer] = field(default_factory=dict)
    # A rate limit or a refused token ended the turn during the lookups.
    stopped: bool = False


async def _list(t: _Pass) -> bool:
    """The search's page ids from the stored cursor into `seen`, a request at a time while
    the pass's time lasts; True once the search has no page left. A rate limit or a
    refused token ends the turn; any other failure leaves the pass for the next turn."""
    p, seen = t.p, set(t.p.seen)
    try:
        while True:
            if t.run.budget.exhausted():
                return False
            try:
                found = await notion.search(t.token, object_type="page", cursor=p.cursor)
            except notion.VendorError as e:
                if pages.ends_turn(e):
                    pages.fail_turn(t.result, e)
                    return False
                if e.status == 400 and p.cursor:
                    p.cursor = ""  # an expired cursor: the listing starts over, its ids kept
                    continue
                t.result.note = t.result.note or f"unshare id pass: {sync.client_error(e)}"
                return False
            seen.update(i for o in found.results if notion.valid_id(i := str(o.get("id") or "")))
            p.cursor = found.next_cursor
            if not p.cursor:
                return True
    finally:
        p.seen = sorted(seen)


def _to_look_up(p: UnsharePass, stored: set[str]) -> None:
    """The listing is done: the stored pages it did not list become the pass's lookups,
    those after the page the last pass reached first, `lookup_cap` of them at most."""
    listed = set(p.seen)
    absent = sorted(i for i in stored if i not in listed)
    after = [i for i in absent if i > p.looked_up_to]
    ordered = after + absent[: len(absent) - len(after)]
    cap = kind.lookup_cap(len(stored))
    p.missing, p.deferred = ordered[:cap], max(0, len(ordered) - cap)
    p.step, p.seen, p.cursor = "lookup", [], ""


async def _look_up(t: _Pass) -> bool:
    """Look up the pass's missing pages and retire the gone ones (`sync.retire_absent`,
    each recorded as decided by `lookup`), as many as the turn's document budget takes;
    True once each is decided. A page whose lookup failed, and one not reached, stays."""
    p, result = t.p, t.result
    wanted = set(p.missing)
    copies = [d for d in result.copies or () if d["file_id"] in wanted]
    held = {d["file_id"] for d in copies}
    if t.run.budget.exhausted() or t.run.left <= 0:
        p.missing = [i for i in p.missing if i in held]
        return not p.missing
    # Unread legal holds retire nothing: the lookups wait for a turn that reads them.
    if copies and await sync.turn_holds(t.src, result) is None:
        return False
    # Within the turn's documents, so the lookups do not mark the turn cut.
    judged, cut, removed = copies[: t.run.left], result.cut, result.removed
    await sync.retire_absent(
        t.src,
        {},
        lambda file_id: _gone(t, file_id),
        t.run,
        result,
        copies=judged,
        mechanism_of=lambda _file_id: "lookup",
    )
    reached = {d["file_id"] for d in judged}
    stopped = t.stopped or (result.cut and not cut) or not _fit(result)
    if asked := [i for i in p.missing if i in t.answers]:
        p.looked_up_to = asked[-1]
    p.missing = [
        i
        for i in p.missing
        if i in held
        and t.answers.get(i) not in ("gone", "kept")
        # One the retirement left without asking (deferred or written already) is decided.
        and (i not in reached or t.answers.get(i) == "failed" or (stopped and i not in t.answers))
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


async def _gone(t: _Pass, file_id: str) -> bool | None:
    """Whether a stored page the search did not list is gone, by its own lookup, as
    `sync.retire_absent` asks: not found, in the trash or archived. A refusal keeps it; a
    failure keeps it and is asked again; a rate limit or a refused token ends the turn."""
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
        if pages.ends_turn(e):
            pages.fail_turn(t.result, e)
            t.stopped = True
            return None
        t.answers[file_id] = "kept" if e.refused else "failed"
        return False
    gone = bool(page.get("in_trash") or page.get("archived"))
    t.answers[file_id] = "gone" if gone else "kept"
    return gone


def _count_missed(t: _Pass, retired: int) -> None:
    """The pages this turn retired more than the bound after the last pass ended, which
    may have been served past it: counted, and logged naming the source."""
    done = parse_iso_aware(t.p.done_at)
    if not retired or done is None:
        return
    late = int((_now() - done).total_seconds()) - t.bound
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
