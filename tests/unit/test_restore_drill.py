"""`loom restore-drill run | record` (`server/cli/restore_drill.py`): the verdict's rules, the
rebuild of the vector indexes the reconcile reset, reported per class, the report's
version and model, the `drill` row `record` writes and the alert's reading of it, and the
run's order: the restore with no event loop, then every later step on one connection."""

from __future__ import annotations

import argparse
import asyncio
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server import __version__
from server.cli import backup, restore, restore_drill
from server.cli.restore import StepTime
from server.cli.restore_drill import DrillReport, DrillTimings, IndexRebuild, drill_row
from server.core import backup_points
from server.core import governance_journal_store as journal_store
from server.core.backup_groups import GROUPS, RECOVERY_TIME, backup_path
from server.core.vectors.index import build
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.observability import otel_probes
from tests.unit import clickhouse_local

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
POINT = datetime(2026, 6, 1, 8, 0)
HEAD = 356
PATHS = [(g, backup_path(g, POINT, HEAD, None, retake=False)) for g in GROUPS]


def _timings(**seconds: float) -> DrillTimings:
    base = dict.fromkeys(
        ("migrate_s", "restore_s", "journal_replay_s", "index_rebuild_s", "warm_up_s", "census_s"),
        60.0,
    )
    base |= seconds
    return DrillTimings(**base, total_s=sum(base.values()))


def _report(**fields: Any) -> DrillReport:
    values: dict[str, Any] = {
        "capacity_class": "10m",
        "loom_version": __version__,
        "started_at": NOW - timedelta(hours=1),
        "ended_at": NOW,
        "points": {g: POINT.replace(tzinfo=UTC) for g in GROUPS},
        "bound_s": RECOVERY_TIME["10m"].total_seconds(),
        "timings": _timings(),
        "reconcile_exit": 0,
        "recovery_target_met": True,
        "removals_applied": 2,
        "census_rows": 0,
        "index_resets": 3,
        "index_rebuild": {
            "documents": IndexRebuild(reset=3, rebuilt=3, failed=0, seconds=120.0),
            "memory": IndexRebuild(reset=1, rebuilt=1, failed=0, seconds=30.0),
        },
        "graphs_restored": True,
        "scopes_warm_s": {"documents:acme/docs": 1.5},
        "verdict": "passed",
    }
    return DrillReport(**(values | fields))


# -- the verdict -----------------------------------------------------------------------------


def test_a_drill_that_meets_every_condition_passes() -> None:
    assert restore_drill.verdict(_report()) == []


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        (
            {"timings": _timings(restore_s=5 * 3600 + 12 * 60 - 300)},
            "total 5h12m is past the 10m recovery time 4h",
        ),
        ({"reconcile_exit": 1}, "the reconcile exited 1: its report names why"),
        ({"census_rows": 4}, "the erasure residue census found 4 rows in scope"),
        (
            {
                "index_rebuild": {
                    "documents": IndexRebuild(reset=41, rebuilt=38, failed=0, seconds=9.0)
                },
                "index_resets": 41,
            },
            "documents: 3 of 41 reset scopes not rebuilt",
        ),
        (
            {
                "index_rebuild": {
                    "documents": IndexRebuild(reset=3, rebuilt=2, failed=1, seconds=9.0)
                }
            },
            "documents: 1 of 3 reset scopes failed their build",
        ),
        (
            {"index_resets": 5},
            "the reconcile reset 5 vector indexes, and the drill found 4 to build again",
        ),
        (
            {"graphs_restored": False},
            "a ready vector index did not load its graphs or reads past the rescoring bound: "
            "its graph files did not restore with its parts",
        ),
    ],
)
def test_each_failed_condition_is_one_reason(fields: dict[str, Any], reason: str) -> None:
    assert restore_drill.verdict(_report(**fields)) == [reason]


def test_a_rebuild_that_pushes_the_total_past_the_bound_fails() -> None:
    # Every other step fits in 5 minutes; the rebuild alone takes the run past 4 hours.
    report = _report(timings=_timings(index_rebuild_s=4 * 3600))
    assert report.timings.total_s - report.timings.index_rebuild_s < 600
    assert restore_drill.verdict(report) == ["total 4h05m is past the 10m recovery time 4h"]


def test_the_report_needs_its_loom_version_and_its_own_format() -> None:
    text = _report().model_dump(mode="json")
    for missing in ("loom_version", "capacity_class", "verdict"):
        with pytest.raises(ValidationError):
            DrillReport.model_validate({k: v for k, v in text.items() if k != missing})
    with pytest.raises(ValidationError):
        DrillReport.model_validate(text | {"loom_version": ""})
    with pytest.raises(ValidationError):
        DrillReport.model_validate(text | {"format": "loom-restore-report"})
    with pytest.raises(ValidationError):
        DrillReport.model_validate(text | {"capacity_class": "1b"})


# -- the rebuild -----------------------------------------------------------------------------


def _state(
    ns: str, build_value: str, *, reset: int, built_for: int, method: str = vi.HNSW
) -> IndexState:
    return IndexState(
        org="acme",
        namespace=ns,
        method=method,
        method_age_ms=0,
        reset=reset,
        reset_pending=False,
        build=build_value,
        build_age_ms=0,
        detail={"reset": built_for},
        ages_ms={},
    )


class _Planes:
    """Each class's states, which each build pass moves one step along `script`."""

    def __init__(self, script: dict[str, list[list[IndexState]]]) -> None:
        self.script = script
        self.passes: dict[str, int] = dict.fromkeys(script, 0)
        self.planes = {
            cls: SimpleNamespace(spec=SimpleNamespace(name=cls), store=None, hooks=None)
            for cls in script
        }

    async def build_states(self, spec: Any) -> list[IndexState]:
        steps = self.script[spec.name]
        return steps[min(self.passes[spec.name], len(steps) - 1)]

    async def run_once(self, plane: Any) -> dict[str, int]:
        self.passes[plane.spec.name] += 1
        return {}


@pytest.fixture
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_drill, "REBUILD_POLL_S", 0)


def test_the_rebuild_reports_each_class_it_built_again(
    monkeypatch: pytest.MonkeyPatch, no_wait: None
) -> None:
    script = {
        "documents": [
            [
                _state("a", vi.READY, reset=7, built_for=5),
                _state("b", vi.READY, reset=7, built_for=5),
                _state("c", vi.READY, reset=0, built_for=0),
                _state("d", vi.READY, reset=7, built_for=5, method=vi.BRUTE_FORCE),
            ],
            [
                _state("a", vi.BUILDING, reset=7, built_for=7),
                _state("b", vi.FAILED, reset=7, built_for=7),
                _state("c", vi.READY, reset=0, built_for=0),
            ],
            [
                _state("a", vi.READY, reset=7, built_for=7),
                _state("b", vi.FAILED, reset=7, built_for=7),
                _state("c", vi.READY, reset=0, built_for=0),
            ],
        ],
        "memory": [
            [_state("m", vi.BUILDING, reset=9, built_for=9)],
            [_state("m", vi.READY, reset=9, built_for=9)],
        ],
    }
    fake = _Planes(script)
    monkeypatch.setattr(index_state, "build_states", fake.build_states)
    monkeypatch.setattr(build, "run_once", fake.run_once)
    out = asyncio.run(restore_drill.rebuild(fake.planes, deadline=float("inf")))
    assert {cls: (r.reset, r.rebuilt, r.failed) for cls, r in out.items()} == {
        "documents": (2, 1, 1),
        "memory": (1, 1, 0),
    }
    assert fake.passes == {"documents": 2, "memory": 1}


def test_nothing_reset_reports_no_class_and_no_rebuild_time(
    monkeypatch: pytest.MonkeyPatch, no_wait: None
) -> None:
    fake = _Planes({"documents": [[_state("a", vi.READY, reset=3, built_for=3)]], "memory": [[]]})
    monkeypatch.setattr(index_state, "build_states", fake.build_states)
    monkeypatch.setattr(build, "run_once", fake.run_once)
    assert asyncio.run(restore_drill.rebuild(fake.planes, deadline=float("inf"))) == {}
    assert fake.passes == {"documents": 0, "memory": 0}


def test_a_rebuild_stops_at_the_deadline_leaving_the_rest_not_rebuilt(
    monkeypatch: pytest.MonkeyPatch, no_wait: None
) -> None:
    fake = _Planes({"documents": [[_state("a", vi.BUILDING, reset=3, built_for=3)]]})
    monkeypatch.setattr(index_state, "build_states", fake.build_states)
    monkeypatch.setattr(build, "run_once", fake.run_once)
    out = asyncio.run(restore_drill.rebuild(fake.planes, deadline=0.0))
    assert out["documents"].model_dump(exclude={"seconds"}) == {
        "reset": 1,
        "rebuilt": 0,
        "failed": 0,
    }


def test_a_failing_build_pass_ends_its_class(
    monkeypatch: pytest.MonkeyPatch, no_wait: None, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _Planes({"documents": [[_state("a", vi.BUILDING, reset=3, built_for=3)]]})

    async def failing(_plane: Any) -> dict[str, int]:
        raise RuntimeError("no budget")

    monkeypatch.setattr(index_state, "build_states", fake.build_states)
    monkeypatch.setattr(build, "run_once", failing)
    out = asyncio.run(restore_drill.rebuild(fake.planes, deadline=float("inf")))
    assert (out["documents"].rebuilt, out["documents"].failed) == (0, 0)
    assert "the documents build pass failed" in capsys.readouterr().out


# -- record ----------------------------------------------------------------------------------


def test_record_writes_the_drill_row_without_the_scope_timings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    report = _report(verdict="failed", reasons=["the reconcile exited 1: its report names why"])
    path = tmp_path / "drill.json"
    path.write_text(report.model_dump_json())
    written: list[Any] = []

    class _CH:
        async def insert(
            self, table: str, rows: list[dict[str, Any]], settings: Any = None
        ) -> None:
            written.append((table, rows))

    monkeypatch.setattr(restore_drill, "run_connected", lambda go, **_: asyncio.run(go(_CH())))
    args = argparse.Namespace(report=str(path))
    assert restore_drill._cmd_record(args) == 0
    ((table, (row,)),) = written
    assert table == backup_points.TABLE
    assert row["table_group"] == "drill" and row["status"] == "failed"
    assert row["point"] == POINT and row["finished_at"] == NOW.replace(tzinfo=None)
    detail = json.loads(row["detail"])
    assert "scopes_warm_s" not in detail
    assert detail["loom_version"] == __version__ and detail["capacity_class"] == "10m"
    assert detail["reasons"] == ["the reconcile exited 1: its report names why"]
    passed = restore_drill.drill_row(_report(), actor="cli:op")
    assert passed.status == "completed"


def test_record_refuses_a_file_that_is_not_a_drill_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "drill.json"
    path.write_text(json.dumps({"format": "loom-restore-report", "version": 1}))
    assert restore_drill._cmd_record(argparse.Namespace(report=str(path))) == 2
    assert "not a restore drill report" in capsys.readouterr().err


def _probe(monkeypatch: pytest.MonkeyPatch, drill_rows: list[dict[str, Any]]) -> list[Any]:
    empty = SimpleNamespace(column_names=["table_group"], result_rows=[])
    columns = ["status", "finished_at", "detail"]
    drills = SimpleNamespace(
        column_names=columns, result_rows=[[r[c] for c in columns] for r in drill_rows]
    )
    client = SimpleNamespace(
        query=lambda q: drills if q == backup_points.LATEST_DRILL_SQL else empty
    )
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    return otel_probes._probe_backups()["restore_drill_failed"]


def test_the_alerts_reading_follows_the_newest_drill_row(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _probe(monkeypatch, []) == []
    failed = {"status": "failed", "finished_at": NOW.replace(tzinfo=None), "detail": "{}"}
    assert _probe(monkeypatch, [failed]) == [(1.0, {})]
    assert _probe(monkeypatch, [failed | {"status": "completed"}]) == [(0.0, {})]


def test_the_doctor_line_reads_the_newest_drill(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli import doctor

    ended = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    failed = _report(
        timings=_timings(index_rebuild_s=4 * 3600), verdict="failed", reasons=["total past"]
    )
    answers: list[Any] = [
        [],
        [
            {
                "status": "completed",
                "finished_at": f"{ended:%Y-%m-%d %H:%M:%S.000}",
                "detail": json.dumps(drill_row(_report(), actor="cli:op").detail),
            }
        ],
        [
            {
                "status": "failed",
                "finished_at": f"{ended:%Y-%m-%d %H:%M:%S.000}",
                "detail": json.dumps(drill_row(failed, actor="cli:op").detail),
            }
        ],
        RuntimeError("HTTP 404: Table loom.backup_points does not exist"),
    ]

    def query(_settings: Any, sql: str, _params: Any) -> Any:
        assert sql.startswith(backup_points.LATEST_DRILL_SQL)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(doctor, "_doctor_ch_query", query)
    lines = [doctor._doctor_restore_drill_check(None) for _ in range(4)]
    assert [(name, grade) for name, grade, _ in lines] == [
        ("restore_drill", doctor.WARN),
        ("restore_drill", doctor.PASS),
        ("restore_drill", doctor.FAIL),
        ("restore_drill", doctor.WARN),
    ]
    assert lines[0][2].startswith("none recorded: run loom restore-drill each release")
    assert lines[1][2] == "passed 2h ago (10m, 6m of 4h, 4 index scopes rebuilt in 1m)"
    assert (
        lines[2][2] == "failed 2h ago (10m, 4h05m of 4h, 4 index scopes rebuilt in 4h): total past"
    )
    assert lines[3][2].startswith("could not read loom.backup_points")


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_newest_drill_by_its_end_is_read_and_no_backup_read_takes_a_drill() -> None:
    rows = [
        ("drill", "2026-06-01 08:00:00", "2026-06-01 09:00:00", "failed"),
        ("drill", "2026-06-01 08:00:00", "2026-06-02 09:00:00", "completed"),
        ("drill", "2026-05-30 08:00:00", "2026-05-31 09:00:00", "failed"),
        ("governance", "2026-06-03 08:00:00", "2026-06-03 09:00:00", "completed"),
    ]
    values = ", ".join(f"('{g}', '{p}', '{p}', '{f}', '{s}')" for g, p, f, s in rows)
    setup = [
        clickhouse_local.ddl("backup_points"),
        "INSERT INTO loom.backup_points (table_group, point, started_at, finished_at, status) "
        f"VALUES {values}",
    ]
    drill = backup_points.drill_of(clickhouse_local.run(setup, backup_points.LATEST_DRILL_SQL))
    assert drill is not None and drill.passed
    assert drill.finished_at == datetime(2026, 6, 2, 9, 0)
    heads = backup_points.head_rows(clickhouse_local.run(setup, backup_points.RESTORABLE_SQL))
    assert [h.table_group for h in heads] == ["governance"]


# -- run -------------------------------------------------------------------------------------


@pytest.fixture
def drill_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`run` with the restore, the reconcile and the build planes faked: what each saw."""
    seen: dict[str, Any] = {"connections": 0, "restore_loop": None}

    def restore_groups(pairs: Any, *, apply: bool, timings: list[StepTime]) -> int:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            seen["restore_loop"] = False
        else:
            seen["restore_loop"] = True
        seen["pairs"] = list(pairs)
        timings += [
            StepTime(step="migrate", started="", seconds=10.0),
            StepTime(step="restore", started="", seconds=100.0),
            StepTime(step="migrate", started="", seconds=5.0),
        ]
        return seen.get("restore_code", 0)

    async def reconcile(restored: str, point: datetime, **kwargs: Any) -> int:
        seen["reconcile"] = (restored, point, kwargs["apply"], kwargs["journal"].read_only)
        kwargs["steps"].append(StepTime(step="journal_census", started="", seconds=2.0))
        return 0

    def run_connected(go: Any, **_: Any) -> Any:
        seen["connections"] += 1
        return asyncio.run(go(object()))

    async def nothing_serves() -> str:
        return ""

    monkeypatch.setattr(backup, "restore_groups", restore_groups)
    monkeypatch.setattr(restore, "reconcile", reconcile)
    monkeypatch.setattr(restore_drill, "run_connected", run_connected)
    monkeypatch.setattr(restore_drill, "_postgres_serves", nothing_serves)
    monkeypatch.setattr(restore_drill, "planes", dict)
    monkeypatch.setattr(journal_store, "configured", lambda: "")
    return seen


def test_run_restores_with_no_loop_then_runs_every_later_step_on_one_connection(
    drill_env: dict[str, Any], tmp_path: Path
) -> None:
    path = tmp_path / "drill.json"
    assert restore_drill.run("10m", PATHS, path) == 0
    assert drill_env["restore_loop"] is False and drill_env["pairs"] == PATHS
    assert drill_env["connections"] == 1
    restored, point, apply, read_only = drill_env["reconcile"]
    assert (restored, point, apply, read_only) == (
        "clickhouse",
        POINT.replace(tzinfo=UTC),
        True,
        True,
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    report = DrillReport.model_validate_json(path.read_text())
    assert report.loom_version == __version__
    assert report.verdict == "passed" and report.index_rebuild == {}
    assert report.timings.migrate_s == 15.0 and report.timings.restore_s == 100.0
    assert report.timings.census_s == 2.0 and report.timings.index_rebuild_s < 1.0
    assert report.points == {g: POINT.replace(tzinfo=UTC) for g in GROUPS}
    assert report.bound_s == RECOVERY_TIME["10m"].total_seconds()
    assert (tmp_path / "drill.json.reconcile.json").exists()


def test_a_refused_restore_stops_the_drill_with_no_report(
    drill_env: dict[str, Any], tmp_path: Path
) -> None:
    drill_env["restore_code"] = 2
    path = tmp_path / "drill.json"
    assert restore_drill.run("10m", PATHS, path) == 2
    assert drill_env["connections"] == 0 and not path.exists()


def test_run_refuses_inside_an_event_loop(tmp_path: Path) -> None:
    async def inside() -> None:
        restore_drill.run("10m", PATHS, tmp_path / "drill.json")

    with pytest.raises(RuntimeError, match="no event loop running"):
        asyncio.run(inside())


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["--from", f"governance={PATHS[0][1]}"], "a drill restores every group"),
        (["--from", "staging=x"], "name a group"),
        ([*(f"--from={g}={p}" for g, p in PATHS[:2]), "--from", "content=nope"], "is not a path"),
        ([f"--from={g}={p}" for g, p in PATHS], "LOOM_GOVERNANCE_JOURNAL_STORE"),
    ],
)
def test_run_refuses_a_partial_or_unreadable_source_list(
    argv: list[str],
    why: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(journal_store, "configured", lambda: "")
    parser = argparse.ArgumentParser()
    restore_drill._add_restore_drill_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(
        [
            "restore-drill",
            "run",
            "--capacity-class",
            "10m",
            "--report",
            str(tmp_path / "d.json"),
            *argv,
        ]
    )
    assert args.func(args) == 2
    assert why in capsys.readouterr().err
