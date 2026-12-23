"""`loom restore-drill run | record`: a timed restore of production's native backups on a
drill deployment, judged against the recovery time of the capacity class the deployment is
sized for (`backup_groups.RECOVERY_TIME`), and its record on production.

`run` goes on a ClickHouse of its own, empty, with every worker off and no client on its
address, whose `LOOM_CH_DATABASE` is production's (`RESTORE` finds each table under the
name it was backed up with) and whose Keeper or `keeper_map_path_prefix` is its own, as its
Postgres and its document bucket are. It reads production's `backup_destination` and
sealing root, and a copy of production's governance journal taken after the backups: a
bucket journal is read from the drill's own document bucket, which holds a copy of the
journal's prefix, and a Postgres journal from the drill's Postgres, a copy of production's.
Under the Postgres authority it refuses a Postgres whose leases a running process keeps,
before the restore writes there. Steps, each timed:

1. migrate and restore every group (`backup.restore_groups`), which refuses a target that
   holds a table, and KeeperMap paths a running deployment heartbeats on;
2. reconcile from each group's point with the journal read only (`restore.reconcile`): the
   drill appends nothing to the journal, and it ends the copy's connected accounts on the
   drill deployment alone, asking no provider to revoke a grant production still serves
   on;
3. build every `hnsw` index, and every document `ivf` index, whose build has not ended for
   its newest reset (one the reconcile reset, or one restored mid-build), with the build
   passes run in this process, each class on a task of its own at its worker's interval,
   until each is ready or failed or the recovery time is spent. An index whose build had
   failed or was held for that reset is left as found, and only named in the report; so is
   one no worker would build: with every index switched off, or of an org that takes no
   work;
4. load the graphs of each `hnsw` index ready for its newest reset once, as a replica's
   first search does, and check each still reads within the rescoring bound its build was
   called ready under (the graph files restored with its parts); and check that each
   `ivf` index ready for its newest reset holds the centroids of the generation it serves;
5. the erasure residue census the reconcile ran, which only a deployment with no Postgres
   authority runs: under it the restored ClickHouse sits beside a Postgres that holds what
   people wrote after an erasure, and a census would count that. No check of the removed
   keys stands in for it: under that authority the reconcile applies only erasures (a
   redaction or a clear is skipped, the memory it names being in Postgres), and an
   erasure's record names a scope, not keys, so the check would be that same census of the
   scope, counting the same Postgres rows. With no Postgres authority the census is the
   whole check too, since the redactions and clears the reconcile also applies there name
   no key that must be gone: a redaction scrubs one version's text and leaves its key live
   (one of a version that is the live head again is listed `re-issue`, and the reconcile
   exits 3), and a clear names a user or an agent of a namespace and a time, not keys,
   and tombstones their rows written before it. Each one's outcome is in the reconcile's
   report, and one that fails fails the reconcile.

The drill passes when the whole run, the rebuild included, fits the recovery time, the
reconcile exits 0, the census finds nothing, every reset index a worker would build is built
again, every ready index kept its graphs or its centroids and no step failed. Backups that
do not restore fail it too. A restore that refuses, or that cannot reach the drill's
ClickHouse, stops it with no report. The report (owner-only) holds ids and timings only,
and names each index that is not ready with why; `record` writes it, without the per-scope
maps, as a `drill` row of production's `loom.backup_points`, which `loom doctor` and
`LoomRestoreDrillFailed` read.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, get_args

from pydantic import AwareDatetime, Field

from server import __version__
from server.cli._ch import ClickHouseUnreachable, OrgNotHeld, run_connected, writes
from server.cli._model_files import StrictModel, read_model
from server.core.backup_groups import (
    GROUPS,
    RECOVERY_TIME,
    RESTORE_PREFIX,
    CapacityClass,
    duration_text,
    parse_path,
)
from server.core.error_summary import error_with_code

if TYPE_CHECKING:
    from server.cli.journal_replay import JournalRun
    from server.cli.restore import StepTime
    from server.core.backup_points import PointRow
    from server.core.vectors.index.build import Plane
    from server.core.vectors.index.domain import IndexState
    from server.workers.pass_context import PassContext

CAPACITY_CLASSES: Final = get_args(CapacityClass)
# The most scopes each of the report's per-scope maps names one by one.
NAMED_SCOPES: Final = 10_000
OWN_POSTGRES: Final = (
    "give the drill a Postgres of its own, a copy of production's taken after the backups"
)
LIVE_LEASES: Final = (
    f"Postgres holds live leases: LOOM_PG_DSN reaches a running deployment; {OWN_POSTGRES}"
)


class DrillTimings(StrictModel):
    migrate_s: float
    restore_s: float
    journal_replay_s: float
    index_rebuild_s: float
    warm_up_s: float
    census_s: float
    total_s: float  # every step above, the rebuild included


class IndexRebuild(StrictModel):
    """One vector class's rebuild."""

    # scopes left to build after the reconcile, reset or restored mid-build, `not_taken`
    # included
    reset: int
    rebuilt: int  # of those, ready again
    failed: int
    # of those, the scopes no build pass takes, left as found: every index is switched
    # off, or the org takes no work
    not_taken: int
    seconds: float  # from the first build pass until the class's rebuild ended


class DrillReport(StrictModel):
    format: Literal["loom-restore-drill"] = "loom-restore-drill"
    version: Literal[1] = 1
    capacity_class: CapacityClass
    loom_version: str = Field(min_length=1)  # the build that ran the drill
    started_at: AwareDatetime
    ended_at: AwareDatetime
    # group -> where its replay started: its point, or the oldest mutation in flight
    points: dict[str, AwareDatetime] = Field(min_length=1)
    bound_s: float  # RECOVERY_TIME of the class
    timings: DrillTimings
    reconcile_exit: int | None  # None when the drill stopped before the reconcile began
    recovery_target_met: bool
    removals_applied: int
    census_rows: int
    index_resets: int  # the vector indexes the reconcile reset, as it printed
    index_rebuild: dict[str, IndexRebuild]  # vector class -> its rebuild; {} with none reset
    graphs_restored: bool | None  # None when the warm-up did not run to its end
    # every ready `ivf` index holds the centroids of the generation it serves; None when
    # the check did not run to its end
    centroids_restored: bool | None
    # `<class>:<org>/<namespace>` -> its graphs' load, in seconds
    scopes_warm_s: dict[str, float] = Field(default_factory=dict, max_length=NAMED_SCOPES)
    # `<class>:<org>/<namespace>` -> why its index is not ready: `failed` or `not rebuilt`
    # for one the drill built; `failed before the drill` or `held before the drill` for
    # one it left as found, and `switched off` or `org takes no work` for one no build
    # pass takes
    scopes_not_ready: dict[str, str] = Field(default_factory=dict, max_length=NAMED_SCOPES)
    # each step that raised or noted a failure: its error's type and code, never a value
    errors: list[str] = []
    verdict: Literal["passed", "failed"]
    reasons: list[str] = []


def verdict(report: DrillReport) -> list[str]:
    """Why the drill failed, one reason per failed condition; empty when it passed."""
    reasons = []
    t = report.timings
    if t.total_s > report.bound_s:
        reasons.append(
            f"total {duration_text(_seconds(t.total_s))} is past the {report.capacity_class} "
            f"recovery time {duration_text(_seconds(report.bound_s))}"
        )
    if report.reconcile_exit:
        reasons.append(f"the reconcile exited {report.reconcile_exit}: its report names why")
    if report.census_rows:
        reasons.append(f"the erasure residue census found {report.census_rows} rows in scope")
    for cls, r in sorted(report.index_rebuild.items()):
        if r.failed:
            reasons.append(f"{cls}: {r.failed} of {r.reset} reset scopes failed their build")
        if left := r.reset - r.not_taken - r.rebuilt - r.failed:
            reasons.append(f"{cls}: {left} of {r.reset} reset scopes not rebuilt")
    found = sum(r.reset for r in report.index_rebuild.values())
    if report.index_resets > found:
        reasons.append(
            f"the reconcile reset {report.index_resets} vector indexes, and the drill found "
            f"{found} to build again"
        )
    if report.graphs_restored is False:
        reasons.append(
            "a ready vector index did not load its graphs or reads past the rescoring bound: "
            "its graph files did not restore with its parts"
        )
    if report.centroids_restored is False:
        reasons.append(
            "a ready ivf index lacks the centroids of the generation it serves: they did not "
            "restore, and its reads scan its whole copy"
        )
    return reasons + report.errors


def _seconds(s: float) -> timedelta:
    return timedelta(seconds=s)


def _step_seconds(steps: Sequence[StepTime], name: str) -> float:
    return round(sum(s.seconds for s in steps if s.step == name), 3)


# -- the steps after the restore ------------------------------------------------------------


@dataclass
class Measured:
    """What the steps after the restore found, in one connection: filled as they run, so a
    connection that fails keeps what was measured before. The reconcile's exit is None
    until it begins, `graphs_restored` until the warm-up ends, and `centroids_restored`
    until the centroid check ends."""

    reconcile_exit: int | None = None
    reconcile_steps: list[StepTime] = field(default_factory=list)
    reconcile_s: float = 0.0
    census_s: float = 0.0
    index_rebuild: dict[str, IndexRebuild] = field(default_factory=dict)
    index_rebuild_s: float = 0.0
    scopes_not_ready: dict[str, str] = field(default_factory=dict)
    scopes_warm_s: dict[str, float] = field(default_factory=dict)
    warm_up_s: float = 0.0
    graphs_restored: bool | None = None
    centroids_restored: bool | None = None
    errors: list[str] = field(default_factory=list)


# The class whose build pass also builds `ivf` indexes, after its `hnsw` turns
# (`build.Plane.after_pass`): `ivf` is served for the documents alone (`methods.SERVED`).
IVF_CLASS: Final = "documents"


def planes() -> dict[str, Plane]:
    """The build plane of each vector class with an index the build passes keep."""
    from server.knowledge.app.vector_index_build import DOCUMENTS
    from server.memory.app.vector_index_build import MEMORY

    return {IVF_CLASS: DOCUMENTS, "memory": MEMORY}


def scope_id(cls: str, state: IndexState) -> str:
    return f"{cls}:{state.org}/{state.namespace}"


def builds(cls: str, state: IndexState) -> bool:
    """Whether the class's build pass builds the scope's index: its method is `hnsw`, or
    `ivf` in the class that builds it (`IVF_CLASS`)."""
    from server.core.vectors.index import domain as vi

    return state.method == vi.HNSW or (state.method == vi.IVF and cls == IVF_CLASS)


def reached(state: IndexState) -> str:
    """The value a scope's build reached for its newest reset, `ready`, `failed` or `held`;
    '' while it is still to build: begun for an older reset, queued, building, or `off`,
    from which a build begins while indexes are on. An `ivf` build's row names its method,
    so a row an `hnsw` build left ends none (`vector_ivf_build.turn`)."""
    from server.core.vectors.index import domain as vi

    if state.detail.get("reset") != state.reset:
        return ""
    if state.method == vi.IVF and state.detail.get("method") != vi.IVF:
        return ""
    return state.build if state.build in (vi.READY, vi.FAILED, vi.HELD) else ""


def built_with_indexes_on(state: IndexState) -> bool:
    """Whether a scope's restored build shows that the deployment it was backed up from had
    indexes on: a build begun for some reset, or one queued for a slot. With every index
    off an `hnsw` pass writes only `off`, and before it its drop's `building` row, which
    names no reset, and an `ivf` pass writes nothing."""
    from server.core.vectors.index import domain as vi

    return state.build == vi.QUEUED or "reset" in state.detail


def noted(ctx: PassContext, outcome: Mapping[str, int]) -> str:
    """The failures a build pass noted, '' for none: each one's step and error type, never
    its text. A namespace whose build raised is noted in the pass's context and counted in
    `outcome`; an unread memory budget is only noted."""
    count = max(ctx.count, int(outcome.get("errors") or 0))
    if not count:
        return ""
    kinds = sorted({f"{what or 'build'} {error}" for what, error, _ in ctx.failures})
    return f"noted failures: {count}" + (f" ({', '.join(kinds)})" if kinds else "")


@dataclass
class _Rebuild:
    """What a rebuild's classes share: the deadline, the findings, the scopes named not
    ready and each class's count of the scopes no pass takes."""

    by_class: Mapping[str, Plane]
    deadline: float  # monotonic
    errors: list[str]
    not_ready: dict[str, str] = field(default_factory=dict)
    not_taken: Counter[str] = field(default_factory=Counter)

    def name(self, scopes: set[str], why: str) -> None:
        for scope in sorted(scopes)[: NAMED_SCOPES - len(self.not_ready)]:
            self.not_ready[scope] = why

    async def pending(self) -> dict[str, set[str]]:
        """The scopes left to build, by each class with one or with a scope no pass takes;
        each scope left as found is named, and one no pass takes counted in `not_taken`."""
        from server.core import org_registry
        from server.core.vectors.index import budget
        from server.core.vectors.index import domain as vi
        from server.core.vectors.index import state as index_state

        off = budget.switched_off()
        # None while the orgs that take work cannot be read: the passes then decide.
        refused = await org_registry.work_refused()

        def untaken(s: IndexState) -> str:
            if off:
                return "switched off"
            if refused is not None and not org_registry.takes_work(s.org, refused):
                return "org takes no work"
            return ""

        pending: dict[str, set[str]] = {}
        production_built = 0  # the switched-off scopes whose restored build shows production builds
        for cls, plane in self.by_class.items():
            scopes: set[str] = set()
            for s in await index_state.build_states(plane.spec):
                if not builds(cls, s):
                    continue
                scope = scope_id(cls, s)
                if end := reached(s):
                    if end != vi.READY:
                        self.name({scope}, f"{end} before the drill")
                elif why := untaken(s):
                    self.not_taken[cls] += 1
                    self.name({scope}, why)
                    if off and built_with_indexes_on(s):
                        production_built += 1
                else:
                    scopes.add(scope)
            if scopes or self.not_taken[cls]:
                pending[cls] = scopes
        if production_built:
            _failure(
                self.errors,
                f"every index is switched off on the drill deployment, and production builds "
                f"{production_built} of the indexes left to build: set "
                "vector_index_memory_budget_bytes to production's",
            )
        return pending

    async def build_class(self, cls: str, scopes: set[str], start: float) -> IndexRebuild:
        """The class's rebuild, timed from `start` (monotonic); its pass binding and query
        tag end with its task."""
        from server.core.ch import set_query_tag
        from server.core.vectors.index import build
        from server.core.vectors.index import domain as vi
        from server.core.vectors.index import state as index_state
        from server.workers import pass_context

        plane = self.by_class[cls]
        set_query_tag(f"restore_drill.rebuild.{cls}")
        reset, cursor = len(scopes), ""
        ends: Counter[str] = Counter()
        while scopes and time.monotonic() < self.deadline:
            ctx = pass_context.begin(f"restore_drill.{cls}", resume_cursor=cursor)
            try:
                outcome = await build.run_once(plane)
                states = await index_state.build_states(plane.spec)
            except Exception as e:  # noqa: BLE001 — a failing pass ends the class's rebuild, a finding of the drill
                why = f"failed: {error_with_code(e)}"
            else:
                cursor = ctx.cursor or ctx.resume_cursor
                for s in states:
                    scope = scope_id(cls, s)
                    if scope in scopes and (end := reached(s)) in (vi.READY, vi.FAILED):
                        ends[end] += 1
                        scopes.discard(scope)
                        if end == vi.FAILED:
                            self.name({scope}, "failed")
                why = noted(ctx, outcome)
            if why:
                _failure(self.errors, f"the {cls} build pass {why}")
                break
            if scopes:
                left = max(0.0, self.deadline - time.monotonic())
                await asyncio.sleep(min(build.PASS_INTERVAL_SECONDS, left))
        self.name(scopes, "not rebuilt")
        return IndexRebuild(
            reset=reset + self.not_taken[cls],
            rebuilt=ends[vi.READY],
            failed=ends[vi.FAILED],
            not_taken=self.not_taken[cls],
            seconds=round(time.monotonic() - start, 3),
        )


async def rebuild(
    by_class: Mapping[str, Plane], deadline: float, errors: list[str]
) -> tuple[dict[str, IndexRebuild], dict[str, str]]:
    """Every scope a build pass builds (`builds`: `hnsw`, and the documents' `ivf`, which
    their pass builds after its `hnsw` turns) whose build has not ended for its newest
    reset, built by the class's build pass run in this process until each is ready or
    failed or `deadline` (monotonic) passes: one entry per class with such a scope, both
    methods counted together. Each class runs on a task of its own and waits the worker's
    interval (`build.PASS_INTERVAL_SECONDS`) after each pass, as the class's worker does on
    a recovering deployment, so the rebuild takes as long as theirs would. Each pass is
    bound as a worker pass resuming from the cursor the class's previous pass left, so the
    hourly orphan sweep runs hourly here too.

    A scope whose build had failed or was held for its newest reset is left as found: the
    reconcile did not reset it, and a failed build stays failed until its method is set
    again. So is a scope no pass takes, as no worker would build it: every index is
    switched off (`budget.switched_off`), or its org takes no work
    (`org_registry.takes_work`); it counts in its class's `not_taken`. A switched-off scope
    whose restored build shows production builds it goes to `errors` too: such a drill
    times no rebuild a recovery of production would wait for. A held build of a
    scope being built is not an end: it waits for room in the memory budget, then for a
    recall-check slot. A pass that raises or notes a failure ends its class's rebuild, its
    cause in `errors`: polling on would wait out the deadline, since such a pass leaves its
    scopes as they were. Also each scope that is not ready at the end, with why
    (`DrillReport.scopes_not_ready`)."""
    run = _Rebuild(by_class, deadline, errors)
    pending = await run.pending()
    start = time.monotonic()
    async with asyncio.TaskGroup() as tasks:
        classes = {
            cls: tasks.create_task(run.build_class(cls, scopes, start))
            for cls, scopes in pending.items()
        }
    return {cls: task.result() for cls, task in classes.items()}, run.not_ready


async def warm_up(
    by_class: Mapping[str, Plane], deadline: float, errors: list[str]
) -> tuple[dict[str, float], bool]:
    """Each `hnsw` scope ready for its newest reset (`reached`, as `rebuild` reads it) with
    its graphs loaded through one candidate read with a stored vector, as a replica's first
    search loads them: seconds by `<class>:<org>/<namespace>`. A ready build of an older
    reset is not loaded: `rebuild` named it, and its graphs predate the reset. And whether
    every one still reads within the rescoring bound its build was called ready under: a
    part whose graph files did not restore is scanned whole. A scope not reached by
    `deadline` (monotonic) is not loaded, and their count goes to `errors`."""
    from server.core.ch import set_query_tag
    from server.core.vectors.index import domain as vi
    from server.core.vectors.index import state as index_state

    warm: dict[str, float] = {}
    graphs = True
    unloaded = 0
    try:
        for cls, plane in by_class.items():
            set_query_tag(f"restore_drill.warm_up.{cls}")
            store, model = plane.store, plane.hooks.model()
            for s in await index_state.build_states(plane.spec):
                if s.method != vi.HNSW or reached(s) != vi.READY:
                    continue
                if time.monotonic() >= deadline:
                    unloaded += 1
                    continue
                scope = scope_id(cls, s)
                start = time.monotonic()
                try:
                    for key in await store.sample(s.org, s.namespace, model=model, vectors=1):
                        await store.load_probe(
                            s.org,
                            s.namespace,
                            model=model,
                            of=key,
                            count=vi.CANDIDATE_COUNT,
                            candidate_list=vi.SEARCH_CANDIDATE_LIST,
                            seconds=vi.VERIFY_READ_SECONDS,
                        )
                    parts = await store.parts(s.org, s.namespace, model=model)
                except Exception as e:  # noqa: BLE001 — a graph that does not load is a finding of the drill
                    print(
                        f"loom restore-drill: the graphs of {scope} did not load: "
                        f"{error_with_code(e)}",
                        file=sys.stderr,
                    )
                    graphs = False
                    continue
                if len(warm) < NAMED_SCOPES:
                    warm[scope] = round(time.monotonic() - start, 3)
                graphs &= int(parts["estimate"]) < vi.RESCORING_BOUND_ROWS
    finally:
        set_query_tag("")
    if unloaded:
        _failure(
            errors,
            f"the warm-up stopped at the recovery time with ready indexes not loaded: {unloaded}",
        )
    return warm, graphs


async def centroids_restored(by_class: Mapping[str, Plane]) -> bool:
    """Whether each `ivf` scope ready for its newest reset (`reached`) holds the centroids
    of the generation its `generation` row serves, which its reads route by: a scope whose
    centroids did not restore is read as one cluster, a scan of its whole copy. A scope
    read as one cluster serves no generation, and one not ready is named by `rebuild`. Each
    scope takes one short read of its key range, so the check runs to its end past the
    recovery time too, and prints each scope that lacks its centroids to stderr."""
    from server.core.ch import set_query_tag
    from server.core.vectors.index import domain as vi
    from server.core.vectors.index import methods
    from server.core.vectors.index import state as index_state
    from server.knowledge.store import vector_centroids

    plane = by_class.get(IVF_CLASS)
    if plane is None:
        return True
    held = True
    set_query_tag(f"restore_drill.centroids.{IVF_CLASS}")
    try:
        ready = {
            (s.org, s.namespace)
            for s in await index_state.build_states(plane.spec)
            if s.method == vi.IVF and reached(s) == vi.READY
        }
        if not ready:
            return True
        for row in await index_state.read_slots(plane.spec, [methods.GENERATION_SLOT]):
            org, namespace = str(row["org"]), str(row["namespace"])
            generation = methods.generation_of(str(row["value"]))
            if not generation or (org, namespace) not in ready:
                continue
            if not await vector_centroids.holds_generation(
                org, namespace, IVF_CLASS, "", generation=generation
            ):
                print(
                    f"loom restore-drill: {IVF_CLASS}:{org}/{namespace} lacks the centroids of "
                    f"the generation it serves, {generation}",
                    file=sys.stderr,
                )
                held = False
    finally:
        set_query_tag("")
    return held


def _postgres_serves() -> str:
    """Why the drill's Postgres may be a running deployment's, or ''. Under the Postgres
    authority the restore's migrations and the reconcile write there, so it is read before
    the restore, on a loop of its own: a Postgres whose leases a process keeps is a running
    deployment's, one not migrated yet holds none, and one that cannot be read may serve."""
    from server.cli._proc import run_interruptible
    from server.core import leases, pg

    if not pg.enabled():
        return ""

    async def _live() -> int:
        try:
            if not await pg.fetchval("SELECT to_regclass('loom.leases') IS NOT NULL"):
                return 0
            return await leases.live_rows("")
        finally:
            await pg.close_pool()

    try:
        live = run_interruptible(_live())
    except Exception as e:  # noqa: BLE001 — a Postgres the drill cannot read may serve: it refuses
        return (
            f"the leases of LOOM_PG_DSN could not be read ({error_with_code(e)}), so it may "
            f"reach a running deployment; {OWN_POSTGRES}"
        )
    return LIVE_LEASES if live else ""


def _failure(errors: list[str], what: str) -> None:
    """A step that raised or noted a failure, as a finding of the drill: printed, and a
    reason of its verdict."""
    errors.append(what)
    print(f"loom restore-drill: {what}", file=sys.stderr)


async def measure(
    ch: Any,
    journal: JournalRun,
    out: Measured,
    *,
    deadline: float,
    by_class: Mapping[str, Plane],
) -> None:
    """The reconcile, the rebuild, the warm-up with the centroid check, and the census, on
    one connection, into `out`. A step that raises or notes a failure is a finding of the
    drill, and the steps after it still run. Only the reconcile takes the bulk statements'
    deadline the connection was opened in: the rebuild and the warm-up send each statement
    under its class timeout, as a replica's worker and first search do: they time what
    production would see, and a statement that hangs ends at that timeout, not hours past
    the recovery time."""
    from server.cli import journal_replay, restore
    from server.core.ch import statement_timeout

    start = time.monotonic()
    out.reconcile_exit = 1  # a reconcile that raises fails the run
    try:
        out.reconcile_exit = await restore.reconcile(
            "clickhouse",
            journal_replay.earliest(journal.points),
            apply=True,
            # The copy's connected accounts hold the grants production still serves on.
            revoke=False,
            ch=ch,
            steps=out.reconcile_steps,
            journal=journal,
        )
    except Exception as e:  # noqa: BLE001 — a reconcile that raises is the drill's finding, in its verdict
        _failure(out.errors, f"the reconcile failed: {error_with_code(e)}")
    out.census_s = _step_seconds(out.reconcile_steps, "journal_census")
    out.reconcile_s = time.monotonic() - start - out.census_s
    # 0 lifts the bulk deadline: each statement takes its class timeout.
    with statement_timeout(0):
        start = time.monotonic()
        try:
            out.index_rebuild, out.scopes_not_ready = await rebuild(by_class, deadline, out.errors)
        except Exception as e:  # noqa: BLE001 — a rebuild that raises is the drill's finding, in its verdict
            _failure(out.errors, f"the index rebuild failed: {error_with_code(e)}")
        out.index_rebuild_s = time.monotonic() - start
        start = time.monotonic()
        try:
            out.scopes_warm_s, out.graphs_restored = await warm_up(by_class, deadline, out.errors)
        except Exception as e:  # noqa: BLE001 — a warm-up that raises is the drill's finding, in its verdict
            _failure(out.errors, f"the warm-up failed: {error_with_code(e)}")
        try:
            out.centroids_restored = await centroids_restored(by_class)
        except Exception as e:  # noqa: BLE001 — a centroid check that raises is the drill's finding, in its verdict
            _failure(out.errors, f"the centroid check failed: {error_with_code(e)}")
        out.warm_up_s = time.monotonic() - start


# -- run ------------------------------------------------------------------------------------


def _after_restore(journal: JournalRun, out: Measured, *, deadline: float) -> None:
    """`measure` on one connection, opened inside the bulk statements' deadline so the
    driver's read timeout covers the reconcile's statements. A connection that fails is a
    finding of the drill, and `out` keeps what was measured before it."""
    from server.cli import restore

    with restore.bulk_deadline(dry_run=False, restored="clickhouse"):
        try:
            run_connected(
                lambda ch: measure(ch, journal, out, deadline=deadline, by_class=planes()),
                org_free=writes("reconciles and rebuilds the drill deployment's restored copy"),
            )
        # The connect and its acceptance check refuse with SystemExits, which `except
        # Exception` misses.
        except (ClickHouseUnreachable, OrgNotHeld) as e:
            print(f"loom restore-drill: {str(e).strip().removeprefix('✗ ')}", file=sys.stderr)
            _failure(out.errors, f"the connection failed: {error_with_code(e)}")
        except Exception as e:  # noqa: BLE001 — a connection that fails after the restore is the drill's finding, in its report
            _failure(out.errors, f"the connection failed: {error_with_code(e)}")


def run(capacity_class: CapacityClass, pairs: Sequence[tuple[str, str]], report_path: Path) -> int:
    """The drill; its exit code: 0 passed, 1 failed, 2 when the restore refused or could
    not reach the drill's ClickHouse, with no report written. Synchronous, as
    `restore_groups` is, which refuses a running event loop: the restore runs with no event
    loop, and every step after it in one connection. Backups that do not restore fail the
    drill, both reports written."""
    from server.cli import backup, journal_replay, restore
    from server.cli._paths import create_private
    from server.core import governance_journal_store as journal_store

    bound = RECOVERY_TIME[capacity_class]
    started_at = datetime.now(UTC)
    start = time.monotonic()
    steps: list[StepTime] = []
    code = backup.restore_groups(pairs, apply=True, timings=steps)
    # The restore times each step from its first migrate on: an exit 1 with none timed is
    # its connect to the drill's ClickHouse failing, which says nothing of the backups.
    if code == 2 or (code and not steps):
        why = "refused" if code == 2 else "could not reach the drill's ClickHouse"
        print(
            f"loom restore-drill: the restore {why}: the drill stopped, no report written",
            file=sys.stderr,
        )
        return 2
    points = {g: parse_path(p).replay_from.replace(tzinfo=UTC) for g, p in pairs}
    group_points = [journal_replay.GroupPoint(g, points[g]) for g in GROUPS]
    report = journal_replay.new_report(
        "clickhouse", group_points, apply=True, store=journal_store.configured()
    )
    measured = Measured()
    try:
        if code:
            # The restore failed and printed why: no step after it runs.
            _failure(measured.errors, f"the restore exited {code}")
        else:
            journal = journal_replay.JournalRun(
                group_points, report, journal_store.open_store(read_only=True), read_only=True
            )
            _after_restore(journal, measured, deadline=start + bound.total_seconds())
    finally:
        restore.end_report(
            report,
            reconcile_report_path(report_path),
            measured.reconcile_steps,
            # A reconcile that never began exits 2, as `loom reconcile` does until it
            # connects: a store was unreachable, and no record was replayed.
            2 if measured.reconcile_exit is None else measured.reconcile_exit,
        )
    total = time.monotonic() - start
    drill = DrillReport(
        capacity_class=capacity_class,
        loom_version=__version__,
        started_at=started_at,
        ended_at=datetime.now(UTC),
        points=points,
        bound_s=bound.total_seconds(),
        timings=DrillTimings(
            migrate_s=_step_seconds(steps, "migrate"),
            restore_s=_step_seconds(steps, "restore"),
            journal_replay_s=round(measured.reconcile_s, 3),
            index_rebuild_s=round(measured.index_rebuild_s, 3),
            warm_up_s=round(measured.warm_up_s, 3),
            census_s=round(measured.census_s, 3),
            total_s=round(total, 3),
        ),
        reconcile_exit=measured.reconcile_exit,
        recovery_target_met=report.recovery_target_met,
        removals_applied=sum(r.status == "applied" for r in report.restrictive),
        census_rows=sum(c.rows for c in report.census),
        index_resets=sum(report.index_resets.values()),
        index_rebuild=measured.index_rebuild,
        graphs_restored=measured.graphs_restored,
        centroids_restored=measured.centroids_restored,
        scopes_warm_s=measured.scopes_warm_s,
        scopes_not_ready=measured.scopes_not_ready,
        errors=measured.errors,
        verdict="passed",
    )
    if reasons := verdict(drill):
        drill = drill.model_copy(update={"verdict": "failed", "reasons": reasons})
    create_private(report_path, drill.model_dump_json(indent=2) + "\n")
    print(
        f"restore drill: {drill.verdict} in {duration_text(_seconds(total))} of "
        f"{duration_text(bound)} ({capacity_class}); report: {report_path}"
    )
    for reason in drill.reasons:
        print(f"  {reason}")
    return 0 if drill.verdict == "passed" else 1


def reconcile_report_path(report_path: Path) -> Path:
    return report_path.with_name(report_path.name + ".reconcile.json")


# -- record ---------------------------------------------------------------------------------


def drill_row(report: DrillReport, *, actor: str) -> PointRow:
    """The `drill` row of `loom.backup_points` for `report`: its detail is the report
    without the per-scope maps, whose scope ids stay in the operator's file."""
    from server.core.backup_points import DRILL, PointRow

    def naive(t: datetime) -> datetime:
        return t.astimezone(UTC).replace(tzinfo=None)

    return PointRow(
        table_group=DRILL,
        point=naive(min(report.points.values())),
        started_at=naive(report.started_at),
        finished_at=naive(report.ended_at),
        status="completed" if report.verdict == "passed" else "failed",
        actor=actor,
        detail=report.model_dump(mode="json", exclude={"scopes_warm_s", "scopes_not_ready"}),
    )


# -- commands -------------------------------------------------------------------------------


def _add_restore_drill_parser(sub: Any) -> None:
    p = sub.add_parser(
        "restore-drill",
        help="Time a restore of production's native backups on a drill deployment against "
        "the recovery time of its capacity class, and record the result on production.",
    )
    dsub = p.add_subparsers(dest="drill_cmd", required=True, metavar="COMMAND")
    drill = dsub.add_parser(
        "run",
        help="On a drill deployment (its own empty ClickHouse and Keeper paths, "
        "LOOM_CH_DATABASE equal to production's, every worker off): restore every group, "
        "reconcile with the governance journal read only, build every reset vector index "
        "again, load the graphs, check the ivf centroids and run the residue census, each "
        "timed; write the report FILE (owner-only) and FILE.reconcile.json. Exits 0 when the "
        "drill passed, 1 when it failed, 2 when refused.",
    )
    drill.add_argument(
        "--capacity-class",
        required=True,
        choices=CAPACITY_CLASSES,
        help="the capacity class the deployment is sized for, whose recovery time the "
        "drill must meet: 10m (4 hours) or 100m (24 hours)",
    )
    drill.add_argument(
        "--from",
        dest="sources",
        action="append",
        required=True,
        metavar="GROUP=PATH",
        help="a group and the path loom backup run printed for it; once for each group",
    )
    drill.add_argument("--report", required=True, metavar="FILE", help="a new file")
    drill.set_defaults(func=_cmd_run)
    record = dsub.add_parser(
        "record",
        help="On production: record a drill report as the deployment's newest restore drill "
        "in loom.backup_points, which loom doctor and LoomRestoreDrillFailed read.",
    )
    record.add_argument("--report", required=True, metavar="FILE", help="the drill's report")
    record.set_defaults(func=_cmd_record)


def _refusal(args: argparse.Namespace) -> tuple[list[tuple[str, str]], str]:
    """The (group, path) pairs, or why the drill may not start: before anything is
    restored, the paths pass every check `loom backup restore` makes, and name every group."""
    from server.cli.backup import restore_refusal
    from server.cli.restore_report import refusal
    from server.core import governance_journal_store as journal_store
    from server.core import object_store

    pairs: list[tuple[str, str]] = []
    for source in args.sources:
        group, sep, path = source.partition("=")
        if not sep or group not in GROUPS:
            return [], (
                f"--from {source}: name a group ({', '.join(GROUPS)}), then = and the path "
                "loom backup run printed"
            )
        pairs.append((group, path))
    if why := restore_refusal(pairs)[1]:
        return [], why.removeprefix(RESTORE_PREFIX)
    if sorted(g for g, _ in pairs) != sorted(GROUPS):
        return [], "a drill restores every group: name --from once for each of " + ", ".join(GROUPS)
    # The drill writes the report alone, and the reconcile's report with its text beside it.
    report = Path(args.report)
    if report.exists() or report.is_symlink():
        return [], f"--report: {report} exists"
    if why := refusal(reconcile_report_path(report)):
        return [], f"--report: {why}"
    if not journal_store.configured():
        return [], (
            "the drill reconciles from the governance journal: set "
            "LOOM_GOVERNANCE_JOURNAL_STORE to production's store, whose copy the drill's own "
            "document bucket or Postgres holds"
        )
    try:
        object_store.require_client()
    except RuntimeError as e:
        return [], f"{e}: an erasure the reconcile runs again lists the document bucket"
    if why := _postgres_serves():
        return [], why
    return pairs, ""


def _cmd_run(args: argparse.Namespace) -> int:
    pairs, refused = _refusal(args)
    if refused:
        print(f"loom restore-drill run: {refused}", file=sys.stderr)
        return 2
    return run(args.capacity_class, pairs, Path(args.report))


def _cmd_record(args: argparse.Namespace) -> int:
    from server.cli.backup import operator_actor
    from server.core import backup_points

    path = Path(args.report)
    try:
        report = read_model(path, DrillReport, "restore drill report")
    except ValueError as e:
        print(f"loom restore-drill record: {path}: {e}", file=sys.stderr)
        return 2
    row = drill_row(report, actor=operator_actor())

    async def _go(ch: Any) -> int:
        await backup_points.record(row, ch=ch)
        print(f"recorded: restore drill {report.verdict}, {report.capacity_class}")
        return 0

    return run_connected(_go, org_free=writes("records a restore drill"))
