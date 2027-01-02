"""session.receipt: what one coding session cost and what memory it was served.

The session's id is a label its client sends, so it finds rows and opens none. Of every
namespace the session's rows lie in, the caller keeps those it reads that are not another
person's own place (`session_reach`); in one it administers it sees every row, elsewhere its
own. Turns, background work and a run's metadata name no person: they count only in a
namespace the caller administers or has a row of its own in. A session the caller sees
nothing of answers as one that does not exist, never with a 403 that confirms it.

Where the session's rows lie is read first (`session_pages`): its runs, and the namespaces
of its calls and of its servings, each kept where the caller reads the namespace, up to a
bound, past those it does not read, with the cut past that bound. The cost and the reads
are then read side by side, each inside what is left of the op's latency budget, and one
that fails or is late leaves the other. The whole receipt is cached for 30 s per caller,
the reach it was built from, label scope, session, window and cut: a later page reads where
the rows lie and checks the reach again, and is cut from it."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from server.auth.authz import row_in_scope
from server.auth.fail_closed import note_answered_unverified
from server.code.app import session_walk
from server.code.app.agent_use import names_digest
from server.code.app.call_identity import OwnPrincipals, own_principals
from server.code.app.coding_session_reach import SessionReach
from server.code.domain.agent_use_cursor import Offset, decode_offset, encode_offset
from server.core import label_scope
from server.core.background import gather_or_cancel, gather_pair_or_cancel
from server.core.ch import statement_timeout, stops_when_cut
from server.core.datetimes import utc_now
from server.core.errors import LoomServerError, ValidationError
from server.core.event_source import SERVED_PARAM
from server.core.naming import ANONYMOUS_IDS
from server.core.session_sql import SessionRows
from server.core.ttl_cache import TtlCache
from server.insights.api.models_session import (
    ReceiptCoverage,
    SessionReceiptInput,
    SessionReceiptOutput,
    Silent,
)
from server.insights.app import session_pages
from server.insights.domain import session_receipt as receipt
from server.insights.store import session_cost as store
from server.memory.app import session_memory
from server.memory.app.provenance import label_actor
from server.memory.domain.session_memory import Serving
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.observability.otel import set_session_attributes
from server.observability.store import event_reads
from server.settings import settings
from server.tasks.app.coding_sessions import states_of_runs
from server.tasks.app.run import run_sessions
from server.tasks.domain.repo_ref import run_repo_name
from server.tasks.domain.session_runs import SessionRun

OP = "session.receipt"
log = logging.getLogger(__name__)
# not a setting: the least a half is given when the budget is nearly spent
_MIN_HALF_S = 0.5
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


@dataclass(frozen=True, slots=True)
class _Found:
    """Where the session's rows lie for the caller (`session_pages`): the runs it reaches,
    the ids of those runs, the namespaces of the calls and of the servings it reads, their
    reach, the window the runs give, whose rows are its own, whether a further run or
    namespace past the bounds shows it a row (`cut`), and the error of a walk that ended
    early (`failed`)."""

    runs: list[SessionRun]
    run_ids: tuple[str, ...]
    called: list[store.LedgerNamespace]
    served: list[str]
    reach: SessionReach
    since: datetime
    own: OwnPrincipals
    cut: bool
    failed: Exception | None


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
    with degradations.unit(), session_walk.registry_once(org):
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
    """The receipt with every read, for the caller as it stands now. Its ledger reads test
    each row of the session's window for labels, so the request's store figures are held
    back before any read (`event_reads.judging`)."""
    event_reads.judging()
    org = input.org
    sid = input.session_id or await _session_of(org, input.run_id)
    if not sid:
        return _nothing(input)
    asked = until - timedelta(hours=input.since_hours)
    found = await _found(org, sid, asked, until)
    reach = found.reach
    if not reach.readable:
        # A walk that ended early may have left out a namespace the caller reads.
        if found.failed is not None:
            raise found.failed
        if reach.unverified:
            note_answered_unverified()  # an outage of the grants is no missing session
        return _nothing(input)
    rows = SessionRows(
        org=org,
        session_id=sid,
        runs=found.run_ids,
        namespaces=reach.readable,
        admin=reach.admin,
        own_subjects=tuple(found.own.subjects),
        since=found.since,
        until=until,
    )
    # The labels of the session's ledger rows the caller is served, which the answer turns on.
    labels = await store.served_labels(rows)
    key = (
        org,
        label_actor(),
        names_digest(reach.readable),
        names_digest(reach.admin),
        (await label_scope.scope(org, reach.readable)).cache_key,
        sid,
        # A session the caller sees nothing of is named only as the request named it.
        input.session_id,
        found.since,
        until,
        found.cut,
        *sorted(set(input.include)),
        names_digest(map(str, labels[SERVED_PARAM])),
    )
    if (hit := _RECEIPTS.get(key)) is not None:
        return SessionReceiptOutput.model_validate_json(hit)
    # A connection's run of the caller's own, or of a namespace it administers: the
    # background work it caused names that run and no session.
    connections = {
        run
        for c in found.called
        for run, subject in c.connections
        if c.namespace in reach.admin or subject in found.own.subjects
    }
    whole = await _receipt(
        input,
        rows,
        labels,
        found.runs,
        sorted(connections),
        named={*(c.namespace for c in found.called), *(run.namespace for run in found.runs)},
        own_actors=found.own.actors,
        widened=found.since < asked,
        cut=found.cut,
        unverified=reach.unverified,
        walked=found.failed,
    )
    if degradations.keepable():
        _RECEIPTS.put(key, whole.model_dump_json(), started=started)
    return whole


async def _found(org: str, sid: str, asked: datetime, until: datetime) -> _Found:
    """Where the session's rows lie for the caller (`session_pages`). The runs come first:
    those it reaches give the run ids every later read matches and, by the earliest start,
    how far back the window reaches; a run it does not reach gives neither. A walk that
    ended early is noted `session: cut_unread` and marks no cut."""
    stop_at = session_walk.deadline(OP)
    among = await session_walk.listed_reach(org)
    reach = session_walk.Reach(org)
    # Read beside the runs, and by each check of a run past their bound.
    own_read = asyncio.ensure_future(session_principals(org))
    walked = session_pages.runs_walk(
        reach, sid, among, stop_at, window=(asked, until), own=own_read
    )
    runs, own = await gather_pair_or_cancel(walked, own_read)
    began = min((run.started_at for run in runs.kept), default=None)
    since = session_pages.window_since(asked, until, began)
    run_ids = tuple(sorted({run.run_id for run in runs.kept}))
    base = SessionRows(
        org=org,
        session_id=sid,
        runs=run_ids,
        namespaces=(),
        admin=(),
        own_subjects=tuple(own.subjects),
        since=since,
        until=until,
    )
    called, served = await session_pages.namespaces_walks(reach, base, among, stop_at, cut=runs.cut)
    walks = (runs, called, served)
    failed = next((w.failed for w in walks if w.failed is not None), None)
    if failed is not None:
        degradations.partial("session", "cut_unread", failed)  # the walk logged a bug
    names = {
        *(run.namespace for run in runs.kept),
        *(c.namespace for c in called.kept),
        *served.kept,
    }
    return _Found(
        runs=runs.kept,
        run_ids=run_ids,
        called=called.kept,
        served=served.kept,
        reach=reach.of(names),
        since=since,
        own=own,
        cut=any(w.cut for w in walks),
        failed=failed,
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
    labels: Mapping[str, list[int]],
    runs: Sequence[SessionRun],
    connections: Sequence[str],
    *,
    named: AbstractSet[str],
    own_actors: Sequence[str],
    widened: bool,
    cut: bool,
    unverified: bool,
    walked: Exception | None,
) -> SessionReceiptOutput:
    """The receipt of `rows`. A namespace the caller administers shows the session where
    the session's calls, turns or runs lie in it (`named`, the namespaces its calls and
    runs name, and those the cost half read), or it was served a memory there that the
    caller is served (the judged servings): a receipt of a memory hidden from the caller
    shows nothing, and a session seen only through such receipts answers as one that does
    not exist, unless a run or namespace past the bounds shows the caller a row (`cut`).
    Where nothing shows while a half failed, while a failed wait for publication withheld
    servings, or while a walk of where the rows lie ended early (`walked`), that error is
    raised instead."""
    halves = await _halves(rows, labels, runs, connections, steps="reads" in input.include)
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
    if not shown and not cut:
        # The half that failed, the servings a failed wait left out, or a page the walk
        # did not read may hold rows the caller is shown.
        if halves.failed is not None:
            raise halves.failed
        if reads is not None and reads.withheld is not None:
            raise reads.withheld
        if walked is not None:
            raise walked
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
    starts_before = (began is not None and began < rows.until - session_pages.LONGEST) or (
        not widened and first_ts is not None and first_ts < rows.since + session_pages.LEAD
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
            truncated=cut or (reads is not None and reads.cut),
            starts_before=starts_before,
        ),
    )


async def _halves(
    rows: SessionRows,
    labels: Mapping[str, list[int]],
    runs: Sequence[SessionRun],
    connections: Sequence[str],
    *,
    steps: bool,
) -> _Halves:
    """The cost and the reads, and the live state of `runs`. One that fails or runs out of
    time is noted and left out; the first half's error is raised when neither half came.
    Both halves are read whichever was asked for, since each tells where the caller has
    rows of its own."""
    left_s = request_time_left_s(OP)
    bound = nullcontext() if math.isinf(left_s) else statement_timeout(max(_MIN_HALF_S, left_s))
    with bound, stops_when_cut():
        cost, reads, states = await gather_or_cancel(
            _tried(_cost(rows, labels, connections), "cost_unread"),
            _tried(_reads(rows, labels, steps=steps), "reads_unread"),
            _tried(states_of_runs(rows.org, runs), "runs_unread"),
        )
    failed = [half for half in (cost, reads) if isinstance(half, Exception)]
    if len(failed) == 2:
        raise failed[0]
    return _Halves(
        cost=cost if isinstance(cost, _Cost) else None,
        reads=reads if isinstance(reads, _Reads) else None,
        states=states if isinstance(states, list) else [],
        failed=failed[0] if failed else None,
    )


async def _tried[T](read: Awaitable[T], effect: str) -> T | Exception:
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — the other reads still answer; `_noted` logs it
        _noted(e, effect)
        return e


def _noted(e: Exception, effect: str) -> None:
    """Notes `e`, the error of a read the answer goes without, as `session: <effect>`."""
    if not isinstance(e, LoomServerError):
        # A program's own error: the answer degrades and the traceback is kept.
        log.error("%s: %s failed", OP, effect, exc_info=e)
    degradations.partial("session", effect, e)


async def _cost(
    rows: SessionRows, labels: Mapping[str, list[int]], connections: Sequence[str]
) -> _Cost:
    async def ledger() -> list[receipt.LedgerSum]:
        shared = await store.shared_connections(rows, connections, labels) if connections else []
        return await store.ledger_cost(rows, connections, shared, labels)

    parts: tuple[Awaitable[Any], ...] = (ledger(), store.turn_cost(rows))
    return _Cost(*await gather_or_cancel(*parts))


async def _reads(rows: SessionRows, labels: Mapping[str, list[int]], *, steps: bool) -> _Reads:
    served, cut, withheld = await session_memory.servings(rows)
    if not steps:
        return _Reads(served, cut, None, withheld)
    asked = [s.request_id for s in served if s.request_id]
    parts: tuple[Awaitable[Any], ...] = (
        session_memory.memory_steps(rows, served),
        store.call_facts(rows, asked, labels),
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
