"""An entity catalogue's commit and its state (docs/features/knowledge.md#entity-catalogues).

`project` turns a run's rows into the kind's records (`entity_catalog.project_rows`).
`apply_run` then, under the catalogue's state lease, reads the state row, writes the new
and changed records through `put_records` and writes the state row. `put_records` stores
the records in chunks, so a commit that fails part way may leave some of them written and
the state row as it was; the next accepted run writes the rest. `record_failure` writes a
failed run's state under the same lease, or nothing while another holder keeps it: a write
without the lease could put back an older copy. A refresh adds and changes records, never
retires one.

The worker runs a catalogue's live call outside the state lease and holds it only around
the commit. This module reads no live plane: the worker hands it the rows.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Final

from server.core import ch_errors, leases, org_registry
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import BackendUnavailableError, OverloadedError, ValidationError
from server.knowledge.domain import entity_catalog as domain
from server.knowledge.domain.entity_catalog import (
    PARTITIONS_MAX,
    CatalogState,
    CatalogueRef,
    Declarations,
    Projected,
)
from server.knowledge.store import entity_catalog_state as store
from server.memory.app import entity_key
from server.memory.app.entity_records import LEASE_WAIT_S, put_records
from server.memory.domain.entity_kinds import EntitySpec
from server.memory.domain.provenance import ENTITY_CATALOG_ACTOR, source_class_for

log = logging.getLogger(__name__)

# not a setting: a commit's own work for a full catalogue (PUT_ROWS_MAX records): the
# state row's read and write, the records' owners, and each chunk's keep-out check,
# aliases and rows (tests/integration/test_entity_catalog.py times one)
COMMIT_WORK_S: Final = 30.0
# The commit's block under the state lease: put_records first waits for another write of
# the kind's records to end.
STATE_WORK_S: Final = LEASE_WAIT_S + COMMIT_WORK_S
STATE_TTL_S: Final = leases.claim_ttl_s(STATE_WORK_S)
# not a setting: how long a commit waits for another holder of the state lease
STATE_WAIT_S: Final = 15.0


def _state_lease(org: str, namespace: str, key: str) -> AbstractAsyncContextManager[bool]:
    return leases.holding(
        domain.state_lease(org, namespace, key), ttl_s=STATE_TTL_S, wait_s=STATE_WAIT_S
    )


async def project(
    ref: CatalogueRef, kind: EntitySpec, columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> Projected:
    """The records of a complete run's `rows`, whose cells are in the order of `columns`.
    ValidationError (`too_many_partitions`) past PARTITIONS_MAX partitions."""
    await entity_key.ensure()
    # Seconds of pure work for a full catalogue: off the event loop.
    projected = await asyncio.to_thread(domain.project_rows, columns, rows, ref.decl, kind, ref.org)
    if len(projected.partitions) > PARTITIONS_MAX:
        raise ValidationError(
            f"more than {PARTITIONS_MAX} partitions", reason="too_many_partitions"
        )
    return projected


async def apply_run(ref: CatalogueRef, projected: Projected) -> CatalogState:
    """Commit a run's `projected` records through `put_records` and the state an accepted
    run leaves. OverloadedError while the state lease stays busy; whatever `put_records`
    raises, after which part of the records may be written."""
    async with _state_lease(ref.org, ref.namespace, ref.key) as held:
        if not held:
            raise OverloadedError("the catalogue's state is busy", retry_after_s=int(STATE_WAIT_S))
        with sequential_reads():
            state = await store.read_state(ref.org, ref.namespace, ref.key) or CatalogState()
        put = await put_records(
            ref.org,
            ref.namespace,
            ref.decl.entity_kind,
            ref.origin,
            projected.records,
            actor=ENTITY_CATALOG_ACTOR,
            source_class=source_class_for(default="imported"),
        )
        kept = domain.accepted(projected, set(put.refused_rows))
        new = domain.after_success(
            state, kept, put.refused, utc_now(), ref.spec_digest, ref.decl.entity_kind
        )
        await store.write_state(ref.org, ref.namespace, ref.key, new)
    return new


async def current_state(ref: CatalogueRef) -> CatalogState | None:
    """The catalogue's state as last written, read sequentially: what a run that took the
    run lease decides on, since another replica may have run it since the pass read."""
    with sequential_reads():
        return await store.read_state(ref.org, ref.namespace, ref.key)


async def _rewrite(
    org: str, namespace: str, key: str, change: Callable[[CatalogState], CatalogState | None]
) -> CatalogState | None:
    """The state `change` makes of one stored state row, written under its state lease;
    None, writing nothing, when the lease stays busy, the row is gone or nothing changes."""
    async with _state_lease(org, namespace, key) as held:
        if not held:
            return None
        with sequential_reads():
            state = await store.read_state(org, namespace, key)
        new = change(state) if state is not None else None
        if new is not None:
            await store.write_state(org, namespace, key, new)
    return new


async def record_failure(ref: CatalogueRef, code: str) -> CatalogState | None:
    """Write a failed run's state (`after_failure`) under the state lease; None, writing
    nothing, while another holder keeps the lease."""
    async with _state_lease(ref.org, ref.namespace, ref.key) as held:
        if not held:
            return None
        with sequential_reads():
            state = await store.read_state(ref.org, ref.namespace, ref.key)
        first = CatalogState(entity_kind=ref.decl.entity_kind)
        new = domain.after_failure(state or first, code, utc_now(), ref.spec_digest)
        await store.write_state(ref.org, ref.namespace, ref.key, new)
    return new


def failure_code(e: BaseException) -> str:
    """The fixed code an exception out of a run's live call, `project` or `apply_run` is
    recorded as, never its text."""
    if isinstance(e, OverloadedError):
        # A busy lease, a fleet gate of the records, or a keep-out list put_records could
        # not read or saw change.
        return "busy"
    if isinstance(e, ValidationError):
        reason = e.extra.get("reason")
        if reason == "kind_unknown":  # the kind left after the run read it
            return "kind_removed"
        return reason if reason in ("limit", "too_many_partitions") else "failed"
    if isinstance(e, leases.ClaimExpired):
        return "timeout"
    if isinstance(e, BackendUnavailableError) or ch_errors.is_transient_network_error(e):
        return "unavailable"
    return "failed"


async def mark_removed(
    decls: Declarations,
    states: Mapping[tuple[str, str, str], CatalogState],
    refused: Collection[str],
    *,
    now: datetime,
    refresh_s: int,
) -> int:
    """Mark removed each catalogue of an org that takes work that two complete reads of
    the declarations, `refresh_s` or more apart, both missed; a declared catalogue that
    carries a miss has it cleared, so the two misses are consecutive. Nothing when `decls`
    is not complete. Changes no record. Answers the catalogues marked removed."""
    if not decls.complete:
        return 0
    declared = {(r.org, r.namespace, r.key) for r in decls.refs}
    removed = 0
    for (org, ns, key), state in states.items():
        if not org_registry.takes_work(org, refused):
            continue
        if (org, ns, key) in declared:
            if state.missing_since:
                await _rewrite(org, ns, key, _found_again)
            continue
        if domain.after_miss(state, now, refresh_s) is None:
            continue
        new = await _rewrite(org, ns, key, lambda s: domain.after_miss(s, now, refresh_s))
        removed += new is not None and new.state == "removed"
    if removed:
        log.info("entity catalogues marked removed: %d", removed)
    return removed


def _found_again(state: CatalogState) -> CatalogState | None:
    return state.model_copy(update={"missing_since": ""}) if state.missing_since else None


async def namespace_states(org: str, namespace: str) -> dict[str, CatalogState]:
    """{`<source_name>:<operation>`: its state} of every catalogue of a namespace."""
    return await store.read_namespace(org, namespace)
