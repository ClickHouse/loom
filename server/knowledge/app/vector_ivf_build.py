"""The `ivf` build of each document namespace whose `method` row says `ivf`: its coded
copy clustered once it is large, and checked before any read routes by its clusters.

One turn per namespace and pass, after the `hnsw` turns over the same state read
(`build.Plane.after_pass`). The namespace's `build` row (`detail.method = "ivf"`) holds
the build:

- A build begins when the row is of no build of the newest reset and the serving model.
  It takes a slot of the builds in flight, or waits `queued` (`budget.Flights`), and
  writes `clustering`, in phase `train` when the namespace's stored chunk rows
  (`copy_repo.CHUNK_ROWS`) reach the scan threshold (`thresholds.scan_rows`) or it is
  clustered already, else `fill`.
- `train` writes a new generation of centroids whole (`vector_centroids`): mini-batch
  k-means on a sample, numbered above every cluster id the copy holds; a namespace
  clustered already keeps the ids its `generation` row records and moves each centroid
  to the mean of the rows left in it (`ivf.recentre`), so a writer that assigns by the
  serving generation keeps finding its rows. A namespace with no band asks for one
  within the part budget (`budget.allocate_band`) and records the answer in its
  `table/documents` row.
- `fill` goes on once the copy is complete (`vector_copy`): a chunk write takes its copy
  row first (`chunk_writes`), so it always is. A namespace left as one cluster is then
  `ready`.
- `rewrite` moves the copy rows of no cluster of the generation (the fresh tier, and the
  ids of a generation that failed) into their cluster, in key order, a batch at a time.
  The moved rows of consecutive batches are deleted together, by deletes ClickHouse
  applies after it answers, each as full as one statement holds; no batch begins while
  `copy_repo.REWRITE_DELETES_AHEAD` of them are unapplied. A row a stopped turn moved
  before its delete was sent or applied is read again, and not inserted again. Then each
  centroid moves to the mean of a sample of the copy rows its id holds, as a new
  generation with the same ids (`of_members`): a training's last mean step took each
  sample row by the centroids before it, and a copy row takes its nearest final one, so
  a training's centroid may hold a vector its id does not. A generation serves only once
  each of its centroids is a mean of rows its id holds, which an erasure's re-centre
  relies on.
- `verify` begins once every one is applied, then checks recall@10 of the clustered
  read (the one a search reads, `ivf.probe_ids`) against an exact scan of the copy,
  raising the codes multiplier, then the probes, until it reaches
  `vi.RECALL_FLOOR_METHOD` or the clamp would cut the probes. Then the `generation`
  row names the generation and the build is `ready`; below the floor it is `failed`,
  counted for `LoomVectorBuildFailed`, and the namespace keeps the generation it
  serves, or is read as one cluster when it serves none, until the build begins again
  a day later, numbered above it on a new sample. The generations below, but the
  serving one, are deleted once no read can still route by them. These deletes and the
  rewrite's run on the journal path `vector_index.ivf_build`, which records none.
- The rewrite reads the unapplied deletes before each batch, and the check once a turn,
  and neither sleeps on them: a build that waits for them holds its row, the count in
  its detail, and fails (`deletes_unapplied`, also counted for `LoomVectorBuildFailed`)
  once it has waited `DELETES_WAIT_SECONDS`.
- A namespace below the threshold is `ready` at generation 0 (`one_cluster`): its reads
  scan the whole copy. An hourly look begins the build again
  once it has grown past the threshold. So is a clustered namespace a retrain finds no
  row left in the clusters of.

Each batch that writes copy rows, a training before its sample and again before its
writes, and the serve and the failure of a build first stamp their start on the build
row and read the state again, and stop at a reset newer than their build's: an erasure
that resets the namespace writes one, then waits out every start inside the fill limit
before it deletes copy rows or state rows, so none writes back a row it deleted. The
training, the rewrite and the serve run under the namespace's clusters lease, which an
erasure's re-centre holds while it deletes copy rows (`vector_ivf_maintenance`), so no
batch writes back a row it deleted. The re-centre deletes the generation of a build
under way, which may have sampled an erased vector, and the build trains again
(`GenerationGone`).

A namespace whose graph is asked for (`IndexState.asks_graph`: its `method` row says
`hnsw`, or it follows the class default and the build's discovery or a set of the
default asked for its graph) has its copy clustered by the same build: past the scan
threshold, as its copy's `copy/documents` row counts it, its graph waits for a verified
generation (`methods.clustered_enough`), which a search its graph cannot serve then
reads in place of the whole copy. A graph that serves when the first such build is
queued keeps serving meanwhile, through every later reset: that build's row says so
(`vi.GRAPH_KEPT`, `_clusters_state`) and every begin keeps it (`_carried`). The build
begins once that same count reaches the threshold (`ivf.wants_clusters`,
`_clustered_graphs`) and trains on whatever rows the copy holds then
(`_Turn.trains_from`), so no namespace the gate holds waits for a build that never
begins or that ends with no generation. Its `build` row is the graph build's, so this
build keeps its progress in the namespace's `clusters` row (`methods.CLUSTERS_SLOT`),
with the states, detail and stamps it would write on a `build` row, and stops once the
namespace's graph is no longer asked for. It takes a slot of the builds in flight like
an `ivf` build, which every build pass counts from the `clusters` rows
(`build.pass_flights`), and an erasure waits out its fill starts on that row as on a
`build` row (`vi.FILL_SLOTS`).

Nothing runs while a process below the centroids' migration is live, or with every
index turned off for the deployment (the memory budget at 0).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple, Protocol

import numpy as np

from server.core import governance_journal, instances, org_registry
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.core.ch_names import split_table
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import budget, build, ivf, methods, thresholds, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import vector_ivf_maintenance
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.ivf"
_CLASS: Final = "documents"
# The copy table's name without its database: the table its bands' parts are counted in,
# and the one the build's failures are counted under (`build.failed_builds`), so the
# alert names the clustered copy, not the graph's table.
COPY_TABLE_NAME: Final = split_table(copy_repo.COPY_TABLE)[1]
# What a build fails for, each counted from 0 at every pass.
_FAIL_REASONS: Final = (vi.RECALL_CHECK_FAILED, vi.DELETES_UNAPPLIED)
ONE_CLUSTER: Final = "one_cluster"
# How long a build waits for ClickHouse to apply those deletes before it fails: one left
# unapplied that long is stuck, as `system.mutations` says why.
# not a setting: a lightweight delete is applied in seconds.
DELETES_WAIT_SECONDS: Final = 3600
# What is left of the pass's budget for a training to begin: its sample's read, its
# seeds and its steps, which stop at the pass's deadline.
# not a setting: a training begun with less would serve centroids of few steps.
TRAIN_SECONDS: Final = 60.0
# How long a failed build stays failed before it begins again, from its last write.
# not a setting: a new sample and new settings may pass the check, and each attempt
# moves every copy row.
FAILED_RETRY_SECONDS: Final = 24 * 3600
# The codes multiplier's cap.
# not a setting: the bound of its setting.
MAX_CODES_MULTIPLIER: Final = 100
# A recall check's verdicts beside `vi.FAILED` (`Recall`).
PASSED: Final = "passed"
SPENT: Final = "spent"
_TIMES: Final = (vi.STARTED_AT, vi.READY_AT, vi.QUEUED_AT, vi.FILL_STARTED_AT)
# The most rows a rewrite batch reads into the process (`batch_rows`).
# not a setting: it bounds a batch's memory.
BATCH_ROWS_MAX: Final = 4_096
# The vector values a rewrite batch holds at most: each is a Python float until the
# batch's insert, so a batch of 3,072-value vectors holds a third of the rows
# (`batch_rows`).
# not a setting: with BATCH_ROWS_MAX it bounds a batch's memory, about 128 MiB.
BATCH_VALUES: Final = 4_096 * 1_024
# How long after a rewrite batch begins its insert may still start: the batch's
# statements then end inside the fill limit an erasure waits out
# (`vi.FILL_TIME_LIMIT_SECONDS`).
# not a setting: derived from that limit
INSERT_BY_SECONDS: Final = copy_repo.FILL_SECONDS / 2
# The build row's keys, a derived shadow's build's too (`shadow_clusters`): the
# generations below which a settled build deletes, and the rewrite's place in the copy.
PRUNE: Final = "prune"
CURSOR: Final = "cursor"
# What a recall check that a pass's budget cut kept: its sampled keys, and the exact
# neighbours of those it scanned so far.
RECALL_REFERENCE: Final = "recall_reference"
# The highest generation number the namespace's builds used, carried from each build to
# the next: a generation is numbered, and its samples drawn, above it, so a build begun
# again after a failure, whose generations were all deleted, trains on a new sample.
NUMBERED: Final = "numbered"
# The deletes of the rewrite ClickHouse had not applied when the build began to wait for
# them: written once, so the row's age is the wait's.
WAITING: Final = "unapplied_deletes"


# The rows of `_PASS_SLOTS` of the deployment, by (org, namespace, slot).
_Slots = dict[tuple[str, str, str], dict[str, Any]]


@dataclass
class Pass:
    """What one pass read once, for every namespace's turn."""

    model: str
    dim: int
    # The `generation`, `table/documents` and `clusters` rows of the deployment
    # (`_PASS_SLOTS`).
    slots: _Slots
    # The band every `table/documents` row holds.
    bands: set[int]
    flights: budget.Flights
    # When the worker's pass began; the `hnsw` pass ran first inside the same budget.
    started: float = field(default_factory=time.monotonic)

    @property
    def deadline(self) -> float:
        """When the pass's budget is used up (`time.monotonic()`), but for the end the
        upkeep of the clustered copies takes after it
        (`vector_ivf_maintenance.upkeep_deadline`)."""
        return vector_ivf_maintenance.upkeep_deadline(self.started)

    def spent(self) -> bool:
        """Whether the pass's budget is used up; raises when the pass was stopped."""
        pass_context.check_stop()
        return time.monotonic() >= self.deadline

    def slot(self, org: str, namespace: str, slot: str) -> tuple[str, dict[str, Any]]:
        """The value and detail of one of the namespace's rows; ('', {}) with none."""
        return _slot_of(self.slots, org, namespace, slot)


def _slot_of(slots: _Slots, org: str, namespace: str, slot: str) -> tuple[str, dict[str, Any]]:
    row = slots.get((org, namespace, slot)) or {}
    return str(row.get("value") or ""), dict(row.get("detail") or {})


def _clusters_state(slots: _Slots, state: IndexState) -> IndexState:
    """The state of the clusters build of a namespace whose graph is asked for, as a turn
    reads it: its `clusters` row in place of the `build` row, which is the graph
    build's. Its stamps stay in its detail, which orders a queued build (`_turn_order`).
    With no `clusters` row yet, the first build of a graph that serves now keeps it
    serving until the clusters verify (`vi.GRAPH_KEPT`, `methods.clustered_enough`)."""
    row = slots.get((state.org, state.namespace, methods.CLUSTERS_SLOT)) or {}
    detail = dict(row.get("detail") or {})
    if not row and _graph_serves(state):
        detail[vi.GRAPH_KEPT] = True
    return state._replace(
        build=str(row.get("value") or ""),
        build_age_ms=int(row.get("age_ms") or 0),
        detail=detail,
        ages_ms={},
    )


def _graph_serves(state: IndexState) -> bool:
    """Whether the namespace's graph serves as its `build` row says: ready, or kept
    serving beside a build, of the newest reset with no erasure's drop to come."""
    return (
        not state.reset_pending
        and state.detail.get("reset") == state.reset
        and (state.build == vi.READY or state.serving_graph() is not None)
    )


def numbered(detail: Mapping[str, Any]) -> dict[str, int]:
    """The number above every generation a build used, as its row's `detail` carries it
    to the next build (`NUMBERED`); none before the first. A derived shadow's build
    carries it so too (`shadow_clusters`)."""
    n = max(int(detail.get(k) or 0) for k in ("generation", NUMBERED))
    return {NUMBERED: n} if n else {}


def _carried(detail: Mapping[str, Any]) -> dict[str, Any]:
    """What a build begun again keeps of its row's `detail`: the number above every
    generation it used (`numbered`), and, of a graph namespace's clusters, the graph they
    keep serving (`vi.GRAPH_KEPT`), through every reset."""
    carried: dict[str, Any] = dict(numbered(detail))
    if vi.GRAPH_KEPT in detail:
        carried[vi.GRAPH_KEPT] = True
    return carried


class GenerationGone(LookupError):
    """The build's generation was deleted: an erasure's re-centre deletes every
    generation but the serving one, since a training before it may have sampled the
    vectors it erases, and an erasure of a derived shadow's rows drops every one of its
    clusters (`shadow_clusters`)."""


class _Turn:
    """One namespace's turn: the build row's `detail` it is changing, or the `clusters`
    row's of a namespace whose graph is asked for (`slot`)."""

    def __init__(self, state: IndexState, env: Pass, slot: str = "") -> None:
        self.state, self.env, self.slot = state, env, slot
        self.org, self.namespace = state.org, state.namespace
        self.detail: dict[str, Any] = {k: v for k, v in state.detail.items() if k not in _TIMES}

    @property
    def serving(self) -> int:
        """The generation the namespace's `generation` row names; 0 with none."""
        return methods.generation_of(
            self.env.slot(self.org, self.namespace, methods.GENERATION_SLOT)[0]
        )

    @property
    def filed(self) -> tuple[int, int] | None:
        """The first and last cluster id the copy's rows are filed under: those of the
        generation the `generation` row served last, which the row keeps when a user
        erasure names no generation in it any more; None for a copy never clustered,
        or read as one cluster again."""
        served = self.env.slot(self.org, self.namespace, methods.GENERATION_SLOT)[1]
        ids = served.get(methods.FILED_IDS)
        return (int(ids[0]), int(ids[1])) if ids else None

    async def write(self, value: str, *stamp: str) -> str:
        """Write the build row, or the `clusters` row; `value` back. A stopped pass
        writes none."""
        pass_context.check_stop()
        detail = json.dumps(self.detail, sort_keys=True)
        if self.slot:
            await index_state.write_slot(
                DOCUMENT_INDEX,
                self.org,
                self.namespace,
                self.slot,
                value,
                detail=detail,
                keep=_TIMES,
                stamp=stamp,
                actor=DOCUMENT_INDEX.actor,
            )
            return value
        await index_state.write_build(
            DOCUMENT_INDEX,
            self.org,
            self.namespace,
            value,
            detail=detail,
            keep=_TIMES,
            stamp=stamp,
            actor=DOCUMENT_INDEX.actor,
        )
        return value

    def holds_slot(self) -> bool:
        """Whether the build holds a slot of the builds in flight: an `ivf` build's as
        `budget.in_flight` says, a graph namespace's clusters as
        `budget.clusters_in_flight` says."""
        if self.slot:
            return budget.clusters_in_flight(self.state.build)
        return budget.in_flight(self.state)

    def trains_from(self) -> int:
        """The live copy rows from which the build trains, below which it reads the copy
        as one cluster: the class's scan threshold for an `ivf` build; one row for a graph
        namespace's clusters, which the copy's count began and the graph waits for
        (`methods.clustered_enough`), so the deletes since that count cannot leave the
        build ready with no generation while the count still holds the graph."""
        return 1 if self.slot else thresholds.scan_rows(_CLASS)

    async def stamp_start(self, value: str = vi.CLUSTERING) -> bool:
        """Stamp a start on the build row, left as `value`, where an erasure waits it
        out, then read the state now: False when a newer reset, or another method, asks
        for no more of this build: of a graph namespace's clusters, once its graph is no
        longer asked for (`IndexState.asks_graph`). Every batch, write of another of the
        namespace's rows and write that settles the build begins so: an erasure deletes
        the state rows once every start inside the fill limit is waited out."""
        await self.write(value, vi.FILL_STARTED_AT)
        now = await index_state.fresh_build_state(DOCUMENT_INDEX, self.org, self.namespace)
        asked = now.asks_graph() if self.slot else now.method == vi.IVF
        return asked and now.reset == self.detail.get("reset") and not now.reset_pending

    async def generation(self, *, fresh_rows: int = 0) -> ivf.Centroids:
        """The centroids of the generation the build trained, as a read will route by
        them once it serves: with the probes and multiplier its check settled on so far,
        and `fresh_rows` in the fresh tier, as `_serve` records them. Read with
        sequential consistency: `train` may have written it in this same turn."""
        g = int(self.detail["generation"])
        with own_write_reads():
            held = await vector_centroids.read_generation(
                self.org, self.namespace, _CLASS, "", model=self.env.model, generation=g
            )
        if held is None:
            raise GenerationGone(f"generation {g} of the build is gone")
        return vector_centroids.centroids_of(
            held, g, {**self.detail, vector_ivf_maintenance.FRESH_ROWS: fresh_rows}
        )

    async def still_stored(self) -> None:
        """GenerationGone when an erasure deleted the build's generation since the turn
        read it; under the clusters lease none can until it is released."""
        g = int(self.detail["generation"])
        if not await vector_centroids.has_generation(self.org, self.namespace, _CLASS, "", g):
            raise GenerationGone(f"generation {g} of the build is gone")

    def log(self, what: str, **facts: Any) -> None:
        log.info(
            "ivf build %s/%s %s %s",
            log_value(self.org),
            log_value(self.namespace),
            what,
            " ".join(f"{k}={log_value(v)}" for k, v in facts.items()),
        )


async def turn(state: IndexState, env: Pass, slot: str = "") -> str:
    """One turn of a namespace whose method is `ivf`, or of the clusters of one whose
    graph is asked for (`slot`, with `state` as `_clusters_state` reads it): what it
    left the build as, or `waiting` when it wrote nothing."""
    if state.reset_pending:
        return "waiting"
    t = _Turn(state, env, slot)
    d = state.detail
    current = (d.get("method"), d.get("reset"), d.get("model")) == (vi.IVF, state.reset, env.model)
    if not current or state.build in ("", vi.QUEUED):
        return await _begin(t)
    if state.build in (vi.READY, vi.FAILED):
        return await _settled(t)
    return await _advance(t)


async def _begin(t: _Turn) -> str:
    """Begin the build: take a slot of the builds in flight, or wait `queued` behind
    the setting whose slots are taken; then the first phase in this turn. A build
    under way, begun again for a newer reset, keeps the slot it holds."""
    env, state = t.env, t.state
    carried = _carried(state.detail)
    if not t.holds_slot():
        wait = env.flights.wait(t.org)
        if wait:
            if state.build == vi.QUEUED and state.detail.get(vi.LIMIT) == wait:
                return vi.QUEUED
            t.detail = {"method": vi.IVF, vi.LIMIT: wait, **carried}
            stamp = () if state.build == vi.QUEUED else (vi.QUEUED_AT,)
            return await t.write(vi.QUEUED, *stamp)
        env.flights.take(t.org)
    rows = await copy_repo.chunk_rows(t.org, t.namespace, model=env.model)
    train = t.filed is not None or rows >= t.trains_from()
    t.detail = {
        "method": vi.IVF,
        "reset": state.reset,
        "model": env.model,
        "rows": rows,
        "phase": vi.PHASE_TRAIN if train else vi.PHASE_FILL,
        **carried,
    }
    t.log("begins", rows=rows, phase=t.detail["phase"])
    await t.write(vi.CLUSTERING, vi.STARTED_AT)
    return await _advance(t)


async def _advance(t: _Turn) -> str:
    """Run the build's phases in order until one waits for a later pass. A build whose
    generation was deleted trains again."""
    try:
        return await _phases(t)
    except GenerationGone:
        await _again(t)
        return await _phases(t)


async def _again(t: _Turn) -> None:
    """Begin the build's phases again in this turn, in the slot it holds, numbered above
    every generation it used."""
    carried = _carried(t.detail)
    rows = await copy_repo.chunk_rows(t.org, t.namespace, model=t.env.model)
    t.detail = {
        "method": vi.IVF,
        "reset": t.state.reset,
        "model": t.env.model,
        "rows": rows,
        "phase": vi.PHASE_TRAIN,
        **carried,
    }
    t.log("begins again: its generation was deleted", rows=rows)
    await t.write(vi.CLUSTERING, vi.STARTED_AT)


async def _phases(t: _Turn) -> str:
    while True:
        match t.detail.get("phase"):
            case vi.PHASE_TRAIN:
                if t.env.deadline - time.monotonic() < TRAIN_SECONDS:
                    return vi.CLUSTERING
                done = await _train(t)
                if done is not None:
                    return done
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


@dataclass(frozen=True)
class Trained:
    """A generation of centroids trained on a sample, not yet written."""

    ids: np.ndarray
    matrix: np.ndarray
    # The rows of each cluster, estimated from the sample.
    rows: list[int]
    # The setting that capped the clusters, '' with none.
    capped: str
    sample_rows: int


def batch_rows(dim: int) -> int:
    """The rows of a rewrite batch of `dim`-value vectors: BATCH_ROWS_MAX, fewer where
    they would hold more than BATCH_VALUES values."""
    return max(1, min(BATCH_ROWS_MAX, BATCH_VALUES // max(dim, 1)))


async def next_generation(org: str, namespace: str, above: int = 0, *, scope: str = "") -> int:
    """The number a new generation of the namespace's `scope` takes: above `above` and
    every one stored."""
    latest = await vector_centroids.latest_generation(org, namespace, _CLASS, scope)
    return max(above, latest) + 1


async def train_sample(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    total: int,
    generation: int,
    deadline: float,
) -> Trained | None:
    """Centroids for the namespace's `total` rows, trained by mini-batch k-means on a
    sample of its copy's vectors drawn under `generation`, numbered above every cluster
    id the copy holds; None for a sample with no row. The training stops at `deadline`,
    or when the worker's pass stops."""
    k, capped = ivf.clusters_for(total, settings.vector_ivf_target_cluster_rows, dim)
    sample, _ = await copy_repo.sample_vectors(
        org,
        namespace,
        model=model,
        dim=dim,
        rows=ivf.sample_rows_for(k),
        of=total,
        seed=generation,
    )
    if not len(sample):
        return None
    k = min(k, len(sample))
    trained = await asyncio.to_thread(
        ivf.train, sample, k, seed=generation, deadline=deadline, stop=pass_context.check_stop
    )
    first = ivf.next_cid(await copy_repo.cluster_sizes(org, namespace, model=model))
    taken = max(1, int(trained.counts.sum()))
    return Trained(
        np.arange(first, first + k, dtype=np.uint32),
        trained.centroids,
        [round(int(c) * total / taken) for c in trained.counts],
        capped or "",
        len(sample),
    )


async def of_members(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    ids: np.ndarray,
    capped: str,
    seed: int,
) -> Trained:
    """Centroids for the clusters `ids` (ascending) at the unit mean of up to
    `ivf.SAMPLE_PER_CLUSTER` live copy rows each holds, picked under `seed`
    (`ivf.recentre`), with each one's rows: each centroid a mean of rows its id holds, so
    re-centring every cluster that holds an erased row leaves none computed from it. An
    id that holds no row is emptied; `sample_rows` is 0 when none holds one."""
    sample, cids = await copy_repo.sample_clusters(
        org,
        namespace,
        model=model,
        dim=dim,
        ids=(int(ids[0]), int(ids[-1])),
        per=ivf.SAMPLE_PER_CLUSTER,
        seed=seed,
    )
    if not len(sample):
        return Trained(ids, np.zeros((len(ids), dim), dtype=np.float32), [0] * len(ids), capped, 0)
    matrix = await asyncio.to_thread(ivf.recentre, sample, cids, ids)
    sizes = await copy_repo.cluster_sizes(org, namespace, model=model)
    return Trained(ids, matrix, [sizes.get(int(c), 0) for c in ids], capped, len(sample))


async def write_trained(
    org: str, namespace: str, *, model: str, generation: int, trained: Trained
) -> int:
    """Write the generation whole; the clusters it holds that are not empty."""
    await vector_centroids.write_generation(
        org,
        namespace,
        _CLASS,
        "",
        model=model,
        generation=generation,
        ids=trained.ids,
        matrix=trained.matrix,
        rows=trained.rows,
        seed=generation,
    )
    return len(trained.ids) - len(ivf.empty_ids(trained.ids, trained.matrix))


async def _train(t: _Turn) -> str | None:
    """Write the build's generation of centroids and the namespace's band, and go on
    to `fill`; `waiting` when a reset stopped it, and `clustering`, with nothing
    written, while another holder keeps the namespace's clusters lease or a split there
    has not ended. A clustered copy keeps the ids its rows are filed under
    (`_Turn.filed`), each centroid moved to the mean of a sample of the rows left in it
    (`of_members`), so it needs no generation still stored. A sample with no row leaves
    the namespace one cluster: a clustered one is read as one cluster again. The
    generation is numbered above every one the namespace's builds used (`NUMBERED`),
    and its sample is drawn under its number, so a build begun again after a failure
    trains on a new sample.

    It stamps its start and reads the state before its sample (`stamp_start`), and
    again before its first write: the sample and the training end inside the fill limit
    of the first stamp, the writes inside the limit of the second, and a reset since
    the first drops what it trained. An erasure that resets the namespace waits both
    out, so no centroid, band or state row of the namespace outlives it."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.namespace) as mine:
        if not mine or await vector_ivf_maintenance.split_pending(t.org, t.namespace):
            return vi.CLUSTERING
        return await _train_held(t)


async def _train_held(t: _Turn) -> str | None:
    """`_train` under the lease, from the `generation` row read now: an erasure's
    re-centre or a split may have moved it since the pass read the state."""
    env, d = t.env, t.detail
    org, namespace, model = t.org, t.namespace, env.model
    if not await t.stamp_start():
        return "waiting"
    row = await vector_ivf_maintenance.generation_slot(org, namespace)
    env.slots[(org, namespace, methods.GENERATION_SLOT)] = row
    served = dict(row.get("detail") or {})
    # Short of the fill limit by the store's margin, which the first step, the exact
    # step and the second stamp take.
    deadline = min(env.deadline, time.monotonic() + copy_repo.FILL_SECONDS)
    filed = t.filed
    g = await next_generation(org, namespace, max(t.serving, int(d.get(NUMBERED) or 0)))
    began = time.monotonic()
    trained: Trained | None = None
    if filed is not None:
        members = await of_members(
            org,
            namespace,
            model=model,
            dim=env.dim,
            ids=np.arange(filed[0], filed[1] + 1, dtype=np.uint32),
            capped=str(served.get(methods.CLUSTERS_CAPPED_BY) or ""),
            seed=g,
        )
        trained = members if members.sample_rows else None
    else:
        trained = await train_sample(
            org,
            namespace,
            model=model,
            dim=env.dim,
            total=int(d.get("rows") or 0),
            generation=g,
            deadline=deadline,
        )
    if not await t.stamp_start():
        return "waiting"
    if trained is None:
        if filed is not None:
            await _unserve(t, below=g)
            t.log("no row left in its clusters: read as one cluster")
        d["phase"] = vi.PHASE_FILL
        return None
    clusters = await write_trained(org, namespace, model=model, generation=g, trained=trained)
    band, held_by = await band_of(env, org, namespace)
    # The keys `_serve` records in the `generation` row, which the next training reads.
    d.update(
        {
            methods.FILED_IDS: [int(trained.ids[0]), int(trained.ids[-1])],
            methods.CLUSTERS_CAPPED_BY: trained.capped,
        },
        phase=vi.PHASE_FILL,
        generation=g,
        clusters=clusters,
        sample_rows=trained.sample_rows,
        band=band,
        band_held_by=held_by,
    )
    if filed is None:
        d.pop(vector_ivf_maintenance.OF_MEMBERS, None)
    else:  # each centroid is the mean of rows its id holds already
        d[vector_ivf_maintenance.OF_MEMBERS] = g
    t.log(
        "trained",
        generation=g,
        clusters=clusters,
        sample_rows=trained.sample_rows,
        seconds=round(time.monotonic() - began, 1),
    )
    await t.write(vi.CLUSTERING)
    return None


async def _unserve(t: _Turn, *, below: int) -> None:
    """Empty the namespace's `generation` row, so reads scan its copy as one cluster,
    writers store their rows in the fresh tier and the next training clusters it
    afresh, and delete every generation below `below` once no read routes by one."""
    if t.serving or t.filed is not None:
        await index_state.write_slot(
            DOCUMENT_INDEX,
            t.org,
            t.namespace,
            methods.GENERATION_SLOT,
            "",
            detail="{}",
            actor=DOCUMENT_INDEX.actor,
        )
        t.env.slots.pop((t.org, t.namespace, methods.GENERATION_SLOT), None)
    t.detail[PRUNE] = below


async def band_of(env: Pass, org: str, namespace: str) -> tuple[int, str]:
    """The namespace's band, allocated now when it holds none, and the setting that
    held it from one ('' with a band)."""
    _value, held = env.slot(org, namespace, methods.TABLE_SLOT)
    if int(held.get("band") or 0):
        return int(held["band"]), ""
    band, limit = await budget.allocate_band(COPY_TABLE_NAME, held=env.bands)
    detail = {"band": band, "band_held_by": limit or ""}
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.TABLE_SLOT,
        copy_repo.COPY_TABLE,
        detail=json.dumps(detail, sort_keys=True),
        actor=DOCUMENT_INDEX.actor,
    )
    env.slots[(org, namespace, methods.TABLE_SLOT)] = {
        "value": copy_repo.COPY_TABLE,
        "detail": detail,
    }
    if band:
        env.bands.add(band)
    return band, limit or ""


async def _fill(t: _Turn) -> str | None:
    """Go on past the copy, which is complete (`vector_copy`, `chunk_writes`): a
    namespace left as one cluster is `ready`, and a trained one rewrites its rows into
    their clusters. None once the build went on."""
    d = t.detail
    if not d.get("generation"):
        d.pop("phase", None)
        d["reason"] = ONE_CLUSTER
        t.log("ready as one cluster")
        return await t.write(vi.READY, vi.READY_AT)
    d.update(phase=vi.PHASE_REWRITE, **{CURSOR: [0, 0, "", 0, 0]})
    await t.write(vi.CLUSTERING)
    return None


async def _rewrite(t: _Turn) -> str | None:
    """Move the copy rows of no cluster of the generation into their cluster, a batch
    at a time along the cursor; None once none is left and the build went on. The moved
    rows of consecutive batches are deleted together, a statement for each group of
    `copy_repo.rewrite_groups`, and the cursor in the detail passes rows only once
    their delete is sent: a group not yet full is deleted when the turn ends. A batch
    begins only while fewer than `copy_repo.REWRITE_DELETES_AHEAD` of the namespace's
    deletes are unapplied, and holds the rows of `batch_rows`.

    A turn stopped between a batch's insert and its delete, or before ClickHouse applied
    the delete, leaves the saved cursor behind rows it moved, and the next turn reads
    them again: a row whose key a cluster of the generation already holds is not
    inserted again, only its former row deleted, and a former row a delete outside the
    clusters lease took while its batch was in flight has the row inserted again
    deleted (`vector_ivf_maintenance.rewrite_batch`, which the assignment shares). Once
    no row is left, a generation k-means trained moves to the means of its clusters'
    rows (`_to_members`); a retrain's is one already (`of_members`).

    The whole loop holds the namespace's clusters lease, so an erasure's delete never
    lands between the read of a batch and its insert, nor its re-centre between two
    batches; and it never runs beside a split, whose copies it would move back."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.namespace) as mine:
        if not mine or await vector_ivf_maintenance.split_pending(t.org, t.namespace):
            return vi.CLUSTERING
        await t.still_stored()
        return await _rewrite_held(t)


async def _rewrite_held(t: _Turn) -> str | None:
    """`_rewrite` under the lease."""
    env, d = t.env, t.detail
    cents = await t.generation()
    lo, hi = (int(i) for i in d[methods.FILED_IDS])
    rows_wanted = batch_rows(cents.matrix.shape[1])
    s, c, u, i, v = d.get(CURSOR) or (0, 0, "", 0, 0)

    async def read(after: copy_repo.RewriteKey) -> Batch:
        rows = await copy_repo.rewrite_rows(
            t.org, t.namespace, model=env.model, ids=(lo, hi), after=after, rows=rows_wanted
        )
        return Batch(rows, cents, (lo, hi))

    ended = await rewrite_in_batches(
        t.org,
        t.namespace,
        read,
        model=env.model,
        detail=d,
        after=(int(s), int(c), str(u), int(i), int(v)),
        spent=env.spent,
        go_on=t.stamp_start,
    )
    if ended.unapplied:
        return await _waits(t, ended.unapplied, vi.CLUSTERING)
    if ended.stopped:
        return "waiting"
    if not ended.done:
        await t.write(vi.CLUSTERING)
        return vi.CLUSTERING
    if int(d.get(vector_ivf_maintenance.OF_MEMBERS) or 0) != int(d["generation"]):
        await _to_members(t, cents)
    d.pop(CURSOR, None)
    d["phase"] = vi.PHASE_VERIFY
    await t.write(vi.VERIFYING)
    return None


# The fresh tier as a span of cluster ids, as `copy_repo.rewrite_rows` and
# `vector_ivf_maintenance.rewrite_batch` take one.
FRESH_TIER: Final = (0, 0)


class Batch(NamedTuple):
    """Copy rows a rewrite moves (`rewrite_in_batches`), the clusters they move into
    and the span of those clusters' ids, as `vector_ivf_maintenance.rewrite_batch` takes
    them, the fresh tier with no clusters; no rows once none is left."""

    rows: list[dict[str, Any]]
    cents: ivf.Centroids | None = None
    ids: tuple[int, int] = FRESH_TIER


class Rewritten(NamedTuple):
    """How a batched rewrite ended (`rewrite_in_batches`): `done` once no row was left
    to move, else at the deletes it found unapplied (0 for none) or `stopped` by its
    `go_on`; with none of them, the budget ran out or a batch's clusters were found too
    late to commit, and a later turn goes on from the cursor."""

    done: bool = False
    unapplied: int = 0
    stopped: bool = False


async def rewrite_in_batches(
    org: str,
    namespace: str,
    read: Callable[[copy_repo.RewriteKey], Awaitable[Batch]],
    *,
    model: str,
    detail: dict[str, Any],
    after: copy_repo.RewriteKey,
    spent: Callable[[], bool],
    go_on: Callable[[], Awaitable[bool]] | None = None,
) -> Rewritten:
    """Move the copy rows `read` gives from the key `after` on, a batch at a time
    (`vector_ivf_maintenance.rewrite_batch`), until none is left, `spent()`, `go_on()`
    says no before a batch, or the namespace's rewrite deletes unapplied reach
    `copy_repo.REWRITE_DELETES_AHEAD`; a batch that begins drops the wait `detail`
    records (`WAITING`). The moved rows' former rows are deleted a group of
    `copy_repo.rewrite_groups` at a time, and the rest before it returns, each delete
    moving the cursor in `detail` past them (`delete_moved`)."""
    moved: list[copy_repo.RewriteKey] = []
    ended = Rewritten()
    while not spent():
        unapplied = await copy_repo.rewrites_unapplied(org, namespace)
        if unapplied >= copy_repo.REWRITE_DELETES_AHEAD:
            ended = Rewritten(unapplied=unapplied)
            break
        detail.pop(WAITING, None)
        if go_on is not None and not await go_on():
            ended = Rewritten(stopped=True)
            break
        began = time.monotonic()
        batch = await read(after)
        if not batch.rows:
            ended = Rewritten(done=True)
            break
        keys = await vector_ivf_maintenance.rewrite_batch(
            org,
            namespace,
            model=model,
            cents=batch.cents,
            ids=batch.ids,
            rows=batch.rows,
            deadline=began + INSERT_BY_SECONDS,
        )
        if not keys:
            break  # too late to commit inside the fill limit: read again
        moved += keys
        after = keys[-1]
        *full, moved = copy_repo.rewrite_groups(moved)
        for group in full:
            await delete_moved(org, namespace, group, model=model, detail=detail)
    await delete_moved(org, namespace, moved, model=model, detail=detail)
    return ended


async def _to_members(t: _Turn, cents: ivf.Centroids) -> None:
    """Make the build's generation a new one with the same ids, each centroid at the mean
    of the copy rows its id holds now that every row has one (`of_members`): the one
    the build checks and serves. Under the clusters lease, so no erased row is read."""
    d = t.detail
    g = await next_generation(t.org, t.namespace, t.serving)
    trained = await of_members(
        t.org,
        t.namespace,
        model=t.env.model,
        dim=t.env.dim,
        ids=cents.ids,
        capped=str(d.get(methods.CLUSTERS_CAPPED_BY) or ""),
        seed=g,
    )
    clusters = await write_trained(
        t.org, t.namespace, model=t.env.model, generation=g, trained=trained
    )
    d.update(
        generation=g,
        clusters=clusters,
        sample_rows=trained.sample_rows,
        **{vector_ivf_maintenance.OF_MEMBERS: g},
    )
    t.log("moved its centroids to the means of their rows", generation=g, clusters=clusters)


async def delete_moved(
    org: str,
    namespace: str,
    keys: Sequence[copy_repo.RewriteKey],
    *,
    model: str,
    detail: dict[str, Any],
) -> None:
    """Delete the former rows of `keys`, which a build's rewrite inserted again under
    their cluster, and move the cursor in the build's `detail` past them."""
    if not keys:
        return
    with governance_journal.not_journalled("vector_index.ivf_build"):
        await copy_repo.delete_rewritten(org, namespace, model=model, keys=keys)
    detail[CURSOR] = list(keys[-1])
    detail["rewritten"] = int(detail.get("rewritten") or 0) + len(keys)


class Rewriting(Protocol):
    """A build turn whose rewrite moved rows (`wait_deletes`): a namespace's, or a
    derived shadow's (`shadow_clusters`)."""

    detail: dict[str, Any]

    def log(self, what: str, **facts: Any) -> None: ...

    async def write(self, value: str, *stamp: str) -> str: ...


async def wait_deletes(
    t: Rewriting,
    unapplied: int,
    value: str,
    *,
    age_ms: int,
    fail: Callable[[], Awaitable[str]],
) -> str:
    """The build, as `value`, waits for ClickHouse to apply `unapplied` deletes of the
    rows its rewrite moved: the count goes into its detail once, when the wait begins,
    so the row's age (`age_ms`) is the wait's, and the build fails (`fail`) once it has
    waited DELETES_WAIT_SECONDS. The rewrite reads them before each batch and the check
    once a turn, and neither sleeps on them, so a build that waits takes no other
    namespace's time."""
    if WAITING not in t.detail:
        t.detail[WAITING] = unapplied
        t.log("waits for its deletes", unapplied=unapplied)
        return await t.write(value)
    if age_ms >= DELETES_WAIT_SECONDS * 1000:
        return await fail()
    return value


async def _waits(t: _Turn, unapplied: int, value: str) -> str:
    """The namespace's build waits for its rewrite's deletes (`wait_deletes`)."""
    return await wait_deletes(
        t,
        unapplied,
        value,
        age_ms=t.state.build_age_ms,
        fail=lambda: _fail(t, vi.DELETES_UNAPPLIED, value),
    )


async def _verify(t: _Turn) -> str:
    """Check the generation's recall (`check_recall`) and serve it, or fail the build,
    under the namespace's clusters lease, once a split under way has ended. It begins
    once ClickHouse has applied every delete of the rewrite, which until then reads a
    moved row twice. A check the pass's budget cut, or whose lease another holder keeps,
    keeps what it found in the detail and goes on from there."""
    env, d = t.env, t.detail
    unapplied = await copy_repo.rewrites_unapplied(t.org, t.namespace)
    if unapplied:
        return await _waits(t, unapplied, vi.VERIFYING)
    d.pop(WAITING, None)
    sizes = await copy_repo.cluster_sizes(t.org, t.namespace, model=env.model)
    cents = await t.generation(fresh_rows=sizes.get(0, 0))
    checked = await check_recall(
        t.org,
        t.namespace,
        cents,
        model=env.model,
        rows=sum(sizes.values()),
        detail=d,
        spent=env.spent,
    )
    d.update(probes=checked.probes, codes_multiplier=checked.multiplier)
    if checked.recall is not None:
        d.update(recall=checked.recall, recall_strict=checked.strict)
    if checked.verdict == SPENT:
        return await t.write(vi.VERIFYING)
    async with vector_ivf_maintenance.clusters_lease(
        t.org, t.namespace, wait_s=vector_ivf_maintenance.SERVE_WAIT_SECONDS
    ) as mine:
        if not mine or await vector_ivf_maintenance.split_pending(t.org, t.namespace):
            return await t.write(vi.VERIFYING)
        await t.still_stored()
        if checked.verdict == PASSED:
            return await _serve(t, sizes)
        return await _fail(t, vi.RECALL_CHECK_FAILED, vi.VERIFYING)


@dataclass(frozen=True)
class Recall:
    """What a recall check settled on: the probes and codes multiplier it reads with
    next, the recall@10 it measured last (with ties, and strictly by key; None before
    the first), and its verdict: `passed`, `failed`, or `spent` when the budget ran out
    first."""

    probes: int
    multiplier: int
    recall: float | None = None
    strict: float = 0.0
    verdict: str = SPENT


async def check_recall(
    org: str,
    namespace: str,
    cents: ivf.Centroids,
    *,
    model: str,
    rows: int,
    detail: dict[str, Any],
    spent: Callable[[], bool],
) -> Recall:
    """Check recall@10 of the clustered read of the generation `cents` routes by against
    an exact scan of the namespace's `rows` copy rows, from the probes and multiplier
    `detail` holds (the settings' at least), raising the multiplier and then the probes
    below the floor (`vi.RECALL_FLOOR_METHOD`) until the clamp would cut them. The
    sampled keys and the exact neighbours scanned so far are kept in `detail`
    (`RECALL_REFERENCE`), so a check that `spent()` cut goes on with them."""
    probes = max(settings.vector_ivf_probes, int(detail.get("probes") or 0))
    multiplier = max(settings.vector_ivf_codes_multiplier, int(detail.get("codes_multiplier") or 0))
    reference = await recall_reference(
        org,
        namespace,
        model=model,
        detail=detail,
        rows=rows,
        seed=cents.generation,
        spent=spent,
    )
    if reference is None:
        return Recall(probes, multiplier)
    sample, exact = reference
    recall: float | None = None
    strict = 0.0
    while True:
        if spent():
            return Recall(probes, multiplier, recall, strict)
        recall, strict = await _recall(
            org, namespace, cents, sample, exact, probes, multiplier, model=model
        )
        if recall >= vi.RECALL_FLOOR_METHOD:
            return Recall(probes, multiplier, recall, strict, PASSED)
        if multiplier < MAX_CODES_MULTIPLIER:
            multiplier = min(MAX_CODES_MULTIPLIER, multiplier * 2)
        elif widens(cents, probes):
            probes = min(len(cents.ids), probes * 2)
        else:
            return Recall(probes, multiplier, recall, strict, vi.FAILED)


Reference = tuple[list[tuple[copy_repo.Key, list[float]]], list[dict[copy_repo.Key, float]]]


async def recall_reference(
    org: str,
    namespace: str,
    *,
    model: str,
    detail: dict[str, Any],
    rows: int,
    seed: int,
    spent: Callable[[], bool],
) -> Reference | None:
    """A recall check's sampled stored vectors and the exact neighbours of each, of the
    namespace's `rows` copy rows, sampled under `seed`. The keys and the neighbours
    scanned so far are kept in `detail` (`RECALL_REFERENCE`), so a check the pass's
    budget cut goes on with them while the copy still holds every sampled row live and
    shown; else it samples again. At least one exact scan a turn once sampled; None when
    the budget ran out first."""
    keys, exact = kept_reference(detail.get(RECALL_REFERENCE))
    vectors = await copy_repo.recall_vectors(org, namespace, model=model, keys=keys) if keys else {}
    if keys and len(vectors) == len(keys):
        sample = [(key, vectors[key]) for key in keys]
    else:
        if spent():
            return None
        sample = await copy_repo.recall_sample(
            org,
            namespace,
            model=model,
            vectors=vi.RECALL_SAMPLE_VECTORS,
            of=rows,
            seed=seed,
        )
        exact = []
    for done, (own, vec) in enumerate(sample[len(exact) :]):
        if done and spent():
            break
        exact.append(
            await copy_repo.exact_copy_neighbours(
                org, namespace, model=model, of=own, vector=vec, count=vi.RECALL_NEIGHBOURS
            )
        )
    detail[RECALL_REFERENCE] = reference_detail([key for key, _ in sample], exact)
    return (sample, exact) if len(exact) == len(sample) else None


def reference_detail(
    keys: Sequence[copy_repo.Key], exact: Sequence[Mapping[copy_repo.Key, float]]
) -> dict[str, Any]:
    """A recall check's sampled keys and the exact neighbours of those it scanned, as a
    build row's detail keeps them (`RECALL_REFERENCE`)."""
    return {
        "keys": [list(key) for key in keys],
        "exact": [[[*key, distance] for key, distance in e.items()] for e in exact],
    }


def kept_reference(held: object) -> tuple[list[copy_repo.Key], list[dict[copy_repo.Key, float]]]:
    """The sampled keys and exact neighbours a cut check kept (`reference_detail`); none
    for a detail that holds none, or holds what is not one."""
    if not isinstance(held, dict):
        return [], []
    try:
        keys = [(str(u), int(i), int(v)) for u, i, v in held["keys"]]
        exact = [{(str(u), int(i), int(v)): float(x) for u, i, v, x in e} for e in held["exact"]]
    except (KeyError, TypeError, ValueError):
        return [], []
    return keys, exact[: len(keys)]


def widens(cents: ivf.Centroids, probes: int) -> bool:
    """Whether twice the probes are more clusters that the clamp would not cut: the
    fresh tier and the largest clusters of that many stay within the scan threshold.
    Probes that cover every cluster a route takes already widen nothing: an emptied one
    is read whatever the probes (`ivf.probe_ids`). A derived shadow's check asks it of
    each clustered label set (`shadow_clusters.check_recall`)."""
    empty = set(cents.empty)
    routed = [int(c) for c in cents.ids if int(c) not in empty]
    wider = min(len(routed), probes * 2)
    if wider == min(len(routed), probes):
        return False
    largest = sorted((cents.sizes.get(c, 0) for c in routed), reverse=True)[:wider]
    return cents.sizes.get(0, 0) + sum(largest) <= thresholds.scan_rows(_CLASS)


async def _recall(
    org: str,
    namespace: str,
    cents: ivf.Centroids,
    sample: Sequence[tuple[copy_repo.Key, list[float]]],
    exact: Sequence[dict[copy_repo.Key, float]],
    probes: int,
    multiplier: int,
    *,
    model: str,
) -> tuple[float, float]:
    """Recall@10 of the clustered read on the sampled stored vectors, with ties and
    strictly by key (`neighbours_read`). Each read asks for the candidates a search of
    the default page asks for (`vi.CANDIDATE_COUNT`, as the `hnsw` check does), since
    its codes shortlist is a multiple of them."""
    hits = strict = wanted = 0
    for (own, vec), reference in zip(sample, exact, strict=True):
        found = await read_candidates(
            org,
            namespace,
            cents,
            model=model,
            vector=vec,
            count=vi.CANDIDATE_COUNT,
            probes=probes,
            multiplier=multiplier,
        )
        got, by_key, of = neighbours_read(own, reference, found)
        hits, strict, wanted = hits + got, strict + by_key, wanted + of
    return vi.recall(hits, wanted), vi.recall(strict, wanted)


def neighbours_read(
    own: copy_repo.Key, reference: Mapping[copy_repo.Key, float], found: Sequence[Mapping[str, Any]]
) -> tuple[int, int, int]:
    """What a copy read of the sampled stored vector `own`, `found`, holds of its exact
    neighbours `reference`, on its nearest RECALL_NEIGHBOURS with `own` left out
    (`neighbours_of`): the neighbours found with ties (`vi.neighbours_found`), those
    found by key, and of how many."""
    read = {
        (str(r["source_uri"]), int(r["chunk_idx"]), int(r["doc_version"])): float(r["distance"])
        for r in found
    }
    top = neighbours_of(read, own)
    got, of = vi.neighbours_found(top, reference)
    return got, len(top.keys() & reference.keys()), of


def neighbours_of(
    found: Mapping[copy_repo.Key, float], own: copy_repo.Key
) -> dict[copy_repo.Key, float]:
    """The first RECALL_NEIGHBOURS keys of a read of the sampled stored vector `own`,
    `found` nearest first, with their distances, `own` left out."""
    kept = ((key, distance) for key, distance in found.items() if key != own)
    return dict(itertools.islice(kept, vi.RECALL_NEIGHBOURS))


async def read_candidates(
    org: str,
    namespace: str,
    cents: ivf.Centroids,
    *,
    model: str,
    vector: Sequence[float],
    count: int,
    probes: int,
    multiplier: int,
) -> list[dict[str, Any]]:
    """The clustered read the check measures, as a search reads (`ivf.probe_ids`): the
    query's nearest `probes` clusters, clamped, with the fresh tier and the emptied ids."""
    cids, _clamped = await asyncio.to_thread(
        ivf.probe_ids, vector, cents, probes, thresholds.scan_rows(_CLASS)
    )
    return await copy_repo.candidates(
        org,
        [namespace],
        model=model,
        vector=vector,
        cids=cids,
        count=count,
        multiplier=multiplier,
        seconds=copy_repo.FILL_SECONDS,
    )


# What a `generation` row records of the build that trained it, beside `fresh_rows`:
# the cluster ids its rows are filed under and what capped them, which the next
# training reads, the generation `_to_members` moved to the means
# of its clusters' rows (`vector_ivf_maintenance.OF_MEMBERS`), and the facts of its
# training and its check.
SERVED_FACTS: Final = (
    *methods.GENERATION_RETRAIN_KEYS,
    vector_ivf_maintenance.OF_MEMBERS,
    "clusters",
    "sample_rows",
    "band",
    "band_held_by",
    "probes",
    "codes_multiplier",
    "recall",
    "recall_strict",
)


async def serve_generation(
    org: str, namespace: str, generation: int, facts: dict[str, Any], sizes: dict[int, int]
) -> None:
    """Name `generation` in the namespace's `generation` row, with the `SERVED_FACTS` of
    `facts` and the fresh tier's rows (`sizes`): reads of an `ivf` namespace route by
    it, and its writers assign by it, from then on."""
    record = {key: facts.get(key) for key in SERVED_FACTS}
    record[vector_ivf_maintenance.FRESH_ROWS] = sizes.get(0, 0)
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.GENERATION_SLOT,
        methods.generation_value(generation, secrets.token_hex(4)),
        detail=json.dumps(record, sort_keys=True),
        stamp=("trained_at",),
        actor=DOCUMENT_INDEX.actor,
    )


async def _serve(t: _Turn, sizes: dict[int, int]) -> str:
    """Name the generation in the namespace's `generation` row, with the cluster ids
    its rows are filed under, and write the build `ready`, or `waiting` when a reset
    since the check began asks for no more of it; the generations below it are deleted
    once no read routes by them."""
    d = t.detail
    if not await t.stamp_start(vi.VERIFYING):
        return "waiting"
    g = int(d["generation"])
    await serve_generation(t.org, t.namespace, g, d, sizes)
    for key in ("phase", "rewritten", "reason", RECALL_REFERENCE):
        d.pop(key, None)
    d[PRUNE] = g
    t.log("serves", generation=g, recall=d.get("recall"), probes=d.get("probes"))
    return await t.write(vi.READY, vi.READY_AT)


async def _fail(t: _Turn, reason: str, value: str) -> str:
    """Write the build, held as `value`, failed for `reason`, counted under the copy, or
    `waiting` when a newer reset asks for no more of it: a namespace that serves a
    generation, which passed its check, keeps it, and one that serves none is read as
    one cluster. Every other generation it holds is deleted once no read routes by
    one."""
    d = t.detail
    if not await t.stamp_start(value):
        return "waiting"
    d[PRUNE] = int(d["generation"]) + 1
    d.pop("phase", None)
    d.pop(RECALL_REFERENCE, None)
    d["reason"] = reason
    t.log("failed", reason=reason, recall=d.get("recall"), probes=d.get("probes"))
    written = await t.write(vi.FAILED)
    build.record_failed(COPY_TABLE_NAME, reason)
    return written


async def _settled(t: _Turn) -> str:
    """A ready or failed build: delete the generations below the one it served, or
    the one it failed, but the serving one, once no read can route by them; begin a
    failed build again FAILED_RETRY_SECONDS after its last write, and hourly look again
    at a namespace read as one cluster, and so at a graph namespace's clusters that serve
    no generation, which begins to train once its copy holds the rows it trains from
    (`_Turn.trains_from`)."""
    state, d = t.state, t.detail
    if PRUNE in d and state.build_age_ms >= build.unread_after_ms():
        with governance_journal.not_journalled("vector_index.ivf_build"):
            await vector_centroids.delete_generations_below(
                t.org, t.namespace, _CLASS, "", generation=int(d.pop(PRUNE)), keep=t.serving
            )
        return await t.write(state.build)
    if state.build == vi.FAILED:
        if state.build_age_ms < FAILED_RETRY_SECONDS * 1000:
            return vi.FAILED
        t.log("begins again after its failure")
        return await _begin(t)
    if t.serving or (d.get("reason") != ONE_CLUSTER and not t.slot):
        return vi.READY
    if state.build_age_ms < vi.AUDIT_SECONDS * 1000:
        return vi.READY
    rows = sum((await copy_repo.cluster_sizes(t.org, t.namespace, model=t.env.model)).values())
    if rows >= t.trains_from():
        return await _begin(t)
    return await t.write(vi.READY)


def _owns(state: IndexState) -> bool:
    """Whether the namespace's `build` row is the `ivf` build's to take: none, `off`, or
    one that names `ivf` and is no move. A move's row is the move check's
    (`vector_method_move`) and then the graph build's, which drops the graph it moved
    from and writes `off` once the move passed; any other row is one a graph turn wrote
    over a move's, which the graph build queues again (`build.lost_move`)."""
    if state.build in ("", vi.OFF):
        return True
    return state.detail.get("method") == vi.IVF and state.move() is None


# The queue place of a queued build whose row holds no time it was queued: last.
_UNSTAMPED: Final = 2**63


def _turn_order(state: IndexState) -> tuple[int, int]:
    """Builds under way first, then the settled ones, then the queued oldest first: by
    the time each was queued, which an `ivf` build's `build` row and a graph namespace's
    `clusters` row both stamp in their detail on the state store's clock."""
    if state.build in (vi.CLUSTERING, vi.VERIFYING):
        return (0, 0)
    if state.build in (vi.READY, vi.FAILED):
        return (1, 0)
    if state.build == vi.QUEUED:
        return (2, vi.stamp_ms(state.detail.get(vi.QUEUED_AT)) or _UNSTAMPED)
    return (3, 0)


# The rows a pass reads of every namespace (`Pass.slots`): its own, and the `clusters`
# rows, which the `hnsw` turns' flight count read where they ran (`build.AfterPass`). The
# copy's count, by which a graph namespace's clusters build begins, is read of those graph
# namespaces alone (`_clustered_graphs`).
_OWN_SLOTS: Final = [methods.GENERATION_SLOT, methods.TABLE_SLOT]
_PASS_SLOTS: Final = [*_OWN_SLOTS, methods.CLUSTERS_SLOT]


async def read_pass(after: build.AfterPass, slots: _Slots | None = None) -> Pass:
    """The pass's own reads: the serving model, and the namespaces' rows of `_PASS_SLOTS`
    (`slots`, where the caller read them), with the bands their table rows hold. Its
    builds in flight are the pass's (`build.AfterPass.flights`): the budget and the slots
    are shared with the `hnsw` turns and every later build."""
    if slots is None:
        slots = await _read_slots(after.clusters)
    bands = {
        int(row["detail"].get("band") or 0)
        for (_, _, slot), row in slots.items()
        if slot == methods.TABLE_SLOT
    } - {0}
    embedder = get_embedder()
    return Pass(
        model=embedder.model_name,
        dim=int(embedder.dim),
        slots=slots,
        bands=bands,
        flights=await after.flights(),
        started=after.started,
    )


async def _read_slots(clusters: Sequence[dict[str, Any]] | None) -> _Slots:
    """The deployment's rows of `_PASS_SLOTS`, its `clusters` rows those of `clusters`
    where the pass read them already."""
    kinds = _PASS_SLOTS if clusters is None else _OWN_SLOTS
    rows = [*await index_state.read_slots(DOCUMENT_INDEX, kinds), *(clusters or ())]
    return {(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows}


async def _clustered_graphs(graphs: Sequence[IndexState], slots: _Slots) -> list[IndexState]:
    """The clusters builds of the namespaces of `graphs`, whose graph is asked for, as
    their turns read them (`_clusters_state`): each whose `clusters` row a build wrote, which
    goes on, looks again at a copy that serves no generation and prunes the generations
    below the one it serves; and each that serves no generation and whose copy, as its
    `copy/documents` row counts it, holds the scan threshold's rows (`ivf.wants_clusters`):
    the count by which its graph waits for verified clusters (`methods.clustered_enough`).
    Only these last namespaces' copy rows are read. A generation served with no such row,
    as after a move from `ivf`, is its upkeep's (`vector_ivf_maintenance`)."""

    def value(s: IndexState, slot: str) -> str:
        return _slot_of(slots, s.org, s.namespace, slot)[0]

    unbuilt = [
        s
        for s in graphs
        if not value(s, methods.CLUSTERS_SLOT)
        and not methods.generation_of(value(s, methods.GENERATION_SLOT))
    ]
    counted = await _copy_counts(unbuilt)
    scan_rows = thresholds.scan_rows(_CLASS)
    large = {
        (s.org, s.namespace)
        for s in unbuilt
        if ivf.wants_clusters(counted.get((s.org, s.namespace), 0), scan_rows=scan_rows)
    }
    return [
        _clusters_state(slots, s)
        for s in graphs
        if value(s, methods.CLUSTERS_SLOT) or (s.org, s.namespace) in large
    ]


async def _copy_counts(states: Sequence[IndexState]) -> dict[tuple[str, str], int]:
    """The live rows each namespace of `states` holds in its coded copy, as its
    `copy/documents` row last counted them; nothing is read for none."""
    if not states:
        return {}
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.COPY_SLOT], pairs=[(s.org, s.namespace) for s in states]
    )
    return {(str(r["org"]), str(r["namespace"])): int(r["detail"].get("total") or 0) for r in rows}


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """One pass over every namespace whose method is `ivf`, and over the clusters of every
    one whose graph is asked for (`IndexState.asks_graph`) and whose copy is large or
    clustered (`_clustered_graphs`), over the state, the orgs that take work and the
    builds in flight the `hnsw` pass read (`build.AfterPass`), inside the budget of the
    worker's pass: none with every index turned off for the deployment, and none while a
    process below the centroids' migration is live. Its outcomes are named
    `ivf.<outcome>`; with no such namespace it reads nothing, and with graph namespaces
    whose clusters want no turn the rows of `_PASS_SLOTS`, of which the `clusters` rows
    are those the `hnsw` turns read where they ran (`build.AfterPass.clusters`), and the
    copy counts of those with no clusters build alone. The build takes a namespace whose
    `build` row is none, `off` or its own (`_owns`)."""
    build.seed_reasons(COPY_TABLE_NAME, _FAIL_REASONS)
    asked = [s for s in after.states if s.method == vi.IVF and _owns(s)]
    graphs = [s for s in after.states if s.asks_graph()]
    if not (asked or graphs) or budget.switched_off():
        return {}
    set_query_tag(QUERY_TAG)
    scopes = [s for s in asked if org_registry.takes_work(s.org, after.refused)]
    graphs = [s for s in graphs if org_registry.takes_work(s.org, after.refused)]
    if not (scopes or graphs):
        return {}
    # With no graph namespace to take, no `clusters` row is needed: none is read.
    slots = await _read_slots(after.clusters if graphs else ())
    turns = [(s, "") for s in scopes] + [
        (s, methods.CLUSTERS_SLOT) for s in await _clustered_graphs(graphs, slots)
    ]
    if not turns:
        return {}
    _age_ms, below_live = await instances.read_below(get_client(), ivf.CENTROIDS_MIGRATION)
    if below_live:
        return {"ivf.waiting": len(turns)}
    env = await read_pass(after, slots)
    outcome: Counter[str] = Counter()
    for state, slot in sorted(turns, key=lambda pair: _turn_order(pair[0])):
        try:
            outcome[f"ivf.{await turn(state, env, slot)}"] += 1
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
