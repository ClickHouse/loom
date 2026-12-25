"""knowledge.vector_search_set and knowledge.vector_search_status: a namespace's
document vector search method, `brute_force` or `hnsw`, and the status of its index.

The choice is the namespace's `method` row of `loom.chunk_vector_state`, and this
module is that slot's only writer. A row that says `hnsw` is written after a `reset` of
the namespace, never before it and never without one: the index build then finds no
`ready` row that names the newest reset, and builds the index from an empty partition.
`brute_force` writes the `method` row alone; searches stop reading the index within
the state cache period, and the index build drops the partitions.

`hnsw` is refused, with one sentence and no row written, while the deployment cannot
serve an index of the namespace (`server/knowledge/domain/vector_search_option.py`),
among them while the index's loaded bytes would pass the vector index memory budget or
the org's share of it (`budget.refusal`, which reads three sums of the ready graphs'
figures). A build that would wait for a build slot is no refusal, so neither op reads
the builds in flight: the set succeeds and the build starts on its own. So is `hnsw` for a
namespace whose index is not placed in an index table yet while every table it could
take is at the part budget, or at the org's share of it (`placement.choose`): its build
would be held. A fact that cannot be read refuses it. `brute_force` is never refused.

The status says whether a search of the namespace that sets only its query reads the
index now by asking the read path's own plan (`vector_index_read.default_search_skip`).
It reports the graphs' loaded bytes the namespace's `build` row records as its own,
else the block model of the namespace's parts: a row the release before this one wrote
as failed for the index cache sums every org's graphs. For an index a search may read
it lists each ClickHouse replica and whether that replica holds the index loaded
(`replicas`, from the build's warm-ups: `server/core/vectors/index/warm.py`); a host name
is deployment data, so only a platform admin reads it, and anyone else the replica's
place in host-name order. It names the index table the namespace's index is in
(`table`), and to a platform admin that table's active parts against the part budget
(`part_budget`), or for a namespace not placed yet those of the table it would take. It
also reports the default method of every vector class (`class_defaults`), which no
namespace's rows enter.

A set compares the request with the method the row stores, whatever it says: a
`brute_force` set over a row that holds another value (a method a newer build wrote)
writes `brute_force`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any

from server.auth import authz
from server.auth.context import current_auth
from server.auth.machines import fleet_at
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError
from server.core.naming import is_reserved_name
from server.core.schema import preflight, vector_index_ddl
from server.core.vectors.index import budget, classes, methods, placement, warm
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.identity.app import retention_stamp
from server.knowledge.api.models_vector_search import (
    ReplicaWarmth,
    VectorClassDefault,
    VectorPartBudget,
    VectorSearchEstimate,
    VectorSearchReference,
    VectorSearchSetInput,
    VectorSearchSetOutput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app import vector_index_read, vector_search_report
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.knowledge.store import vector_method_watch as watch_store
from server.memory.app.provenance import writer_actor
from server.memory.domain.vector_index import INDEX_SPECS
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)


async def _read[T](what: str, reading: Awaitable[T]) -> T | None:
    """A fact the eligibility decision reads; None when it cannot be read, which
    refuses `hnsw`."""
    try:
        return await reading
    except Exception as e:  # noqa: BLE001 — an unreadable fact refuses the index, never fails the status
        log.warning("vector search option: %s unreadable: %s", what, error_summary(e))
        return None


async def _threshold_fields(org: str, namespace: str) -> dict[str, Any]:
    """The threshold fields of the namespace's whole document scope, from the watch's
    slots; none, and `degraded` names `threshold_unread`, when they cannot be read."""
    try:
        slots = await watch_store.scope_slots(org, namespace, "documents", "")
    except Exception as e:  # noqa: BLE001 — unread slots leave the fields null, never fail the status
        log.warning("vector search option: threshold slots unreadable: %s", error_summary(e))
        degradations.partial("knowledge", "threshold_unread")
        return {}
    return vector_search_report.status_fields({r.slot.partition("/")[0]: r for r in slots})


async def _facts(
    org: str,
    namespace: str,
    *,
    chunks_live: int,
    dims: int,
    memory_bytes: int,
    chosen: placement.Placement | None,
) -> rules.Facts:
    """What decides whether `hnsw` may be set for the namespace now. `chosen` is where a
    new placement of its index would go, None when it could not be read; a namespace
    whose index keeps its table passes a placement in it."""
    version = await _read("ClickHouse version", preflight.oldest_replica_version(get_client()))
    off = budget.switched_off()
    refused = None
    if not off:
        build = budget.BuildRequest(org, namespace, "documents", rows=chunks_live, dim=dims)
        refused = await _read("vector index budget", budget.refusal(build, specs=INDEX_SPECS))
    return rules.Facts(
        namespace_is_reserved=is_reserved_name(namespace),
        switched_off=off,
        min_chunks=settings.knowledge_vector_index_min_chunks,
        fleet_ready=await fleet_at(get_client(), DOCUMENT_INDEX.migration),
        clickhouse_version=version,
        clickhouse_refusal="" if version is None else preflight.floor_refusal(version),
        chunks_live=chunks_live,
        memory_bytes=memory_bytes,
        budget_refusal=refused,
        part_refusal=None if chosen is None else chosen.limit or "",
        part_budget=settings.vector_index_part_budget,
        parts_share=settings.vector_index_parts_per_org_max,
    )


async def _placed(org: str, namespace: str, index: vi.IndexState) -> str | None:
    """The index table the namespace's index is in: the one its table slot names, the
    first for a build that holds partitions with none; None when it is not placed yet."""
    placed = (await index_state.placed_tables(DOCUMENT_INDEX, org)).get(namespace)
    if placed is None and index.method == vi.HNSW and index.holds_partitions():
        return DOCUMENT_INDEX.index_table
    return placed


async def _choose(org: str) -> placement.Placement | None:
    """Where a new placement of an index of the org would go now (`placement.choose`);
    None when the fleet or a part count could not be read."""
    ready = await _read("fleet", fleet_at(get_client(), DOCUMENT_INDEX.tables_migration))
    if ready is None:
        return None
    return await _read(
        "vector index parts", placement.choose(DOCUMENT_INDEX, org, fleet_ready=ready)
    )


async def _part_budget(
    org: str, placed: str | None, chosen: placement.Placement | None
) -> VectorPartBudget | None:
    """The part figures of the table the namespace's index is in, or of the table a new
    placement would take, the one with the most room when none has; None when they
    could not be read."""
    table = placed or (chosen.table if chosen is not None else None)
    if table is None and chosen is not None and chosen.parts:
        table = min(chosen.parts, key=lambda t: chosen.parts[t])
    if table is None:
        return None
    parts = await _read("vector index parts", budget.table_parts(table))
    mine = await _read("vector index parts", budget.org_parts(table, org))
    if parts is None or mine is None:
        return None
    limit = settings.vector_index_part_budget
    allowance = settings.vector_index_parts_per_org_max * limit
    return VectorPartBudget(
        table=table.removeprefix("loom."), parts=parts, budget=limit, share=mine / allowance
    )


def _built_at(index: vi.IndexState) -> datetime | None:
    """When the build was first ready, as ClickHouse stamped it into the row."""
    try:
        return datetime.fromisoformat(str(index.detail[vi.READY_AT])).replace(tzinfo=UTC)
    except (KeyError, ValueError):
        return None


def _loaded(index: vi.IndexState, part_rows: list[int], dims: int) -> tuple[int, str]:
    """The namespace's graphs' loaded bytes and how they were counted: the figure its
    build row records as its own, else the block model of its parts at the index's
    declared width `dims`. A row the release before this one wrote records none of its
    own (`IndexState.loaded_bytes`), so its figure, which can sum every org's graphs,
    is never reported."""
    recorded = index.loaded_bytes()
    if recorded is None:
        return budget.graph_model_bytes(part_rows, dims), budget.BLOCK_CAPACITY
    observed = index.detail.get(vi.LOADED_BY) == budget.OBSERVED
    return recorded, budget.OBSERVED if observed else budget.BLOCK_CAPACITY


def _when(epoch: object) -> datetime | None:
    """A replica's clock reading in epoch seconds as a time; None when there is none."""
    return datetime.fromtimestamp(float(epoch), UTC) if isinstance(epoch, int | float) else None


async def _replicas(index: vi.IndexState) -> list[ReplicaWarmth]:
    """Each replica of the cluster and whether it holds the namespace's graphs loaded, as
    the build's warm-ups recorded it against the replicas' starts now. With the
    replicas unread, the replicas the warm-ups recorded, none of them warm: no search
    reads the graphs then. A platform admin reads each host name, anyone else its place
    in host-name order."""
    reps = await warm.replicas()
    known = {r.replica: r for r in reps or ()}
    names = sorted(known) if reps is not None else sorted(index.detail.get(vi.WARM) or {})
    hosts = authz.is_platform_admin(current_auth())
    out = []
    for place, name in enumerate(names, start=1):
        found = warm.entry(index.detail, name) or {}
        ms = found.get("ms")
        out.append(
            ReplicaWarmth(
                replica=name if hosts else str(place),
                warm=name in known and warm.warm_on(index.detail, known[name]),
                warmed_at=_when(found.get("at")),
                warmup_seconds=ms / 1000 if isinstance(ms, int | float) else None,
            )
        )
    return out


async def _index(
    org: str,
    namespace: str,
    index: vi.IndexState,
    *,
    model: str,
    width: int,
    dims: int,
    fleet_ready: bool,
    placed: str | None,
    chosen: placement.Placement | None,
) -> dict[str, Any]:
    """The status fields of a namespace whose method is `hnsw`: what the build holds,
    and whether a search reads it. `width` is the serving embedder's, the width of a
    search's query vector: an index declared for another width is read by no search.
    `dims` is the width the index table declares, its graphs' width. `placed` is the
    index table its index is in, None before it is placed, and `chosen` where it would
    be placed now."""
    disabled = budget.switched_off()
    parts = await repo.parts(
        org,
        namespace,
        model=str(index.detail.get("model") or model),
        table=placed or DOCUMENT_INDEX.index_table,
    )
    skip, below_age_ms = "", None
    if not disabled:
        skip = await vector_index_read.default_search_skip(
            org, namespace, model=model, width=width, ch=get_client()
        )
        verified = await index_state.verified_states(DOCUMENT_INDEX, org)
        below_age_ms = None if verified is None else verified.below_age_ms
    reason = rules.not_serving(
        index, skip, disabled=disabled, fleet_ready=fleet_ready, below_age_ms=below_age_ms
    )
    ready = rules.state(index, model=model, width=width, disabled=disabled) == vi.READY
    recall = index.detail.get("checked_recall")
    memory_bytes, counted_by = _loaded(index, parts["part_rows"], dims)
    # A row the release before this one wrote as failed for the index cache names none.
    limit = str(index.detail.get(vi.LIMIT) or "") if reason in (vi.QUEUED, vi.HELD) else ""
    readable = (ready or index.serving_graph() is not None) and not disabled
    return {
        "serving": not reason,
        "reason": reason,
        "detail": rules.detail(reason, limit),
        "chunks_indexed": parts["n"],
        "dead_share": int(index.detail.get("dead") or 0) / parts["n"] if parts["n"] else 0.0,
        "parts": parts["parts"],
        "checked_recall": float(recall) if isinstance(recall, int | float) else None,
        "built_at": _built_at(index),
        "verified_at": (
            as_aware_utc(index.build_written_at) if ready and index.build_written_at else None
        ),
        "index_bytes": parts["disk_bytes"],
        "memory_bytes": memory_bytes,
        "memory_counted_by": counted_by,
        "budget_limit": limit,
        "replicas": await _replicas(index) if readable else [],
        "table": placed.removeprefix("loom.") if placed else None,
        "part_budget": (
            await _part_budget(org, placed, chosen)
            if authz.is_platform_admin(current_auth())
            else None
        ),
    }


def _class_defaults() -> list[VectorClassDefault]:
    """Every vector class's default method. A `codes_first` default names the class's
    tables it reads exactly: their vector column carries no Quantized codec."""
    out = []
    for cls in classes.VECTOR_CLASSES:
        method = methods.class_default(cls)
        exact = {t for t, col in classes.columns_of(cls) if methods.scan_method(t, col) == "exact"}
        listed = sorted(exact) if method == "codes_first" else []
        out.append(VectorClassDefault(vector_class=cls, method=method, exact_tables=listed))
    return out


async def _status(org: str, namespace: str, index: vi.IndexState) -> dict[str, Any]:
    """The status object of a namespace whose state rows are `index`."""
    embedder = get_embedder()
    model = embedder.model_name
    dims = await index_state.declared_width(DOCUMENT_INDEX) or settings.embedding_dim
    # A build copies no chunk past its expiry: an index holds the live chunks not past
    # it (`server/knowledge/store/vector_index.py`).
    scope = (org, namespace)
    days = (await retention_stamp.index_ttl_days(DOCUMENT_INDEX.index_table, {scope}))[scope]
    chunks_live = await repo.live_chunks(org, namespace, model=model, days=days)
    cost = reference.estimate(
        chunks=chunks_live,
        dims=dims,
        quantization=vector_index_ddl.quantization(dims),
        connections=vector_index_ddl.MAX_CONNECTIONS,
    )
    placed = await _placed(org, namespace, index)
    chosen = placement.Placement(placed) if placed else await _choose(org)
    facts = await _facts(
        org,
        namespace,
        chunks_live=chunks_live,
        dims=dims,
        memory_bytes=cost.memory_bytes,
        chosen=chosen,
    )
    refusal = rules.refusal(facts)
    row = reference.reference(chunks=chunks_live, dims=dims)
    indexed = index.method == vi.HNSW
    status: dict[str, Any] = {
        "method": vi.HNSW if indexed else vi.BRUTE_FORCE,
        "state": rules.state(index, model=model, width=embedder.dim, disabled=facts.switched_off),
        "serving": False,
        "embedding_model": str(index.detail.get("model") or model) if indexed else model,
        "embedding_dim": int(index.detail.get("width") or dims) if indexed else dims,
        "chunks_live": chunks_live,
        "estimate": VectorSearchEstimate(**cost._asdict()),
        "reference": None if row is None else VectorSearchReference(**row._asdict()),
        "eligible": not refusal,
        "refusal": refusal,
        "class_defaults": _class_defaults(),
    }
    status.update(await _threshold_fields(org, namespace))
    if indexed:
        status.update(
            await _index(
                org,
                namespace,
                index,
                model=model,
                width=embedder.dim,
                dims=dims,
                fleet_ready=facts.fleet_ready,
                placed=placed,
                chosen=chosen,
            )
        )
    return status


async def _held(org: str, namespace: str) -> vi.IndexState:
    """The namespace's state rows, read now: a row another replica wrote is in them."""
    with own_write_reads():
        return await index_state.build_state(DOCUMENT_INDEX, org, namespace)


async def handle_vector_search_status(input: VectorSearchStatusInput) -> VectorSearchStatusOutput:
    index = await _held(input.org, input.namespace)
    return VectorSearchStatusOutput(**await _status(input.org, input.namespace, index))


async def handle_vector_search_set(input: VectorSearchSetInput) -> VectorSearchSetOutput:
    """Set the namespace's method. The method it holds changes nothing, except `hnsw`
    on a failed build, which writes a reset. A dry run answers the status alone."""
    org, namespace = input.org, input.namespace
    index = await _held(org, namespace)
    status = await _status(org, namespace, index)
    held = index.method or vi.BRUTE_FORCE
    again = input.method == held == vi.HNSW and status["state"] == vi.FAILED
    if input.dry_run or (input.method == held and not again):
        return VectorSearchSetOutput(**status, changed=False)
    actor = writer_actor() or "-"
    if input.method == vi.HNSW:
        if status["refusal"]:
            raise PreconditionFailedError(status["refusal"], reason="not_eligible")
        # The reset first: no pass may find the method `hnsw` beside a `ready` row.
        await index_state.request_reset(DOCUMENT_INDEX, org, [namespace], vi.RESET_SET, actor=actor)
    if not again:
        await index_state.write_method(DOCUMENT_INDEX, org, namespace, input.method, actor=actor)
    # The answer and this process's next search read the rows.
    index_state.forget(DOCUMENT_INDEX, org)
    index = await _held(org, namespace)
    return VectorSearchSetOutput(**await _status(org, namespace, index), changed=True)
