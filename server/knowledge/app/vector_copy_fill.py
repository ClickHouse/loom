"""The copy fill: a namespace's document chunks copied into `loom.chunk_ivf`, its coded
copy, until the copy holds a row for every chunk row that carries a vector.

A chunk write takes its copy row once every live replica runs the copy's migration
(`chunk_writes`); the rows written before that are copied here, by address, in batches
along a cursor. The namespace's `copy/documents` state row holds the walk: `backfilling`
with `{cursor, copied, total, started_at, phase, model}` while it walks, `ready` with
`{copied, total, started_at, ready_at, model}` once it is complete. `total` is the
namespace's live chunk rows that carry a vector, counted when the walk begins and again
when it catches up; `copied` is the copy's rows when the caller counts them at the start
of a pass, else the rows the walk copied, plus the rows each batch copies. A trained
walk's row also holds its `generation` and `band`. `progress` is the one figure of how
far a walk has come.

- `walk` follows the cursor to the last address.
- `settle` waits until every write that began before the walk could have read the gate
  shut has ended: a write's time limit and the state cache period, plus a heartbeat
  window, from the walk's start.
- `catch_up` walks again from the first address, copying what such a write left out. A
  catch-up that copies nothing writes `ready`; one that copies something walks again.

A clustered namespace's rows are copied with their cluster: each batch reads at most
`batch_rows` of them into the process, assigns them against the namespace's centroids
off the event loop, and inserts them; the cursor stays on the batch's addresses until a
read comes back short, so an address of more rows is copied over several batches. Any
other namespace's rows are copied inside ClickHouse with `cid` 0. Every statement
copies only rows the copy lacks, so a batch run twice copies nothing more. The cursor
lives in the row, so another process continues the walk where it stopped. A walk of
another model starts again from the first address. Two walks of one namespace at once
(a batch still running when the worker's lease passes to another process) can each
copy the same rows before either commits: a read takes a key held twice once, at the
cost of one of its spare keys.

An erasure deletes copy rows a batch may have read before it, and then the namespace's
state rows: each batch records its start first, through the caller's `before`, on its
build row or on the `copy/documents` row (`stamp_batches`), and so does a write of the
`copy/documents` row that follows no batch, and the erasure waits out every start
inside the fill limit, so none writes a deleted row back.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from typing import Any, Final

from server.auth import machines
from server.core import ch_params, instances
from server.core.vectors.index import build, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_copy import COPY_BACKFILL_MIGRATION
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo

# Addresses one batch reads, at most: fewer when their names pass one parameter's bytes
# (`ch_params.fitting`).
# not a setting: it bounds the statement's IN list.
FILL_URIS_MAX: Final = 1_000
# The rows of a clustered batch, about, read into the process. not a setting: it bounds
# a batch's memory.
FILL_ROWS_CLUSTERED: Final = 4_096
# The vector values a clustered batch holds at most: each is a Python float until the
# batch's insert, so a batch of 3,072-value vectors holds a third of the rows
# (`batch_rows`).
# not a setting: with FILL_ROWS_CLUSTERED it bounds a batch's memory, about 128 MiB.
BATCH_VALUES: Final = 4_096 * 1_024
# How long after a clustered batch begins its insert may still start: the batch's
# statements then end inside the fill limit an erasure waits out
# (`vi.FILL_TIME_LIMIT_SECONDS`). not a setting: derived from that limit
INSERT_BY_SECONDS: Final = copy_repo.FILL_SECONDS / 2
PHASE_WALK: Final = "walk"
PHASE_SETTLE: Final = "settle"
PHASE_CATCH_UP: Final = "catch_up"
# A ready copy's last clean repair check, on the store's clock (`vector_copy_backfill`).
CHECKED_TO: Final = "checked_to"
# The times a `copy/documents` row keeps from the row it replaces, and those a `ready`
# row keeps.
_KEPT: Final = (vi.STARTED_AT, vi.FILL_STARTED_AT)
_READY_KEPT: Final = (*_KEPT, vi.READY_AT, CHECKED_TO)
# The walk's own keys of the row. A `ready` row carries every other key the caller put
# in the walk's row: a trained walk's generation.
_WALK_KEYS: Final = frozenset(
    {"phase", "cursor", "copied", "caught", "total", "model", "reason", *_KEPT, vi.READY_AT}
)


def batch_rows(dim: int) -> int:
    """The rows of a clustered fill or rewrite batch of `dim`-value vectors:
    FILL_ROWS_CLUSTERED, fewer where they would hold more than BATCH_VALUES values."""
    return max(1, min(FILL_ROWS_CLUSTERED, BATCH_VALUES // max(dim, 1)))


def settle_ms() -> int:
    """How long after the walk's start every write that read the copy's gate shut has
    ended: a write's time limit and the state cache period, and a heartbeat window."""
    return build.whole_after_ms() + int(instances.live_window_s() * 1000)


async def copy_state(org: str, namespace: str) -> tuple[str, dict[str, Any], int]:
    """The namespace's `copy/documents` row, read now: its value ('' with none), its
    detail and its age in milliseconds."""
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.COPY_SLOT], org=org, namespace=namespace
    )
    if not rows:
        return "", {}, 0
    return str(rows[0]["value"]), rows[0]["detail"], int(rows[0]["age_ms"])


async def complete_copies(org: str, namespaces: Collection[str], *, model: str) -> set[str]:
    """Those of `namespaces` whose `copy/documents` row, read now, says their copy of
    `model` is complete: one read of the org's rows of that slot, or of the one
    namespace's row, and none for no namespace."""
    if not namespaces:
        return set()
    # A clustered read reads this whenever a statement comes back short, most often for
    # one namespace.
    only = next(iter(namespaces)) if len(namespaces) == 1 else None
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.COPY_SLOT], org=org, namespace=only
    )
    return {
        str(r["namespace"])
        for r in rows
        if r["namespace"] in namespaces
        and r["value"] == vi.READY
        and r["detail"].get("model") == model
    }


async def read_copies(
    org: str,
    namespaces: Iterable[str],
    *,
    model: str,
    values: Mapping[tuple[str, str], str] | None = None,
) -> dict[str, int]:
    """Of `namespaces`, those whose coded copy a read takes for `model` in place of the
    chunks' own vectors, each with the `total` its `copy/documents` row records: the
    org's cached state says the copy is `ready` and of `model`, since a copy of another
    model holds none of the vectors a query of this one ranks. None while the state
    cannot be read, and none until every live replica runs `COPY_BACKFILL_MIGRATION`: an
    earlier build publishes an embedding rebuild's emptied copies as soon as it clears
    their rows, while a cached state still says they are complete. A derived shadow has
    no copy (`vector_copy.holds`), so it is never among them. `values` is the org's
    state as the caller read it (`index_state.slot_values`), read here when None."""
    if values is None:
        values = await index_state.slot_values(DOCUMENT_INDEX, org)
    if not values:
        return {}
    ready = [
        ns for ns in dict.fromkeys(namespaces) if values.get((ns, methods.COPY_SLOT)) == vi.READY
    ]
    if not ready:
        return {}
    held = await index_state.slot_vectors(DOCUMENT_INDEX, org) or {}
    copies = {
        ns: row.total
        for ns in ready
        if (row := held.get((ns, methods.COPY_SLOT))) and row.model == model
    }
    if copies and not await machines.fleet_at_cached(COPY_BACKFILL_MIGRATION):
        return {}
    return copies


async def copies_serve(org: str, namespaces: Collection[str], *, model: str) -> bool:
    """Whether a read of `namespaces`' chunks under `model` takes every vector it ranks
    or measures from their coded copies: each one's copy is one a read takes
    (`read_copies`). A read of any other namespace takes the chunks' own."""
    if not namespaces:
        return False
    return set(namespaces) <= (await read_copies(org, namespaces, model=model)).keys()


def progress(value: str, detail: dict[str, Any]) -> int:
    """How far a copy has come, in whole percent of `copied` over `total`, rounded
    down: 100 once it is `ready`, and at most 99 before, since a walk may copy what
    its count did not see. What the status, the CLI and the dashboard all show."""
    if value == vi.READY:
        return 100
    total = int(detail.get("total") or 0)
    if value != vi.BACKFILLING or total <= 0:
        return 0
    return min(99, int(detail.get("copied") or 0) * 100 // total)


def _sent(detail: dict[str, Any], kept: tuple[str, ...]) -> str:
    """`detail` as a write sends it: without the times the store keeps from the row it
    replaces (`kept`). A caller's copy of them was read before the write, and would put
    back a time another walk's batch stamped since, which an erasure waits out."""
    return json.dumps({k: v for k, v in detail.items() if k not in kept}, sort_keys=True)


async def _write(
    org: str,
    namespace: str,
    value: str,
    detail: dict[str, Any],
    *,
    actor: str,
    start: bool = False,
    stamp: tuple[str, ...] = (),
) -> None:
    """The namespace's `copy/documents` row. A batch's start and the walk's own start
    are kept from the row it replaces, unless `start` stamps the walk's start anew."""
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.COPY_SLOT,
        value,
        detail=_sent(detail, _KEPT),
        keep=(vi.FILL_STARTED_AT,) if start else _KEPT,
        stamp=(vi.STARTED_AT, *stamp) if start else stamp,
        actor=actor,
    )


def _begun(model: str, total: int, phase: str = PHASE_WALK, reason: str = "") -> dict[str, Any]:
    """The row of a walk begun from the first address, with `total` rows to copy, in
    `phase`, and `reason` when it is not the walk's first."""
    detail: dict[str, Any] = {
        "phase": phase,
        "cursor": "",
        "copied": 0,
        "total": total,
        "model": model,
    }
    if reason:
        detail["reason"] = reason
    return detail


async def begin(
    org: str,
    namespace: str,
    *,
    model: str,
    total: int,
    actor: str,
    phase: str = PHASE_WALK,
    reason: str = "",
) -> dict[str, Any]:
    """Write the namespace's walk begun, from the first address, with `total` rows to
    copy, in `phase` (`walk`, or the caller's own first phase), and `reason` when it is
    not the walk's first; the detail it wrote back."""
    detail = _begun(model, total, phase, reason)
    await _write(org, namespace, vi.BACKFILLING, detail, actor=actor, start=True)
    return detail


async def advance(
    org: str, namespace: str, detail: dict[str, Any], *, actor: str, stamp: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Write the namespace's `backfilling` row with `detail`, its times kept and the
    store's clock under each key of `stamp`; `detail` back."""
    await _write(org, namespace, vi.BACKFILLING, detail, actor=actor, stamp=stamp)
    return detail


def stamp_batches(
    org: str, namespace: str, *, actor: str
) -> Callable[[dict[str, Any]], Awaitable[bool]]:
    """The `before` of a walk under no build row of its own: the start of each batch,
    and of each write that follows no batch, stamped on the `copy/documents` row,
    written with the walk's row as it stands."""

    async def before(detail: dict[str, Any]) -> bool:
        await advance(org, namespace, detail, actor=actor, stamp=(vi.FILL_STARTED_AT,))
        return True

    return before


async def rewrite_ready(
    org: str, namespace: str, detail: dict[str, Any], *, actor: str, stamp: tuple[str, ...] = ()
) -> None:
    """Write the namespace's `ready` row again with `detail`, its times kept, and the
    store's clock under each key of `stamp`."""
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.COPY_SLOT,
        vi.READY,
        detail=_sent(detail, _READY_KEPT),
        keep=_READY_KEPT,
        stamp=stamp,
        actor=actor,
    )


async def _batch(
    org: str,
    namespace: str,
    uris: list[str],
    *,
    model: str,
    cents: ivf.Centroids | None,
    count: bool,
    rows: int,
) -> int | None:
    """Copy the rows of `uris` the copy lacks, and how many; None when not counted. A
    clustered batch reads at most `rows` of them, so it counts them, and copies none
    (None) when its assignment ended too late to commit inside the fill limit. An
    unclustered one counts them first when `count` asks, and then copies only when some
    are missing."""
    if cents is not None:
        began = time.monotonic()
        read = await copy_repo.fill_rows(org, namespace, model=model, uris=uris, rows=rows)
        if not read:
            return 0
        cids = await asyncio.to_thread(ivf.assign_rows, [r["embedding"] for r in read], cents)
        if time.monotonic() - began > INSERT_BY_SECONDS:
            return None  # too late to commit inside the fill limit: the next batch reads them again
        assigned = {(org, namespace, model): ivf.Assigned(cids, cents.band)}
        await copy_repo.insert_copy_rows(vector_copy.copy_rows(read, clusters=assigned))
        return len(read)
    if not count:
        await copy_repo.fill_copy(org, namespace, model=model, uris=uris)
        return None
    missing = await copy_repo.missing_copy(org, namespace, model=model, uris=uris)
    if missing:
        await copy_repo.fill_copy(org, namespace, model=model, uris=uris)
    return missing


async def walk(
    org: str,
    namespace: str,
    *,
    model: str,
    cents: ivf.Centroids | None,
    spent: Callable[[], bool],
    before: Callable[[dict[str, Any]], Awaitable[bool]],
    actor: str,
    copied: int | None = None,
) -> str:
    """Advance the namespace's copy fill by batches until `spent()`, or until it is
    complete. Each batch first calls `before` with the walk's row as it stands, which
    records the batch's start where an erasure waits it out (on the caller's build row,
    or on the `copy/documents` row: `stamp_batches`) and stops the walk when False; so
    does a write of the `copy/documents` row that follows no batch: the walk's first,
    and its last. `copied` is the copy's rows as the caller counted them before the
    walk, which its count goes on from. The value it leaves: `ready`, `backfilling`, or
    `waiting` while it settles or is stopped."""
    value, detail, age_ms = await copy_state(org, namespace)
    if value == vi.READY and detail.get("model") == model:
        return vi.READY
    if value != vi.BACKFILLING or detail.get("model") != model:
        detail = _begun(model, await copy_repo.chunk_rows(org, namespace, model=model))
        if not await before(detail):
            return "waiting"
        await _write(org, namespace, vi.BACKFILLING, detail, actor=actor, start=True)
    elif detail.get("phase") == PHASE_SETTLE:
        # The settle row is the walk's last write: waiting its age out, on the store's
        # clock, waits at least as long as waiting from the walk's start.
        if age_ms < settle_ms():
            return "waiting"
        total = await copy_repo.chunk_rows(org, namespace, model=model)
        detail |= {"phase": PHASE_CATCH_UP, "cursor": "", "caught": 0, "total": total}
    if copied is not None:
        detail["copied"] = copied
    catching_up = detail.get("phase") == PHASE_CATCH_UP
    passed_last = False
    while not spent():
        found = await copy_repo.fill_uris(
            org, namespace, model=model, after=str(detail.get("cursor") or ""), uris=FILL_URIS_MAX
        )
        if not found:
            passed_last = True
            break
        rows = 0 if cents is None else batch_rows(cents.matrix.shape[1])
        uris = ch_params.fitting(_batch_uris(found, rows=rows))
        if not await before(detail):
            return "waiting"
        added = await _batch(
            org, namespace, uris, model=model, cents=cents, count=catching_up, rows=rows
        )
        if added is None and cents is not None:
            return vi.BACKFILLING
        if added is None:  # an upper bound: the rows of the addresses walked
            added = sum(n for _, n in found[: len(uris)])
        if not rows or added < rows:  # a full read may have left rows of its addresses
            detail["cursor"] = uris[-1]
        detail["copied"] = int(detail.get("copied") or 0) + added
        if catching_up:
            detail["caught"] = int(detail.get("caught") or 0) + added
        await _write(org, namespace, vi.BACKFILLING, detail, actor=actor)
    if not passed_last:
        return vi.BACKFILLING
    if not await before(detail):
        return "waiting"
    if not catching_up:
        detail |= {"phase": PHASE_SETTLE, "cursor": ""}
    elif int(detail.get("caught") or 0):
        detail |= {"cursor": "", "caught": 0}
    else:
        held = await copy_repo.copy_rows(org, namespace, model=model)
        done = {
            **{k: v for k, v in detail.items() if k not in _WALK_KEYS},
            "model": model,
            "copied": held,
            "total": int(detail.get("total") or held),
        }
        await _write(org, namespace, vi.READY, done, actor=actor, stamp=(vi.READY_AT,))
        return vi.READY
    await _write(org, namespace, vi.BACKFILLING, detail, actor=actor)
    return vi.BACKFILLING


def _batch_uris(found: list[tuple[str, int]], *, rows: int) -> list[str]:
    """The addresses of one batch, in order: every one found for an unclustered batch
    (`rows` 0), else the first ones that hold about `rows` rows, one at least, whose
    rows the batch reads `rows` at a time."""
    if not rows:
        return [uri for uri, _ in found]
    out: list[str] = []
    held = 0
    for uri, n in found:
        if out and held + n > rows:
            break
        out.append(uri)
        held += n
    return out
