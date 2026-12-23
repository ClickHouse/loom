"""`loom restore-drill run | record`: a timed restore of production's native backups on a
drill deployment, judged against the recovery time of the capacity class the deployment is
sized for (`backup_groups.RECOVERY_TIME`), and its record on production.

`run` goes on a ClickHouse of its own, empty, with every worker off and no client on its
address, whose `LOOM_CH_DATABASE` is production's (`RESTORE` finds each table under the
name it was backed up with) and whose Keeper or `keeper_map_path_prefix` is its own, as its
Postgres and its document bucket are. It reads production's `backup_destination`,
governance journal store (read-only credentials) and sealing root. Under the Postgres
authority it refuses a Postgres whose leases a running process keeps, before the restore
writes there. Steps, each timed:

1. migrate and restore every group (`backup.restore_groups`), which refuses a target that
   holds a table, and KeeperMap paths a running deployment heartbeats on;
2. reconcile from each group's point with the journal read only (`restore.reconcile`): the
   drill never appends to production's journal, and it ends the copy's connected accounts
   on the drill deployment alone, asking no provider to revoke a grant production still
   serves on;
3. build every vector index the reconcile left to build again, with the build passes run
   in this process, until each is ready or failed or the recovery time is spent;
4. load each ready index's graphs once, as a replica's first search does, and check each
   still reads within the rescoring bound its build was called ready under (the graph files
   restored with its parts);
5. the erasure residue census the reconcile ran, which only a deployment with no Postgres
   authority runs: under it the restored ClickHouse sits beside a Postgres that holds what
   people wrote after an erasure, and a census would count that. No check of the removed
   keys stands in for it: under that authority the reconcile applies only erasures (a
   redaction or a clear is skipped, the memory it names being in Postgres), and an
   erasure's record names a scope, not keys, so the check would be that same census of the
   scope, counting the same Postgres rows.

The drill passes when the whole run, the rebuild included, fits the recovery time, the
reconcile exits 0, the census finds nothing, every reset index is built again, every ready
index kept its graphs and no step failed. The report (owner-only) holds ids and timings
only; `record` writes it, without the per-scope timings, as a `drill` row of production's
`loom.backup_points`, which `loom doctor` and `LoomRestoreDrillFailed` read.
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

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from server import __version__
from server.cli._ch import run_connected, writes
from server.core.backup_groups import (
    GROUPS,
    RECOVERY_TIME,
    CapacityClass,
    duration_text,
    parse_path,
)
from server.core.error_summary import error_with_code

if TYPE_CHECKING:
    from server.cli.journal_replay import JournalRun
    from server.cli.restore import StepTime
    from server.core.vectors.index.build import Plane
    from server.core.vectors.index.domain import IndexState
    from server.workers.pass_context import PassContext

CAPACITY_CLASSES: Final = get_args(CapacityClass)
# The pause between two build passes of the rebuild step, as the worker's own cadence.
REBUILD_POLL_S: Final = 1.0
# The most scopes whose warm-up time the report names one by one.
WARM_SCOPES: Final = 10_000
OWN_POSTGRES: Final = "give the drill a Postgres of its own, restored from production's"
LIVE_LEASES: Final = (
    f"Postgres holds live leases: LOOM_PG_DSN reaches a running deployment; {OWN_POSTGRES}"
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DrillTimings(_Model):
    migrate_s: float
    restore_s: float
    journal_replay_s: float
    index_rebuild_s: float
    warm_up_s: float
    census_s: float
    total_s: float  # every step above, the rebuild included


class IndexRebuild(_Model):
    """One vector class's rebuild."""

    reset: int  # scopes the reconcile left to build again
    rebuilt: int  # of those, ready again
    failed: int
    seconds: float  # from the first build pass to the last scope ready


class DrillReport(_Model):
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
    reconcile_exit: int
    recovery_target_met: bool
    removals_applied: int
    census_rows: int
    index_resets: int  # the vector indexes the reconcile reset, as it printed
    index_rebuild: dict[str, IndexRebuild]  # vector class -> its rebuild; {} with none reset
    graphs_restored: bool
    scopes_warm_s: dict[str, float] = Field(default_factory=dict, max_length=WARM_SCOPES)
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
        if left := r.reset - r.rebuilt - r.failed:
            reasons.append(f"{cls}: {left} of {r.reset} reset scopes not rebuilt")
    found = sum(r.reset for r in report.index_rebuild.values())
    if report.index_resets > found:
        reasons.append(
            f"the reconcile reset {report.index_resets} vector indexes, and the drill found "
            f"{found} to build again"
        )
    if not report.graphs_restored:
        reasons.append(
            "a ready vector index did not load its graphs or reads past the rescoring bound: "
            "its graph files did not restore with its parts"
        )
    return reasons + report.errors


def _seconds(s: float) -> timedelta:
    return timedelta(seconds=s)


# -- the steps after the restore ------------------------------------------------------------


@dataclass
class Measured:
    """What the steps after the restore found, in one connection."""

    reconcile_exit: int = 1
    reconcile_s: float = 0.0
    census_s: float = 0.0
    index_rebuild: dict[str, IndexRebuild] = field(default_factory=dict)
    index_rebuild_s: float = 0.0
    scopes_warm_s: dict[str, float] = field(default_factory=dict)
    warm_up_s: float = 0.0
    graphs_restored: bool = True
    errors: list[str] = field(default_factory=list)


def planes() -> dict[str, Plane]:
    """The build plane of each vector class with an index the build passes keep."""
    from server.knowledge.app.vector_index_build import DOCUMENTS
    from server.memory.app.vector_index_build import MEMORY

    return {"documents": DOCUMENTS, "memory": MEMORY}


def built(state: IndexState) -> bool:
    """Whether a scope's index is ready for its newest reset."""
    from server.core.vectors.index import domain as vi

    return state.build == vi.READY and state.detail.get("reset") == state.reset


def ended(state: IndexState) -> str:
    """`rebuilt` or `failed` once a scope's build of its newest reset ended, else ''."""
    from server.core.vectors.index import domain as vi

    if state.detail.get("reset") != state.reset:
        return ""
    return {vi.READY: "rebuilt", vi.FAILED: "failed"}.get(state.build, "")


def noted(ctx: PassContext, outcome: Mapping[str, int]) -> str:
    """The failures a build pass noted, '' for none: each one's step and error type, never
    its text. A namespace whose build raised is noted in the pass's context and counted in
    `outcome`; an unread memory budget is only noted."""
    count = max(ctx.count, int(outcome.get("errors") or 0))
    if not count:
        return ""
    kinds = sorted({f"{what or 'build'} {error}" for what, error, _ in ctx.failures})
    return f"noted failures: {count}" + (f" ({', '.join(kinds)})" if kinds else "")


async def rebuild(
    by_class: Mapping[str, Plane], deadline: float, errors: list[str]
) -> dict[str, IndexRebuild]:
    """Every `hnsw` scope whose index is not ready for its newest reset, built again by the
    class's build pass run in this process, until each is ready or failed or `deadline`
    (monotonic) passes. One entry per class with a scope to build. Each pass is bound as a
    worker pass resuming from the cursor the class's previous pass left, so the hourly
    orphan sweep runs hourly here too. A pass that raises or notes a failure ends its
    class's rebuild, its cause in `errors`: polling on would wait out the deadline, since
    such a pass leaves its scopes as they were."""
    from server.core.ch import set_query_tag
    from server.core.vectors.index import build
    from server.core.vectors.index import domain as vi
    from server.core.vectors.index import state as index_state
    from server.workers import pass_context

    pending: dict[str, set[tuple[str, str]]] = {}
    for cls, plane in by_class.items():
        states = await index_state.build_states(plane.spec)
        if scopes := {(s.org, s.namespace) for s in states if s.method == vi.HNSW and not built(s)}:
            pending[cls] = scopes
    reset = {cls: len(scopes) for cls, scopes in pending.items()}
    counts: dict[str, Counter[str]] = {cls: Counter() for cls in pending}
    seconds: dict[str, float] = {}
    cursors: dict[str, str] = {}
    start = time.monotonic()
    try:
        while any(pending.values()) and time.monotonic() < deadline:
            for cls, scopes in pending.items():
                if not scopes:
                    continue
                plane = by_class[cls]
                set_query_tag(f"restore_drill.rebuild.{cls}")
                ctx = pass_context.begin(f"restore_drill.{cls}", resume_cursor=cursors.get(cls, ""))
                try:
                    outcome = await build.run_once(plane)
                except Exception as e:  # noqa: BLE001 — a failing pass ends the class's rebuild, a finding of the drill
                    _failure(errors, f"the {cls} build pass failed: {error_with_code(e)}")
                    scopes.clear()
                else:
                    cursors[cls] = ctx.cursor or ctx.resume_cursor
                    for s in await index_state.build_states(plane.spec):
                        if (s.org, s.namespace) in scopes and (end := ended(s)):
                            counts[cls][end] += 1
                            scopes.discard((s.org, s.namespace))
                    if why := noted(ctx, outcome):
                        _failure(errors, f"the {cls} build pass {why}")
                        scopes.clear()
                if not scopes:
                    seconds[cls] = time.monotonic() - start
            if any(pending.values()):
                await asyncio.sleep(REBUILD_POLL_S)
    finally:
        pass_context.clear()
        set_query_tag("")
    return {
        cls: IndexRebuild(
            reset=reset[cls],
            rebuilt=counts[cls]["rebuilt"],
            failed=counts[cls]["failed"],
            seconds=round(seconds.get(cls, time.monotonic() - start), 3),
        )
        for cls in reset
    }


async def warm_up(
    by_class: Mapping[str, Plane], deadline: float, errors: list[str]
) -> tuple[dict[str, float], bool]:
    """Each ready `hnsw` scope's graphs loaded through one candidate read with a stored
    vector, as a replica's first search loads them: seconds by `<class>:<org>/<namespace>`.
    And whether every one still reads within the rescoring bound its build was called
    ready under: a part whose graph files did not restore is scanned whole. A scope not
    reached by `deadline` (monotonic) is not loaded, and their count goes to `errors`."""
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
                if s.method != vi.HNSW or s.build != vi.READY:
                    continue
                if time.monotonic() >= deadline:
                    unloaded += 1
                    continue
                scope = f"{cls}:{s.org}/{s.namespace}"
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
                        f"{error_with_code(e)}"
                    )
                    graphs = False
                    continue
                if len(warm) < WARM_SCOPES:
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
    reconcile_report: Path,
    *,
    deadline: float,
    by_class: Mapping[str, Plane],
) -> Measured:
    """The reconcile, the rebuild, the warm-up and the census, on one connection. A step
    that raises or notes a failure is a finding of the drill, and the steps after it still
    run."""
    from server.cli import journal_replay, restore

    out = Measured()
    steps: list[StepTime] = []
    start = time.monotonic()
    try:
        out.reconcile_exit = await restore.reconcile(
            "clickhouse",
            journal_replay.earliest(journal.points),
            apply=True,
            # The copy's connected accounts hold the grants production still serves on.
            revoke=False,
            ch=ch,
            steps=steps,
            journal=journal,
        )
    except Exception as e:  # noqa: BLE001 — a reconcile that raises is the drill's finding, in its verdict
        _failure(out.errors, f"the reconcile failed: {error_with_code(e)}")
    finally:
        restore.end_report(journal.report, reconcile_report, steps, out.reconcile_exit)
    out.census_s = sum(s.seconds for s in steps if s.step == "journal_census")
    out.reconcile_s = time.monotonic() - start - out.census_s
    start = time.monotonic()
    try:
        out.index_rebuild = await rebuild(by_class, deadline, out.errors)
    except Exception as e:  # noqa: BLE001 — a rebuild that raises is the drill's finding, in its verdict
        _failure(out.errors, f"the index rebuild failed: {error_with_code(e)}")
    out.index_rebuild_s = time.monotonic() - start
    start = time.monotonic()
    try:
        out.scopes_warm_s, out.graphs_restored = await warm_up(by_class, deadline, out.errors)
    except Exception as e:  # noqa: BLE001 — a warm-up that raises is the drill's finding, in its verdict
        _failure(out.errors, f"the warm-up failed: {error_with_code(e)}")
        out.graphs_restored = False  # not seen restored
    out.warm_up_s = time.monotonic() - start
    return out


# -- run ------------------------------------------------------------------------------------


def _step_seconds(steps: Sequence[StepTime], name: str) -> float:
    return round(sum(s.seconds for s in steps if s.step == name), 3)


def run(capacity_class: CapacityClass, pairs: Sequence[tuple[str, str]], report_path: Path) -> int:
    """The drill; its exit code: 0 passed, 1 failed, else the restore's own refusal.
    Synchronous, as `restore_groups` is: the restore runs with no event loop, and every
    step after it in one connection."""
    from server.cli import backup, journal_replay, restore
    from server.cli._paths import create_private
    from server.core import governance_journal_store as journal_store

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("loom restore-drill run runs with no event loop running")
    bound = RECOVERY_TIME[capacity_class]
    started_at = datetime.now(UTC)
    start = time.monotonic()
    deadline = start + bound.total_seconds()
    steps: list[StepTime] = []
    code = backup.restore_groups(pairs, apply=True, timings=steps)
    if code:
        print(
            f"loom restore-drill: the restore exited {code}: the drill stopped, no report written",
            file=sys.stderr,
        )
        return code
    points = {g: parse_path(p).replay_from.replace(tzinfo=UTC) for g, p in pairs}
    group_points = [journal_replay.GroupPoint(g, points[g]) for g in GROUPS]
    report = journal_replay.new_report(
        "clickhouse", group_points, apply=True, store=journal_store.configured()
    )
    journal = journal_replay.JournalRun(
        group_points, report, journal_store.open_store(read_only=True), read_only=True
    )
    reconcile_path = reconcile_report_path(report_path)
    with restore.bulk_deadline(dry_run=False, restored="clickhouse"):
        measured = run_connected(
            lambda ch: measure(ch, journal, reconcile_path, deadline=deadline, by_class=planes()),
            org_free=writes("reconciles and rebuilds the drill deployment's restored copy"),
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
        scopes_warm_s=measured.scopes_warm_s,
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


def read_report(path: Path) -> DrillReport:
    """The drill report at `path`; ValueError naming why it is not one."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"cannot read it: {e.strerror or e}") from None
    try:
        return DrillReport.model_validate_json(text)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(map(str, first["loc"]))
        raise ValueError(f"not a restore drill report: {where}: {first['msg']}") from None


def drill_row(report: DrillReport, *, actor: str) -> Any:
    """The `drill` row of `loom.backup_points` for `report`: its detail is the report
    without the per-scope timings, which stay in the operator's file."""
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
        detail=report.model_dump(mode="json", exclude={"scopes_warm_s"}),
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
        "again, load the graphs and run the residue census, each timed; write the report "
        "FILE (owner-only) and FILE.reconcile.json. Exits 0 when the drill passed, 1 when "
        "it failed, 2 when refused.",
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
    restored, the paths pass every check of `loom backup restore`'s, and name every group."""
    from server.cli.backup import RESTORE_PREFIX, restore_refusal
    from server.cli.hygiene import bucket_client_installed
    from server.cli.restore_report import refusal
    from server.core import governance_journal_store as journal_store

    pairs: list[tuple[str, str]] = []
    for source in args.sources:
        group, sep, path = source.partition("=")
        if not sep or group not in GROUPS:
            return [], (
                f"--from {source}: name a group (governance, memory or content), then = and "
                "the path loom backup run printed"
            )
        pairs.append((group, path))
    if why := restore_refusal(pairs)[1]:
        return [], why.removeprefix(RESTORE_PREFIX)
    if sorted(g for g, _ in pairs) != sorted(GROUPS):
        return [], "a drill restores every group: name --from once for each of " + ", ".join(GROUPS)
    report = Path(args.report)
    for path in (report, reconcile_report_path(report)):
        if why := refusal(path):
            return [], f"--report: {why}"
    if not journal_store.configured():
        return [], (
            "the drill reconciles from the governance journal: set "
            "LOOM_GOVERNANCE_JOURNAL_STORE to production's store, with read-only credentials"
        )
    if not bucket_client_installed():
        return [], "an erasure the reconcile runs again lists the document bucket"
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
        report = read_report(path)
    except ValueError as e:
        print(f"loom restore-drill record: {path}: {e}", file=sys.stderr)
        return 2
    row = drill_row(report, actor=operator_actor())

    async def _go(ch: Any) -> int:
        await backup_points.record(row, ch=ch)
        print(f"recorded: restore drill {report.verdict}, {report.capacity_class}")
        return 0

    return run_connected(_go, org_free=writes("records a restore drill"))
