"""The `copy/documents` row of each document namespace's coded copy (`loom.chunk_ivf`),
and the pass that keeps its count.

The copy of every namespace but a derived shadow is complete (`vector_copy`): it holds a
row for each chunk row no erasure stamped, a retired version's too, of a model the copies
are for, whose write carried a vector the copy can hold, though the chunk row may store
it empty. The runner of the migration `vector_copy.VECTORS_IN_COPY_MIGRATION` completed
every copy no back-fill had before it applied it (`prechecks.copy_backfill_complete`),
and every chunk write takes its copy row first (`chunk_writes`). So a search reads every
such namespace's vectors from its copy, whatever its row says, but for an access mirror's
per-item read, which ranks its chunks' own vectors. The row keeps what a read and the
builds decide by: `ready` with `{model, copied, total, ready_at}`, where `total` is the
namespace's chunk rows of `model` with an `embedding_dim` above 0 that no erasure
stamped, a retired version's too (`vi.COPY_NAMESPACES`), by which a search bounds the
copies it reads whole (`vector_index_read`). A shadow's copy is filled after the count
instead, and its row is its target's (`shadow_copy`).

- **Count.** Once a day (`COUNT_SECONDS`), last in the index worker's pass, after the
  upkeep of the clustered copies, the namespaces that hold vectors of the serving model
  (`vi.COPY_NAMESPACES`), one read of the deployment, each but a derived shadow written
  `ready` with its count where its row is of no such count: none, another model's,
  another count, or a walk an earlier build left, `WRITES_AT_ONCE` rows at a time, a
  namespace with no `ready` row of the model before one whose total changed; then the
  shadows it lists are filled (`shadow_copy.fill`), up to the pass's budget, and for at
  least `FILL_LEAST_SECONDS`. While one waits for every live process to run their
  migration or is left unfilled, or when their pass fails or is stopped, the same
  shadows are filled again after `COUNT_RETRY_SECONDS`, with no count. Like every turn
  of the pass, the count begins only while the pass's budget
  (`build.PASS_BUDGET_SECONDS`) is unspent, and then runs to its end, its read for at
  most a fill statement's time: the budget bounds when work begins, and the pass may run
  on to the worker's deadline (`build.MAX_PASS_SECONDS`). Once spent budgets have kept a
  due count from beginning for longer than `COUNT_SECONDS`, each pass that keeps it
  waiting reports `copy.overdue`. Every other key of the row is kept: a generation an
  earlier build's back-fill trained stays for the erasure (`trained_namespaces`). An org
  that takes no work is skipped. A count not written whole, one whose read failed or was
  cut at its limit, one with a failed write and one the pass's deadline or a stop cut,
  is taken again after `COUNT_RETRY_SECONDS`: the rows it wrote say their count, so the
  next one writes the rows left and those whose total changed since. A failed read and
  each failed write are noted as the pass's failures. The pass runs at the background
  traffic class the worker's task is bound to. An embedding rebuild's publication counts
  the new model's rows at once (`recount`), for at most
  `provider_rebuild_backend.RECOUNT_SECONDS` while writers are drained; the daily count
  writes any row it left.
- **Upgrade.** Before that migration, `loom doctor` counts the namespaces but derived
  shadows whose row says `ready` (`census`), the copies a previous build's back-fill
  completed, until the ledger records the migration (`copies_whole`). The migration's
  runner completes the others (`vector_copy`) and leaves the `ready` copies as they are
  (`server/core/schema/prechecks.py`); the first count after it writes their rows.
- **Erasure.** A user erasure deletes the centroids an earlier build's back-fill trained
  and no read serves, for the namespaces it reaches (`trained_namespaces`): they may be
  means of a sample that holds the user's vectors. First each one's copy row forgets the
  generation (`forget_clusters`), so the copy is read as one cluster. A generation that
  serves is re-centred from the rows left instead (`vector_ivf_maintenance`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import Counter
from collections.abc import Collection, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.core import naming, org_registry
from server.core.background import bounded_gather
from server.core.ch import decision_reads, get_client, own_write_reads, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import build, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import shadow_copy, vector_ivf_build, vector_ivf_maintenance
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.copy"
COPY_SLOT: Final = methods.COPY_SLOT
GENERATION_SLOT: Final = methods.GENERATION_SLOT
# How often a pass counts the namespaces' rows again.
# not a setting: the count only bounds the copies one search reads whole
COUNT_SECONDS: Final = 86_400.0
# How long the next count waits after one not written whole: its read failed, a write
# failed, or the pass's deadline or a stop cut it.
# not a setting: an aggregate over the deployment is not run again every pass
COUNT_RETRY_SECONDS: Final = 900.0
# The least the shadow fill runs in a pass, from its own start, where the builds and the
# count before it used the pass's budget up: each fill goes on from the place the last
# left, and a shadow left unfilled is read from its chunks.
# not a setting: a share of the pass, as the upkeep's end is
FILL_LEAST_SECONDS: Final = 20.0
# The `ready` rows one count writes at once.
# not a setting: each is one small statement, and the stores' pools bound them all
WRITES_AT_ONCE: Final = 8
# The keys a walk of an earlier build's back-fill wrote, which a counted row drops.
_WALK_KEYS: Final = ("phase", "cursor", "caught", "reason")
# The times a `ready` row keeps from the row it replaces.
_READY_KEPT: Final = (vi.STARTED_AT, vi.FILL_STARTED_AT, vi.READY_AT)
# The keys of a copy's row that come from a trained generation and its recall check.
_CLUSTERS: Final = (
    "generation",
    methods.FILED_IDS,
    vector_ivf_maintenance.OF_MEMBERS,
    "band",
    "band_held_by",
    "clusters",
    "clusters_capped_by",
    "sample_rows",
    "probes",
    "codes_multiplier",
    "recall",
    "recall_strict",
    vector_ivf_build.RECALL_REFERENCE,
)

# When this process's next count is due (`time.monotonic()`), and since when passes
# whose budget was spent have kept a due count from beginning (None while none has).
_due = -math.inf
_deferred_since: float | None = None


@dataclass(frozen=True)
class _Left:
    """The shadows a count listed for `model` that its fill left, with when the next fill
    of them is due (`time.monotonic()`)."""

    model: str
    shadows: frozenset[tuple[str, str]]
    due: float


_left: _Left | None = None


def reset() -> None:
    """Tests only."""
    global _due, _deferred_since, _left
    _due, _deferred_since, _left = -math.inf, None, None


async def write_ready(
    org: str,
    namespace: str,
    detail: Mapping[str, Any],
    *,
    actor: str,
    stamp: tuple[str, ...] = (),
) -> None:
    """Write the namespace's `ready` row with `detail`, its times kept from the row it
    replaces, and the store's clock under each key of `stamp`. A caller's copy of the
    kept times was read before the write, and is not sent."""
    sent = {k: v for k, v in detail.items() if k not in _READY_KEPT}
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        COPY_SLOT,
        vi.READY,
        detail=json.dumps(sent, sort_keys=True),
        keep=tuple(k for k in _READY_KEPT if k not in stamp),
        stamp=stamp,
        actor=actor,
    )


def counted(value: str, detail: Mapping[str, Any], *, model: str, rows: int) -> dict[str, Any]:
    """The detail of a `ready` row of `model` that counts `rows`; {} when the row, of
    value `value` and detail `detail`, already says so. Every key but a walk's is kept."""
    if value == vi.READY and detail.get("model") == model and detail.get("total") == rows:
        return {}
    kept = {k: v for k, v in detail.items() if k not in _WALK_KEYS}
    return kept | {"model": model, "copied": rows, "total": rows}


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """The count, when it is due, last in the index worker's pass, for the orgs that take
    work (`build.AfterPass`), and the fill of the shadows it lists (`_fill`); between two
    counts, the fill of the shadows the last one left, once it is due. Like every turn of
    the pass the count begins only while the pass's budget is unspent
    (`build.PASS_BUDGET_SECONDS`), and then runs to its end. Its outcomes are named
    `copy.<outcome>`: a read that failed or was cut at its limit (`copy.read_failed`), the
    rows written (`copy.counted`), those whose write failed (`copy.failed`), and a count
    spent budgets have kept waiting for longer than `COUNT_SECONDS` (`copy.overdue`); and
    `shadow.<outcome>`: the shadows filled (`shadow.filled`), those the deadline left
    (`shadow.pending`), those whose fill failed (`shadow.failed`) and those that wait
    (`shadow.waiting`)."""
    global _due, _deferred_since
    refused = after.refused
    if refused is None:
        return {}
    model = get_embedder().model_name
    now = time.monotonic()
    if now < _due:
        if _left is None or _left.model != model or now < _left.due:
            return {}
        set_query_tag(QUERY_TAG)
        return dict(await _fill(model, _left.shadows, refused, after))
    pass_context.check_stop()
    if now - after.started > build.PASS_BUDGET_SECONDS:
        # Still due: a later pass begins it inside its budget.
        if _deferred_since is None:
            _deferred_since = now
        return {"copy.overdue": 1} if now - _deferred_since > COUNT_SECONDS else {}
    _deferred_since = None
    set_query_tag(QUERY_TAG)
    whole = False
    try:
        rows, held = await _read(model)
    except Exception as e:  # noqa: BLE001 — an unread count must not fail the worker's pass
        pass_context.note_failure(e, "copy count")
        log.warning("copy count: not read: %s", error_summary(e))
        return {"copy.read_failed": 1}
    else:
        outcome = await _write(model, rows, held, refused)
        whole = not outcome["copy.failed"]
    finally:
        # A count not written whole, its read or a write failed or the pass's deadline or
        # a stop cut it, is taken again after the retry wait, not at the next pass.
        _due = time.monotonic() + (COUNT_SECONDS if whole else COUNT_RETRY_SECONDS)
    shadows = frozenset(key for key in rows if naming.is_shadow(key[1]))
    return dict(outcome + await _fill(model, shadows, refused, after))


async def _fill(
    model: str,
    shadows: frozenset[tuple[str, str]],
    refused: Collection[str],
    after: build.AfterPass,
) -> Counter[str]:
    """The fill of the counted `shadows` (`shadow_copy.fill`), with no statement begun past
    the pass's budget (`build.PASS_BUDGET_SECONDS`), or past `FILL_LEAST_SECONDS` from its
    own start where that is later: the upkeep of the clustered copies ran before the
    count. They are kept for a fill after `COUNT_RETRY_SECONDS` until one ends with none
    waiting or left unfilled: a pass stopped inside it raises before it ends."""
    global _left
    if not shadows:
        _left = None
        return Counter()
    begun = time.monotonic()
    _left = _Left(model, shadows, begun + COUNT_RETRY_SECONDS)
    deadline = max(after.started + build.PASS_BUDGET_SECONDS, begun + FILL_LEAST_SECONDS)
    try:
        filled = await shadow_copy.fill(model, shadows, refused, deadline=deadline)
    except Exception as e:  # noqa: BLE001 — a fill whose reads fail must not fail the worker's pass
        pass_context.note_failure(e, "shadow copy")
        log.warning("shadow copy: not filled: %s", error_summary(e))
        return Counter()
    if not (filled.waiting or filled.pending):
        _left = None
    return filled.outcome


async def recount(model: str) -> dict[str, int]:
    """The count of `model`'s rows at once, for an embedding rebuild's publication: the
    copy it published holds the new model's vectors, which every search bounds by."""
    rows, held = await _read(model)
    return dict(await _write(model, rows, held, await org_registry.work_refused()))


async def _read(model: str) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], Any]]:
    """The namespaces' rows that carry a vector of `model`, and their copy rows, both read
    in at most a fill statement's time (`copy_repo.FILL_SECONDS`), past which it raises
    TimeoutError. The count's statement takes the same ClickHouse limit; the bound here
    covers the copy rows' read as well, which Postgres answers under the Postgres
    authority, where no ClickHouse limit reaches it."""
    async with asyncio.timeout(copy_repo.FILL_SECONDS):
        rows = await copy_repo.copy_namespaces(model=model)
        slots = await index_state.read_slots(DOCUMENT_INDEX, [COPY_SLOT])
    return rows, {(str(r["org"]), str(r["namespace"])): r for r in slots}


async def _write(
    model: str,
    rows: Mapping[tuple[str, str], int],
    held: Mapping[tuple[str, str], Any],
    refused: Collection[str] | None,
) -> Counter[str]:
    """Write each counted namespace's `ready` row where it says another count,
    `WRITES_AT_ONCE` at a time, skipping a derived shadow, whose rows are its target's,
    and an org that takes no work. A namespace with no `ready` row of `model` is written
    before one whose total changed, so a count the pass's deadline cuts leaves the
    recounts behind."""
    outcome: Counter[str] = Counter()

    async def write(org: str, ns: str, detail: dict[str, Any], stamp: tuple[str, ...]) -> None:
        try:
            await write_ready(org, ns, detail, actor=DOCUMENT_INDEX.actor, stamp=stamp)
        except Exception as e:  # noqa: BLE001 — one namespace's row must not cost the others theirs
            outcome["copy.failed"] += 1
            pass_context.note_failure(e, "copy count")
            log.warning(
                "copy count %s/%s: not written: %s",
                log_value(org),
                log_value(ns),
                error_summary(e),
            )
        else:
            outcome["copy.counted"] += 1

    unready: list[Coroutine[Any, Any, None]] = []
    recounted: list[Coroutine[Any, Any, None]] = []
    for (org, ns), n in sorted(rows.items()):
        if naming.is_shadow(ns) or not org_registry.takes_work(org, refused):
            continue
        row = held.get((org, ns)) or {}
        value, was = str(row.get("value") or ""), row.get("detail") or {}
        detail = counted(value, was, model=model, rows=n)
        if not detail:
            continue
        stamp = () if value == vi.READY else (vi.READY_AT,)
        ready = value == vi.READY and was.get("model") == model
        (recounted if ready else unready).append(write(org, ns, detail, stamp))
    await bounded_gather(WRITES_AT_ONCE, unready + recounted)
    return outcome


async def copies_whole(*, ch: Any = None) -> bool:
    """Whether the ledger records the migration from which every copy is complete
    (`vector_copy`), whatever the copies' rows say: its runner completed every copy no
    back-fill had before it applied it, and every chunk write takes its copy row first."""
    row = await (ch or get_client()).query_one(vector_copy.VECTORS_IN_COPY_RECORDED)
    return bool(row and int(row["n"]))


async def census(model: str, *, ch: Any = None) -> tuple[int, int]:
    """Of the namespaces but a derived shadow that hold chunk vectors of `model` no
    erasure stamped, a retired version's too (`vi.COPY_NAMESPACES`), how many have a
    `ready` copy row of `model`, and how many there are, read now: the `loom doctor` line
    before the migration whose runner completes the others (`vector_copy`). A shadow is
    not counted: it keeps its chunks' vectors through that migration, and its fill's row
    is its target's (`shadow_copy`)."""
    client = ch or get_client()
    counted = await copy_repo.copy_namespaces(model=model, ch=client)
    names = [key for key in counted if not naming.is_shadow(key[1])]
    rows = await index_state.read_slots(DOCUMENT_INDEX, [COPY_SLOT], ch=client)
    ready = {
        (str(r["org"]), str(r["namespace"]))
        for r in rows
        if r["value"] == vi.READY and r["detail"].get("model") == model
    }
    return sum(1 for key in names if key in ready), len(names)


# The build state of an org's namespaces, and the rows of their `copy`, `generation` and
# `clusters` slots and of their derived shadows' `build` and `generation` slots.
ClusterState = tuple[list[IndexState], list[dict[str, Any]]]
_CLUSTER_SLOTS: Final = [
    COPY_SLOT,
    GENERATION_SLOT,
    methods.CLUSTERS_SLOT,
    methods.SHADOW_BUILD_SLOT,
    methods.SHADOW_GENERATION_SLOT,
]


async def cluster_state(org: str) -> ClusterState:
    """The org's `ClusterState`, read now for a user erasure, which acts on it."""
    with own_write_reads(), decision_reads():
        states = await index_state.org_build_states(DOCUMENT_INDEX, org)
        rows = await index_state.read_slots(DOCUMENT_INDEX, _CLUSTER_SLOTS, org=org)
    return states, rows


def trained_namespaces(state: ClusterState, namespaces: Collection[str]) -> list[str]:
    """For a user erasure: those of `namespaces` (the ones the erasure reaches) whose
    clusters an earlier build's back-fill trained and no read serves: each whose method
    is not `ivf`, whose copy's row names a generation and whose `generation` row names
    none. Its centroids are means of a sample of the chunks. A namespace whose
    generation serves is re-centred by the erasure
    (`vector_ivf_maintenance.recentre_and_delete`), and an `ivf` namespace is its
    build's. Until `forget_clusters` the same namespaces are found again, so a saga that
    stops between the centroids' delete and the forget deletes them again."""
    states, rows = state
    clustered = {s.namespace for s in states if s.method == vi.IVF}
    copies = {str(r["namespace"]): r for r in rows if r["slot"] == COPY_SLOT}
    served = {str(r["namespace"]) for r in rows if r["slot"] == GENERATION_SLOT and r["value"]}
    trained = {ns for ns, r in copies.items() if int(r["detail"].get("generation") or 0)}
    return sorted((set(namespaces) & trained) - clustered - served)


async def forget_clusters(org: str, namespaces: Collection[str], *, actor: str) -> None:
    """For an erasure that deletes the centroids of `namespaces`
    (`saga_steps._forget_centroids`), before it empties their `generation` rows: each
    copy's row that names a generation an earlier build's back-fill trained loses it,
    so the copy is read as one cluster."""
    rows = await index_state.read_slots(DOCUMENT_INDEX, [COPY_SLOT], org=org)
    for row in rows:
        ns = str(row["namespace"])
        if ns in namespaces and int(row["detail"].get("generation") or 0):
            detail = {k: v for k, v in row["detail"].items() if k not in _CLUSTERS}
            await index_state.write_slot(
                DOCUMENT_INDEX,
                org,
                ns,
                COPY_SLOT,
                str(row["value"]),
                detail=json.dumps(
                    {k: v for k, v in detail.items() if k not in _READY_KEPT}, sort_keys=True
                ),
                keep=_READY_KEPT,
                actor=actor,
            )
