"""The `ivf` of each derived shadow whose target's `method/documents/derived` row says
`ivf`: the shadow's copy rows (`loom.chunk_ivf`, `namespace` the shadow) clustered
within each of their label sets, checked before any read routes by them, and read
within the same key ranges a search of the shadow reads.

No state row is written under a shadow's name (`methods.state_address`): the build's row
is its target's `build/documents/derived` (`methods.SHADOW_BUILD_SLOT`), the generation
a search routes by is named in its `generation/documents/derived` row, and the
centroids are its target's of the scope `derived` (`vector_centroids`), apart from the
shadow's copy fill (`copy/documents/derived`, `shadow_copy`). A label set that holds the
class's scan threshold of rows takes clusters of its own, trained on its own rows, and a
row moves only into a cluster of its own set (`domain.shadow_clusters`); set 0 and every
smaller set are read whole.

One turn per target and pass, after the `ivf` builds and before the upkeep of the
clustered copies (`vector_index_build._after_pass`):

- A build begins once the shadow's copy holds every chunk for the serving model
  (`shadow_copy.filled`), in a slot of the builds in flight, which every index's pass
  counts it in while it is under way (`IndexSpec.side_builds`), or it waits `queued`
  behind the setting whose slots are taken, as a namespace's build does. A shadow that
  serves a generation names none first, and its rows move only once its `generation`
  row has named none for `build.unread_after_ms`, so no read that routes by the
  clusters it served misses a moved row.
- `train`, under the shadow's clusters lease: each clustered set's centroids, by
  mini-batch k-means on a sample of the set's own rows, numbered above every cluster id
  its copy holds, the sets' runs of ids in set order, written whole as one generation.
  A shadow with no set to cluster is `ready` as one cluster (`one_cluster`).
- `rewrite`, under the lease: the rows of each clustered set that no cluster of its run
  holds move into their nearest one, a batch at a time in key order within the set,
  which is a key range of the copy, as the documents build moves a namespace's
  (`vector_ivf_maintenance.rewrite_batch`); no row of a set read whole is read. Then
  each centroid moves to the mean of the rows its id holds
  (`vector_ivf_build.of_members`), as a new generation with the same ids.
- `verify`, once ClickHouse applied every delete of the rewrite: recall@10 of the
  clustered read of a sample of each clustered set's rows against an exact scan of the
  rows the label predicate gives a reader of that set (set 0 and the set), raising the
  probes until `vi.RECALL_FLOOR_METHOD` while they widen the read of some set short of
  the clamp (`check_recall`). The sample and the exact neighbours scanned so far are
  kept in the build row, so a check the pass's budget cuts goes on in the next pass.
  Then the `generation` row names the generation and the build is `ready`; below the
  floor it is `failed`, counted for `LoomVectorBuildFailed` under the copy, the shadow
  read whole, and it begins again `vector_ivf_build.FAILED_RETRY_SECONDS` later. A
  build that waits on the deletes of its rewrite fails as the documents build does once
  it has waited `vector_ivf_build.DELETES_WAIT_SECONDS`.
- A ready shadow whose `generation` row an erasure emptied, or which serves a
  generation the store lost, begins again; one whose `recentre` row records clusters a
  delete outside the lease took rows from has every centroid moved to the mean of its
  rows left (`_recentre`); an hourly look begins it again once a set not clustered
  reaches the threshold or a clustered set's fresh tier outgrows its clusters or costs
  a read probes the clamp kept for the set's recall check (no assignment drains a
  shadow's fresh tier), and else counts each set's fresh tier again into the build row
  (`fresh_rows`). The generations below the serving one are deleted once no read can
  route by them.
- A target whose method is not `ivf` any more has its shadow's generation named in no
  row, then, once no read routes by it, every row of the shadow a cluster id holds moved
  back into the fresh tier, and once those deletes are applied every centroid of the
  scope deleted and its build row emptied (`_retire`).

An erasure that reaches the shadow's copy rows drops its clusters under the lease
(`vector_ivf_maintenance.drop_shadow_clusters`), and the build's next hold finds its
generation gone (`vector_ivf_build.GenerationGone`) and trains again. Each batch that
moves copy rows and each write of centroids first stamps its start on the build row
(`vi.FILL_STARTED_AT`), under the lease, so no stamp is newer than the erasure's take of
it: the erasure waits out the newest before it drops or deletes anything, and a
statement a stopped pass left in flight past the lease's release has ended by then.
Nothing runs while a process below `vector_copy.SHADOW_CLUSTERS_MIGRATION` is live,
whose erasure deletes a shadow's copy rows and leaves its centroids, or with every index
turned off for the deployment. Outcomes are named `shadow_ivf.<outcome>`; the deletes
run on the journal path `vector_index.ivf_build`, which records none.

A search routes a reader's label sets in a shadow by the generation its target's
`generation` row names (`routed`): within each clustered set the reader holds, the set's
fresh tier, its emptied clusters and the clusters nearest the query
(`domain.shadow_clusters.ranges`); every other set whole. With no generation, an unread
row or centroids, a filter, or brute force, the sets are read whole.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import secrets
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import numpy as np

from server.core import governance_journal, instances, naming, org_registry
from server.core.background import gather_or_cancel
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import budget, build, ivf, methods, thresholds, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.core.vectors.index.domain import IndexState
from server.core.vectors.index.router_cache import (
    ROUTER_CACHE_SECONDS,
    RouterCache,
    loaded_weight,
)
from server.embedding import get_embedder
from server.knowledge.app import shadow_copy, vector_ivf_build, vector_ivf_maintenance
from server.knowledge.app.vector_ivf_build import (
    CURSOR,
    NUMBERED,
    PASSED,
    PRUNE,
    RECALL_REFERENCE,
    SPENT,
    WAITING,
    GenerationGone,
)
from server.knowledge.domain import shadow_clusters as domain
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_recentre
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.shadow_ivf"
_CLASS: Final = "documents"
# The target's rows a pass reads once for every turn.
SLOTS: Final = (
    methods.SHADOW_METHOD_SLOT,
    methods.SHADOW_BUILD_SLOT,
    methods.SHADOW_GENERATION_SLOT,
    methods.SHADOW_RECENTRE_SLOT,
)
_TIMES: Final = (vi.STARTED_AT, vi.READY_AT, vi.QUEUED_AT, vi.FILL_STARTED_AT)
# The key of a `generation` and a `build` row's detail that holds each clustered set's
# fresh tier, as [set id, rows] pairs, which a read clamps its probes by (`fresh_rows`).
FRESH: Final = "fresh_rows"
# The key of a recall check's kept reference (`RECALL_REFERENCE`) that holds the set of
# each sampled key.
_SAMPLED_SETS: Final = "sets"


@dataclass
class Pass:
    """What one pass read once, for every target's turn."""

    model: str
    dim: int
    # The rows of `SLOTS` of the deployment, by (org, target, slot).
    slots: dict[tuple[str, str, str], dict[str, Any]]
    # The targets' build states, for their pending resets.
    states: Mapping[tuple[str, str], IndexState]
    started: float
    # The builds in flight of every index, those under way of the shadows among them
    # (`build.AfterPass.flights`): a shadow's build takes a slot as a unit's does.
    flights: budget.Flights = field(default_factory=budget.Flights)

    @property
    def deadline(self) -> float:
        """When the pass's budget is used up, but for the upkeep's end, as the documents
        build's (`vector_ivf_build.Pass.deadline`)."""
        return self.started + build.PASS_BUDGET_SECONDS - vector_ivf_maintenance.UPKEEP_SECONDS

    def spent(self) -> bool:
        """Whether the pass's budget is used up; raises when the pass was stopped."""
        pass_context.check_stop()
        return time.monotonic() > self.deadline

    def row(self, org: str, target: str, slot: str) -> dict[str, Any]:
        return self.slots.get((org, target, slot)) or {}


class _Turn:
    """One target's turn: the build row's `detail` it is changing."""

    def __init__(self, env: Pass, org: str, target: str) -> None:
        self.env, self.org, self.target = env, org, target
        self.shadow = naming.shadow_of(target)
        row = env.row(org, target, methods.SHADOW_BUILD_SLOT)
        self.build = str(row.get("value") or "")
        self.build_age_ms = int(row.get("age_ms") or 0)
        self.detail: dict[str, Any] = {
            k: v for k, v in dict(row.get("detail") or {}).items() if k not in _TIMES
        }

    @property
    def method(self) -> str:
        return str(
            self.env.row(self.org, self.target, methods.SHADOW_METHOD_SLOT).get("value") or ""
        )

    @property
    def serving(self) -> int:
        """The generation the `generation` row named when the pass read it; 0 with none."""
        held = self.env.row(self.org, self.target, methods.SHADOW_GENERATION_SLOT)
        return methods.generation_of(str(held.get("value") or ""))

    @property
    def runs(self) -> list[domain.SetRun]:
        return domain.runs_of(self.detail.get(domain.SETS))

    def unread(self) -> bool:
        """Whether no read can route by a generation the `generation` row named before:
        it names none, and has named none for `build.unread_after_ms`, or there is no
        such row."""
        held = self.env.row(self.org, self.target, methods.SHADOW_GENERATION_SLOT)
        if not held:
            return True
        return not held.get("value") and int(held.get("age_ms") or 0) >= build.unread_after_ms()

    async def write(self, value: str, *stamp: str) -> str:
        """Write the build row; `value` back. A stopped pass writes none."""
        pass_context.check_stop()
        await index_state.write_slot(
            DOCUMENT_INDEX,
            self.org,
            self.target,
            methods.SHADOW_BUILD_SLOT,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=_TIMES,
            stamp=stamp,
            actor=DOCUMENT_INDEX.actor,
        )
        self.build, self.build_age_ms = value, 0
        return value

    async def stamp(self) -> None:
        """Stamp a start on the build row, left as it is, which an erasure that takes the
        lease next waits out before it drops or deletes anything
        (`vector_ivf_maintenance.drop_shadow_clusters`): every batch that moves copy rows
        and every write of centroids begins so, under the lease, and ends inside the fill
        limit, as the documents build's do. A pass stopped or timed out under the lease
        may leave its statement in flight after the lease is released."""
        await self.write(self.build, vi.FILL_STARTED_AT)

    async def stamp_start(self) -> bool:
        """`stamp`, then whether the target's method row says `ivf` now."""
        await self.stamp()
        return await self.still_asked()

    async def set_sizes(self) -> tuple[dict[int, dict[int, int]], dict[int, int]]:
        """The shadow's copy rows of the serving model by label set, then by cluster
        (`copy_repo.set_sizes`), and each set's rows of every cluster."""
        sizes = await copy_repo.set_sizes(self.org, self.shadow, model=self.env.model)
        return sizes, domain.rows_by_set(sizes)

    def reset_detail(self) -> dict[str, Any]:
        """The detail of a build that begins: numbered above every generation the
        shadow's builds used, so it trains on a new sample."""
        return {
            "method": vi.IVF,
            "model": self.env.model,
            "phase": vi.PHASE_TRAIN,
            **vector_ivf_build.numbered(self.detail),
        }

    async def next_generation(self) -> int:
        """The number the build's next generation takes: above every one stored of the
        scope and every one its builds used."""
        return await vector_ivf_build.next_generation(
            self.org, self.target, int(self.detail.get(NUMBERED) or 0), scope=DERIVED_SCOPE
        )

    async def still_asked(self) -> bool:
        """Whether the target's method row says `ivf` now, read with sequential
        consistency: a set may have moved it since the pass read it."""
        with own_write_reads():
            rows = await index_state.read_slots(
                DOCUMENT_INDEX, [methods.SHADOW_METHOD_SLOT], org=self.org, namespace=self.target
            )
        return bool(rows) and rows[0]["value"] == vi.IVF

    async def still_stored(self) -> None:
        """GenerationGone when an erasure deleted the build's generation since the turn
        read it; under the clusters lease none can until it is released."""
        g = int(self.detail["generation"])
        if not await vector_centroids.has_generation(
            self.org, self.target, _CLASS, DERIVED_SCOPE, g
        ):
            raise GenerationGone(f"generation {g} of the shadow's build is gone")

    async def unserve(self) -> None:
        """Name no generation in the `generation` row: reads take the shadow's sets
        whole once the state they read is that row's."""
        await index_state.write_slot(
            DOCUMENT_INDEX,
            self.org,
            self.target,
            methods.SHADOW_GENERATION_SLOT,
            "",
            detail="{}",
            actor=DOCUMENT_INDEX.actor,
        )
        self.env.slots[(self.org, self.target, methods.SHADOW_GENERATION_SLOT)] = {
            "value": "",
            "detail": {},
            "age_ms": 0,
        }

    def log(self, what: str, **facts: Any) -> None:
        log.info(
            "shadow ivf build %s/%s %s %s",
            log_value(self.org),
            log_value(self.target),
            what,
            " ".join(f"{k}={log_value(v)}" for k, v in facts.items()),
        )


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """One pass over every target whose shadow's method is `ivf`, or whose shadow's build
    or generation row is left from one, for the orgs that take work, inside the budget of
    the worker's pass (module docstring); none while the orgs that take work are unread."""
    if after.refused is None or budget.switched_off():
        return {}
    set_query_tag(QUERY_TAG)
    rows = await index_state.read_slots(DOCUMENT_INDEX, list(SLOTS))
    held = {(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows}
    targets = sorted({(org, target) for org, target, _slot in held})
    due = [
        (org, target)
        for org, target in targets
        if _asked(held, org, target) and org_registry.takes_work(org, after.refused)
    ]
    due.sort(key=lambda ot: _turn_order(held.get((*ot, methods.SHADOW_BUILD_SLOT)) or {}))
    if not due:
        return {}
    _age_ms, below_live = await instances.read_below(
        get_client(), vector_copy.SHADOW_CLUSTERS_MIGRATION
    )
    if below_live:
        return {"shadow_ivf.waiting": len(due)}
    embedder = get_embedder()
    env = Pass(
        model=embedder.model_name,
        dim=int(embedder.dim),
        slots=held,
        states={(s.org, s.namespace): s for s in after.states},
        started=after.started,
        flights=await after.flights(),
    )
    outcome: Counter[str] = Counter()
    for org, target in due:
        if env.spent():
            outcome["shadow_ivf.deferred"] += 1
            continue
        try:
            outcome[f"shadow_ivf.{await turn(env, org, target)}"] += 1
        except Exception as e:  # noqa: BLE001 — one shadow's failure must not cost the others their turn
            pass_context.note_failure(e, "shadow ivf build")
            log.warning(
                "shadow ivf build: %s/%s stays as it is: %s",
                log_value(org),
                log_value(target),
                error_summary(e),
            )
            outcome["shadow_ivf.errors"] += 1
    return dict(outcome)


def _asked(held: Mapping[tuple[str, str, str], Mapping[str, Any]], org: str, target: str) -> bool:
    """Whether the target takes a turn: its shadow's method is `ivf`, or a build or
    generation row of one is left to retire."""
    method, built, named = (
        str((held.get((org, target, slot)) or {}).get("value") or "")
        for slot in (
            methods.SHADOW_METHOD_SLOT,
            methods.SHADOW_BUILD_SLOT,
            methods.SHADOW_GENERATION_SLOT,
        )
    )
    return method == vi.IVF or bool(built or named)


def _turn_order(row: Mapping[str, Any]) -> tuple[int, int]:
    """Builds under way first, then the settled ones, then the queued oldest first, as
    the documents build takes its turns: a build that holds a slot goes on before one
    that waits for it. A queued build's age is its wait's (`vi.QUEUED_AT`), which a
    write of a changed wait keeps (`_queue`), not the row's, which that write restarts."""
    value = str(row.get("value") or "")
    if budget.clusters_in_flight(value):
        return (0, 0)
    if value in (vi.READY, vi.FAILED):
        return (1, 0)
    if value == vi.QUEUED:
        queued_ms = vi.stamp_ms((row.get("detail") or {}).get(vi.QUEUED_AT))
        return (2, sys.maxsize if queued_ms is None else queued_ms)
    return (3, 0)


async def turn(env: Pass, org: str, target: str) -> str:
    """One target's turn: what it left the build as, or `waiting` when it wrote nothing
    for a reset of the target that is pending."""
    state = env.states.get((org, target))
    if state is not None and state.reset_pending:
        return "waiting"
    t = _Turn(env, org, target)
    if t.method != vi.IVF:
        return await _retire(t)
    d = t.detail
    current = d.get("method") == vi.IVF and d.get("model") == env.model
    if not current or t.build in ("", vi.QUEUED):
        return await _begin(t)
    if t.build in (vi.READY, vi.FAILED):
        return await _settled(t)
    return await _advance(t)


async def _begin(t: _Turn) -> str:
    """Begin the build once the shadow's copy is filled for the serving model, numbered
    above every generation its builds used, in a slot of the builds in flight, or wait
    `queued` behind the setting whose slots are taken (`_queue`); a build under way,
    begun again, keeps the slot it holds. A shadow that serves names none first."""
    env = t.env
    values = await index_state.slot_values(DOCUMENT_INDEX, t.org)
    if not await shadow_copy.filled(t.org, values, [t.target], model=env.model):
        return "unfilled"
    if not budget.clusters_in_flight(t.build):
        if wait := env.flights.wait(t.org):
            return await _queue(t, wait)
        env.flights.take(t.org)
    if t.serving:
        await t.unserve()
    t.detail = t.reset_detail()
    t.log("begins")
    await t.write(vi.CLUSTERING, vi.STARTED_AT)
    return await _advance(t)


async def _queue(t: _Turn, wait: str) -> str:
    """Wait `queued` behind the setting `wait` names, as the documents build does: the
    row is written when the wait begins or its setting changes, carrying the generation
    numbers the shadow's builds used; a generation the shadow serves goes on serving."""
    if t.build == vi.QUEUED and t.detail.get(vi.LIMIT) == wait:
        return vi.QUEUED
    stamp = () if t.build == vi.QUEUED else (vi.QUEUED_AT,)
    t.detail = {"method": vi.IVF, vi.LIMIT: wait, **vector_ivf_build.numbered(t.detail)}
    return await t.write(vi.QUEUED, *stamp)


async def _advance(t: _Turn) -> str:
    """Run the build's phases in order until one waits for a later pass. A build whose
    generation an erasure deleted trains again."""
    try:
        return await _phases(t)
    except GenerationGone:
        t.detail = t.reset_detail()
        t.log("begins again: its generation was deleted")
        return await t.write(vi.CLUSTERING, vi.STARTED_AT)


async def _phases(t: _Turn) -> str:
    while True:
        match t.detail.get("phase"):
            case vi.PHASE_TRAIN:
                if (
                    not t.unread()
                    or t.env.deadline - time.monotonic() < vector_ivf_build.TRAIN_SECONDS
                ):
                    return vi.CLUSTERING
                done = await _train(t)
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


# --- train ---


@dataclass(frozen=True)
class Trained:
    """A generation of every clustered set's centroids, not yet written: the ids of its
    runs in order, a row of `matrix` each, and each cluster's rows estimated from its
    set's sample."""

    runs: list[domain.SetRun]
    ids: np.ndarray
    matrix: np.ndarray
    rows: list[int]
    sample_rows: int


async def _train(t: _Turn) -> str | None:
    """Train and write the build's generation and go on to `rewrite`, under the shadow's
    clusters lease; `clustering`, with nothing written, while another holder keeps it.
    A shadow with no set to cluster is `ready` as one cluster. The write of the
    generation stamps its start first (`_Turn.stamp_start`)."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine:
            return vi.CLUSTERING
        if not await t.still_asked():
            return "waiting"
        env, d = t.env, t.detail
        sizes, rows = await t.set_sizes()
        present = {cid for by in sizes.values() for cid in by}
        g = await t.next_generation()
        planned = domain.plan(
            rows,
            min_rows=thresholds.scan_rows(_CLASS),
            target_rows=settings.vector_ivf_target_cluster_rows,
            dim=env.dim,
            first=ivf.next_cid(present),
        )
        began = time.monotonic()
        trained = await train_sets(
            t.org,
            t.shadow,
            planned,
            rows,
            model=env.model,
            dim=env.dim,
            generation=g,
            deadline=min(env.deadline, began + copy_repo.FILL_SECONDS),
        )
        d.update(rows=sum(rows.values()), **{NUMBERED: g})
        if trained is None:
            d.pop("phase", None)
            # `g` is above every generation stored: those a shadow served before its
            # rebuild are deleted once no read can route by them.
            d.update(reason=vector_ivf_build.ONE_CLUSTER, **{PRUNE: g})
            t.log("ready as one cluster", rows=d["rows"])
            return await t.write(vi.READY, vi.READY_AT)
        if not await t.stamp_start():
            return "waiting"
        await vector_centroids.write_generation(
            t.org,
            t.target,
            _CLASS,
            DERIVED_SCOPE,
            model=env.model,
            generation=g,
            ids=trained.ids,
            matrix=trained.matrix,
            rows=trained.rows,
            seed=g,
        )
        d.update(
            phase=vi.PHASE_REWRITE,
            generation=g,
            clusters=len(trained.ids),
            sample_rows=trained.sample_rows,
            **{domain.SETS: domain.detail_of(trained.runs)},
        )
        t.log(
            "trained",
            generation=g,
            sets=len(trained.runs),
            clusters=len(trained.ids),
            seconds=round(time.monotonic() - began, 1),
        )
        await t.write(vi.CLUSTERING)
        return None


async def train_sets(
    org: str,
    shadow: str,
    planned: Sequence[domain.SetRun],
    rows: Mapping[int, int],
    *,
    model: str,
    dim: int,
    generation: int,
    deadline: float,
) -> Trained | None:
    """The centroids of each planned set, trained by mini-batch k-means on a sample of
    the set's own rows drawn under `generation`, each set's share of the time left before
    `deadline`; the sets' runs of ids laid again from the first planned id, as many as
    each set's sample took. None when no set's sample gave two clusters."""
    if not planned:
        return None
    at = planned[0].first
    runs: list[domain.SetRun] = []
    matrices: list[np.ndarray] = []
    counts: list[int] = []
    sampled = 0
    for i, run in enumerate(planned):
        sample = await copy_repo.sample_set(
            org,
            shadow,
            model=model,
            dim=dim,
            set_id=run.set_id,
            rows=ivf.sample_rows_for(run.clusters),
            of=rows[run.set_id],
            seed=generation,
        )
        k = min(run.clusters, len(sample))
        if k < 2:
            continue
        now = time.monotonic()
        share = now + max(0.0, deadline - now) / (len(planned) - i)
        result = await asyncio.to_thread(
            ivf.train, sample, k, seed=generation, deadline=share, stop=pass_context.check_stop
        )
        taken = max(1, int(result.counts.sum()))
        runs.append(domain.SetRun(run.set_id, at, at + k - 1))
        matrices.append(result.centroids)
        counts += [round(int(c) * rows[run.set_id] / taken) for c in result.counts]
        sampled += len(sample)
        at += k
    if not runs:
        return None
    ids = np.arange(runs[0].first, at, dtype=np.uint32)
    return Trained(runs, ids, np.vstack(matrices), counts, sampled)


# --- rewrite ---


async def _rewrite(t: _Turn) -> str | None:
    """Move the rows of each clustered set that no cluster of its run holds into their
    nearest one, a batch at a time along the cursor, under the shadow's clusters lease;
    None once none is left and the build went on to `verify`. Each set is read as a key
    range of its own (`copy_repo.rewrite_rows(within_set=True)`), in set order, so no
    row of a set read whole is read. Each batch stamps its start and reads the method
    row first (`_Turn.stamp_start`). The moved rows' deletes, the cursor and the batches
    that wait for unapplied deletes are the documents build's
    (`vector_ivf_build.rewrite_in_batches`). Then every centroid moves to the mean of
    the rows its id holds (`_to_members`)."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine:
            return vi.CLUSTERING
        await t.still_stored()
        return await _rewrite_held(t)


async def _rewrite_held(t: _Turn) -> str | None:
    env, d = t.env, t.detail
    runs = t.runs
    cents = await _generation(t, int(d["generation"]), runs)
    if any(run.set_id not in cents for run in runs):
        raise GenerationGone(f"generation {d['generation']} holds no cluster of a set")
    rows_wanted = vector_ivf_build.batch_rows(env.dim)

    async def read(after: copy_repo.RewriteKey) -> vector_ivf_build.Batch:
        """The next batch of the set `after` is in, else of the first set after it that
        holds rows to move, each set read within its own key range and moved into its
        own run."""
        for run in runs:
            if run.set_id < after[0]:
                continue
            if run.set_id > after[0]:
                after = (run.set_id, 0, "", 0, 0)
            ids = (run.first, run.last)
            rows = await copy_repo.rewrite_rows(
                t.org,
                t.shadow,
                model=env.model,
                ids=ids,
                after=after,
                rows=rows_wanted,
                within_set=True,
            )
            if rows:
                return vector_ivf_build.Batch(rows, cents[run.set_id], ids)
        return vector_ivf_build.Batch([])

    ended = await vector_ivf_build.rewrite_in_batches(
        t.org,
        t.shadow,
        read,
        model=env.model,
        detail=d,
        after=_cursor(d.get(CURSOR), runs),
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
    await _to_members(t, runs)
    d.pop(CURSOR, None)
    d["phase"] = vi.PHASE_VERIFY
    await t.write(vi.VERIFYING)
    return None


def _cursor(held: object, runs: Sequence[domain.SetRun]) -> copy_repo.RewriteKey:
    """Where the rewrite goes on: the key (set, cluster, address, chunk, version) the
    build row holds, within a clustered set; else the start of the first set."""
    if isinstance(held, list) and len(held) == 5 and int(held[0]) in {r.set_id for r in runs}:
        s, c, u, i, v = held
        return (int(s), int(c), str(u), int(i), int(v))
    return (runs[0].set_id, 0, "", 0, 0)


async def _waits(t: _Turn, unapplied: int, value: str) -> str:
    """The build, as `value`, waits for ClickHouse to apply `unapplied` deletes of the
    rows its rewrite moved, as the documents build does (`vector_ivf_build._waits`): the
    count goes into its detail once, when the wait begins, so the row's age is the
    wait's, and the build fails once it has waited `DELETES_WAIT_SECONDS`."""
    if WAITING not in t.detail:
        t.detail[WAITING] = unapplied
        t.log("waits for its deletes", unapplied=unapplied)
        return await t.write(value)
    if t.build_age_ms >= vector_ivf_build.DELETES_WAIT_SECONDS * 1000:
        return await _fail(t, vi.DELETES_UNAPPLIED)
    return value


async def _generation(
    t: _Turn,
    generation: int,
    runs: Sequence[domain.SetRun],
    *,
    fresh: Mapping[int, int] | None = None,
) -> dict[int, ivf.Centroids]:
    """Each clustered set's centroids of `generation`, read with sequential consistency:
    the build may have written it in this same turn. GenerationGone with none."""
    with own_write_reads():
        held = await vector_centroids.read_generation(
            t.org, t.target, _CLASS, DERIVED_SCOPE, model=t.env.model, generation=generation
        )
    if held is None:
        raise GenerationGone(f"generation {generation} of the shadow's build is gone")
    return domain.by_set(generation, held.ids, held.matrix, held.rows, runs, fresh=fresh)


async def _members_generation(t: _Turn, runs: Sequence[domain.SetRun]) -> int:
    """Write a new generation of the target's scope `derived` with the ids of `runs`,
    each centroid at the mean of the rows its id holds (`vector_ivf_build.of_members`):
    no centroid is computed from a row its id does not hold, and an id that holds none
    is emptied. The write stamps its start first (`_Turn.stamp`). Its number."""
    env = t.env
    g = await t.next_generation()
    ids = np.concatenate([np.arange(r.first, r.last + 1, dtype=np.uint32) for r in runs])
    members = await vector_ivf_build.of_members(
        t.org, t.shadow, model=env.model, dim=env.dim, ids=ids, capped="", seed=g
    )
    await t.stamp()
    await vector_centroids.write_generation(
        t.org,
        t.target,
        _CLASS,
        DERIVED_SCOPE,
        model=env.model,
        generation=g,
        ids=members.ids,
        matrix=members.matrix,
        rows=members.rows,
        seed=g,
    )
    return g


async def _to_members(t: _Turn, runs: Sequence[domain.SetRun]) -> None:
    """Make the build's generation a new one with the same ids, each centroid at the
    mean of the rows its id holds now that every row of a clustered set has one: the
    one the build checks and serves."""
    g = await _members_generation(t, runs)
    t.detail.update(generation=g, **{NUMBERED: g})
    t.log("moved its centroids to the means of their rows", generation=g)


# --- verify ---


@dataclass(frozen=True)
class Recall:
    """What a recall check settled on: the probes it reads with, the recall@10 it
    measured last (None before the first) and its verdict: `passed`, `failed`, or
    `spent` when the budget ran out first."""

    probes: int
    recall: float | None = None
    verdict: str = SPENT


def _reader_of(shadow: str, set_id: int) -> list[tuple[str, int]]:
    """The key ranges the label predicate gives a reader of `set_id` alone: set 0 and
    the set."""
    return [(shadow, 0), (shadow, set_id)]


# A recall check's sampled stored vector: its label set, its key and the vector.
Sampled = tuple[int, copy_repo.Key, list[float]]


async def check_recall(
    org: str,
    shadow: str,
    clusters: domain.ShadowClusters,
    runs: Sequence[domain.SetRun],
    rows: Mapping[int, int],
    *,
    model: str,
    detail: dict[str, Any],
    spent: Callable[[], bool],
) -> Recall:
    """Recall@10 of the clustered read of the sampled stored vectors of each clustered
    set (`recall_reference`) against the exact neighbours of each among the rows the
    label predicate gives a reader of that set alone. The clustered read is a search's
    (`domain.ranges`): set 0 whole, the set's fresh tier, its emptied clusters and its
    probed clusters nearest the vector, clamped, codes first, from the probes `detail`
    holds (the setting's at least). Below the floor (`vi.RECALL_FLOOR_METHOD`) the
    probes double while they widen the read of some set, short of the clamp
    (`vector_ivf_build.widens`), and only the samples of the sets they widen are read
    again; `spent()` ends the check `spent`, and the reference kept in `detail` goes on
    in the next."""
    probes = max(settings.vector_ivf_probes, int(detail.get("probes") or 0))
    reference = await recall_reference(
        org, shadow, runs, rows, model=model, detail=detail, seed=clusters.generation, spent=spent
    )
    if reference is None:
        return Recall(probes)
    sample, exact = reference
    scan_rows = thresholds.scan_rows(_CLASS)
    held = {shadow: clusters}
    # Each sampled vector's exact neighbours found and wanted, at its set's widest read.
    found = [(0, 0)] * len(sample)
    widened = {set_id for set_id, _own, _vector in sample}
    recall: float | None = None
    while True:
        if spent():
            return Recall(probes, recall)
        for i, ((set_id, own, vector), near) in enumerate(zip(sample, exact, strict=True)):
            if set_id not in widened:
                continue
            whole, probed = domain.ranges(
                _reader_of(shadow, set_id), held, vector, probes=probes, scan_rows=scan_rows
            )
            read = await copy_repo.shadow_nearest(
                org,
                shadow,
                model=model,
                vector=vector,
                count=vi.CANDIDATE_COUNT,
                pairs=whole,
                clusters=probed,
            )
            found[i] = vi.neighbours_found(vector_ivf_build.neighbours_of(read, own), near)
        recall = vi.recall(sum(got for got, _of in found), sum(of for _got, of in found))
        if recall >= vi.RECALL_FLOOR_METHOD:
            return Recall(probes, recall, PASSED)
        widened = {
            s
            for s in widened
            if (cents := clusters.by_set.get(s)) is not None
            and vector_ivf_build.widens(cents, probes)
        }
        if not widened:
            return Recall(probes, recall, vi.FAILED)
        probes *= 2


async def recall_reference(
    org: str,
    shadow: str,
    runs: Sequence[domain.SetRun],
    rows: Mapping[int, int],
    *,
    model: str,
    detail: dict[str, Any],
    seed: int,
    spent: Callable[[], bool],
) -> tuple[list[Sampled], list[dict[copy_repo.Key, float]]] | None:
    """A recall check's sampled stored vectors of each clustered set
    (`domain.sample_shares` of `vi.RECALL_SAMPLE_VECTORS`, by the sets' `rows`), drawn
    under `seed`, and the exact neighbours of each at full precision among set 0 and its
    set. As the documents build's (`vector_ivf_build.recall_reference`), the keys and
    the neighbours scanned so far are kept in `detail` (`RECALL_REFERENCE`), so a check
    the pass's budget cut goes on with them while the copy still holds every sampled row
    live and shown in its set; else it samples again. At least one exact scan a turn once
    sampled; None until every one is scanned."""
    held = detail.get(RECALL_REFERENCE)
    keys, exact = vector_ivf_build.kept_reference(held)
    sets = (held or {}).get(_SAMPLED_SETS) if isinstance(held, dict) else None
    sample: list[Sampled] = []
    if keys and isinstance(sets, list) and len(sets) == len(keys):
        wanted = [(int(s), *key) for s, key in zip(sets, keys, strict=True)]
        vectors = await copy_repo.set_recall_vectors(org, shadow, model=model, keys=wanted)
        sample = [(k[0], (k[1], k[2], k[3]), vectors[k]) for k in wanted if k in vectors]
    if not keys or len(sample) != len(keys):
        if spent():
            return None
        sample = []
        for set_id, n in domain.sample_shares(runs, rows, vi.RECALL_SAMPLE_VECTORS).items():
            picked = await copy_repo.set_recall_sample(
                org, shadow, model=model, set_id=set_id, vectors=n, of=rows[set_id], seed=seed
            )
            sample += [(set_id, key, vector) for key, vector in picked]
        exact = []
    for done, (set_id, own, vector) in enumerate(sample[len(exact) :]):
        if done and spent():
            break
        found = await copy_repo.shadow_nearest(
            org,
            shadow,
            model=model,
            vector=vector,
            count=vi.RECALL_NEIGHBOURS + 1,
            pairs=_reader_of(shadow, set_id),
            exact=True,
        )
        exact.append(vector_ivf_build.neighbours_of(found, own))
    detail[RECALL_REFERENCE] = {
        **vector_ivf_build.reference_detail([key for _s, key, _v in sample], exact),
        _SAMPLED_SETS: [set_id for set_id, _k, _v in sample],
    }
    return (sample, exact) if len(exact) == len(sample) else None


async def _verify(t: _Turn) -> str:
    """Check the generation's recall (`check_recall`) once ClickHouse applied every
    delete of the rewrite, which until then reads a moved row twice, then serve it or
    fail the build under the shadow's clusters lease. A check the pass's budget cut
    keeps what it found in the detail and goes on from there in a later pass."""
    env, d = t.env, t.detail
    unapplied = await copy_repo.rewrites_unapplied(t.org, t.shadow)
    if unapplied:
        return await _waits(t, unapplied, vi.VERIFYING)
    d.pop(WAITING, None)
    g, runs = int(d["generation"]), t.runs
    sizes, rows = await t.set_sizes()
    fresh = {r.set_id: (sizes.get(r.set_id) or {}).get(0, 0) for r in runs}
    clusters = domain.ShadowClusters(g, await _generation(t, g, runs, fresh=fresh))
    checked = await check_recall(
        t.org, t.shadow, clusters, runs, rows, model=env.model, detail=d, spent=env.spent
    )
    d["probes"] = checked.probes
    if checked.recall is not None:
        d["recall"] = checked.recall
    if checked.verdict == SPENT:
        return await t.write(vi.VERIFYING)
    async with vector_ivf_maintenance.clusters_lease(
        t.org, t.shadow, wait_s=vector_ivf_maintenance.SERVE_WAIT_SECONDS
    ) as mine:
        if not mine:
            return await t.write(vi.VERIFYING)
        await t.still_stored()
        if not await t.still_asked():
            return "waiting"
        if checked.verdict == PASSED:
            return await _serve(t, fresh)
        return await _fail(t, vi.RECALL_CHECK_FAILED)


async def _fail(t: _Turn, reason: str) -> str:
    """Write the build failed for `reason`, counted under the copy: the shadow, which
    serves no generation while it builds, is read whole, and every generation the
    scope holds is deleted once no read can route by one."""
    d = t.detail
    d[PRUNE] = int(d["generation"]) + 1
    for key in ("phase", RECALL_REFERENCE, WAITING):
        d.pop(key, None)
    d["reason"] = reason
    t.log("failed", reason=reason, recall=d.get("recall"), probes=d.get("probes"))
    written = await t.write(vi.FAILED)
    build.record_failed(vector_ivf_build.COPY_TABLE_NAME, reason)
    return written


async def _serve(t: _Turn, fresh: Mapping[int, int]) -> str:
    """Name the generation in the `generation` row, with its sets' runs, the probes its
    check settled on and each set's fresh tier, and write the build `ready` with the
    same fresh tiers, which the hourly look counts again (`fresh_rows`); the generations
    below it are deleted once no read routes by them."""
    d = t.detail
    g = int(d["generation"])
    counted = _fresh_detail(fresh)
    await _name(
        t,
        g,
        {
            domain.SETS: d[domain.SETS],
            "probes": d.get("probes"),
            "recall": d.get("recall"),
            "clusters": d.get("clusters"),
            FRESH: counted,
        },
    )
    for key in ("phase", "rewritten", "reason", CURSOR, RECALL_REFERENCE, WAITING):
        d.pop(key, None)
    d.update({PRUNE: g, FRESH: counted})
    t.log("serves", generation=g, recall=d.get("recall"), probes=d.get("probes"))
    return await t.write(vi.READY, vi.READY_AT)


async def _name(t: _Turn, generation: int, record: Mapping[str, Any]) -> None:
    await index_state.write_slot(
        DOCUMENT_INDEX,
        t.org,
        t.target,
        methods.SHADOW_GENERATION_SLOT,
        methods.generation_value(generation, secrets.token_hex(4)),
        detail=json.dumps(dict(record), sort_keys=True),
        stamp=("trained_at",),
        actor=DOCUMENT_INDEX.actor,
    )


# --- settled ---


async def _settled(t: _Turn) -> str:
    """A ready or failed build: once no read can route by them, delete the generations
    below the one it served, up to the one it failed, or every one a build ready as one
    cluster leaves, but the serving one; begin a failed build again
    `vector_ivf_build.FAILED_RETRY_SECONDS` after its last write; begin a ready one
    again whose generation an erasure dropped; re-centre the clusters a delete outside
    the lease took rows from; and look again hourly (`_audit`)."""
    d = t.detail
    if PRUNE in d and t.build_age_ms >= build.unread_after_ms():
        with governance_journal.not_journalled("vector_index.ivf_build"):
            await vector_centroids.delete_generations_below(
                t.org,
                t.target,
                _CLASS,
                DERIVED_SCOPE,
                generation=int(d.pop(PRUNE)),
                keep=t.serving,
            )
        return await t.write(t.build)
    if t.build == vi.FAILED:
        if t.build_age_ms < vector_ivf_build.FAILED_RETRY_SECONDS * 1000:
            return vi.FAILED
        t.log("begins again after its failure")
        return await _begin(t)
    if d.get("reason") != vector_ivf_build.ONE_CLUSTER and not t.serving:
        t.log("begins again: its clusters were dropped")
        return await _begin(t)
    recorded = t.env.row(t.org, t.target, methods.SHADOW_RECENTRE_SLOT)
    if t.serving and (recorded.get("detail") or {}).get("clusters"):
        return await _recentre(t)
    if t.build_age_ms < vi.AUDIT_SECONDS * 1000:
        return vi.READY
    return await _audit(t)


async def _audit(t: _Turn) -> str:
    """The hourly look at a ready shadow: it begins again once a set no cluster takes
    reaches the threshold, a clustered set's fresh tier holds more rows than its
    clusters or costs a read probes the clamp kept for the set's recall check, whose
    fresh tier the `generation` row records from the serve (`domain.probes_cut`: no
    assignment drains a shadow's fresh tier), or the store lost its serving generation;
    else the row is written again with each clustered set's fresh tier counted now, so
    the next look is an hour on."""
    sizes, rows = await t.set_sizes()
    named = t.env.row(t.org, t.target, methods.SHADOW_GENERATION_SLOT)
    checked = fresh_rows(dict(named.get("detail") or {}), {}, t.serving)
    clustered = {r.set_id for r in t.runs}
    scan_rows = thresholds.scan_rows(_CLASS)
    planned = domain.plan(
        rows,
        min_rows=scan_rows,
        target_rows=settings.vector_ivf_target_cluster_rows,
        dim=t.env.dim,
        first=1,
    )
    grown = {r.set_id for r in planned} - clustered
    probes = max(settings.vector_ivf_probes, int(t.detail.get("probes") or 0))
    outgrown = [
        s
        for s in clustered
        if 2 * (sizes.get(s) or {}).get(0, 0) > rows.get(s, 0)
        or domain.probes_cut(sizes.get(s) or {}, probes, scan_rows, checked.get(s, 0))
    ]
    lost = bool(t.serving) and not await vector_centroids.has_generation(
        t.org, t.target, _CLASS, DERIVED_SCOPE, t.serving
    )
    if grown or outgrown or lost:
        t.log("begins again", grown=sorted(grown), outgrown=sorted(outgrown), lost=lost)
        return await _begin(t)
    t.detail[FRESH] = _fresh_detail({s: (sizes.get(s) or {}).get(0, 0) for s in clustered})
    return await t.write(vi.READY)


async def _recentre(t: _Turn) -> str:
    """Under the shadow's clusters lease, move every centroid of the serving generation
    to the mean of the rows its id holds (`_members_generation`), as a new generation
    with the same ids that the `generation` row names with the same detail, then settle
    the clusters the `recentre` row recorded before: no centroid is computed from a row
    a delete outside the lease took. The rows stay where they are, so a read that routes
    by the generation before reads the same ranges."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine:
            return vi.READY
        due = await vector_recentre.due_in(t.org, t.shadow)
        with own_write_reads():
            rows = await index_state.read_slots(
                DOCUMENT_INDEX, [methods.SHADOW_GENERATION_SLOT], org=t.org, namespace=t.target
            )
        row = rows[0] if rows else {}
        serving = methods.generation_of(str(row.get("value") or ""))
        record = dict(row.get("detail") or {})
        runs = domain.runs_of(record.get(domain.SETS))
        if not due.clusters or not serving or not runs:
            return vi.READY
        g = await _members_generation(t, runs)
        await _name(t, g, record)
        await vector_recentre.settle(t.org, t.shadow, due)
        t.detail.update(generation=g, **{NUMBERED: g, PRUNE: g})
        t.log("re-centred its clusters", generation=g, recorded=len(due.clusters))
        return await t.write(vi.READY)


async def _retire(t: _Turn) -> str:
    """A target whose shadow's method is not `ivf` any more: its `generation` row names
    no generation, then once no read can route by the one it named, under the shadow's
    clusters lease, every row a cluster id holds moves back into the fresh tier
    (`_unfiled`), and once ClickHouse applied the deletes of their former rows, every
    centroid of the scope is deleted and the build row emptied. A build below
    `vector_copy.SHADOW_CLUSTERS_MIGRATION` then finds no clustered row in the shadow,
    whose delete outside the lease would record its clusters under the shadow's name,
    where no state row may be written."""
    if t.serving:
        await t.unserve()
        return "retiring"
    if not t.unread():
        return "retiring"
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine or await t.still_asked() or not await _unfiled(t):
            return "retiring"
        span = await vector_centroids.generation_span(t.org, t.target, _CLASS, DERIVED_SCOPE)
        if span != (0, 0):
            with governance_journal.not_journalled("vector_index.ivf_build"):
                await vector_centroids.delete_other_generations(
                    t.org, t.target, _CLASS, DERIVED_SCOPE, generation=0
                )
        t.detail = {}
        await t.write("")
        return "retired"


async def _unfiled(t: _Turn) -> bool:
    """Move the shadow's copy rows a cluster id holds, of every model, back into the
    fresh tier, a batch at a time in key order, as the rewrite moves rows
    (`vector_ivf_build.rewrite_in_batches` with no centroids), their former rows
    deleted by literal key on the build's journal path; under the clusters lease. Each
    batch stamps its start first, and none begins once the method row says `ivf` again.
    True once ClickHouse applied every delete and no such row is left: each turn begins
    only with every delete of the one before applied, so a read from the first key reads
    no row it moved."""
    if await copy_repo.rewrites_unapplied(t.org, t.shadow):
        return False

    async def go_on() -> bool:
        return not await t.stamp_start()

    models = await copy_repo.clustered_models(t.org, t.shadow)
    for model in models:
        ended = await vector_ivf_build.rewrite_in_batches(
            t.org,
            t.shadow,
            functools.partial(_clustered_rows, t, model),
            model=model,
            detail=t.detail,
            after=(0, 0, "", 0, 0),
            spent=t.env.spent,
            go_on=go_on,
        )
        if not ended.done:
            return False
    if models:
        t.log("moved its clustered rows back into the fresh tier", models=len(models))
    return not models


async def _clustered_rows(
    t: _Turn, model: str, after: copy_repo.RewriteKey
) -> vector_ivf_build.Batch:
    """The next batch of the shadow's copy rows of `model` a cluster id holds, from the
    key `after`, to move into the fresh tier."""
    rows = await copy_repo.rewrite_rows(
        t.org,
        t.shadow,
        model=model,
        ids=vector_ivf_build.FRESH_TIER,
        after=after,
        rows=vector_ivf_build.batch_rows(t.env.dim),
    )
    return vector_ivf_build.Batch(rows)


# --- the read ---

# The shadows' clusters this process keeps, in bytes.
# not a setting: a process memory bound, as `copy_routers.ROUTER_CACHE_BYTES`
ROUTER_CACHE_BYTES: Final = 1 << 28

# (org, target, model, the `generation` row's value)
Key = tuple[str, str, str, str]

_routers: RouterCache[Key, domain.ShadowClusters] = RouterCache(
    TtlCache(
        ROUTER_CACHE_SECONDS,
        name="knowledge.shadow_clusters",
        maxsize=1024,
        weigh=loaded_weight(lambda c: sum(int(x.matrix.nbytes) for x in c.by_set.values())),
        maxweight=ROUTER_CACHE_BYTES,
    ),
    unread=lambda key: f"shadow clusters of {log_value(key[1])} unread; its sets are read whole",
)


def reset_cache() -> None:
    """Tests only."""
    _routers.clear()


async def serving(
    org: str, shadows: Collection[str], *, model: str
) -> dict[str, domain.ShadowClusters]:
    """The clusters each of `shadows` serves for `model` while its method is `ivf`, by
    the generation its target's `generation` row names in the org's cached state, loaded
    into the process's cache (`router_cache`), the shadows' loads at once; none for a
    shadow read whole, with every index turned off, or when the state or the centroids
    cannot be read."""
    if budget.switched_off() or not shadows:
        return {}
    values = await index_state.slot_values(DOCUMENT_INDEX, org)
    if values is None:
        return {}
    keys: dict[str, Key] = {}
    for shadow in shadows:
        held = methods.method_from(values, shadow, _CLASS)
        if held.serving == vi.IVF and held.generation:
            target = naming.target_of(shadow)
            keys[shadow] = (
                org,
                target,
                model,
                values.get((target, methods.SHADOW_GENERATION_SLOT), ""),
            )
    found = await gather_or_cancel(
        *(_routers.get(key, functools.partial(load_generation, *key)) for key in keys.values())
    )
    return {shadow: f for shadow, f in zip(keys, found, strict=True) if f is not None}


async def load_generation(
    org: str, target: str, model: str, value: str
) -> domain.ShadowClusters | None:
    """The clusters of the generation the target's `generation/documents/derived` row
    names while it holds `value`, with the runs and probes it records and each set's
    fresh tier (`fresh_rows`); None once the row holds another value, or when the store
    holds none of `model`. A shadow's rows move only while its row names none, so the
    clusters a value names are where the rows are as long as the row holds it. The row
    is read with sequential consistency: the org's cached state may name a value a
    lagging replica does not hold yet, and the None of a stale read would be kept under
    that value for as long as a loaded generation."""
    generation = methods.generation_of(value)
    if not generation:
        return None
    with own_write_reads():
        held_rows = await index_state.read_slots(
            DOCUMENT_INDEX,
            [methods.SHADOW_GENERATION_SLOT, methods.SHADOW_BUILD_SLOT],
            org=org,
            namespace=target,
        )
    rows = {str(r["slot"]): r for r in held_rows}
    row = rows.get(methods.SHADOW_GENERATION_SLOT) or {}
    if row.get("value") != value:
        return None
    held = await vector_centroids.read_generation(
        org, target, _CLASS, DERIVED_SCOPE, model=model, generation=generation
    )
    if held is None:
        return None
    record = dict(row.get("detail") or {})
    built = dict((rows.get(methods.SHADOW_BUILD_SLOT) or {}).get("detail") or {})
    fresh = fresh_rows(record, built, generation)
    runs = domain.runs_of(record.get(domain.SETS))
    return domain.ShadowClusters(
        generation,
        domain.by_set(generation, held.ids, held.matrix, held.rows, runs, fresh=fresh),
        probes=int(record.get("probes") or 0),
    )


def fresh_rows(
    record: Mapping[str, Any], built: Mapping[str, Any], generation: int
) -> dict[int, int]:
    """Each clustered set's fresh tier in the serving `generation`, by set id: as the
    build row's detail (`built`) counted it last, at the serve or the hourly look, while
    that row is of the generation; else as the `generation` row's `record` holds it
    from the serve, such as while a rebuild waits `queued`."""
    of_build = int(built.get("generation") or 0) == generation and FRESH in built
    return {int(s): int(n) for s, n in (built if of_build else record).get(FRESH) or ()}


def _fresh_detail(fresh: Mapping[int, int]) -> list[list[int]]:
    """Each set's fresh tier as a row's detail holds it under `FRESH`."""
    return sorted([s, n] for s, n in fresh.items())


async def routed(
    org: str, pairs: Sequence[tuple[str, int]], vector: Sequence[float], *, model: str
) -> tuple[list[tuple[str, int]], list[tuple[str, int, int]]]:
    """The key ranges a search of the (shadow, set id) `pairs` reads: those of the
    clustered sets of a shadow that serves clusters, routed by `vector` within each set
    (`domain.ranges`), and every other pair whole."""
    held = await serving(org, {shadow for shadow, _set in pairs}, model=model)
    if not held:
        return list(pairs), []
    # A product over each set's centroids: off the event loop.
    return await asyncio.to_thread(
        domain.ranges,
        pairs,
        held,
        vector,
        probes=settings.vector_ivf_probes,
        scan_rows=thresholds.scan_rows(_CLASS),
    )
