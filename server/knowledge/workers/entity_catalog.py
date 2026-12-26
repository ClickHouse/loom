"""Refresh each entity catalogue an approved live source spec declares, every
`knowledge_entity_catalog_refresh_s` (docs/features/knowledge.md#entity-catalogues).

A pass checks every minute which catalogues are due (`entity_catalog.is_due`), the never
run first, then the longest unattempted. A run holds the catalogue's run lease across its
live call (`broker.run_service`, under the registration's service identity and its
budget, keeping only the declared columns) and its commit, which holds the state lease
across the state read, the records write and the state write; under the run lease it
reads the state and the registration again and runs only when the catalogue is still due,
the spec that declares it is still the approved one, and it is declared with the kind its
records are of (otherwise it fails as `kind_changed`). A run that did not read the whole
catalogue, a live call or an apply that raised, and a run its lease's block cut are
failures alike: each is recorded with a fixed code and its time, so the catalogue waits for
its next refresh, and the second in a row makes it `stale`. A failed live call changes no
record; a commit that failed part way may leave some of its records written, which the
next accepted run completes. When the failure cannot be recorded because another holder
keeps the state lease, or the state row is one a later build wrote, this process holds the
catalogue back for `refresh_s` instead.

After a run applied, its records retired before the history window are removed
(`entity_catalog.expire`), outside the state lease and bounded by `REMOVE_S`; a removal
that fails or runs out of time is logged, and the run stays a success.

A pass publishes how many partitions the removal guard holds
(`entity_catalog.held_partitions`) as `loom.knowledge.entity_catalog_held_partitions`; a
count that fails leaves the gauge to go stale, and the pass goes on.

Removals run first in a pass, each step within its own `REMOVE_S` bound: a catalogue two
complete reads of the declarations missed, `refresh_s` or more apart, is marked removed
and its records retired (`entity_catalog.mark_removed`), then the records of removed
catalogues past the history window are removed (`entity_catalog.purge_removed`).
The log names the namespace, the live source and the operation, the outcome and the
counts, never a key, a name, an attribute value or a partition.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from typing import Final

from server.auth import machines
from server.core import ch_errors, leases, org_registry
from server.core.ch import get_client
from server.core.datetimes import utc_now
from server.core.errors import OverloadedError
from server.identity.app.namespace_ontology import entity_kind
from server.knowledge.app import entity_catalog
from server.knowledge.domain import entity_catalog as domain
from server.knowledge.domain.entity_catalog import (
    ENTITY_CATALOG_MIGRATION,
    CatalogState,
    CatalogueRef,
)
from server.knowledge.store import entity_catalog_state
from server.live.app import broker, catalogues
from server.memory.domain.entity_kinds import PUT_ROWS_MAX
from server.memory.domain.provenance import ENTITY_CATALOG_ACTOR, pipeline_actor
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# not a setting: the pass bound; no run starts that could not finish inside it
MAX_PASS_SECONDS: Final = 900
# not a setting: one catalogue run's live call
RUN_DEADLINE_S: Final = 120
# not a setting: a transient ClickHouse failure in the commit is retried once
APPLY_ATTEMPTS: Final = 2
APPLY_RETRY_S: Final = 2.0  # not a setting: the pause before that retry
# not a setting: the state, registration and kind reads, the rows' projection, a closing
# record of the outcome and the lease round trips
RUN_MARGIN_S: Final = 30.0
REMOVE_S: Final = entity_catalog.REMOVE_S
# The run lease's block holds the live call, every commit attempt, each a state lease wait
# and its block, and the removal past the history window, so it ends inside a run only
# when a statement stalls.
RUN_WORK_S: Final = (
    RUN_DEADLINE_S
    + APPLY_ATTEMPTS * (entity_catalog.STATE_WAIT_S + entity_catalog.STATE_WORK_S)
    + APPLY_RETRY_S
    + REMOVE_S
    + RUN_MARGIN_S
)
RUN_LEASE_TTL_S: Final = math.ceil(leases.claim_ttl_s(RUN_WORK_S))
# not a setting: how long the held gauge reports a pass's count, past a pass at its bound
# and the next one's start
HELD_GAUGE_FRESH_S: Final = 2 * MAX_PASS_SECONDS
# (org, namespace, catalogue key) -> the monotonic time before which this process does not
# run it again: set when a failure could not be recorded, the state lease being busy.
_BACKOFF: dict[tuple[str, str, str], float] = {}


def _held_back(ref: CatalogueRef, clock: float) -> bool:
    return _BACKOFF.get((ref.org, ref.namespace, ref.key), 0.0) > clock


def _hold_back(ref: CatalogueRef) -> None:
    """Run the catalogue in this process no sooner than `refresh_s` from now."""
    until = time.monotonic() + settings.knowledge_entity_catalog_refresh_s
    _BACKOFF[(ref.org, ref.namespace, ref.key)] = until


def _hold_back_unreadable(ref: CatalogueRef, e: OverloadedError) -> None:
    """Hold back a catalogue whose state row a later build wrote: neither a run nor its
    failure can be recorded on it, and the pass reads it as a first run's, always due.
    Raises `e` again for any other refusal."""
    if e.extra.get("reason") != entity_catalog_state.STATE_UNREADABLE:
        raise e
    log.warning("entity catalogue %s/%s/%s: state unreadable", ref.org, ref.namespace, ref.key)
    _hold_back(ref)


async def _record(ref: CatalogueRef, code: str) -> None:
    """Record a failed run; while the state lease stays busy, or the state row is one a
    later build wrote, hold the catalogue back in this process for `refresh_s`, so no run
    repeats before then."""
    try:
        recorded = await entity_catalog.record_failure(ref, code)
    except OverloadedError as e:
        _hold_back_unreadable(ref, e)
        return
    if recorded is None:
        _hold_back(ref)


async def _failed(ref: CatalogueRef, step: str, e: Exception) -> None:
    """Record a failed run by the fixed code of the exception its `step` raised, and log
    its type, never its text."""
    code = entity_catalog.failure_code(e)
    log.warning(
        "entity catalogue %s/%s/%s: %s failed: %s (%s)",
        ref.org,
        ref.namespace,
        ref.key,
        step,
        code,
        type(e).__name__,
    )
    await _record(ref, code)


def _attempt_order(
    states: Mapping[tuple[str, str, str], CatalogState], ref: CatalogueRef
) -> tuple[bool, str]:
    state = states.get((ref.org, ref.namespace, ref.key))
    return (state is not None, state.last_attempt_at if state is not None else "")


async def run_pass() -> None:
    if not await machines.fleet_at(get_client(), ENTITY_CATALOG_MIGRATION):
        return
    refused = await org_registry.work_refused()
    if refused is None:
        return
    decls = await catalogues.declarations()
    if not decls.complete:
        # The cut leaves out the same catalogues on every pass, and no removal is marked.
        log.warning(
            "entity catalogue declarations past the read's bound or unreadable: %d read",
            len(decls.refs),
        )
    states, whole = await entity_catalog_state.read_all()
    if not whole:
        # The rows written longest ago were left out; each run reads its own state again.
        log.warning("entity catalogue state rows past %d: this pass read the newest", len(states))
    try:
        held = await entity_catalog.held_partitions(refused)
    except Exception as e:  # noqa: BLE001 — telemetry: the gauge goes stale, the pass goes on
        pass_context.note_failure(e, "entity_catalog.held_gauge")
    else:
        metrics_gauges.set_entity_catalog_held(held, fresh_for=HELD_GAUGE_FRESH_S)
    refresh_s = settings.knowledge_entity_catalog_refresh_s
    now = utc_now()
    # Removals first, each within its own bound: runs that fill the pass must not starve
    # them, nor they the runs.
    await entity_catalog.mark_removed(
        decls, states, refused, now=now, refresh_s=refresh_s, stop_at=time.monotonic() + REMOVE_S
    )
    await entity_catalog.purge_removed(
        decls, states, refused, now=now, stop_at=time.monotonic() + REMOVE_S
    )
    clock = time.monotonic()
    for key in [k for k, until in _BACKOFF.items() if until <= clock]:
        del _BACKOFF[key]
    due = [
        r
        for r in decls.refs
        if org_registry.takes_work(r.org, refused)
        and not _held_back(r, clock)
        and domain.is_due(states.get((r.org, r.namespace, r.key)), r.spec_digest, now, refresh_s)
    ]
    for ref in sorted(due, key=lambda r: _attempt_order(states, r)):
        pass_context.check_stop()
        if pass_context.time_left() < RUN_WORK_S:
            break  # the rest lead the next pass
        try:
            await _refresh_one(ref)
        except Exception as e:  # noqa: BLE001 — one catalogue's failure must not stop the others
            log.warning(
                "entity catalogue %s/%s/%s: %s", ref.org, ref.namespace, ref.key, type(e).__name__
            )


async def _refresh_one(ref: CatalogueRef) -> None:
    try:
        async with leases.holding(domain.run_lease(ref), ttl_s=RUN_LEASE_TTL_S) as held:
            if not held:
                return  # another replica runs it
            # Another copy may have run it since the pass read the states.
            state = await entity_catalog.current_state(ref)
            refresh_s = settings.knowledge_entity_catalog_refresh_s
            if not domain.is_due(state, ref.spec_digest, utc_now(), refresh_s):
                return
            # A spec approved since may drop it or change its operation: the next pass
            # reads the new declarations.
            if not await catalogues.still_approved(ref):
                return
            if domain.kind_changed(state, ref.decl.entity_kind):
                await _record(ref, "kind_changed")
                return
            await _run(ref)
    except leases.ClaimExpired:
        # The block ran out and cancelled the run, past every handler inside it.
        log.warning(
            "entity catalogue %s/%s/%s: run outlasted its lease", ref.org, ref.namespace, ref.key
        )
        await _record(ref, "timeout")
    except OverloadedError as e:
        _hold_back_unreadable(ref, e)


async def _run(ref: CatalogueRef) -> None:
    # Past the cache, which may predate a kind registered on another replica; the read
    # refreshes it for the commit's own read of the kind.
    kind = await entity_kind(ref.org, ref.namespace, ref.decl.entity_kind, fresh=True)
    if kind is None:
        await _record(ref, "kind_removed")
        return
    try:
        result = await broker.run_service(
            ref.org,
            ref.namespace,
            ref.source_name,
            ref.decl.operation,
            {},
            time.monotonic() + RUN_DEADLINE_S,
            # A mapped operation's source worker answers first, within the operation's own
            # max_rows and max_result_bytes over every column: a cut there is operation_cap.
            max_rows=PUT_ROWS_MAX,
            # Only the declared columns enter the answer Loom holds, its byte bound and its
            # memory.
            fields=domain.declared_columns(ref.decl),
        )
    except Exception as e:  # noqa: BLE001 — a live call that raised is a failed run
        # A bare LookupError is run_service's own: the registration or its operation left
        # since the declarations read. A KeyError or an IndexError is a fault.
        if type(e) is LookupError:
            await _record(ref, "not_found")
        else:
            await _failed(ref, "live call", e)
        return
    code = domain.classify(result)
    if code or result.table is None:
        await _record(ref, code or "failed")
        return
    columns = [name for name, _type in result.table.columns]
    try:
        # Once: a retried commit writes the same records.
        projected = await entity_catalog.project(ref, kind, columns, result.table.rows)
    except Exception as e:  # noqa: BLE001 — rows that make no records are a failed run
        await _failed(ref, "projection", e)
        return
    for attempt in range(1, APPLY_ATTEMPTS + 1):
        try:
            with pipeline_actor(ENTITY_CATALOG_ACTOR):
                state = await entity_catalog.apply_run(ref, projected)
            break
        except Exception as e:  # noqa: BLE001 — a failed apply is a failed run, recorded like one
            if attempt < APPLY_ATTEMPTS and ch_errors.is_transient_network_error(e):
                # put_records writes only what changed: a retry writes what the first did not.
                await asyncio.sleep(APPLY_RETRY_S)
                continue
            await _failed(ref, "apply", e)
            return
    log.info(
        "entity catalogue %s/%s/%s: %s rows=%d dropped=%s",
        ref.org,
        ref.namespace,
        ref.key,
        state.state,
        state.rows,
        state.dropped,
    )
    # Outside the state lease and after the run is recorded, so a retry of the apply never
    # repeats a removal and a failed removal never fails the run.
    await entity_catalog.expire(ref)
