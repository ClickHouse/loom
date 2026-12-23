"""The copy fill: a namespace's document chunks copied into `loom.chunk_ivf`, its coded
copy, until the copy holds a row for every chunk row that carries a vector.

A chunk write takes its copy row once every live replica runs the copy's migration
(`chunk_writes`); the rows written before that are copied here, by address, in batches
along a cursor. The namespace's `copy/documents` state row holds the walk: `backfilling`
with `{cursor, copied, started_at, phase, model}` while it walks, `ready` with the rows
the copy holds (`total`) once it is complete.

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
another model starts again from the first address.

An erasure deletes copy rows a batch may have read before it, and then the namespace's
state rows: each batch records its start first (the caller's `before`), and so does a
write of the `copy/documents` row that follows no batch, and the erasure waits out
every start inside the fill limit, so none writes a deleted row back.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Collection
from typing import Any, Final

from server.core import ch_params, instances
from server.core.vectors.index import build, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.domain import vector_copy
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
    `model` is complete: one read of the org's rows of that slot, none for no namespace."""
    if not namespaces:
        return set()
    rows = await index_state.read_slots(DOCUMENT_INDEX, [methods.COPY_SLOT], org=org)
    return {
        str(r["namespace"])
        for r in rows
        if r["namespace"] in namespaces
        and r["value"] == vi.READY
        and r["detail"].get("model") == model
    }


async def _write(
    org: str, namespace: str, value: str, detail: dict[str, Any], *, actor: str, start: bool = False
) -> None:
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.COPY_SLOT,
        value,
        detail=json.dumps(detail, sort_keys=True),
        keep=() if start else (vi.STARTED_AT,),
        stamp=(vi.STARTED_AT,) if start else (),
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
    before: Callable[[], Awaitable[bool]],
    actor: str,
) -> str:
    """Advance the namespace's copy fill by batches until `spent()`, or until it is
    complete. Each batch first awaits `before()`, which records the batch's start where
    an erasure waits it out, and stops the walk when False; so does a write of the
    `copy/documents` row that follows no batch: the walk's first, and its last. The
    value it leaves: `ready`, `backfilling`, or `waiting` while it settles or is
    stopped."""
    value, detail, age_ms = await copy_state(org, namespace)
    if value == vi.READY and detail.get("model") == model:
        return vi.READY
    if value != vi.BACKFILLING or detail.get("model") != model:
        if not await before():
            return "waiting"
        detail = {"phase": PHASE_WALK, "cursor": "", "copied": 0, "model": model}
        await _write(org, namespace, vi.BACKFILLING, detail, actor=actor, start=True)
    elif detail.get("phase") == PHASE_SETTLE:
        # The settle row is the walk's last write: waiting its age out, on the store's
        # clock, waits at least as long as waiting from the walk's start.
        if age_ms < settle_ms():
            return "waiting"
        detail |= {"phase": PHASE_CATCH_UP, "cursor": "", "caught": 0}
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
        if not await before():
            return "waiting"
        copied = await _batch(
            org, namespace, uris, model=model, cents=cents, count=catching_up, rows=rows
        )
        if copied is None and cents is not None:
            return vi.BACKFILLING
        if copied is None:  # an upper bound: the rows of the addresses walked
            copied = sum(n for _, n in found[: len(uris)])
        if not rows or copied < rows:  # a full read may have left rows of its addresses
            detail["cursor"] = uris[-1]
        detail["copied"] = int(detail.get("copied") or 0) + copied
        if catching_up:
            detail["caught"] = int(detail.get("caught") or 0) + copied
        await _write(org, namespace, vi.BACKFILLING, detail, actor=actor)
    if not passed_last:
        return vi.BACKFILLING
    if not await before():
        return "waiting"
    if not catching_up:
        detail |= {"phase": PHASE_SETTLE, "cursor": ""}
    elif int(detail.get("caught") or 0):
        detail |= {"cursor": "", "caught": 0}
    else:
        sizes = await copy_repo.cluster_sizes(org, namespace, model=model)
        done = {
            "model": model,
            "copied": int(detail.get("copied") or 0),
            "total": sum(sizes.values()),
        }
        await _write(org, namespace, vi.READY, done, actor=actor)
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
