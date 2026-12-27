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
  (`shadow_copy.filled`). A shadow that serves a generation names none first, and its
  rows move only once its `generation` row has named none for `build.unread_after_ms`,
  so no read that routes by the clusters it served misses a moved row.
- `train`, under the shadow's clusters lease: each clustered set's centroids, by
  mini-batch k-means on a sample of the set's own rows, numbered above every cluster id
  its copy holds, the sets' runs of ids in set order, written whole as one generation.
  A shadow with no set to cluster is `ready` as one cluster (`one_cluster`).
- `rewrite`, under the lease: the rows of each clustered set that no cluster of its run
  holds move into their nearest one, a batch at a time in key order, as the documents
  build moves a namespace's (`vector_ivf_maintenance.rewrite_batch`); then each centroid
  moves to the mean of the rows its id holds (`of_members`), as a new generation with
  the same ids.
- `verify`, once ClickHouse applied every delete of the rewrite: recall@10 of the
  clustered read of a sample of each clustered set's rows against an exact scan of the
  rows the label predicate gives a reader of that set (set 0 and the set), raising the
  probes until `vi.RECALL_FLOOR_METHOD` or every cluster of the widest set
  (`check_recall`). Then the `generation` row names the generation and the build is
  `ready`; below the floor it is `failed`, counted for `LoomVectorBuildFailed` under the
  copy, the shadow read whole, and it begins again `FAILED_RETRY_SECONDS` later.
- A ready shadow whose `generation` row an erasure emptied, or which serves a
  generation the store lost, begins again; one whose `recentre` row records clusters a
  delete outside the lease took rows from has every centroid moved to the mean of its
  rows left (`_recentre`); an hourly look begins it again once a set not clustered
  reaches the threshold or a clustered set's fresh tier outgrows its clusters. The
  generations below the serving one are deleted once no read can route by them.
- A target whose method is not `ivf` any more has its shadow's generation named in no
  row, then, once no read routes by it, every centroid of the scope deleted and its
  build row emptied (`_retire`).

An erasure that reaches the shadow's copy rows drops its clusters under the lease
(`vector_ivf_maintenance.drop_shadow_clusters`), and the build's next hold finds its
generation gone (`GenerationGone`) and trains again. Nothing runs while a process below
`vector_copy.SHADOW_CLUSTERS_MIGRATION` is live, whose erasure deletes a shadow's copy
rows and leaves its centroids, or with every index turned off for the deployment.
Outcomes are named `shadow_ivf.<outcome>`; the deletes run on the journal path
`vector_index.ivf_build`, which records none.

A search routes a reader's label sets in a shadow by the generation its target's
`generation` row names (`routed`): within each clustered set the reader holds, the set's
fresh tier, its emptied clusters and the clusters nearest the query
(`domain.shadow_clusters.ranges`); every other set whole. With no generation, an unread
row or centroids, a filter, or brute force, the sets are read whole.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import logging
import secrets
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np

from server.core import governance_journal, instances, naming, org_registry
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import MISS, TtlCache
from server.core.vectors.index import budget, build, ivf, methods, thresholds, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import shadow_copy, vector_ivf_build, vector_ivf_maintenance
from server.knowledge.domain import shadow_clusters as domain
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_recentre
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.shadow_ivf"
_JOURNAL: Final = "vector_index.ivf_build"
_CLASS: Final = "documents"
SCOPE: Final = DERIVED_SCOPE
METHOD_SLOT: Final = methods.SHADOW_METHOD_SLOT
BUILD_SLOT: Final = methods.SHADOW_BUILD_SLOT
GENERATION_SLOT: Final = methods.SHADOW_GENERATION_SLOT
RECENTRE_SLOT: Final = methods.SHADOW_RECENTRE_SLOT
# The target's rows a pass reads once for every turn.
SLOTS: Final = (METHOD_SLOT, BUILD_SLOT, GENERATION_SLOT, RECENTRE_SLOT)
ONE_CLUSTER: Final = vector_ivf_build.ONE_CLUSTER
FAILED_RETRY_SECONDS: Final = vector_ivf_build.FAILED_RETRY_SECONDS
TRAIN_SECONDS: Final = vector_ivf_build.TRAIN_SECONDS
INSERT_BY_SECONDS: Final = vector_ivf_build.INSERT_BY_SECONDS
_FAIL_REASONS: Final = (vi.RECALL_CHECK_FAILED,)
_TIMES: Final = (vi.STARTED_AT, vi.READY_AT)
# The build row's keys: the walk's place in the rewrite, the generations below which a
# settled build deletes, and the highest generation number its builds used, carried to
# the next so a build begun again trains on a new sample.
CURSOR: Final = "cursor"
PRUNE: Final = "prune"
NUMBERED: Final = "numbered"
# The key of a `generation` row's detail that holds each clustered set's fresh tier, as
# [set id, rows] pairs, which a read clamps its probes by.
FRESH: Final = "fresh_rows"
PASSED: Final = vector_ivf_build.PASSED
SPENT: Final = vector_ivf_build.SPENT
_START: Final[copy_repo.RewriteKey] = (0, 0, "", 0, 0)


class GenerationGone(LookupError):
    """The build's generation was deleted: an erasure dropped the shadow's clusters."""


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
        row = env.row(org, target, BUILD_SLOT)
        self.build = str(row.get("value") or "")
        self.build_age_ms = int(row.get("age_ms") or 0)
        self.detail: dict[str, Any] = {
            k: v for k, v in dict(row.get("detail") or {}).items() if k not in _TIMES
        }

    @property
    def method(self) -> str:
        return str(self.env.row(self.org, self.target, METHOD_SLOT).get("value") or "")

    @property
    def serving(self) -> int:
        """The generation the `generation` row named when the pass read it; 0 with none."""
        held = self.env.row(self.org, self.target, GENERATION_SLOT)
        return methods.generation_of(str(held.get("value") or ""))

    @property
    def runs(self) -> list[domain.SetRun]:
        return domain.runs_of(self.detail.get(domain.SETS))

    def unread(self) -> bool:
        """Whether no read can route by a generation the `generation` row named before:
        it names none, and has named none for `build.unread_after_ms`, or there is no
        such row."""
        held = self.env.row(self.org, self.target, GENERATION_SLOT)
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
            BUILD_SLOT,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=_TIMES,
            stamp=stamp,
            actor=DOCUMENT_INDEX.actor,
        )
        self.build = value
        return value

    async def still_asked(self) -> bool:
        """Whether the target's method row says `ivf` now, read with sequential
        consistency: a set may have moved it since the pass read it."""
        with own_write_reads():
            rows = await index_state.read_slots(
                DOCUMENT_INDEX, [METHOD_SLOT], org=self.org, namespace=self.target
            )
        return bool(rows) and rows[0]["value"] == vi.IVF

    async def still_stored(self) -> None:
        """GenerationGone when an erasure deleted the build's generation since the turn
        read it; under the clusters lease none can until it is released."""
        g = int(self.detail["generation"])
        if not await vector_centroids.has_generation(self.org, self.target, _CLASS, SCOPE, g):
            raise GenerationGone(f"generation {g} of the shadow's build is gone")

    async def unserve(self) -> None:
        """Name no generation in the `generation` row: reads take the shadow's sets
        whole once the state they read is that row's."""
        await index_state.write_slot(
            DOCUMENT_INDEX,
            self.org,
            self.target,
            GENERATION_SLOT,
            "",
            detail="{}",
            actor=DOCUMENT_INDEX.actor,
        )
        self.env.slots[(self.org, self.target, GENERATION_SLOT)] = {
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
    build.seed_reasons(vector_ivf_build.COPY_TABLE_NAME, _FAIL_REASONS)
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
        for slot in (METHOD_SLOT, BUILD_SLOT, GENERATION_SLOT)
    )
    return method == vi.IVF or bool(built or named)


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
    above every generation its builds used; a shadow that serves names none first."""
    env = t.env
    values = await index_state.slot_values(DOCUMENT_INDEX, t.org)
    if not await shadow_copy.filled(t.org, values, [t.target], model=env.model):
        return "unfilled"
    numbered = max(int(t.detail.get(k) or 0) for k in ("generation", NUMBERED))
    if t.serving:
        await t.unserve()
    t.detail = {
        "method": vi.IVF,
        "model": env.model,
        "phase": vi.PHASE_TRAIN,
        **({NUMBERED: numbered} if numbered else {}),
    }
    t.log("begins")
    await t.write(vi.CLUSTERING, vi.STARTED_AT)
    return await _advance(t)


async def _advance(t: _Turn) -> str:
    """Run the build's phases in order until one waits for a later pass. A build whose
    generation an erasure deleted trains again."""
    try:
        return await _phases(t)
    except GenerationGone:
        numbered = max(int(t.detail.get(k) or 0) for k in ("generation", NUMBERED))
        t.detail = {
            "method": vi.IVF,
            "model": t.env.model,
            "phase": vi.PHASE_TRAIN,
            NUMBERED: numbered,
        }
        t.log("begins again: its generation was deleted")
        return await t.write(vi.CLUSTERING, vi.STARTED_AT)


async def _phases(t: _Turn) -> str:
    while True:
        match t.detail.get("phase"):
            case vi.PHASE_TRAIN:
                if not t.unread() or t.env.deadline - time.monotonic() < TRAIN_SECONDS:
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
    A shadow with no set to cluster is `ready` as one cluster."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine:
            return vi.CLUSTERING
        if not await t.still_asked():
            return "waiting"
        env, d = t.env, t.detail
        sizes = await copy_repo.set_sizes(t.org, t.shadow, model=env.model)
        rows = {s: sum(by.values()) for s, by in sizes.items()}
        present = {cid for by in sizes.values() for cid in by}
        latest = await vector_centroids.latest_generation(t.org, t.target, _CLASS, SCOPE)
        g = max(latest, int(d.get(NUMBERED) or 0)) + 1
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
            d["reason"] = ONE_CLUSTER
            t.log("ready as one cluster", rows=d["rows"])
            return await t.write(vi.READY, vi.READY_AT)
        if not await t.still_asked():
            return "waiting"
        await vector_centroids.write_generation(
            t.org,
            t.target,
            _CLASS,
            SCOPE,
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
            **{domain.SETS: domain.detail_of(trained.runs), CURSOR: list(_START)},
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
    None once none is left and the build went on to `verify`. The moved rows' deletes,
    the cursor and the batches that wait for unapplied deletes are the documents
    build's (`vector_ivf_build._rewrite`). Then every centroid moves to the mean of the
    rows its id holds (`of_members`)."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine:
            return vi.CLUSTERING
        await t.still_stored()
        return await _rewrite_held(t)


async def _rewrite_held(t: _Turn) -> str | None:
    env, d = t.env, t.detail
    runs = t.runs
    by_set = {r.set_id: r for r in runs}
    cents = await _generation(t, int(d["generation"]), runs)
    span = (runs[0].first, runs[-1].last)
    rows_wanted = vector_ivf_build.batch_rows(env.dim)
    s, c, u, i, v = d.get(CURSOR) or _START
    after: copy_repo.RewriteKey = (int(s), int(c), str(u), int(i), int(v))
    moved: list[copy_repo.RewriteKey] = []
    while not env.spent():
        if await copy_repo.rewrites_unapplied(t.org, t.shadow) >= copy_repo.REWRITE_DELETES_AHEAD:
            break
        if not await t.still_asked():
            await _delete_moved(t, moved)
            return "waiting"
        began = time.monotonic()
        rows = await copy_repo.rewrite_rows(
            t.org, t.shadow, model=env.model, ids=span, after=after, rows=rows_wanted
        )
        if not rows:
            await _delete_moved(t, moved)
            await _to_members(t, runs)
            d.pop(CURSOR, None)
            d["phase"] = vi.PHASE_VERIFY
            await t.write(vi.VERIFYING)
            return None
        late = False
        for run, group in domain.by_run(rows, by_set):
            if run.set_id not in cents:
                raise GenerationGone(f"generation {d['generation']} holds no cluster of a set")
            keys = await vector_ivf_maintenance.rewrite_batch(
                t.org,
                t.shadow,
                model=env.model,
                cents=cents[run.set_id],
                ids=(run.first, run.last),
                rows=list(group),
                deadline=began + INSERT_BY_SECONDS,
            )
            if not keys:
                late = True  # too late to commit inside the fill limit: read again
                break
            moved += keys
        if late:
            break
        after = copy_repo.copy_key(rows[-1])
        if moved:
            *full, moved = copy_repo.rewrite_groups(moved)
            for sent in full:
                await _delete_moved(t, sent)
        if not moved:
            # Rows of sets no cluster takes, and no move whose delete is not sent: the
            # cursor passes them.
            d[CURSOR] = list(after)
    await _delete_moved(t, moved)
    await t.write(vi.CLUSTERING)
    return vi.CLUSTERING


async def _delete_moved(t: _Turn, keys: Sequence[copy_repo.RewriteKey]) -> None:
    """Delete the former rows of `keys`, which the rewrite inserted again under their
    cluster, and move the cursor in the detail past them."""
    if not keys:
        return
    with governance_journal.not_journalled(_JOURNAL):
        await copy_repo.delete_rewritten(t.org, t.shadow, model=t.env.model, keys=keys)
    t.detail[CURSOR] = list(keys[-1])
    t.detail["rewritten"] = int(t.detail.get("rewritten") or 0) + len(keys)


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
            t.org, t.target, _CLASS, SCOPE, model=t.env.model, generation=generation
        )
    if held is None:
        raise GenerationGone(f"generation {generation} of the shadow's build is gone")
    return domain.by_set(generation, held.ids, held.matrix, held.rows, runs, fresh=fresh)


async def of_members(
    org: str,
    shadow: str,
    *,
    model: str,
    dim: int,
    runs: Sequence[domain.SetRun],
    seed: int,
) -> tuple[np.ndarray, np.ndarray, list[int]]:
    """The ids of `runs`, each centroid at the unit mean of up to
    `ivf.SAMPLE_PER_CLUSTER` live rows its id holds, picked under `seed`, and each one's
    rows: no centroid is computed from a row its id does not hold. An id that holds no
    row is emptied."""
    ids = np.concatenate([np.arange(r.first, r.last + 1, dtype=np.uint32) for r in runs])
    sample, cids = await copy_repo.sample_clusters(
        org,
        shadow,
        model=model,
        dim=dim,
        ids=(int(ids[0]), int(ids[-1])),
        per=ivf.SAMPLE_PER_CLUSTER,
        seed=seed,
    )
    if len(sample):
        matrix = await asyncio.to_thread(ivf.recentre, sample, cids, ids)
    else:
        matrix = np.zeros((len(ids), dim), dtype=np.float32)
    sizes = await copy_repo.cluster_sizes(org, shadow, model=model)
    return ids, matrix, [sizes.get(int(c), 0) for c in ids]


async def _to_members(t: _Turn, runs: Sequence[domain.SetRun]) -> None:
    """Make the build's generation a new one with the same ids, each centroid at the
    mean of the rows its id holds now that every row of a clustered set has one: the
    one the build checks and serves."""
    env, d = t.env, t.detail
    latest = await vector_centroids.latest_generation(t.org, t.target, _CLASS, SCOPE)
    g = max(latest, int(d.get(NUMBERED) or 0)) + 1
    ids, matrix, rows = await of_members(
        t.org, t.shadow, model=env.model, dim=env.dim, runs=runs, seed=g
    )
    await vector_centroids.write_generation(
        t.org,
        t.target,
        _CLASS,
        SCOPE,
        model=env.model,
        generation=g,
        ids=ids,
        matrix=matrix,
        rows=rows,
        seed=g,
    )
    d.update(generation=g, **{NUMBERED: g})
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


def _nearest(
    found: Mapping[copy_repo.Key, float], own: copy_repo.Key
) -> dict[copy_repo.Key, float]:
    """The RECALL_NEIGHBOURS rows of a read, nearest first, the sampled row `own` left
    out."""
    kept = [(key, distance) for key, distance in found.items() if key != own]
    return dict(sorted(kept, key=lambda kv: kv[1])[: vi.RECALL_NEIGHBOURS])


async def check_recall(
    org: str,
    shadow: str,
    clusters: domain.ShadowClusters,
    runs: Sequence[domain.SetRun],
    rows: Mapping[int, int],
    *,
    model: str,
    probes: int,
    spent: Callable[[], bool],
) -> Recall:
    """Recall@10 of the clustered read of a sample of each clustered set's stored
    vectors (`domain.sample_shares` of `vi.RECALL_SAMPLE_VECTORS`, by the sets' `rows`)
    against the exact neighbours of each among the rows the label predicate gives a
    reader of that set alone: set 0 and the set, at full precision. The clustered read is
    a search's (`domain.ranges`): set 0 whole, the set's fresh tier, its emptied clusters
    and its `probes` clusters nearest the vector, clamped, codes first. Below the floor
    (`vi.RECALL_FLOOR_METHOD`) the probes double, up to the clusters of the widest set;
    `spent()` ends the check `spent`."""
    shares = domain.sample_shares(runs, rows, vi.RECALL_SAMPLE_VECTORS)
    reference: list[tuple[list[tuple[str, int]], copy_repo.Key, list[float], dict[Any, float]]] = []
    for set_id, n in shares.items():
        pairs = [(shadow, 0), (shadow, set_id)]
        sample = await copy_repo.set_recall_sample(
            org,
            shadow,
            model=model,
            set_id=set_id,
            vectors=n,
            of=rows[set_id],
            seed=clusters.generation,
        )
        for own, vector in sample:
            if spent():
                return Recall(probes)
            exact = await copy_repo.shadow_nearest(
                org,
                shadow,
                model=model,
                vector=vector,
                count=vi.RECALL_NEIGHBOURS + 1,
                pairs=pairs,
                exact=True,
            )
            reference.append((pairs, own, vector, _nearest(exact, own)))
    widest = max((r.clusters for r in runs), default=1)
    scan_rows = thresholds.scan_rows(_CLASS)
    held = {shadow: dataclasses.replace(clusters, probes=0)}
    recall: float | None = None
    while True:
        hits = wanted = 0
        for pairs, own, vector, exact in reference:
            if spent():
                return Recall(probes, recall)
            whole, probed = domain.ranges(pairs, held, vector, probes=probes, scan_rows=scan_rows)
            found = await copy_repo.shadow_nearest(
                org,
                shadow,
                model=model,
                vector=vector,
                count=vi.CANDIDATE_COUNT,
                pairs=whole,
                clusters=probed,
            )
            got, of = vi.neighbours_found(_nearest(found, own), exact)
            hits, wanted = hits + got, wanted + of
        recall = vi.recall(hits, wanted)
        if recall >= vi.RECALL_FLOOR_METHOD:
            return Recall(probes, recall, PASSED)
        if probes >= widest:
            return Recall(probes, recall, vi.FAILED)
        probes = min(widest, probes * 2)


async def _verify(t: _Turn) -> str:
    """Check the generation's recall (`check_recall`) once ClickHouse applied every
    delete of the rewrite, which until then reads a moved row twice, then serve it or
    fail the build under the shadow's clusters lease. A check the pass's budget cut
    begins again in a later pass."""
    env, d = t.env, t.detail
    if await copy_repo.rewrites_unapplied(t.org, t.shadow):
        return vi.VERIFYING
    g, runs = int(d["generation"]), t.runs
    sizes = await copy_repo.set_sizes(t.org, t.shadow, model=env.model)
    rows = {s: sum(by.values()) for s, by in sizes.items()}
    fresh = {r.set_id: (sizes.get(r.set_id) or {}).get(0, 0) for r in runs}
    clusters = domain.ShadowClusters(g, await _generation(t, g, runs, fresh=fresh))
    checked = await check_recall(
        t.org,
        t.shadow,
        clusters,
        runs,
        rows,
        model=env.model,
        probes=max(settings.vector_ivf_probes, int(d.get("probes") or 0)),
        spent=env.spent,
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
        d[PRUNE] = g + 1
        d.pop("phase", None)
        d["reason"] = vi.RECALL_CHECK_FAILED
        t.log("failed", recall=d.get("recall"), probes=d.get("probes"))
        written = await t.write(vi.FAILED)
        build.record_failed(vector_ivf_build.COPY_TABLE_NAME, vi.RECALL_CHECK_FAILED)
        return written


async def _serve(t: _Turn, fresh: Mapping[int, int]) -> str:
    """Name the generation in the `generation` row, with its sets' runs, the probes its
    check settled on and each set's fresh tier, and write the build `ready`; the
    generations below it are deleted once no read routes by them."""
    d = t.detail
    g = int(d["generation"])
    await _name(
        t,
        g,
        {
            domain.SETS: d[domain.SETS],
            "probes": d.get("probes"),
            "recall": d.get("recall"),
            "clusters": d.get("clusters"),
            FRESH: sorted([s, n] for s, n in fresh.items()),
        },
    )
    for key in ("phase", "rewritten", "reason", CURSOR):
        d.pop(key, None)
    d[PRUNE] = g
    t.log("serves", generation=g, recall=d.get("recall"), probes=d.get("probes"))
    return await t.write(vi.READY, vi.READY_AT)


async def _name(t: _Turn, generation: int, record: Mapping[str, Any]) -> None:
    await index_state.write_slot(
        DOCUMENT_INDEX,
        t.org,
        t.target,
        GENERATION_SLOT,
        methods.generation_value(generation, secrets.token_hex(4)),
        detail=json.dumps(dict(record), sort_keys=True),
        stamp=("trained_at",),
        actor=DOCUMENT_INDEX.actor,
    )


# --- settled ---


async def _settled(t: _Turn) -> str:
    """A ready or failed build: delete the generations below the one it served, or the
    one it failed, but the serving one, once no read can route by them; begin a failed
    build again FAILED_RETRY_SECONDS after its last write; begin a ready one again whose
    generation an erasure dropped; re-centre the clusters a delete outside the lease
    took rows from; and look again hourly (`_audit`)."""
    d = t.detail
    if PRUNE in d and t.build_age_ms >= build.unread_after_ms():
        with governance_journal.not_journalled(_JOURNAL):
            await vector_centroids.delete_generations_below(
                t.org, t.target, _CLASS, SCOPE, generation=int(d.pop(PRUNE)), keep=t.serving
            )
        return await t.write(t.build)
    if t.build == vi.FAILED:
        if t.build_age_ms < FAILED_RETRY_SECONDS * 1000:
            return vi.FAILED
        t.log("begins again after its failure")
        return await _begin(t)
    if d.get("reason") != ONE_CLUSTER and not t.serving:
        t.log("begins again: its clusters were dropped")
        return await _begin(t)
    recorded = t.env.row(t.org, t.target, RECENTRE_SLOT)
    if t.serving and (recorded.get("detail") or {}).get("clusters"):
        return await _recentre(t)
    if t.build_age_ms < vi.AUDIT_SECONDS * 1000:
        return vi.READY
    return await _audit(t)


async def _audit(t: _Turn) -> str:
    """The hourly look at a ready shadow: it begins again once a set no cluster takes
    reaches the threshold, a clustered set's fresh tier holds more rows than its
    clusters, or the store lost its serving generation; else the row is written again,
    so the next look is an hour on."""
    sizes = await copy_repo.set_sizes(t.org, t.shadow, model=t.env.model)
    rows = {s: sum(by.values()) for s, by in sizes.items()}
    clustered = {r.set_id for r in t.runs}
    planned = domain.plan(
        rows,
        min_rows=thresholds.scan_rows(_CLASS),
        target_rows=settings.vector_ivf_target_cluster_rows,
        dim=t.env.dim,
        first=1,
    )
    grown = {r.set_id for r in planned} - clustered
    outgrown = [s for s in clustered if 2 * (sizes.get(s) or {}).get(0, 0) > rows.get(s, 0)]
    lost = bool(t.serving) and not await vector_centroids.has_generation(
        t.org, t.target, _CLASS, SCOPE, t.serving
    )
    if grown or outgrown or lost:
        t.log("begins again", grown=sorted(grown), outgrown=sorted(outgrown), lost=lost)
        return await _begin(t)
    return await t.write(vi.READY)


async def _recentre(t: _Turn) -> str:
    """Under the shadow's clusters lease, move every centroid of the serving generation
    to the mean of the rows its id holds (`of_members`), as a new generation with the
    same ids that the `generation` row names with the same detail, then settle the
    clusters the `recentre` row recorded before: no centroid is computed from a row a
    delete outside the lease took. The rows stay where they are, so a read that routes
    by the generation before reads the same ranges."""
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine:
            return vi.READY
        due = await vector_recentre.due_in(t.org, t.shadow)
        with own_write_reads():
            rows = await index_state.read_slots(
                DOCUMENT_INDEX, [GENERATION_SLOT], org=t.org, namespace=t.target
            )
        row = rows[0] if rows else {}
        serving = methods.generation_of(str(row.get("value") or ""))
        record = dict(row.get("detail") or {})
        runs = domain.runs_of(record.get(domain.SETS))
        if not due.clusters or not serving or not runs:
            return vi.READY
        latest = await vector_centroids.latest_generation(t.org, t.target, _CLASS, SCOPE)
        g = max(latest, int(t.detail.get(NUMBERED) or 0)) + 1
        ids, matrix, sizes = await of_members(
            t.org, t.shadow, model=t.env.model, dim=t.env.dim, runs=runs, seed=g
        )
        await vector_centroids.write_generation(
            t.org,
            t.target,
            _CLASS,
            SCOPE,
            model=t.env.model,
            generation=g,
            ids=ids,
            matrix=matrix,
            rows=sizes,
            seed=g,
        )
        await _name(t, g, record)
        await vector_recentre.settle(t.org, t.shadow, due)
        t.detail.update(generation=g, **{NUMBERED: g, PRUNE: g})
        t.log("re-centred its clusters", generation=g, recorded=len(due.clusters))
        return await t.write(vi.READY)


async def _retire(t: _Turn) -> str:
    """A target whose shadow's method is not `ivf` any more: its `generation` row names
    no generation, then once no read can route by the one it named, under the shadow's
    clusters lease, every centroid of the scope is deleted and the build row emptied.
    The rows stay under their cluster ids, which a whole read of a set reads."""
    if t.serving:
        await t.unserve()
        return "retiring"
    if not t.unread():
        return "retiring"
    async with vector_ivf_maintenance.clusters_lease(t.org, t.shadow) as mine:
        if not mine or await t.still_asked():
            return "retiring"
        if await vector_centroids.generation_span(t.org, t.target, _CLASS, SCOPE) != (0, 0):
            with governance_journal.not_journalled(_JOURNAL):
                await vector_centroids.delete_other_generations(
                    t.org, t.target, _CLASS, SCOPE, generation=0
                )
        t.detail = {}
        await t.write("")
        return "retired"


# --- the read ---

# How long a loaded generation is kept since its load, and a failed load remembered:
# as a namespace's (`ivf_routers`).
ROUTER_CACHE_SECONDS: Final = 600.0
_UNREAD_SECONDS: Final = 5.0
# not a setting: a process memory bound, as `ivf_routers.ROUTER_CACHE_BYTES`
ROUTER_CACHE_BYTES: Final = 1 << 28

# (org, target, model, the `generation` row's value)
Key = tuple[str, str, str, str]

_routers: TtlCache[Key, domain.ShadowClusters | None] = TtlCache(
    ROUTER_CACHE_SECONDS,
    name="knowledge.shadow_clusters",
    maxsize=1024,
    weigh=lambda c: 0 if c is None else sum(int(x.matrix.nbytes) for x in c.by_set.values()),
    maxweight=ROUTER_CACHE_BYTES,
)
_loads: SingleFlight[Key, domain.ShadowClusters | None] = SingleFlight()


def reset_cache() -> None:
    """Tests only."""
    _routers.clear()


async def serving(
    org: str, shadows: Collection[str], *, model: str
) -> dict[str, domain.ShadowClusters]:
    """The clusters each of `shadows` serves for `model` while its method is `ivf`, by
    the generation its target's `generation` row names in the org's cached state, loaded
    into the process's cache; none for a shadow read whole, with every index turned off,
    or when the state cannot be read."""
    if budget.switched_off() or not shadows:
        return {}
    values = await index_state.slot_values(DOCUMENT_INDEX, org)
    if values is None:
        return {}
    out: dict[str, domain.ShadowClusters] = {}
    for shadow in shadows:
        held = methods.method_from(values, shadow, _CLASS)
        if held.serving != vi.IVF or not held.generation:
            continue
        target = naming.target_of(shadow)
        key = (org, target, model, values.get((target, GENERATION_SLOT), ""))
        found = _routers.get(key, MISS)
        if found is MISS:
            found = await _loads.run(key, functools.partial(_cached_load, key))
        if found is not None:
            out[shadow] = found
    return out


async def _cached_load(key: Key) -> domain.ShadowClusters | None:
    """`load_generation` of the key, kept in the cache; a load that fails is remembered
    as none for a few seconds."""
    org, target, model, _value = key
    started_at = _routers.generation
    try:
        found = await load_generation(org, target, model)
    except Exception as e:  # noqa: BLE001 — unread centroids read the shadow's sets whole
        log.warning(
            "shadow clusters of %s unread; its sets are read whole: %s",
            log_value(target),
            error_summary(e),
        )
        _routers.put(key, None, ttl_s=_UNREAD_SECONDS, generation=started_at)
        return None
    _routers.put(key, found, generation=started_at)
    return found


async def load_generation(org: str, target: str, model: str) -> domain.ShadowClusters | None:
    """The clusters of the generation the target's `generation/documents/derived` row
    names now, with the runs, probes and fresh tiers it records; None when it names
    none, or the store holds none of `model`. The row read now, not the cached state's:
    a shadow's rows move only while its row names none, so the clusters it names are
    where the rows are."""
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [GENERATION_SLOT], org=org, namespace=target
    )
    row = rows[0] if rows else {}
    generation = methods.generation_of(str(row.get("value") or ""))
    if not generation:
        return None
    detail = dict(row.get("detail") or {})
    held = await vector_centroids.read_generation(
        org, target, _CLASS, SCOPE, model=model, generation=generation
    )
    if held is None:
        return None
    fresh = {int(s): int(n) for s, n in detail.get(FRESH) or ()}
    runs = domain.runs_of(detail.get(domain.SETS))
    return domain.ShadowClusters(
        generation,
        domain.by_set(generation, held.ids, held.matrix, held.rows, runs, fresh=fresh),
        probes=int(detail.get("probes") or 0),
    )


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
