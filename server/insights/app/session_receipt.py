"""session.receipt: what one coding session cost and what memory it was served.

The session's id is a label its client sends, so it finds rows and opens none. Of every
namespace the session's rows lie in, the caller keeps those it reads that are not another
person's own place (`session_reach`); in one it administers it sees every row, elsewhere its
own. Turns, background work and a run's metadata name no person: they count only in a
namespace the caller administers or has a row of its own in. A session the caller sees
nothing of answers as one that does not exist, never with a 403 that confirms it.

The cost and the reads are read side by side, each inside what is left of the op's latency
budget, and one that fails or is late leaves the other; whether the caller is shown a call
or served a memory in a namespace past the first page of those the session's calls were
made in or it was served from is read beside them, and a read of it that fails marks no
cut. The whole receipt is cached for 30 s
per caller, reach, label scope, session and window: a later page checks the reach again and
is cut from it."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from server.auth.authz import row_in_scope
from server.auth.fail_closed import note_answered_unverified
from server.code.app.agent_use import names_digest
from server.code.app.call_identity import OwnPrincipals, own_principals
from server.code.app.coding_session_reach import session_reach
from server.code.domain.agent_use_cursor import Offset, decode_offset, encode_offset
from server.core import label_scope
from server.core.background import gather_or_cancel
from server.core.ch import op_named, statement_timeout, stops_when_cut
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.errors import BackendTimeoutError, LoomServerError, ValidationError
from server.core.naming import ANONYMOUS_IDS
from server.core.session_sql import SessionRows
from server.core.ttl_cache import TtlCache
from server.insights.api.models_session import (
    ReceiptCoverage,
    SessionReceiptInput,
    SessionReceiptOutput,
    Silent,
)
from server.insights.domain import session_receipt as receipt
from server.insights.store import session_cost as store
from server.memory.app import session_memory
from server.memory.app.provenance import label_actor
from server.memory.domain.session_memory import Serving
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.observability.otel import set_session_attributes
from server.settings import settings
from server.tasks.app.coding_sessions import runs_of_session, states_of_runs
from server.tasks.app.run import run_sessions
from server.tasks.domain.repo_ref import run_repo_name
from server.tasks.domain.session_runs import SessionRun

OP = "session.receipt"
log = logging.getLogger(__name__)
# not a setting: the least a half is given when the budget is nearly spent
_MIN_HALF_S = 0.5
# The furthest back a session is read, as `since_hours` bounds it.
_LONGEST = timedelta(hours=4320)
_HOUR = timedelta(hours=1)
# Whole receipts as JSON: page 2 is cut from one.
_RECEIPTS: TtlCache[tuple[Any, ...], str] = TtlCache(
    30.0, name="session.receipt", maxsize=64, weigh=len, maxweight=16 << 20
)


async def session_principals(org: str) -> OwnPrincipals:
    """Whose sessions are the caller's own. With sign-in off no caller has a principal and
    every row holds the same placeholder: they are the one user's. With sign-in on, a row
    that names no principal is nobody's."""
    own = await own_principals(org)
    if own.actors or settings.auth_actually_required():
        return own
    return OwnPrincipals(subjects=[""], actors=[label_actor()])


@dataclass(frozen=True, slots=True)
class _Reads:
    served: list[Serving]
    cut: bool
    reads: list[receipt.MemoryRead] | None  # None when only the cost was asked for
    # The error of a wait for publication that failed, whose namespaces' servings were
    # left out (`session_memory.Servings.withheld`).
    withheld: Exception | None = None


@dataclass(frozen=True, slots=True)
class _Cost:
    ledger: list[receipt.LedgerSum]
    turns: list[receipt.TurnSum]


@dataclass(frozen=True, slots=True)
class _Halves:
    """What was read side by side; a half that failed is None."""

    cost: _Cost | None
    reads: _Reads | None
    states: Sequence[Mapping[str, Any]]  # of the session's runs; none when unread
    failed: Exception | None  # the error of the half that is None
    # Whether the caller is shown a call or served a memory in a namespace past the first
    # page of those the session's calls were made in or it was served from (`_past_cap`);
    # False when unread.
    past_cap: bool


@dataclass(frozen=True, slots=True)
class _Firsts:
    """The first page, in name order, of the namespaces the session's calls were made in
    (`session_cost.ledger_namespaces`) and of those it was served from
    (`session_memory.served_namespaces`), unchecked; none where no check past them is
    read."""

    called: Sequence[str] = ()
    served: Sequence[str] = ()


async def handle_session_receipt(input: SessionReceiptInput) -> SessionReceiptOutput:
    started = time.monotonic()
    if bool(input.session_id) == bool(input.run_id):
        # after the gate, so a refused principal never learns the shape
        raise ValidationError("give exactly one of session_id and run_id ('-' names neither)")
    org = input.org
    # What a cursor is bound to; `limit` may change from page to page.
    filters = {
        "org": org,
        "session_id": input.session_id,
        "run_id": input.run_id,
        "since_hours": input.since_hours,
        "include": sorted(set(input.include)),
    }
    at = decode_offset(input.cursor, filters) if input.cursor else None
    # Every page reads the window page 1 read, which holds the second it was asked in.
    until = at.until if at else utc_now().replace(microsecond=0) + timedelta(seconds=1)
    with degradations.unit():
        whole = await _whole(input, until, started)
    offset = at.offset if at else 0
    end = offset + input.limit
    reads = whole.reads or []
    more = end < len(reads)
    set_session_attributes(
        results=len(reads), truncated=whole.coverage is not None and whole.coverage.truncated
    )
    return whole.model_copy(
        update={
            "reads": None if whole.reads is None else reads[offset:end],
            "next_cursor": encode_offset(Offset(end, until), filters) if more else "",
        }
    )


async def _whole(
    input: SessionReceiptInput, until: datetime, started: float
) -> SessionReceiptOutput:
    """The receipt with every read, for the caller as it stands now."""
    org = input.org
    sid = input.session_id or await _session_of(org, input.run_id)
    if not sid:
        return _nothing(input)
    runs, runs_cut = await runs_of_session(org, sid)
    # A client begins its run at the first prompt, after the session's first recall.
    began = min((run.started_at for run in runs), default=None)
    asked = until - timedelta(hours=input.since_hours)
    since = max(until - _LONGEST, min(asked, began - _HOUR) if began else asked)
    run_ids = tuple(sorted({run.run_id for run in runs}))
    called, served, own = await gather_or_cancel(*_found(org, sid, run_ids, since, until))
    named = {*(c.namespace for c in called), *(run.namespace for run in runs)}
    reach = await session_reach(org, {*named, *served})
    if not reach.readable:
        if reach.unverified:
            note_answered_unverified()  # an outage of the grants is no missing session
        return _nothing(input)
    key = (
        org,
        label_actor(),
        names_digest(reach.readable),
        names_digest(reach.admin),
        (await label_scope.scope(org, reach.readable)).cache_key,
        sid,
        # A session the caller sees nothing of is named only as the request named it.
        input.session_id,
        since,
        until,
        *sorted(set(input.include)),
    )
    if (hit := _RECEIPTS.get(key)) is not None:
        return SessionReceiptOutput.model_validate_json(hit)
    rows = SessionRows(
        org=org,
        session_id=sid,
        runs=run_ids,
        namespaces=reach.readable,
        admin=reach.admin,
        own_subjects=tuple(own.subjects),
        since=since,
        until=until,
    )
    # A connection's run of the caller's own, or of a namespace it administers: the
    # background work it caused names that run and no session.
    connections = {
        run
        for c in called
        if c.namespace in reach.readable
        for run, subject in c.connections
        if c.namespace in reach.admin or subject in own.subjects
    }
    whole = await _receipt(
        input,
        rows,
        [run for run in runs if run.namespace in reach.readable],
        sorted(connections),
        named=named,
        own_actors=own.actors,
        widened=since < asked,
        cut=runs_cut,
        # Runs already cut: no check of the namespaces past the first pages changes the
        # answer.
        firsts=_Firsts() if runs_cut else _Firsts(tuple(c.namespace for c in called), served),
        unverified=reach.unverified,
    )
    if degradations.keepable():
        _RECEIPTS.put(key, whole.model_dump_json(), started=started)
    return whole


def _found(
    org: str, sid: str, runs: tuple[str, ...], since: datetime, until: datetime
) -> tuple[Awaitable[Any], ...]:
    """Where the session's rows lie, by its calls and by what it was served, the first page
    of each, and whose rows are the caller's."""
    return (
        store.ledger_namespaces(org, sid, runs, since=since, until=until),
        session_memory.served_namespaces(org, sid, runs, since=since, until=until),
        session_principals(org),
    )


async def _session_of(org: str, run_id: str) -> str:
    """The session of the run's first row that names one in a namespace the caller reads; ''
    when none does, the same whether the run is missing or not the caller's to read."""
    for run in await run_sessions(org, run_id):
        if run.session_id not in ANONYMOUS_IDS and await row_in_scope(org, run.namespace):
            return run.session_id
    return ""


async def _receipt(
    input: SessionReceiptInput,
    rows: SessionRows,
    runs: Sequence[SessionRun],
    connections: Sequence[str],
    *,
    named: AbstractSet[str],
    own_actors: Sequence[str],
    widened: bool,
    cut: bool,
    firsts: _Firsts,
    unverified: bool,
) -> SessionReceiptOutput:
    """The receipt of `rows`. A namespace the caller administers shows the session where
    the session's calls, turns or runs lie in it (`named`, the namespaces its calls and
    runs name, and those the cost half read), or it was served a memory there that the
    caller is served (the judged servings): a receipt of a memory hidden from the caller
    shows nothing, and a session seen only through such receipts answers as one that does
    not exist. Where nothing shows while a half failed, or while a failed wait for
    publication withheld servings, that error is raised instead. `firsts` are the first
    pages of the namespaces the session's calls were made in and it was served from, for
    the cut past them; `cut` is the cut of its runs."""
    halves = await _halves(rows, runs, connections, steps="reads" in input.include, firsts=firsts)
    cost, reads = halves.cost, halves.reads
    ledger, turns = (cost.ledger, cost.turns) if cost else ([], [])
    served = reads.served if reads else []
    requests = [s for s in ledger if s.part == "request"]
    worked = {*named, *(s.namespace for s in ledger), *(t.namespace for t in turns)}
    shown = {
        *(ns for ns in rows.admin if ns in worked),
        *(s.namespace for s in requests),
        *(s.namespace for s in served),
    }
    if not shown:
        # The half that failed, or the servings a failed wait left out, may hold rows the
        # caller is shown.
        if halves.failed is not None:
            raise halves.failed
        if reads is not None and reads.withheld is not None:
            raise reads.withheld
        if unverified:
            note_answered_unverified()  # an outage of the grants is no missing session
        return _nothing(input)
    ledger = [s for s in ledger if s.namespace in shown]
    turns = [t for t in turns if t.namespace in shown]
    runs = [run for run in runs if run.namespace in shown]

    times = [s.served_at for s in served]
    times += [t for s in requests for t in (s.first_ts, s.last_ts)]
    times += [t for s in turns for t in (s.first_ts, s.last_ts)]
    first_ts, last_ts = min(times, default=None), max(times, default=None)
    began = min((run.started_at for run in runs), default=None)
    kept_since = rows.until - timedelta(days=settings.retention_read_receipts_days)
    starts_before = (began is not None and began < rows.until - _LONGEST) or (
        not widened and first_ts is not None and first_ts < rows.since + _HOUR
    )
    running = receipt.is_running(runs, last_ts, rows.until)
    silent = None if running else receipt.silent_of(runs)
    # A label is anyone's to send: only the caller's own run, or one it administers, says
    # which repository and branch the session was in.
    latest = max(
        (s for s in halves.states if s["namespace"] in rows.admin or s["actor"] in own_actors),
        key=lambda s: s["last_activity_at"],
        default=None,
    )
    spoke = max(turns, key=lambda t: t.last_ts, default=None)
    asked_cost, all_reads = "cost" in input.include, reads.reads if reads else None
    return SessionReceiptOutput(
        session_id=rows.session_id,
        client=latest["client"] if latest else spoke.client if spoke else "",
        repo=run_repo_name(latest["repo_name"]) if latest else "",
        branch=latest["branch"] if latest else "",
        first_ts=first_ts,
        last_ts=last_ts,
        own=any(s.own for s in requests) or any(s.own for s in served),
        running=running,
        empty_reason="",
        cost=receipt.cost_block(ledger, turns, runs, running=running, starts_before=starts_before)
        if cost and asked_cost
        else None,
        reads=all_reads,
        totals=None if all_reads is None else receipt.totals_of(all_reads),
        silent=Silent(total=sum((silent or {}).values()), by_reason=silent or {}),
        silent_known=silent is not None,
        coverage=ReceiptCoverage(
            receipts_on=settings.read_receipts_enabled,
            kept_since=kept_since if began is not None and began < kept_since else None,
            truncated=cut or halves.past_cap or (reads is not None and reads.cut),
            starts_before=starts_before,
        ),
    )


async def _halves(
    rows: SessionRows,
    runs: Sequence[SessionRun],
    connections: Sequence[str],
    *,
    steps: bool,
    firsts: _Firsts,
) -> _Halves:
    """The cost and the reads, the live state of `runs`, and whether the caller is shown a
    call or served a memory in a namespace past `firsts` (`_past_cap`). One that fails or
    runs out of time is noted and left out, a cut that is unread marking none; the first
    half's error is raised when neither half came. Both halves are read whichever was asked
    for, since each tells where the caller has rows of its own."""
    left_s = request_time_left_s(OP)
    bound = nullcontext() if math.isinf(left_s) else statement_timeout(max(_MIN_HALF_S, left_s))
    with bound, stops_when_cut():
        cost, reads, states, past_cap = await gather_or_cancel(
            _tried(_cost(rows, connections), "cost_unread"),
            _tried(_reads(rows, steps=steps), "reads_unread"),
            _tried(states_of_runs(rows.org, runs), "runs_unread"),
            _tried(_past_cap(rows, firsts, left_s), "cut_unread"),
        )
    failed = [half for half in (cost, reads) if isinstance(half, Exception)]
    if len(failed) == 2:
        raise failed[0]
    return _Halves(
        cost=cost if isinstance(cost, _Cost) else None,
        reads=reads if isinstance(reads, _Reads) else None,
        states=states if isinstance(states, list) else [],
        failed=failed[0] if failed else None,
        past_cap=past_cap is True,
    )


async def _past_cap(rows: SessionRows, firsts: _Firsts, left_s: float) -> bool:
    """Whether the caller is shown a call of the session, or served a memory of it, in a
    namespace past one of `firsts` that the receipt does not read (`_shown_past`): a call
    of a namespace it administers, or a request of its own (`_calls_shown`), and a receipt
    it is served (`session_memory.serves_any`). The pages of both share `left_s`, the
    seconds the halves are given."""
    deadline = time.monotonic() + max(_MIN_HALF_S, left_s)

    async def called_after(after: str) -> list[str]:
        page = await store.ledger_namespaces(
            rows.org, rows.session_id, rows.runs, since=rows.since, until=rows.until, after=after
        )
        return [c.namespace for c in page]

    async def served_after(after: str) -> list[str]:
        return await session_memory.served_namespaces(
            rows.org, rows.session_id, rows.runs, since=rows.since, until=rows.until, after=after
        )

    return await _shown_past(
        rows, firsts.called, store.NAMESPACES_MAX, called_after, _calls_shown, deadline
    ) or await _shown_past(
        rows,
        firsts.served,
        session_memory.NAMESPACES_MAX,
        served_after,
        session_memory.serves_any,
        deadline,
    )


async def _calls_shown(rows: SessionRows) -> bool:
    """Whether the receipt shows the caller a call of the session in one of
    `rows.namespaces`, each of which holds one: every call of a namespace it administers,
    else a request of its own (`session_cost.holds_own_call`)."""
    return bool(rows.admin) or await store.holds_own_call(rows)


async def _shown_past(
    rows: SessionRows,
    first: Sequence[str],
    cap: int,
    page_after: Callable[[str], Awaitable[list[str]]],
    shown: Callable[[SessionRows], Awaitable[bool]],
    deadline: float,
) -> bool:
    """Whether a namespace past `first`, a first page of namespaces in name order that holds
    more than `cap` when more follow, that the receipt does not read (`rows.namespaces`)
    shows the caller a row (`shown`). Each page past it (`page_after`, the names after a
    name) is checked for reach (`session_reach`), and the namespaces of the page the caller
    reads for a row it is shown, until one holds such a row or the pages end. So a namespace
    it does not read, or where it is shown nothing, marks no cut however many there are,
    and one where it is shown a row marks the cut wherever it sorts. The pages are read as
    private work: whether there is a page past the first, and how many, follows namespaces
    hidden from the caller. A page not started by `deadline` fails the check."""
    if len(first) <= cap:
        return False
    read = set(rows.namespaces)
    after = max(first)
    with private_work(logs_after=True), op_named():
        while True:
            if time.monotonic() > deadline:
                raise BackendTimeoutError("the namespaces past the first page took too long")
            page = await page_after(after)
            reach = await session_reach(rows.org, [ns for ns in page if ns not in read])
            past = replace(rows, namespaces=reach.readable, admin=reach.admin)
            if reach.readable and await shown(past):
                return True
            if len(page) <= cap:
                return False
            after = page[-1]


async def _tried[T](read: Awaitable[T], effect: str) -> T | Exception:
    try:
        return await read
    except Exception as e:  # the other reads still answer
        if not isinstance(e, LoomServerError):
            # A program's own error: the answer degrades and the traceback is kept.
            log.error("%s: %s failed", OP, effect, exc_info=e)
        degradations.partial("session", effect, e)
        return e


async def _cost(rows: SessionRows, connections: Sequence[str]) -> _Cost:
    async def ledger() -> list[receipt.LedgerSum]:
        shared = await store.shared_connections(rows, connections) if connections else []
        return await store.ledger_cost(rows, connections, shared)

    parts: tuple[Awaitable[Any], ...] = (ledger(), store.turn_cost(rows))
    return _Cost(*await gather_or_cancel(*parts))


async def _reads(rows: SessionRows, *, steps: bool) -> _Reads:
    served, cut, withheld = await session_memory.servings(rows)
    if not steps:
        return _Reads(served, cut, None, withheld)
    asked = [s.request_id for s in served if s.request_id]
    parts: tuple[Awaitable[Any], ...] = (
        session_memory.memory_steps(rows, served),
        store.call_facts(rows, asked),
    )
    now, facts = await gather_or_cancel(*parts)
    return _Reads(served, cut, receipt.reads_of(now, facts), withheld)


def _nothing(input: SessionReceiptInput) -> SessionReceiptOutput:
    """The answer for a session the caller sees nothing of, the same as for none. When a
    check that could not be verified may have hidden it (`SessionReach.unverified`), its
    caller marks the request the server's first (`note_answered_unverified`)."""
    return SessionReceiptOutput(
        session_id=input.session_id,
        client="",
        repo="",
        branch="",
        first_ts=None,
        last_ts=None,
        own=False,
        running=False,
        empty_reason="no_such_session",
        cost=None,
        reads=None,
        totals=None,
        # not a setting: `total` counts the recalls a client considered and made none of
        silent=Silent(total=0, by_reason={}),
        silent_known=False,
        coverage=None,
    )
