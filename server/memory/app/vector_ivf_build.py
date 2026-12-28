"""The `ivf` build of each namespace one of whose memory scopes reads `ivf`, by its own
`method` row or the namespace's: its coded copies (`loom.memory_ivf` for its memories,
both legs and both scopes, and `loom.memory_chunk_ivf` for its chunks, while the chunk
method is `ivf`) filled, clustered once large, and checked before any read routes by
their clusters; then kept: rows moved out of the fresh tier, the rows of versions a
revision replaced deleted, and copies of namespaces that left `ivf` deleted. The
documents' build (`server/knowledge/app/vector_ivf_build.py`) is the model; memory's
differs where its copy differs: the copy holds the rows of the namespaces with an `ivf`
scope alone, so the build fills it, and reads route by it only once its row is `ready`
(`methods.method_from`).

One turn per namespace and copy each pass, after the `hnsw` turns of the copy's plane
(`build.Plane.after_pass`): the memory plane's for `loom.memory_ivf`, whose build row
is the namespace's `build` row, over a read of each namespace's copy state, whose
method is `ivf` while a scope's is (`index_state.copy_states`: the plane's own states
are its scopes' graph units), and the chunk plane's for `loom.memory_chunk_ivf`,
whose build row is `build/memory/chunks`, over that plane's state read. Each row
(`detail.method = "ivf"`) holds its build:

- A build begins from any build row, once every writer has read the `method` row
  (`build.whole_after_ms`), so every row written since takes its copy row
  (`vector_index.write_index_rows`). No move of a memory scope is checked
  (`methods.moves_checked`), so the `queued` row `knowledge.vector_search_set` writes,
  which names what serves now, is the build's to take as any other. It takes a slot of
  the builds in flight, or waits `queued`, and writes `clustering` in phase `fill`.
- `fill` copies the servable heads the copy lacks into its fresh tier (`cid` 0), a range
  of the base table at a time, then deletes every dead row (a row whose version is no
  longer its key's servable head), each delete applied before the next read. A copy
  below the scan threshold (`thresholds.scan_rows`) is then `ready` as one cluster: its
  reads scan the scope's copy rows. A larger one goes on to `train`.
- `train` writes a generation of centroids whole (`vector_centroids`): mini-batch k-means
  on a sample, numbered above every cluster id the copy holds. A copy with no band asks
  for one within the part budget first (`budget.allocate_band`) and records the answer
  in its `band` row (`Kind.band_slot`): the band's first partition, or 0 and the setting
  that kept the copy in its shared bucket, and then its next training asks again.
- `rewrite` moves every row of no cluster of the generation in the copy's band (the
  fresh tier, an earlier generation's ids, a row of another band) into its cluster and
  the band, a batch at a time: inserted again first, then its former row deleted by key,
  former cluster and former band, applied before the next batch reads. A row a stopped
  turn inserted before its delete is not inserted again.
- `verify` checks recall@10 of the clustered read on each leg's stored vectors against
  an exact read of the copy, raising the codes multiplier, then the probes, until it
  reaches `vi.RECALL_FLOOR_METHOD` or the clamp would cut the probes. A check the pass's
  budget cuts keeps the exact neighbours it read in the build row and goes on from them
  in the next pass. Then the scope's `generation` row names the generation and the build
  is `ready`; below the floor it is `failed`, counted for `LoomVectorBuildFailed`, and
  begins again a day later. The generations below the serving one are deleted once no
  read can route by them, timed from the write that changed the generation.

A `ready` build is kept each pass: its fresh tier moves into the serving generation's
clusters once it holds a cluster's rows (`vector_ivf_target_cluster_rows`), and hourly
whatever it holds. The hourly audit copies any head a write left out, a range at a time
from a cursor its build row keeps across passes. When that walk ends, it deletes dead
rows by key if they pass `DEAD_ROWS_SHARE` of the copy, in batches of at most
`vector_copy.DEAD_BATCH_KEYS` keys read in key order (`lightweight_deletes_sync = 0`),
begins a build for a copy read as one cluster that has grown past the threshold, and
stamps the audit done. A purge request since the build began (a removal of memories
whose vectors the copy may hold) empties the scope's `generation` row, deletes its
centroids and begins the build again, whose fill deletes every dead row before it
trains: reads scan the base table until the build is `ready` again.

Each batch that writes copy rows, and the writes that settle a build, first stamp their
start on the build row (`vi.FILL_STARTED_AT`) and read the state again, and stop at a
reset newer than their build's: an erasure that resets the namespace waits out every
start inside the fill limit before it deletes copy rows, centroids or state rows, so
none writes back a row it deleted.

The fill, the moves and every write file a row under the band the namespace's `band`
row names, which a pass reads once for every namespace of the copy (`Pass.bands`).

An hourly sweep deletes the copy rows and centroids, and empties the `generation` and
`band` rows, of every namespace whose copy no longer reads `ivf` (for `loom.memory_ivf`
none of its memory scopes reads `ivf`, for `loom.memory_chunk_ivf` a scope reads `hnsw`
or none reads `ivf`), once no write and no read still takes the row it replaced, inside
the pass's budget: the next pass goes on with a sweep the budget cut from the namespace
it stopped at, and one with no budget left reads nothing. The sweep finds a namespace by
its copy rows and by a band it holds, so it also frees a band whose rows went another
way. It deletes the copy rows after it deletes the centroids and empties the
`generation` row, and empties the `band` row last, so a namespace whose clear failed
still holds its copy rows or its band and the next sweep clears it again. A band no row
names is free once its partitions hold no active part (`budget.allocate_band`). Nothing
runs while a process below the copies' migration (`vector_copy.MEMORY_COPY_MIGRATION`)
is live, or with every index turned off for the deployment.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

import numpy as np

from server.core import governance_journal, instances, naming, org_registry
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.core.ch_names import split_table
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import budget, build, ivf, methods, thresholds, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CHUNKS_SCOPE, DERIVED_SCOPE
from server.core.vectors.index.domain import IndexSpec, IndexState
from server.embedding import get_embedder
from server.memory.domain.vector_copy import MEMORY_COPY_MIGRATION, band_of
from server.memory.domain.vector_index import (
    DEAD_ROWS_SHARE,
    FILL_BATCH_ROWS,
    MEMORY_CHUNK_INDEX,
    MEMORY_INDEX,
)
from server.memory.store import vector_copy as copy_repo
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.memory_vector_index.ivf"
_CLASS: Final = "memory"
ONE_CLUSTER: Final = "one_cluster"
_FAIL_REASONS: Final = (vi.RECALL_CHECK_FAILED,)
# What is left of the pass's budget for a training to begin.
# not a setting: a training begun with less would serve centroids of few steps.
TRAIN_SECONDS: Final = 30.0
# How long a failed build stays failed before it begins again, from its last write.
# not a setting: each attempt moves every copy row.
FAILED_RETRY_SECONDS: Final = 24 * 3600
# The codes multiplier's cap.
# not a setting: the bound of its setting (`vector_ivf_codes_multiplier`).
MAX_CODES_MULTIPLIER: Final = 100
# The rows a rewrite batch reads at most (`batch_rows`).
# not a setting: it bounds a batch's memory.
BATCH_ROWS_MAX: Final = 2_048
# The vector values a rewrite batch holds at most (`batch_rows`).
# not a setting: with BATCH_ROWS_MAX it bounds a batch's memory, about 32 MiB.
BATCH_VALUES: Final = 1_024 * 1_024
# How long after a batch begins its insert may still start, so its statements end
# inside the fill limit an erasure waits out. not a setting: derived from that limit
INSERT_BY_SECONDS: Final = vi.FILL_SECONDS / 2
# How often a process sweeps the copies of namespaces that left `ivf`.
# not a setting: a namespace's copy rows outlive its move by at most this.
SWEEP_SECONDS: Final = vi.AUDIT_SECONDS
_PRUNE: Final = "prune"
# What a recall check the pass's budget cut kept: the exact neighbours of each sampled
# stored vector it read, by the vector's key.
RECALL_REFERENCE: Final = "recall_reference"
# Where the walk of a fill, or of a ready build's audit, goes on from in the next pass.
_CURSOR: Final = "cursor"
# The highest generation number the namespace's builds used, carried from build to build.
_NUMBERED: Final = "numbered"
_TIMES: Final = (vi.STARTED_AT, vi.READY_AT, vi.QUEUED_AT, vi.FILL_STARTED_AT, vi.AUDITED_AT)
# The key of a `generation` row's detail a read routes by (`vector_centroids.centroids_of`).
FRESH_ROWS: Final = "fresh_rows"
# What a pass's outcomes are named under within its plane's (`ivf.<outcome>`).
_OUTCOME: Final = "ivf."


@dataclass(frozen=True)
class Kind:
    """One of the two copies, as its build takes it."""

    spec: IndexSpec
    copy: copy_repo.Copy
    # The scope of its `build` and `generation` rows and of its centroids.
    scope: str
    # The legs its recall check scores apart.
    legs: tuple[str, ...]

    @property
    def generation_slot(self) -> str:
        return methods.slot("generation", _CLASS, self.scope)

    @property
    def band_slot(self) -> str:
        return methods.slot("band", _CLASS, self.scope)

    @property
    def table_name(self) -> str:
        """The copy table's name without its database: its failures are counted under it."""
        return split_table(self.copy.table)[1]


FACTS: Final = Kind(MEMORY_INDEX, copy_repo.FACTS, "", ("value", "key"))
CHUNKS: Final = Kind(MEMORY_CHUNK_INDEX, copy_repo.CHUNKS, CHUNKS_SCOPE, ("value",))

# When this process last swept each copy through (`time.monotonic()`), and where a
# sweep the pass's budget cut goes on from: the last (org, namespace) it went past.
_swept: dict[str, float] = {}
_sweep_after: dict[str, tuple[str, str]] = {}


@dataclass
class Pass:
    """What one pass read once, for every namespace's turn."""

    kind: Kind
    model: str
    dim: int
    flights: budget.Flights
    started: float = field(default_factory=time.monotonic)
    # The band each namespace's `band` row names for the copy, 0 for one held to the
    # shared buckets (`read_bands`); a band a turn takes joins it.
    bands: dict[tuple[str, str], int] = field(default_factory=dict)

    @property
    def deadline(self) -> float:
        return self.started + build.PASS_BUDGET_SECONDS

    def held_bands(self) -> set[int]:
        """The bands the copy's namespaces hold."""
        return set(self.bands.values()) - {0}

    def spent(self) -> bool:
        """Whether the pass's budget is used up; raises when the pass was stopped."""
        pass_context.check_stop()
        return time.monotonic() > self.deadline


class _Turn:
    """One namespace's turn: the build row's `detail` it is changing."""

    def __init__(self, state: IndexState, env: Pass) -> None:
        self.state, self.env, self.kind = state, env, env.kind
        self.org, self.namespace = state.org, state.namespace
        self.detail: dict[str, Any] = {k: v for k, v in state.detail.items() if k not in _TIMES}

    @property
    def band(self) -> int:
        """The band the namespace's copy rows take; 0, the shared bucket, with none."""
        return self.env.bands.get((self.org, self.namespace), 0)

    async def write(self, value: str, *stamp: str) -> str:
        """Write the build row; `value` back. A stopped pass writes none."""
        pass_context.check_stop()
        await index_state.write_build(
            self.kind.spec,
            self.org,
            self.namespace,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=_TIMES,
            stamp=stamp,
            actor=self.kind.spec.actor,
        )
        return value

    async def stamp_start(self, value: str = vi.CLUSTERING) -> bool:
        """Stamp a start on the build row, left as `value`, where an erasure waits it
        out, then read the state now: False when a newer reset, another method, or an
        erasure's drop to come asks for no more of this build."""
        await self.write(value, vi.FILL_STARTED_AT)
        with own_write_reads():
            now = await index_state.copy_state(self.kind.spec, self.org, self.namespace)
        return (
            now.method == vi.IVF and now.reset == self.detail.get("reset") and not now.reset_pending
        )

    async def serving(self) -> tuple[int, dict[str, Any]]:
        """The generation the scope's `generation` row names, read now, with its detail;
        (0, {}) with none."""
        rows = await index_state.read_slots(
            self.kind.spec, [self.kind.generation_slot], org=self.org, namespace=self.namespace
        )
        row = rows[0] if rows else {}
        return methods.generation_of(str(row.get("value") or "")), dict(row.get("detail") or {})

    async def centroids(self, generation: int, detail: dict[str, Any]) -> ivf.Centroids | None:
        """The centroids of `generation`, as a read routes by them with `detail`."""
        with own_write_reads():
            held = await vector_centroids.read_generation(
                self.org,
                self.namespace,
                _CLASS,
                self.kind.scope,
                model=self.env.model,
                generation=generation,
            )
        return None if held is None else vector_centroids.centroids_of(held, generation, detail)

    def log(self, what: str, **facts: Any) -> None:
        log.info(
            "memory ivf build %s/%s %s %s %s",
            log_value(self.org),
            log_value(self.namespace),
            self.kind.table_name,
            what,
            " ".join(f"{k}={log_value(v)}" for k, v in facts.items()),
        )


class CopyTurn(Protocol):
    """What the copy's back-fill, dead-row delete and row moves take of a turn: a
    namespace's, or a derived shadow's, whose state is its target's
    (`server/memory/app/shadow_clusters.py`)."""

    env: Pass
    kind: Kind
    org: str
    # The namespace whose copy rows the turn fills and moves.
    namespace: str
    detail: dict[str, Any]

    @property
    def band(self) -> int:
        """The band the namespace's copy rows take."""
        ...

    async def stamp_start(self, value: str = vi.CLUSTERING) -> bool: ...

    def log(self, what: str, **facts: Any) -> None: ...


def batch_rows(dim: int) -> int:
    """The rows of a rewrite batch of `dim`-value vectors."""
    return max(1, min(BATCH_ROWS_MAX, BATCH_VALUES // max(dim, 1)))


def _purged(state: IndexState) -> bool:
    """Whether a purge request came after the build began, its window closed for a
    windowed one: the copy may hold a vector its base row no longer has."""
    return state.purged_since_start() or state.purge_due_since_start()


async def turn(state: IndexState, env: Pass) -> str:
    """One turn of a namespace whose method is `ivf`: what it left the build as, or
    `waiting` when it wrote nothing."""
    if state.reset_pending:
        return "waiting"
    t = _Turn(state, env)
    d = state.detail
    current = (d.get("method"), d.get("reset"), d.get("model")) == (vi.IVF, state.reset, env.model)
    if current and state.build not in ("", vi.QUEUED) and _purged(state):
        return await _purge(t)
    if not current or state.build in ("", vi.QUEUED):
        return await _begin(t)
    if state.build in (vi.READY, vi.FAILED):
        return await _settled(t)
    return await _phases(t)


async def _begin(t: _Turn) -> str:
    """Begin the build once every writer reads the `method` row: take a slot of the
    builds in flight, or wait `queued`; then the first phase in this turn."""
    env, state = t.env, t.state
    if state.method_age_ms < build.whole_after_ms():
        return "waiting"
    numbered = max(int(state.detail.get(k) or 0) for k in ("generation", _NUMBERED))
    carried = {_NUMBERED: numbered} if numbered else {}
    if not budget.in_flight(state):
        wait = env.flights.wait(t.org)
        if wait:
            if state.build == vi.QUEUED and state.detail.get(vi.LIMIT) == wait:
                return vi.QUEUED
            t.detail = {"method": vi.IVF, vi.LIMIT: wait, **carried}
            stamp = () if state.build == vi.QUEUED else (vi.QUEUED_AT,)
            return await t.write(vi.QUEUED, *stamp)
        env.flights.take(t.org)
    t.detail = {
        "method": vi.IVF,
        "reset": state.reset,
        "model": env.model,
        "width": env.dim,
        "phase": vi.PHASE_FILL,
        _CURSOR: "",
        **carried,
    }
    t.log("begins")
    await t.write(vi.CLUSTERING, vi.STARTED_AT)
    return await _phases(t)


async def _phases(t: _Turn) -> str:
    while True:
        match t.detail.get("phase"):
            case vi.PHASE_FILL:
                done = await _fill(t)
            case vi.PHASE_TRAIN:
                if t.env.deadline - time.monotonic() < TRAIN_SECONDS:
                    return vi.CLUSTERING
                done = await _train(t)
            case vi.PHASE_REWRITE:
                done = await _rewrite(t)
            case vi.PHASE_VERIFY:
                return await _verify(t)
            case _:
                return await _begin(t)
        if done is not None:
            return done


async def back_fill(
    t: CopyTurn,
    after: str,
    *,
    value: str,
    reached: Callable[[str], Awaitable[object]] | None = None,
) -> tuple[str, bool]:
    """Copy the heads the copy lacks into its fresh tier, a range of the base table at a
    time from the cursor `after`, each batch that copies one stamped first with the build
    row left as `value`, until the pass's budget is spent: the cursor reached, and
    whether the walk ended. `reached` takes the cursor such a batch starts from once its
    stamp read that the state still asks for the build, before the batch copies. A reset
    since the build began stops it (`Stopped`)."""
    env, kind = t.env, t.kind
    while not env.spent():
        upto, last = await copy_repo.batch_end(
            kind.copy, t.org, t.namespace, model=env.model, after=after, rows=FILL_BATCH_ROWS
        )
        if not upto:
            return after, True
        if await copy_repo.missing(
            kind.copy, t.org, t.namespace, model=env.model, after=after, upto=upto
        ):
            if not await t.stamp_start(value):
                raise Stopped
            if reached is not None:
                await reached(after)
            await copy_repo.fill(
                kind.copy,
                t.org,
                t.namespace,
                model=env.model,
                after=after,
                upto=upto,
                rows=2 * FILL_BATCH_ROWS,
                band=t.band,
            )
        after = upto
        if last:
            return after, True
    return after, False


class Stopped(Exception):
    """A newer reset or another method asks for no more of the build."""


async def delete_dead(t: CopyTurn, *, fill: bool) -> int:
    """Delete the copy's dead rows by key, in batches of at most `DEAD_BATCH_KEYS` keys a
    scope, each read in key order after the batch before's, so no delete names a key
    twice, until none is left or the pass's budget is spent: for a fill every one, each
    delete applied before it returns, so the training after it samples none; at the
    audit, once they pass `DEAD_ROWS_SHARE` of the copy, applied after they answer. The
    rows deleted. The deletes are the writer's own housekeeping of the versions its
    revisions and tombstones replaced, on the journal path `vector_index.ivf_build`."""
    env, kind = t.env, t.kind
    if not fill:
        held = await copy_repo.counts(kind.copy, t.org, t.namespace, model=env.model)
        if held["dead"] <= DEAD_ROWS_SHARE * held["n"]:
            return 0
    deleted = 0
    scopes = ("private", "shared") if kind is FACTS else (kind.scope,)
    for scope in scopes:
        after: tuple[Any, ...] | None = None
        while not env.spent():
            keys = await copy_repo.dead_keys(
                kind.copy, t.org, t.namespace, model=env.model, scope=scope, after=after
            )
            if not keys:
                break
            with governance_journal.not_journalled("vector_index.ivf_build"):
                await copy_repo.delete_dead(
                    kind.copy,
                    t.org,
                    t.namespace,
                    model=env.model,
                    scope=scope,
                    keys=keys,
                    wait=fill,
                )
            deleted += len(keys)
            if len(keys) < copy_repo.DEAD_BATCH_KEYS:
                break
            after = keys[-1]
    if deleted:
        t.log("deleted dead rows", rows=deleted)
    return deleted


async def _fill(t: _Turn) -> str | None:
    """Fill the copy and delete its dead rows; then train, or serve it as one cluster
    below the scan threshold. None once the build went on."""
    d = t.detail
    try:
        cursor, ended = await back_fill(t, str(d.get(_CURSOR) or ""), value=vi.CLUSTERING)
    except Stopped:
        return "waiting"
    d[_CURSOR] = cursor
    if not ended:
        return await t.write(vi.CLUSTERING)
    await delete_dead(t, fill=True)
    if t.env.spent():
        return await t.write(vi.CLUSTERING)
    sizes = await copy_repo.cluster_sizes(t.kind.copy, t.org, t.namespace, model=t.env.model)
    rows = sum(sizes.values())
    d.pop(_CURSOR, None)
    d["rows"] = rows
    if rows < thresholds.scan_rows(_CLASS):
        return await _one_cluster(t)
    d["phase"] = vi.PHASE_TRAIN
    await t.write(vi.CLUSTERING)
    return None


async def _one_cluster(t: _Turn) -> str:
    """Serve the copy as one cluster: its reads scan the scope's copy rows. A generation
    it served is emptied from its `generation` row and deleted once no read routes by
    it."""
    d = t.detail
    if not await t.stamp_start():
        return "waiting"
    generation, _detail = await t.serving()
    if generation:
        await _unserve(t)
    d.pop("phase", None)
    d["reason"] = ONE_CLUSTER
    d[_PRUNE] = max(int(d.get(_NUMBERED) or 0), int(d.get("generation") or 0), generation) + 1
    t.log("ready as one cluster", rows=d.get("rows"))
    return await t.write(vi.READY, vi.READY_AT, vi.AUDITED_AT)


async def _unserve(t: _Turn) -> None:
    """Empty the scope's `generation` row: no read routes by its centroids, and a `ready`
    build's reads scan the scope's copy rows as one cluster."""
    await index_state.write_slot(
        t.kind.spec,
        t.org,
        t.namespace,
        t.kind.generation_slot,
        "",
        detail="{}",
        actor=t.kind.spec.actor,
    )


async def next_generation(t: _Turn) -> int:
    """The number a new generation takes: above every one stored and every one the
    namespace's builds used."""
    latest = await vector_centroids.latest_generation(t.org, t.namespace, _CLASS, t.kind.scope)
    return max(latest, int(t.detail.get(_NUMBERED) or 0), int(t.detail.get("generation") or 0)) + 1


async def _train(t: _Turn) -> str | None:
    """Write a generation of centroids for the copy, trained on a sample of its rows,
    numbered above every cluster id it holds, and go on to `rewrite`; `waiting` when a
    reset stopped it. A sample with no row serves the copy as one cluster. A copy with
    no band takes one first (`take_band`), after the stamp an erasure waits out."""
    env, d, kind = t.env, t.detail, t.kind
    if not await t.stamp_start():
        return "waiting"
    total = int(d.get("rows") or 0)
    g = await next_generation(t)
    d[_NUMBERED] = g
    k, capped = ivf.clusters_for(total, settings.vector_ivf_target_cluster_rows, env.dim)
    sample = await copy_repo.sample_vectors(
        kind.copy,
        t.org,
        t.namespace,
        model=env.model,
        dim=env.dim,
        rows=ivf.sample_rows_for(k),
        of=total,
        seed=g,
    )
    if not len(sample):
        return await _one_cluster(t)
    k = min(k, len(sample))
    deadline = min(env.deadline, time.monotonic() + vi.FILL_SECONDS)
    trained = await asyncio.to_thread(
        ivf.train, sample, k, seed=g, deadline=deadline, stop=pass_context.check_stop
    )
    sizes = await copy_repo.cluster_sizes(kind.copy, t.org, t.namespace, model=env.model)
    first = ivf.next_cid(sizes)
    ids = np.arange(first, first + k, dtype=np.uint32)
    taken = max(1, int(trained.counts.sum()))
    rows = [round(int(c) * total / taken) for c in trained.counts]
    if not await t.stamp_start():
        return "waiting"
    await take_band(t)
    await vector_centroids.write_generation(
        t.org,
        t.namespace,
        _CLASS,
        kind.scope,
        model=env.model,
        generation=g,
        ids=ids,
        matrix=trained.centroids,
        rows=rows,
        seed=g,
    )
    d.update(
        {methods.FILED_IDS: [int(ids[0]), int(ids[-1])], methods.CLUSTERS_CAPPED_BY: capped or ""},
        phase=vi.PHASE_REWRITE,
        generation=g,
        clusters=len(ids) - len(ivf.empty_ids(ids, trained.centroids)),
        sample_rows=len(sample),
    )
    t.log("trained", generation=g, clusters=d["clusters"], sample_rows=len(sample))
    await t.write(vi.CLUSTERING)
    return None


async def take_band(t: _Turn) -> None:
    """Give the namespace's copy a band of its own when it holds none: the lowest free one
    within the part budget (`budget.allocate_band`, which raises when it cannot count
    the parts), or none where the budget leaves no room, the setting that held it named
    in the `band` row beside it, so its rows stay in their shared bucket and its next
    training asks again."""
    if t.band:
        return
    env, kind = t.env, t.kind
    band, held_by = await budget.allocate_band(kind.table_name, held=env.held_bands())
    await index_state.write_slot(
        kind.spec,
        t.org,
        t.namespace,
        kind.band_slot,
        str(band),
        detail=json.dumps({"band_held_by": held_by or ""}),
        actor=kind.spec.actor,
    )
    env.bands[(t.org, t.namespace)] = band
    t.log("asked for a band", band=band, held_by=held_by or "")


async def move_rows(
    t: CopyTurn,
    cents: ivf.Centroids,
    ids: tuple[int, int],
    *,
    value: str,
    read: Callable[[int], Awaitable[list[dict[str, Any]]]] | None = None,
) -> bool | None:
    """Move every copy row outside the id range `ids` in the namespace's band into its
    cluster of `cents` and the band, a batch at a time, each batch stamped first with
    the build row left as `value`: True once none is left, False when the pass's budget
    ran out first, None when a reset stopped it. A batch's rows are inserted again
    under their cluster, but those a stopped turn inserted already, then their former
    rows deleted by key, former cluster and former band, applied before the next batch
    reads: a row of another band in a cluster of the range is moved into the band under
    the same cluster, and its delete leaves the row in the band. `read` gives the next
    batch of a number of rows, the copy's rows outside `ids` in key order by default."""
    env, kind, band = t.env, t.kind, t.band
    size = batch_rows(env.dim)
    while not env.spent():
        if not await t.stamp_start(value):
            return None
        began = time.monotonic()
        if read is not None:
            rows = await read(size)
        else:
            rows = await copy_repo.rewrite_rows(
                kind.copy,
                t.org,
                t.namespace,
                model=env.model,
                dim=env.dim,
                ids=ids,
                band=band,
                rows=size,
            )
        if not rows:
            return True
        keys = [kind.copy.key_of(r) for r in rows]
        held = await copy_repo.held_in_range(
            kind.copy, t.org, t.namespace, model=env.model, ids=ids, band=band, keys=keys
        )
        fresh = [r for r, key in zip(rows, keys, strict=True) if key not in held]
        cids = await asyncio.to_thread(ivf.assign_rows, [r["embedding"] for r in fresh], cents)
        if time.monotonic() > began + INSERT_BY_SECONDS:
            continue  # too late to commit inside the fill limit: read again
        moved = [
            copy_repo.moved_row(kind.copy, r, c, band) for r, c in zip(fresh, cids, strict=True)
        ]
        with governance_journal.not_journalled("vector_index.ivf_build"):
            await copy_repo.insert_moved(kind.copy, moved)
            await copy_repo.delete_moved(
                kind.copy,
                t.org,
                t.namespace,
                model=env.model,
                moved=[
                    (int(r["cid"]), int(r["band"]), key) for r, key in zip(rows, keys, strict=True)
                ],
            )
        t.detail["rewritten"] = int(t.detail.get("rewritten") or 0) + len(rows)
    return False


async def _rewrite(t: _Turn) -> str | None:
    """Move the copy's rows into the generation's clusters, then go on to `verify`."""
    d = t.detail
    g = int(d["generation"])
    cents = await t.centroids(g, d)
    if cents is None:  # deleted by an erasure since it was trained: train again
        d["phase"] = vi.PHASE_TRAIN
        return None
    lo, hi = (int(i) for i in d[methods.FILED_IDS])
    done = await move_rows(t, cents, (lo, hi), value=vi.CLUSTERING)
    if done is None:
        return "waiting"
    if not done:
        return await t.write(vi.CLUSTERING)
    d["phase"] = vi.PHASE_VERIFY
    await t.write(vi.VERIFYING)
    return None


@dataclass(frozen=True)
class Recall:
    """What a recall check settled on: the probes and multiplier it reads with, the
    recall@10 of each leg it scored, and its verdict (`passed`, `failed`, or `spent`
    when the budget ran out first)."""

    probes: int
    multiplier: int
    recall: dict[str, float]
    verdict: str


async def check_recall(t: _Turn, cents: ivf.Centroids, *, spent: Callable[[], bool]) -> Recall:
    """Recall@10 of the clustered read of each leg's sampled stored vectors against an
    exact read of the copy (`recall_reference`), from the probes and multiplier the
    detail holds (the settings' at least), raising the multiplier and then the probes
    below the floor until the clamp would cut them."""
    d = t.detail
    probes = max(settings.vector_ivf_probes, int(d.get("probes") or 0))
    multiplier = max(settings.vector_ivf_codes_multiplier, int(d.get("codes_multiplier") or 0))
    references = await recall_reference(t, cents.generation, spent=spent)
    if references is None:
        return Recall(probes, multiplier, {}, SPENT)
    while True:
        if spent():
            return Recall(probes, multiplier, {}, SPENT)
        recall = await _recall(t, cents, references, probes, multiplier)
        if all(r >= vi.RECALL_FLOOR_METHOD for r in recall.values()):
            return Recall(probes, multiplier, recall, PASSED)
        if multiplier < MAX_CODES_MULTIPLIER:
            multiplier = min(MAX_CODES_MULTIPLIER, multiplier * 2)
        elif widens(cents, probes):
            probes = min(len(cents.ids), probes * 2)
        else:
            return Recall(probes, multiplier, recall, vi.FAILED)


PASSED: Final = "passed"
SPENT: Final = "spent"

# A sampled stored vector of a leg, its key, and the keys of its exact neighbours.
Reference = tuple[str, tuple[Any, ...], list[float], list[tuple[Any, ...]]]


async def recall_reference(
    t: _Turn, seed: int, *, spent: Callable[[], bool]
) -> list[Reference] | None:
    """Each leg's sampled stored vectors, picked under `seed`, with the exact neighbours
    of each. The neighbours read so far are kept in the detail by key
    (`RECALL_REFERENCE`), so a check the pass's budget cut goes on from the first sampled
    vector it holds none for; once every sampled vector has them, the detail keeps those
    alone. At least one exact read a turn once sampled; None when the budget ran out
    first."""
    env, kind = t.env, t.kind
    kept = _kept_reference(t.detail.get(RECALL_REFERENCE))
    if not kept and spent():
        return None
    references: list[Reference] = []
    read = False
    for leg in kind.legs:
        sample = await copy_repo.recall_sample(
            kind.copy,
            t.org,
            t.namespace,
            model=env.model,
            dim=env.dim,
            leg=leg,
            vectors=vi.RECALL_SAMPLE_VECTORS,
            seed=seed,
        )
        for key, vector in sample:
            if key not in kept:
                if read and spent():
                    _keep_reference(t.detail, kept)
                    return None
                kept[key] = await copy_repo.exact_neighbours(
                    kind.copy,
                    t.org,
                    t.namespace,
                    model=env.model,
                    of=key,
                    vector=vector,
                    count=vi.RECALL_NEIGHBOURS,
                )
                read = True
            references.append((leg, key, vector, kept[key]))
    _keep_reference(t.detail, {key: exact for _leg, key, _vector, exact in references})
    return references


def _keep_reference(
    detail: dict[str, Any], kept: Mapping[tuple[Any, ...], Sequence[tuple[Any, ...]]]
) -> None:
    """Keep the exact neighbours `kept` in the detail, as JSON holds them."""
    detail[RECALL_REFERENCE] = [
        [list(key), [list(n) for n in exact]] for key, exact in kept.items()
    ]


def _kept_reference(held: object) -> dict[tuple[Any, ...], list[tuple[Any, ...]]]:
    """The exact neighbours a cut check kept, by sampled key (`recall_reference`); none
    for a detail that holds none, or holds what is not one. A key's values keep their
    JSON types, the ones `Copy.key_of` and `Copy.candidate_key` give."""
    if not isinstance(held, list):
        return {}
    try:
        return {tuple(key): [tuple(n) for n in exact] for key, exact in held}
    except (TypeError, ValueError):
        return {}


async def _recall(
    t: _Turn,
    cents: ivf.Centroids,
    references: Sequence[Reference],
    probes: int,
    multiplier: int,
) -> dict[str, float]:
    """Recall@10 of each leg on the sampled stored vectors: the share of each one's
    exact neighbours that the clustered read a search sends (`ivf.probe_ids`) finds."""
    env, kind = t.env, t.kind
    hits: Counter[str] = Counter()
    wanted: Counter[str] = Counter()
    for leg, key, vector, exact in references:
        cids, _clamped = await asyncio.to_thread(
            ivf.probe_ids, vector, cents, probes, thresholds.scan_rows(_CLASS)
        )
        rows = await copy_repo.candidates(
            kind.copy,
            t.org,
            t.namespace,
            model=env.model,
            vector=vector,
            cids=cids,
            count=vi.CANDIDATE_COUNT,
            multiplier=multiplier,
            seconds=vi.FILL_SECONDS,
            scope=str(key[0]) if kind is FACTS else "",
        )
        own = key[1:5] if kind is FACTS else key[:3]
        found = [k for k in (kind.copy.candidate_key(r) for r in rows) if k != own]
        top = set(found[: vi.RECALL_NEIGHBOURS])
        hits[leg] += len(top & set(exact))
        wanted[leg] += len(exact)
    return {leg: vi.recall(hits[leg], wanted[leg]) for leg in wanted}


def widens(cents: ivf.Centroids, probes: int) -> bool:
    """Whether twice the probes are more clusters the clamp would not cut."""
    empty = set(cents.empty)
    routed = [int(c) for c in cents.ids if int(c) not in empty]
    wider = min(len(routed), probes * 2)
    if wider == min(len(routed), probes):
        return False
    largest = sorted((cents.sizes.get(c, 0) for c in routed), reverse=True)[:wider]
    return cents.sizes.get(0, 0) + sum(largest) <= thresholds.scan_rows(_CLASS)


async def _verify(t: _Turn) -> str:
    """Check the generation's recall and serve it, or fail the build. A check the pass's
    budget cut keeps what it read in the detail and goes on from there."""
    d, env = t.detail, t.env
    g = int(d["generation"])
    sizes = await copy_repo.cluster_sizes(t.kind.copy, t.org, t.namespace, model=env.model)
    cents = await t.centroids(g, {**d, FRESH_ROWS: sizes.get(0, 0)})
    if cents is None:
        d["phase"] = vi.PHASE_TRAIN
        d.pop(RECALL_REFERENCE, None)
        return await t.write(vi.CLUSTERING)
    checked = await check_recall(t, cents, spent=env.spent)
    d.update(probes=checked.probes, codes_multiplier=checked.multiplier)
    if checked.verdict == SPENT:
        return await t.write(vi.VERIFYING)
    d.pop(RECALL_REFERENCE, None)
    d["recall"] = checked.recall
    if checked.verdict == PASSED:
        return await _serve(t, sizes)
    return await _fail(t, vi.RECALL_CHECK_FAILED)


# What a `generation` row records of the build that trained it, beside `fresh_rows`.
SERVED_FACTS: Final = (
    *methods.GENERATION_RETRAIN_KEYS,
    "clusters",
    "sample_rows",
    "probes",
    "codes_multiplier",
    "recall",
)


async def _serve(t: _Turn, sizes: dict[int, int]) -> str:
    """Name the generation in the scope's `generation` row and write the build `ready`,
    or `waiting` when a reset since the check began asks for no more of it."""
    d = t.detail
    if not await t.stamp_start(vi.VERIFYING):
        return "waiting"
    g = int(d["generation"])
    record = {key: d.get(key) for key in SERVED_FACTS}
    record[FRESH_ROWS] = sizes.get(0, 0)
    await index_state.write_slot(
        t.kind.spec,
        t.org,
        t.namespace,
        t.kind.generation_slot,
        methods.generation_value(g, secrets.token_hex(4)),
        detail=json.dumps(record, sort_keys=True),
        stamp=("trained_at",),
        actor=t.kind.spec.actor,
    )
    for key in ("phase", "rewritten", "reason"):
        d.pop(key, None)
    d[_PRUNE] = g
    t.log("serves", generation=g, recall=d.get("recall"), probes=d.get("probes"))
    return await t.write(vi.READY, vi.READY_AT, vi.AUDITED_AT)


async def _fail(t: _Turn, reason: str) -> str:
    """Write the build failed for `reason`, counted under the copy: the scope's reads
    scan the base table until a later build is `ready` (`methods.method_from`)."""
    d = t.detail
    if not await t.stamp_start(vi.VERIFYING):
        return "waiting"
    d[_PRUNE] = int(d["generation"]) + 1
    d.pop("phase", None)
    d["reason"] = reason
    t.log("failed", reason=reason, recall=d.get("recall"), probes=d.get("probes"))
    written = await t.write(vi.FAILED)
    build.record_failed(t.kind.table_name, reason)
    return written


async def _purge(t: _Turn) -> str:
    """A purge request since the build began: empty the scope's `generation` row and
    delete its centroids, which may hold the mean of a vector the request removed; then
    begin the build again, whose fill deletes every dead row, the purged versions' among
    them, before it trains. Reads scan the base table until the build is `ready`
    again."""
    if not await t.stamp_start(t.state.build):
        return "waiting"
    await _unserve(t)
    with governance_journal.not_journalled("vector_index.ivf_build"):
        await vector_centroids.delete_other_generations(
            t.org, t.namespace, _CLASS, t.kind.scope, generation=0
        )
    t.log("begins again for a purge")
    return await _begin(t)


async def _settled(t: _Turn) -> str:
    """A ready or failed build: delete the generations below the one it served, or
    the one it failed, but the serving one, once no read can route by them
    (`_generation_age_ms`); begin a failed build again FAILED_RETRY_SECONDS after its
    last write; keep a ready one (`_upkeep`)."""
    state, d = t.state, t.detail
    if _PRUNE in d and _generation_age_ms(state) >= build.unread_after_ms():
        serving, _detail = await t.serving()
        with governance_journal.not_journalled("vector_index.ivf_build"):
            await vector_centroids.delete_generations_below(
                t.org,
                t.namespace,
                _CLASS,
                t.kind.scope,
                generation=int(d.pop(_PRUNE)),
                keep=serving,
            )
        return await t.write(state.build)
    if state.build == vi.FAILED:
        if state.build_age_ms < FAILED_RETRY_SECONDS * 1000:
            return vi.FAILED
        t.log("begins again after its failure")
        return await _begin(t)
    return await _upkeep(t)


def _generation_age_ms(state: IndexState) -> int:
    """How long ago the build last changed what a read routes by: a ready build stamps
    `ready_at` with that write, and the fresh tier's moves, which rewrite the row each
    batch, leave it as it is; a failed build's row was last written by its failure."""
    if state.build == vi.READY:
        return state.ages_ms.get(vi.READY_AT, state.build_age_ms)
    return state.build_age_ms


async def _upkeep(t: _Turn) -> str:
    """Keep a ready copy: move its fresh tier into the serving generation's clusters once
    it holds a cluster's rows, and at the hourly audit whatever it holds; at the audit,
    copy the heads a write left out, a range at a time from the cursor the passes before
    reached, then once its walk ended, delete the dead rows past their share, begin a
    build for a copy read as one cluster that has grown past the threshold, and stamp
    the audit done."""
    state, env, kind = t.state, t.env, t.kind
    audit_ms = state.ages_ms.get(vi.AUDITED_AT, state.build_age_ms)
    audit = audit_ms >= vi.AUDIT_SECONDS * 1000
    sizes = await copy_repo.cluster_sizes(kind.copy, t.org, t.namespace, model=env.model)
    fresh = sizes.get(0, 0)
    generation, served = await t.serving()
    if generation and (fresh >= settings.vector_ivf_target_cluster_rows or (audit and fresh)):
        cents = await t.centroids(generation, served)
        ids = served.get(methods.FILED_IDS)
        if cents is not None and ids:
            done = await move_rows(t, cents, (int(ids[0]), int(ids[1])), value=vi.READY)
            if done is None:
                return "waiting"
            t.log("moved its fresh tier", rows=fresh)
    if not audit or env.spent():
        return vi.READY
    try:
        cursor, ended = await back_fill(t, str(t.detail.get(_CURSOR) or ""), value=vi.READY)
    except Stopped:
        return "waiting"
    if not ended or env.spent():
        # The next pass still finds the audit due, and walks on from here.
        t.detail[_CURSOR] = cursor
        return await t.write(vi.READY)
    t.detail.pop(_CURSOR, None)
    await delete_dead(t, fill=False)
    held = await copy_repo.cluster_sizes(kind.copy, t.org, t.namespace, model=env.model)
    rows = sum(held.values())
    if not generation and rows >= thresholds.scan_rows(_CLASS):
        t.log("grew past the scan threshold", rows=rows)
        return await _begin(t)
    return await t.write(vi.READY, vi.AUDITED_AT)


def turn_order(state: IndexState) -> tuple[int, int]:
    """Builds under way first, then the settled ones, then the queued oldest first."""
    if state.build in (vi.CLUSTERING, vi.VERIFYING):
        return (0, 0)
    if state.build in (vi.READY, vi.FAILED):
        return (1, 0)
    if state.build == vi.QUEUED:
        return (2, -state.ages_ms.get(vi.QUEUED_AT, 0))
    return (3, 0)


async def sweep(
    kind: Kind,
    states: Sequence[IndexState],
    *,
    bands: dict[tuple[str, str], int],
    deadline: float,
    after: tuple[str, str] = copy_repo.FIRST_NAMESPACE,
) -> tuple[Counter[str], tuple[str, str] | None]:
    """Delete the copy rows and the centroids, and empty the `generation` and `band` rows,
    of every namespace after `after` holding copy rows or a band (`bands`, each
    namespace's band as `read_bands` read it) whose copy no longer reads `ivf` (for
    `loom.memory_ivf` none of its memory scopes reads `ivf`, for `loom.memory_chunk_ivf`
    a scope reads `hnsw` or none reads `ivf`), once every write and every read that took
    the row it replaced has ended, until `deadline` (`time.monotonic()`), the pass's
    budget. A derived shadow's copy is its build's to retire while its target holds a
    `build/memory/derived` row (`shadow_clusters`); one that holds none, of a target
    whose derived `method` row no longer says `ivf`, is swept so, with its target's
    centroids of the scope `derived` (`_clear_shadow`). A namespace cleared leaves
    `bands`. The namespaces cleared (`swept`) and those whose delete failed (`errors`),
    each left for the next sweep, and where a sweep the deadline cut goes on from: the
    last namespace it went past, None once it went through every one. Past the deadline
    already it reads nothing."""
    outcome: Counter[str] = Counter()
    if time.monotonic() > deadline:
        return outcome, after
    hold_ms = max(build.whole_after_ms(), build.unread_after_ms())
    by_ns = {(s.org, s.namespace): s for s in states}
    with_rows = await copy_repo.namespaces(kind.copy, after=after)
    banded = [n for n, band in bands.items() if band and n > after]
    held = sorted({*with_rows, *banded})
    shadows = await _shadow_rows(kind) if any(naming.is_shadow(ns) for _o, ns in held) else {}
    for org, namespace in held:
        shadow = naming.is_shadow(namespace)
        state = by_ns.get((org, namespace))
        if shadow:
            kept = _shadow_kept(org, namespace, shadows, hold_ms)
        else:
            kept = state is not None and (state.method == vi.IVF or state.method_age_ms < hold_ms)
        if kept:
            after = (org, namespace)
            continue
        pass_context.check_stop()
        if time.monotonic() > deadline:
            return outcome, after
        after = (org, namespace)
        try:
            if shadow:
                await _clear_shadow(kind, org, namespace)
            else:
                await _clear(kind, org, namespace, stated=state is not None)
        except Exception as e:  # noqa: BLE001 — one namespace's sweep must not stop the pass
            pass_context.note_failure(e, "memory ivf sweep")
            log.warning(
                "memory ivf sweep: %s/%s keeps its %s rows: %s",
                log_value(org),
                log_value(namespace),
                kind.table_name,
                error_summary(e),
            )
            outcome["errors"] += 1
        else:
            bands.pop((org, namespace), None)
            outcome["swept"] += 1
    return outcome, None


async def _clear(kind: Kind, org: str, namespace: str, *, stated: bool) -> None:
    """Delete the namespace's centroids, empty its `generation` row when it has state rows
    (`stated`), delete its copy rows, then empty its `band` row when it has them. The copy
    rows and the band go last because the sweep finds a namespace by them
    (`copy_repo.namespaces`, `read_bands`): a step that fails leaves them, and the next
    sweep clears the namespace again. The band is free once its partitions hold no
    active part."""

    async def empty(slot: str) -> None:
        if stated:
            await index_state.write_slot(
                kind.spec, org, namespace, slot, "", detail="{}", actor=kind.spec.actor
            )

    with governance_journal.not_journalled("vector_index.ivf_build"):
        await vector_centroids.delete_other_generations(
            org, namespace, _CLASS, kind.scope, generation=0
        )
    await empty(kind.generation_slot)
    with governance_journal.not_journalled("vector_index.ivf_build"):
        await copy_repo.delete_namespace(kind.copy, org, namespace)
    await empty(kind.band_slot)


async def read_bands(kind: Kind) -> dict[tuple[str, str], int]:
    """The band each namespace's `band` row of the copy names, of the deployment, read
    now (`band_of`): one read a pass, for the allocation's held bands, the turns and the
    sweep."""
    rows = await index_state.read_slots(kind.spec, [kind.band_slot])
    return {(str(r["org"]), str(r["namespace"])): band_of(str(r["value"] or "")) for r in rows}


async def _shadow_rows(kind: Kind) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The derived `method` and `build` rows of every target, by (org, target, slot)."""
    rows = await index_state.read_slots(
        kind.spec, [methods.MEMORY_SHADOW_METHOD_SLOT, methods.MEMORY_SHADOW_BUILD_SLOT]
    )
    return {(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows}


def _shadow_kept(
    org: str, shadow: str, rows: Mapping[tuple[str, str, str], Mapping[str, Any]], hold_ms: int
) -> bool:
    """Whether the sweep leaves a derived shadow's copy (`sweep`): its target's derived
    `method` row says `ivf` or was written within `hold_ms`, or its target holds a
    `build/memory/derived` row, whose build retires the copy."""
    target = naming.target_of(shadow)
    method = rows.get((org, target, methods.MEMORY_SHADOW_METHOD_SLOT)) or {}
    built = rows.get((org, target, methods.MEMORY_SHADOW_BUILD_SLOT)) or {}
    young = bool(method) and int(method.get("age_ms") or 0) < hold_ms
    return method.get("value") == vi.IVF or young or bool(built.get("value"))


async def _clear_shadow(kind: Kind, org: str, shadow: str) -> None:
    """Delete a derived shadow's target's centroids of the scope `derived`, then the
    shadow's copy rows, last as `_clear` deletes a namespace's: the sweep finds the
    shadow by them. No state row is written under a shadow's name."""
    with governance_journal.not_journalled("vector_index.ivf_build"):
        await vector_centroids.delete_other_generations(
            org, naming.target_of(shadow), _CLASS, DERIVED_SCOPE, generation=0
        )
        await copy_repo.delete_namespace(kind.copy, org, shadow)


async def run_once(kind: Kind, after: build.AfterPass) -> dict[str, int]:
    """One pass over every namespace whose copy's method is `ivf`, whatever its `build`
    row (a graph's is replaced, and the hourly sweep drops the graph once it is,
    `build.sweep`), over the state, the orgs that take work and the builds in flight its
    plane's pass read (`build.AfterPass`), or of a plane whose scopes build apart over
    the copy states read once one of its scopes reads `ivf` or the sweep is due
    (`index_state.copy_states`), inside that pass's budget, and hourly the
    sweep: none with every index turned off for the deployment, and none while a process
    below the copies' migration is live. Its outcomes are named `ivf.<outcome>`."""
    build.seed_reasons(kind.table_name, _FAIL_REASONS)
    if budget.switched_off():
        return {}
    outcome: Counter[str] = Counter()
    asked = [s for s in after.states if s.method == vi.IVF]
    due = time.monotonic() - _swept.get(kind.copy.table, -SWEEP_SECONDS) >= SWEEP_SECONDS
    if not asked and not due:
        return {}
    set_query_tag(QUERY_TAG)
    _age_ms, below_live = await instances.read_below(get_client(), MEMORY_COPY_MIGRATION)
    if below_live:
        return {f"{_OUTCOME}waiting": len(asked)} if asked else {}
    states = after.states
    if kind.spec.scopes:
        # The plane's states are its scopes' units; the copy's build is the namespace's.
        with own_write_reads():
            states = await index_state.copy_states(kind.spec)
        asked = [s for s in states if s.method == vi.IVF]
    bands = await read_bands(kind)
    if due:
        table = kind.copy.table
        swept, cut = await sweep(
            kind,
            states,
            bands=bands,
            deadline=after.started + build.PASS_BUDGET_SECONDS,
            after=_sweep_after.get(table, copy_repo.FIRST_NAMESPACE),
        )
        outcome.update({f"{_OUTCOME}{k}": n for k, n in swept.items()})
        if cut is None:
            _swept[table] = time.monotonic()
            _sweep_after.pop(table, None)
        else:  # the next pass goes on from there
            _sweep_after[table] = cut
    scopes = [s for s in asked if org_registry.takes_work(s.org, after.refused)]
    if not scopes:
        return dict(outcome)
    embedder = get_embedder()
    env = Pass(
        kind,
        model=embedder.model_name,
        dim=int(embedder.dim),
        flights=await after.flights(),
        started=after.started,
        bands=bands,
    )
    for state in sorted(scopes, key=turn_order):
        try:
            outcome[f"{_OUTCOME}{await turn(state, env)}"] += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their turn
            pass_context.note_failure(e, "memory ivf build")
            log.warning(
                "memory ivf build: %s/%s stays as it is: %s",
                log_value(state.org),
                log_value(state.namespace),
                error_summary(e),
            )
            outcome[f"{_OUTCOME}errors"] += 1
    return dict(outcome)


async def run_facts(after: build.AfterPass) -> dict[str, int]:
    """The memory plane's `ivf` turns (`build.Plane.after_pass`)."""
    return await run_once(FACTS, after)


async def run_chunks(after: build.AfterPass) -> dict[str, int]:
    """The chunk plane's `ivf` turns (`build.Plane.after_pass`)."""
    return await run_once(CHUNKS, after)
