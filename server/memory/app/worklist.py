"""A namespace's worklist: what waits for a person's decision, by kind.

A kind of live memory rows is read by the ranking statement, the most served key first.
Three statements make that part of the answer: the ranking read, the listed rows' own
usage totals, and, when no ranked row was served, one probe for whether the namespace
recorded any served read in the window. A failed statement fails the call: a list ordered
without its counts would be a wrong answer. A kind that is not a memory row is read by
its lister, after the statements and one lister after another; a lister that fails
makes its own kind unavailable and the others answer. A kind above the caller's role is
not read at all. Nothing is written.

A call holds one ClickHouse statement at a time, whatever kinds the table has: as many
calls as the pool has slots run at once with none waiting for a slot, and a kind added
to the table takes none from the calls beside it.

A lister's read runs once at a time for one kind, namespace, limit and read scope, and
for whether the call reads sequentially (`_shared`): the calls that ask for it while it
runs share the read after it, whoever makes them (`ANY_CALLER`), so forty of them at
once cost two reads of each kind and not forty. A note the read made (`degradations`)
is listed in each call it answers. Nothing is kept once they are answered.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta

from server.core.ch import own_write_reads, sequential_reads_active
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import LoomServerError
from server.identity.app.request_scope import request_scope
from server.identity.app.skill_worklist import waiting_drafts
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app.worklist import open_reports
from server.memory.api.models_stewardship import StewardshipItem
from server.memory.app import definition_disputes, stewardship
from server.memory.domain.definition_disputes import BOTH_STAND
from server.memory.domain.stewardship import WAITING_STATES
from server.memory.domain.worklist import (
    KINDS,
    Caller,
    Counted,
    Entry,
    Kind,
    Listed,
    NotListed,
    Waiting,
    may_list,
)
from server.memory.store import served, usage
from server.memory.store import worklist as store
from server.memory.store.lifecycle import served_rows
from server.memory.store.rows import version_time
from server.observability import degradations

log = logging.getLogger(__name__)

# What a lister answers for `(org, namespace, limit, caller)`: the kind's whole count,
# whether its read stopped at a scan cap, and at most `limit` entries in the kind's own
# order. A `limit` of 0 counts only.
_Read = tuple[int, bool, list[Entry]]
Lister = Callable[[str, str, int, Caller], Awaitable[_Read]]


def _waits_since(item: StewardshipItem) -> datetime:
    """Since when an item's review waits: the time its confirmed review ran out when it
    is overdue, the assignment when no review is recorded or the item is unavailable,
    else the last review. An item with no such time fails the kind: the time of the
    read would be served as a fact."""
    if item.state == "overdue":
        since = item.next_review_at
    elif item.state in ("missing", "never_reviewed") or item.last_review is None:
        since = item.assigned_at
    else:
        since = item.last_review.reviewed_at
    if since is None:
        raise LoomServerError(f"{item.target_key} is {item.state} with no time it waits since")
    return to_naive_utc(since)


async def _reviews(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's items under stewardship whose review waits for a person, in the
    order `stewardship.list` keeps. Every item is derived, so the count is exact; a read
    the list would fail (a head that moved, a namespace past the read's cap) fails here
    and leaves the kind unavailable."""
    now = naive_utc_now()
    derived = await stewardship.listed_attention(org, namespace, now)
    waits = sorted(
        (i for i in derived.items if i.state in WAITING_STATES), key=stewardship.listing_key
    )
    entries = [
        Entry(
            kind="review",
            target_kind=i.target_kind,
            target_key=i.target_key,
            agent=i.agent,
            # The target is the address `stewardship.review` takes.
            ref="",
            revision=None,
            state=str(i.state),
            label=i.target_key,
            waiting_since=_waits_since(i),
        )
        for i in waits[:limit]
    ]
    return len(waits), False, entries


# The longest label of a disputed name's entry, in characters.
_DISPUTE_LABEL_CHARS = 120


async def _definition_disputes(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The names whose current definitions disagree with nothing recorded that lets them
    both stand, in the order `memory.definitions.disputes` keeps. The read is the op's
    own, whole whatever the limit, and a read that left definitions or names uncompared
    makes the count a floor. An entry names the dispute's names and its state, and waits since
    its newest definition was written; it holds nothing of a definition."""
    # The caller's own revision is compared, as the op compares it.
    with own_write_reads():
        read = await definition_disputes.disputes(org, namespace, None)
    waits = [d for d in read.disputes if d.state not in BOTH_STAND]
    entries = []
    for d in waits[:limit]:
        label = ", ".join(d.names)
        if len(label) > _DISPUTE_LABEL_CHARS:
            label = label[: _DISPUTE_LABEL_CHARS - 1] + "…"
        entries.append(
            Entry(
                kind="definition_dispute",
                target_kind="definition",
                # Any name of a dispute is what the dispute read takes as `term`.
                target_key=d.names[0],
                agent="-",
                # No definition of the dispute is preferred, so no memory id is named.
                ref="",
                revision=None,
                state=d.state,
                label=label,
                waiting_since=version_time(max(c.version for c in d.claims)),
            )
        )
    return len(waits), read.capped or bool(read.unread_names), entries


# Kind name → the lister of a kind that is not a memory row. A lister of another plane
# lives in that plane's `app` package and is named here.
LISTERS: dict[str, Lister] = {
    "definition_dispute": _definition_disputes,
    "report": open_reports,
    "review": _reviews,
    "skill_draft": waiting_drafts,
}

# The kinds whose lister answers every caller of a namespace the same: one read of such
# a kind answers the calls of them all. The read of a kind not named here is shared by
# the calls of one caller only, so a lister that reads its caller is left out.
ANY_CALLER: frozenset[str] = frozenset({"definition_dispute", "report", "review", "skill_draft"})


async def _rows(
    org: str,
    namespace: str,
    since: date,
    limit: int,
    scope: ReadFilters,
    listed: frozenset[str],
) -> tuple[dict[str, int], list[Listed], bool]:
    """The memory-row kinds: each kind's whole count, the rows of the kinds in `listed`
    under the limit, and whether the namespace recorded a served read in the window."""
    # The statement has no count-only form: each kind's first row carries the kind's
    # whole count, so one row a kind answers the totals.
    ranked = await store.ranked(org, namespace, since, limit if listed else 1, scope=scope)
    totals = {str(r["kind"]): int(r["total"]) for r in ranked}
    # After the limit: a row whose head the Postgres authority no longer serves at this
    # version leaves the list and stays in its kind's count.
    kept = await served_rows([r for r in ranked if r["kind"] in listed])
    totals_by_id = await usage.used_harm_totals(org, namespace, [str(r["id"]) for r in kept])
    # A served count on any ranked row, listed or not, shows the namespace records served
    # reads; with none, the probe tells an unserved list from a namespace that records
    # nothing.
    recorded = any(int(r["served_count"]) > 0 for r in ranked) or await served.any_served(
        org, namespace, since
    )
    items: list[Listed] = []
    for r in kept:
        used, harm = totals_by_id.get(str(r["id"]), (0, 0))
        items.append(
            Listed(
                kind=str(r["kind"]),
                memory_key=str(r["memory_key"]),
                memory_id=str(r["id"]),
                version=int(r["version"]),
                agent=str(r["agent"]),
                user_id=str(r["user_id"]),
                session_id=str(r["session_id"]),
                source_class=str(r["source_class"]),
                sensitivity=str(r["sensitivity"]),
                updated_at=r["updated_at"],
                verified_by=str(r["verified_by"]),
                verified_at=r["verified_at"],
                served_count=int(r["served_count"]),
                served_agents=int(r["served_agents"]),
                last_served_at=r["last_served_at"],
                used_count=used,
                harm_count=harm,
            )
        )
    return totals, items, recorded


# What one read of a lister answers for: the kind, the arguments the lister's answer
# depends on (the caller only for a kind outside `ANY_CALLER`), the request's read scope
# and whether the request reads sequentially. Two calls with the same key are answered
# the same.
_ReadKey = tuple[str, str, str, int, Caller | None, ReadFilters, bool]
# What one read answers the calls that share it: the lister's answer and the notes the
# read made.
_Noted = tuple[_Read, list[degradations.Entry]]
# The read of a key that has not started: the calls that ask for it are answered by it.
_next: dict[_ReadKey, asyncio.Task[_Noted]] = {}
# The read of a key that runs: the one in `_next` starts when it ends.
_running: dict[_ReadKey, asyncio.Task[_Noted]] = {}
# How many calls wait for a read.
_waiting: dict[asyncio.Task[_Noted], int] = {}


async def _shared(key: _ReadKey, read: Callable[[], Awaitable[_Noted]]) -> _Noted:
    """What `read` answers, with one read of `key` running at a time in this process. A
    call that asks while one runs is answered by the read after it, with every other
    call that asked meanwhile. That read starts after the call asked, so it holds what
    the caller wrote before asking, as the call's own read would. It runs under the
    request of the call that asked first; a call that is cancelled leaves it running
    for the others, and it fails for each call it answers. A read whose every call was
    cancelled is cancelled: it must not hold the next one. The answer is shared, so no
    call writes to it."""
    turn = _next.get(key)
    if turn is None:
        turn = _next[key] = asyncio.create_task(_turn(key, read, _running.get(key)))
        turn.add_done_callback(lambda ended: _turn_ended(key, ended))
    _waiting[turn] = _waiting.get(turn, 0) + 1
    try:
        return await asyncio.shield(turn)
    finally:
        _waiting[turn] -= 1
        if not _waiting[turn]:
            del _waiting[turn]
            # Only a cancelled call leaves a read that has not ended.
            if not turn.done():
                # No later call joins it: that call would be cancelled with it.
                if _next.get(key) is turn:
                    del _next[key]
                turn.cancel()


async def _turn(
    key: _ReadKey, read: Callable[[], Awaitable[_Noted]], before: asyncio.Task[_Noted] | None
) -> _Noted:
    if before is not None:
        # Whatever it answers: its failure is for the calls it answers.
        await asyncio.wait([before])
    # A call that asks from here on is answered by the read after this one.
    _running[key] = _next.pop(key)
    return await read()


def _turn_ended(key: _ReadKey, ended: asyncio.Task[_Noted]) -> None:
    for turns in (_next, _running):
        if turns.get(key) is ended:
            del turns[key]
    if not ended.cancelled():
        ended.exception()  # read here: every call may have left before it failed


async def _noted(kind: str, org: str, namespace: str, limit: int, caller: Caller) -> _Noted:
    """A lister's answer with the notes its read made. The read runs under the request
    of one of the calls it answers, so the notes are kept out of that request's list:
    each call lists them when it takes the answer. A read that fails keeps none."""
    with degradations.scoped() as notes:
        return await LISTERS[kind](org, namespace, limit, caller), notes


async def _entries(
    kind: Kind, org: str, namespace: str, limit: int, caller: Caller
) -> _Read | NotListed:
    """One lister's answer with its read's notes listed in this call, or the kind as
    unavailable when its read fails."""
    try:
        key = (
            kind.kind,
            org,
            namespace,
            limit,
            None if kind.kind in ANY_CALLER else caller,
            request_scope(),
            # Under the Postgres authority a call that waited at the barrier reads
            # sequentially, and shares no read with a call that does not.
            sequential_reads_active(),
        )
        answer, notes = await _shared(key, lambda: _noted(kind.kind, org, namespace, limit, caller))
        degradations.restore(notes)
        return answer
    except Exception as e:  # noqa: BLE001 — one kind's read must not hide the others
        log.warning("worklist kind %s could not be read: %s", kind.kind, type(e).__name__)
        code = e.code if isinstance(e, LoomServerError) else LoomServerError.code
        # The answer names the kind and the code in `not_listed`; the note says the answer
        # is smaller than the whole.
        degradations.partial("namespace.worklist", "kind_unavailable", kind.kind)
        return NotListed(kind.kind, "unavailable", kind.listing_role, code)


async def waiting(
    org: str,
    namespace: str,
    window_days: int,
    limit: int,
    scope: ReadFilters,
    *,
    caller: Caller,
    kinds: list[str] | None,
) -> Waiting:
    """Each kind the caller may list with its whole count, and at most `limit` rows or
    entries of each kind `kinds` names (every kind when it is None), in kind order. The
    window is `window_days` UTC days, today included."""
    # The served rows' `day` is the UTC date the server wrote; the cutoff is bound in it
    # too, whatever the ClickHouse server's own zone.
    since = naive_utc_now().date() - timedelta(days=window_days)
    known = {k.kind for k in KINDS}
    readable = [k for k in KINDS if may_list(k, caller)]
    named = {k.kind for k in readable} if kinds is None else set(kinds)
    listers = [k for k in readable if not k.row]
    rows = frozenset(k.kind for k in readable if k.row and k.kind in named)
    # The memory rows, then the listers: one statement at a time. A failed row statement
    # fails the call before any lister reads.
    totals, items, recorded = await _rows(org, namespace, since, limit, scope, rows)
    answers = [
        await _entries(k, org, namespace, limit if k.kind in named else 0, caller) for k in listers
    ]
    read = dict(zip((k.kind for k in listers), answers, strict=True))
    counted: list[Counted] = []
    entries: list[Entry] = []
    not_listed: list[NotListed] = []
    for k in KINDS:
        answer = read.get(k.kind)
        if k not in readable:
            not_listed.append(NotListed(k.kind, "role", k.listing_role, ""))
        elif k.row:
            counted.append(Counted(k, totals.get(k.kind, 0), False))
        elif isinstance(answer, NotListed):
            not_listed.append(answer)
        elif answer is not None:
            counted.append(Counted(k, answer[0], answer[1]))
            entries.extend(answer[2])
    order = {k.kind: n for n, k in enumerate(KINDS)}
    return Waiting(
        kinds=counted,
        # The statement orders by served reads across kinds; the sort is stable, so a
        # kind keeps the statement's order.
        items=sorted(items, key=lambda item: order[item.kind]),
        entries=entries,
        not_listed=not_listed,
        unknown_kinds=list(dict.fromkeys(n for n in kinds or () if n not in known)),
        served_recorded=recorded,
    )
