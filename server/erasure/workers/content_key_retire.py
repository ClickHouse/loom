"""content_key_retire — retires the content key wraps that key deletes made owed, so the
keys an erasure, a purge or a document's key drop deleted cannot be unwrapped
(storage-authority.md, "Content keys"). Runs only under the Postgres authority, on the
leader.

Each turn claims every org due (`key_retirement.due`), oldest owed first, then gives one
page to the retirement in progress whose last page is oldest, so orgs take pages in turn and
a small org's retirement never queues behind a large org's walk. A retirement's pages walk
`loom.content_keys`, then the other tables of keys under the org's wrap key
(`content_keys.RETIRED_KEY_TABLES`), before its wrap is deleted. A claim that waited past
its lock timeout is tried again in the next pass, not the next turn: each try holds the
org's inserts back while it waits. A held row that waited, or a claim or a page that fails,
leaves its org to the next pass too, so one org's wait or failure stops no other. An org is
due once owed and `pg_content_key_retire_interval_s` after its last claim, so the erasures
of an interval share one walk. A pass turns until 80% of its deadline, where a page's held
rows stop too, or until nothing is left to do; no claim or page starts whose wait for the
pace would end past that point.

The pace: after each page the worker waits until the WAL its statements wrote stays under
`pg_content_key_rewrap_wal_bytes_per_second` and the bytes they read from outside shared
buffers under `pg_content_key_rewrap_read_bytes_per_second`, both measured by the
statements' own plans (`key_retirement.measured`), so another session's WAL never slows the
walk.

A suspended org's retirement waits in place, and a deleting org's stops (the rule in
server/workers/registry.py): re-wrapping writes the org's keys, work the org stop holds.
Each pass exports how long the oldest work owed has been past due, over the orgs it takes
and over the suspended ones apart (`loom.pg.content_keys.overdue_s`,
`loom.pg.content_keys.suspended_overdue_s`), and over every org while the org registry
cannot be read.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections import Counter
from collections.abc import Iterator

from server.core import election_fence, org_registry
from server.core.errors import BackendUnavailableError
from server.erasure.store import key_retirement
from server.erasure.store.key_retirement import Cost, Retirement
from server.observability import pg_pipeline
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "content_key_retire"
# not a setting: the pass deadline; a pass turns until 80% of it
MAX_PASS_S = 300
_TURN_SHARE = 0.8

# When the next statement may start, by the pace of the ones before it (monotonic seconds).
_resume_at = 0.0


async def _paced() -> float:
    """Wait for the pace; the time the work after it starts."""
    wait = _resume_at - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    return time.monotonic()


def _stopped(stop_at: float) -> bool:
    """Whether the next statement, after its wait for the pace, would start at or past
    `stop_at` (monotonic)."""
    return max(time.monotonic(), _resume_at) >= stop_at


def _pause(cost: Cost) -> float:
    """The seconds `cost` takes at the slower of the two paces."""
    return max(
        cost.wal / settings.pg_content_key_rewrap_wal_bytes_per_second,
        cost.read / settings.pg_content_key_rewrap_read_bytes_per_second,
    )


def _spent(cost: Cost, started: float) -> None:
    """Hold the next statement back until `cost`, begun at `started`, fits both paces."""
    global _resume_at
    _resume_at = started + _pause(cost)


async def run_pass() -> dict[str, int]:
    """Turn until 80% of the pass deadline, or until no org is due and none is in
    progress."""
    with record_pass(WORKER) as rec:
        outcome: Counter[str] = Counter()
        rec.outcome = outcome
        interval = settings.pg_content_key_retire_interval_s
        # An unread registry names no suspended org: the gauges then count every org's work
        # rather than go stale, so the alert errs toward firing. A cell's failed read also
        # fails the pass.
        try:
            refused = await org_registry.work_refused()
        except BackendUnavailableError:
            try:
                await _export(interval, [])
            except Exception as e:  # noqa: BLE001 — the registry's error fails the pass
                log.warning("content keys: the overdue gauges were not read: %s", type(e).__name__)
            raise
        await _export(interval, refused or [])
        if refused is None:
            return dict(outcome)
        left = pass_context.time_left()
        stop_at = time.monotonic() + _TURN_SHARE * left if math.isfinite(left) else math.inf
        skipped: set[str] = set()
        exported = time.monotonic()
        while not _stopped(stop_at) and await _turn(interval, refused, outcome, skipped, stop_at):
            # Again each export period: a reading two periods old is no longer exported.
            if time.monotonic() - exported >= settings.otel_metrics_export_interval_s:
                await _export(interval, refused)
                exported = time.monotonic()
        if not outcome:
            pass_context.mark_idle()
        return dict(outcome)


async def _turn(
    interval: int,
    refused: list[str],
    outcome: Counter[str],
    skipped: set[str],
    stop_at: float = math.inf,
) -> bool:
    """Claim every org due, then give a page to the retirement in progress whose last page
    is oldest, both but for the orgs `skipped` this pass: a claim that waited or claimed
    nothing, a claim or a page that failed, or an org `takes_work` refuses, which the picks'
    SQL admits. Claims and the page stop at `stop_at` (monotonic). Whether there was
    anything to do."""
    pass_context.check_stop()
    worked = False
    for org in await key_retirement.due(interval, [*refused, *skipped]):
        pass_context.check_stop()
        if _stopped(stop_at):
            return True
        if not org_registry.takes_work(org, refused):
            skipped.add(org)
            continue
        with _skipped_on_failure(org, skipped):
            if await _claim(org, outcome, skipped):
                worked = True
    while (r := await key_retirement.next_in_progress([*refused, *skipped])) is not None:
        if org_registry.takes_work(r.org, refused):
            with _skipped_on_failure(r.org, skipped):
                await _step(r, outcome, skipped, stop_at)
            return True
        skipped.add(r.org)
    return worked


@contextlib.contextmanager
def _skipped_on_failure(org: str, skipped: set[str]) -> Iterator[None]:
    """One org's claim or page: one that fails leaves the org `skipped` for the rest of the
    pass, so the other orgs go on now and the next pass tries it again."""
    try:
        yield
    except election_fence.TermEnded:
        raise  # the term this pass writes in has ended
    except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
        log.warning("content keys: the retirement of %s failed: %s", org, type(e).__name__)
        pass_context.note_failure(e, f"retire {org}")
        skipped.add(org)


async def _claim(org: str, outcome: Counter[str], skipped: set[str]) -> bool:
    """Claim `org`'s retirement; whether it was claimed. An org not claimed (its claim
    waited, or found its row gone, not due or with no wrap) is tried again in the next pass,
    not the next turn: a try that waits holds the org's inserts back, and every try counts
    the org's blocks."""
    started = await _paced()
    heap, cost = await key_retirement.heap_order(org)
    _spent(cost, started)
    try:
        if not await key_retirement.claim(org, heap):
            skipped.add(org)
            return False
    except key_retirement.LockWaited:
        outcome["claims_waited"] += 1  # an insert or a mark held the org
        skipped.add(org)
        return False
    outcome["claimed"] += 1
    return True


async def _step(
    r: Retirement, outcome: Counter[str], skipped: set[str], stop_at: float = math.inf
) -> None:
    """One page of `r`: of its heap walk while that runs, else of its key pass, and once no
    row of `loom.content_keys` is left under its generation, of its table pass (`_close`). A
    walk that ended in the file its claim read goes on to the table pass with no key pass.
    The file is checked only until the key pass moves its cursor: a rewritten partition
    never goes back to that file. A held row that waited past its lock timeout leaves the
    org `skipped`, and the page and its held rows stop at `stop_at` (monotonic): either way
    the next pass reads the page again."""
    if _stopped(stop_at):
        return
    walking = r.end_block is not None and r.cursor_block < r.end_block
    walk_just_ended = r.end_block is not None and not walking and r.cursor is None
    if walk_just_ended and await key_retirement.walked_in_place(r):
        await _close(r, outcome, skipped, stop_at)
        return
    started = await _paced()
    if walking:
        cost, held = await key_retirement.heap_page(r)
        _spent(cost, started)
        outcome["heap_pages"] += 1
    else:
        cost, rows = await key_retirement.key_page(r)
        _spent(cost, started)
        if rows is None:
            await _close(r, outcome, skipped, stop_at)
            return
        held = rows
        outcome["key_pages"] += 1
    for key in held:
        pass_context.check_stop()
        if _stopped(stop_at):
            return
        started = await _paced()
        try:
            _spent(await key_retirement.rewrap_held(r, key), started)
        except key_retirement.LockWaited:
            outcome["rows_waited"] += 1  # a delete in flight still holds the row
            skipped.add(r.org)
            return


async def _close(
    r: Retirement, outcome: Counter[str], skipped: set[str], stop_at: float = math.inf
) -> None:
    """Once no row of `loom.content_keys` is left under `r`'s generation: a page of the
    other tables of keys (`content_keys.RETIRED_KEY_TABLES`), its held rows waited for as a
    key page's, and once none of their rows is left under it either, the wrap's deletion."""
    if _stopped(stop_at):
        return
    started = await _paced()
    cost, table, held = await key_retirement.table_page(r)
    _spent(cost, started)
    if table is None:
        if await key_retirement.finish(r):
            outcome["retired"] += 1
        return
    outcome["table_pages"] += 1
    if not held or _stopped(stop_at):
        return
    started = await _paced()
    try:
        _spent(await key_retirement.rewrap_held_rows(r, table), started)
    except key_retirement.LockWaited:
        outcome["rows_waited"] += 1  # a delete in flight still holds a row
        skipped.add(r.org)


async def _export(interval: int, refused: list[str]) -> None:
    """The overdue gauges: the orgs this pass takes, and the suspended ones apart (refused
    and not retired: a deleting org's work is in neither)."""
    suspended = [org for org in refused if not org_registry.retired(org)]
    overdue = await key_retirement.overdue_s(interval, None, refused)
    held = await key_retirement.overdue_s(interval, suspended, []) if suspended else 0.0
    pg_pipeline.set_content_keys(overdue, held)
