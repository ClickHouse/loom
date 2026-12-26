"""An entity catalogue's commit and its state (docs/features/knowledge.md#entity-catalogues).

`project` turns a run's rows into the kind's records (`entity_catalog.project_rows`).
`apply_run` then, under the catalogue's state lease, reads the state row, judges each
partition's count against it with the removal guard (`entity_catalog.guard`), refuses a
run that would leave the row more than `PARTITIONS_MAX` partitions, writes the accepted
partitions through `put_records`, which retires the records the snapshot no longer holds
outside the held partitions, and writes the state row. `put_records` stores the records
in chunks, so a commit that fails part way may leave some of them written and the state
row as it was; the next accepted run writes the rest and retires those it no longer
returns, even in a partition the state row never counted. A held partition's records
stay current until a namespace admin confirms it (`confirm`) or enough agreeing runs do.
`record_failure` writes a failed run's state under the same lease, or nothing while
another holder keeps it: a write without the lease could put back an older copy.

Retired records keep resolving for `knowledge_entity_catalog_history_days`; `expire` and
`purge_removed` then remove them, each bounded by `REMOVE_BATCH` records and `REMOVE_S`.

The worker runs a catalogue's live call outside the state lease and holds it only around
the commit. This module reads no live plane: the worker hands it the rows.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Final

from server.core import ch_errors, leases, org_registry
from server.core.ch import sequential_reads
from server.core.datetimes import to_whole_ms, utc_now
from server.core.errors import (
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.knowledge.domain import entity_catalog as domain
from server.knowledge.domain.entity_catalog import (
    PARTITIONS_MAX,
    CatalogState,
    CatalogueRef,
    ConfirmPlan,
    Declarations,
    Projected,
)
from server.knowledge.store import entity_catalog_state as store
from server.knowledge.store import sources as source_store
from server.memory.app import entity_key
from server.memory.app.entity_records import (
    LEASE_WAIT_S,
    REMOVE_BATCH,
    put_records,
    remove_expired,
    retire_origin,
    retired_left,
)
from server.memory.domain.entity_kinds import EntitySpec
from server.memory.domain.provenance import ENTITY_CATALOG_ACTOR, source_class_for
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: a commit's own work for a full catalogue (PUT_ROWS_MAX records): the
# state row's read and write, the records' owners, each chunk's keep-out check, aliases
# and rows, and the retirement of the records the snapshot no longer holds
# (tests/integration/test_entity_catalog.py times one)
COMMIT_WORK_S: Final = 30.0
# The commit's block under the state lease: put_records first waits for another write of
# the kind's records to end.
STATE_WORK_S: Final = LEASE_WAIT_S + COMMIT_WORK_S
STATE_TTL_S: Final = leases.claim_ttl_s(STATE_WORK_S)
# not a setting: how long a commit waits for another holder of the state lease
STATE_WAIT_S: Final = 15.0
# not a setting: one removal of records past the history window
REMOVE_S: Final = 60.0
# The audit row of a confirmation, which names the admin.
CONFIRM_EVENT: Final = "live.catalogue.confirm"


def _state_lease(org: str, namespace: str, key: str) -> AbstractAsyncContextManager[bool]:
    return leases.holding(
        domain.state_lease(org, namespace, key), ttl_s=STATE_TTL_S, wait_s=STATE_WAIT_S
    )


async def project(
    ref: CatalogueRef, kind: EntitySpec, columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> Projected:
    """The records of a complete run's `rows`, whose cells are in the order of `columns`."""
    await entity_key.ensure()
    # Seconds of pure work for a full catalogue: off the event loop.
    return await asyncio.to_thread(domain.project_rows, columns, rows, ref.decl, kind, ref.org)


async def apply_run(ref: CatalogueRef, projected: Projected) -> CatalogState:
    """Commit a run's `projected` records: the removal guard judges each partition's count
    against the state read under the state lease, so a confirmation that landed during
    the run counts; the accepted partitions' records go through `put_records`, which
    retires the records the snapshot no longer holds outside the held partitions, and the
    state the run leaves is written. OverloadedError while the state lease stays busy, or
    when the state row is one this build cannot read (nothing is written: a first run's
    state would accept every partition), and ValidationError (`too_many_partitions`) when
    the state row would hold more than PARTITIONS_MAX partitions, the run's with those the
    guard holds, each before any write; whatever `put_records` raises, after which part of
    the records may be written."""
    async with _state_lease(ref.org, ref.namespace, ref.key) as leased:
        if not leased:
            raise OverloadedError("the catalogue's state is busy", retry_after_s=int(STATE_WAIT_S))
        with sequential_reads():
            state = await store.read_state(ref.org, ref.namespace, ref.key) or CatalogState()
        now = utc_now()
        outcome = domain.guard(
            projected.partitions,
            state,
            settings.knowledge_entity_catalog_partition_keep_ratio,
            settings.knowledge_entity_catalog_auto_confirm_runs,
            now,
        )
        if domain.partitions_after(outcome) > PARTITIONS_MAX:
            raise ValidationError(
                f"more than {PARTITIONS_MAX} partitions", reason="too_many_partitions"
            )
        put = await put_records(
            ref.org,
            ref.namespace,
            ref.decl.entity_kind,
            ref.origin,
            projected.records,
            held=outcome.held.keys(),
            actor=ENTITY_CATALOG_ACTOR,
            source_class=source_class_for(default="imported"),
        )
        kept = domain.accepted(projected, set(put.refused_rows))
        new = domain.after_success(
            state, kept, put.refused, outcome, now, ref.spec_digest, ref.decl
        )
        await store.write_catalog_state(ref.org, ref.namespace, ref.key, new)
    if outcome.held:
        log.info(
            "entity catalogue %s/%s/%s: %d partitions held, %d retired",
            ref.org,
            ref.namespace,
            ref.key,
            len(outcome.held),
            put.retired,
        )
    return new


async def current_state(ref: CatalogueRef) -> CatalogState | None:
    """The catalogue's state as last written, read sequentially: what a run that took the
    run lease decides on, since another replica may have run it since the pass read."""
    with sequential_reads():
        return await store.read_state(ref.org, ref.namespace, ref.key)


async def _remove_expired(org: str, namespace: str, kind: str, origin: str) -> int:
    """One bounded removal of an origin's records past the history window."""
    async with asyncio.timeout(REMOVE_S):
        return await remove_expired(
            org,
            namespace,
            kind,
            origin,
            settings.knowledge_entity_catalog_history_days,
            actor=ENTITY_CATALOG_ACTOR,
            limit=REMOVE_BATCH,
        )


async def expire(ref: CatalogueRef) -> int:
    """Remove up to REMOVE_BATCH of the catalogue's records retired before the history
    window, within REMOVE_S, after a run applied and outside its state lease. A failure or
    a timeout is logged and leaves the rest to the next run, which stays a success.
    Answers the records removed."""
    try:
        return await _remove_expired(ref.org, ref.namespace, ref.decl.entity_kind, ref.origin)
    except Exception as e:  # noqa: BLE001 — a removal left for the next run must not fail this one
        log.warning(
            "entity catalogue %s/%s/%s: removal past the history window failed: %s",
            ref.org,
            ref.namespace,
            ref.key,
            type(e).__name__,
        )
        return 0


async def purge_removed(
    decls: Declarations,
    states: Mapping[tuple[str, str, str], CatalogState],
    refused: Collection[str],
    *,
    now: datetime,
    stop_at: float,
) -> int:
    """Remove the records of each removed catalogue of an org that takes work, declared
    by no approved spec and past the history window since its removal, the oldest removal
    first: REMOVE_BATCH records of each per pass, each call within REMOVE_S and none
    starting after `stop_at` (time.monotonic()). A call that removes nothing marks the
    catalogue purged once no retired record of it is left, in or past the window, so no
    later pass calls again. A failure is logged and the next pass resumes. Answers the
    records removed."""
    history_days = settings.knowledge_entity_catalog_history_days
    declared = {(r.org, r.namespace, r.key) for r in decls.refs}
    due = sorted(
        (
            (state.removed_at, at)
            for at, state in states.items()
            if at not in declared
            and org_registry.takes_work(at[0], refused)
            and state.entity_kind
            and domain.purge_due(state, now, history_days)
        ),
    )
    removed = 0
    for _, (org, ns, key) in due:
        if time.monotonic() > stop_at:
            break
        kind, origin = states[(org, ns, key)].entity_kind, domain.origin_of(key)
        try:
            n = await _remove_expired(org, ns, kind, origin)
            # The window ends on the database's clock, which may lag this one: a record it
            # still keeps is removed by a later pass.
            if n == 0 and not await retired_left(org, ns, kind, origin):
                await _rewrite(org, ns, key, _purged)
        except Exception as e:  # noqa: BLE001 — one catalogue's removal must not stop the others
            log.warning(
                "entity catalogue %s/%s/%s: removal of a removed catalogue failed: %s",
                org,
                ns,
                key,
                type(e).__name__,
            )
            continue
        removed += n
    return removed


def _purged(state: CatalogState) -> CatalogState | None:
    if state.state != "removed" or state.purged:
        return None  # declared again since, or marked already
    return state.model_copy(update={"purged": True})


async def _rewrite(
    org: str,
    namespace: str,
    key: str,
    change: Callable[[CatalogState], CatalogState | None],
    *,
    first: CatalogState | None = None,
) -> CatalogState | None:
    """The state `change` makes of one state row, or of `first` when there is none,
    written under its state lease; None, writing nothing, when the lease stays busy, there
    is neither or nothing changes."""
    async with _state_lease(org, namespace, key) as leased:
        if not leased:
            return None
        with sequential_reads():
            state = await store.read_state(org, namespace, key) or first
        new = change(state) if state is not None else None
        if new is not None:
            await store.write_catalog_state(org, namespace, key, new)
    return new


async def record_failure(ref: CatalogueRef, code: str) -> CatalogState | None:
    """Write a failed run's state (`after_failure`) under the state lease; None, writing
    nothing, while another holder keeps the lease. OverloadedError, writing nothing, for a
    state row this build cannot read."""
    return await _rewrite(
        ref.org,
        ref.namespace,
        ref.key,
        lambda s: domain.after_failure(s, code, utc_now(), ref.spec_digest, ref.decl.entity_kind),
        first=CatalogState(),
    )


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
    stop_at: float,
) -> int:
    """Mark removed each catalogue of an org that takes work that two complete reads of
    the declarations, `refresh_s` or more apart, both missed, retiring every live record
    of its origin first; a declared catalogue that carries a miss or is marked removed is
    found again (`after_found`), so the two misses are consecutive. Nothing when `decls`
    is not complete. No miss is noted after `stop_at` (time.monotonic()): a retirement
    reads every record of its origin, so the rest wait for the next pass, which retires
    only what is still live. A catalogue whose miss could not be cleared or noted, or
    whose records could not be retired, is logged and retried by the next pass, and the
    rest go on. Answers the catalogues marked removed."""
    if not decls.complete:
        return 0
    declared = {(r.org, r.namespace, r.key) for r in decls.refs}
    removed = 0
    for (org, ns, key), state in states.items():
        if not org_registry.takes_work(org, refused):
            continue
        try:
            if (org, ns, key) in declared:
                if domain.after_found(state) is not None:
                    await _rewrite(org, ns, key, domain.after_found)
                continue
            if domain.after_miss(state, now, refresh_s) is None or time.monotonic() > stop_at:
                continue
            removed += await _missed(org, ns, key, now, refresh_s)
        except Exception as e:  # noqa: BLE001 — one catalogue's failure must not stop the others
            log.warning(
                "entity catalogue %s/%s/%s: removal pass failed: %s",
                org,
                ns,
                key,
                type(e).__name__,
            )
    if removed:
        log.info("entity catalogues marked removed: %d", removed)
    return removed


async def _missed(org: str, ns: str, key: str, now: datetime, refresh_s: int) -> int:
    """Note one more miss of the catalogue `key` under its state lease; on the miss that
    removes it, retire every live record of its origin as of its removal time before the
    state says so, so a failed retirement is tried again by the next pass and no record's
    window ends after the catalogue's. 1 when it was marked removed."""
    async with _state_lease(org, ns, key) as leased:
        if not leased:
            return 0
        with sequential_reads():
            state = await store.read_state(org, ns, key)
        new = domain.after_miss(state, now, refresh_s) if state is not None else None
        if new is None:
            return 0
        if new.state == "removed" and new.entity_kind:
            # The time `removed_at` holds, to the millisecond both keep.
            at = to_whole_ms(now)
            retired = await retire_origin(org, ns, new.entity_kind, domain.origin_of(key), at)
            log.info("entity catalogue %s/%s/%s: removed, %d retired", org, ns, key, retired)
        await store.write_catalog_state(org, ns, key, new)
    return int(new.state == "removed")


async def namespace_states(org: str, namespace: str) -> dict[str, CatalogState]:
    """{`<source_name>:<operation>`: its state} of every catalogue of a namespace."""
    return await store.read_namespace(org, namespace)


@dataclass(frozen=True, slots=True)
class ConfirmAnswer:
    plan: ConfirmPlan
    # False for a dry run, which writes nothing.
    confirmed: bool


async def confirm(
    org: str,
    namespace: str,
    source_name: str,
    operation: str,
    partition: str,
    *,
    preview_sha256: str,
    actor: str,
    request_id: str,
) -> ConfirmAnswer:
    """A namespace admin's confirmation of the held `partition` of the catalogue
    `operation` of the live source `source_name`, under its state lease. Without
    `preview_sha256` it is the dry run: what confirming accepts and its hash, with no
    audit row and no write. With the dry run's hash, the audit row is written, waited
    for, and the partition's baseline becomes the held count, a refresh asked for.
    PreconditionFailedError `not_held` for a partition that is not held,
    `preview_changed` (with the new `preview`) for a hash of another proposal or
    baseline; OverloadedError while a refresh writes the state, or for a state row this
    build cannot read, each `retryable` since it comes before any write;
    BackendUnavailableError when the audit row's insert fails, nothing confirmed, with
    no `retryable` of its own since a failed insert may still have written the row."""
    key = domain.catalogue_key(source_name, operation)
    async with _state_lease(org, namespace, key) as leased:
        if not leased:
            # Before the state is read or anything is written: a resend is safe on this
            # op, which is not idempotent.
            raise OverloadedError(
                "a refresh of this catalogue is writing; retry shortly",
                retry_after_s=5,
                retryable=True,
            )
        with sequential_reads():
            state = await store.read_state(org, namespace, key)
        if state is None or partition not in state.held:
            raise PreconditionFailedError(
                f"partition {quoted_name(partition)} of catalogue {operation} is not held",
                reason="not_held",
            )
        plan = domain.confirm_plan(state, source_name, operation, partition)
        if not preview_sha256:
            return ConfirmAnswer(plan, confirmed=False)
        if preview_sha256 != plan.preview_sha256:
            raise PreconditionFailedError(
                f"partition {quoted_name(partition)} of catalogue {operation} changed since its "
                f"preview: it now proposes {plan.proposed_rows} of {plan.accepted_rows} rows; "
                "review it and confirm again",
                reason="preview_changed",
                preview=asdict(plan),
            )
        try:
            await audit.emit_strict(
                CONFIRM_EVENT,
                org=org,
                namespace=namespace,
                actor=actor or "-",
                subject={
                    "source_name": source_name,
                    "operation": operation,
                    "partition": partition,
                    "accepted_rows": plan.accepted_rows,
                    "proposed_rows": plan.proposed_rows,
                },
                request_id=request_id,
            )
        except Exception as e:  # a confirmation must not land without its record
            raise BackendUnavailableError(
                "the confirmation could not be recorded; nothing was confirmed, retry",
                operation=CONFIRM_EVENT,
            ) from e
        new = domain.confirmed(state, partition, utc_now(), request_id)
        await store.write_catalog_state(org, namespace, key, new)
    return ConfirmAnswer(plan, confirmed=True)


async def held_catalogues(
    org: str, *, sample: int, scope: str, scope_params: Mapping[str, Any]
) -> tuple[int, list[dict[str, Any]]]:
    """How many catalogue partitions of the org the removal guard holds, in the
    namespaces `scope` admits (`failing_sources`' fragment and its parameters), and
    `sample` of them, the longest held first: {namespace, source_name, operation,
    accepted_rows, proposed_rows, held_since}, never the partition, a value of the
    upstream's rows. The caller decides who may read them."""
    found: list[dict[str, Any]] = []
    rows = await store.held_catalogues(org, scope=scope, scope_params=scope_params)
    for (namespace, key), state in rows.items():
        source_name, operation = domain.split_key(key)
        for partition, h in state.held.items():
            base = state.partitions.get(partition)
            found.append(
                {
                    "namespace": namespace,
                    "source_name": source_name,
                    "operation": operation,
                    "accepted_rows": base.baseline if base is not None else 0,
                    "proposed_rows": h.proposed,
                    "held_since": h.first_held_at,
                }
            )
    found.sort(key=lambda r: (r["held_since"], r["namespace"], r["source_name"], r["operation"]))
    return len(found), found[:sample]


async def held_partitions(refused: Collection[str]) -> int:
    """How many partitions the removal guard holds across the deployment, leaving out those
    of an org a pass refuses (`org_registry.takes_work`) and of a namespace no longer
    active, which `ops.incidents` does not list either, so that they page no one."""
    held = {
        pair: n
        for pair, n in (await store.held_counts()).items()
        if org_registry.takes_work(pair[0], refused)
    }
    inactive = await source_store.inactive_namespaces(sorted(held))
    return sum(n for pair, n in held.items() if pair not in inactive)
