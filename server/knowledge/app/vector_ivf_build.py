"""The `ivf` build of each document namespace whose `method` row says `ivf`: its coded
copy completed, clustered once it is large, and checked before any read routes by its
clusters.

One turn per namespace and pass, after the `hnsw` turns over the same state read
(`build.Plane.after_pass`). The namespace's `build` row (`detail.method = "ivf"`) holds
the build:

- A build begins when the row is of no build of the newest reset and the serving model.
  It takes a slot of the builds in flight, or waits `queued` (`budget.Flights`), and
  writes `clustering`, in phase `train` when the namespace's live rows reach the scan
  threshold (`thresholds.scan_rows`) or it is clustered already, else `fill`.
- `train` writes a new generation of centroids whole (`vector_centroids`): mini-batch
  k-means on a sample, numbered above every cluster id the copy holds; a namespace
  clustered already keeps its ids and moves each centroid to the mean of the rows left
  in it (`ivf.recentre`), so a writer that assigns by the serving generation keeps
  finding its rows. A namespace with no band asks for one within the part budget
  (`budget.allocate_band`) and records the answer in its `table/documents` row.
- `fill` completes the copy (`vector_copy_fill.walk`), each row with its cluster.
- `rewrite` moves the copy rows of no cluster of the generation (the fresh tier, and the
  ids of a generation that failed) into their cluster, in key order.
- `verify` checks recall@10 of the clustered read against an exact scan of the copy,
  raising the codes multiplier, then the probes, until it reaches
  `vi.RECALL_FLOOR_METHOD` or the clamp would cut the probes. Then the `generation`
  row names the generation and the build is `ready`; below the floor it is `failed`,
  counted for `LoomVectorBuildFailed`, and the namespace is read as one cluster. The
  generations below are deleted once no read can still route by them.
- A namespace below the threshold is `ready` at generation 0 (`one_cluster`) once its
  copy is complete: its reads scan the whole copy. An hourly look begins the build again
  once it has grown past the threshold.

Each batch that writes copy rows first stamps its start on the build row and reads the
state again, and stops at a reset newer than its build's: an erasure writes one, then
waits out every batch begun inside the fill limit before it deletes copy rows, so no
batch writes back a row it deleted.

Nothing runs while a process below the centroids' migration is live, or with every
index turned off for the deployment (the memory budget at 0).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import numpy as np

from server.core import instances, org_registry
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import budget, build, ivf, methods, thresholds
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import ivf_routers, vector_copy_fill
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_copy as copy_repo
from server.memory.domain.vector_index import INDEX_SPECS
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.ivf"
GENERATION_SLOT: Final = ivf_routers.GENERATION_SLOT
TABLE_SLOT: Final = methods.slot("table", "documents")
COPY_SLOT: Final = vector_copy_fill.COPY_SLOT
_CLASS: Final = "documents"
# The copy table as `system.parts` names it.
_PARTS_TABLE: Final = copy_repo.COPY_TABLE.split(".", 1)[1]
ONE_CLUSTER: Final = "one_cluster"
# Copy rows one rewrite batch reads. not a setting: it bounds a batch's memory.
REWRITE_BATCH_ROWS: Final = 4_096
# Training's own time, from its start. not a setting: with the pass's budget and a
# sample's read it bounds the worker's pass (`build.MAX_PASS_SECONDS`).
TRAIN_SECONDS: Final = 60.0
# The codes multiplier's cap, as its setting's bound.
MAX_CODES_MULTIPLIER: Final = 100
_TIMES: Final = (vi.STARTED_AT, vi.READY_AT, vi.QUEUED_AT, vi.FILL_STARTED_AT)
_PRUNE: Final = "prune"
_CURSOR: Final = "cursor"


@dataclass
class Pass:
    """What one pass read once, for every namespace's turn."""

    model: str
    dim: int
    # The `generation`, `copy/documents` and `table/documents` rows of the deployment,
    # by (org, namespace, slot).
    slots: dict[tuple[str, str, str], dict[str, Any]]
    # The band every `table/documents` row holds.
    bands: set[int]
    flights: budget.Flights
    # When the worker's pass began; the `hnsw` pass ran first inside the same budget.
    started: float = field(default_factory=time.monotonic)

    def spent(self) -> bool:
        """Whether the pass's budget is used up; raises when the pass was stopped."""
        pass_context.check_stop()
        return time.monotonic() - self.started > build.PASS_BUDGET_SECONDS

    def slot(self, org: str, namespace: str, slot: str) -> tuple[str, dict[str, Any]]:
        """The value and detail of one of the namespace's rows; ('', {}) with none."""
        row = self.slots.get((org, namespace, slot)) or {}
        return str(row.get("value") or ""), dict(row.get("detail") or {})


class _Turn:
    """One namespace's turn: the build row's `detail` it is changing."""

    def __init__(self, state: IndexState, env: Pass) -> None:
        self.state, self.env = state, env
        self.org, self.namespace = state.org, state.namespace
        self.detail: dict[str, Any] = {k: v for k, v in state.detail.items() if k not in _TIMES}

    @property
    def serving(self) -> int:
        """The generation the namespace's `generation` row names; 0 with none."""
        return methods.generation_of(self.env.slot(self.org, self.namespace, GENERATION_SLOT)[0])

    async def write(self, value: str, *stamp: str) -> str:
        """Write the build row; `value` back. A stopped pass writes none."""
        pass_context.check_stop()
        await index_state.write_build(
            DOCUMENT_INDEX,
            self.org,
            self.namespace,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=_TIMES,
            stamp=stamp,
            actor=DOCUMENT_INDEX.actor,
        )
        return value

    async def batch_begins(self) -> bool:
        """Stamp a batch's start on the build row, where an erasure waits it out, then
        read the state now: False when a newer reset, or another method, asks for no
        more of this build."""
        await self.write(vi.CLUSTERING, vi.FILL_STARTED_AT)
        with own_write_reads():
            now = await index_state.build_state(DOCUMENT_INDEX, self.org, self.namespace)
        return (
            now.method == vi.IVF and now.reset == self.detail.get("reset") and not now.reset_pending
        )

    async def generation(self) -> ivf.Centroids:
        """The centroids of the generation the build trained, as a read will route by
        them, with the probes and multiplier its check settled on so far."""
        g = int(self.detail["generation"])
        held = await vector_centroids.read_generation(
            self.org, self.namespace, _CLASS, "", model=self.env.model, generation=g
        )
        if held is None:
            raise LookupError(f"generation {g} of the build is gone")
        return ivf_routers.centroids_of(held, g, self.detail)

    def log(self, what: str, **facts: Any) -> None:
        log.info(
            "ivf build %s/%s %s %s",
            log_value(self.org),
            log_value(self.namespace),
            what,
            " ".join(f"{k}={log_value(v)}" for k, v in facts.items()),
        )


async def turn(state: IndexState, env: Pass) -> str:
    """One turn of a namespace whose method is `ivf`: what it left the build as, or
    `waiting` when it wrote nothing."""
    if state.reset_pending:
        return "waiting"
    t = _Turn(state, env)
    d = state.detail
    current = (d.get("method"), d.get("reset"), d.get("model")) == (vi.IVF, state.reset, env.model)
    if not current or state.build in ("", vi.QUEUED):
        return await _begin(t)
    if state.build in (vi.READY, vi.FAILED):
        return await _settled(t)
    return await _advance(t)


async def _begin(t: _Turn) -> str:
    """Begin the build: take a slot of the builds in flight, or wait `queued` behind
    the setting whose slots are taken; then the first phase in this turn."""
    env, state = t.env, t.state
    wait = env.flights.wait(t.org)
    if wait:
        if state.build == vi.QUEUED and state.detail.get(vi.LIMIT) == wait:
            return vi.QUEUED
        t.detail = {"method": vi.IVF, vi.LIMIT: wait}
        return await t.write(vi.QUEUED, *(() if state.build == vi.QUEUED else (vi.QUEUED_AT,)))
    env.flights.take(t.org)
    rows = await copy_repo.chunk_rows(t.org, t.namespace, model=env.model)
    train = bool(t.serving) or rows >= thresholds.scan_rows(_CLASS)
    t.detail = {
        "method": vi.IVF,
        "reset": state.reset,
        "model": env.model,
        "rows": rows,
        "phase": vi.PHASE_TRAIN if train else vi.PHASE_FILL,
    }
    t.log("begins", rows=rows, phase=t.detail["phase"])
    await t.write(vi.CLUSTERING, vi.STARTED_AT)
    return await _advance(t)


async def _advance(t: _Turn) -> str:
    """Run the build's phases in order until one waits for a later pass."""
    while True:
        match t.detail.get("phase"):
            case vi.PHASE_TRAIN:
                if t.env.spent():
                    return vi.CLUSTERING
                await _train(t)
            case vi.PHASE_FILL:
                done = await _fill(t)
                if done is not None:
                    return done
            case vi.PHASE_REWRITE:
                done = await _rewrite(t)
                if done is not None:
                    return done
            case vi.PHASE_VERIFY:
                return await _verify(t)
            case _:
                return await _begin(t)


async def _train(t: _Turn) -> None:
    """Write the build's generation of centroids and the namespace's band, and go on
    to `fill`. A sample with no row leaves the namespace one cluster."""
    env, d = t.env, t.detail
    org, namespace, model = t.org, t.namespace, env.model
    serving = t.serving
    held = (
        await vector_centroids.read_generation(
            org, namespace, _CLASS, "", model=model, generation=serving
        )
        if serving
        else None
    )
    latest = await vector_centroids.latest_generation(org, namespace, _CLASS, "")
    g = max(serving, latest) + 1
    began = time.monotonic()
    capped: str | None = None
    if held is not None:
        ids = held.ids
        sample, cids = await copy_repo.sample_clusters(
            org,
            namespace,
            model=model,
            ids=(int(ids[0]), int(ids[-1])),
            per=ivf.SAMPLE_PER_CLUSTER,
        )
        matrix = await asyncio.to_thread(ivf.recentre, sample, cids, ids)
        sizes = await copy_repo.cluster_sizes(org, namespace, model=model)
        rows = [sizes.get(int(c), 0) for c in ids]
        capped = d.get("clusters_capped_by") or None
    else:
        total = int(d.get("rows") or 0)
        k, capped = ivf.clusters_for(total, settings.vector_ivf_target_cluster_rows, env.dim)
        wanted = ivf.sample_rows_for(k)
        copy_ready = env.slot(org, namespace, COPY_SLOT)[0] == vi.READY
        sample, _ = await copy_repo.sample_vectors(
            org,
            namespace,
            model=model,
            rows=wanted,
            of=total,
            seed=g,
            from_copy=copy_ready,
        )
        if not len(sample):
            d["phase"] = vi.PHASE_FILL
            return
        k = min(k, len(sample))
        matrix, _steps = await asyncio.to_thread(
            ivf.train, sample, k, seed=g, deadline=time.monotonic() + TRAIN_SECONDS
        )
        first = ivf.next_cid(await copy_repo.cluster_sizes(org, namespace, model=model))
        ids = np.arange(first, first + k, dtype=np.uint32)
        taken = await asyncio.to_thread(ivf.assign, sample, matrix)
        counts = np.bincount(taken, minlength=k + 1)[1:]
        rows = [round(int(c) * total / len(sample)) for c in counts]
    await vector_centroids.write_generation(
        org,
        namespace,
        _CLASS,
        "",
        model=model,
        generation=g,
        ids=ids,
        matrix=matrix,
        rows=rows,
        seed=g,
    )
    band, held_by = await _band(t)
    clusters = len(ids) - len(ivf.empty_ids(ids, matrix))
    d.update(
        phase=vi.PHASE_FILL,
        generation=g,
        ids=[int(ids[0]), int(ids[-1])],
        clusters=clusters,
        clusters_capped_by=capped or "",
        sample_rows=len(sample),
        band=band,
        band_held_by=held_by,
    )
    t.log(
        "trained",
        generation=g,
        clusters=clusters,
        sample_rows=len(sample),
        seconds=round(time.monotonic() - began, 1),
    )
    await t.write(vi.CLUSTERING)


async def _band(t: _Turn) -> tuple[int, str]:
    """The namespace's band, allocated now when it holds none, and the setting that
    held it from one ('' with a band)."""
    env = t.env
    _value, held = env.slot(t.org, t.namespace, TABLE_SLOT)
    if int(held.get("band") or 0):
        return int(held["band"]), ""
    band, limit = await budget.allocate_band(_PARTS_TABLE, held=env.bands)
    detail = {"band": band, "band_held_by": limit or ""}
    await index_state.write_slot(
        DOCUMENT_INDEX,
        t.org,
        t.namespace,
        TABLE_SLOT,
        copy_repo.COPY_TABLE,
        detail=json.dumps(detail, sort_keys=True),
        actor=DOCUMENT_INDEX.actor,
    )
    env.slots[(t.org, t.namespace, TABLE_SLOT)] = {"value": copy_repo.COPY_TABLE, "detail": detail}
    if band:
        env.bands.add(band)
    return band, limit or ""


async def _fill(t: _Turn) -> str | None:
    """Advance the copy fill; None once it is complete and the build went on. A
    namespace left as one cluster is then `ready`."""
    env, d = t.env, t.detail
    cents = await t.generation() if d.get("generation") else None
    value = await vector_copy_fill.walk(
        t.org,
        t.namespace,
        model=env.model,
        cents=cents,
        spent=env.spent,
        before=t.batch_begins,
        actor=DOCUMENT_INDEX.actor,
    )
    if value != vi.READY:
        return vi.CLUSTERING
    env.slots[(t.org, t.namespace, COPY_SLOT)] = {"value": vi.READY, "detail": {"model": env.model}}
    if cents is None:
        d.pop("phase", None)
        d["reason"] = ONE_CLUSTER
        t.log("ready as one cluster")
        return await t.write(vi.READY, vi.READY_AT)
    d.update(phase=vi.PHASE_REWRITE, **{_CURSOR: [0, "", 0, 0]})
    await t.write(vi.CLUSTERING)
    return None


async def _rewrite(t: _Turn) -> str | None:
    """Move the copy rows of no cluster of the generation into their cluster, a batch
    at a time along the cursor; None once none is left and the build went on."""
    env, d = t.env, t.detail
    cents = await t.generation()
    lo, hi = (int(i) for i in d["ids"])
    c, u, i, v = d.get(_CURSOR) or (0, "", 0, 0)
    after = (int(c), str(u), int(i), int(v))
    while not env.spent():
        if not await t.batch_begins():
            return "waiting"
        began = time.monotonic()
        rows = await copy_repo.rewrite_rows(
            t.org, t.namespace, model=env.model, ids=(lo, hi), after=after, rows=REWRITE_BATCH_ROWS
        )
        if not rows:
            d.pop(_CURSOR, None)
            d["phase"] = vi.PHASE_VERIFY
            await t.write(vi.VERIFYING)
            return None
        cids = await asyncio.to_thread(ivf.assign_rows, [r["embedding"] for r in rows], cents)
        if time.monotonic() - began > vector_copy_fill.INSERT_BY_SECONDS:
            return vi.CLUSTERING  # too late to commit inside the fill limit: read again
        await copy_repo.insert_copy_rows(
            [vector_copy.rewritten(r, cid, cents.band) for r, cid in zip(rows, cids, strict=True)]
        )
        await copy_repo.delete_rewritten(
            t.org,
            t.namespace,
            model=env.model,
            keys=[
                (
                    int(r["set_id"]),
                    int(r["cid"]),
                    str(r["source_uri"]),
                    int(r["chunk_idx"]),
                    int(r["doc_version"]),
                )
                for r in rows
            ],
        )
        last = rows[-1]
        after = (
            int(last["cid"]),
            str(last["source_uri"]),
            int(last["chunk_idx"]),
            int(last["doc_version"]),
        )
        d[_CURSOR] = list(after)
        d["rewritten"] = int(d.get("rewritten") or 0) + len(rows)
    await t.write(vi.CLUSTERING)
    return vi.CLUSTERING


async def _verify(t: _Turn) -> str:
    """Check the generation's recall, raising the multiplier and then the probes below
    the floor, and serve it, or fail the build."""
    env, d = t.env, t.detail
    cents = await t.generation()
    sizes = await copy_repo.cluster_sizes(t.org, t.namespace, model=env.model)
    probes = max(settings.vector_ivf_probes, int(d.get("probes") or 0))
    multiplier = max(settings.vector_ivf_codes_multiplier, int(d.get("codes_multiplier") or 0))
    sample = await copy_repo.recall_sample(
        t.org, t.namespace, model=env.model, vectors=vi.RECALL_SAMPLE_VECTORS
    )
    exact = [
        await copy_repo.exact_copy_neighbours(
            t.org, t.namespace, model=env.model, of=key, vector=vec, count=vi.RECALL_NEIGHBOURS
        )
        for key, vec in sample
    ]
    while True:
        if env.spent():
            d.update(probes=probes, codes_multiplier=multiplier)
            return await t.write(vi.VERIFYING)
        recall, strict = await _recall(t, cents, sizes, sample, exact, probes, multiplier)
        d.update(probes=probes, codes_multiplier=multiplier, recall=recall, recall_strict=strict)
        if recall >= vi.RECALL_FLOOR_METHOD:
            return await _serve(t, sizes)
        if multiplier < MAX_CODES_MULTIPLIER:
            multiplier = min(MAX_CODES_MULTIPLIER, multiplier * 2)
        elif _widens(cents, sizes, probes):
            probes = min(len(cents.ids), probes * 2)
        else:
            return await _fail(t)


def _widens(cents: ivf.Centroids, sizes: dict[int, int], probes: int) -> bool:
    """Whether twice the probes are more clusters that the clamp would not cut: the
    fresh tier and the largest clusters of that many stay within the scan threshold."""
    wider = min(len(cents.ids), probes * 2)
    if wider == probes:
        return False
    largest = sorted((sizes.get(int(c), 0) for c in cents.ids), reverse=True)[:wider]
    return sizes.get(0, 0) + sum(largest) <= thresholds.scan_rows(_CLASS)


async def _recall(
    t: _Turn,
    cents: ivf.Centroids,
    sizes: dict[int, int],
    sample: Sequence[tuple[copy_repo.Key, list[float]]],
    exact: Sequence[dict[copy_repo.Key, float]],
    probes: int,
    multiplier: int,
) -> tuple[float, float]:
    """Recall@10 of the clustered read on the sampled stored vectors, each one's own
    row left out: with ties (`vi.neighbours_found`), and strictly by key."""
    hits = strict = wanted = 0
    for (own, vec), reference in zip(sample, exact, strict=True):
        found = await read_candidates(
            t.org,
            t.namespace,
            cents,
            sizes,
            model=t.env.model,
            vector=vec,
            count=vi.RECALL_NEIGHBOURS + 1,
            probes=probes,
            multiplier=multiplier,
        )
        top = {
            (str(r["source_uri"]), int(r["chunk_idx"]), int(r["doc_version"])): float(r["distance"])
            for r in found
        }
        top.pop(own, None)
        top = dict(list(top.items())[: vi.RECALL_NEIGHBOURS])
        got, of = vi.neighbours_found(top, reference)
        hits, wanted = hits + got, wanted + of
        strict += len(top.keys() & reference.keys())
    return vi.recall(hits, wanted), vi.recall(strict, wanted)


async def read_candidates(
    org: str,
    namespace: str,
    cents: ivf.Centroids,
    sizes: dict[int, int],
    *,
    model: str,
    vector: Sequence[float],
    count: int,
    probes: int,
    multiplier: int,
) -> list[dict[str, Any]]:
    """The clustered read the check measures: the query's nearest `probes` clusters,
    clamped, with the fresh tier and the emptied ids."""
    routed = ivf.route(np.asarray(vector, dtype=np.float32), cents.matrix, probes, cents.ids)
    kept, _clamped = ivf.clamp(routed, sizes, thresholds.scan_rows(_CLASS))
    return await copy_repo.candidates_ivf(
        org,
        namespace,
        model=model,
        vector=vector,
        cids=[0, *cents.empty, *kept],
        count=count,
        multiplier=multiplier,
    )


async def _serve(t: _Turn, sizes: dict[int, int]) -> str:
    """Name the generation in the namespace's `generation` row and write the build
    `ready`; the generations below it are deleted once no read routes by them."""
    d = t.detail
    g = int(d["generation"])
    record = {
        key: d.get(key)
        for key in (
            "clusters",
            "clusters_capped_by",
            "sample_rows",
            "band",
            "band_held_by",
            "probes",
            "codes_multiplier",
            "recall",
            "recall_strict",
        )
    }
    record["fresh_rows"] = sizes.get(0, 0)
    await index_state.write_slot(
        DOCUMENT_INDEX,
        t.org,
        t.namespace,
        GENERATION_SLOT,
        str(g),
        detail=json.dumps(record, sort_keys=True),
        stamp=("trained_at",),
        actor=DOCUMENT_INDEX.actor,
    )
    for key in ("phase", "rewritten", "reason"):
        d.pop(key, None)
    d[_PRUNE] = g
    t.log("serves", generation=g, recall=d.get("recall"), probes=d.get("probes"))
    return await t.write(vi.READY, vi.READY_AT)


async def _fail(t: _Turn) -> str:
    """Write the build failed for its recall: the namespace is read as one cluster,
    and every generation it holds is deleted once no read routes by one."""
    d = t.detail
    if t.serving:
        await index_state.write_slot(
            DOCUMENT_INDEX,
            t.org,
            t.namespace,
            GENERATION_SLOT,
            "",
            detail="{}",
            actor=DOCUMENT_INDEX.actor,
        )
    d.pop("phase", None)
    d.update(reason=vi.RECALL_CHECK_FAILED, **{_PRUNE: int(d["generation"]) + 1})
    t.log("failed its recall check", recall=d.get("recall"), probes=d.get("probes"))
    written = await t.write(vi.FAILED)
    build.record_failed(DOCUMENT_INDEX, vi.RECALL_CHECK_FAILED)
    return written


async def _settled(t: _Turn) -> str:
    """A ready or failed build: delete the generations below the one it served once
    no read can route by them, and hourly look again at a namespace read as one
    cluster, which begins to train once it has grown past the threshold."""
    state, d = t.state, t.detail
    if _PRUNE in d and state.build_age_ms >= build.unread_after_ms():
        await vector_centroids.delete_generations_below(
            t.org, t.namespace, _CLASS, "", generation=int(d.pop(_PRUNE))
        )
        return await t.write(state.build)
    if state.build == vi.FAILED:
        return vi.FAILED
    if t.env.slot(t.org, t.namespace, COPY_SLOT)[0] != vi.READY:
        return await _begin(t)
    if t.serving or d.get("reason") != ONE_CLUSTER:
        return vi.READY
    if state.build_age_ms < vi.AUDIT_SECONDS * 1000:
        return vi.READY
    rows = sum((await copy_repo.cluster_sizes(t.org, t.namespace, model=t.env.model)).values())
    if rows >= thresholds.scan_rows(_CLASS):
        return await _begin(t)
    return await t.write(vi.READY)


def _turn_order(state: IndexState) -> tuple[int, int]:
    """Builds under way first, then the settled ones, then the queued oldest first."""
    if state.build in (vi.CLUSTERING, vi.VERIFYING):
        return (0, 0)
    if state.build in (vi.READY, vi.FAILED):
        return (1, 0)
    if state.build == vi.QUEUED:
        return (2, -state.ages_ms.get(vi.QUEUED_AT, 0))
    return (3, 0)


async def read_pass(
    states: Sequence[IndexState], refused: list[str] | None, *, started: float
) -> Pass:
    """The pass's own reads: the serving model, the namespaces' `generation`, copy and
    table rows, the bands they hold and the builds in flight of every index. `started`
    is when the worker's pass began: its budget is shared with the `hnsw` pass."""
    every = list(states)
    for spec in INDEX_SPECS:
        if spec != DOCUMENT_INDEX:
            with own_write_reads():
                every += await index_state.build_states(spec)
    with own_write_reads():
        rows = await index_state.read_slots(
            DOCUMENT_INDEX, [GENERATION_SLOT, COPY_SLOT, TABLE_SLOT]
        )
    slots = {(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows}
    bands = {int(r["detail"].get("band") or 0) for r in rows if r["slot"] == TABLE_SLOT} - {0}
    embedder = get_embedder()
    return Pass(
        model=embedder.model_name,
        dim=int(embedder.dim),
        slots=slots,
        bands=bands,
        flights=budget.flights(s for s in every if org_registry.takes_work(s.org, refused)),
        started=started,
    )


async def run_once(states: Sequence[IndexState], started: float) -> dict[str, int]:
    """One pass over every namespace whose method is `ivf`, over the state the `hnsw`
    pass read (`build.Plane.after_pass`) and inside the budget of the worker's pass
    that began at `started` (`time.monotonic()`): none with every index turned off for
    the deployment, and none while a process below the centroids' migration is live.
    Its outcomes are named `ivf.<outcome>`; with no such namespace it reads nothing."""
    asked = [s for s in states if s.method == vi.IVF]
    if not asked or budget.switched_off():
        return {}
    set_query_tag(QUERY_TAG)
    refused = await org_registry.work_refused()
    scopes = [s for s in asked if org_registry.takes_work(s.org, refused)]
    if not scopes:
        return {}
    _age_ms, below_live = await instances.read_below(get_client(), ivf.CENTROIDS_MIGRATION)
    if below_live:
        return {"ivf.waiting": len(scopes)}
    env = await read_pass(states, refused, started=started)
    outcome: Counter[str] = Counter()
    for state in sorted(scopes, key=_turn_order):
        try:
            outcome[f"ivf.{await turn(state, env)}"] += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their turn
            pass_context.note_failure(e, "ivf build")
            log.warning(
                "ivf build: %s/%s stays as it is: %s",
                log_value(state.org),
                log_value(state.namespace),
                error_summary(e),
            )
            outcome["ivf.errors"] += 1
    return dict(outcome)
