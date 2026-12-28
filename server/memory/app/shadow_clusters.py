"""The `ivf` of each derived shadow whose target's `method/memory/derived` row says
`ivf`: the shadow's memories' copy rows (`loom.memory_ivf`, `namespace` the shadow)
filled, clustered within each of their label sets, checked before any read routes by
them, and read within the key ranges a search of the shadow reads.

No state row is written under a shadow's name (`methods.state_address`): the build is
a unit of its own under its target (`IndexSpec.shadow_unit`), whose `build` row is
`build/memory/derived` (`methods.MEMORY_SHADOW_BUILD_SLOT`), whose purge requests a
writer of the shadow's memories sends there (`index_state.request_purge`), and which
reads the target's `reset` row; the generation a search routes by is named in its
`generation/memory/derived` row, and the centroids are the target's of the scope
`derived` (`vector_centroids`). A writer copies a shadow's memory into its label set
(`vector_copy.copy_rows`) while the method row says `ivf`. A label set that holds the
class's scan threshold of rows takes clusters of its own, trained on its own rows, and a
row moves only into a cluster of its own set (`knowledge.domain.shadow_clusters`); set 0
and every smaller set are read whole. The memory build (`vector_ivf_build`) is the model;
the build differs where a shadow's copy differs:

- A build begins once every writer has read the `method` row (`build.whole_after_ms`),
  in a slot of the builds in flight, which every index's pass counts it in while it is
  under way (`IndexSpec.side_builds`), or it waits `queued`. A shadow that serves a
  generation names none first. `fill` copies the heads the copy lacks and deletes every
  dead row, as the memory build's does (`vector_ivf_build.back_fill`, `delete_dead`); a
  shadow with no label set to cluster is then `ready` as one cluster.
- `train`, once the `generation` row has named none for `build.unread_after_ms`, so no
  read that routed by the clusters it served misses a moved row: each clustered set's
  centroids by mini-batch k-means on a sample of the set's own rows, numbered above
  every cluster id the copy holds, the sets' runs of ids in set order, written whole as
  one generation.
- `rewrite`: the rows of each clustered set that no cluster of its run holds move into
  their nearest one, a batch at a time within the set, which is a key range of the copy
  (`vector_ivf_build.move_rows`); no row of a set read whole is read.
- `verify`: recall@10 of the clustered read of a sample of each clustered set's rows
  against an exact read of the rows the label predicate gives a reader of that set (set
  0 and the set), raising the codes multiplier, then the probes while they widen the
  read of some set short of the clamp (`check_recall`). The sample and the exact
  neighbours read so far are kept in the build row, so a check the pass's budget cuts
  goes on in the next pass, unless a reset came meanwhile: an erasure deletes the row
  they hold keys in. Then the `generation` row names the generation and the build
  is `ready`; below the floor it is `failed`, counted for `LoomVectorBuildFailed` under
  the copy, and begins again `vector_ivf_build.FAILED_RETRY_SECONDS` later.

Reads route by the shadow's clusters only while the build row is the `ivf` build's own
and `ready` under the target's current reset (`state.SlotValues.clustered`); the scan of
the shadow's memories serves until then. A purge request since the build began empties
the `generation` row, deletes the scope's centroids and begins the build again, whose
fill deletes the dead rows. A ready build looks again hourly: it copies the heads a
write left out, going on in the next pass from where the pass's budget cut the walk,
deletes dead rows past their share, and begins again once a set not clustered reaches
the threshold, a clustered set's fresh tier outgrows its clusters or costs a read probes
the clamp kept for the set's recall check (no assignment drains a shadow's fresh tier),
or the store lost its serving generation; else it counts each set's fresh tier again
(`domain.fresh_rows`). The generations below the serving one are deleted once no read
can route by them. A target whose method is not `ivf` any more
has its shadow's generation named in no row, then, once no write and no read takes the
row it replaced, the shadow's copy rows and the scope's centroids deleted and its build
row emptied (`_retire`).

Each batch that writes copy rows, and each write of centroids or of the rows that serve
them, first stamps its start on the build row (`vi.FILL_STARTED_AT`) and reads the state
again, and stops at a reset of the target newer than its build's: an erasure resets a
shadow's target and waits out every start inside the fill limit before it deletes the
shadow's copy rows and the scope's centroids. A stamp writes neither a walk's cursor nor
a check's recall reference, keys of the shadow's memories (`_MEMORY_KEYS`): a turn
writes them back only once it read that the reset is still its build's, so a turn an
erasure outlived does not write them into the row the erasure deleted; the fill and the
hourly look write their cursor after each stamp of a batch they copy (`_keep_cursor`),
so a pass that ends early usually goes on from the last batch it copied. Nothing runs
while a process below `vector_copy.MEMORY_SHADOW_MIGRATION` is live, which writes a
shadow's memories with no copy row, or with every index turned off for the deployment.
Outcomes are named `shadow_ivf.<outcome>`; the deletes run on the journal path
`vector_index.ivf_build`, which records none.

A search routes a reader's label sets in a shadow by the generation its target's
`generation` row names (`routed`): within each clustered set the reader holds, the set's
fresh tier, its emptied clusters and the clusters nearest the query
(`knowledge.domain.shadow_clusters.ranges`); every other set whole.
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
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, cast

from server.core import governance_journal, instances, naming, org_registry
from server.core.background import bounded_gather, gather_or_cancel
from server.core.ch import get_client, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import budget, build, ivf, methods, thresholds, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import shadow_routers, shadow_training
from server.knowledge.domain import shadow_clusters as domain
from server.memory.app import vector_ivf_build
from server.memory.app.vector_ivf_build import FACTS, ONE_CLUSTER, PASSED, SPENT, Stopped
from server.memory.domain.vector_copy import MEMORY_SHADOW_MIGRATION
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_copy as copy_repo
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.memory_vector_index.shadow_ivf"
_CLASS: Final = "memory"
# A shadow's build unit under its target: its `build` and purge rows, the target's
# `reset` row.
UNIT: Final = MEMORY_INDEX.shadow_unit
# The target's rows a pass reads once for every turn.
SLOTS: Final = (
    methods.MEMORY_SHADOW_METHOD_SLOT,
    methods.MEMORY_SHADOW_BUILD_SLOT,
    methods.MEMORY_SHADOW_GENERATION_SLOT,
)
_TIMES: Final = (vi.STARTED_AT, vi.READY_AT, vi.QUEUED_AT, vi.FILL_STARTED_AT, vi.AUDITED_AT)
_PRUNE: Final = "prune"
_CURSOR: Final = "cursor"
# The highest generation number the shadow's builds used, carried from build to build.
_NUMBERED: Final = "numbered"
# The key of a build row's detail that keeps a recall check's sampled keys and their
# exact neighbours, so a check the pass's budget cuts goes on in the next pass.
RECALL_REFERENCE: Final = "recall_reference"
# The keys of a build row's detail that hold keys of the shadow's memories. A stamp
# writes the row before it reads the reset that stops the turn, and an erasure may have
# deleted the row since the pass read it, so a stamp writes neither.
_MEMORY_KEYS: Final = (_CURSOR, RECALL_REFERENCE)
_STATE_READS: Final = 8  # not a setting: targets' state reads a pass keeps in flight


class _Turn:
    """One target's turn: the build row's `detail` it is changing. `namespace` is the
    shadow, whose copy rows it fills and moves (`vector_ivf_build.CopyTurn`)."""

    def __init__(
        self,
        env: vector_ivf_build.Pass,
        slots: dict[tuple[str, str, str], dict[str, Any]],
        state: IndexState,
    ) -> None:
        self.env, self.kind, self.slots, self.state = env, FACTS, slots, state
        self.org, self.target = state.org, state.namespace
        self.namespace = naming.shadow_of(self.target)
        self.detail: dict[str, Any] = {k: v for k, v in state.detail.items() if k not in _TIMES}

    def row(self, slot: str) -> dict[str, Any]:
        return self.slots.get((self.org, self.target, slot)) or {}

    @property
    def band(self) -> int:
        """The band the shadow's copy rows take: 0, since a shadow has no `band` row."""
        return 0

    @property
    def method(self) -> str:
        return str(self.row(methods.MEMORY_SHADOW_METHOD_SLOT).get("value") or "")

    @property
    def method_age_ms(self) -> int:
        """The age of the derived `method` row; with none, older than any hold."""
        held = self.row(methods.MEMORY_SHADOW_METHOD_SLOT)
        return int(held["age_ms"]) if held else sys.maxsize

    @property
    def serving(self) -> int:
        """The generation the `generation` row named when the pass read it; 0 with none."""
        held = self.row(methods.MEMORY_SHADOW_GENERATION_SLOT)
        return methods.generation_of(str(held.get("value") or ""))

    @property
    def runs(self) -> list[domain.SetRun]:
        return domain.runs_of(self.detail.get(domain.SETS))

    def unread(self) -> bool:
        """Whether no read can route by a generation the `generation` row named before:
        it names none, and has named none for `build.unread_after_ms`, or there is no
        such row."""
        held = self.row(methods.MEMORY_SHADOW_GENERATION_SLOT)
        if not held:
            return True
        return not held.get("value") and int(held.get("age_ms") or 0) >= build.unread_after_ms()

    async def write(self, value: str, *stamp: str) -> str:
        """Write the build row; `value` back. A stopped pass writes none."""
        pass_context.check_stop()
        await index_state.write_build(
            UNIT,
            self.org,
            self.target,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=_TIMES,
            stamp=stamp,
            actor=MEMORY_INDEX.actor,
        )
        return value

    def drop_memory_keys(self) -> None:
        """Drop the keys of the shadow's memories from the detail (`_MEMORY_KEYS`), for
        a write of the build row that reads no reset first."""
        for key in _MEMORY_KEYS:
            self.detail.pop(key, None)

    async def stamp_start(self, value: str = vi.CLUSTERING) -> bool:
        """Stamp a start on the build row, left as `value`, where an erasure waits it
        out, then whether the state asks for more of this build now (`still_asked`).
        The detail drops the keys of the shadow's memories first."""
        self.drop_memory_keys()
        await self.write(value, vi.FILL_STARTED_AT)
        return await self.still_asked()

    async def still_asked(self) -> bool:
        """Read the state now, the build's and the derived `method` row together: False
        when a newer reset of the target, another method, or an erasure's drop to come
        asks for no more of this build."""
        now, rows = await gather_or_cancel(
            index_state.fresh_build_state(UNIT, self.org, self.target),
            index_state.read_slots(
                MEMORY_INDEX,
                [methods.MEMORY_SHADOW_METHOD_SLOT],
                org=self.org,
                namespace=self.target,
            ),
        )
        state, held = cast(IndexState, now), cast(list[dict[str, Any]], rows)
        asked = bool(held) and held[0]["value"] == vi.IVF
        return asked and state.reset == self.detail.get("reset") and not state.reset_pending

    async def unserve(self) -> None:
        """Name no generation in the `generation` row: reads take the shadow's sets
        whole once the state they read is that row's."""
        await index_state.write_slot(
            MEMORY_INDEX,
            self.org,
            self.target,
            methods.MEMORY_SHADOW_GENERATION_SLOT,
            "",
            detail="{}",
            actor=MEMORY_INDEX.actor,
        )
        self.slots[(self.org, self.target, methods.MEMORY_SHADOW_GENERATION_SLOT)] = {
            "value": "",
            "detail": {},
            "age_ms": 0,
        }

    async def set_sizes(self) -> tuple[dict[int, dict[int, int]], dict[int, int]]:
        """The shadow's copy rows by label set, then by cluster, and each set's rows."""
        sizes = await copy_repo.set_sizes(self.org, self.namespace, model=self.env.model)
        return sizes, domain.rows_by_set(sizes)

    def log(self, what: str, **facts: Any) -> None:
        log.info(
            "memory shadow ivf build %s/%s %s %s",
            log_value(self.org),
            log_value(self.target),
            what,
            " ".join(f"{k}={log_value(v)}" for k, v in facts.items()),
        )


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """One pass over every target whose shadow's memory method is `ivf`, or whose
    shadow's build or generation row is left from one, for the orgs that take work,
    inside the budget of the plane's pass (module docstring)."""
    if after.refused is None or budget.switched_off():
        return {}
    set_query_tag(QUERY_TAG)
    rows = await index_state.read_slots(MEMORY_INDEX, list(SLOTS))
    held = {(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows}
    due = [
        (org, target)
        for org, target in sorted({(org, target) for org, target, _slot in held})
        if _asked(held, org, target) and org_registry.takes_work(org, after.refused)
    ]
    if not due:
        return {}
    _age_ms, below_live = await instances.read_below(get_client(), MEMORY_SHADOW_MIGRATION)
    if below_live:
        return {"shadow_ivf.waiting": len(due)}
    embedder = get_embedder()
    env = vector_ivf_build.Pass(
        FACTS,
        model=embedder.model_name,
        dim=int(embedder.dim),
        flights=await after.flights(),
        started=after.started,
    )
    states = await bounded_gather(
        _STATE_READS, (index_state.build_state(UNIT, org, target) for org, target in due)
    )
    outcome: Counter[str] = Counter()
    for state in sorted(states, key=vector_ivf_build.turn_order):
        if env.spent():
            outcome["shadow_ivf.deferred"] += 1
            continue
        try:
            outcome[f"shadow_ivf.{await turn(env, held, state)}"] += 1
        except Exception as e:  # noqa: BLE001 — one shadow's failure must not cost the others their turn
            pass_context.note_failure(e, "memory shadow ivf build")
            log.warning(
                "memory shadow ivf build: %s/%s stays as it is: %s",
                log_value(state.org),
                log_value(state.namespace),
                error_summary(e),
            )
            outcome["shadow_ivf.errors"] += 1
    return dict(outcome)


def _asked(held: Mapping[tuple[str, str, str], Mapping[str, Any]], org: str, target: str) -> bool:
    """Whether the target takes a turn: its shadow's method is `ivf`, or a build or
    generation row of one is left to retire."""
    method, built, named = (
        str((held.get((org, target, slot)) or {}).get("value") or "") for slot in SLOTS
    )
    return method == vi.IVF or bool(built or named)


async def turn(
    env: vector_ivf_build.Pass, slots: dict[tuple[str, str, str], dict[str, Any]], state: IndexState
) -> str:
    """One target's turn: what it left the build as, or `waiting` when it wrote nothing."""
    if state.reset_pending:
        return "waiting"
    t = _Turn(env, slots, state)
    if t.method != vi.IVF:
        return await _retire(t)
    d = state.detail
    current = (d.get("method"), d.get("reset"), d.get("model")) == (vi.IVF, state.reset, env.model)
    purged = state.purged_since_start() or state.purge_due_since_start()
    if current and state.build not in ("", vi.QUEUED) and purged:
        return await _purge(t)
    if not current or state.build in ("", vi.QUEUED):
        return await _begin(t)
    if state.build in (vi.READY, vi.FAILED):
        return await _settled(t)
    return await _phases(t)


async def _begin(t: _Turn) -> str:
    """Begin the build once every writer reads the `method` row: take a slot of the
    builds in flight, or wait `queued`, but a build under way keeps its own; a shadow
    that serves names none first; then the first phase in this turn."""
    env, state = t.env, t.state
    if t.method_age_ms < build.whole_after_ms():
        return "waiting"
    numbered = max(int(state.detail.get(k) or 0) for k in ("generation", _NUMBERED))
    carried = {_NUMBERED: numbered} if numbered else {}
    # A build under way, begun again, keeps the slot it holds: the state's `method` is
    # the target's own row, so `budget.in_flight` cannot tell.
    if not budget.clusters_in_flight(state.build):
        wait = env.flights.wait(t.org)
        if wait:
            if state.build == vi.QUEUED and state.detail.get(vi.LIMIT) == wait:
                return vi.QUEUED
            t.detail = {"method": vi.IVF, vi.LIMIT: wait, **carried}
            stamp = () if state.build == vi.QUEUED else (vi.QUEUED_AT,)
            return await t.write(vi.QUEUED, *stamp)
        env.flights.take(t.org)
    if t.serving:
        await t.unserve()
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
                if (
                    not t.unread()
                    or t.env.deadline - time.monotonic() < vector_ivf_build.TRAIN_SECONDS
                ):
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


def _plan(t: _Turn, rows: Mapping[int, int], *, first: int) -> list[domain.SetRun]:
    """The run of cluster ids each label set of `rows` takes from the id `first`."""
    return domain.plan(
        rows,
        min_rows=thresholds.scan_rows(_CLASS),
        target_rows=settings.vector_ivf_target_cluster_rows,
        dim=t.env.dim,
        first=first,
    )


async def _walk(t: _Turn, value: str) -> tuple[str, bool] | None:
    """Copy the heads the shadow's copy lacks from the cursor the build row keeps
    (`vector_ivf_build.back_fill`), each batch that copies stamped with the build row
    left as `value`: the cursor reached and whether the walk ended, or None when a reset
    stopped it. The cursor, a key of the shadow's memories, is written only once a read
    found the reset still the build's: after each stamp of a batch the walk copies
    (`_keep_cursor`), and by the caller when the pass's budget cut the walk. A pass that
    ends otherwise usually leaves the next one the start of the last batch it copied; one
    that ends between a batch's stamp and that write leaves none, and the walk starts
    over."""
    try:
        walked = await vector_ivf_build.back_fill(
            t,
            str(t.detail.pop(_CURSOR, None) or ""),
            value=value,
            reached=functools.partial(_keep_cursor, t, value=value),
        )
    except Stopped:
        return None
    t.detail.pop(_CURSOR, None)
    return walked


async def _keep_cursor(t: _Turn, cursor: str, *, value: str) -> None:
    """Write the walk's `cursor` into the build row, left as `value`, right after a stamp
    read that the state still asks for the build: an erasure since waits that stamp out
    for the fill limit before it deletes the row, so this write lands before the delete,
    as the batch's copy rows do."""
    t.detail[_CURSOR] = cursor
    await t.write(value)


async def _cut(t: _Turn, cursor: str, value: str) -> str:
    """Keep the `cursor` of a walk the pass's budget cut in the build row, left as
    `value`, for the next pass to go on from. The walk stamps a start only where it
    copies rows, so an erasure may have deleted the build row since: a walk a reset
    outlived writes back nothing (`waiting`)."""
    if not await t.still_asked():
        return "waiting"
    t.detail[_CURSOR] = cursor
    return await t.write(value)


async def _fill(t: _Turn) -> str | None:
    """Fill the shadow's copy (`_walk`) and delete its dead rows; then train, or serve it
    as one cluster when no label set is large enough to cluster. None once the build went
    on."""
    walked = await _walk(t, vi.CLUSTERING)
    if walked is None:
        return "waiting"
    cursor, ended = walked
    if ended:
        await vector_ivf_build.delete_dead(t, fill=True)
    if not ended or t.env.spent():
        return await _cut(t, cursor, vi.CLUSTERING)
    _sizes, rows = await t.set_sizes()
    if not _plan(t, rows, first=1):
        return await _one_cluster(t, sum(rows.values()))
    t.detail["phase"] = vi.PHASE_TRAIN
    await t.write(vi.CLUSTERING)
    return None


async def _one_cluster(t: _Turn, rows: int) -> str:
    """Serve the shadow, of `rows` copy rows, as one cluster: its reads take each set the
    reader holds whole. A generation it served is named in no row, and deleted once no
    read routes by it."""
    d = t.detail
    if not await t.stamp_start():
        return "waiting"
    served = t.serving
    if served:
        await t.unserve()
    for key in ("phase", domain.SETS):
        d.pop(key, None)
    d["reason"] = ONE_CLUSTER
    d[_PRUNE] = max(int(d.get(_NUMBERED) or 0), int(d.get("generation") or 0), served) + 1
    t.log("ready as one cluster", rows=rows)
    return await t.write(vi.READY, vi.READY_AT, vi.AUDITED_AT)


async def _next_generation(t: _Turn) -> int:
    """The number a new generation takes: above every one stored of the scope and every
    one the shadow's builds used."""
    latest = await vector_centroids.latest_generation(t.org, t.target, _CLASS, DERIVED_SCOPE)
    return max(latest, int(t.detail.get(_NUMBERED) or 0), int(t.detail.get("generation") or 0)) + 1


async def _train(t: _Turn) -> str | None:
    """Write a generation of each clustered set's centroids, numbered above every cluster
    id the shadow's copy holds, and go on to `rewrite`; `waiting` when a reset stopped
    it. A shadow none of whose sets gives two clusters is served as one cluster. The
    build row records the rows of the sets it clusters (`domain.clustered_rows`), which
    the scope's status reports the rewrite's progress as a share of."""
    env, d = t.env, t.detail
    if not await t.stamp_start():
        return "waiting"
    sizes, rows = await t.set_sizes()
    g = await _next_generation(t)
    d[_NUMBERED] = g
    planned = _plan(t, rows, first=ivf.next_cid({c for by in sizes.values() for c in by}))
    deadline = min(env.deadline, time.monotonic() + vi.FILL_SECONDS)
    trained = await shadow_training.train_sets(
        t.org,
        t.namespace,
        planned,
        rows,
        model=env.model,
        dim=env.dim,
        generation=g,
        deadline=deadline,
        sample=copy_repo.sample_set,
    )
    if trained is None:
        return await _one_cluster(t, sum(rows.values()))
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
        clusters=len(trained.ids) - len(ivf.empty_ids(trained.ids, trained.matrix)),
        rows=domain.clustered_rows(trained.runs, rows),
        sample_rows=trained.sample_rows,
        **{domain.SETS: domain.detail_of(trained.runs)},
    )
    t.log("trained", generation=g, sets=len(trained.runs), clusters=d["clusters"])
    await t.write(vi.CLUSTERING)
    return None


async def _generation(
    t: _Turn,
    generation: int,
    runs: Sequence[domain.SetRun],
    *,
    fresh: Mapping[int, int] | None = None,
) -> dict[int, ivf.Centroids] | None:
    """Each clustered set's centroids of `generation`, which the build may have written
    in this same turn (`vector_centroids.read_generation` reads them with sequential
    consistency). None when the store holds it no more, or holds no cluster of some
    set: an erasure deleted it."""
    held = await vector_centroids.read_generation(
        t.org, t.target, _CLASS, DERIVED_SCOPE, model=t.env.model, generation=generation
    )
    if held is None:
        return None
    cents = domain.by_set(generation, held.ids, held.matrix, held.rows, runs, fresh=fresh)
    return cents if all(run.set_id in cents for run in runs) else None


async def _rewrite(t: _Turn) -> str | None:
    """Move the rows of each clustered set that no cluster of its run holds into their
    nearest one, set by set, each set read as a key range of its own
    (`copy_repo.rewrite_set_rows`), then go on to `verify`. A generation an erasure
    deleted since it was trained is trained again."""
    d = t.detail
    runs = t.runs
    cents = await _generation(t, int(d["generation"]), runs)
    if cents is None:
        d["phase"] = vi.PHASE_TRAIN
        return None
    for run in runs:
        done = await vector_ivf_build.move_rows(
            t,
            cents[run.set_id],
            (run.first, run.last),
            value=vi.CLUSTERING,
            read=functools.partial(_set_rows, t, run),
        )
        if done is None:
            return "waiting"
        if not done:
            return await t.write(vi.CLUSTERING)
    d["phase"] = vi.PHASE_VERIFY
    await t.write(vi.VERIFYING)
    return None


async def _set_rows(t: _Turn, run: domain.SetRun, rows: int) -> list[dict[str, Any]]:
    """The next `rows` rows of the run's set that no cluster of the run holds."""
    return await copy_repo.rewrite_set_rows(
        t.org,
        t.namespace,
        model=t.env.model,
        dim=t.env.dim,
        set_id=run.set_id,
        ids=(run.first, run.last),
        rows=rows,
    )


# The neighbours of a vector as a check measures them: each memory key and its distance.
Neighbours = dict[copy_repo.FactKey, float]
# A recall check's sampled stored vector: its set and key (`copy_repo.SetKey`) and vector.
Sampled = tuple[copy_repo.SetKey, list[float]]


def _neighbours(rows: Sequence[Mapping[str, Any]], own: Sequence[str]) -> Neighbours:
    """The first `vi.RECALL_NEIGHBOURS` memory keys of a candidate read, nearest first,
    each with its distance, the sampled row's own key left out."""
    out: Neighbours = {}
    for r in rows:
        key = copy_repo.fact_key(r)
        if key == tuple(own):
            continue
        out[key] = float(r["distance"])
        if len(out) == vi.RECALL_NEIGHBOURS:
            break
    return out


async def check_recall(
    t: _Turn,
    clusters: domain.ShadowClusters,
    runs: Sequence[domain.SetRun],
    rows: Mapping[int, int],
    *,
    spent: Callable[[], bool],
) -> domain.Recall:
    """Recall@10 of the clustered read of the sampled stored vectors of each clustered
    set (`recall_reference`) against the exact neighbours of each among the rows of its
    scope the label predicate gives a reader of that set alone. The clustered read is a
    search's (`domain.ranges`): set 0 whole, the set's fresh tier, its emptied clusters
    and its probed clusters nearest the vector, clamped, codes first, from the probes
    and multiplier the detail holds (the settings' at least). Below the floor
    (`vi.RECALL_FLOOR_METHOD`) the multiplier doubles to its cap, and every sample is
    read again, then the probes while they widen the read of some set
    (`vector_ivf_build.widens`), and only the samples of the sets they widen are read
    again; `spent()` ends the check `spent`, and the reference kept in the detail goes on
    in the next."""
    d = t.detail
    probes = max(settings.vector_ivf_probes, int(d.get("probes") or 0))
    multiplier = max(settings.vector_ivf_codes_multiplier, int(d.get("codes_multiplier") or 0))
    reference = await recall_reference(t, runs, rows, seed=clusters.generation, spent=spent)
    if reference is None:
        return domain.Recall(probes, None, SPENT, multiplier)
    sample, exact = reference
    held = {t.namespace: clusters}
    scan_rows = thresholds.scan_rows(_CLASS)
    # Each sampled vector's exact neighbours found and wanted, at its set's widest read.
    found = [(0, 0)] * len(sample)
    widened = {key[0] for key, _vector in sample}
    recall: float | None = None
    while True:
        if spent():
            return domain.Recall(probes, recall, SPENT, multiplier)
        for i, ((key, vector), near) in enumerate(zip(sample, exact, strict=True)):
            if key[0] not in widened:
                continue
            whole, probed = domain.ranges(
                domain.reader_of(t.namespace, key[0]),
                held,
                vector,
                probes=probes,
                scan_rows=scan_rows,
            )
            read = await copy_repo.shadow_candidates(
                t.org,
                model=t.env.model,
                scope=key[1],
                vector=vector,
                pairs=whole,
                clusters=probed,
                count=vi.CANDIDATE_COUNT,
                multiplier=multiplier,
                seconds=vi.FILL_SECONDS,
            )
            found[i] = vi.neighbours_found(_neighbours(read, key[2:6]), near)
        recall = vi.recall(sum(got for got, _of in found), sum(of for _got, of in found))
        if recall >= vi.RECALL_FLOOR_METHOD:
            return domain.Recall(probes, recall, PASSED, multiplier)
        if multiplier < vector_ivf_build.MAX_CODES_MULTIPLIER:
            # A longer shortlist changes the read of every set: `widened` holds them all
            # until the probes double.
            multiplier = min(vector_ivf_build.MAX_CODES_MULTIPLIER, multiplier * 2)
            continue
        widened = {
            s
            for s in widened
            if (cents := clusters.by_set.get(s)) is not None
            and vector_ivf_build.widens(cents, probes)
        }
        if not widened:
            return domain.Recall(probes, recall, vi.FAILED, multiplier)
        probes *= 2


async def recall_reference(
    t: _Turn,
    runs: Sequence[domain.SetRun],
    rows: Mapping[int, int],
    *,
    seed: int,
    spent: Callable[[], bool],
) -> tuple[list[Sampled], list[Neighbours]] | None:
    """A recall check's sampled live rows of each clustered set
    (`domain.sample_shares` of `vi.RECALL_SAMPLE_VECTORS`, by the sets' `rows`), drawn
    under `seed`, and the exact neighbours of each at full precision among the rows of
    its scope in set 0 and its set. The keys and the neighbours read so far are kept in
    the detail (`RECALL_REFERENCE`), so a check the pass's budget cut goes on with them
    while the copy still holds every sampled row live in its set; else it samples again.
    At least one exact read a turn once sampled; None until every one is read."""
    d = t.detail
    keys, exact = _kept_reference(d.get(RECALL_REFERENCE))
    sample: list[Sampled] = []
    if keys:
        vectors = await copy_repo.set_recall_vectors(
            t.org, t.namespace, model=t.env.model, keys=keys
        )
        sample = [(k, vectors[k]) for k in keys if k in vectors]
    if not keys or len(sample) != len(keys):
        if spent():
            return None
        sample = []
        for set_id, n in domain.sample_shares(runs, rows, vi.RECALL_SAMPLE_VECTORS).items():
            sample += await copy_repo.set_recall_sample(
                t.org,
                t.namespace,
                model=t.env.model,
                dim=t.env.dim,
                set_id=set_id,
                vectors=n,
                seed=seed,
            )
        exact = []
    for done, (key, vector) in enumerate(sample[len(exact) :]):
        if done and spent():
            break
        found = await copy_repo.shadow_candidates(
            t.org,
            model=t.env.model,
            scope=key[1],
            vector=vector,
            pairs=domain.reader_of(t.namespace, key[0]),
            count=4 * (vi.RECALL_NEIGHBOURS + 1),
            multiplier=None,
            seconds=vi.FILL_SECONDS,
            exact=True,
        )
        exact.append(_neighbours(found, key[2:6]))
    d[RECALL_REFERENCE] = {
        "keys": [list(key) for key, _vector in sample],
        "exact": [[[*key, distance] for key, distance in near.items()] for near in exact],
    }
    return (sample, exact) if len(exact) == len(sample) else None


def _kept_reference(held: object) -> tuple[list[copy_repo.SetKey], list[Neighbours]]:
    """The sampled keys and the exact neighbours a build row's detail keeps; none for a
    detail that keeps none, or keeps what is not one."""
    if not isinstance(held, dict):
        return [], []
    try:
        keys: list[copy_repo.SetKey] = [
            (int(s), str(sc), str(a), str(u), str(se), str(k), int(v), str(leg))
            for s, sc, a, u, se, k, v, leg in held.get("keys") or ()
        ]
        exact = [
            {(str(a), str(u), str(s), str(k)): float(dist) for a, u, s, k, dist in near}
            for near in held.get("exact") or ()
        ]
    except (TypeError, ValueError):
        return [], []
    return keys, exact[: len(keys)]


async def _verify(t: _Turn) -> str:
    """Check the generation's recall (`check_recall`), then serve it or fail the build.
    A check the pass's budget cut keeps what it found in the detail and goes on from
    there in a later pass."""
    env, d = t.env, t.detail
    g, runs = int(d["generation"]), t.runs
    sizes, rows = await t.set_sizes()
    fresh = {r.set_id: (sizes.get(r.set_id) or {}).get(0, 0) for r in runs}
    cents = await _generation(t, g, runs, fresh=fresh)
    if cents is None:
        d["phase"] = vi.PHASE_TRAIN
        d.pop(RECALL_REFERENCE, None)
        return await t.write(vi.CLUSTERING)
    checked = await check_recall(t, domain.ShadowClusters(g, cents), runs, rows, spent=env.spent)
    d.update(probes=checked.probes, codes_multiplier=checked.multiplier)
    if checked.recall is not None:
        d["recall"] = checked.recall
    if checked.verdict == SPENT:
        # A check stamps no start, so an erasure may have deleted the build row since the
        # turn read it: a check a reset outlived writes back nothing, whose reference
        # holds keys of the shadow's memories.
        if not await t.still_asked():
            return "waiting"
        return await t.write(vi.VERIFYING)
    if checked.verdict == PASSED:
        return await _serve(t, fresh)
    return await _fail(t, vi.RECALL_CHECK_FAILED)


async def _serve(t: _Turn, fresh: Mapping[int, int]) -> str:
    """Name the generation in the `generation` row, with its sets' runs, the probes and
    multiplier its check settled on and each set's fresh tier, and write the build
    `ready`; `waiting` when a reset since the check began asks for no more of it. The
    stamp drops the recall reference."""
    d = t.detail
    if not await t.stamp_start(vi.VERIFYING):
        return "waiting"
    g = int(d["generation"])
    counted = domain.fresh_detail(fresh)
    record = {
        domain.SETS: d[domain.SETS],
        "probes": d.get("probes"),
        "codes_multiplier": d.get("codes_multiplier"),
        "recall": d.get("recall"),
        "clusters": d.get("clusters"),
        domain.FRESH: counted,
    }
    await index_state.write_slot(
        MEMORY_INDEX,
        t.org,
        t.target,
        methods.MEMORY_SHADOW_GENERATION_SLOT,
        methods.generation_value(g, secrets.token_hex(4)),
        detail=json.dumps(record, sort_keys=True),
        stamp=("trained_at",),
        actor=MEMORY_INDEX.actor,
    )
    for key in ("phase", "rewritten", "reason"):
        d.pop(key, None)
    d.update({_PRUNE: g, domain.FRESH: counted})
    t.log("serves", generation=g, recall=d.get("recall"), probes=d.get("probes"))
    return await t.write(vi.READY, vi.READY_AT, vi.AUDITED_AT)


async def _fail(t: _Turn, reason: str) -> str:
    """Write the build failed for `reason`, counted under the copy: the shadow, which
    serves no generation while it builds, is scanned until the build begins again. The
    stamp drops the recall reference."""
    d = t.detail
    if not await t.stamp_start(vi.VERIFYING):
        return "waiting"
    d[_PRUNE] = int(d["generation"]) + 1
    d.pop("phase", None)
    d["reason"] = reason
    t.log("failed", reason=reason, recall=d.get("recall"), probes=d.get("probes"))
    written = await t.write(vi.FAILED)
    build.record_failed(FACTS.table_name, reason)
    return written


async def _purge(t: _Turn) -> str:
    """A purge request since the build began: name no generation and delete the scope's
    centroids, which may hold the mean of a vector the request removed, then begin the
    build again, whose fill deletes every dead row, the purged versions' among them. The
    stamp drops a fill's cursor or a check's recall reference."""
    if not await t.stamp_start(t.state.build):
        return "waiting"
    if t.serving:
        await t.unserve()
    with governance_journal.not_journalled("vector_index.ivf_build"):
        await vector_centroids.delete_other_generations(
            t.org, t.target, _CLASS, DERIVED_SCOPE, generation=0
        )
    t.log("begins again for a purge")
    return await _begin(t)


async def _settled(t: _Turn) -> str:
    """A ready or failed build: once no read can route by them, delete the generations
    below the one it served, or the one it failed, but the serving one; begin a failed
    build again `vector_ivf_build.FAILED_RETRY_SECONDS` after its last write; begin a
    ready one again whose `generation` row names none; look again hourly (`_audit`)."""
    state, d = t.state, t.detail
    if _PRUNE in d and state.build_age_ms >= build.unread_after_ms():
        with governance_journal.not_journalled("vector_index.ivf_build"):
            await vector_centroids.delete_generations_below(
                t.org,
                t.target,
                _CLASS,
                DERIVED_SCOPE,
                generation=int(d.pop(_PRUNE)),
                keep=t.serving,
            )
        # The write reads no reset: it keeps no cursor of a look the budget cut.
        t.drop_memory_keys()
        return await t.write(state.build)
    if state.build == vi.FAILED:
        if state.build_age_ms < vector_ivf_build.FAILED_RETRY_SECONDS * 1000:
            return vi.FAILED
        t.log("begins again after its failure")
        return await _begin(t)
    if d.get("reason") != ONE_CLUSTER and not t.serving:
        t.log("begins again: its generation is named in no row")
        return await _begin(t)
    if state.ages_ms.get(vi.AUDITED_AT, state.build_age_ms) < vi.AUDIT_SECONDS * 1000:
        return vi.READY
    return await _audit(t)


async def _audit(t: _Turn) -> str:
    """The hourly look at a ready shadow: copy the heads a write left out, a range at a
    time from the cursor the passes before reached (`_walk`), then once the walk ended
    delete the dead rows past their share; begin again once a set no cluster takes
    reaches the threshold, a clustered set's fresh tier holds more rows than its clusters
    or costs a read probes the clamp kept for the set's recall check, whose fresh tier
    the `generation` row records from the serve (`domain.probes_cut`: no assignment
    drains a shadow's fresh tier), or the store lost the serving generation; else write
    each clustered set's fresh tier counted now and stamp the look, so the next is an
    hour on. A walk the pass's budget cut keeps its cursor (`_cut`) and stamps no look,
    so the next pass still finds the look due and walks on from there."""
    walked = await _walk(t, vi.READY)
    if walked is None:
        return "waiting"
    cursor, ended = walked
    if not ended or t.env.spent():
        return await _cut(t, cursor, vi.READY)
    await vector_ivf_build.delete_dead(t, fill=False)
    sizes, rows = await t.set_sizes()
    named = t.row(methods.MEMORY_SHADOW_GENERATION_SLOT)
    checked = domain.fresh_rows(dict(named.get("detail") or {}), {}, t.serving)
    clustered = {r.set_id for r in t.runs}
    grown = {r.set_id for r in _plan(t, rows, first=1)} - clustered
    probes = max(settings.vector_ivf_probes, int(t.detail.get("probes") or 0))
    scan_rows = thresholds.scan_rows(_CLASS)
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
    t.detail[domain.FRESH] = domain.fresh_detail(
        {s: (sizes.get(s) or {}).get(0, 0) for s in clustered}
    )
    return await t.write(vi.READY, vi.AUDITED_AT)


async def _retire(t: _Turn) -> str:
    """A target whose shadow's method is not `ivf` any more: its `generation` row names
    no generation, then, once every write and every read that took the `method` row it
    replaced has ended, the shadow's copy rows and every centroid of the scope are
    deleted and the build row emptied."""
    if t.serving:
        await t.unserve()
        return "retiring"
    hold_ms = max(build.whole_after_ms(), build.unread_after_ms())
    if t.method_age_ms < hold_ms or not t.unread():
        return "retiring"
    pass_context.check_stop()
    with governance_journal.not_journalled("vector_index.ivf_build"):
        await copy_repo.delete_namespace(FACTS.copy, t.org, t.namespace)
        await vector_centroids.delete_other_generations(
            t.org, t.target, _CLASS, DERIVED_SCOPE, generation=0
        )
    t.detail = {}
    await t.write("")
    t.log("retired")
    return "retired"


# --- the read ---

# The target's rows a read of a shadow's clusters routes by (`shadow_routers`).
ROWS: Final = shadow_routers.ShadowRows(
    MEMORY_INDEX,
    _CLASS,
    methods.MEMORY_SHADOW_GENERATION_SLOT,
    methods.MEMORY_SHADOW_BUILD_SLOT,
)


def serving(shadow: str, values: index_state.SlotValues | None) -> str | None:
    """The value of the shadow's target's `generation` row in the org's state `values`
    that a read of the shadow routes by, while its derived scope serves its clusters
    (`methods.method_from`): '' for a shadow served as one cluster, whose sets a read
    takes whole. None when the scope does not serve them, or the state is unread: the
    shadow's memories are scanned."""
    held = methods.method_from(values, shadow, _CLASS)
    if values is None or held.serving != vi.IVF:
        return None
    if not held.generation:
        return ""
    return values.get((naming.target_of(shadow), methods.MEMORY_SHADOW_GENERATION_SLOT), "")


async def clusters_of(
    org: str, shadow: str, *, model: str, value: str
) -> domain.ShadowClusters | None:
    """The shadow's clusters of `model` that its target's `generation` row names while it
    holds `value` (`serving`), from the process's cache (`shadow_routers`); None for ''
    or a generation that cannot be read, whose sets a read takes whole."""
    return await shadow_routers.clusters_of(
        ROWS, org, naming.target_of(shadow), model=model, value=value
    )


def multiplier_of(clusters: domain.ShadowClusters | None) -> int:
    """The codes multiplier a read of a shadow serving `clusters` takes: the largest its
    check settled on, the setting's at least."""
    settled = [c.codes_multiplier for c in clusters.by_set.values()] if clusters else []
    return max([settings.vector_ivf_codes_multiplier, *settled])


async def routed(
    shadow: str,
    pairs: Sequence[tuple[str, int]],
    clusters: domain.ShadowClusters | None,
    vector: Sequence[float],
) -> tuple[list[tuple[str, int]], list[tuple[str, int, int]]]:
    """The key ranges a search of the shadow's (shadow, set id) `pairs` reads: those of
    its clustered sets, routed by `vector` within each set by the `clusters` it serves
    (`domain.ranges`), and every other pair whole."""
    if clusters is None:
        return list(pairs), []
    # A product over each set's centroids: off the event loop.
    return await asyncio.to_thread(
        domain.ranges,
        pairs,
        {shadow: clusters},
        vector,
        probes=settings.vector_ivf_probes,
        scan_rows=thresholds.scan_rows(_CLASS),
    )


async def source_set_rows(org: str, target: str, *, model: str) -> dict[int, int]:
    """The copy rows each label set of the target's derived shadow takes once its build
    fills it (`copy_repo.set_source_rows`): what a dry run plans its clusters over."""
    return await copy_repo.set_source_rows(org, naming.shadow_of(target), model=model)


async def copy_set_rows(org: str, shadow: str, *, model: str) -> dict[int, int]:
    """The copy rows of `model` each label set of the shadow holds (`_Turn.set_sizes`):
    what its build plans by once it filled the copy, which every writer keeps while the
    method row says `ivf`, read from the copy's key prefix in place of the shadow's
    memories (`source_set_rows`)."""
    return domain.rows_by_set(await copy_repo.set_sizes(org, shadow, model=model))
