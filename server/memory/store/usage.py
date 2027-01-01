"""Buffered usage-event recording for the loom.memory family.

Recall/evidence events fire on every memory.search hit; a synchronous insert
per event would block the read path. Events buffer here and flush periodically
(or on overflow / shutdown), trading a small durability window for read latency.

`record_usage_event` is the public entry point (re-exported from memory_repo).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from server.core import label_scope, pg, request_work
from server.core.ch_writes import async_insert_settings, encodable_row
from server.core.datetimes import UNIX_EPOCH, as_aware_utc, naive_utc_now, to_naive_utc
from server.core.key_range import key_range_where
from server.core.label_scope import LabelScope
from server.core.naming import every_key_name, target_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.shielded import to_its_end
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.search_sql import run_bound, user_session_bounds
from server.memory.domain.session_memory import OUTCOMES, Signal
from server.memory.store import pg_memory
from server.settings import settings

log = logging.getLogger(__name__)

# Every statement that sums credits from loom.memory_usage_events counts only those of
# the last N - 1 days of retention_memory_usage_events_days, by credited_at, which a
# label's compensations share with it, so they enter and leave the window together. The
# day short of the TTL covers clocks up to 12 hours apart: a compensation's ts can trail
# its credit time, and a merging server's now can lead the reader's.
USAGE_WINDOW = "credited_at >= {usage_from:DateTime}"
# A credit time's rows count only while they hold its label, the one positive row written
# at or before it (`usage_credit.compensating_rows` stamps a put-back after it). A change
# of the window, or a delete, can leave compensations without their label.
LABEL_KEPT = "countIf(event_count > 0 AND ts <= credited_at) > 0"


def usage_window_params(now: datetime | None = None) -> dict[str, datetime]:
    """`USAGE_WINDOW`'s bound: the epoch with no retention, else `now` (this process's
    clock by default) less N - 1 days, rounded up to a whole second."""
    days = settings.retention_memory_usage_events_days
    if days <= 0:
        return {"usage_from": to_naive_utc(UNIX_EPOCH)}
    start = (now or naive_utc_now()) - timedelta(days=days - 1)
    if start.microsecond:
        start = start.replace(microsecond=0) + timedelta(seconds=1)
    return {"usage_from": start}


# Usage event kinds. `used` is an AGENT's label — memory.outcome
# outcome="used" or run.complete memories_used; `used_cited` is memory.ask's
# own credit for the keys its synthesized answer cited, kept apart so the
# ranking fold can weigh the two differently. `acted` is the server's
# observation of reliance; `harm` is an agent's negative label. `misled` (it sent the
# agent the wrong way) always comes with a `harm`; `likely_used` is a client's guess
# from the session. Neither of the two enters the totals or the ranking.
USED_EVENT = "used"
EVIDENCE_EVENT = "evidence"
USED_CITED_EVENT = "used_cited"
ACTED_EVENT = "acted"
HARM_EVENT = "harm"
MISLED_EVENT = "misled"
LIKELY_USED_EVENT = "likely_used"

# Bounded so an unresponsive CH can't grow memory unbounded; overflow flushes
# (back-pressure, not drop). The flush loop drains on cancellation at shutdown.
_USAGE_BUFFER: list[dict[str, Any]] = []
_USAGE_BUFFER_LOCK: asyncio.Lock | None = None
# The flushes between their swap and their inserts' answer, and the condition (on the
# buffer's lock) each one's end notifies. Flushes run side by side; only `labels_landed`
# and the shutdown `drain` wait, for those already in flight at their own swap, so a
# retraction never reads before the labels the flush loop took are in.
_IN_FLIGHT: set[int] = set()
_FLUSH_SEQ = itertools.count()
_FLUSH_ENDED: asyncio.Condition | None = None
# Label inserts that failed, ever. `labels_landed` compares it with its value at the
# swap: every flush that requeues or drops a label raises it under the lock, and a label
# an earlier flush requeued may already be in a later flush, out of _LABEL_RETRY but not
# landed.
_LABEL_FAILURES = 0
_USAGE_BUFFER_MAX = 100
_USAGE_FLUSH_INTERVAL_S = 0.5
_USAGE_FLUSH_TASK: asyncio.Task[None] | None = None
# The run and principal an agent's label carries (`run.retract_credit` finds it by them).
# A label's insert never projects them away: a process whose cached column list predates
# them re-reads the table, so a label lands with them or not at all (a compensation with
# its credit time too, or no later read nets it against its label). The server's own
# events keep the projection, so a build ahead of its schema still records them.
LABEL_COLUMNS = frozenset({"run_id", "actor"})
# Labels whose insert failed. Every flush retries them, `labels_landed`'s included (a
# retraction needs them landed), but they never count toward the buffer's bound: labels
# that keep failing (a table without their columns) cannot fill it.
_LABEL_RETRY: list[dict[str, Any]] = []


async def _flush_once(ch: _CHClient | None = None, *, background: bool) -> tuple[set[int], int]:
    """Drain the usage-event buffer: one CH insert of the server's events, one of the
    agents' labels; returns the flushes in flight and the label failures at its swap.
    No-op when empty. `background=False` for the flush a request waits on (the buffer
    is full)."""
    global _USAGE_BUFFER, _LABEL_RETRY
    async with _buffer_lock():
        earlier, failures = set(_IN_FLIGHT), _LABEL_FAILURES
        if not _USAGE_BUFFER and not _LABEL_RETRY:
            return earlier, failures
        batch, _USAGE_BUFFER = _USAGE_BUFFER, []
        retry, _LABEL_RETRY = _LABEL_RETRY, []
        me = next(_FLUSH_SEQ)
        _IN_FLIGHT.add(me)
    # A cancelled caller (a request whose event filled the buffer) never cuts the flush:
    # its labels land, or are requeued and counted, before the caller's cancel goes on.
    await to_its_end(
        _send(ch or _default_client(), batch, retry, background, me), name="memory_usage.flush"
    )
    return earlier, failures


async def _send(
    ch: _CHClient,
    batch: list[dict[str, Any]],
    retry: list[dict[str, Any]],
    background: bool,
    me: int,
) -> None:
    try:
        await _insert_batch(ch, batch, retry, background)
    finally:
        # Out of the set before any await, so no drain waits on this flush forever.
        _IN_FLIGHT.discard(me)
        async with _flush_ended():
            _flush_ended().notify_all()


async def _insert_batch(
    ch: _CHClient, batch: list[dict[str, Any]], retry: list[dict[str, Any]], background: bool
) -> None:
    global _USAGE_BUFFER, _LABEL_RETRY, _LABEL_FAILURES
    labels = retry + [e for e in batch if e["actor"]]
    events = [e for e in batch if not e["actor"]]
    for rows, required in ((events, frozenset[str]()), (labels, LABEL_COLUMNS)):
        if not rows:
            continue
        try:
            await ch.insert(
                "loom.memory_usage_events",
                rows,
                # wait=1: a rejected insert raises here and is re-queued, not lost unseen.
                settings=async_insert_settings(background=background),
                required_columns=required,
            )
        except Exception as e:  # noqa: BLE001 — requeue on any flush failure
            # Re-queue on failure, but bounded: drop rather than OOM if CH stays down.
            log.warning(
                "usage-event flush failed (%d events): %s — re-queueing",
                len(rows),
                e,
            )
            async with _buffer_lock():
                if rows is labels:
                    _LABEL_FAILURES += 1
                    if len(_LABEL_RETRY) + len(rows) <= _USAGE_BUFFER_MAX * 10:
                        _LABEL_RETRY = rows + _LABEL_RETRY
                elif len(_USAGE_BUFFER) + len(rows) <= _USAGE_BUFFER_MAX * 10:
                    _USAGE_BUFFER = rows + _USAGE_BUFFER


async def _flushes_ended(earlier: set[int], wait_s: float) -> bool:
    """Whether the flushes in `earlier` answered within `wait_s`."""
    try:
        async with asyncio.timeout(wait_s if math.isfinite(wait_s) else None):
            async with _flush_ended():
                await _flush_ended().wait_for(lambda: not earlier & _IN_FLIGHT)
        return True
    except TimeoutError:
        return False


async def drain(*, wait_s: float = math.inf) -> bool:
    """Shutdown: the buffered events land before the ClickHouse client goes
    (`boot.drain_writes`); the flush loop's own cancel-path flush runs too late. It
    waits, at most `wait_s`, for the flushes in flight when it swapped too, a loop tick
    still sending among them; False when one is still sending then."""
    earlier, _ = await _flush_once(background=True)
    if await _flushes_ended(earlier, wait_s):
        return True
    log.warning(
        "usage-event drain: %d flushes still sending after %.1fs; their events may not land",
        len(earlier & _IN_FLIGHT),
        wait_s,
    )
    return False


async def labels_landed(wait_s: float) -> bool:
    """Whether every label this process buffered has landed, those of a flush in flight
    when it swapped among them: a request that reads its own labels next reads them
    only on True. It flushes in the foreground and waits at most `wait_s`."""
    earlier, failures = await _flush_once(background=False)
    # Read with no await after the wait. A label any flush since the swap could not land,
    # this one's included, raised the count: it is queued again, or already in a later
    # flush that has not answered, and either way not in.
    return await _flushes_ended(earlier, wait_s) and _LABEL_FAILURES == failures


# The flush loop runs in a detached (empty) context; the tag names its inserts
# in the query log instead of the `untagged:` frame fallback.
USAGE_FLUSH_QUERY_TAG = "memory_usage.flush"


async def _usage_flush_loop() -> None:
    """Background task: flush the buffer every _USAGE_FLUSH_INTERVAL_S."""
    from server.core.ch import set_query_tag

    set_query_tag(USAGE_FLUSH_QUERY_TAG)
    while True:
        try:
            await asyncio.sleep(_USAGE_FLUSH_INTERVAL_S)
            await _flush_once(background=True)
        except asyncio.CancelledError:
            # Drain on shutdown so we don't lose events.
            await _flush_once(background=True)
            raise
        except Exception:  # noqa: BLE001 — one failure must not kill the loop
            # Don't let one transient failure kill the flush loop.
            continue


def _buffer_lock() -> asyncio.Lock:
    """The buffer's lock, created on first use."""
    global _USAGE_BUFFER_LOCK
    if _USAGE_BUFFER_LOCK is None:
        _USAGE_BUFFER_LOCK = asyncio.Lock()
    return _USAGE_BUFFER_LOCK


def _flush_ended() -> asyncio.Condition:
    """The condition a flush's end notifies, on the buffer's lock, created on first use."""
    global _FLUSH_ENDED
    if _FLUSH_ENDED is None:
        _FLUSH_ENDED = asyncio.Condition(_buffer_lock())
    return _FLUSH_ENDED


def _ensure_usage_flusher_started() -> None:
    """Lazily start the background flush task on first use. Called from
    record_usage_event so we don't need a server-startup hook."""
    global _USAGE_FLUSH_TASK
    if _USAGE_FLUSH_TASK is None or _USAGE_FLUSH_TASK.done():
        # Started by whichever request first records usage; it must not
        # carry that request's tag for the rest of the process.
        from server.core.background import detached_task

        _USAGE_FLUSH_TASK = detached_task(_usage_flush_loop(), name="loom-usage-flush")


def _reset_for_tests() -> None:
    """Drop every buffered event and stop the flusher (test seam).

    The flush loop is a detached task on the running loop that inserts
    through `_default_client()` at fire time — in a test suite with a
    session-scoped loop, that is whichever fake client the test running
    0.5 s later has patched in. The buffer is cleared before the task is
    cancelled, so the cancel-path drain finds nothing and touches no
    client; the lock and task are dropped so the next recorder starts a
    fresh flusher.
    """
    global _USAGE_BUFFER, _USAGE_BUFFER_LOCK, _FLUSH_ENDED, _USAGE_FLUSH_TASK, _LABEL_RETRY
    _USAGE_BUFFER = []
    _LABEL_RETRY = []
    _IN_FLIGHT.clear()
    task = _USAGE_FLUSH_TASK
    _USAGE_FLUSH_TASK = None
    _USAGE_BUFFER_LOCK = None
    _FLUSH_ENDED = None
    if task is not None and not task.done():
        task.cancel()


def _event_consumer(consumer: str | None) -> str:
    """The `consumer` column's value: the caller's, else the request's
    (ContextVar — claim, body field or subject class), else
    '' outside a request."""
    if consumer is not None:
        return str(consumer)
    try:
        from server.observability.consumer import current_consumer

        return str(current_consumer() or "")
    except Exception:  # noqa: BLE001 — telemetry never fails the write
        return ""


async def record_usage_event(
    *,
    memory_id: str,
    org: str,
    namespace: str,
    event_type: str,  # "evidence" | "recall" | "used" | "used_cited" | "harm" | "acted" | ...
    event_count: int = 1,
    agent: str = "",
    consumer: str | None = None,
    run_id: str = "",
    actor: str = "",
    ch: _CHClient | None = None,
) -> None:
    """Append a usage event for the SummingMergeTree totals. Buffered and
    flushed by the background loop; the call that fills the buffer waits for its
    flush (the short batched window). A failed flush requeues its batch, dropping it
    when the buffer would pass 10x the bound; failed labels requeue apart, outside the
    bound a request waits on.

    `agent` carries which client triggered the event (for per-agent recall
    breakdown); empty string is valid for paths without a clear agent.
    `consumer` is the product behind the request (on this
    ledger so the credit audit reads (agent, consumer)):
    None takes the request's own,
    '' is a path with no request (a worker, an import).
    `run_id` and `actor` name the run and principal of an agent's label (the closer
    ops set them, `run.retract_credit` finds the label by them); '' for the
    server's own events.
    """

    _ensure_usage_flusher_started()
    event = encodable_row(
        {
            "memory_id": memory_id,
            "org": org,
            "namespace": namespace,
            "event_type": event_type,
            "event_count": int(event_count),
            "agent": agent,
            "consumer": _event_consumer(consumer),
            "run_id": run_id,
            "actor": actor,
            "ts": naive_utc_now(),
        }
    )
    should_flush = False
    async with _buffer_lock():
        _USAGE_BUFFER.append(event)
        if len(_USAGE_BUFFER) >= _USAGE_BUFFER_MAX:
            should_flush = True
    if should_flush:
        # Back-pressure: caller waits for the drain so the buffer can't grow unbounded.
        await _flush_once(ch, background=False)


async def rejection_count(org: str, namespace: str, memory_id: str, *, ch: _CHClient) -> int:
    """The `rejection` events inside the usage window of the row of `memory_id` stored under
    `namespace`, which the quarantine counts: those recorded under that name. Nothing
    compensates one. The read takes the granules of the name and id whatever its caller
    reads, so in an org that may hold a labelled row it holds the request's store figures
    back (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    row = await ch.query_one(
        "SELECT sum(event_count) AS n FROM loom.memory_usage_events "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND memory_id = {{mid:String}} AND event_type = 'rejection' AND {USAGE_WINDOW}",
        params={"org": org, "ns": namespace, "mid": memory_id, **usage_window_params()},
    )
    return int((row or {}).get("n") or 0)


async def evidence_recorded_by(
    org: str,
    rows: Iterable[tuple[str, str]],
    agent: str,
    *,
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """The rows of `rows`, each (stored namespace, memory id), that hold an `evidence`
    event of the server's own under `agent` (a merge, an identity duplicate or a
    restatement; an agent's label carries its actor) recorded under that name and id: one
    this process still buffers, or one stored inside the usage window. The buffer is read
    first, since an event only moves from it to the table; one that a flush has taken and
    not yet stored is in neither. The statement reads the granules that hold its pairs'
    events, found by the leading columns of the table's sort key, whether or not `agent`
    holds one, less those the skip indexes on `credited_at` and `actor` leave out. Its
    `LIMIT` can end the read early and is no bound on it. No statement is sent when the
    buffer answers for every row. A failed read raises. The read takes those granules
    whatever its caller reads, so in an org that may hold a labelled row it holds the
    request's store figures back first (`request_work.withhold_store_parts_in`)."""
    wanted = {(str(ns), str(mid)) for ns, mid in rows if mid}
    buffered = wanted & {
        (str(e["namespace"]), str(e["memory_id"]))
        for e in _USAGE_BUFFER
        if e["event_type"] == EVIDENCE_EVENT
        and e["agent"] == agent
        and not e["actor"]
        and e["org"] == org
    }
    unanswered = sorted(wanted - buffered)
    await request_work.withhold_store_parts_in(org)
    found = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT DISTINCT namespace, toString(memory_id) AS mid
        FROM loom.memory_usage_events
        WHERE org = {{org:String}}
          AND (namespace, memory_id) IN {{pairs:Array(Tuple(String, UUID))}}
          AND event_type = 'evidence' AND agent = {{agent:String}} AND actor = ''
          AND {USAGE_WINDOW}
        LIMIT {{lim:UInt32}}
        """,
        {
            "org": org,
            "pairs": unanswered,
            "agent": agent,
            # One row per pair at most, so the bound cuts no answer. Once every pair has
            # answered it can end the read early; it sets no bound on what the read costs.
            "lim": len(unanswered),
            **usage_window_params(),
        },
        "pairs",
    )
    return buffered | {(str(r["namespace"]), str(r["mid"])) for r in found}


async def record_usage_for_keys(
    org: str,
    ns_keys: dict[str, list[str]],
    *,
    event_type: str,
    agent: str = "",
    consumer: str | None = None,
    scope: ReadFilters,
    read_agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: Sequence[str],
    run_id: str | None,
    label: LabelScope | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Resolve (namespace, memory_key) pairs to live memory_ids and append one
    usage event of `event_type` per resolved row. Returns rows credited.
    `consumer` as in `record_usage_event` (None = the request's). `label`, the
    reader's label condition (`recall_credit.reader_label`), keeps each pick on a
    copy the reader's labels admit (`newest_key_ids`).

    `scope` is the request's read scope and `read_agent`, `user_id`, `session_id`,
    `session_ids` and `run_id` the agent, user, session, session set and run the read was
    bounded to (None, and an empty set, for a read bounded to none): the pick is made
    among the rows the read could serve, so a read bounded to one agent, user, session or
    run credits no other's row of a key. `read_agent` bounds the pick; `agent` is the
    reader the event is written for. The six are required, so no caller credits the
    newest row of a key under any identity by leaving them out.

    One funnel for key-addressed usage credit: the search handler's recall
    auto-touch and memory.ask's cited-key `used` credit and `contradicted` mark
    resolve keys the same way, so a tombstoned or unknown key, and a key with no live
    row inside the scope and the bounds, is silently skipped in each rather than raising
    in one."""
    from server.core.repo_base import _default_client

    ch = ch or _default_client()
    rows = await newest_key_ids(
        org,
        ns_keys,
        scope=scope,
        agent=read_agent,
        user_id=user_id,
        session_id=session_id,
        session_ids=session_ids,
        run_id=run_id,
        label=label,
        ch=ch,
    )
    return await record_usage_for_rows(
        org, rows, event_type=event_type, agent=agent, consumer=consumer, ch=ch
    )


async def record_usage_for_rows(
    org: str,
    rows: list[dict[str, Any]],
    *,
    event_type: str,
    agent: str = "",
    consumer: str | None = None,
    ch: _CHClient | None = None,
) -> int:
    """One usage event of `event_type` per row `newest_key_ids` resolved."""
    credited = 0
    for r in rows:
        await record_usage_event(
            memory_id=str(r["memory_id"]),
            org=org,
            namespace=str(r["namespace"]),
            event_type=event_type,
            event_count=1,
            agent=agent,
            consumer=consumer,
            ch=ch,
        )
        credited += 1
    return credited


def _in_reach(
    scope: ReadFilters,
    params: dict[str, Any],
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: Sequence[str],
    run_id: str | None,
) -> str:
    """The ` AND` terms that keep a pick over `loom.memory` inside the reader's scope
    (`scope_and`) and the read's agent, user, session, session set and run, as the fact
    leg spells them (`user_session_bounds`, `run_bound`), their values bound in `params`;
    '' for a read bounded to none. `loom.memory` holds no shared row, so the agent term
    is the agent's own rows."""
    terms: list[str] = []
    if agent is not None:
        terms.append("agent = {agent:String}")
        params["agent"] = agent
    terms += user_session_bounds(
        user_id, session_id, [str(s) for s in session_ids], params, alias=""
    )
    terms += run_bound(run_id, params, alias="")
    return scope_and(scope, params) + "".join(f" AND {term}" for term in terms)


async def newest_key_ids(
    org: str,
    ns_keys: Mapping[str, Iterable[str]],
    *,
    scope: ReadFilters,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: Sequence[str],
    run_id: str | None,
    label: LabelScope | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest live row of each (namespace, memory_key) pair: `memory_id`, `namespace`,
    `memory_key`. The served-keys interface names a key, not the row an answer carried, and
    a key is shared by every session's copy of the same fact (hundreds of rows for a generic
    key); usage on each copy would turn one read into hundreds of events, so the newest live
    row carries it, resolved when the credit is written so that it lands on a row the key
    still holds live (a revision keeps the row's id; a key deleted and set again takes a
    new one). `scope` keeps the pick inside a narrowed reader's rows, the ones it could have
    been served, and `agent`, `user_id`, `session_id`, `session_ids` and `run_id` inside
    the agent, user, session, session set and run a read was bounded to (`_in_reach`): a
    usage credit passes its read's, and a served row and the usage fold's acted credit
    pass None and an empty set, which name every one. The scope and the five are required,
    so no caller picks across the namespace or across every agent, user, session or run by
    leaving one out. `label`, the reader's label condition over the pairs' targets, keeps
    it inside the rows that reader's labels admit, as its point lookup renders them
    (`loom.memory`), so a read of a copy another reader may not see never lands on one that
    reader sees: the served reads and the usage credits of a request with a caller pass it.
    None for a request with no caller (auth off), which has no reader to hide a row from,
    and for the usage fold's acted credit, a worker's write that holds no caller to load
    the condition of the run it credits. That run's keys are in the namespace its read
    addressed, a target, since no token names a shadow, so the credit never lands on a
    shadow copy. It can land on a target's own row that a removal hides from some reader;
    no total counts the acted kind (`memory_usage_totals_mv` maps evidence, recall, used
    and harm alone), and only memory.search's `acted_count` reads it (`payload._fill_hit_usage`).
    With no label, the pick reads every live row. Under Postgres, from the authority's heads
    by key; ClickHouse sorts `loom.memory` by key last, so its read scans the namespace.
    With a label, the request's store figures are held back by it before either read
    (`request_work.withhold_store_parts_under`): a served-reads or credit step runs in its
    request's context, and one that ends before the answer's figures are reported adds its
    read to them."""
    pairs = {(ns, k) for ns, keys in ns_keys.items() for k in keys if ns and k}
    if not pairs:
        return []
    if label is not None:
        await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        return await pg_memory.newest_live_ids(
            org,
            pairs,
            scope=scope,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            session_ids=session_ids,
            run_id=run_id,
            label=label,
        )
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    reach = _in_reach(scope, params, agent, user_id, session_id, session_ids, run_id)
    if label is None:
        return await _newest_ids(ch, pairs, reach, params)
    return await _newest_admitted_ids(ch, pairs, reach, params, label)


async def _newest_ids(
    ch: _CHClient, pairs: set[tuple[str, str]], reach: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """`newest_key_ids` with no label condition, for the usage fold's acted credit and a
    request with no caller (auth off): the newest live row of each pair asked, inside
    `reach` (`_in_reach`), whose values `params` holds beside the org."""
    params |= {
        "namespaces": sorted({ns for ns, _k in pairs}),
        "keys": sorted({k for _ns, k in pairs}),
    }
    rows = await ch.query_all(
        """
        SELECT argMax(toString(memory_id), updated_at) AS memory_id, namespace, memory_key
        FROM loom.memory FINAL
        WHERE org = {org:String}
          AND namespace IN {namespaces:Array(String)}
          AND memory_key IN {keys:Array(String)}
          AND tombstoned_at IS NULL"""
        + reach
        + """
        GROUP BY namespace, memory_key
        """,
        params=params,
    )
    # the same key in another namespace asked is not what was read
    return [r for r in rows if (str(r["namespace"]), str(r["memory_key"])) in pairs]


async def _newest_admitted_ids(
    ch: _CHClient,
    pairs: set[tuple[str, str]],
    reach: str,
    params: dict[str, Any],
    label: LabelScope,
) -> list[dict[str, Any]]:
    """`newest_key_ids` under the reader's label condition `label`, rendered as its point
    lookup renders it: the newest live row of each pair among the rows it admits, inside
    `reach` (`_in_reach`), whose values `params` holds beside the org. The pairs bound
    the read to the names asked, as the Postgres pick reads each pair alone. The
    condition names the table's columns through its alias (`m.memory_id` of a requested
    version), which the output's `memory_id` would otherwise shadow."""
    params["pairs"] = sorted(pairs)
    admitted = label_scope.namespaces_sql(label, params, table="loom.memory", alias="m")
    return await ch.query_all(
        f"""
        SELECT argMax(toString(m.memory_id), updated_at) AS memory_id, namespace, memory_key
        FROM loom.memory AS m FINAL
        WHERE org = {{org:String}} AND {admitted}
          AND (namespace, memory_key) IN {{pairs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL{reach}
        GROUP BY namespace, memory_key
        """,
        params=params,
    )


async def live_memories_by_key(
    ch: _CHClient | None, org: str, namespace: str, keys: list[str], *, scope: ReadFilters
) -> list[dict[str, Any]]:
    """One row per live memory_key of `keys` inside `scope`, all of it from the key's newest
    copy: memory_id, the namespace it is stored in, memory_type, agent, user_id, session_id
    and `kept`, whether it is a kept version (`label_scope.holds_kept`). A key is shared by
    every session's copy of the fact, and a run's credit is one use. Only rows the
    request's label condition admits take credit. A key without its writer is no prefix
    of the sort key past the namespace, so the read scans the namespace by its names and
    holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "keys": keys}
    in_scope = scope_and(scope, params)
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT toString(memory_id) AS mid, namespace, memory_key, memory_type, agent, user_id,
               session_id, input_namespaces
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names}
          AND memory_key IN {{keys:Array(String)}} AND tombstoned_at IS NULL{in_scope}
        ORDER BY updated_at DESC
        LIMIT 1 BY memory_key
        """,
        params,
        "keys",
    )
    # `AS mid`, not `AS memory_id`: a same-named alias shadows the column in WHERE.
    for r in rows:
        r["memory_id"] = str(r.get("mid") or r.get("memory_id") or "")
        r["kept"] = label_scope.holds_kept(r.pop("input_namespaces", None) or ())
    return rows


async def usage_totals_of(
    org: str, rows: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], tuple[int, int, int]]:
    """(used, harm, evidence) of `rows`, each given as (stored namespace, memory id), by
    that pair: each row's own all-time totals, those recorded under its name and id, for
    the rows that have any. `evidence` counts the times its text was said again after it
    was written (a restatement or an exact repeat folded into it). No row, no statement.
    A failed read raises: the caller decides what an answer without the counts is worth."""
    if not rows:
        return {}
    wanted = {(str(ns), str(mid)) for ns, mid in rows}
    found = await (ch or _default_client()).query_all(
        """
        SELECT namespace, toString(memory_id) AS mid, sum(used_count) AS used,
               sum(harm_count) AS harm, sum(evidence_count) AS evidence
        FROM loom.memory_usage_totals
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
          AND memory_id IN {ids:Array(UUID)}
        GROUP BY namespace, memory_id
        """,
        params={
            "org": org,
            "nss": sorted({ns for ns, _mid in wanted}),
            "ids": sorted({mid for _ns, mid in wanted}),
        },
    )
    # The two lists match every pairing of a name and an id; a pair no row holds is
    # another row's.
    return {
        (str(r["namespace"]), str(r["mid"])): (
            int(r.get("used") or 0),
            int(r.get("harm") or 0),
            int(r.get("evidence") or 0),
        )
        for r in found
        if (str(r["namespace"]), str(r["mid"])) in wanted
    }


# The usage reconcile walk's key: loom.memory_usage_totals' sort key after its org. A
# memory_id bound is a String compared with the UUID column, so it compares as a UUID, in
# the key's order; a text comparison (`toString(memory_id) > ...`) would skip ids.
UsageKey = tuple[str, str]
USAGE_KEY_COLUMNS = ("namespace", "memory_id")


async def next_usage_org(after: str, *, ch: _CHClient | None = None) -> str | None:
    """The first org above `after` that holds usage totals, None when none does: one read
    of the sort key's first column."""
    row = await (ch or _default_client()).query_one(
        "SELECT org FROM loom.memory_usage_totals WHERE org > {after:String} ORDER BY org LIMIT 1",
        params={"after": after},
    )
    return str(row["org"]) if row else None


async def usage_slice_end(
    org: str, after: UsageKey | None, *, rows: int, ch: _CHClient | None = None
) -> UsageKey | None:
    """The key `rows` rows past `after` in `org`'s totals, the last of the slice that
    starts there; None when the org has fewer, so the slice runs to its end. A part row
    not merged yet counts as a row, which only shortens the slice."""
    params: dict[str, Any] = {"skip": max(0, int(rows) - 1)}
    where = key_range_where(USAGE_KEY_COLUMNS, org, after, None, params)
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT namespace, toString(memory_id) AS mid
        FROM loom.memory_usage_totals
        WHERE 1{where}
        ORDER BY org, namespace, memory_id
        LIMIT 1 OFFSET {{skip:UInt64}}
        """,
        params=params,
    )
    return (str(row["namespace"]), str(row["mid"])) if row else None


async def usage_slice_totals(
    org: str,
    after: UsageKey | None,
    upto: UsageKey | None,
    *,
    since: datetime,
    before: datetime,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The absolute totals of the memories in one slice of `org`'s keys whose newest totals
    row was stamped in [since, before). The inner row-level stamp filter only picks ids;
    the outer read sums every part row of a picked memory, all of which the slice holds
    since its bounds are on the key, and the HAVING on that absolute max leaves out a
    memory with any row at or past `before`."""
    params: dict[str, Any] = {"since": since, "before": before}
    where = key_range_where(USAGE_KEY_COLUMNS, org, after, upto, params)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, toString(memory_id) AS mid,
               sum(recall_count) AS recall_total, sum(evidence_count) AS evidence_total,
               max(last_recalled_at) AS last_recalled, max(bumped_at) AS bumped
        FROM loom.memory_usage_totals
        WHERE 1{where}
          AND (namespace, memory_id) IN (
              SELECT namespace, memory_id FROM loom.memory_usage_totals
              WHERE 1{where} AND bumped_at >= {{since:DateTime}})
        GROUP BY namespace, memory_id
        HAVING bumped < {{before:DateTime}}
        """,
        params=params,
    )


# The reports read for one slice of ids. More than these raise, since one left out would
# read as a memory nothing was reported of.
_SIGNALS_MAX = 20_000  # not a setting: a scale bound


async def session_signals(
    org: str,
    namespaces: Sequence[str],
    memory_ids: Sequence[str],
    runs: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[Signal]:
    """What `runs` reported of `memory_ids` that still counts, each with its newest time,
    under the name of `namespaces` it was served by: a report on a labelled row is recorded
    under the derived shadow it is stored in, and names its target here. Only `runs`' own
    reports are read, so a kept version's and the shared row's of its id are both the
    session's. From the events, not from the runs' rows, which never name a private note.
    Raises past `_SIGNALS_MAX`. The sort key ends at the id and time, so the read takes the
    events of every run of those ids under both names, and the ids stored beside them in its
    granules, whatever its caller reads; in an org that may hold a labelled row it holds the
    request's store figures back (`request_work.withhold_store_parts_in`)."""
    served = set(namespaces)
    await request_work.withhold_store_parts_in(org)
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace AS ns, toString(memory_id) AS mid, event_type AS outcome,
               max(credited_at) AS at
        FROM loom.memory_usage_events
        WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}}
          AND memory_id IN {{mids:Array(UUID)}} AND run_id IN {{runs:Array(String)}}
          AND event_type IN {{outcomes:Array(String)}} AND {USAGE_WINDOW}
        GROUP BY ns, mid, outcome
        HAVING sum(event_count) > 0
        LIMIT {{lim:UInt32}}
        """,
        {
            "org": org,
            "ns": every_key_name(served),
            "mids": sorted(set(memory_ids)),
            "runs": list(runs),
            "outcomes": list(OUTCOMES),
            **usage_window_params(),
        },
        "mids",
        ceiling=_SIGNALS_MAX,
    )
    return [
        Signal(
            str(r["ns"]) if str(r["ns"]) in served else target_of(str(r["ns"])),
            str(r["mid"]),
            str(r["outcome"]),
            as_aware_utc(r["at"]),
        )
        for r in rows
    ]
