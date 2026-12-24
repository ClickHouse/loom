"""The copy back-fill: every document namespace's existing vectors copied once into its
coded copy (`loom.chunk_ivf`), so a search rescores from the copy, not from
`loom.chunks`, once the namespace's copy is complete (`vector_index_read`).

A chunk write takes its copy row once every live replica runs the copy's migration
(`chunk_writes`). The rows written before that are copied here, after the `hnsw` and
`ivf` turns of the same pass and inside its budget (`vector_index_build`):

- **Gate.** Nothing starts until every live replica of every deployment runs the
  back-fill's gate migration (`machines.fleet_at_cached`), past the copy's and the
  centroids' ones, so every erasure in the fleet waits out its batches and trainings and
  forgets the clusters it trains, and every writer writes copy rows. The fleet's own
  read of the heartbeats answers in the workers child too, which keeps no replica list.
  Until then a pass reads only the order and the copies' rows, to count the namespaces
  `waiting`.
- **Order.** The namespaces that hold vectors of the serving model
  (`vi.COPY_NAMESPACES`), the most searched over the last week first (the searches
  their read receipts name), then the largest; read again once a day. A deployment
  that keeps no receipts, or whose receipts cannot be read, orders by rows alone; an
  order that cannot be read is tried again after `ORDER_RETRY_SECONDS`.
- **Admission.** A namespace's copy is a build in flight from its start until it is
  `ready`, counted beside the `hnsw` and `ivf` builds of both index workers' passes
  (`held_flights`), whose slots it shares (`budget.Flights`). The walks under way go on
  first, as many as the slots allow; past the deployment's or the org's bound the rest
  wait, and so does a namespace in order whose org has no slot free, while the next
  one whose org has a slot starts. A namespace counts its rows before it takes a slot:
  one that holds none any more takes none, and leaves the order. The checks of ready
  copies run before the walks, which go on until the pass's budget is spent: a check
  runs only while its org has a slot free, and a repair it begins takes one before any
  queued namespace and walks in the same pass. A derived shadow is never walked and holds
  no slot; its copy row, which a build that does not know shadows may write during a
  rolling upgrade, is emptied (`_clear_shadows`).
- **Train first.** A namespace whose `method` row says `hnsw`, with at least the scan
  threshold of live rows (`thresholds.scan_rows`) and no serving generation, trains its
  centroids on a sample of its chunks before its first batch, so each vector is written
  once, into its cluster. Every other namespace is copied as one cluster, and so is one
  whose sample is read too late for a batch's insert to begin, or that no longer trains
  first when its walk takes its turn. An `ivf` namespace is its build's
  (`vector_ivf_build`), which trains first the same way.
- **Walk.** `vector_copy_fill.walk`, for every admitted namespace at once, until the
  pass's budget is spent; each batch and each training stamps its start on the
  `copy/documents` row first, where an erasure waits it out, and a training whose
  centroids are written past that wait deletes them. One namespace trains at a time: a
  training holds its sample in memory and takes its band from those the pass holds.
- **Check.** Once a trained namespace's copy is `ready`, its generation first moves,
  under the namespace's clusters lease, to the means of the copy rows each of its
  clusters holds, as a new generation with the same ids that the copy's row names
  (`vector_ivf_build.of_members`): the training's last mean step took each sample row by
  the centroids before it, and the walk put each row under its nearest final one, so an
  erasure's re-centre of the clusters that hold a user's rows could miss a centroid
  computed from one. Then the recall of its clustered read is checked as the `ivf` build
  checks its own, from the probes and multiplier the checks before reached. At the
  floor its `generation` row names the generation and the cluster ids the copy's rows
  are filed under, under the lease, which reads and writers route by once the
  namespace's method says `ivf`, and whose ids its `ivf` build keeps, so the rows are
  not moved again; below, the generation is deleted and the copy stays one cluster.
  These deletes, and the walk's of centroids written too late, run on the `ivf` build's
  journal path `vector_index.ivf_build`, which records none.
- **Repair.** A ready namespace is checked hourly (`vi.AUDIT_SECONDS` after its last
  clean check, or after it became ready) for a live chunk row written since that check
  that has no copy row. One found writes `backfilling` again (`copy_rows_missing`):
  searches read `loom.chunks` at once, and the walk copies what is missing. A clean
  check counts the namespace's live rows again into the row's `total`, by which a
  search decides whether to read the whole copy (`vector_index_read`).
- **Erasure.** A user erasure deletes the centroids the back-fill trained and no read
  serves yet for the namespaces it reaches (`trained_namespaces`), which may be means of
  a sample that holds the user's vectors, and first the copy's row of each forgets the
  generation the back-fill trained (`forget_clusters`). The copy is read as one cluster
  from then on; a walk by the generation begins no batch once its centroids are gone,
  and a walk or a check that finds them gone drops the generation from the copy's row.
  A generation that serves is re-centred from the rows left instead
  (`vector_ivf_maintenance`).

With every index turned off for the deployment (the memory budget at 0) copies still
fill, since a copy holds no cache, but no centroids are trained, and `ivf` namespaces
are filled here as one cluster. The back-fill's reads run at the background traffic
class the worker's task is bound to, and so do the batches copied inside ClickHouse
(`copy_repo.fill_copy`); the rows a clustered batch inserts and the state writes carry
no class. The pass counts the namespaces by their copy's state for the
`loom.vector_index.copy_namespaces` gauge (`budget.record_copy_counts`), and records its
seconds and the rows its walks copied in its outcome (`copy.seconds`, `copy.rows`). The
rows are an upper bound: a batch copied inside ClickHouse counts every row of the
addresses it walked, though a writer may have copied some of them already.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, get_args

from server.auth import machines
from server.core import governance_journal, org_registry
from server.core.ch import decision_reads, get_client, own_write_reads, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import budget, build, ivf, methods, thresholds
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexSpec, IndexState
from server.embedding import get_embedder
from server.knowledge.app import (
    ivf_routers,
    vector_copy_fill,
    vector_ivf_build,
    vector_ivf_maintenance,
)
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_copy import COPY_BACKFILL_MIGRATION, CopyState
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_copy as copy_repo
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.copy"
COPY_SLOT: Final = methods.COPY_SLOT
GENERATION_SLOT: Final = methods.GENERATION_SLOT
# The window of searches the order is read over.
# not a setting: the order only decides which copy is complete first
READ_SHARE_DAYS: Final = 7
# How long one order is kept.
# not a setting: the order only decides which copy is complete first
ORDER_SECONDS: Final = 86_400.0
# How long an order that could not be read waits before the next read, the last order
# read kept meanwhile.
# not a setting: an aggregate over the deployment is not run again every pass
ORDER_RETRY_SECONDS: Final = 900.0
CHECKED_TO: Final = vector_copy_fill.CHECKED_TO
COPY_ROWS_MISSING: Final = "copy_rows_missing"
EMPTY: Final = "empty"
WAITING: Final = "waiting"
COPY_STATES: Final[tuple[CopyState, ...]] = get_args(CopyState)
# The keys of a copy's row that come from its trained generation and its recall check.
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
_CLASS: Final = "documents"


@dataclass(frozen=True)
class Ranked:
    """A namespace in the back-fill's order: its searches over the window, and its live
    rows that carry a vector of the serving model."""

    org: str
    namespace: str
    reads: int
    rows: int


# The order this process read last: until when it is kept (`time.monotonic()`), for
# which model, and the namespaces in order.
_order: tuple[float, str, list[Ranked]] | None = None


def reset() -> None:
    """Tests only."""
    global _order
    _order = None


def rank(rows: Mapping[tuple[str, str], int], reads: Mapping[tuple[str, str], int]) -> list[Ranked]:
    """The namespaces of `rows` in the back-fill's order: most searched, then most rows,
    then by name. A namespace with no receipt counts no search."""
    ranked = [
        Ranked(org, ns, int(reads.get((org, ns), 0)), int(n)) for (org, ns), n in rows.items()
    ]
    ranked.sort(key=lambda r: (-r.reads, -r.rows, r.org, r.namespace))
    return ranked


async def order(model: str) -> list[Ranked]:
    """The back-fill's order for `model`, read at most once per `ORDER_SECONDS`. When
    the namespaces cannot be read, the last order of the model (none before the first)
    is kept for `ORDER_RETRY_SECONDS`; when the searches cannot be read, the namespaces
    are ordered by rows alone."""
    global _order
    now = time.monotonic()
    if _order is not None and _order[1] == model and now < _order[0]:
        return _order[2]
    try:
        rows = await copy_repo.copy_namespaces(model=model)
    except Exception as e:  # noqa: BLE001 — an unread order must not fail the worker's pass
        held = _order[2] if _order is not None and _order[1] == model else []
        _order = (now + ORDER_RETRY_SECONDS, model, held)
        pass_context.note_failure(e, "copy order")
        log.warning("copy back-fill: the order stays as it was: %s", error_summary(e))
        return held
    try:
        reads = await copy_repo.read_shares(days=READ_SHARE_DAYS)
    except Exception as e:  # noqa: BLE001 — unread searches leave the order by rows
        reads = {}
        pass_context.note_failure(e, "copy order")
        log.warning("copy back-fill: the order is by rows alone: %s", error_summary(e))
    ranked = rank(rows, reads)
    _order = (now + ORDER_SECONDS, model, ranked)
    return ranked


def _unlist(names: Collection[tuple[str, str]]) -> None:
    """Drop `names` from the order this process keeps: namespaces that hold no live
    row of its model any more take no turn until the order is read again."""
    global _order
    if names and _order is not None:
        until, model, ranked = _order
        _order = (until, model, [r for r in ranked if (r.org, r.namespace) not in names])


async def gate_open() -> bool:
    """Whether copies may begin: every live replica of every deployment runs the
    back-fill's gate migration, whose erasure waits out its batches and trainings and
    deletes the clusters it trains. The migration follows the copy's, so every writer
    writes copy rows by then."""
    return await machines.fleet_at_cached(COPY_BACKFILL_MIGRATION)


def state_of(value: str, detail: Mapping[str, Any], *, model: str, gate: bool) -> CopyState:
    """The state a namespace's `copy/documents` row puts it in, for `model`: `ready` or
    `backfilling` for a copy of the model, else `queued`, or `waiting` while the gate
    is shut."""
    if detail.get("model") == model and value == vi.READY:
        return "ready"
    if detail.get("model") == model and value == vi.BACKFILLING:
        return "backfilling"
    return "queued" if gate else "waiting"


def count_states(
    names: Iterable[tuple[str, str]],
    slots: Mapping[tuple[str, str], tuple[str, Mapping[str, Any]]],
    *,
    model: str,
    gate: bool,
) -> dict[str, int]:
    """The namespaces of `names` in each of `COPY_STATES`, by their copy's row in
    `slots` (value and detail by (org, namespace))."""
    counts: dict[str, int] = dict.fromkeys(COPY_STATES, 0)
    for key in names:
        value, detail = slots.get(key, ("", {}))
        counts[state_of(value, detail, model=model, gate=gate)] += 1
    return counts


async def _copy_slots(ch: Any = None) -> dict[tuple[str, str], tuple[str, Mapping[str, Any]]]:
    """Every namespace's `copy/documents` row: its value and detail, by (org, namespace)."""
    rows = await index_state.read_slots(DOCUMENT_INDEX, [COPY_SLOT], ch=ch)
    return {(str(r["org"]), str(r["namespace"])): (str(r["value"]), r["detail"]) for r in rows}


async def census(model: str, *, ch: Any = None) -> dict[str, int]:
    """The namespaces that hold vectors of `model` in each of `COPY_STATES`, read now:
    the line `loom doctor` prints. The gate is read on `ch` too, uncached."""
    client = ch or get_client()
    names = await copy_repo.copy_namespaces(model=model, ch=client)
    slots = await _copy_slots(client)
    gate = await machines.fleet_at(client, COPY_BACKFILL_MIGRATION)
    return count_states(names, slots, model=model, gate=gate)


def summary(counts: Mapping[str, int]) -> tuple[bool, str]:
    """Whether every namespace's copy is ready, and the line that says how many are:
    `N of M namespaces ready (backfilling x, queued y)`."""
    total = sum(counts.values())
    ready = int(counts.get(vi.READY, 0))
    rest = [
        f"{state} {counts[state]:,}"
        for state in (vi.BACKFILLING, vi.QUEUED, WAITING)
        if counts.get(state)
    ]
    line = f"{ready:,} of {total:,} namespaces ready"
    return ready == total, f"{line} ({', '.join(rest)})" if rest else line


def _log(what: str, org: str, namespace: str, **facts: Any) -> None:
    log.info(
        "copy back-fill %s/%s %s %s",
        log_value(org),
        log_value(namespace),
        what,
        " ".join(f"{k}={log_value(v)}" for k, v in facts.items()),
    )


def _owned(state: IndexState, *, off: bool) -> bool:
    """Whether the namespace's copy is its `ivf` build's: its method is `ivf` and the
    builds run."""
    return not off and state.method == vi.IVF


def _unclustered(detail: Mapping[str, Any]) -> dict[str, Any]:
    """A copy row's detail with no trained generation: the copy as one cluster."""
    return {k: v for k, v in detail.items() if k not in _CLUSTERS}


async def held_flights(states: Mapping[IndexSpec, Sequence[IndexState]]) -> list[str]:
    """The org of each copy the back-fill walks now: a `copy/documents` row that says
    `backfilling` of the serving model, of a namespace whose `ivf` build does not hold
    its copy (by the document states among `states`, every index's by its spec). Each
    is a build in flight, which every turn of both index workers' passes counts beside
    its own (`build.Plane.held_flights`). A row of another model, or of a derived shadow
    (`vector_copy.holds`), is a walk no pass goes on with: it holds no slot. None while
    the gate is shut: only the `ivf` builds fill copies then."""
    if not await gate_open():
        return []
    off = budget.switched_off()
    builds = {(s.org, s.namespace) for s in states.get(DOCUMENT_INDEX, ()) if _owned(s, off=off)}
    model = get_embedder().model_name
    walks = await index_state.models_holding(DOCUMENT_INDEX, COPY_SLOT, vi.BACKFILLING)
    return [
        org
        for org, ns, held in walks
        if held == model and vector_copy.holds(ns) and (org, ns) not in builds
    ]


class _Pass:
    """One pass of the back-fill over the `ivf` build's reads (`vector_ivf_build.Pass`)."""

    def __init__(self, env: vector_ivf_build.Pass, states: Sequence[IndexState]) -> None:
        self.env = env
        self.model = env.model
        self.off = budget.switched_off()
        self.builds = {(s.org, s.namespace) for s in states if _owned(s, off=self.off)}
        # One training at a time (`_walk`).
        self.training = asyncio.Lock()

    def slot(self, org: str, namespace: str, slot: str = COPY_SLOT) -> tuple[str, dict[str, Any]]:
        return self.env.slot(org, namespace, slot)


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """One pass of the back-fill, after the `hnsw` and `ivf` turns over the same state
    read and the same orgs that take work (`build.AfterPass`), inside the budget of the
    worker's pass and taking its slots from the builds in flight those turns left
    (`after.flights`, which counted the copies under way). Its outcomes are named
    `copy.<outcome>`."""
    set_query_tag(QUERY_TAG)
    refused = after.refused
    if refused is None:
        return {}
    began = time.monotonic()
    model = get_embedder().model_name
    ranked = [r for r in await order(model) if org_registry.takes_work(r.org, refused)]
    if not await gate_open():
        # Nothing begins while the upgrade rolls: the copies' rows count its namespaces.
        listed = [(r.org, r.namespace) for r in ranked]
        budget.record_copy_counts(
            count_states(listed, await _copy_slots(), model=model, gate=False)
        )
        return {}
    p = _Pass(await vector_ivf_build.read_pass(after), after.states)
    await _clear_shadows(p, refused)
    names = _listed(p, ranked, refused)
    slots = {key: p.slot(*key) for key in names}
    budget.record_copy_counts(count_states(names, slots, model=model, gate=True))
    outcome: Counter[str] = Counter()
    walking = await _admitted(p, names, slots, outcome)
    for value, rows in await asyncio.gather(*(_turn(p, org, ns) for org, ns in walking)):
        outcome[f"copy.{value}"] += 1
        outcome["copy.rows"] += rows
    outcome["copy.seconds"] = round(time.monotonic() - began)
    return dict(outcome)


def _listed(
    p: _Pass, ranked: Sequence[Ranked], refused: Collection[str]
) -> dict[tuple[str, str], Ranked]:
    """The namespaces of the order, and each walk under way of the serving model that
    the order no longer lists, which goes on; never a derived shadow's."""
    names = {(r.org, r.namespace): r for r in ranked}
    for org, ns, slot in p.env.slots:
        if (
            slot == COPY_SLOT
            and (org, ns) not in names
            and vector_copy.holds(ns)
            and org_registry.takes_work(org, refused)
        ):
            if state_of(*p.slot(org, ns), model=p.model, gate=True) == vi.BACKFILLING:
                names[(org, ns)] = Ranked(org, ns, 0, 0)
    return names


async def _clear_shadows(p: _Pass, refused: Collection[str]) -> None:
    """Empty each derived shadow's copy row that holds anything. The copy holds no
    shadow's rows (`vector_copy.holds`), but a build that does not know shadows may begin
    a walk on one during a rolling upgrade; the row it leaves would otherwise read as a
    walk under way that no pass can go on with. A failure is noted, and the row is
    emptied on a later pass."""
    for org, ns, slot in p.env.slots:
        if slot != COPY_SLOT or vector_copy.holds(ns) or not org_registry.takes_work(org, refused):
            continue
        value, detail = p.slot(org, ns)
        if not value and not detail:
            continue
        try:
            await index_state.write_slot(
                DOCUMENT_INDEX, org, ns, COPY_SLOT, "", detail="{}", actor=DOCUMENT_INDEX.actor
            )
        except Exception as e:  # noqa: BLE001 — a shadow's row must not cost the others their walk
            _failed(e, org, ns)
        else:
            _log("emptied", org, ns)


async def _admitted(
    p: _Pass,
    names: Mapping[tuple[str, str], Ranked],
    slots: Mapping[tuple[str, str], tuple[str, Mapping[str, Any]]],
    outcome: Counter[str],
) -> list[tuple[str, str]]:
    """The namespaces of `names` (their copies' rows in `slots`) that walk this pass,
    with what the others ended the pass as counted in `outcome`. The walks under way go
    on first, as many as the slots allow. Then the checks of ready copies, before the
    walks spend the pass's budget: a repair that begins a walk takes its org's slot and
    walks now. Then the queued namespaces begin in order while their org has a slot
    free."""
    under_way: list[tuple[str, str]] = []
    queued: list[Ranked] = []
    ready: list[tuple[str, str]] = []
    for key, r in names.items():
        if key in p.builds:
            continue
        state = state_of(*slots[key], model=p.model, gate=True)
        if state == vi.BACKFILLING:
            under_way.append(key)
        elif state == vi.READY:
            ready.append(key)
        else:
            queued.append(r)
    walking = _resumed(p.env.flights, under_way)
    if waiting := len(under_way) - len(walking):
        outcome["copy.walk_waiting"] = waiting
    for org, ns in ready:
        if p.env.spent():
            break
        settled = await _settled(p, org, ns)
        outcome[f"copy.{settled}"] += 1
        if settled == COPY_ROWS_MISSING:
            walking.append((org, ns))
    empty: set[tuple[str, str]] = set()
    for r in queued:
        if p.env.spent() or p.env.flights.wait(r.org):
            outcome["copy.queued"] += 1
            continue
        if ended := await _start(p, r.org, r.namespace):
            outcome[f"copy.{ended}"] += 1
            if ended == EMPTY:
                empty.add((r.org, r.namespace))
            continue
        p.env.flights.take(r.org)
        walking.append((r.org, r.namespace))
    _unlist(empty)
    return walking


def _resumed(
    flights: budget.Flights, under_way: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The walks of `under_way` (in order) that go on this pass: as many as the builds
    in flight leave slots for once the walks themselves are not counted, so the walks
    of a pass keep to the bounds after one is lowered too. The rest stay `backfilling`
    without a walk, each still a build in flight that `flights` counts."""
    room = budget.Flights(
        max(0, flights.total - len(under_way)),
        flights.by_org - Counter(org for org, _ns in under_way),
    )
    resumed: list[tuple[str, str]] = []
    for org, ns in under_way:
        if room.wait(org) is None:
            room.take(org)
            resumed.append((org, ns))
    return resumed


async def _start(p: _Pass, org: str, namespace: str) -> str:
    """Begin the namespace's walk with its rows counted now, before it takes a slot: in
    phase `train` when it is to train first, else `walk`. '' once it is begun; else what
    it ends the pass as, with nothing written: `empty` for a namespace that holds no
    live row of the model any more, or `errors` for a failure, noted."""
    try:
        total = await copy_repo.chunk_rows(org, namespace, model=p.model)
        if not total:
            return EMPTY
        _value, detail = p.slot(org, namespace)
        if detail.get("model") not in (None, p.model):
            _log("begins again for the serving model", org, namespace, was=detail.get("model"))
        train = await _trains_first(p, org, namespace, total)
        await vector_copy_fill.begin(
            org,
            namespace,
            model=p.model,
            total=total,
            actor=DOCUMENT_INDEX.actor,
            phase=vi.PHASE_TRAIN if train else vector_copy_fill.PHASE_WALK,
        )
    except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their walk
        _failed(e, org, namespace)
        return "errors"
    _log("begins", org, namespace, rows=total, trains=train)
    return ""


async def _trains_first(p: _Pass, org: str, namespace: str, total: int) -> bool:
    """Whether the namespace trains its centroids before its first batch: its `method`
    row says `hnsw` (a namespace with none takes no build), it holds at least the scan
    threshold of rows and no serving generation, and the builds are on."""
    if p.off or total < thresholds.scan_rows(_CLASS):
        return False
    if methods.generation_of(p.slot(org, namespace, GENERATION_SLOT)[0]):
        return False
    state = await methods.method_for(org, namespace, _CLASS, spec=DOCUMENT_INDEX)
    return state.source != "default" and state.configured == vi.HNSW


def _failed(e: Exception, org: str, namespace: str) -> None:
    pass_context.note_failure(e, "copy back-fill")
    log.warning(
        "copy back-fill: %s/%s stays as it is: %s",
        log_value(org),
        log_value(namespace),
        error_summary(e),
    )


async def _turn(p: _Pass, org: str, namespace: str) -> tuple[str, int]:
    """One namespace's walk in this pass: what it left the copy as, and the rows the
    copy gained. A failure is noted and the namespace walks again next pass."""
    try:
        return await _walk(p, org, namespace)
    except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their walk
        _failed(e, org, namespace)
        return "errors", 0


async def _walk(p: _Pass, org: str, namespace: str) -> tuple[str, int]:
    began = time.monotonic()
    value, detail, _age = await vector_copy_fill.copy_state(org, namespace)
    if value == vi.BACKFILLING and detail.get("phase") == vi.PHASE_TRAIN:
        if await _trains_first(p, org, namespace, int(detail.get("total") or 0)):
            async with p.training:
                if p.env.spent():
                    return vi.BACKFILLING, 0
                detail = await _train(p, org, namespace, detail)
        else:  # it no longer trains first: the builds went off, or its method changed
            detail["phase"] = vector_copy_fill.PHASE_WALK
            detail = await vector_copy_fill.advance(
                org, namespace, detail, actor=DOCUMENT_INDEX.actor
            )
    cents = await _centroids(org, namespace, p.model, detail)
    if cents is None and detail.get("generation"):
        # An erasure deleted the generation: the rest of the copy is one cluster.
        detail = await vector_copy_fill.advance(
            org, namespace, _unclustered(detail), actor=DOCUMENT_INDEX.actor
        )
    copied = await copy_repo.copy_rows(org, namespace, model=p.model)
    stamp = vector_copy_fill.stamp_batches(org, namespace, actor=DOCUMENT_INDEX.actor)
    generation = 0 if cents is None else cents.generation

    async def before(row: dict[str, Any]) -> bool:
        # A walk by a generation an erasure deleted begins no batch by it. A batch that
        # ran across the erasure may have written the generation back to the row: the
        # next walk finds the centroids gone and drops it (`_centroids`).
        if generation and not await _stored(org, namespace, generation):
            return False
        return await stamp(row)

    value = await vector_copy_fill.walk(
        org,
        namespace,
        model=p.model,
        cents=cents,
        spent=p.env.spent,
        before=before,
        actor=DOCUMENT_INDEX.actor,
        copied=copied,
    )
    _value, after, _age = await vector_copy_fill.copy_state(org, namespace)
    rows = max(0, int(after.get("copied") or 0) - copied)
    if value == vi.READY:
        _log("ready", org, namespace, rows=rows, seconds=round(time.monotonic() - began, 1))
    return value, rows


async def _train(p: _Pass, org: str, namespace: str, detail: dict[str, Any]) -> dict[str, Any]:
    """Train the namespace's centroids on a sample of its chunks and give it a band; the
    walk then copies each row into its cluster. Its start is stamped on the copy's row
    first, as a batch's is. It trains only on a sample read within the time a batch has
    to begin its insert (`vector_copy_fill.INSERT_BY_SECONDS`), and stops
    `vi.COPY_TRAIN_SECONDS` after that time at the latest. An erasure waits out the
    row's starts for `vi.COPY_FILL_LIMIT_SECONDS`, then forgets the generation the
    copy's row names and deletes the namespace's centroids: centroids named past that
    wait, which such an erasure can have missed, are deleted again. A sample with no
    row, or one read too late, leaves the copy one cluster."""
    began = time.monotonic()
    read_by = began + vector_copy_fill.INSERT_BY_SECONDS
    detail = await vector_copy_fill.advance(
        org,
        namespace,
        _unclustered(detail),
        actor=DOCUMENT_INDEX.actor,
        stamp=(vi.FILL_STARTED_AT,),
    )
    g = await vector_ivf_build.next_generation(org, namespace)
    trained = await vector_ivf_build.train_sample(
        org,
        namespace,
        model=p.model,
        dim=p.env.dim,
        total=int(detail.get("total") or 0),
        generation=g,
        from_copy=False,
        deadline=read_by + vi.COPY_TRAIN_SECONDS,
        read_by=read_by,
    )
    detail["phase"] = vector_copy_fill.PHASE_WALK
    if trained is None:
        _log("copies as one cluster: no sample was read in time", org, namespace)
    else:
        clusters = await vector_ivf_build.write_trained(
            org, namespace, model=p.model, generation=g, trained=trained
        )
        band, held_by = await vector_ivf_build.band_of(p.env, org, namespace)
        # The keys a served generation records for the next training (`SERVED_FACTS`).
        detail.update(
            {
                methods.FILED_IDS: [int(trained.ids[0]), int(trained.ids[-1])],
                methods.CLUSTERS_CAPPED_BY: trained.capped,
            },
            generation=g,
            band=band,
            band_held_by=held_by,
            clusters=clusters,
            sample_rows=trained.sample_rows,
        )
        detail = await vector_copy_fill.advance(org, namespace, detail, actor=DOCUMENT_INDEX.actor)
        seconds = time.monotonic() - began
        if seconds <= vi.COPY_FILL_LIMIT_SECONDS:
            _log(
                "trained",
                org,
                namespace,
                generation=g,
                clusters=clusters,
                seconds=round(seconds, 1),
            )
            return detail
        await _delete_generations(org, namespace, below=g + 1)
        detail = _unclustered(detail)
        _log("copies as one cluster: its centroids were written too late", org, namespace)
    return await vector_copy_fill.advance(org, namespace, detail, actor=DOCUMENT_INDEX.actor)


async def _centroids(
    org: str, namespace: str, model: str, detail: Mapping[str, Any]
) -> ivf.Centroids | None:
    """The generation the namespace's walk copies by, as its row names it; None for a
    walk as one cluster, and for a generation that is gone (an erasure deleted it)."""
    g = int(detail.get("generation") or 0)
    if not g:
        return None
    held = await vector_centroids.read_generation(
        org, namespace, _CLASS, "", model=model, generation=g
    )
    return None if held is None else ivf_routers.centroids_of(held, g, detail)


async def _settled(p: _Pass, org: str, namespace: str) -> str:
    """A ready namespace: the recall check of the generation its walk copied by, when
    that is still to come, else the repair check when it is due; either only while its
    org has a build slot free, and a repair that begins the walk again takes it. What
    it left the copy as."""
    _value, detail = p.slot(org, namespace)
    check = bool(int(detail.get("generation") or 0)) and not methods.generation_of(
        p.slot(org, namespace, GENERATION_SLOT)[0]
    )
    checked_ms = _checked_ms(detail)
    if not check and not _repair_due(checked_ms):
        return vi.READY
    if p.env.flights.wait(org):
        return "check_waiting"
    try:
        if check:
            return await _check(p, org, namespace, detail)
        return await _repair(p, org, namespace, detail, checked_ms)
    except Exception as e:  # noqa: BLE001 — one namespace's check must not cost the others theirs
        pass_context.note_failure(e, "copy check")
        log.warning(
            "copy back-fill: the check of %s/%s waits for the next pass: %s",
            log_value(org),
            log_value(namespace),
            error_summary(e),
        )
        return "errors"


async def _check(p: _Pass, org: str, namespace: str, detail: dict[str, Any]) -> str:
    """Move the copy's generation to the means of its members once (`_to_members`), then
    check the recall of its clustered read, from the probes and multiplier the checks
    before it reached, and name its generation in the `generation` row at the floor,
    under the namespace's clusters lease; below it, delete the generation and keep the
    copy as one cluster. A check the pass's budget ends, or whose lease another holder
    keeps, keeps what it reached, with its sample, for the next."""
    if int(detail.get(vector_ivf_maintenance.OF_MEMBERS) or 0) != int(detail["generation"]):
        moved = await _to_members(p, org, namespace)
        if moved is None:
            return "check_waiting"
        detail = moved
    sizes = await copy_repo.cluster_sizes(org, namespace, model=p.model)
    cents = await _centroids(org, namespace, p.model, {**detail, "fresh_rows": sizes.get(0, 0)})
    if cents is None:  # an erasure deleted the generation
        await vector_copy_fill.rewrite_ready(
            org, namespace, _unclustered(detail), actor=DOCUMENT_INDEX.actor
        )
        return vi.READY
    g = cents.generation
    facts = dict(detail)
    checked = await vector_ivf_build.check_recall(
        org,
        namespace,
        cents,
        model=p.model,
        rows=sum(sizes.values()),
        detail=facts,
        spent=p.env.spent,
    )
    facts.update(probes=checked.probes, codes_multiplier=checked.multiplier)
    if checked.verdict == vector_ivf_build.SPENT:
        await vector_copy_fill.rewrite_ready(org, namespace, facts, actor=DOCUMENT_INDEX.actor)
        return vi.READY
    if checked.verdict == vector_ivf_build.PASSED:
        facts.update(recall=checked.recall, recall_strict=checked.strict)
        async with vector_ivf_maintenance.clusters_lease(
            org, namespace, wait_s=vector_ivf_maintenance.SERVE_WAIT_SECONDS
        ) as mine:
            if not mine:
                await vector_copy_fill.rewrite_ready(
                    org, namespace, facts, actor=DOCUMENT_INDEX.actor
                )
                return "check_waiting"
            facts.pop(vector_ivf_build.RECALL_REFERENCE, None)
            if not await vector_centroids.has_generation(org, namespace, _CLASS, "", g):
                # an erasure's re-centre deleted it, as no read served it yet
                await vector_copy_fill.rewrite_ready(
                    org, namespace, _unclustered(facts), actor=DOCUMENT_INDEX.actor
                )
                return vi.READY
            await vector_ivf_build.serve_generation(org, namespace, g, facts, sizes)
        if not await _still_trained(org, namespace, g, facts):
            return vi.READY
        if vector_ivf_build.RECALL_REFERENCE in detail:  # a check cut before kept its sample
            await vector_copy_fill.rewrite_ready(org, namespace, facts, actor=DOCUMENT_INDEX.actor)
        await _delete_generations(org, namespace, below=g)
        _log("serves its generation", org, namespace, generation=g, recall=checked.recall)
        return vi.READY
    await _delete_generations(org, namespace, below=g + 1)
    facts = _unclustered(facts)
    facts["reason"] = vi.RECALL_CHECK_FAILED
    await vector_copy_fill.rewrite_ready(org, namespace, facts, actor=DOCUMENT_INDEX.actor)
    _log("stays one cluster: its recall check failed", org, namespace, recall=checked.recall)
    return vi.READY


async def _to_members(p: _Pass, org: str, namespace: str) -> dict[str, Any] | None:
    """Under the namespace's clusters lease, so no erased row is read: the copy's trained
    generation made a new one with the same ids, each centroid at the mean of the copy
    rows its id holds (`vector_ivf_build.of_members`), and named on the copy's row, read
    now, which it returns. The row as it is when its generation is gone (an erasure
    deleted it); None while another holder keeps the lease."""
    async with vector_ivf_maintenance.clusters_lease(org, namespace) as mine:
        if not mine:
            return None
        _value, detail, _age = await vector_copy_fill.copy_state(org, namespace)
        cents = await _centroids(org, namespace, p.model, detail)
        if cents is None:
            return detail
        g = await vector_ivf_build.next_generation(org, namespace)
        trained = await vector_ivf_build.of_members(
            org,
            namespace,
            model=p.model,
            dim=p.env.dim,
            ids=cents.ids,
            capped=str(detail.get(methods.CLUSTERS_CAPPED_BY) or ""),
            seed=g,
        )
        clusters = await vector_ivf_build.write_trained(
            org, namespace, model=p.model, generation=g, trained=trained
        )
        detail |= {
            "generation": g,
            "clusters": clusters,
            "sample_rows": trained.sample_rows,
            vector_ivf_maintenance.OF_MEMBERS: g,
        }
        await vector_copy_fill.rewrite_ready(org, namespace, detail, actor=DOCUMENT_INDEX.actor)
    _log("moved its centroids to the means of their rows", org, namespace, generation=g)
    return detail


async def _delete_generations(org: str, namespace: str, *, below: int) -> None:
    """Delete the namespace's centroid generations numbered below `below`, on the `ivf`
    build's journal path: no read routes by them."""
    with governance_journal.not_journalled("vector_index.ivf_build"):
        await vector_centroids.delete_generations_below(
            org, namespace, _CLASS, "", generation=below
        )


async def _stored(org: str, namespace: str, generation: int) -> bool:
    """Whether the namespace's centroids of `generation` are still stored: a user erasure
    deletes every one, and only a training or the move to its members' means writes
    them, each numbered above every generation stored."""
    return await vector_centroids.latest_generation(org, namespace, _CLASS, "") >= generation


async def _still_trained(
    org: str, namespace: str, generation: int, served: Mapping[str, Any]
) -> bool:
    """Whether the copy's row still names `generation`, read after the `generation` row
    named it with `served`: an erasure that forgot it meanwhile cleared the copy's row
    before it emptied the `generation` row (`forget_clusters`), which is emptied again
    here as the erasure empties it, so none names a forgotten generation."""
    _value, now, _age = await vector_copy_fill.copy_state(org, namespace)
    if int(now.get("generation") or 0) == generation:
        return True
    kept = {k: served[k] for k in methods.GENERATION_RETRAIN_KEYS if k in served}
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        GENERATION_SLOT,
        "",
        detail=json.dumps(kept, sort_keys=True),
        actor=DOCUMENT_INDEX.actor,
    )
    return False


def _checked_ms(detail: Mapping[str, Any]) -> int | None:
    """When a ready copy was last known whole, on the store's clock: its last clean
    repair check, else when it became ready or began; None with none of them."""
    return next(
        (
            ms
            for ms in (vi.stamp_ms(detail.get(k)) for k in (CHECKED_TO, vi.READY_AT, vi.STARTED_AT))
            if ms is not None
        ),
        None,
    )


def _repair_due(checked_ms: int | None) -> bool:
    """Whether a ready copy last known whole at `checked_ms` is due its repair check:
    hourly, as an index is audited. The check reads the namespace's chunk rows of every
    month it reaches back to, since no index on `created_at` narrows a merged part."""
    return checked_ms is None or time.time() * 1000 - checked_ms >= vi.AUDIT_SECONDS * 1000


async def _repair(
    p: _Pass, org: str, namespace: str, detail: dict[str, Any], checked_ms: int | None
) -> str:
    """Look for a live chunk row written since the namespace was last known whole
    (`checked_ms`) that has no copy row: one found begins the walk again, which takes a
    build slot of its org, and a clean look moves the check's time on. Either writes
    the namespace's live rows, counted now, as the row's `total`: a search bounds the
    copies it reads whole by it. A clean look writes it as `copied` too, since the copy
    holds every one of them."""
    if checked_ms is None:
        since = vi.EPOCH
    else:
        since = vi.from_epoch_ms(checked_ms - vector_copy_fill.settle_ms())
    found = await copy_repo.missing_since(
        org, namespace, model=p.model, since=since.replace(tzinfo=None, microsecond=0)
    )
    total = await copy_repo.chunk_rows(org, namespace, model=p.model)
    if found:
        await vector_copy_fill.begin(
            org,
            namespace,
            model=p.model,
            total=total,
            actor=DOCUMENT_INDEX.actor,
            reason=COPY_ROWS_MISSING,
        )
        p.env.flights.take(org)
        log.warning(
            "copy back-fill: %s/%s holds a chunk row with no copy row; it is read from "
            "the chunks until its walk completes again",
            log_value(org),
            log_value(namespace),
        )
        return COPY_ROWS_MISSING
    await vector_copy_fill.rewrite_ready(
        org,
        namespace,
        {**detail, "total": total, "copied": total},
        actor=DOCUMENT_INDEX.actor,
        stamp=(CHECKED_TO,),
    )
    return vi.READY


# The build state of an org's namespaces, and the rows of their `copy` and `generation` slots.
ClusterState = tuple[list[IndexState], list[dict[str, Any]]]


async def cluster_state(org: str) -> ClusterState:
    """The org's `ClusterState`, read now for a user erasure, which acts on it."""
    with own_write_reads(), decision_reads():
        states = await index_state.org_build_states(DOCUMENT_INDEX, org)
        rows = await index_state.read_slots(DOCUMENT_INDEX, [COPY_SLOT, GENERATION_SLOT], org=org)
    return states, rows


def trained_namespaces(state: ClusterState, namespaces: Collection[str]) -> list[str]:
    """For a user erasure: the namespaces whose clusters the back-fill trained and no read
    serves yet. Those are, of `namespaces` (the ones the erasure reaches) and of every
    namespace of the org's `state` whose trained walk is under way (its sample may hold
    vectors of rows it has not copied yet), each whose method is not `ivf`, whose copy's row names a
    generation and whose `generation` row names none: its centroids are means of a sample
    of `loom.chunks`. A namespace whose generation serves is re-centred by the erasure
    (`vector_ivf_maintenance.recentre_and_delete`), and an `ivf` namespace is its build's.
    Until `forget_clusters` the same namespaces are found again, so a saga that stops
    between the centroids' delete and the forget deletes them again."""
    states, rows = state
    clustered = {s.namespace for s in states if s.method == vi.IVF}
    copies = {str(r["namespace"]): r for r in rows if r["slot"] == COPY_SLOT}
    served = {str(r["namespace"]) for r in rows if r["slot"] == GENERATION_SLOT and r["value"]}
    trained = {ns for ns, r in copies.items() if int(r["detail"].get("generation") or 0)}
    walking = {ns for ns in trained if copies[ns]["value"] == vi.BACKFILLING}
    return sorted(((set(namespaces) | walking) & trained) - clustered - served)


async def forget_clusters(org: str, namespaces: Collection[str], *, actor: str) -> None:
    """For an erasure that deletes the centroids of `namespaces`
    (`saga_steps._forget_centroids`), before it empties their `generation` rows: each
    copy's row that names a generation the back-fill trained loses it, so the copy is
    read as one cluster. A check that names the generation in the `generation` row after
    the erasure emptied it finds the copy's row without it and empties the row again
    (`_still_trained`). A walk by the generation begins no batch once its centroids are
    gone (`_stored`); a batch that ran across the delete may write the generation back
    to the copy's row, and the next walk or check that reads it there finds the
    centroids gone and drops it (`_centroids`)."""
    rows = await index_state.read_slots(DOCUMENT_INDEX, [COPY_SLOT], org=org)
    for row in rows:
        ns = str(row["namespace"])
        if ns in namespaces and int(row["detail"].get("generation") or 0):
            detail = _unclustered(row["detail"])
            if row["value"] == vi.READY:
                await vector_copy_fill.rewrite_ready(org, ns, detail, actor=actor)
            else:
                await vector_copy_fill.advance(org, ns, detail, actor=actor)
