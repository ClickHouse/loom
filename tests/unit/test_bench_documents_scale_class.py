"""bench/documents_scale_class.py: admission, the report header and the spend cap, the
selection rules of each leg, the settings plan and its apply, the scratch tables and
the scope loaders. No server, no store, no spend: ClickHouse is a recording fake and the
settings op an `httpx.MockTransport`."""

from __future__ import annotations

import argparse
import asyncio
import calendar
import contextlib
import json
import re
import socket
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from bench import documents_scale as ds
from bench import documents_scale_arms as arms
from bench import documents_scale_class as dsc
from bench import documents_scale_corpus as cf
from bench import documents_scale_load as dsl
from bench import documents_scale_per_item as dpi
from bench._gate import Verdict
from bench.scale_load import LoopResult, bounded_samples
from server.cli.restore_drill import DrillReport, DrillTimings, IndexRebuild
from server.core import capacity_class
from server.core.backup_groups import GROUPS, RECOVERY_TIME, CapacityClass
from server.core.bm25 import MIN_TERM_LEN, words_sql
from server.core.vectors.index.classes import (
    VECTOR_CLASSES,
    VECTOR_COLUMNS,
    Excluded,
    scanned_columns,
)
from server.core.vectors.search_settings import shortlist_multiplier_at
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.settings import Settings, settings
from server.settings._live import is_live
from tests.integration._fake_idp import FakeIdP
from tests.unit import clickhouse_local
from tests.unit.test_bench_documents_scale_governance import _shape

ROOT = Path(__file__).resolve().parents[2]
LISTED = next(iter(cf.corpora().values()))


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Ch:
    """A ClickHouse client that records every statement. The spend reads `usd` (one
    value a read, the last repeated); a scratch table exists when `tables` names it; the
    query log holds no call; a count answers `count`."""

    def __init__(
        self, usd: list[float] | None = None, count: int = 0, tables: set[str] | None = None
    ) -> None:
        self.usd = list(usd or [0.0])
        self.count = count
        self.tables = tables or set()
        self.commands: list[str] = []
        self.queries: list[str] = []

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)

    def query(self, sql: str, **kw: Any) -> _Result:
        self.queries.append(sql)
        if "upstream_cost_usd" in sql:
            return _Result([(self.usd.pop(0) if len(self.usd) > 1 else self.usd[0],)])
        if "FROM system.tables" in sql and "name = {t:String}" in sql:
            return _Result([(int(kw["parameters"]["t"] in self.tables),)])
        if "GROUP BY log_comment" in sql:
            return _Result([])
        return _Result([(self.count,)])


FLOOR = settings.vector_search_quantized_min_shortlist
CONCURRENT = settings.vector_scan_concurrent_read_min_rows


def _run(ch: Any = None, cls: CapacityClass = "10m", cap: float = 10.0) -> dsc.ClassRun:
    ch = ch or _Ch()
    run = dsc.ClassRun(
        "http://bench",
        {},
        ch,
        cls,
        LISTED,
        LISTED.dims,
        ds.SIZES["fifth"],
        True,
        dsc.Spend(cap, 0.0, 0.0),
        {"Authorization": "Bearer admin"},
        dsc.Scratch(ch),
    )
    run.settings = {
        name: {"name": name, "value": value}
        for name, value in ((dsc.SHORTLIST_FLOOR, FLOOR), (dsc.CONCURRENT_SETTING, CONCURRENT))
    }
    return run


def _serve(
    monkeypatch: pytest.MonkeyPatch, handle: Callable[[str, dict[str, Any]], httpx.Response]
) -> list[tuple[str, dict[str, Any]]]:
    """Answer the run's requests, sync and async, by `handle(path, body)`, and keep each
    one sent. The query log reads and the settings' refresh wait are stubbed."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def route(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        sent.append((request.url.path, body))
        return handle(request.url.path, body)

    transport = httpx.MockTransport(route)
    monkeypatch.setattr(
        dsc.ClassRun,
        "http",
        lambda self: httpx.Client(base_url="http://bench", transport=transport),
    )
    monkeypatch.setattr(
        dsc.ClassRun,
        "async_http",
        lambda self: httpx.AsyncClient(base_url="http://bench", transport=transport),
    )
    monkeypatch.setattr(dsc, "flush_logs", lambda *_a, **_k: None)
    monkeypatch.setattr(dsc, "op_reads", lambda *_a, **_k: {"clickhouse_cpu_ms_per_call": 1.0})
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    return sent


PROBES = [cf.Query(f"q{i}", f"query {i}", [0.0]) for i in range(3)]
HITS = [{"source_uri": "s", "chunk_idx": i, "distance": 0.1 * i} for i in range(3)]


# --- admission ----------------------------------------------------------------------------


def test_a_listed_corpus_at_its_width_admits() -> None:
    assert dsc.admits(LISTED, LISTED.dims) == ""


def test_a_corpus_that_is_not_listed_does_not_admit() -> None:
    other = replace(LISTED, files={"elsewhere.parquet": "0" * 64})
    assert dsc.admits(other, LISTED.dims) == f"{LISTED.name} is not a listed corpus"


def test_random_vectors_do_not_admit() -> None:
    generated = cf.random_corpus("fake-model", LISTED.dims, 1000, 10)
    assert "random vectors" in dsc.admits(generated, LISTED.dims)


def test_a_width_the_corpus_lacks_does_not_admit() -> None:
    assert dsc.admits(LISTED, LISTED.dims * 2) == (
        f"{LISTED.name} has no {LISTED.dims * 2}-dimension vectors"
    )


def _argv(*extra: str, corpus: str = "random") -> list[str]:
    return [
        "--capacity-class",
        "10m",
        "--corpus",
        corpus,
        "--dim",
        "64",
        "--spend-cap-usd",
        "1",
        "--tokens",
        "absent-tokens.json",
        "--base-url",
        "http://127.0.0.1:9",
        *extra,
    ]


@pytest.mark.parametrize("flag", ["--admission", "--apply-settings"])
def test_a_run_that_does_not_admit_exits_3_before_any_request(
    flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert dsc.main(_argv(flag)) == 3
    assert "random vectors" in capsys.readouterr().err


def test_an_unlisted_corpus_for_admission_exits_3() -> None:
    assert dsc.main(_argv("--admission", corpus="not-a-listed-corpus")) == 3


def test_an_unlisted_corpus_without_admission_refuses_the_setup() -> None:
    assert dsc.main(_argv(corpus="not-a-listed-corpus")) == 2


def test_an_admission_run_on_another_shape_exits_3_before_any_request(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = _argv("--admission", "--shape", "fifth", "--dim", str(LISTED.dims), corpus=LISTED.name)
    assert dsc.main(argv) == 3
    assert "the reference shape, --shape full" in capsys.readouterr().err
    assert dsc.REFERENCE_SHAPE == "full" and dsc.parser().parse_args(_argv()).shape == "full"


def test_a_leg_that_does_not_run_at_the_class_refuses_the_setup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert dsc.main(_argv("--leg", "graph", "--leg", "ivf-vs-scan")) == 2
    assert "not run at class 10m: ivf-vs-scan" in capsys.readouterr().err


def test_the_per_item_leg_runs_only_when_named_and_before_the_governance_leg() -> None:
    assert dpi.NAME not in dsc.ordered_legs([dsc.EVERY_LEG], "10m")
    assert dsc.ordered_legs(["governance", dpi.NAME, "graph"], "10m") == [
        "graph",
        dpi.NAME,
        "governance",
    ]
    assert dsc.ordered_legs([dsc.EVERY_LEG, dpi.NAME], "100m")[-2:] == [dpi.NAME, "governance"]


@pytest.mark.parametrize("legs", [[dpi.NAME], ["graph", dpi.NAME]])
def test_the_per_item_leg_is_refused_under_the_postgres_authority_before_any_leg(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], legs: list[str]
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "authority", lambda: "postgres")
    monkeypatch.setattr(dsc.ds, "free_server", pytest.fail)
    monkeypatch.setattr(dsc, "harness_env", pytest.fail)
    for leg in dsc.RUNNERS:
        monkeypatch.setitem(dsc.RUNNERS, leg, pytest.fail)
    argv = _argv(*(x for leg in legs for x in ("--leg", leg)))
    assert dsc.main(argv) == 2
    assert f"setup refused: {dpi.AUTHORITY_REFUSAL}" in capsys.readouterr().err
    assert dsc.main([*argv, "--dry-run"]) == 3
    assert f"not ready: {dpi.AUTHORITY_REFUSAL}" in capsys.readouterr().err


def _recording_idp(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What `serving_idp` yields to the run, each time it is entered."""
    served: list[Any] = []
    real = arms.serving_idp

    @contextlib.contextmanager
    def recording(args: argparse.Namespace, *, wanted: bool) -> Iterator[Any]:
        with real(args, wanted=wanted) as idp:
            served.append(idp)
            yield idp

    monkeypatch.setattr(arms, "serving_idp", recording)
    return served


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as held:
        return int(held.getsockname()[1])


def _per_item_argv(out: Path, *extra: str) -> list[str]:
    return _argv("--dim", str(LISTED.dims), "--out", str(out), *extra, corpus=LISTED.name)


def test_the_per_item_leg_signs_in_through_the_served_provider_and_stores_the_arms_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.core import pg

    _ran, out = _passing_run(monkeypatch, tmp_path)
    monkeypatch.setattr(pg, "authority", lambda: "clickhouse")
    order: list[Any] = []
    row = arms.ArmResult(measured={"phases": {}}).row()

    async def signs_in(run: Any) -> None:
        order.append("people")

    async def preflight(run: Any, args: argparse.Namespace) -> None:
        order.append(("preflight", type(run.idp).__name__, args.per_item_rows))

    async def measure(run: Any, args: argparse.Namespace) -> dict[str, Any]:
        order.append("measure")
        return dict(row)

    monkeypatch.setattr(arms, "people_preflight", signs_in)
    monkeypatch.setattr(dpi, "ARM", arms.Arm(preflight, measure, lambda args: 1.0))
    served = _recording_idp(monkeypatch)
    port = _free_port()
    argv = _per_item_argv(
        out, "--leg", dpi.NAME, "--idp-port", str(port), "--per-item-rows", "5000"
    )
    assert dsc.main(argv) == 0
    assert order == ["people", ("preflight", "FakeIdP", 5000), "measure"]
    assert json.loads(out.read_text())["legs"][dpi.NAME] == {"leg": row}
    assert isinstance(served[0], FakeIdP) and served[0].port == port
    # A run that does not name the leg serves no provider.
    served.clear()
    assert dsc.main(_per_item_argv(out, "--leg", "graph")) == 0
    assert served == [None]


def test_a_deployment_naming_another_issuer_withholds_the_per_item_leg_before_any_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.core import pg

    _ran, out = _passing_run(monkeypatch, tmp_path)
    monkeypatch.setattr(pg, "authority", lambda: "clickhouse")
    monkeypatch.setattr(settings, "oidc_issuer", "https://idp.example.com")

    async def reached(run: Any, args: argparse.Namespace) -> None:
        pytest.fail("the arm ran past the people's checks")

    monkeypatch.setattr(dpi, "ARM", arms.Arm(reached, reached, lambda args: 1.0))  # type: ignore[arg-type]
    port = _free_port()
    assert dsc.main(_per_item_argv(out, "--leg", dpi.NAME, "--idp-port", str(port))) == 3
    leg = json.loads(out.read_text())["legs"][dpi.NAME]["leg"]
    assert leg["verdict"] == "withheld"
    assert leg["reason"] == (
        "the deployment's oidc_issuer is https://idp.example.com, the bench serves "
        f"http://127.0.0.1:{port}"
    )


# The version the class run's server answers on /v1/health.
VERSION = "1.4.0"
DRILL_FILE = "drill.json"


def _drill(**fields: Any) -> DrillReport:
    """A passed restore drill of class 10m by the build `VERSION`, with `fields`."""
    steps = ("migrate_s", "restore_s", "journal_replay_s", "index_rebuild_s", "warm_up_s")
    timings = DrillTimings(**dict.fromkeys(steps, 1800.0), census_s=60.0, total_s=9060.0)
    values: dict[str, Any] = {
        "capacity_class": "10m",
        "loom_version": VERSION,
        "started_at": datetime(2026, 6, 1, 2, tzinfo=UTC),
        "ended_at": datetime(2026, 6, 1, 4, 41, tzinfo=UTC),
        "points": dict.fromkeys(GROUPS, datetime(2026, 6, 1, 1, tzinfo=UTC)),
        "bound_s": RECOVERY_TIME["10m"].total_seconds(),
        "timings": timings,
        "reconcile_exit": 0,
        "recovery_target_met": True,
        "removals_applied": 0,
        "census_rows": 0,
        "index_resets": 41,
        "index_rebuild": {
            "documents": IndexRebuild(reset=30, rebuilt=30, failed=0, not_taken=0, seconds=2900.0),
            "memory": IndexRebuild(reset=11, rebuilt=11, failed=0, not_taken=0, seconds=950.0),
        },
        "graphs_restored": True,
        "centroids_restored": True,
        "verdict": "passed",
    }
    return DrillReport(**(values | fields))


DRILL = _drill()
# The report of a run of class 10m against a deployment of the other memory authority.
OTHER_FILE = "other-authority.json"


def _failover_row(authority: str) -> dsc.Row:
    """A passing failover row on a deployment of `authority`."""
    return {**dsc.row("pass", "measured"), "measured": {"shape": {"authority": authority}}}


def _other_drill(**fields: Any) -> DrillReport:
    """A passed restore drill of the other authority's deployment, a day after `DRILL`,
    with `fields`."""
    times = {
        "started_at": datetime(2026, 6, 2, 2, tzinfo=UTC),
        "ended_at": datetime(2026, 6, 2, 4, 41, tzinfo=UTC),
    }
    return _drill(**(times | fields))


def _other_admission(**fields: Any) -> dict[str, Any]:
    """The admission block of the other authority's admission run, short only of this
    authority: every leg of the class passed, every target met, the run passed and its
    own drill passed; with `fields` replaced."""
    return {
        "class_legs_pass": True,
        "targets": [{"key": "knowledge_p95_ms", "met": True}],
        "run_verdict": "pass",
        "needs": ["clickhouse"],
        "restore_drill": dsc.drill_block(_other_drill()),
    } | fields


def _other_report(**fields: Any) -> dict[str, Any]:
    """The report of an admission run of class 10m against a deployment of the Postgres
    authority that this run counts: a corpus that admits, the reference shape, the build
    `VERSION`, a passing failover row and an admission block that holds what this run
    holds itself to (`_other_admission`); with `fields` replaced."""
    return {
        "class": "10m",
        "shape": dsc.REFERENCE_SHAPE,
        "admits": True,
        "server": {"build": "def", "version": VERSION},
        "legs": {"failover": {"leg": _failover_row("postgres")}},
        "admission": _other_admission(),
    } | fields


def _passing_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[list[str], Path]:
    """A 10m admission run whose every leg passes, on a ClickHouse authority deployment,
    with no server or store, a passed drill of its class and build in `DRILL_FILE` and a
    passing failover row of the Postgres authority in `OTHER_FILE` beside its report: the
    legs run so far, and the report's path."""
    ran: list[str] = []

    def passes(leg: str) -> Any:
        def run(_r: dsc.ClassRun, put: dsc.Put) -> None:
            ran.append(leg)
            if leg == "failover":
                put("leg", _failover_row("clickhouse"))
            else:
                put("row", dsc.row("pass", "measured"))

        return run

    for leg in dsc.ALL_LEGS:
        monkeypatch.setitem(dsc.RUNNERS, leg, passes(leg))
    _every_target_met(monkeypatch)
    monkeypatch.setattr(dsc, "harness_env", lambda _path: {})
    monkeypatch.setattr(dsc, "ch_client", lambda _env: _Ch())
    monkeypatch.setattr(dsc, "stage_corpus", lambda *_a: None)
    monkeypatch.setattr(dsc, "attach_mix", lambda *_a: None)
    monkeypatch.setattr(dsc.ClassRun, "read_settings", lambda _self: None)
    monkeypatch.setattr(dsc, "reads_loaded_store", lambda _run: None)
    monkeypatch.setattr(dsc.dsl, "read_tokens", lambda _path: {"admin": "a", "bot": "b"})
    monkeypatch.setattr(dsc.ds, "free_server", lambda *_a: {"build": "abc", "version": VERSION})
    monkeypatch.setattr(dsc.ds, "auth_on", lambda _url: True)
    monkeypatch.setattr(dsc.ds, "own_document_stores", lambda _ch: None)
    (tmp_path / DRILL_FILE).write_text(DRILL.model_dump_json())
    (tmp_path / OTHER_FILE).write_text(json.dumps(_other_report()))
    return ran, tmp_path / "class-10m.json"


def _admission_argv(out: Path, drill: Path | None, *, other: bool = True) -> list[str]:
    """A 10m admission run of every leg writing `out`, with the drill report `drill`
    (None: none) and, with `other`, the other authority's report `OTHER_FILE` beside
    `out`."""
    named = ("--drill-report", str(drill)) if drill else ()
    if other:
        named += ("--other-authority-report", str(out.with_name(OTHER_FILE)))
    return _argv(
        "--admission",
        "--dim",
        str(LISTED.dims),
        "--out",
        str(out),
        "--leg",
        dsc.EVERY_LEG,
        *named,
        corpus=LISTED.name,
    )


def test_a_10m_run_whose_every_leg_passes_exits_0_and_prints_its_admission(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ran, out = _passing_run(monkeypatch, tmp_path)
    # The scan comparison runs at 100m only: a 10m run leaves it out of its verdict.
    assert dsc.main(_admission_argv(out, tmp_path / DRILL_FILE)) == 0
    assert ran == list(dsc.class_legs("10m"))
    printed = capsys.readouterr().out.splitlines()
    assert printed[-2:] == [
        "admit: set capacity_class to 10m through settings.set",
        f"class run 10m: pass; wrote {out}",
    ]
    report = json.loads(out.read_text())
    assert report["verdict"] == "pass" and report["admission"]["admissible"] is True
    # The block extends the summary of the rows every run keeps.
    assert report["admission"]["class_legs_pass"] is True and report["admission"]["not_run"] == []
    assert report["admission"]["restore_drill"] == dsc.drill_block(DRILL)
    assert report["admission"]["authorities"] == {
        "postgres": str(out.with_name(OTHER_FILE)),
        "clickhouse": "this run",
    }


def test_an_admission_run_on_one_authority_or_short_of_the_extra_legs_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ran, out = _passing_run(monkeypatch, tmp_path)
    assert dsc.main(_admission_argv(out, tmp_path / DRILL_FILE, other=False)) == 3
    printed = capsys.readouterr().out.splitlines()
    assert "; memory authorities not proved: postgres; " in printed[-2]
    report = json.loads(out.read_text())
    assert report["admission"]["needs"] == ["postgres"]
    assert report["admission"]["class_legs_pass"] is True
    # Without `--leg all` the extra legs do not run, and their legs read withheld.
    argv = [a for a in _admission_argv(out, tmp_path / DRILL_FILE) if a not in ("--leg", "all")]
    assert dsc.main(argv) == 3
    report = json.loads(out.read_text())
    assert report["admission"]["not_run"] == list(dsc.EXTRA_LEGS)
    assert {leg: report["admission"]["legs"][leg] for leg in dsc.EXTRA_LEGS} == dict.fromkeys(
        dsc.EXTRA_LEGS, "withheld"
    )


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        (
            {"admits": False, "refusal": "random vectors exercise no graph recall or over-fetch"},
            "on a corpus that is no evidence (random vectors exercise no graph recall or "
            "over-fetch)",
        ),
        ({"shape": "small"}, "beside shape small not full"),
        ({"server": {"build": "abc", "version": "1.3.9"}}, f"against build 1.3.9 not {VERSION}"),
        ({"server": {"build": "abc", "version": "1.5.0"}}, f"against build 1.5.0 not {VERSION}"),
        # An admission run of the failover leg alone: the labelled and governance legs
        # never ran on that authority.
        (
            {"admission": _other_admission(class_legs_pass=False)},
            "with legs of the class not run or not passed",
        ),
        (
            {"admission": _other_admission(targets=[{"key": "a", "met": True}, {"key": "b"}])},
            "with 1 of 2 targets not met or not measured",
        ),
        ({"admission": _other_admission(run_verdict="fail")}, "with run verdict fail"),
        # A drill that did not pass, the drill this run read, or one of another build
        # does not time the other deployment's recovery.
        ({"admission": _other_admission(restore_drill=None)}, "with no passed restore drill"),
        (
            {"admission": _other_admission(restore_drill=dsc.drill_block(DRILL))},
            "with the restore drill this run read",
        ),
        (
            {
                "admission": _other_admission(
                    restore_drill=dsc.drill_block(_other_drill(loom_version="1.3.9"))
                )
            },
            f"with a restore drill of build 1.3.9 not {VERSION}",
        ),
        # A run without --admission keeps only the summary of its rows.
        (
            {"admission": {"class_legs_pass": True, "needs": ["clickhouse"]}},
            "with no targets read, with run verdict None, with no passed restore drill",
        ),
        ({"class": "100m"}, "of class 100m not 10m"),
        (
            {"legs": {"failover": {"leg": {**_failover_row("postgres"), "verdict": "fail"}}}},
            "with no passing failover row",
        ),
        # A random-vector run of another build on a small shape: each refusal is named.
        (
            {"admits": False, "shape": "small", "server": {"version": "1.3.9"}},
            f"on a corpus that is no evidence, beside shape small not full, against build "
            f"1.3.9 not {VERSION}",
        ),
    ],
    ids=[
        "no-evidence",
        "other-shape",
        "older-build",
        "newer-build",
        "legs-not-passed",
        "target-not-met",
        "run-failed",
        "no-drill",
        "this-runs-drill",
        "drill-of-another-build",
        "not-an-admission-run",
        "other-class",
        "failed-failover",
        "every-refusal",
    ],
)
def test_an_admission_run_refuses_an_other_authority_report_short_of_what_it_holds_itself_to(
    fields: dict[str, Any],
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _ran, out = _passing_run(monkeypatch, tmp_path)
    other = out.with_name(OTHER_FILE)
    other.write_text(json.dumps(_other_report(**fields)))
    assert dsc.main(_admission_argv(out, tmp_path / DRILL_FILE)) == 3
    # The authority this run lacks, then why the report proved it not, named once.
    refused = f"{other} is a run {reason}"
    printed = capsys.readouterr().out.splitlines()
    assert (
        f"; memory authorities not proved: postgres, {refused}; run verdict: pass; "
        in (printed[-2])
    )
    report = json.loads(out.read_text())
    assert report["admission"]["needs"] == ["postgres", refused]
    assert report["admission"]["authorities"] == {"clickhouse": "this run"}
    assert report["admission"]["admissible"] is False


def test_an_admission_run_whose_rows_pass_and_a_target_is_not_met_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ran, out = _passing_run(monkeypatch, tmp_path)
    monkeypatch.setitem(dsc.SOURCES, "recall_at_10", lambda _report: 0.9)
    assert dsc.main(_admission_argv(out, tmp_path / DRILL_FILE)) == 3
    printed = capsys.readouterr().out.splitlines()
    assert printed[-2].startswith("not admissible: targets not met or not measured: recall_at_10;")
    report = json.loads(out.read_text())
    assert report["verdict"] == "pass" and report["admission"]["admissible"] is False


def test_an_admission_run_that_left_a_setting_moved_prints_no_admit_line_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ran, out = _passing_run(monkeypatch, tmp_path)

    def leaves_it_moved(run: dsc.ClassRun, put: dsc.Put) -> None:
        run.unrestored["vector_cold_read_ms"] = dsc.row("fail", "left at 40, was 25")
        put("row", dsc.row("pass", "measured"))

    monkeypatch.setitem(dsc.RUNNERS, "cold", leaves_it_moved)
    assert dsc.main(_admission_argv(out, tmp_path / DRILL_FILE)) == 3
    printed = capsys.readouterr().out.splitlines()
    assert printed[-2:] == [
        "not admissible: targets not met or not measured: none; legs not passed: none; "
        "memory authorities not proved: none; run verdict: fail; restore drill: passed",
        f"class run 10m: fail; wrote {out}",
    ]
    report = json.loads(out.read_text())
    assert report["admission"]["admissible"] is False
    assert report["admission"]["class_legs_pass"] is False
    assert report["admission"]["unrestored"] == ["vector_cold_read_ms"]


def _refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    drill: Path | None,
) -> str:
    """What an admission run with the drill report `drill` prints as it exits 3 before
    the corpus is staged or any leg runs: a refused drill spends nothing."""
    ran, out = _passing_run(monkeypatch, tmp_path)
    staged: list[object] = []
    monkeypatch.setattr(dsc, "stage_corpus", lambda *a: staged.append(a))
    assert dsc.main(_admission_argv(out, drill)) == 3
    assert ran == [] and staged == [] and not out.exists()
    err = capsys.readouterr().err
    assert err.startswith("admission refused: ")
    return err


def test_an_admission_run_with_no_drill_report_exits_3_before_any_leg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = _refused(monkeypatch, tmp_path, capsys, None)
    assert "needs --drill-report, the report of a passed `loom restore-drill run " in err
    err = _refused(monkeypatch, tmp_path, capsys, tmp_path / "absent.json")
    assert "absent.json: cannot read it" in err


@pytest.mark.parametrize(
    ("report", "reason"),
    [
        ("{}", "not a restore drill report: capacity_class: Field required"),
        (_drill(capacity_class="100m"), "a drill of class 100m, not 10m"),
        (
            _drill(verdict="failed", reasons=["the reconcile exited 1: its report names why"]),
            "the drill failed: the reconcile exited 1: its report names why",
        ),
        # A drill by an older build, or by a newer one, timed another build's restore.
        (
            _drill(loom_version="1.3.9"),
            f"the drill ran build 1.3.9, and the server under test serves {VERSION}",
        ),
        (
            _drill(loom_version="1.5.0"),
            f"the drill ran build 1.5.0, and the server under test serves {VERSION}",
        ),
    ],
    ids=["not-a-report", "other-class", "failed", "older-build", "newer-build"],
)
def test_an_admission_run_without_a_passed_drill_of_its_class_and_build_exits_3_before_any_leg(
    report: str | DrillReport,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    drill = tmp_path / "bad-drill.json"
    drill.write_text(report if isinstance(report, str) else report.model_dump_json())
    assert reason in _refused(monkeypatch, tmp_path, capsys, drill)


def test_a_drill_report_without_admission_refuses_the_setup(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert dsc.main(_argv("--drill-report", str(tmp_path / DRILL_FILE))) == 2
    assert "--drill-report goes with --admission" in capsys.readouterr().err


def test_the_dry_run_reads_an_admission_runs_shape_and_drill_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps(dict.fromkeys(dsl.TOKEN_KEYS, "tok")))
    (tmp_path / DRILL_FILE).write_text(DRILL.model_dump_json())
    dry = ("--dry-run", "--admission", "--dim", str(LISTED.dims), "--tokens", str(tokens))
    dry += ("--corpus-dir", str(tmp_path))
    drill = ("--drill-report", str(tmp_path / DRILL_FILE))
    assert dsc.main(_argv(*dry, *drill, corpus=LISTED.name)) == 0
    out = capsys.readouterr().out
    assert f"restore drill: passed at class 10m by build {VERSION}," in out
    # Neither --leg all nor the other authority's report: ready to run, and named as what
    # keeps it from admitting its class.
    assert "cannot admit: without --leg all, failover, labelled, governance do not run" in out
    assert "cannot admit: no --restart-command and --replicas: the cold leg's rows read " in out
    assert "cannot admit: no --other-authority-report: this run's failover row" in out
    assert dsc.main(_argv(*dry, "--shape", "fifth", corpus=LISTED.name)) == 3
    err = capsys.readouterr().err
    assert "not ready: a class run for admission runs on the reference shape, --shape full" in err
    assert "not ready: a class run for admission needs --drill-report" in err


def test_an_admission_dry_run_names_an_other_authority_report_the_run_would_refuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps(dict.fromkeys(dsl.TOKEN_KEYS, "tok")))
    (tmp_path / DRILL_FILE).write_text(DRILL.model_dump_json())
    other = tmp_path / OTHER_FILE
    dry = ("--dry-run", "--admission", "--dim", str(LISTED.dims), "--tokens", str(tokens))
    dry += ("--corpus-dir", str(tmp_path), "--drill-report", str(tmp_path / DRILL_FILE))
    dry += ("--leg", "graph", "--other-authority-report", str(other))
    other.write_text(json.dumps(_other_report()))
    assert dsc.main(_argv(*dry, corpus=LISTED.name)) == 0
    out = capsys.readouterr().out
    assert f"other authority report: {other} is a run with a passing postgres failover row\n" in out
    assert "cannot admit: --other-authority-report" not in out
    # The build the drill ran is the one the server must serve, so the report's is
    # compared with it.
    other.write_text(json.dumps(_other_report(server={"version": "1.3.9"}, shape="small")))
    assert dsc.main(_argv(*dry, corpus=LISTED.name)) == 0
    refused = f"{other} is a run beside shape small not full, against build 1.3.9 not {VERSION}"
    out = capsys.readouterr().out
    assert f"other authority report: {refused}" in out
    assert f"cannot admit: --other-authority-report {refused}" in out
    # The drill this dry run read counts for this deployment alone.
    same = _other_report(admission=_other_admission(restore_drill=dsc.drill_block(DRILL)))
    other.write_text(json.dumps(same))
    assert dsc.main(_argv(*dry, corpus=LISTED.name)) == 0
    assert (
        f"cannot admit: --other-authority-report {other} is a run with the restore drill this "
        "run read"
    ) in capsys.readouterr().out


def _ready_dry_run(tmp_path: Path) -> tuple[list[str], Path]:
    """The argv of an admission dry run that nothing keeps from admitting its class, and
    the other authority's report it names: every leg, the restart hook, and a report
    proving Postgres beside a shape file of a ClickHouse authority deployment."""
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps(dict.fromkeys(dsl.TOKEN_KEYS, "tok")))
    (tmp_path / DRILL_FILE).write_text(DRILL.model_dump_json())
    shape, plan, other = tmp_path / "shape.json", tmp_path / "plan.json", tmp_path / OTHER_FILE
    shape.write_text(json.dumps(_shape("two_replica")))
    plan.write_text(json.dumps({"rates": {"audit": 4.0, "receipts": 9.0}}))
    other.write_text(json.dumps(_other_report()))
    dry: tuple[str, ...] = ("--dry-run", "--admission", "--dim", str(LISTED.dims))
    dry += ("--tokens", str(tokens), "--corpus-dir", str(tmp_path))
    dry += ("--drill-report", str(tmp_path / DRILL_FILE))
    dry += ("--leg", dsc.EVERY_LEG, "--shape-file", str(shape), "--plan-rates", str(plan))
    dry += ("--restart-command", "restart {replica}", "--replicas", "ch-z1,ch-z2")
    dry += ("--other-authority-report", str(other))
    return _argv(*dry, corpus=LISTED.name), other


def test_an_admission_dry_run_ready_to_admit_prints_no_cannot_admit_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv, _other = _ready_dry_run(tmp_path)
    assert dsc.main(argv) == 0
    assert "cannot admit:" not in capsys.readouterr().out


def test_an_admission_dry_run_names_an_other_authority_report_proving_its_own_authority(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv, other = _ready_dry_run(tmp_path)
    # A report proving the authority the shape file names proves none this run lacks.
    other.write_text(
        json.dumps(_other_report(legs={"failover": {"leg": _failover_row("clickhouse")}}))
    )
    assert dsc.main(argv) == 0
    out = capsys.readouterr().out
    assert (
        f"other authority report: {other} is a run with a passing clickhouse failover row\n" in out
    )
    assert [line for line in out.splitlines() if line.startswith("cannot admit:")] == [
        f"cannot admit: --other-authority-report {other} proves clickhouse, the memory "
        "authority the shape file names"
    ]


def test_a_dry_run_names_an_off_class_leg_and_a_half_given_hook_as_not_ready(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps(dict.fromkeys(dsl.TOKEN_KEYS, "tok")))
    dry = ("--dry-run", "--tokens", str(tokens), "--leg", "graph", "--leg", "ivf-vs-scan")
    assert dsc.main(_argv(*dry)) == 3
    captured = capsys.readouterr()
    assert "class 10m: graph\n" in captured.out
    assert "not ready: not run at class 10m: ivf-vs-scan" in captured.err
    # A restart hook the real run would refuse is not ready either.
    assert dsc.main(_argv("--dry-run", "--tokens", str(tokens), "--replicas", "ch-1")) == 3
    assert "not ready: --restart-command and --replicas go together" in capsys.readouterr().err


# --- the header and the spend cap ---------------------------------------------------------


def test_the_header_records_corpus_width_shape_and_spend() -> None:
    args = argparse.Namespace(capacity_class="10m", shape="fifth", dim=LISTED.dims)
    got = dsc.header(args, LISTED, "", {"build": "abc"})
    assert {k: got[k] for k in ("class", "shape", "corpus", "dims", "rows", "model", "admits")} == {
        "class": "10m",
        "shape": "fifth",
        "corpus": LISTED.name,
        "dims": LISTED.dims,
        "rows": LISTED.rows,
        "model": LISTED.model,
        "admits": True,
    }
    assert got["build"] == "abc" and "spend" in got and "host" in got


def test_the_spend_counts_provider_calls_and_compute() -> None:
    spend = dsc.Spend(100.0, 36.0, started=0.0, query_embedding_usd=2.5, now=1800.0)
    assert spend.record() == {
        "query_embedding_usd": 2.5,
        "compute_usd_est": 18.0,
        "total_usd": 20.5,
        "cap_usd": 100.0,
    }


def test_the_spend_cap_withholds_the_leg_in_progress_and_every_later_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first read is under the cap; the read inside the first leg is over it.
    run = _run(_Ch(usd=[1.0, 50.0]))

    def first(r: dsc.ClassRun, put: dsc.Put) -> None:
        put("documents", dsc.row("pass", "measured"))
        r.charge()
        put("memory", dsc.row("pass", "never measured"))

    monkeypatch.setitem(dsc.RUNNERS, "codes-grid", first)
    verdict = dsc.run_legs(run, ["codes-grid", "thresholds"], admitted=True)
    legs = run.result["legs"]
    assert legs["codes-grid"]["documents"]["verdict"] == "pass"
    assert "memory" not in legs["codes-grid"]
    assert legs["codes-grid"]["leg"] == dsc.row("withheld", dsc.SPEND_CAP)
    assert legs["thresholds"] == {"leg": dsc.row("withheld", dsc.SPEND_CAP)}
    assert verdict == "withheld"
    assert run.result["spend"]["total_usd"] == 50.0


def test_a_leg_stopped_at_the_spend_cap_keeps_the_misses_and_figures_it_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(_Ch(usd=[1.0, 50.0]))
    saved = dsc.row("fail", "a write was lost", misses=["a write was lost"], measured={"s": 3})

    def failover(r: dsc.ClassRun, _put: dsc.Put) -> None:
        # As an extra leg saves its row after every part, then a mix window reaches the cap.
        r.result.setdefault("legs", {}).setdefault("failover", {})["leg"] = saved
        r.charge()

    monkeypatch.setitem(dsc.RUNNERS, "failover", failover)
    assert dsc.run_legs(run, ["failover"], admitted=True) == "withheld"
    assert run.result["legs"]["failover"]["leg"] == {**saved, **dsc.row("withheld", dsc.SPEND_CAP)}


def test_the_per_item_leg_stopped_at_the_spend_cap_keeps_the_row_the_arm_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(_Ch(usd=[1.0, 50.0]))
    miss = "per-item-10 admitted search.query p95 1501 ms > 1500 ms"

    async def signs_in(_run: Any) -> None:
        return None

    async def preflight(r: Any, args: argparse.Namespace) -> None:
        r.held[dpi.NAME] = dpi.Held(64, {}, 0.0)

    async def measure(r: Any, args: argparse.Namespace) -> dict[str, Any]:
        result = r.held[dpi.NAME].result
        result.measured["phases"] = {"per-item-10": {"share": 0.1}}
        result.miss(miss)
        r.charge()  # the next phase's mix window reaches the cap
        pytest.fail("the arm went on past the spend cap")

    monkeypatch.setattr(arms, "people_preflight", signs_in)
    monkeypatch.setattr(dpi, "ARM", arms.Arm(preflight, measure, lambda args: 1.0))
    assert dsc.run_legs(run, [dpi.NAME], admitted=True) == "withheld"
    leg = run.result["legs"][dpi.NAME]["leg"]
    assert (leg["verdict"], leg["reason"]) == ("withheld", dsc.SPEND_CAP)
    assert leg["misses"] == [miss]
    assert leg["measured"] == {"phases": {"per-item-10": {"share": 0.1}}}


def test_a_run_that_does_not_admit_marks_every_row_not_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    monkeypatch.setitem(
        dsc.RUNNERS, "graph", lambda r, put: put("documents", dsc.row("pass", "measured"))
    )
    dsc.run_legs(run, ["graph"], admitted=False)
    assert run.result["legs"]["graph"]["documents"]["reason"] == f"measured; {dsc.NOT_EVIDENCE}"


def test_a_row_that_does_not_count_leaves_the_exit_status_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def backfill(_r: dsc.ClassRun, put: dsc.Put) -> None:
        put("copy", dsc.copy_backfill_row())
        for name in dsc.BACKFILL_ROWS:
            put(name, dsc.row("pass", "measured"))

    monkeypatch.setitem(dsc.RUNNERS, "backfill", backfill)
    run = _run()
    verdict = dsc.run_legs(run, ["backfill"], admitted=True)
    assert run.result["legs"]["backfill"]["copy"]["verdict"] == "withheld"
    assert verdict == "pass"
    assert dsc.exit_status(verdict) == 0

    def short(_r: dsc.ClassRun, put: dsc.Put) -> None:
        put("copy", dsc.copy_backfill_row())
        put("writes", dsc.row("withheld", "short of its rate"))

    monkeypatch.setitem(dsc.RUNNERS, "backfill", short)
    assert dsc.exit_status(dsc.run_legs(_run(), ["backfill"], admitted=True)) == 3


def test_a_run_in_which_no_row_counts_is_withheld() -> None:
    verdict = dsc.run_legs(_run(cls="10m"), ["ivf-vs-scan"], admitted=True)
    assert verdict == "withheld"
    assert dsc.exit_status(verdict) == 3


def test_every_leg_has_a_runner() -> None:
    assert dsc.ALL_LEGS == (*dsc.LEGS, *dsc.EXTRA_LEGS)
    assert tuple(dsc.RUNNERS) == (*dsc.ALL_LEGS, *dsc.ARM_LEGS)
    assert dsc.MIXED <= set(dsc.RUNNERS)


# --- the codes grid -----------------------------------------------------------------------


def _cell(m: float, cpu: float, probes: tuple[float, ...], codec: str = "rabitq") -> dsc.GridCell:
    eff = shortlist_multiplier_at(dsc.TOP_K, m, FLOOR)
    return dsc.GridCell(codec, (m,), eff, dsc.Recall(probes), 10.0, cpu)


GOOD = (1.0,) * 9 + (0.95,)


def test_the_grid_picks_the_cheapest_passing_cell() -> None:
    cells = [_cell(3, 2.0, (0.9,) * 10), _cell(10, 5.0, GOOD), _cell(30, 8.0, GOOD)]
    assert dsc.choose_cell(cells) == cells[1]


def test_a_tie_goes_to_the_smaller_multiplier_then_to_rabitq() -> None:
    cells = [_cell(30, 5.0, GOOD), _cell(10, 5.0, GOOD, "turboquant"), _cell(10, 5.0, GOOD)]
    assert dsc.choose_cell(cells) == cells[2]


def test_one_probe_under_the_floor_fails_the_probe_rule() -> None:
    probes = (1.0,) * 9 + (0.94,)
    recall = dsc.Recall(probes)
    assert round(recall.mean, 3) == 0.994
    assert recall.misses() and "probe rule" in recall.misses()[0]
    assert dsc.choose_cell([_cell(10, 1.0, probes)]) is None


def test_a_class_with_no_passing_cell_plans_its_default_method_exact() -> None:
    out, measured = dsc.grid_outcome("memory", [_cell(10, 1.0, (0.5,) * 10)], "rabitq")
    assert out["verdict"] == "fail"
    assert measured == [dsc.Measured("vector_method_default_memory", "exact", "codes-grid")]


def test_documents_with_no_passing_cell_plan_only_the_graph_fallback_exact() -> None:
    """The documents default is the graph, which stays: what reads a scan is a graph
    fallback or a namespace below the graph's minimum."""
    out, measured = dsc.grid_outcome("documents", [_cell(10, 1.0, (0.5,) * 10)], "rabitq")
    assert out["verdict"] == "fail" and "graph fallbacks and below-minimum" in out["reason"]
    assert measured == [dsc.Measured("vector_graph_fallback", "exact", "codes-grid")]


def test_a_grid_with_no_cell_of_the_live_codec_stores_nothing() -> None:
    with pytest.raises(dsc.NotBuilt, match="no cell of the live codec rabitq"):
        dsc.grid_outcome("memory", [_cell(10, 1.0, GOOD, "turboquant")], "rabitq")


def test_a_passing_grid_stores_the_multiplier_and_reports_the_codec_fixed() -> None:
    out, measured = dsc.grid_outcome("code", [_cell(10, 1.0, GOOD)], "rabitq")
    assert measured == [dsc.Measured("vector_codes_first_multiplier_code", 10, "codes-grid")]
    assert out["codec"].startswith("rabitq (fixed")


def test_a_better_cell_on_another_codec_is_information_only() -> None:
    cells = [_cell(30, 9.0, GOOD), _cell(10, 1.0, GOOD, "turboquant")]
    out, measured = dsc.grid_outcome("tracker", cells, "rabitq")
    assert measured[0].value == 30
    assert out["other_codec"]["codec"] == "turboquant"


def test_multipliers_the_floor_raises_to_one_value_are_one_cell() -> None:
    # A floor of 90 rows raises 3 and 5 to the same 9.05 for ten rows.
    assert dsc.grid_multipliers(90, 10) == {9.05: (3, 5), 10: (10,), 30: (30,), 100: (100,)}
    assert list(dsc.grid_multipliers(10, 10).values()) == [(m,) for m in dsc.GRID_MULTIPLIERS]
    # Twenty rows at 5 already hold the floor: 3 alone is raised.
    assert dsc.grid_multipliers(90, 20) == {4.525: (3,), 5: (5,), 10: (10,), 30: (30,), 100: (100,)}


def test_recall_counts_tied_neighbours() -> None:
    exact = [{"a": 0.1, "b": 0.2, "c": 0.3}]
    # `d` ties `c` at the exact list's farthest distance: it takes the place left.
    assert dsc.recall_of([{"a": 0.1, "b": 0.2, "d": 0.3}], exact).probes == (1.0,)
    assert dsc.recall_of([{"a": 0.1, "x": 0.5}], exact).probes == (1 / 3,)


def test_a_probe_with_no_exact_neighbour_is_no_ground_truth() -> None:
    # Recall of nothing is 1.0, so an empty truth would pass any cell.
    assert dsc.recall_of([{}], [{}]).probes == (1.0,)
    truth = [{"a": 0.1}, {"b": 0.2}]
    assert dsc.ground_truth(truth, "ns") is truth
    with pytest.raises(dsc.Withheld, match="returned no hit for 1 of 2 probes"):
        dsc.ground_truth([{"a": 0.1}, {}], "ns")


def test_an_exact_search_that_returns_nothing_is_withheld(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, lambda _path, _body: httpx.Response(200, json={"results": []}))
    with pytest.raises(dsc.Withheld, match="no hit for 3 of 3 probes"):
        dsc.exact_hits(_run(), "class-documents-3000000", PROBES)


def test_the_grid_reads_the_exact_scan_once_a_class(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _run()
    run.codecs = (("rabitq", "turboquant"), ())
    run._queries = PROBES
    exact: list[str] = []

    sent: list[str] = []

    def ranked_rows(_ch: Any, sql: str, *_a: Any) -> dict[str, float]:
        sent.append(sql)
        if "vector_search_use_quantized_codes = 0" in sql:
            exact.append(sql)
        return {"a": 0.1}

    monkeypatch.setattr(dsc, "codec_of", lambda *_a: "rabitq")
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n: f"class-{cls}-{n}")
    monkeypatch.setattr(dsc, "ranked_rows", ranked_rows)
    monkeypatch.setattr(dsc, "statement_stats", lambda *_a: {})
    out = dsc.grid_class(run, "memory")
    assert out["verdict"] == "pass"
    assert len(exact) == len(PROBES)
    assert all("FROM loom.memory_embeddings" in sql for sql in exact)
    # Every cell's statement reads as the server's scans do, from many threads.
    assert all(f"{dsc.CONCURRENT_STATEMENT} = {CONCURRENT}" in sql for sql in sent)
    # Each asks for the rows memory's fact read asks for: no multiplier is raised there.
    assert all(" LIMIT 60 " in sql for sql in sent)
    assert [c["multipliers"] for c in out["cells"]] == [[m] for m in dsc.GRID_MULTIPLIERS] * 2


def test_a_documents_grid_cell_asks_for_the_rows_a_search_s_scan_asks_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A documents search's copy read asks for its page and spare keys, at the shortlist
    that count sends: each cell does too, and is scored on its first ten rows."""
    run = _run()
    run.codecs = (("rabitq",), ())
    run._queries = PROBES
    cells: list[str] = []

    def ranked_rows(_ch: Any, sql: str, *_a: Any) -> dict[str, float]:
        if "vector_search_use_quantized_codes = 1" in sql:
            cells.append(sql)
        return {"a": 0.1}

    monkeypatch.setattr(dsc, "codec_of", lambda *_a: "rabitq")
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n: f"class-{cls}-{n}")
    monkeypatch.setattr(dsc, "ranked_rows", ranked_rows)
    monkeypatch.setattr(dsc, "statement_stats", lambda *_a: {})
    out = dsc.grid_class(run, "documents")
    count = dsc.scan_count(run, "documents")
    assert count > dsc.TOP_K
    assert [c["effective_multiplier"] for c in out["cells"]] == list(
        dsc.grid_multipliers(FLOOR, count)
    )
    assert cells and all(f" LIMIT {count} SETTINGS " in sql for sql in cells)


# --- the thresholds -----------------------------------------------------------------------


def test_the_threshold_is_the_first_crossing_rounded_down() -> None:
    # CPU reaches 500 ms at 1,249,750 rows; p95 reaches 250 ms at 2,400,000.
    rungs = [dsc.Rung(n, 10 + 0.0001 * n, 0.1 + 0.0004 * n) for n in dsc.LADDER]
    threshold, out = dsc.fit_threshold(rungs, cpu_target_ms=500.0, p95_bar_ms=250.0)
    assert threshold == 1_240_000
    assert out["verdict"] == "pass" and out["reason"] == "1,240,000 rows, bound by cpu"


def test_a_ladder_that_is_not_linear_is_unresolved_and_stores_nothing() -> None:
    rungs = [dsc.Rung(n, 100.0 * (i % 2), 50.0 * (i % 2)) for i, n in enumerate(dsc.LADDER)]
    threshold, out = dsc.fit_threshold(rungs, 500.0, 250.0)
    assert threshold is None
    assert out["verdict"] == "unresolved" and out["reason"].startswith("ladder not linear")


def test_a_ladder_of_two_rungs_fits_no_line() -> None:
    threshold, out = dsc.fit_threshold([dsc.Rung(1, 1, 1), dsc.Rung(2, 2, 2)], 500.0, 250.0)
    assert threshold is None and out["verdict"] == "unresolved"


def test_a_scan_over_target_at_every_rung_fails() -> None:
    rungs = [dsc.Rung(n, 300 + 0.001 * n, 600 + 0.001 * n) for n in dsc.LADDER]
    threshold, out = dsc.fit_threshold(rungs, 500.0, 250.0)
    assert threshold is None and out["verdict"] == "fail"


def test_a_threshold_is_held_to_its_settings_bounds() -> None:
    assert dsc.bounds_of("vector_method_threshold_documents") == (10_000, 50_000_000)
    assert dsc.bounds_of("vector_method_threshold_exact_memory") == (1_000, float("inf"))
    # The exact scan crosses its CPU target at 1,249,750 rows: no upper bound cuts it.
    rungs = [dsc.Rung(n, 10 + 0.0001 * n, 0.1 + 0.0004 * n) for n in dsc.LADDER]
    assert dsc.fit_threshold(rungs, 500.0, 250.0, (1_000, float("inf")))[0] == 1_240_000
    assert dsc.fit_threshold(rungs, 500.0, 250.0, (10_000, 1_000_000))[0] == 1_000_000
    under, out = dsc.fit_threshold(rungs, 0.5, 250.0, (1_000, float("inf")))
    assert under is None and out["reason"] == "the scan misses its cpu target below 10,000 rows"


def _mix_report(
    *, rate: str = "pass", plain: tuple[float, float] = (900.0, 2100.0), verdict: str = "pass"
) -> dict[str, Any]:
    """A load mix's report whose link, facet and live entries were not built, and whose
    plain search answered at the p95 and p99 `plain`, judged `verdict`."""
    left_out = ("links.depth1", "facet.counts", "live.query")
    entries = {
        name: {"name": name, "verdict": "withheld", "reason": "not built", "calls": 0}
        for name in left_out
    }
    p95, p99 = plain
    entries["search.plain"] = {
        "name": "search.plain",
        "verdict": verdict,
        "reason": "ok",
        "calls": 42,
        "ok": 40,
        "p95_ms": p95,
        "p99_ms": p99,
    }
    return {
        "not_built": {name: "not built" for name in left_out},
        "entries": entries,
        "rows": {"rate": dsc.row(rate, "on schedule" if rate == "pass" else "short 9%")},
        "verdict": {"verdict": "withheld", "reasons": ["not built: links.depth1"]},
    }


def _beside_mix(monkeypatch: pytest.MonkeyPatch, report: dict[str, Any]) -> dsc.ClassRun:
    async def run_mix(_load: Any, _plan: Any, _mirrored: Any, extra: Any) -> Any:
        return report, await extra()

    monkeypatch.setattr(dsc.dsl, "run_mix", run_mix)
    run = _run()
    run.load = object()  # type: ignore[assignment]
    return run


def test_entries_the_mix_left_out_withhold_nothing_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _beside_mix(monkeypatch, _mix_report())

    async def stream() -> str:
        return "measured"

    mix, got = dsc.under_mix(run, 1.0, stream)
    assert got == "measured" and dsc.mix_withholds(mix) == ""
    assert mix["verdict"] == "pass"
    assert mix["left_out"] == ["facet.counts", "links.depth1", "live.query"]


def test_a_mix_that_fell_short_of_its_rate_withholds_the_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _beside_mix(monkeypatch, _mix_report(rate="withheld"))

    async def stream() -> None:
        return None

    mix, _ = dsc.under_mix(run, 1.0, stream)
    assert dsc.mix_withholds(mix) == "the load mix was withheld: short 9%"


def test_a_mix_the_spend_cap_stopped_stops_the_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _beside_mix(monkeypatch, _mix_report(rate="withheld"))
    run.ch.usd = [20.0]

    async def stream() -> None:
        return None

    with pytest.raises(dsc.SpendCapReached):
        dsc.under_mix(run, 1.0, stream)


def test_the_report_keeps_each_mix_entrys_worst_latency_over_the_windows_that_measured_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unanswered = _mix_report(plain=(1200.0, 1800.0))
    # An entry with no bar whose every call was refused by a 429: judged, and no latency.
    unanswered["entries"]["catalog"] = {
        "name": "catalog",
        "verdict": "pass",
        "reason": "every bar holds",
        "calls": 3,
        "ok": 0,
        "p95_ms": 0.0,
        "p99_ms": 0.0,
    }
    # Too many errors fail the plain search in the last window, under its bars.
    failed = _mix_report(plain=(800.0, 1500.0), verdict="fail")
    reports = iter(
        [_mix_report(), unanswered, _mix_report(rate="withheld", plain=(9e3, 9e3)), failed]
    )

    async def run_mix(_load: Any, _plan: Any, _mirrored: Any, extra: Any) -> Any:
        return next(reports), await extra()

    monkeypatch.setattr(dsc.dsl, "run_mix", run_mix)
    run = _run()
    run.load = object()  # type: ignore[assignment]

    async def stream() -> None:
        return None

    def targets() -> dict[str, tuple[float | None, bool]]:
        block = dsc.admission({**run.result, "class": "10m", "shape": "s"}, DRILL, "pass", BOTH)
        return {t["key"]: (t["measured"], t["met"]) for t in block["targets"]}

    for _ in range(3):
        dsc.under_mix(run, 1.0, stream)
    # A withheld window and an entry left out count nothing; one that answered no call
    # counts its window, and no latency.
    assert run.result["mix"] == {
        "search.plain": {"p95_ms": 1200.0, "p99_ms": 2100.0, "windows": {"pass": 2}},
        "catalog": {"windows": {"pass": 1}},
    }
    got = targets()
    assert got["knowledge_p95_ms"] == (1200.0, True)
    assert got["knowledge_p99_ms"] == (2100.0, True)
    # The links were not built in any window, and no permissioned search ran.
    for key in ("link_depth1_ms", "link_3hop_ms", "permission_filtered_p95_ms"):
        assert got[key] == (None, False)
    # A window that failed the entry leaves its targets unmeasured, though its latencies
    # are under them.
    dsc.under_mix(run, 1.0, stream)
    assert run.result["mix"]["search.plain"]["windows"] == {"pass": 2, "fail": 1}
    got = targets()
    assert got["knowledge_p95_ms"] == (None, False)
    assert got["knowledge_p99_ms"] == (None, False)


@pytest.mark.parametrize(
    ("windows", "measured"),
    [
        ({"pass": 1}, 900.0),
        # Windows too short to bound the bar, beside one that passed it.
        ({"pass": 1, "unresolved": 3}, 900.0),
        # No window bounded it.
        ({"unresolved": 4}, None),
        ({"pass": 3, "fail": 1}, None),
        # A window that sent it calls and answered none.
        ({"pass": 3, "withheld": 1}, None),
        ({}, None),
    ],
)
def test_a_mix_target_reads_its_entry_once_a_window_passed_it_and_none_failed_it(
    windows: dict[str, int], measured: float | None
) -> None:
    seen = {"search.plain": {"p95_ms": 900.0, "p99_ms": 2000.0, "windows": windows}}
    assert dsc.SOURCES["knowledge_p95_ms"]({"mix": seen}) == measured


def _ladder(
    monkeypatch: pytest.MonkeyPatch, cost: Any, report: dict[str, Any] | None = None
) -> tuple[dsc.ClassRun, list[str]]:
    """A run whose ladder statements cost `cost(rows)` (p95 ms, CPU ms), beside a mix
    whose not-built entries were left out of its schedule."""
    run = _beside_mix(monkeypatch, report or _mix_report())
    sent: list[str] = []
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n: f"class-{cls}-{n}")

    async def stream(_run: Any, sql: str, *_a: Any) -> dict[str, Any]:
        sent.append(sql)
        return {"shortfall": "", "skipped": 0, "failed": 0}

    def stats(_ch: Any, comments: list[str], _since: float) -> dict[str, Any]:
        (comment,) = comments
        p95, cpu = cost(int(comment.rsplit(".", 1)[1]))
        return {comment: {"p95_ms": p95, "cpu_ms_median": cpu}}

    monkeypatch.setattr(dsc, "statement_stream", stream)
    monkeypatch.setattr(dsc, "statement_stats", stats)
    return run, sent


def test_a_threshold_rung_is_measured_beside_a_mix_that_left_entries_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, sent = _ladder(monkeypatch, lambda n: (10 + 0.0001 * n, 0.1 + 0.0004 * n))
    run.chosen["vector_codes_first_multiplier_memory"] = 10.0
    rungs = dsc.ladder_rungs(run, "memory", True)
    assert isinstance(rungs, list)
    assert [r.rows for r in rungs] == dsc.ladder(run.size, "memory")
    assert all("vector_search_use_quantized_codes = 1" in sql for sql in sent)
    assert all(f"{dsc.CONCURRENT_STATEMENT} = {CONCURRENT}" in sql for sql in sent)


def test_the_ladder_ends_at_the_first_rung_past_both_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Past 250 ms and 500 ms of CPU from 500,000 rows on.
    run, sent = _ladder(monkeypatch, lambda n: (n / 1000, n / 500))
    rungs = dsc.ladder_rungs(run, "memory", False)
    assert isinstance(rungs, list)
    assert [r.rows for r in rungs] == [50_000, 200_000, 500_000]
    assert all("vector_search_use_quantized_codes = 0" in sql for sql in sent)


def test_the_thresholds_store_the_codes_first_and_the_exact_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _sent = _ladder(monkeypatch, lambda n: (10 + 0.0001 * n, 0.1 + 0.0004 * n))
    run.chosen["vector_codes_first_multiplier_memory"] = 10.0
    out = dsc.threshold_class(run, "memory")
    assert out["verdict"] == "pass" and set(out) >= {"codes", "exact"}
    assert [(m.name, m.value) for m in run.measured] == [
        ("vector_method_threshold_memory", 1_240_000),
        ("vector_method_threshold_exact_memory", 1_240_000),
    ]


def test_the_ladder_holds_the_rungs_a_line_needs_past_both_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Past both targets from the first rung on: a line still needs three.
    run, _sent = _ladder(monkeypatch, lambda n: (1000.0, 1000.0))
    rungs = dsc.ladder_rungs(run, "memory", False)
    assert isinstance(rungs, list)
    assert [r.rows for r in rungs] == [50_000, 200_000, 500_000]


def test_the_mix_runs_at_the_load_tests_default_rates() -> None:
    args = dsl.parser().parse_args(
        ["--size", "fifth", "--tokens", "t.json", "--spend-cap-usd", "1"]
    )
    plan = dsc.mix_plan(_run(), 60.0)
    assert plan.parts == tuple(dsl.segments(60.0, [], 0.0, args.search_rate, args.burst_rate))
    assert (plan.peak_rate, plan.backfill_docs_per_s * 3600, plan.max_in_flight) == (
        args.peak_rate,
        args.backfill_docs_per_hour,
        args.max_in_flight,
    )


def test_the_ladder_stops_at_the_class_largest_scope() -> None:
    size = dsc.CLASS_SIZES["10m"]
    assert dsc.ladder(size, "documents")[-1] == 2_000_000  # the largest collection is 3M
    assert dsc.ladder(dsc.CLASS_SIZES["100m"], "documents") == list(dsc.LADDER)
    assert dsc.ladder(size, "memory") == [50_000, 200_000, 500_000, 1_000_000, 2_000_000]
    assert dsc.largest_scope(size, "conversations") == 1_000_000


# --- the part budget, filters, the comparison ---------------------------------------------


def test_the_part_budget_is_the_most_parts_within_both_bounds() -> None:
    timings = [
        dsc.PartTiming(500, 500, 5.0, 1.0),
        dsc.PartTiming(1_000, 1_000, 12.0, 3.0),
        dsc.PartTiming(2_500, 2_500, 24.0, 70.0),
        dsc.PartTiming(5_000, 5_000, 40.0, 9.0),
    ]
    assert dsc.choose_part_budget(timings) == 1_000
    assert dsc.choose_part_budget([dsc.PartTiming(500, 500, 30.0, 1.0)]) is None


def test_a_rung_timed_at_another_count_of_parts_sets_no_budget() -> None:
    assert dsc.choose_part_budget([dsc.PartTiming(1_000, 1, 1.0, 1.0)]) is None


def test_an_attached_probe_has_its_merges_stopped_again() -> None:
    run = _run()
    dsc.attach_s(run, "loom_bench.parts_probe")
    assert run.ch.commands == [
        "DETACH TABLE loom_bench.parts_probe",
        "ATTACH TABLE loom_bench.parts_probe",
        "SYSTEM STOP MERGES loom_bench.parts_probe",
    ]


def test_the_part_budget_copies_the_graph_table_holding_the_bench_rows() -> None:
    ch = _Ch()
    held = iter([0, 0, 3])
    ch.query = lambda sql, **kw: _Result([(next(held),)])  # type: ignore[method-assign]
    assert dsc.held_graph_table(_run(ch)) == "loom.chunk_vectors_3"
    with pytest.raises(dsc.NotBuilt, match="run the graph leg"):
        dsc.held_graph_table(_run(_Ch(count=0)))


def test_a_graph_statement_over_the_candidate_ceiling_is_found() -> None:
    """The graph read binds its LIMIT (`vector_index.CANDIDATES`): the query log holds the
    bound value as ClickHouse writes it, or, on a server that keeps the parameter, the
    statement's returned rows say what it asked for at least."""
    from server.knowledge.store.vector_index import CANDIDATES

    bound = CANDIDATES["loom.chunk_vectors"]
    assert bound.endswith("LIMIT {c:UInt32}")

    def logged(n: int) -> str:
        return bound.replace("{c:UInt32}", f"_CAST({n}, 'UInt32')")

    statements = [
        (logged(1000), 1000),
        (logged(4000), 120),
        ("SELECT k FROM (SELECT k FROM t LIMIT 5) ORDER BY d LIMIT 3000", 5),
        (bound, 1000),
        (bound, 2500),
    ]
    assert dsc.limits_over(statements, 1000) == [4000, 3000, 2500]


def _filter_cell(cpu: float, recall: float, p95: float, over: list[int]) -> dict[str, Any]:
    filters = {name: {"recall_mean": recall, "p95_ms": p95} for name in dsc.FILTERS}
    return {"filters": filters, "cpu_ms": cpu, "over_ceiling": over}


def test_the_filter_cell_is_the_cheapest_meeting_recall_and_p95_within_the_ceiling() -> None:
    cells = [
        _filter_cell(1.0, 0.99, 100.0, [4000]),
        _filter_cell(2.0, 0.90, 100.0, []),
        _filter_cell(3.0, 0.99, 2000.0, []),
        _filter_cell(4.0, 0.99, 100.0, []),
    ]
    assert dsc.choose_filter_cell(cells) == cells[3]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_each_source_filter_keeps_its_share_of_a_scope() -> None:
    docs = 2_000
    heads = [round(docs * share) for share in cf.SOURCE_SHARES]
    rows = ds._rows_sql(0, docs, heads[0], 1, narrow=heads[1:])
    prefixes = {k: f["uri_prefix"][0] for k, f in dsc.FILTERS.items() if "uri_prefix" in f}
    counts = ", ".join(f"countIf(startsWith(uri, '{p}')) AS `{k}`" for k, p in prefixes.items())
    (got,) = clickhouse_local.run([], f"SELECT {counts} FROM ({rows}) WHERE c = 0")
    assert {k: int(n) for k, n in got.items()} == {
        f"source {share:g}": round(docs * share) for share in dsc.FILTER_SHARES
    }


def test_the_date_filters_keep_their_share_of_the_dated_span() -> None:
    for share in dsc.FILTER_SHARES:
        since = dsc.FILTERS[f"date {share:g}"]["since"]
        at = calendar.timegm(time.strptime(since, "%Y-%m-%dT%H:%M:%SZ"))
        assert abs((ds.BASE_TS - at) - share * ds.DATED_SPAN_S) <= 1


def test_the_comparison_with_the_scan_runs_at_class_100m_only() -> None:
    assert dsc.class_legs("10m") == tuple(leg for leg in dsc.ALL_LEGS if leg != "ivf-vs-scan")
    assert dsc.class_legs("100m") == dsc.ALL_LEGS


@pytest.mark.parametrize(
    ("got", "verdict", "reason"),
    [
        ({"copy_rows": 5, "misses": []}, "pass", "the vector bytes hold their bars"),
        (
            {"copy_rows": 5, "misses": ["a is over 1", "b is over 2"]},
            "fail",
            "a is over 1; b is over 2",
        ),
    ],
)
def test_the_stored_bytes_row_is_the_documents_legs_judged(
    monkeypatch: pytest.MonkeyPatch, got: dict[str, Any], verdict: Verdict, reason: str
) -> None:
    monkeypatch.setattr(ds, "stored_bytes", lambda _docs, _keep: dict(got))
    run = _run()
    run.load = dsl.LoadRun(object(), {}, [])  # type: ignore[arg-type]
    rows: dict[str, Any] = {}
    dsc.stored_bytes(run, rows.__setitem__)
    assert rows == {"documents": dsc.row(verdict, reason, copy_rows=5)}


def test_a_store_with_no_copy_row_withholds_the_stored_bytes_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ds, "stored_bytes", lambda _docs, _keep: {"not_built": "no copy row"})
    run = _run()
    run.load = dsl.LoadRun(object(), {}, [])  # type: ignore[arg-type]
    with pytest.raises(dsc.NotBuilt, match="not built: no copy row"):
        dsc.stored_bytes(run, lambda _n, _r: pytest.fail("a row was put"))


# --- statements ---------------------------------------------------------------------------


def test_a_vector_statement_orders_by_the_bare_distance_with_the_servers_settings() -> None:
    run = _run()
    run.chosen["vector_codes_first_multiplier_memory"] = 9.05
    sql = dsc.base_sql(run, "memory", codes=True, comment="bench.class.t")
    assert "FROM loom.memory_embeddings" in sql
    assert "ORDER BY distance ASC LIMIT 60" in sql
    assert sql.endswith(
        f"SETTINGS {dsc.CONCURRENT_STATEMENT} = {CONCURRENT}, "
        "vector_search_use_quantized_codes = 1, "
        "vector_search_index_fetch_multiplier = 9.05, log_comment = 'bench.class.t'"
    )
    exact = dsc.base_sql(run, "memory", codes=False, comment="x")
    assert exact.endswith("vector_search_use_quantized_codes = 0, log_comment = 'x'")
    # At 0 a scan sends no threshold, as the server's do.
    unset = dsc.base_sql(run, "memory", codes=False, comment="x", concurrent=0)
    assert dsc.CONCURRENT_STATEMENT not in unset


def test_a_documents_scan_is_the_copy_read_a_search_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The documents scan is the store's own copy read: live and shown rows alone, as
    many as a search asks for, at the shortlist that count sends."""
    from server.knowledge.store import vector_copy

    run = _run()
    run.chosen["vector_codes_first_multiplier_documents"] = 5.0
    sql = dsc.base_sql(run, "documents", codes=True, comment="bench.class.t")
    count = dsc.scan_count(run, "documents")
    eff = shortlist_multiplier_at(count, 5.0, FLOOR)
    settings = (
        f"SETTINGS {dsc.CONCURRENT_STATEMENT} = {CONCURRENT}, "
        f"vector_search_use_quantized_codes = 1, vector_search_index_fetch_multiplier = {eff:g}, "
        "log_comment = 'bench.class.t'"
    )
    assert sql == vector_copy.candidates_sql(dsc.ONE_NAMESPACE, settings)
    # A copy of the copy's rows takes the same statement, pointed at it.
    copied = dsc.copy_read(settings, "loom_bench.t")
    assert copied == sql.replace(f"FROM {vector_copy.COPY_TABLE} ", "FROM loom_bench.t ")
    assert "set_id = 0 AND hidden = 0" in sql and "chunk_supersessions" in sql
    params = dsc.scan_params(run, "documents", "class-documents-50000")(PROBES[0])
    assert params["nss"] == ["class-documents-50000"] and params["c"] == count
    copy_row = ("class-documents-50000", "src00/doc-1", 3, 7, 0.25)
    assert dsc.row_key(copy_row) == "src00/doc-1#3"
    assert dsc.row_key(("src00/doc-1#3", 0.25)) == "src00/doc-1#3"


def test_each_class_s_scan_asks_for_the_rows_its_search_asks_for() -> None:
    """The LIMIT each class's scan sends, which sizes its codes-first shortlist, is the
    one its search sends at a page of ten: no class reads a shortlist of the page alone
    where its search reads more."""
    from server.code.app.search.state import _POOL
    from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
    from server.memory.app.retrieval.fact_sql import fact_limit

    run = _run()
    run.settings[dsc.ENTITY_EDGES] = {"name": dsc.ENTITY_EDGES, "value": 400}
    assert {cls: dsc.scan_count(run, cls) for cls in VECTOR_CLASSES} == {
        "documents": dsc.TOP_K + CANDIDATE_SPARE_KEYS,
        "memory": fact_limit(dsc.TOP_K),
        "code": _POOL,
        "conversations": dsc.TOP_K,
        "entities": 400,
        "tracker": dsc.TRACKER_ROWS,
        "other": dsc.TOP_K,
    }
    for cls in ("code", "entities", "tracker"):
        assert f" LIMIT {dsc.scan_count(run, cls)} " in dsc.base_sql(
            run, cls, codes=False, comment="x"
        )


def test_each_class_s_graph_read_asks_for_the_candidates_its_search_asks_for() -> None:
    """Memory's fact read asks for twice its candidates a row, as half may be key rows;
    the entity boost for its entities; documents for the page; the others for the rows
    their scan asks for; each at most the ceiling, which can leave memory's graph no
    read."""
    from server.core.vectors.index.domain import candidate_count
    from server.memory.app.retrieval.fact_sql import fact_limit
    from server.memory.domain.vector_index import fact_candidates

    run = _run()
    for name, value in ((dsc.CANDIDATE_CEILING, 1_000), (dsc.ENTITY_HEADS, 20)):
        run.settings[name] = {"name": name, "value": value}
    rows = fact_limit(dsc.TOP_K)
    assert dsc.graph_count(run, "memory", 4) == fact_candidates(rows, 4, 1_000) == 2 * 4 * rows
    assert dsc.graph_count(run, "memory", 16) == 1_000
    assert dsc.graph_count(run, "documents", 8) == candidate_count(dsc.TOP_K, 8)
    assert dsc.graph_count(run, "entities", 8) == candidate_count(20, 8)
    assert dsc.graph_count(run, "conversations", 8) == candidate_count(dsc.TOP_K, 8)
    assert dsc.graph_count(run, "code", 8) == 1_000
    run.settings[dsc.CANDIDATE_CEILING]["value"] = 100
    with pytest.raises(dsc.Withheld, match="leaves memory's graph no read"):
        dsc.graph_count(run, "memory", 4)


def test_threaded_statements_are_not_held_to_the_default_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More statements than the loop's default executor has threads are in flight at
    once: each waits until all of them are."""
    import threading

    at_once = 40  # above the default executor's 32 threads at most
    met = threading.Barrier(at_once, timeout=10)

    class Pool:
        def query(self, sql: str, **_kw: Any) -> str:
            met.wait()
            return sql

    monkeypatch.setattr(dsc.ClassRun, "pool", lambda self: Pool())

    async def sends() -> list[Any]:
        with dsc.query_callers(_run()) as query:
            return await asyncio.gather(*(query(f"q{i}") for i in range(at_once)))

    assert asyncio.run(sends()) == [f"q{i}" for i in range(at_once)]


# --- the settings plan --------------------------------------------------------------------


def test_the_plan_refuses_a_name_that_is_no_setting() -> None:
    with pytest.raises(dsc.PlanRefused, match="no setting"):
        dsc.plan([dsc.Measured("vector_no_such_setting", 1, "graph")])


def test_the_plan_refuses_a_field_that_is_not_live() -> None:
    restart = next(
        n for n, f in Settings.model_fields.items() if n.startswith("vector_") and not is_live(f)
    )
    with pytest.raises(dsc.PlanRefused, match="not LIVE"):
        dsc.plan([dsc.Measured(restart, 1, "graph")])


def test_the_plan_refuses_a_restart_value_of_a_live_field() -> None:
    with pytest.raises(dsc.PlanRefused, match="the setting is LIVE"):
        dsc.plan([dsc.Measured("vector_hnsw_ef_search", 64, "graph", kind="restart")])


def test_every_setting_the_run_writes_is_live() -> None:
    names = [
        *(f"vector_codes_first_multiplier_{c}" for c in VECTOR_CLASSES),
        *(f"vector_method_default_{c}" for c in VECTOR_CLASSES),
        *(
            dsc.THRESHOLD_SETTINGS[scan].format(c)
            for scan in ("codes", "exact")
            for c in VECTOR_CLASSES
        ),
        "vector_graph_fallback",
        "vector_hnsw_ef_search",
        "vector_hnsw_rescore_multiplier",
        *dsc.IVF_SETTINGS,
        dsc.CLUSTER_ROWS,
        "vector_index_part_budget",
        "knowledge_vector_index_min_chunks",
        "vector_filter_postfilter_min_share",
        "vector_filter_fetch_multiplier",
        dsc.CONCURRENT_SETTING,
    ]
    planned = dsc.plan([dsc.Measured(n, 1, "leg") for n in names])
    assert [m.name for m in planned] == names


def test_each_class_quantization_is_a_restart_setting_of_the_values_the_run_stores() -> None:
    from typing import get_args

    names = [f"vector_hnsw_quantization_{c}" for c in VECTOR_CLASSES]
    planned = dsc.plan([dsc.Measured(n, "i8", "graph", kind="restart") for n in names])
    assert [m.name for m in planned] == names
    for n in names:
        served = get_args(Settings.model_fields[n].annotation)
        assert tuple(q for q in served if q) == dsc.STORED_QUANTIZATIONS
    assert set(dsc.STORED_QUANTIZATIONS) < set(dsc.QUANTIZATIONS)


def test_restart_rows_go_to_a_settings_file_of_the_runs_own(tmp_path: Path) -> None:
    import yaml

    path = tmp_path / "settings.yaml"
    planned = [
        dsc.Measured("vector_hnsw_quantization_documents", "i8", "graph", "", "restart"),
        dsc.Measured("vector_hnsw_quantization_memory", "b1", "graph", None, "restart"),
        dsc.Measured("vector_hnsw_ef_search", 64, "graph", 256),
    ]
    for _ in range(2):  # a later run replaces the file the run wrote
        rows = dsc.write_settings_file(planned, path)
        assert path.read_text().startswith(dsc.SETTINGS_FILE_HEAD)
        assert yaml.safe_load(path.read_text()) == {
            "version": 1,
            "settings": {"vector_hnsw_quantization_documents": "i8"},
        }
        assert [(r["verdict"], r["name"]) for r in rows] == [
            ("withheld", "vector_hnsw_quantization_memory"),
            ("pass", "vector_hnsw_quantization_documents"),
        ]


def test_a_settings_file_the_run_did_not_write_is_left_as_it_is(tmp_path: Path) -> None:
    """A rewrite would lose an operator's comments and order: the restart rows are
    withheld and the file is not touched."""
    path = tmp_path / "settings.yaml"
    held = "# kept by hand\nversion: 1\nsettings:\n  log_level: info\n"
    path.write_text(held)
    planned = [dsc.Measured("vector_hnsw_quantization_code", "i8", "graph", "", "restart")]
    (out,) = dsc.write_settings_file(planned, path)
    assert out["verdict"] == "withheld" and "is not a file this run wrote" in out["reason"]
    assert path.read_text() == held


def test_apply_sends_no_restart_row_to_the_settings_op() -> None:
    http, sent = _settings_server({})
    planned = [dsc.Measured("vector_hnsw_quantization_code", "i8", "graph", "", "restart")]
    assert dsc.apply(planned, http) == [] and sent == []


def test_the_plan_keeps_one_value_per_setting_with_its_current_value() -> None:
    planned = dsc.plan(
        [
            dsc.Measured("vector_hnsw_ef_search", 64, "graph"),
            dsc.Measured("vector_hnsw_ef_search", 128, "graph"),
        ],
        {"vector_hnsw_ef_search": 256},
    )
    assert planned == [dsc.Measured("vector_hnsw_ef_search", 128, "graph", 256)]
    assert "vector_hnsw_ef_search | 256 | 128 | live | graph" in dsc.plan_table(planned)


def _settings_server(status: dict[str, int]) -> tuple[httpx.Client, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/v1/admin/settings.history":
            return httpx.Response(200, json={"changes": [{"name": body["name"], "actor": "a"}]})
        sent.append(body)
        code = status.get(body["name"], 200)
        return httpx.Response(code, json={"detail": f"refused {body['name']}"})

    return httpx.Client(base_url="http://bench", transport=httpx.MockTransport(handle)), sent


def test_apply_sets_each_value_with_the_value_in_force_as_expected() -> None:
    http, sent = _settings_server({})
    planned = [dsc.Measured("vector_hnsw_ef_search", 128, "graph", 256)]
    applied = dsc.apply(planned, http)
    assert sent == [{"name": "vector_hnsw_ef_search", "value": 128, "expected": 256}]
    assert applied[0]["verdict"] == "pass"
    assert applied[0]["history"] == [{"name": "vector_hnsw_ef_search", "actor": "a"}]


def test_a_value_changed_during_the_run_is_withheld_and_the_apply_goes_on() -> None:
    http, sent = _settings_server({"vector_hnsw_ef_search": 409})
    planned = [
        dsc.Measured("vector_hnsw_ef_search", 128, "graph", 256),
        dsc.Measured("vector_index_part_budget", 1000, "part-budget", 2500),
    ]
    applied = dsc.apply(planned, http)
    assert [a["verdict"] for a in applied] == ["withheld", "pass"]
    assert applied[0]["reason"] == "changed during the run"
    assert len(sent) == 2


def test_a_refused_value_fails_and_stops_the_apply() -> None:
    http, sent = _settings_server({"vector_hnsw_ef_search": 422})
    planned = [
        dsc.Measured("vector_hnsw_ef_search", 128, "graph", 256),
        dsc.Measured("vector_index_part_budget", 1000, "part-budget", 2500),
    ]
    applied = dsc.apply(planned, http)
    assert (
        applied[0]["verdict"] == "fail" and "refused vector_hnsw_ef_search" in applied[0]["reason"]
    )
    assert applied[1]["verdict"] == "withheld" and "stopped at" in applied[1]["reason"]
    assert len(sent) == 1


def test_a_setting_the_server_does_not_list_is_withheld_unsent() -> None:
    http, sent = _settings_server({})
    planned = dsc.plan(
        [dsc.Measured("vector_method_threshold_exact_code", 90_000, "thresholds")], {}
    )
    applied = dsc.apply(planned, http)
    assert sent == []
    assert applied[0]["verdict"] == "withheld"
    assert applied[0]["reason"] == "the server has no setting vector_method_threshold_exact_code"


# --- shared state -------------------------------------------------------------------------


def test_the_cleanup_drops_only_the_tables_the_run_created() -> None:
    ch = _Ch(count=0)
    scratch = dsc.Scratch(ch)
    scratch.create("codes_rabitq_memory", "CREATE TABLE loom_bench.codes_rabitq_memory (x UInt8)")
    scratch.create("parts_probe", "CREATE TABLE loom_bench.parts_probe (x UInt8)")
    scratch.create("hnsw_i8", "CREATE TABLE loom_bench.hnsw_i8 (x UInt8)")
    scratch.drop("loom_bench.hnsw_i8")
    ch.commands.clear()
    scratch.drop_all()
    # The database stays: a table another run creates in it is never dropped with it.
    assert ch.commands == [
        "DROP TABLE IF EXISTS loom_bench.parts_probe SYNC",
        "DROP TABLE IF EXISTS loom_bench.codes_rabitq_memory SYNC",
    ]


def test_a_scratch_table_another_run_holds_is_never_taken_over() -> None:
    ch = _Ch(count=1, tables={"parts_probe"})
    scratch = dsc.Scratch(ch)
    with pytest.raises(dsc.Withheld, match="loom_bench.parts_probe exists"):
        scratch.create("parts_probe", "CREATE TABLE loom_bench.parts_probe (x UInt8)")
    scratch.drop_all()
    assert ch.commands == ["CREATE DATABASE IF NOT EXISTS loom_bench"]


def test_a_held_scratch_table_withholds_one_class_of_the_grid() -> None:
    # The memory copy's name is held; the code class goes on.
    ch = _Ch(tables={"codes_rabitq_memory"})
    run = _run(ch)

    def measure(r: dsc.ClassRun, cls: Any) -> dsc.Row:
        r.scratch.create(
            f"codes_rabitq_{cls}", f"CREATE TABLE loom_bench.codes_rabitq_{cls} (x UInt8)"
        )
        return dsc.row("pass", "measured")

    rows: dict[str, Any] = {}
    dsc.each_class(run, rows.__setitem__, ("memory", "code"), measure)
    assert rows["memory"]["verdict"] == "withheld" and "exists" in rows["memory"]["reason"]
    assert rows["code"] == dsc.row("pass", "measured")


def _sweep_run(names: tuple[str, ...]) -> dsc.ClassRun:
    run = _run()
    run.settings |= {n: {"name": n, "value": 8, "source": "override"} for n in names}
    return run


def test_a_sweep_value_changed_during_the_run_withholds_the_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, lambda _p, _b: httpx.Response(409, json={"detail": "expected 8, is 9"}))
    run = _sweep_run(("vector_hnsw_ef_search",))
    with pytest.raises(dsc.Withheld, match="vector_hnsw_ef_search changed during the run"):
        dsc.Sweep(run, ["vector_hnsw_ef_search"]).set("vector_hnsw_ef_search", 64)


def test_a_setting_a_sweep_cannot_set_back_fails_the_run_and_names_the_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "vector_hnsw_ef_search"
    sent = _serve(
        monkeypatch,
        lambda _p, body: httpx.Response(
            200 if body["value"] == 64 else 503, json={"detail": "busy"}
        ),
    )
    run = _sweep_run((name,))
    with dsc.Sweep(run, [name]) as sweep:
        sweep.set(name, 64)
    assert sent[-1] == ("/v1/admin/settings.set", {"name": name, "expected": 64, "value": 8})
    left = run.unrestored[name]
    assert left["verdict"] == "fail" and left["value"] == 64 and left["start"] == 8
    assert run.result["restore_failed"][name] == left
    http, _sent = _settings_server({name: 409})
    applied = dsc.apply([dsc.Measured(name, 128, "graph", 8)], http, run.unrestored)
    assert applied[0]["verdict"] == "withheld"
    assert applied[0]["reason"].startswith("a sweep left it moved: left at 64")
    # A run whose other legs were withheld still fails.
    assert dsc.run_verdict(run, ["withheld", "pass"]) == "fail"
    assert dsc.run_verdict(_run(), ["withheld", "pass"]) == "withheld"


@pytest.mark.parametrize("landed", [True, False])
def test_a_sweep_set_with_no_answer_is_put_back_whether_or_not_it_landed(
    monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    # The server stores 128 and the answer is lost, or the request never reaches it:
    # either way the sweep ends with the start value in force.
    name = "vector_hnsw_ef_search"
    held = {"value": 8}

    def handle(_p: str, body: dict[str, Any]) -> httpx.Response:
        if body["expected"] != held["value"]:
            return httpx.Response(409, json={"detail": f"is {held['value']}"})
        if body.get("value") == 128:
            if landed:
                held["value"] = 128
            raise httpx.ReadTimeout("no answer")
        held["value"] = body["value"]
        return httpx.Response(200, json={})

    sent = _serve(monkeypatch, handle)
    run = _sweep_run((name,))
    with pytest.raises(httpx.ReadTimeout), dsc.Sweep(run, [name]) as sweep:
        sweep.set(name, 64)
        sweep.set(name, 128)
    assert held["value"] == 8 and run.unrestored == {}
    # A 409 from 128 says the set did not land: 64, the last value set, is in force.
    assert [body["expected"] for _p, body in sent[2:]] == ([128] if landed else [128, 64])


def test_a_scratch_table_name_is_checked() -> None:
    with pytest.raises(ValueError, match="no scratch table name"):
        dsc.Scratch(_Ch()).create("x; DROP TABLE loom.chunks", "")


# --- the scope loaders --------------------------------------------------------------------


def _columns(table: str) -> set[str]:
    schema = (ROOT / "schemas" / "schema.sql").read_text()
    found = re.search(rf"CREATE TABLE IF NOT EXISTS loom\.{table}\n\((.*?)\n\)", schema, re.S)
    assert found, table
    return set(re.findall(r"^\s+`(\w+)`", found.group(1), re.M))


def test_the_scope_loaders_cover_every_vector_class_by_the_column_its_scan_reads() -> None:
    classes = {c for c in VECTOR_COLUMNS.values() if not isinstance(c, Excluded)}
    assert classes == set(cf.SCOPE_LOADERS) == set(VECTOR_CLASSES)
    for cls, loader in cf.SCOPE_LOADERS.items():
        assert (loader.table, loader.column) == scanned_columns(cls)[0]  # type: ignore[arg-type]


# Documents go in through the documents harness's loader, which writes each chunk's copy row.
@pytest.mark.parametrize("cls", sorted(set(cf.SCOPE_LOADERS) - {"documents"}))
def test_each_loader_writes_columns_its_table_has(cls: str) -> None:
    loader = cf.SCOPE_LOADERS[cls]
    held = _columns(loader.table)
    wanted = {"org", "namespace", "embedding_model", "embedding_dim", loader.column}
    assert wanted | set(loader.columns) <= held


def test_a_scope_of_other_classes_is_written_from_the_numbered_corpus() -> None:
    ch = _Ch(count=0)
    with pytest.raises(cf.ScopeRefused, match="holds 0 rows outside the hold-out"):
        cf.load_scope(ch, LISTED, "tracker", ds.ORG, "class-tracker-50000", 50_000, agent="a")
    ch = _Ch()
    counts = iter([0, 60_000, 50_000])
    ch.query = lambda sql, **kw: _Result([(next(counts),)])  # type: ignore[method-assign]
    assert cf.load_scope(ch, LISTED, "tracker", ds.ORG, "ns", 50_000, agent="a") == 50_000
    (insert,) = ch.commands
    assert insert.startswith("INSERT INTO loom.qa_item_embeddings (org, namespace, ")
    assert f"FROM {LISTED.numbered} WHERE r < {{rows:UInt64}}" in insert


def test_a_scope_holding_another_count_is_refused() -> None:
    with pytest.raises(cf.ScopeRefused, match="holds 7 rows"):
        cf.load_scope(_Ch(count=7), LISTED, "memory", ds.ORG, "ns", 50_000, agent="a")


def test_a_memory_scope_with_written_probes_still_counts_as_loaded() -> None:
    # The scope holds the loader's rows and the scoped leg's conflict writes.
    loaded, written = 2_500_000, 120
    ch = _Ch()
    own = cf.SCOPE_LOADERS["memory"].own

    def count(sql: str, **_kw: Any) -> _Result:
        ch.queries.append(sql)
        return _Result([(loaded if own in sql else loaded + written,)])

    ch.query = count  # type: ignore[method-assign]
    assert cf.load_scope(ch, LISTED, "memory", ds.ORG, "ns", loaded, agent="a") == loaded
    assert ch.commands == []
    assert not dsc.CONFLICT_KEY.startswith("scope-")


def test_a_refused_scope_withholds_its_class_and_the_run_goes_on() -> None:
    def measure(_run: dsc.ClassRun, cls: Any) -> dsc.Row:
        if cls == "memory":
            raise cf.ScopeRefused("the memory scope holds 7 rows")
        return dsc.row("pass", "measured")

    rows: dict[str, Any] = {}
    dsc.each_class(_run(), rows.__setitem__, ("memory", "code"), measure)
    assert rows == {
        "memory": dsc.row("withheld", "the memory scope holds 7 rows"),
        "code": dsc.row("pass", "measured"),
    }


def test_a_refused_scope_withholds_a_leg_of_no_class(monkeypatch: pytest.MonkeyPatch) -> None:
    def leg(_run: dsc.ClassRun, _put: dsc.Put) -> None:
        raise cf.ScopeRefused("the documents scope holds 7 rows")

    monkeypatch.setitem(dsc.RUNNERS, "min-chunks", leg)
    run = _run()
    assert dsc.run_legs(run, ["min-chunks"], admitted=True) == "withheld"
    assert run.result["legs"]["min-chunks"]["leg"]["reason"] == "the documents scope holds 7 rows"


# --- codecs and workers -------------------------------------------------------------------


class _Refusing(_Ch):
    """A ClickHouse whose create of a codec probe raises `errors[codec]`."""

    def __init__(self, errors: dict[str, Exception]) -> None:
        super().__init__()
        self.errors = errors

    def command(self, sql: str, **kw: Any) -> None:
        for codec, error in self.errors.items():
            if f"Quantized('{codec}'" in sql:
                raise error
        super().command(sql, **kw)


def test_a_codec_clickhouse_refuses_is_reported_not_served_once_a_run() -> None:
    unknown = Exception("Code: 117. DB::Exception: Unknown quantization method 'turboquant'.")
    ch = _Refusing({"turboquant": unknown})
    run = _run(ch)
    assert dsc.served_codecs(run) == (("rabitq",), ("turboquant",))
    probes = len(ch.commands)
    assert dsc.served_codecs(run) == (("rabitq",), ("turboquant",))
    assert len(ch.commands) == probes  # probed once a run


def test_an_error_that_is_no_codec_refusal_is_no_answer() -> None:
    denied = Exception("Code: 497. DB::Exception: Not enough privileges. (ACCESS_DENIED)")
    with pytest.raises(Exception, match="ACCESS_DENIED"):
        dsc.served_codecs(_run(_Refusing({"rabitq": denied})))


def _workers(state: str | None) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/admin/workers.status"
        workers = {} if state is None else {dsc.GRAPH_BUILDER: {"state": state}}
        return httpx.Response(200, json={"workers": workers})

    return httpx.MockTransport(handle)


@pytest.mark.parametrize(
    ("state", "grace_s", "idle"),
    [
        ("healthy", 0.0, False),
        ("degraded", 0.0, False),
        ("waiting", 60.0, False),
        ("waiting", 0.0, True),
        ("stalled", 600.0, True),
        ("disabled", 600.0, True),
        (None, 600.0, True),
    ],
)
def test_a_worker_that_makes_no_progress_is_named(
    monkeypatch: pytest.MonkeyPatch, state: str | None, grace_s: float, idle: bool
) -> None:
    run = _run()
    transport = _workers(state)
    monkeypatch.setattr(
        dsc.ClassRun,
        "http",
        lambda self: httpx.Client(base_url="http://bench", transport=transport),
    )
    why = dsc.worker_idle(run, dsc.GRAPH_BUILDER, grace_s=grace_s)
    assert bool(why) == idle
    if idle:
        assert "LOOM_BACKGROUND_WORKERS=on" in why


def test_a_worker_status_that_cannot_be_read_names_no_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(503, json={"detail": "busy"}))
    monkeypatch.setattr(
        dsc.ClassRun,
        "http",
        lambda self: httpx.Client(base_url="http://bench", transport=transport),
    )
    assert dsc.worker_idle(_run(), dsc.GRAPH_BUILDER) == ""


def _status(serving: str, phase: str, **scope: Any) -> dict[str, Any]:
    """A vector search status answer whose documents scope serves `serving` in `phase`."""
    listed = {"scope": "", "configured": "hnsw", "serving": serving, "phase": phase, **scope}
    other = {"vector_class": "memory", "scopes": [{"scope": "", "phase": "ready"}]}
    return {"classes": [other, {"vector_class": "documents", "scopes": [listed]}]}


def test_a_graph_no_worker_builds_is_withheld_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {dsc.GRAPH_BUILDER: {"state": "stalled"}}})
        return httpx.Response(200, json=_status("codes_first", "building"))

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        dsc.ClassRun,
        "http",
        lambda self: httpx.Client(base_url="http://bench", transport=transport),
    )
    monkeypatch.setattr(time, "sleep", lambda _s: pytest.fail("waited for no worker"))
    with pytest.raises(dsc.NotBuilt, match=f"the {dsc.GRAPH_BUILDER} worker is stalled"):
        dsc.set_method(_run(), "class-documents-3000000", "hnsw")


def test_a_graph_is_waited_for_until_its_scope_serves_it_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statuses = iter(
        [_status("codes_first", "building"), _status("hnsw", "warming"), _status("hnsw", "ready")]
    )

    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_status":
            assert body["vector_class"] == "documents"
            return httpx.Response(200, json=next(statuses, None) or pytest.fail("polled on"))
        if path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {dsc.GRAPH_BUILDER: {"state": "healthy"}}})
        return httpx.Response(200, json=_status("codes_first", "queued"))

    _serve(monkeypatch, handle)
    got = dsc.set_method(_run(), "class-documents-3000000", "hnsw")
    assert (got["serving"], got["phase"]) == ("hnsw", "ready")


def test_every_scope_is_set_before_the_first_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    statuses = {
        "ns-a": iter([_status("codes_first", "building"), _status("hnsw", "ready")]),
        "ns-b": iter([_status("hnsw", "ready")]),
    }

    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_status":
            answer = next(statuses[body["namespace"]], None) or pytest.fail("polled on")
            return httpx.Response(200, json=answer)
        if path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {dsc.GRAPH_BUILDER: {"state": "healthy"}}})
        return httpx.Response(200, json=_status("codes_first", "queued"))

    sent = _serve(monkeypatch, handle)
    got = dsc.set_methods(_run(), ["ns-a", "ns-b"], "hnsw")
    assert {ns: s["phase"] for ns, s in got.items()} == {"ns-a": "ready", "ns-b": "ready"}
    paths = [path.rsplit("/", 1)[-1] for path, _body in sent]
    # A dry run and a set of each scope, then the waits.
    assert paths[:4] == ["knowledge.vector_search_set"] * 4
    assert paths.count("knowledge.vector_search_status") == 3


def test_a_scope_turned_ready_in_a_poll_resets_the_stall_of_one_polled_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    building = _status("codes_first", "building")
    statuses = {
        "ns-a": iter([building, building, _status("hnsw", "ready")]),
        "ns-b": iter([building, _status("hnsw", "ready")]),
    }

    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_status":
            answer = next(statuses[body["namespace"]], None) or pytest.fail("polled on")
            return httpx.Response(200, json=answer)
        if path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {dsc.GRAPH_BUILDER: {"state": "healthy"}}})
        return httpx.Response(200, json=_status("codes_first", "queued"))

    _serve(monkeypatch, handle)
    run = _run()
    run.index_wait_s = dsc.POLL_S  # the second poll is at the stall bound
    got = dsc.set_methods(run, ["ns-a", "ns-b"], "hnsw")
    assert {ns: s["phase"] for ns, s in got.items()} == {"ns-a": "ready", "ns-b": "ready"}


def test_a_failed_graph_build_is_withheld_naming_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = _status("codes_first", "failed", reason="recall_check_failed")
    _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json=failed))
    with pytest.raises(dsc.NotBuilt, match="phase failed, reason recall_check_failed"):
        dsc.set_method(_run(), "class-documents-3000000", "hnsw")


def test_a_documents_scope_goes_in_through_the_documents_loader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ds, "load_documents", lambda ch, ns, docs, **kw: loaded.append((ns, docs, kw))
    )
    counts = iter([0, 2_000_000, 50_000])
    ch = _Ch()
    ch.query = lambda sql, **kw: _Result([(next(counts),)])  # type: ignore[method-assign]
    cf.load_scope(ch, LISTED, "documents", ds.ORG, "ns", 50_000, agent="a")
    # A tenth, a hundredth and a thousandth of the documents each under a source.
    assert loaded == [("ns", 10_000, {"largest": 1_000, "narrow": [100, 10], "corpus": LISTED})]


# --- searches through the server ----------------------------------------------------------


def _answer(methods: list[str], skipped: list[str] | None = None) -> dict[str, Any]:
    skips = [{"namespace": "ns", "reason": r} for r in skipped or []]
    return {"results": HITS, "vector_methods": methods, "vector_index_skipped": skips}


def _answered(
    ranked: list[dsc.Ranked | None],
    failed: dict[str, int] | None = None,
    reads: dict[str, Any] | None = None,
) -> dsc.Searched:
    """Searches that answered no hit in 10 ms, each ranked as `ranked` says (None: it
    failed)."""
    calls: dsc.Sent[Any] = dsc.Sent.unsent(len(ranked), "t")
    calls.kept = [None if r is None else ({}, r) for r in ranked]
    calls.latency_ms = [None if r is None else 10.0 for r in ranked]
    calls.failed = failed or {}
    return dsc.Searched(calls, reads or {})


def test_a_search_the_graph_did_not_rank_is_counted_by_why() -> None:
    got = _answered(
        [
            dsc.Ranked.of(_answer(["hnsw"])),
            dsc.Ranked.of(_answer(["brute_force"])),
            dsc.Ranked.of(_answer(["brute_force"], ["unverified"])),
            dsc.Ranked.of(_answer(["brute_force"], ["filtered"])),
            None,  # failed: counted in `failed`
        ],
        {"503": 1},
    )
    assert got.off_method() == {"ranked by brute_force": 1, "unverified": 1, "filtered": 1}
    # A filter that keeps too few of the graph's rows reads the scan, as asked.
    assert got.off_method(allowed=(dsc.FILTERED,)) == {"ranked by brute_force": 1, "unverified": 1}
    assert dsc.off_method_says({}) == ""
    assert dsc.off_method_says({"cold": 2, "merging": 1}) == (
        "the graph did not rank 3 searches (cold 2, merging 1)"
    )
    # A search of a clustered scope the graph ranked did not measure the clusters.
    assert got.off_method(dsc.IVF)["ranked by hnsw"] == 1
    assert dsc.off_method_says({"ranked by hnsw": 1}, dsc.IVF) == (
        "the clusters did not rank 1 searches (ranked by hnsw 1)"
    )


def test_a_part_of_a_stream_of_searches_is_its_bodies_calls_with_the_streams_failures() -> None:
    got = _answered(
        [dsc.Ranked.of(_answer([m])) for m in (dsc.HNSW,) * 2 + (dsc.IVF,) * 2], {"503": 1}
    )
    got.calls.latency_ms = [10.0, 20.0, 30.0, 40.0]
    got.calls.request_ids = ["t-0", "t-1", "t-2", "t-3"]
    part = got.part(2, 4)
    assert (part.ranked_by(dsc.IVF), part.ranked_by(dsc.HNSW)) == (2, 0)
    assert part.hits == [{}, {}] and part.p95_ms == 40.0
    # The request ids name the part's own statements (`call_cpu_p95`).
    assert part.calls.request_ids == ["t-2", "t-3"]
    assert part.failed == {"503": 1} and part.calls.started == got.calls.started
    assert got.p95_ms == 40.0 and len(got.hits) == 4


def _graph_server(
    monkeypatch: pytest.MonkeyPatch, graph: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    """A server whose exact searches answer `HITS` and whose other searches answer
    `graph`; every settings write is taken."""

    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == f"/v1/{ds.SEARCH}":
            return httpx.Response(
                200, json=_answer(["brute_force"]) if body.get("brute_force") else graph
            )
        return httpx.Response(200, json={})

    monkeypatch.setattr(dsc, "set_method", lambda *_a: {"parts": 1, "table": "loom.chunk_vectors"})
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")
    return _serve(monkeypatch, handle)


def test_a_graph_cell_the_scan_answered_withholds_the_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _graph_server(monkeypatch, _answer(["brute_force"]))
    run = _sweep_run(dsc.GRAPH_SETTINGS)
    run._queries = PROBES
    out = dsc.measure_graph(run, "documents")
    # Full recall at the first cell, but measured on the scan: nothing is stored.
    assert out["verdict"] == "withheld"
    assert out["reason"] == (
        "at ef 64 and multiplier 4, the graph did not rank 3 searches (ranked by brute_force 3)"
    )
    assert len(out["cells"]) == 1 and run.measured == []


def test_a_graph_cell_the_graph_answered_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _graph_server(monkeypatch, _answer(["hnsw"]))
    run = _sweep_run(dsc.GRAPH_SETTINGS)
    run._queries = PROBES
    out = dsc.measure_graph(run, "documents")
    assert out["verdict"] == "pass"
    assert out["reason"] == "12 of 12 cells meet the recall rules, the least ef 64 at multiplier 4"
    assert run.measured == []  # the settings are chosen across the classes


def test_a_class_graph_is_set_back_to_its_default_after_its_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_to: list[tuple[str, str]] = []

    def set_method(_r: Any, _n: str, method: str, cls: str) -> dict[str, Any]:
        set_to.append((method, cls))
        return {}

    monkeypatch.setattr(dsc, "set_method", set_method)
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")

    def cells(*_a: Any) -> list[dict[str, Any]]:
        raise dsc.Withheld("the graph read failed")

    monkeypatch.setattr(dsc, "direct_graph_cells", cells)
    with pytest.raises(dsc.Withheld):
        dsc.measure_graph(_run(), "code")
    assert set_to == [("hnsw", "code"), (dsc.DEFAULT, "code")]


def test_a_set_back_that_does_not_finish_keeps_the_cells_and_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def set_method(_r: Any, _n: str, method: str, cls: str) -> dict[str, Any]:
        if method == dsc.DEFAULT:
            raise dsc.NotBuilt("the scan did not serve within 600 s")
        return {}

    monkeypatch.setattr(dsc, "set_method", set_method)
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")
    cells = [{"ef": 64, "rescore": 4, "misses": []}]
    monkeypatch.setattr(dsc, "direct_graph_cells", lambda *_a: cells)
    out = dsc.measure_graph(_run(), "code")
    assert out["verdict"] == "pass" and out["cells"] == cells
    assert out["set_back"] == "not built: the scan did not serve within 600 s"

    # The sweep's own error is the one raised.
    def failed(*_a: Any) -> list[dict[str, Any]]:
        raise dsc.Withheld("the graph read failed")

    monkeypatch.setattr(dsc, "direct_graph_cells", failed)
    with pytest.raises(dsc.Withheld, match="the graph read failed"):
        dsc.measure_graph(_run(), "code")


def test_a_set_back_that_fails_after_a_failed_sweep_is_noted_on_the_sweep_s_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def set_method(_r: Any, _n: str, method: str, cls: str) -> dict[str, Any]:
        if method == dsc.DEFAULT:
            raise httpx.ConnectError("refused")
        return {}

    def failed(*_a: Any) -> list[dict[str, Any]]:
        raise dsc.Withheld("the graph read failed")

    monkeypatch.setattr(dsc, "set_method", set_method)
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")
    monkeypatch.setattr(dsc, "direct_graph_cells", failed)
    with pytest.raises(dsc.Withheld, match="the graph read failed") as raised:
        dsc.measure_graph(_run(), "code")
    (note,) = raised.value.__notes__
    assert note.startswith("setting class-code-") and "back to default failed too" in note
    assert "ConnectError('refused')" in note


def _graph_row(failing: set[tuple[int, int]], verdict: Verdict = "pass") -> dict[str, Any]:
    cells = [
        {"ef": ef, "rescore": r, "misses": ["under"] if (ef, r) in failing else []}
        for ef in dsc.GRAPH_EF
        for r in dsc.GRAPH_RESCORE
    ]
    return dsc.row(verdict, "", cells=cells)


def test_the_graph_settings_are_the_least_cell_every_class_meets() -> None:
    rows: dict[str, Any] = {cls: _graph_row(set()) for cls in VECTOR_CLASSES}
    rows["memory"] = _graph_row({(64, r) for r in dsc.GRAPH_RESCORE} | {(128, 4)})
    out, chosen = dsc.choose_graph_cell(rows)
    assert chosen == (128, 8) and out["verdict"] == "pass"
    rows["code"] = dsc.row("withheld", "not built")
    out, chosen = dsc.choose_graph_cell(rows)
    assert chosen is None and out == dsc.row(
        "withheld", "not measured on every class's graph: code"
    )


def _loaded(loaded_bytes: int, misses: list[str] | None = None) -> dict[str, Any]:
    return {
        "rows": 1_000,
        "loaded_bytes": loaded_bytes,
        "recall_mean": 1.0,
        "recall_misses": misses or [],
    }


def test_the_quantization_is_the_widest_stored_one_that_fits_the_budget() -> None:
    measured = {
        "b1": _loaded(100_000),
        "i8": _loaded(800_000),
        "bf16": _loaded(1),
    }
    # bf16 is measured, never stored: the budget has no model of it.
    assert dsc.choose_quantization(measured, 10_000, 8_000_000)[0] == "i8"
    q, why = dsc.choose_quantization(measured, 10_000, 7_999_999)
    assert q == "b1" and "within the budget" in why
    q, why = dsc.choose_quantization(measured, 10_000, 1)
    assert q == "b1" and why.startswith("the cheapest")
    measured["b1"] = _loaded(100_000, ["under the probe rule"])
    assert dsc.choose_quantization(measured, 10_000, 1)[0] == "i8"
    assert dsc.choose_quantization({"bf16": measured["bf16"]}, 10_000, 1)[0] is None


def test_the_filter_sweep_stops_at_its_first_withheld_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each cell runs beside the load mix, which spends: a cell that is no evidence ends
    # the leg there.
    names = ("vector_filter_postfilter_min_share", "vector_filter_fetch_multiplier")
    sent = _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json={}))
    monkeypatch.setattr(dsc, "set_method", lambda *_a: {})
    monkeypatch.setattr(dsc, "exact_hits", lambda *_a, **_k: [])
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")
    monkeypatch.setattr(
        dsc, "ivf_scope", lambda _r, _s, rows: (f"class-documents-{rows}-ivf", {"generation": 1})
    )
    measured: list[tuple[Any, ...]] = []

    def cell(*args: Any) -> dict[str, Any]:
        measured.append(args)
        mix = dsc.row("withheld", "short of its rate")
        return {"filters": {}, "cpu_ms": 1.0, "over_ceiling": [], "mix": mix, "off_method": ""}

    monkeypatch.setattr(dsc, "filter_cell", cell)
    run = _sweep_run((*names, "vector_index_candidate_ceiling", dsc.CLUSTER_ROWS))
    run._queries = PROBES
    rows: dict[str, Any] = {}
    dsc.metadata_filter(run, rows.__setitem__)
    assert len(measured) == 1 and run.measured == []
    # Both scopes are searched: the graph's and the clusters'.
    assert measured[0][1] == {
        "hnsw": "class-documents-3000000",
        dsc.IVF: "class-documents-3000000-ivf",
    }
    assert rows["documents"]["verdict"] == "withheld"
    assert rows["documents"]["reason"] == (
        "at share 0.1 and multiplier 5, the load mix was withheld: short of its rate"
    )
    assert rows["documents"]["partial"] == dsc.UNFILTERED
    # Both settings are put back.
    assert [body for _p, body in sent[2:]] == [
        {"name": names[0], "expected": 0.1, "value": 8},
        {"name": names[1], "expected": 5, "value": 8},
    ]


def test_a_min_chunks_rung_the_graph_did_not_rank_withholds_the_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _graph_server(monkeypatch, _answer(["brute_force"], ["cold"]))
    monkeypatch.setattr(dsc, "LADDER_RATE", 100.0)
    run = _sweep_run(("knowledge_vector_index_min_chunks",))
    run._queries = PROBES
    rows: dict[str, Any] = {}
    dsc.min_chunks(run, rows.__setitem__)
    assert rows["documents"]["verdict"] == "withheld"
    assert (
        rows["documents"]["reason"] == "at 50,000 rows, the graph did not rank 3 searches (cold 3)"
    )
    assert run.measured == []


def test_a_write_that_cannot_reach_the_server_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    def handle(_path: str, body: dict[str, Any]) -> httpx.Response:
        if body["value"] == PROBES[1].text:
            raise httpx.ConnectError("reset")
        return httpx.Response(200 if body["value"] == PROBES[0].text else 503, json={})

    _serve(monkeypatch, handle)
    monkeypatch.setattr(dsc, "CONFLICT_RATE", 100.0)
    run = _run()
    run._queries = PROBES
    wrote = asyncio.run(dsc.conflict_writes(run, "class-memory-2500000", 3))
    assert wrote.failed == {"ConnectError": 1, "503": 1}
    assert [i for i, ms in enumerate(wrote.latency_ms) if ms is not None] == [0]


SCOPE = {"org": ds.ORG, "namespace": "ns", "vector_class": "documents", "scope": ""}


def test_the_scan_is_set_with_no_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dry run is refused as the set of a graph would be.
    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_status":
            return httpx.Response(200, json=_status("codes_first", "ready"))
        if body.get("dry_run"):
            return httpx.Response(409, json={"detail": "over budget"})
        return httpx.Response(200, json=_set_answer(dsc.SCAN, "codes_first"))

    sent = _serve(monkeypatch, handle)
    dsc.set_method(_run(), "ns", dsc.SCAN)
    assert sent[0] == ("/v1/knowledge.vector_search_set", {**SCOPE, "method": dsc.SCAN})
    assert [path for path, _ in sent[1:]] == ["/v1/knowledge.vector_search_status"]
    with pytest.raises(dsc.NotBuilt, match="hnsw on ns: over budget"):
        dsc.set_method(_run(), "ns", "hnsw")


def _set_answer(requested: str, served: str) -> dict[str, Any]:
    return {"applied": [{"field": "method", "requested": requested, "served": served}]}


def test_a_move_to_the_scan_waits_while_the_graph_keeps_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move off a graph keeps the graph serving until the build's check of the move
    passes: the set waits for the scan it resolved to, ready."""
    statuses = iter(
        [
            _status("hnsw", "queued", reason="moving"),
            _status("hnsw", "queued", reason="moving"),
            _status("codes_first", "ready"),
        ]
    )

    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_status":
            return httpx.Response(200, json=next(statuses, None) or pytest.fail("polled on"))
        if path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {dsc.GRAPH_BUILDER: {"state": "healthy"}}})
        return httpx.Response(200, json=_set_answer(dsc.SCAN, "codes_first"))

    sent = _serve(monkeypatch, handle)
    got = dsc.set_method(_run(), "ns", dsc.SCAN)
    assert (got["serving"], got["phase"]) == ("codes_first", "ready")
    polls = [p for p, _ in sent if p == "/v1/knowledge.vector_search_status"]
    assert len(polls) == 3


def test_a_scope_that_keeps_serving_the_graph_withholds_the_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_status":
            return httpx.Response(200, json=_status("hnsw", "queued", reason="moving"))
        if path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {dsc.GRAPH_BUILDER: {"state": "healthy"}}})
        return httpx.Response(200, json=_set_answer(dsc.SCAN, "codes_first"))

    _serve(monkeypatch, handle)
    run = _run()
    run.index_wait_s = 3 * dsc.POLL_S
    with pytest.raises(dsc.NotBuilt, match="serving hnsw, phase queued, reason moving"):
        dsc.set_method(run, "ns", dsc.SCAN)


def test_a_status_the_server_refuses_is_not_built(monkeypatch: pytest.MonkeyPatch) -> None:
    def handle(path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_status":
            return httpx.Response(503, json={"detail": "store unavailable"})
        return httpx.Response(200, json={})

    _serve(monkeypatch, handle)
    with pytest.raises(dsc.NotBuilt, match="answered 503: store unavailable"):
        dsc.set_method(_run(), "ns", "hnsw")


def test_a_memory_scope_is_set_and_read_by_the_scope_its_rows_are_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = {"scope": "shared", "serving": "hnsw", "phase": "ready"}
    private = {"scope": "private", "serving": "codes_first", "phase": "ready"}
    answer = {"classes": [{"vector_class": "memory", "scopes": [private, shared]}]}
    sent = _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json=answer))
    assert dsc.set_method(_run(), "ns", "hnsw", "memory") == shared
    assert sent[1] == (
        "/v1/knowledge.vector_search_set",
        {**SCOPE, "vector_class": "memory", "scope": "shared", "method": "hnsw"},
    )
    assert sent[2][1] == {"org": ds.ORG, "namespace": "ns", "vector_class": "memory"}


@pytest.mark.parametrize(
    ("answer", "refused"),
    [({"results": HITS}, ""), ({"results": []}, "returned no hit"), (None, "answered 404")],
)
def test_a_server_that_does_not_read_the_loaded_store_is_refused(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | None, refused: str
) -> None:
    sent: list[dict[str, Any]] = []

    def post(url: str, json: dict[str, Any], timeout: float, headers: Any = None) -> httpx.Response:
        sent.append({"url": url, "headers": headers, **json})
        return httpx.Response(404, json={}) if answer is None else httpx.Response(200, json=answer)

    monkeypatch.setattr(ds.httpx, "post", post)
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n: f"class-{cls}-{n}")
    run = _run()
    run._queries = PROBES
    if not refused:
        dsc.reads_loaded_store(run)
    else:
        with pytest.raises(SystemExit, match=refused):
            dsc.reads_loaded_store(run)
    # The smallest documents scope, by a probe's text, with the admin token.
    assert [(s["url"], s["namespace"], s["query"], s["headers"]) for s in sent] == [
        (f"http://bench/v1/{ds.SEARCH}", f"class-documents-{dsc.LADDER[0]}", "query 0", run.admin)
    ]


# --- rung costs, the probe-list method and concurrency -------------------------------------


def _searched(
    methods: list[str], failed: dict[str, int] | None = None, cpu: float = 1.0
) -> dsc.Searched:
    ranked = dsc.Ranked.of(_answer(methods))
    return _answered([ranked] * 3, failed, {"clickhouse_cpu_ms_per_call": cpu})


def test_a_rung_with_a_failed_search_is_no_evidence() -> None:
    """A failed call has no latency: counted out, it would cheapen its arm."""
    _costs, why = dsc.rung_costs(
        _searched(["brute_force"], {"503": 2}), _searched(["hnsw"]), "hnsw"
    )
    assert why == "searches failed: scan {'503': 2}, hnsw none"
    _costs, why = dsc.rung_costs(
        _searched(["brute_force"]), _searched(["hnsw"], {"503": 1}), "hnsw"
    )
    assert why.startswith("searches failed: scan none")


def test_a_rung_whose_scan_arm_an_index_ranked_is_no_evidence() -> None:
    _costs, why = dsc.rung_costs(_searched(["hnsw"]), _searched(["hnsw"]), "hnsw")
    assert why == "the scan arm's searches were ranked by an index (graph 3)"
    costs, why = dsc.rung_costs(_searched(["brute_force"]), _searched(["hnsw"], cpu=0.5), "hnsw")
    assert why == "" and costs["hnsw"]["cpu_ms"] == 0.5


def test_the_cheapest_cell_meeting_the_recall_rules_wins_ties_to_the_least_setting() -> None:
    cells = [
        {"probes": 16, "codes_multiplier": 10, "cpu_ms": 1.0, "misses": ["under"]},
        {"probes": 64, "codes_multiplier": 20, "cpu_ms": 3.0, "misses": []},
        {"probes": 32, "codes_multiplier": 50, "cpu_ms": 3.0, "misses": []},
        {"probes": 128, "codes_multiplier": 10, "cpu_ms": 9.0, "misses": []},
    ]
    assert dsc.cheapest(cells, "probes", "codes_multiplier") == cells[2]
    assert dsc.cheapest(cells[:1], "probes") is None


def test_a_scope_left_one_cluster_withholds_the_probe_list_measure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_to: list[tuple[str, str]] = []

    def set_method(_r: Any, namespace: str, method: str) -> dict[str, Any]:
        set_to.append((namespace, method))
        return {"generation": 0}

    monkeypatch.setattr(dsc, "set_method", set_method)
    monkeypatch.setattr(
        dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}-{tag}"
    )
    _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json={}))
    run = _sweep_run((dsc.CLUSTER_ROWS,))
    with dsc.Sweep(run, [dsc.CLUSTER_ROWS]) as sweep:
        with pytest.raises(dsc.Withheld, match="read as one cluster"):
            dsc.ivf_scope(run, sweep, 1_000_000, 5_000)
        assert sweep.now[dsc.CLUSTER_ROWS] == 5_000
    # Each cluster size takes a scope of its own: a clustered copy keeps its ids.
    assert set_to == [("class-documents-1000000-ivf-5000", dsc.IVF)]


def _arm(p95: float, sent: dict[str, int], no_evidence: str = "") -> dict[str, Any]:
    return {"p95_ms": p95, "failed": {}, "sent": sent, "no_evidence": no_evidence}


def _arms(default_p95: float, zero_p95: float, sent: dict[str, int] | None = None) -> Any:
    kept = sent if sent is not None else {"1024": 200}
    return {
        1024: {c: _arm(default_p95, kept) for c in (1, 4)},
        0: {c: _arm(zero_p95, {"": 200}) for c in (1, 4)},
    }


def test_the_concurrent_read_default_is_kept_only_where_it_is_faster() -> None:
    kept = dsc.concurrency_row(_arms(10.0, 20.0), 4, 1024)
    assert kept["verdict"] == "pass" and not kept["zero_no_slower"]
    assert kept["reason"].endswith("the default is faster")
    zero = dsc.concurrency_row(_arms(20.0, 10.0), 4, 1024)
    assert zero["verdict"] == "pass" and zero["zero_no_slower"]
    assert zero["reason"].endswith("0 is faster")
    # A tie keeps no default: it is kept only where it is faster.
    tie = dsc.concurrency_row(_arms(10.0, 10.0), 4, 1024)
    assert tie["zero_no_slower"] and "they tie" in tie["reason"]


def test_a_scan_statement_without_the_concurrent_read_setting_fails() -> None:
    out = dsc.concurrency_row(_arms(10.0, 20.0, {"": 200}), 4, 1024)
    assert out["verdict"] == "fail"
    assert out["reason"] == f"at 1024 scan statements sent {dsc.CONCURRENT_STATEMENT} = none"
    out = dsc.concurrency_row(_arms(10.0, 20.0, {}), 4, 1024)
    assert out == dsc.row(
        "fail", "at 1024 and 1 callers no scan statement was logged", arms=out["arms"]
    )


def test_a_concurrency_arm_an_index_ranked_is_withheld() -> None:
    arms = _arms(10.0, 20.0)
    arms[0][4] = _arm(5.0, {"": 200}, "an index ranked searches: {'graph': 3}")
    out = dsc.concurrency_row(arms, 4, 1024)
    assert out["verdict"] == "withheld" and "at 0 and 4 callers" in out["reason"]


def test_the_concurrent_read_setting_is_stored_where_zero_is_no_slower_at_every_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json={}))
    monkeypatch.setattr(dsc, "under_mix", lambda *_a: (dsc.row("pass", "held", in_flight=4), None))
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")
    monkeypatch.setattr(dsc, "set_method", lambda *_a: {})
    monkeypatch.setattr(dsc, "documents_arm", lambda _r, namespace, _c: {"ns": namespace})
    monkeypatch.setattr(dsc, "scoped_arm", lambda _r, _cls, namespace, _v, _c: {"ns": namespace})
    for slower in ("class-memory-1000000", ""):

        def row_of(arms: Any, _in_flight: int, _default: int, slower: str = slower) -> Any:
            return {**dsc.row("pass", "measured"), "zero_no_slower": arms[0][1]["ns"] != slower}

        monkeypatch.setattr(dsc, "concurrency_row", row_of)
        run = _sweep_run((dsc.CONCURRENT_SETTING,))
        rows: dict[str, Any] = {}
        dsc.concurrency(run, rows.__setitem__)
        stored = [m for m in run.measured if m.name == dsc.CONCURRENT_SETTING]
        if slower:
            assert stored == [] and "faster at a scope: kept" in rows["setting"]["reason"]
            assert dsc.CONCURRENT_SETTING not in run.chosen
        else:
            assert stored == [dsc.Measured(dsc.CONCURRENT_SETTING, 0, "concurrency")]
            assert run.chosen[dsc.CONCURRENT_SETTING] == 0


class _HeldSweep:
    """A sweep over the probe-list settings that holds each value it is set to."""

    def __init__(self) -> None:
        self.now: dict[str, Any] = dict.fromkeys(dsc.IVF_SETTINGS, 1)

    def set(self, name: str, value: Any) -> None:
        self.now[name] = value


def _ivf_ladder(monkeypatch: pytest.MonkeyPatch, clusters_cpu: dict[int, float]) -> dsc.ClassRun:
    """A run whose scan takes 10 ms of CPU a search at every rung and whose clusters
    take `clusters_cpu[rows]`."""
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")
    monkeypatch.setattr(dsc, "set_method", lambda *_a: {})
    monkeypatch.setattr(dsc, "ivf_scope", lambda _r, _s, n: (f"ivf-{n}", {}))

    def searches(_run: Any, bodies: list[dict[str, Any]], **_kw: Any) -> dsc.Searched:
        namespace = bodies[0]["namespace"]
        if namespace.startswith("ivf-"):
            return _searched([dsc.IVF], cpu=clusters_cpu[int(namespace.removeprefix("ivf-"))])
        return _searched(["brute_force"], cpu=10.0)

    monkeypatch.setattr(dsc, "searches", searches)
    run = _run()
    run._queries = PROBES
    for name in dsc.IVF_SETTINGS:
        run.chosen[name] = 8
    return run


IVF_THRESHOLD = dsc.THRESHOLD_SETTINGS["codes"].format("documents")


def test_the_ivf_threshold_stores_the_smaller_rounded_up_and_says_rungs_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The clusters take less CPU from 2,000,000 rows; the thresholds leg measured 450,000.
    run = _ivf_ladder(monkeypatch, {1_000_000: 12.0, 2_000_000: 8.0})
    run.measured.append(dsc.Measured(IVF_THRESHOLD, 450_000, "thresholds"))
    sweep = _HeldSweep()
    out = dsc.ivf_threshold(run, sweep)
    assert (out["verdict"], out["crossing"], out["threshold"]) == ("pass", 2_000_000, 500_000)
    assert out["reason"] == (
        "500,000 rows: the clusters take less CPU from 2,000,000, the scan threshold is "
        "450,000, 2 rungs apart"
    )
    assert [r["rows"] for r in out["rungs"]] == [1_000_000, 2_000_000]
    assert run.measured[-1] == dsc.Measured(IVF_THRESHOLD, 500_000, "ivf")
    # Every rung's scope is clustered: the sweep holds the threshold at the ladder's start,
    # and the probe-list settings at the values their legs chose.
    assert sweep.now[IVF_THRESHOLD] == dsc.IVF_LADDER_FROM
    assert [sweep.now[name] for name in dsc.IVF_SETTINGS] == [8] * len(dsc.IVF_SETTINGS)


def test_the_ivf_threshold_within_a_rung_of_the_scans_says_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _ivf_ladder(monkeypatch, {1_000_000: 5.0})
    run.settings[IVF_THRESHOLD] = {"name": IVF_THRESHOLD, "value": 1_234_567}
    out = dsc.ivf_threshold(run, _HeldSweep())
    assert (out["crossing"], out["threshold"]) == (1_000_000, 1_000_000)
    assert out["reason"].endswith("the scan threshold is 1,234,567")
    assert run.measured == [dsc.Measured(IVF_THRESHOLD, 1_000_000, "ivf")]


def test_clusters_that_never_beat_the_scan_leave_the_ivf_threshold_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _ivf_ladder(monkeypatch, {1_000_000: 12.0, 2_000_000: 11.0})
    run.settings[IVF_THRESHOLD] = {"name": IVF_THRESHOLD, "value": 1_234_567}
    out = dsc.ivf_threshold(run, _HeldSweep())
    assert out["verdict"] == "unresolved" and len(out["rungs"]) == 2
    assert run.measured == []


def test_the_clusters_on_the_served_copy_are_held_to_the_bars() -> None:
    within = {"misses": [], "p95_ms": 200.0, "cpu_ms": 900.0}
    assert dsc.ivf_arm_row("prefix", within)["verdict"] == "pass"
    over = {"misses": ["under the probe rule"], "p95_ms": 300.0, "cpu_ms": 900.0}
    out = dsc.ivf_arm_row("prefix", over)
    assert out["verdict"] == "fail"
    assert out["reason"] == "under the probe rule; p95 ms 300.0 is over 250"
    assert dsc.ivf_arm_row("cid_first", over) == dsc.row(
        "pass", "reported: no bar", applies=False, **over
    )


def test_the_comparison_at_100m_sends_the_copy_read_of_a_search_to_each_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(cls="100m")
    run._queries = PROBES
    run.settings |= {
        name: {"name": name, "value": value, "source": "default"}
        for name, value in (
            (dsc.CLUSTER_ROWS, 10_000),
            (IVF_THRESHOLD, 2_200_000),
            (dsc.GRAPH_SETTINGS[1], 8),
            (dsc.CANDIDATE_CEILING, 1_000),
            (dsc.IVF_SETTINGS[0], 32),
            (dsc.IVF_SETTINGS[1], 20),
            ("vector_codes_first_multiplier_documents", 5),
        )
    }
    namespace = "class-documents-30000000-ivf-10000"
    served = {"generation": 3, "ivf": {"probes": 64, "codes_multiplier": 10}}
    monkeypatch.setattr(dsc, "ivf_scope", lambda *_a: (namespace, served))
    monkeypatch.setattr(dsc, "read_centroids", lambda *_a: object())
    monkeypatch.setattr(dsc.ivf_index, "probe_ids", lambda *_a: ([4, 7], None))
    monkeypatch.setattr(dsc, "ranked_rows", lambda *_a: {"a": 0.1})
    monkeypatch.setattr(dsc, "cid_first_copy", lambda *_a: "loom_bench.ivf_cid_first")
    dropped: list[str] = []
    monkeypatch.setattr(dsc.Scratch, "drop", lambda _s, table: dropped.append(table))
    arms: dict[str, tuple[str, dict[str, Any]]] = {}

    def comparison_arm(_r: Any, sql: str, params: list[Any], _e: Any, comment: str) -> Any:
        arms[comment.removeprefix("bench.class.ivf_vs_scan.")] = (sql, params[0])
        return {"misses": [], "p95_ms": 100.0, "cpu_ms": 100.0}

    monkeypatch.setattr(dsc, "comparison_arm", comparison_arm)
    rows: dict[str, Any] = {}
    dsc.ivf_vs_scan(run, rows.__setitem__)
    assert {k: r["verdict"] for k, r in rows.items()} == dict.fromkeys(
        ("ivf.prefix", "scan.prefix", "ivf.cid_first", "scan.cid_first"), "pass"
    )
    # Only the clusters on the served copy have a bar: the other arms do not count.
    assert [k for k, r in rows.items() if r.get("applies", True)] == ["ivf.prefix"]
    assert rows["ivf.prefix"]["probes"] == 64 and rows["ivf.prefix"]["codes_multiplier"] == 20
    for variant, table in (("prefix", "loom.chunk_ivf"), ("cid_first", "loom_bench.ivf_cid_first")):
        sql, params = arms[f"ivf.{variant}"]
        assert f"FROM {table} " in sql and "cid IN {cids:Array(UInt32)}" in sql
        assert "chunk_supersessions" in sql and f"{dsc.CONCURRENT_STATEMENT} = " in sql
        assert params["cids"] == [4, 7] and params["c"] == dsc.graph_count(run, "documents", 8)
        sql, params = arms[f"scan.{variant}"]
        comment = f"bench.class.ivf_vs_scan.scan.{variant}"
        assert sql == dsc.base_sql(run, "documents", codes=True, comment=comment, table=table)
        assert params["c"] == dsc.scan_count(run, "documents")
    assert dropped == ["loom_bench.ivf_cid_first"]


def test_a_class_quantization_names_the_tables_declared_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    monkeypatch.setattr(dsc, "effective_budget", lambda _r: 10**12)
    monkeypatch.setattr(dsc, "declared_quantizations", lambda _r: {"code_hnsw": "b1"})
    measured = {"b1": _loaded(100), "i8": _loaded(800)}
    rows: dict[str, Any] = {}
    dsc.quantization_rows(run, rows.__setitem__, measured)
    assert {m.name: (m.value, m.kind) for m in run.measured} == {
        f"vector_hnsw_quantization_{c}": ("i8", "restart") for c in VECTOR_CLASSES
    }
    assert rows["quantization.code"]["differ"] == ["code_hnsw"]
    reason = rows["quantization.code"]["reason"]
    assert "taken at the next embedding rebuild" in reason
    assert reason.endswith("until then declared otherwise: code_hnsw")
    assert rows["quantization.memory"]["differ"] == []


def test_no_chosen_graph_cell_withholds_every_quantization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a chosen graph cell no read measured a quantization's recall: no row says
    a quantization fails the recall rules, and nothing is planned."""
    run = _run()
    monkeypatch.setattr(dsc, "effective_budget", lambda _r: pytest.fail("read"))
    rows: dict[str, Any] = {}
    dsc.quantization_rows(run, rows.__setitem__, {}, "not measured on every class's graph: code")
    assert run.measured == []
    assert rows == {
        f"quantization.{c}": dsc.row(
            "withheld", "no graph cell was chosen: not measured on every class's graph: code"
        )
        for c in VECTOR_CLASSES
    }


def test_the_scoped_leg_sets_the_recommended_method_on_the_class_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_to: list[tuple[str, str]] = []

    def set_method(_r: Any, _n: str, method: str, cls: str) -> dict[str, Any]:
        set_to.append((method, cls))
        return {"serving": method}

    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n, tag="": f"class-{cls}-{n}")
    monkeypatch.setattr(dsc, "report_entry", lambda *_a: {"recommended": ["ivf"]})
    monkeypatch.setattr(dsc, "set_method", set_method)
    with pytest.raises(dsc.Withheld, match="serves ivf"):
        dsc.scoped_class(_run(), "memory")
    assert set_to == [("ivf", "memory")]


# --- the keyword legs ---------------------------------------------------------------------


def _hits(*scored: tuple[str, float]) -> tuple[tuple[dsc.Key, float], ...]:
    return tuple(((uri, 0), score) for uri, score in scored)


def _page(lexical: str = "pruned", state: str = "searched", *hits: tuple[str, float]) -> dsc.Page:
    return dsc.Page(_hits(*hits) or _hits(("a", 3.0), ("b", 2.0)), lexical, state)


def test_equal_pages_hold_the_same_top() -> None:
    page = _hits(("a", 3.0), ("b", 2.0), ("c", 1.0))
    assert dsc.same_top(page, page)


def test_a_tie_group_at_the_cut_is_compared_as_a_set() -> None:
    pruned = _hits(("a", 3.0), ("b", 2.0), ("c", 2.0))
    exhaustive = _hits(("a", 3.0), ("c", 2.0), ("b", 2.0))
    assert dsc.same_top(pruned, exhaustive, k=3)


def test_a_near_tie_straddling_the_cut_keeps_either_member() -> None:
    # Summed in another order, x and y swap across the cut at 3: the exhaustive page runs
    # past it and shows both.
    pruned = _hits(("a", 3.0), ("b", 2.0), ("x", 1.0000000001))
    exhaustive = _hits(("a", 3.0), ("b", 2.0), ("y", 1.0000000002), ("x", 1.0000000001))
    assert dsc.same_top(pruned, exhaustive, k=3)
    lower = _hits(("a", 3.0), ("b", 2.0), ("z", 0.5))
    assert not dsc.same_top(lower, exhaustive, k=3)
    short = _hits(("a", 3.0), ("b", 2.0))
    assert not dsc.same_top(short, exhaustive, k=3)


def test_a_swapped_key_outside_a_tie_differs() -> None:
    pruned = _hits(("a", 3.0), ("b", 2.0), ("c", 1.0))
    exhaustive = _hits(("b", 3.0), ("a", 2.0), ("c", 1.0))
    assert not dsc.same_top(pruned, exhaustive)


def test_scores_that_differ_in_their_last_bits_tie_across_a_rounding_boundary() -> None:
    # The two scores round to different six-figure values, 1.23456 and 1.23457.
    pruned = _hits(("a", 3.0), ("b", 1.23456499999), ("c", 1.23456500001))
    exhaustive = _hits(("a", 3.0), ("c", 1.23456500001), ("b", 1.23456499999))
    assert dsc.same_top(pruned, exhaustive)
    assert not dsc.same_top(pruned, _hits(("a", 3.0), ("b", 1.2), ("c", 1.1)))


def test_a_tie_at_the_cut_that_runs_to_the_end_of_a_full_page_is_not_judged() -> None:
    tied = _hits(("a", 3.0), *((f"t{i}", 1.0) for i in range(4)))
    assert dsc.cut_past_page(tied, k=3, page=5)
    assert not dsc.cut_past_page(tied, k=3, page=6)  # a short page shows the group whole
    ends = _hits(("a", 3.0), ("t0", 1.0), ("t1", 1.0), ("t2", 1.0), ("z", 0.5))
    assert not dsc.cut_past_page(ends, k=3, page=5)
    page = 2 * dsc.LEXICAL_TOP_K
    full = dsc.Page(_hits(*((f"t{i}", 1.0) for i in range(page))), "exhaustive", "searched")
    # Hits of the tie the exhaustive page did not reach: they would differ if judged.
    pruned = dsc.Page(
        _hits(*((f"u{i}", 1.0) for i in range(dsc.LEXICAL_TOP_K))), "pruned", "searched"
    )
    exhaustive = {0: full, 1: _page("exhaustive")}
    got = dsc.lexical_equality(["q", "r"], [pruned, _page()], exhaustive, [], page=page)
    assert got["verdict"] == "pass"
    assert got["tie_past_page"] == ["q"]
    assert got["judged"] == 1
    # A deployment whose search may ask for more shows the same group whole.
    longer = dsc.lexical_equality(["q", "r"], [pruned, _page()], exhaustive, [], page=page + 1)
    assert longer["tie_past_page"] == []
    assert longer["differ"] == ["q"]


def test_a_requests_cpu_sums_its_statements_whatever_follows_its_id() -> None:
    rows = [
        ("knowledge.search class-ab-0", 2.0),
        ("knowledge.search class-ab-0 scan_slot", 30.0),
        ("knowledge.search class-ab-0 9f8e7d6c scan_slot", 8.0),
        ("knowledge.search class-ab-1 9f8e7d6c", 5.0),
        ("knowledge.search class-ab-2", 7.0),  # a call that failed
    ]
    got = dsc.cpu_by_request(rows, {"class-ab-0", "class-ab-1", None})
    assert got == {"class-ab-0": 40.0, "class-ab-1": 5.0}
    sent = _sent([None])
    sent.tag = "class-ab"
    assert sent.comment("knowledge.search") == "knowledge.search class-ab-"


STOPS = ("der", "und", "die")
PAGE = 100  # the exhaustive pass's page: `search_top_k_max` as the run reads it


def test_the_stop_word_queries_are_the_scopes_most_posted_terms() -> None:
    class Ch(_Ch):
        def query(self, sql: str, **kw: Any) -> _Result:
            self.queries.append(sql)
            return _Result([("der", 9_000), ("und", 8_000), ("die", 7_000)])

    ch = Ch()
    assert dsc.stop_postings(ch, "ns") == {"der": 9_000, "und": 8_000, "die": 7_000}
    (sql,) = ch.queries
    # The candidates come from a sample of the scope's chunks, split as the postings
    # view splits one, and only their postings are counted, by key.
    assert "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} " in sql
    assert f"LIMIT {dsc.STOP_SAMPLE_CHUNKS})" in sql
    assert f"arrayDistinct({words_sql('lowerUTF8(content)')}) AS w" in sql
    assert f"length(w) >= {MIN_TERM_LEN}" in sql
    assert f"LIMIT {dsc.STOP_CANDIDATES}) GROUP BY term" in sql
    assert "AND term IN (SELECT w FROM" in sql
    assert sql.endswith(f"ORDER BY n DESC, term LIMIT {dsc.STOP_WORD_COUNT}")
    assert dsc.stop_queries(STOPS, 4) == [
        "der und die",
        "und die der",
        "die der und",
        "der und die",
    ]


def test_a_capped_query_is_excluded_and_listed() -> None:
    texts = ["common words", "rare words", *dsc.stop_queries(STOPS, 1)]
    stop = dsc.Page(_hits(("s", 1.0)), "capped", "partial")
    pruned = [_page("capped"), _page(), stop]
    got = dsc.lexical_equality(texts, pruned, {1: _page("exhaustive")}, [2], page=PAGE)
    assert got["verdict"] == "pass"
    assert got["capped_excluded"] == ["common words"]
    assert got["judged"] == 1


def test_an_uncapped_stop_word_query_fails() -> None:
    texts = ["rare words", *dsc.stop_queries(STOPS, 1)]
    pruned = [_page(), _page("pruned")]
    got = dsc.lexical_equality(texts, pruned, {0: _page("exhaustive")}, [1], page=PAGE)
    assert got["verdict"] == "fail"
    assert "1 stop-word queries not capped and partial" in got["reason"]
    assert got["stop_words_uncapped"] == [dsc.stop_queries(STOPS, 1)[0]]


def test_a_judged_query_whose_top_differs_fails() -> None:
    pruned = [_page("pruned", "searched", ("a", 3.0), ("b", 2.0))]
    exhaustive = {0: _page("exhaustive", "searched", ("b", 3.0), ("a", 2.0))}
    got = dsc.lexical_equality(["q"], pruned, exhaustive, [], page=PAGE)
    assert got["verdict"] == "fail"
    assert got["differ"] == ["q"]


def test_the_keyword_leg_withholds_below_the_threshold_or_short_of_a_cap() -> None:
    capped = {f"w{i}": 2_000 for i in range(dsc.STOP_WORD_COUNT)}
    assert dsc.lexical_withheld(10, 100, capped, 1_000).startswith(
        "namespace below the pruning threshold"
    )
    assert dsc.lexical_withheld(100, 100, {**capped, "w0": 1_000}, 1_000).startswith(
        "stop-word query not capped at this size: w0"
    )
    assert dsc.lexical_withheld(100, 100, {"w0": 2_000}, 1_000) == (
        f"{dsc.STOP_WORD_COUNT} stop words needed, 1 found in the scope's postings"
    )
    assert dsc.lexical_withheld(100, 100, capped, 1_000) == ""


def test_the_exhaustive_run_restores_the_threshold_when_a_search_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    run.settings = {
        dsc.PRUNE_SETTING: {"value": 1_000_000, "source": "default"},
        "runtime_overrides_refresh_seconds": {"value": 0, "source": "default"},
    }
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(run, "http", lambda: httpx.Client(base_url="http://b", transport=transport))

    async def broken(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("the search raised")

    monkeypatch.setattr(dsc, "_send", broken)
    with pytest.raises(RuntimeError):
        dsc.exhaustive_pages(run, [dsc.lexical_body("ns", "q")])
    assert sent == [
        {"name": dsc.PRUNE_SETTING, "value": dsc.NEVER_PRUNED, "expected": 1_000_000},
        {"name": dsc.PRUNE_SETTING, "expected": dsc.NEVER_PRUNED, "clear": True},
    ]


# The text of `EXPLAIN indexes = 1` for one part, as the pinned ClickHouse prints it.
def _explain(kept: int, given: int, index: str = "content_text") -> str:
    return "\n".join(
        [
            "Expression ((Project names + Projection))",
            "  Expression",
            "    ReadFromMergeTree (loom.chunks)",
            "    Indexes:",
            "      PrimaryKey",
            "        Keys:",
            "          org",
            "          namespace",
            "        Condition: and((namespace in ['ns', 'ns']), (org in ['acme', 'acme']))",
            "        Parts: 1/1",
            f"        Granules: {given}/40",
            "      Skip",
            f"        Name: {index}",
            "        Description: text GRANULARITY 100000000",
            f"        Parts: {int(kept > 0)}/1",
            f"        Granules: {kept}/{given}",
        ]
    )


def test_a_literal_plan_that_skips_granules_on_every_part_passes() -> None:
    assert dsc.skip_granules(_explain(2, 12), "content_text") == (2, 12)
    plans = {"202612_1_1_0": _explain(2, 12), "202612_2_2_0": _explain(0, 9)}
    got = dsc.literal_parts_row("content_text", plans)
    assert got["verdict"] == "pass"


def test_a_part_whose_plan_skips_nothing_fails_naming_the_part() -> None:
    plans = {
        "202612_1_1_0": _explain(2, 12),
        "202612_2_2_0": _explain(9, 9),
        "202612_3_3_0": _explain(1, 4, index="other_index"),
    }
    got = dsc.literal_parts_row("content_text", plans)
    assert got["verdict"] == "fail"
    assert "202612_2_2_0: content_text kept 9/9 granules" in got["reason"]
    assert "202612_3_3_0: the plan does not use content_text" in got["reason"]
    assert "202612_1_1_0" not in got["reason"]


def test_the_literal_plans_ask_for_the_tokens_the_index_holds_of_a_planted_literal() -> None:
    planted = ds.literals(0)[0]
    tokens = dsc.literal_tokens()
    assert tokens
    # The content text index splits on anything but ASCII letters and digits.
    held = set(re.findall(r"[a-z0-9]+", f"see {planted} here".lower()))
    assert set(tokens) <= held
    assert all(len(t) > 1 for t in tokens)


def test_the_literal_leg_with_the_package_off_is_withheld() -> None:
    run = _run()
    run.settings = {dsc.TEXT_MERGES_SETTING: {"value": False, "source": "default"}}
    rows: dict[str, Any] = {}
    dsc.literal(run, rows.__setitem__)
    assert rows == {
        "parts": dsc.row("withheld", dsc.LITERAL_OFF),
        "requests": dsc.row("withheld", dsc.LITERAL_OFF),
    }


def _sent(kept: list[Any], ms: float = 50.0, sent_at: float = 0.0) -> dsc.Sent[Any]:
    n = len(kept)
    return dsc.Sent(
        kept=kept, sent_at=[sent_at] * n, latency_ms=[ms] * n, request_ids=["r"] * n, ended=1.0
    )


_MIX = dsc.row("pass", "")


def _read(method: str, skipped: str = "", tier: str = "") -> dsc.VectorRead:
    """A search's vector read: ranked by `method`, its index skipped for `skipped`."""
    return dsc.VectorRead(dsc.Ranked((method,), (skipped,) if skipped else ()), tier)


def test_literal_replies_that_name_no_literal_path_are_not_built() -> None:
    got = dsc.literal_requests_row(_MIX, _sent(["first"] * 200))
    assert got["verdict"] == "withheld"
    assert got["reason"].startswith("not built: no reply names a literal path")


def test_a_literal_reply_that_scanned_fails() -> None:
    got = dsc.literal_requests_row(_MIX, _sent(["index"] * 199 + ["scan"]))
    assert got["verdict"] == "fail"
    assert got["reason"] == "1 of 200 replies did not read the text index"


def test_literal_searches_that_all_failed_fail_rather_than_withhold() -> None:
    got: dsc.Sent[str] = dsc.Sent.unsent(3, "class-ab")
    got.sent_at, got.failed = [0.0] * 3, {"422": 3}
    assert dsc.literal_requests_row(_MIX, got) == dsc.row(
        "fail", "searches failed: {'422': 3}", searches=3, p95_ms=None, paths={}, failed={"422": 3}
    )


# --- the cold leg -------------------------------------------------------------------------


def test_the_cold_leg_without_a_hook_is_withheld() -> None:
    rows: dict[str, Any] = {}
    dsc.cold(_run(), rows.__setitem__)
    assert rows == {
        name: dsc.row("withheld", dsc.NO_HOOK) for name in ("warm", "one-replica", "every-replica")
    }


def test_the_hook_restarts_one_replica_then_every_replica_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replicas = ("r1", "r2", "r3")
    phases = dsc.cold_phases(replicas)
    assert phases == [("one-replica", ("r1",)), ("every-replica", replicas)]
    calls: list[str] = []
    together: threading.Barrier

    class Hook:
        returncode = 0

        def __init__(self, command: str, **kw: Any) -> None:
            assert kw["shell"] is True and kw["start_new_session"] is True
            calls.append(command)

        def communicate(self, timeout: float) -> tuple[str, str]:
            together.wait(timeout=5)  # every call of a phase is running at once
            return "", ""

    monkeypatch.setattr(subprocess, "Popen", Hook)
    command = "ops/restart --replica {replica} --drop-cache"
    for _name, targets in phases:
        together = threading.Barrier(len(targets))
        assert dsc.restart(command, targets, 60) == []
    assert calls[0] == "ops/restart --replica r1 --drop-cache"
    assert sorted(c.split()[2] for c in calls[1:]) == ["r1", "r2", "r3"]


def test_the_hook_runs_through_a_shell_as_the_load_mixs_does(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    command = f"printf '%s;' {{replica}} >> {ran} && test -s {ran}"
    assert dsc.restart(command, ["ch 2"], 10) == []
    assert ran.read_text() == "ch 2;"
    assert dsl.hook_shell(command, "ch 2") == command.replace("{replica}", "'ch 2'")


def test_a_hook_that_exits_non_zero_is_a_failure() -> None:
    command = "echo no such replica >&2; exit 3"
    assert dsc.restart(command, ["r9"], 60) == ["r9: exit 3: no such replica"]


def test_a_hook_past_its_time_is_stopped_with_every_process_it_started(tmp_path: Path) -> None:
    done = tmp_path / "done"
    # The hook's own child would go on into the next phase if only the shell were stopped.
    command = f"(sleep 0.5; touch {done}) & wait"
    assert dsc.restart(command, ["r1"], 0.1) == ["r1: still running after 0.1 s, stopped"]
    time.sleep(1.0)
    assert not done.exists()


def test_a_hook_without_its_replica_or_without_the_other_flag_refuses_the_setup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    together = "--restart-command and --replicas go together"
    assert dsc.hook_refusal("", ()) == ""
    assert dsc.hook_refusal("restart {replica}", ("r1", "r2")) == ""
    assert dsc.hook_refusal("restart {replica}", ()) == together
    assert dsc.hook_refusal("", ("r1",)) == together
    assert "{replica}" in dsc.hook_refusal("restart-all", ("r1", "r2"))
    argv = ["--capacity-class", "10m", "--corpus", "random", "--dim", "8"]
    argv += ["--spend-cap-usd", "1", "--tokens", "tokens.json", "--replicas", "r1,r2"]
    assert dsc.main([*argv, "--restart-command", "restart-all"]) == 2
    assert "must hold {replica}" in capsys.readouterr().err


def test_the_graph_legs_withhold_while_no_process_runs_the_index_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _workers(None)
    monkeypatch.setattr(
        dsc.ClassRun,
        "http",
        lambda self: httpx.Client(base_url="http://bench", transport=transport),
    )
    missing = dsc.worker_idle(_run(), dsc.GRAPH_BUILDER)
    assert missing.startswith(f"the {dsc.GRAPH_BUILDER} worker is not registered")
    rows: dict[str, Any] = {}
    dsc.backfill(_run(), rows.__setitem__)
    assert rows == {
        "copy": dsc.copy_backfill_row(),
        **{name: dsc.row("withheld", missing) for name in dsc.BACKFILL_ROWS},
    }
    cold: dict[str, Any] = {}
    run = _run()
    run.restart_command, run.replicas = "restart {replica}", ("r1",)
    dsc.cold(run, cold.__setitem__)
    assert set(cold) == {"warm", "one-replica", "every-replica"}
    assert {r["reason"] for r in cold.values()} == {missing}


def _warmth(*replicas: tuple[bool, str | None, float | None]) -> dict[str, Any]:
    return {
        "replicas": [
            {"replica": f"r{i}", "warm": warm, "warmed_at": at, "warmup_seconds": took}
            for i, (warm, at, took) in enumerate(replicas, start=1)
        ]
    }


def test_the_warm_up_time_runs_to_the_first_sample_warm_again_after_the_restart() -> None:
    since = calendar.timegm((2026, 12, 1, 12, 0, 0))
    # Each replica's own clock: r1's runs minutes behind the bench's, so its fresh
    # warm-up reads earlier than the restart did on the bench.
    old, new = "2026-12-01T11:00:00Z", "2026-12-01T11:59:30Z"
    before = _warmth((True, old, None), (True, old, None))
    samples = [
        (since + 5, before),  # the server has not seen the restart yet
        (since + 10, _warmth((False, old, None), (True, old, None))),
        (since + 15, _warmth((False, old, None), (True, old, None))),
        (since + 95, _warmth((True, new, 88.0), (True, old, None))),
    ]
    assert dsc.warmed_up(samples, before, since, restarted=1) == (95, {"r1": 88.0})
    assert dsc.warmed_up(samples, before, since, restarted=2) == (None, {})
    assert dsc.cold_window(samples) == (since + 10, since + 15)
    assert dsc.cold_window(samples[:1]) is None


def test_only_searches_sent_while_the_server_read_the_graph_cold_must_skip_it() -> None:
    methods = {"g": "hnsw", "s": dsc.SCAN}
    got = _sent(
        [
            _read("hnsw"),  # sent before the server saw the restart
            _read(dsc.SCAN, dsc.COLD, dsc.COLD),
            _read("hnsw"),
            _read("hnsw"),  # sent after the last cold sample
            _read(dsc.SCAN),
        ]
    )
    got.sent_at = [5.0, 10.0, 15.0, 22.0, 15.0]
    got.request_ids = ["c-0", "c-1", "c-2", "c-3", "c-4"]
    cpu = {"c-1": 400.0, "c-2": 200.0, "c-4": 50.0}
    scopes = ["g", "g", "g", "g", "s"]
    judged = dsc.cold_phase_row(_MIX, got, scopes, methods, {"g": (10.0, 20.0)}, {"g": 30.0}, cpu)
    assert judged["verdict"] == "fail"
    assert judged["reason"] == "a search of g while cold read hnsw (skipped: none)"
    assert judged["cold_reads"] == 2
    assert judged["cold_tier_share"] == 0.5
    assert judged["cold_path_cpu_ms_p95"] == 400.0
    assert judged["cpu_ms_p95"] == {"hnsw": 400.0, dsc.SCAN: 50.0}


def test_a_phase_that_read_no_graph_cold_is_withheld() -> None:
    methods = {"g": "hnsw"}
    n = bounded_samples(0.95)  # enough searches to bound the p95
    got = _sent([_read("hnsw")] * n, sent_at=30.0)
    scopes = ["g"] * n
    for window in (None, (10.0, 20.0)):  # no status read cold, or none while searched
        judged = dsc.cold_phase_row(_MIX, got, scopes, methods, {"g": window}, {"g": 25.0}, {})
        assert judged["verdict"] == "withheld"
        assert judged["reason"] == (
            "no search read g while the server read it cold: the graphs warmed before the "
            "first search"
        )
    warm = dsc.cold_phase_row(_MIX, got, scopes, methods, {}, {}, {})
    assert warm["verdict"] == "pass"


def test_a_graph_scope_whose_status_never_answered_fails_the_phase() -> None:
    got = dsc.cold_phase_row(
        _MIX, _sent([]), [], {"g": "hnsw"}, {"g": None}, {"g": None}, {}, unread={"g": "503"}
    )
    assert got["verdict"] == "fail"
    assert got["reason"] == "no status read of g answered: 503"


def test_a_status_read_that_fails_is_a_missed_sample_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[Exception | dict[str, Any]] = [
        dsc.NotBuilt("the status of g answered 503"),
        httpx.ConnectError("refused"),
        _warmth((True, None, None)),
    ]

    def method_status(_run: dsc.ClassRun, _ns: str) -> dict[str, Any]:
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(dsc, "method_status", method_status)
    monkeypatch.setattr(dsc, "COLD_SAMPLE_S", 0.01)
    with dsc.StatusSampler(_run(), ["g"]) as sampler:
        deadline = time.monotonic() + 5
        while not sampler.samples["g"] and time.monotonic() < deadline:
            time.sleep(0.01)
    assert sampler.missed["g"] == 2
    assert sampler.samples["g"] and sampler.unread() == {}
    assert sampler.failure["g"] == "refused"


def test_graphs_that_never_warm_fail_the_phase() -> None:
    got = dsc.cold_phase_row(_MIX, _sent([]), [], {"g": "hnsw"}, {"g": (1.0, 2.0)}, {"g": None}, {})
    assert got["verdict"] == "fail"
    assert got["reason"] == "graphs still cold: g"


def test_a_ready_graph_no_search_reads_must_warm_and_needs_no_cold_read() -> None:
    """Every ready graph scope is sampled: one the phase does not search counts toward
    the warm-up times and must warm, and is not withheld for want of a cold read."""
    methods = {"g": "hnsw"}
    n = bounded_samples(0.95)
    got = _sent([_read(dsc.SCAN, dsc.COLD, dsc.COLD)] * n, sent_at=15.0)
    scopes = ["g"] * n
    cold = {"g": (10.0, 20.0)}
    warmed = dsc.cold_phase_row(_MIX, got, scopes, methods, cold, {"g": 30.0, "other": 90.0}, {})
    assert warmed["verdict"] == "pass"
    assert warmed["warmup_s"] == {"g": 30.0, "other": 90.0}
    still = dsc.cold_phase_row(_MIX, got, scopes, methods, cold, {"g": 30.0, "other": None}, {})
    assert (still["verdict"], still["reason"]) == ("fail", "graphs still cold: other")


def test_the_scan_scope_is_the_largest_rung_the_class_reads_codes_first() -> None:
    name = dsc.THRESHOLD_SETTINGS["codes"].format("documents")
    run = _run()
    run.settings[name] = {"name": name, "value": 2_200_000}
    assert dsc.admitted_scan_rows(run) == 2_000_000
    run.measured.append(dsc.Measured(name, 600_000, "thresholds"))
    assert dsc.admitted_scan_rows(run) == 500_000  # the run's own measure first
    run.measured.append(dsc.Measured(name, 10_000, "ivf"))
    assert dsc.admitted_scan_rows(run) == dsc.LADDER[0]
    large = _run(cls="100m")
    large.settings[name] = {"name": name, "value": 50_000_000}
    assert dsc.admitted_scan_rows(large) == max(dsc.LADDER)  # below the graph scope's rows


def test_the_cold_read_setting_is_stored_above_every_methods_warm_p99() -> None:
    methods = {"g": "hnsw", "s": dsc.SCAN}
    scopes = ["g", "g", "s", "s", "s"]
    ids = ["c-0", "c-1", "c-2", "c-3", None]  # the last call failed
    slowest = {"c-0": 4.0, "c-1": 6.0, "c-2": 30.0, "c-3": 41.0}
    p99 = dsc.warm_read_p99(scopes, methods, ids, slowest)
    assert p99 == {"hnsw": 6.0, dsc.SCAN: 41.0}
    assert dsc.cold_read_ms(p99.values()) == 70  # 41 x 1.5, rounded up to 10 ms
    assert dsc.cold_read_ms([0.2]) == 10
    assert dsc.cold_read_ms([50_000.0]) == 60_000  # the setting's bound
    assert dsc.cold_read_ms([]) is None


def test_a_searchs_slowest_vector_statement_is_read_by_its_leg() -> None:
    class Ch(_Ch):
        def query(self, sql: str, **kw: Any) -> _Result:
            self.queries.append(sql)
            self.params = kw["parameters"]
            return _Result([("class-ab-0", 41), ("class-ab-9", 12)])

    ch = Ch()
    got = _sent([None])
    got.tag, got.request_ids = "class-ab", ["class-ab-0"]
    assert dsc.vector_statement_ms(_run(ch), "knowledge.search", got) == {"class-ab-0": 41.0}
    sql = ch.queries[-1]
    assert "max(query_duration_ms)" in sql
    assert "position(log_comment, {leg:String}) > 0" in sql
    assert ch.params["leg"] == "leg:knowledge_vector:"
    assert ch.params["c"] == "knowledge.search class-ab-"


def test_the_page_cache_share_scales_the_vectors_by_the_hot_rows() -> None:
    assert dsc.hot_namespaces({"a": 70, "b": 20, "c": 10}) == ["a", "b"]
    share = dsc.page_cache_share(64 * 2**30, 1_000, 4_000, host_memory_gb=64)
    assert share == pytest.approx(0.25)
    assert dsc.page_cache_share(64 * 2**30, 1_000, 0, host_memory_gb=64) == 0.0


def test_the_page_cache_share_reads_the_vectors_of_the_copy() -> None:
    """A chunk of most namespaces holds no vector: the copy holds it."""

    class Ch(_Ch):
        def query(self, sql: str, **kw: Any) -> _Result:
            self.queries.append(sql)
            if "GROUP BY namespace" in sql:
                return _Result([("a", 80), ("b", 20)])
            if "system.parts_columns" in sql:
                return _Result([(64 * 2**30, 4_000)])
            return _Result([(1_000,)])

    ch = Ch()
    run = _run(ch)
    run.host_memory_gb = 64
    got = dsc.page_cache_figures(run, _sent([]))
    assert got == {"page_cache_share": 0.25, "hot_namespaces": ["a"], "hot_rows": 1_000}
    _searched, stored, hot = ch.queries
    assert "table = 'chunk_ivf' AND column = 'embedding'" in stored
    assert "FROM loom.chunk_ivf WHERE" in hot


# --- the back-fill leg --------------------------------------------------------------------


def test_a_back_fill_below_95_percent_of_its_rate_is_withheld() -> None:
    loop = LoopResult(100, 90, 10, 100.0, 100.0, 0.0)
    got = dsc.writes_row(dsc.Wrote(loop, Counter(ok=90), parts_peak=12), 50)
    assert got["verdict"] == "withheld"
    assert got["reason"].startswith("achieved 0.90/s")
    assert (got["parts_peak"], got["parts_samples_missed"]) == (12, 0)
    full = LoopResult(100, 100, 0, 100.0, 100.0, 0.0)
    got = dsc.writes_row(dsc.Wrote(full, Counter(ok=100), parts_peak=12), 50)
    assert got["docs_per_hour"] == 180_000


def test_writes_whose_parts_were_not_sampled_report_no_parts_figures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def writer(*_a: Any, answered: Any, **_kw: Any) -> LoopResult:
        answered("ok", 5.0)
        return LoopResult(1, 1, 0, 1.0, 1.0, 0.0)

    monkeypatch.setattr(ds, "backfill_writer", writer)
    wrote = asyncio.run(dsc.write_backfill(_run(), "ns", 3600.0, 1.0, seed="s", sample=False))
    assert wrote.parts_peak is None
    got = dsc.writes_row(wrote, 1)
    assert got["verdict"] == "pass"
    assert "parts_peak" not in got and "parts_samples_missed" not in got


def test_a_failed_parts_sample_is_missed_and_the_writes_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    reads = iter([DatabaseError("Code: 241. memory limit exceeded")])
    read_again = threading.Event()

    def most_parts(_ch: Any) -> int:
        if (failed := next(reads, None)) is not None:
            raise failed
        read_again.set()
        return 7

    async def writer(*_a: Any, answered: Any, **_kw: Any) -> LoopResult:
        assert await asyncio.to_thread(read_again.wait, 5.0)
        answered("ok", 5.0)
        return LoopResult(1, 1, 0, 1.0, 1.0, 0.0)

    monkeypatch.setattr(run, "pool", lambda: _Ch())
    monkeypatch.setattr(ds, "most_parts", most_parts)
    monkeypatch.setattr(ds, "backfill_writer", writer)
    monkeypatch.setattr(dsc, "BACKFILL_SAMPLE_S", 0.01)
    wrote = asyncio.run(dsc.write_backfill(run, "ns", 3600.0, 1.0, seed="s", sample=True))
    assert (wrote.parts_peak, wrote.samples_missed, wrote.outcomes) == (7, 1, Counter(ok=1))
    assert dsc.writes_row(wrote, 1)["parts_samples_missed"] == 1


def test_the_steady_writes_replace_the_back_fills_documents_with_text_of_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server leaves a document written again unchanged: the steady write's call `i`
    has the back-fill's call `i` addresses and other text."""
    bodies: list[dict[str, Any]] = []

    async def first_call(_times: Any, _in_flight: int, write: Any, **_kw: Any) -> LoopResult:
        await write(0)
        return LoopResult(1, 1, 0, 1.0, 1.0, 0.0)

    def handle(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(ds, "open_loop_at", first_call)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
    )
    for seed in (dsc.BACKFILL_SEED, dsc.STEADY_SEED):
        asyncio.run(dsc.write_backfill(_run(), "ns", 3600.0, 1.0, seed=seed, sample=False))
    hour, steady = ([(e["source_uri"], e["content"]) for e in b["entries"]] for b in bodies)
    assert [uri for uri, _ in hour] == [uri for uri, _ in steady]
    assert all(a != b for (_, a), (_, b) in zip(hour, steady, strict=True))


def test_every_other_ready_graph_is_compared_for_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    class Ch(_Ch):
        def query(self, sql: str, **kw: Any) -> _Result:
            self.queries.append(sql)
            return _Result([("a",), ("b",), ("c",)] if "chunk_vectors_2" in sql else [("a",)])

    statuses = {
        ns: dsc.scope_status(_status(serving, phase))
        for ns, serving, phase in (
            ("a", "hnsw", "ready"),
            ("b", "hnsw", "building"),
            ("c", "codes_first", "ready"),
        )
    }
    monkeypatch.setattr(dsc, "method_status", lambda _run, ns: statuses[ns])
    ch = Ch()
    assert dsc.ready_graphs(_run(ch)) == {"a": statuses["a"]}
    assert len(ch.queries) == len(DOCUMENT_INDEX.tables)


def test_the_back_fill_namespace_is_set_to_hnsw_without_waiting_for_its_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json=_set_answer("hnsw", "hnsw")))
    assert dsc.configure(_run(), "ns", "hnsw") == "hnsw"
    scope = {**SCOPE, "method": "hnsw"}
    assert sent == [
        ("/v1/knowledge.vector_search_set", {**scope, "dry_run": True}),
        ("/v1/knowledge.vector_search_set", scope),
    ]


def test_a_method_the_dry_run_refuses_is_not_built_and_never_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _serve(monkeypatch, lambda _p, _b: httpx.Response(409, json={"detail": "over budget"}))
    with pytest.raises(dsc.NotBuilt, match="hnsw on ns: over budget$"):
        dsc.set_method(_run(), "ns", "hnsw")
    assert [body.get("dry_run") for _path, body in sent] == [True]


def test_a_graph_index_rebuilt_in_place_fails_other_graphs_intact() -> None:
    ready = {"ns": {"phase": "ready", "built_at": "2026-12-01T00:00:00Z"}}
    misses = dsc.intact_misses(
        ready, ready, ["chunk_vectors: MATERIALIZE INDEX vec"], [], {"ns": {0: 4, 1: 6}}
    )
    got = dsc.intact_row(misses, ready)
    assert got["verdict"] == "fail"
    assert got["reason"] == (
        "other graphs not intact: a graph table mutation: chunk_vectors: MATERIALIZE INDEX vec"
    )
    held = dsc.intact_row(dsc.intact_misses(ready, ready, [], [], {"ns": {0: 1}}), ready)
    assert (held["verdict"], held["reason"], held["graphs"]) == (
        "pass",
        "each of 1 other graphs intact",
        ["ns"],
    )


def test_a_part_gone_outside_a_merge_and_a_window_with_no_graph_read_are_misses() -> None:
    replaced = dsc.parts_replaced(
        {"chunk_vectors": {"p1", "p2", "p3"}}, {"chunk_vectors": {"p4"}}, {"chunk_vectors": {"p1"}}
    )
    assert replaced == ["chunk_vectors/p2", "chunk_vectors/p3"]
    misses = dsc.intact_misses({}, {}, [], replaced, {"ns": {0: 3, 1: 0}})
    assert misses == [
        "parts replaced outside a merge: chunk_vectors/p2, chunk_vectors/p3",
        "ns: no graph read in windows [1]",
    ]


def test_two_staging_replaces_fail_built_once() -> None:
    got = dsc.build_row(2, 600.0, staged=True)
    assert got["verdict"] == "fail"
    assert got["reason"] == "built once: 2 staging replaces, one expected"
    assert dsc.build_row(1, 600.0, staged=True)["verdict"] == "pass"


def test_a_build_that_staged_no_row_is_withheld_not_failed() -> None:
    got = dsc.build_row(0, None, staged=False)
    assert (got["verdict"], got["reason"]) == ("withheld", dsc.UNSTAGED)
    assert dsc.build_row(0, None, staged=True)["reason"] == (
        "built once: 0 staging replaces, one expected"
    )
    assert dsc.build_row(2, None, staged=False)["verdict"] == "fail"


def test_only_whole_windows_of_the_search_stream_are_judged() -> None:
    span = 3 * dsc.GRAPH_WINDOW_S + 10
    assert dsc.whole_windows([(0, 3), (2, 5), (3, 1)], span) == {0: 3, 1: 0, 2: 5}
    assert dsc.whole_windows([], dsc.GRAPH_WINDOW_S - 1) == {}


def test_a_build_without_the_copy_back_fill_is_withheld_with_the_reason() -> None:
    got = dsc.copy_backfill_row()
    assert got == dsc.row("withheld", dsc.NO_COPY_BACKFILL, applies=False)


def test_the_back_fill_leg_sets_its_namespace_back_to_the_scan_and_erases_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    sent: list[tuple[str, dict[str, Any]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "completed"})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(run, "http", lambda: httpx.Client(base_url="http://b", transport=transport))
    dsc.erase_namespace(run, "class-backfill-1")
    scope = {"org": ds.ORG, "namespace": "class-backfill-1"}
    assert sent[0] == ("/v1/knowledge.vector_search_set", {**scope, "method": dsc.SCAN})
    path, body = sent[1]
    assert path == "/v1/erasure.request"
    assert (body["org"], body["scope_type"], body["external"]) == (
        ds.ORG,
        "namespace_list",
        False,
    )
    assert json.loads(body["scope_value"]) == ["class-backfill-1"]


def test_a_refused_scan_set_at_the_back_fills_end_is_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handle(path: str, _body: dict[str, Any]) -> httpx.Response:
        if path == "/v1/knowledge.vector_search_set":
            return httpx.Response(409, json={"detail": "busy"})
        return httpx.Response(200, json={"status": "completed"})

    _serve(monkeypatch, handle)
    dsc.erase_namespace(_run(), "class-backfill-1")
    assert capsys.readouterr().out == "the scan set on class-backfill-1 answered 409: busy\n"


# --- the admission roll-up ----------------------------------------------------------------


def _legs(verdict: str) -> dict[str, dict[str, Any]]:
    """Every leg of class 10m passing, the extra legs' one row each included, beside the
    row the legs put that does not count: the copy back-fill row."""
    legs = {leg: {"documents": dsc.row("pass", "measured")} for leg in dsc.class_legs("10m")}
    legs.update({leg: {"leg": dsc.row("pass", "measured")} for leg in dsc.EXTRA_LEGS})
    legs["backfill"]["copy"] = dsc.copy_backfill_row()
    legs["cold"]["one-replica"] = dsc.row(verdict, "measured")  # type: ignore[arg-type]
    return legs


# A passing failover row of each memory authority: this run's and another run's.
BOTH = dsc.Authorities({"clickhouse": "this run", "postgres": "other.json"})


def test_the_class_legs_pass_only_when_every_row_that_counts_passes() -> None:
    passed = dsc.roll_up(_legs("pass"), "10m", admitted=True, authorities=BOTH)
    assert passed["class_legs_pass"] is True
    assert "ivf-vs-scan.comparison" not in passed["rows"]
    assert passed["not_counted"] == ["backfill.copy"]
    assert (passed["authorities"], passed["needs"]) == (BOTH.proved, [])
    for verdict in ("fail", "unresolved", "withheld"):
        assert dsc.roll_up(_legs(verdict), "10m", admitted=True)["class_legs_pass"] is False
    # The scan comparison runs at class 100m: a 100m run without it is short of a leg.
    assert dsc.roll_up(_legs("pass"), "100m", admitted=True)["not_run"] == ["ivf-vs-scan"]


@pytest.mark.parametrize(
    "proved", [{}, {"clickhouse": "this run"}, {"postgres": "this run"}], ids=["none", "ch", "pg"]
)
def test_one_run_never_admits_its_class_without_the_other_authoritys_failover_row(
    proved: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The legs of the class pass on one authority: only the admission block needs both.
    authorities = dsc.Authorities(proved)
    got = dsc.roll_up(_legs("pass"), "10m", admitted=True, authorities=authorities)
    assert got["class_legs_pass"] is True
    assert got["needs"] == [a for a in dsc.AUTHORITIES if a not in proved]
    assert got["authorities"] == proved
    _every_target_met(monkeypatch)
    result = {"class": "10m", "shape": "s", "legs": _passing_legs()}
    block = dsc.admission(result, DRILL, "pass", authorities)
    assert block["admissible"] is False
    assert (block["authorities"], block["needs"]) == (proved, got["needs"])
    assert f"memory authorities not proved: {', '.join(got['needs'])};" in (
        dsc.admission_line(block)
    )


def test_a_row_the_run_could_not_measure_keeps_the_class_out() -> None:
    legs = _legs("pass")
    cold: dict[str, Any] = {}
    dsc.cold(_run(), cold.__setitem__)
    legs["cold"] = cold
    assert dsc.roll_up(legs, "10m", admitted=True)["class_legs_pass"] is False


def test_a_setting_a_sweep_left_moved_keeps_the_class_out() -> None:
    got = dsc.roll_up(
        _legs("pass"), "10m", admitted=True, unrestored={"knowledge_bm25_prune_min_chunks"}
    )
    assert got["class_legs_pass"] is False
    assert got["unrestored"] == ["knowledge_bm25_prune_min_chunks"]
    assert dsc.roll_up(_legs("pass"), "10m", admitted=True)["unrestored"] == []


def test_a_class_run_short_of_a_leg_or_of_an_admitting_corpus_admits_nothing() -> None:
    assert dsc.roll_up(_legs("pass"), "10m", admitted=False)["class_legs_pass"] is False
    legs = _legs("pass")
    del legs["backfill"]
    got = dsc.roll_up(legs, "10m", admitted=True)
    assert got["class_legs_pass"] is False
    assert got["not_run"] == ["backfill"]


@pytest.mark.parametrize("extra", dsc.EXTRA_LEGS)
def test_a_class_run_without_an_extra_leg_admits_nothing(extra: str) -> None:
    legs = _legs("pass")
    del legs[extra]
    got = dsc.roll_up(legs, "10m", admitted=True, authorities=BOTH)
    assert got["class_legs_pass"] is False
    assert got["not_run"] == [extra]


# --- the admission block ------------------------------------------------------------------


def _passing_legs() -> dict[str, Any]:
    """A run whose every leg passed, with the figures the admission block reads: the
    documents graph's cell at the settings the graph leg chose, beside a cell it did not
    choose, and each filter's p95 on both methods."""
    legs: dict[str, Any] = {leg: {"row": dsc.row("pass", "")} for leg in dsc.ALL_LEGS}
    chosen = {"recall_mean": 0.97, "p95_ms": 120.0, "cpu_ms": 300.0, "cpu_ms_p95": 900.0}
    other = {"recall_mean": 0.9, "p95_ms": 90.0, "cpu_ms": 200.0, "cpu_ms_p95": 600.0}
    cells = [{"ef": 64, "rescore": 2, **other}, {"ef": 128, "rescore": 2, **chosen}]
    legs["graph"] = {
        "documents": dsc.row("pass", "", cells=cells),
        **{cls: dsc.row("pass", "", cells=[]) for cls in VECTOR_CLASSES[1:]},
        "settings": dsc.row("pass", "", ef=128, rescore=2),
        "loaded_bytes.i8.3000000.1": dsc.row("pass", ""),
    }
    filters = [f"{m} {f}" for m in (dsc.HNSW, dsc.IVF) for f in dsc.FILTERS]
    legs["metadata-filter"]["documents"] = {
        "verdict": "pass",
        "reason": "",
        "chosen": {"filters": {f: {"p95_ms": 400.0 + i} for i, f in enumerate(filters)}},
    }
    for i, cls in enumerate(("memory", "code", "conversations", "entities", "tracker", "other")):
        legs["scoped"][cls] = {
            "verdict": "pass",
            "reason": "",
            "p95_ms": 100.0 + i,
            "cpu_ms_p95": 200.0,
        }
    legs["scoped"]["memory"]["conflict"] = {"cpu_s_per_write": 0.15, "cpu_s_p95_per_write": 0.3}
    legs["lexical"]["latency"] = dsc.row("pass", "", p95_ms=320.0, cpu_ms_p95=640.0)
    legs["literal"]["requests"] = dsc.row("pass", "", p95_ms=180.0)
    legs["backfill"]["writes"] = dsc.row("pass", "", docs_per_hour=100_000)
    legs["cold"]["warm"] = dsc.row("pass", "", p95_ms={dsc.HNSW: 950.0, dsc.SCAN: 200.0})
    for name, slowest in (("one-replica", 700.0), ("every-replica", 900.0)):
        legs["cold"][name] = dsc.row("pass", "", p95_ms={dsc.HNSW: slowest, dsc.SCAN: 300.0})
    return legs


def test_every_published_target_has_a_source() -> None:
    assert list(dsc.SOURCES) == [s.key for s in capacity_class.SLOS]


def test_the_class_sizes_are_the_published_bounds() -> None:
    assert dsc.CAPACITY_CLASSES == ("10m", "100m")
    for cls in dsc.CAPACITY_CLASSES:
        b = capacity_class.BOUNDS[cls]
        assert dsc.CLASS_SIZES[cls] == dsc.ClassSize(b.vectors, b.largest_collection, b.namespaces)


# The load mix's worst latencies over the legs it ran beside (`ClassRun.beside_mix`),
# some windows too short to bound an entry's bar.
_WINDOWS = {"pass": 2, "unresolved": 7}
_MIX_SEEN = {
    "search.plain": {"p95_ms": 1100.0, "p99_ms": 3200.0, "windows": _WINDOWS},
    "search.permissioned": {"p95_ms": 1500.0, "p99_ms": 2500.0, "windows": _WINDOWS},
    "links.depth1": {"p95_ms": 250.0, "p99_ms": 400.0, "windows": _WINDOWS},
    "links.walk3": {"p95_ms": 800.0, "p99_ms": 1400.0, "windows": _WINDOWS},
}


def test_the_admission_block_reads_each_target_from_its_leg_row_or_the_mix() -> None:
    result = {"class": "10m", "shape": "reference", "legs": _passing_legs(), "mix": _MIX_SEEN}
    block = dsc.admission(result, DRILL, "pass", BOTH)
    got = {t["key"]: (t["measured"], t["met"]) for t in block["targets"]}
    assert got["recall_at_10"] == (0.97, True)
    assert got["vector_warm_p95_ms"] == (120.0, True)
    # The CPU of a call at p95, not the mean of the calls.
    assert got["vector_warm_cpu_s"] == (pytest.approx(0.9), True)
    # The slowest filter on either method is the metadata-filtered figure.
    assert got["metadata_filtered_p95_ms"] == (400.0 + 2 * len(dsc.FILTERS) - 1, True)
    assert got["memory_cpu_s"] == (pytest.approx(0.2), True)
    # A write's CPU at p95 over its bound: measured, not met, though the mean is under it.
    assert got["memory_conflict_cpu_s"] == (0.3, False)
    # The slowest of entities, tracker and other.
    assert got["other_vector_p95_ms"] == (105.0, True)
    assert got["lexical_p95_ms"] == (320.0, True)
    assert got["lexical_cpu_s"] == (pytest.approx(0.64), True)
    assert got["literal_p95_ms"] == (180.0, True)
    # The back-fill leg's rate; a floor, met at the target.
    assert got["sync_docs_per_hour"] == (100_000, True)
    # The slowest method over the restarts: the warm baseline is no restart.
    assert got["vector_cold_p95_ms"] == (900.0, True)
    # The load mix's plain search, worst over the legs beside it: its p99 is over 3 s.
    assert got["knowledge_p95_ms"] == (1100.0, True)
    assert got["knowledge_p99_ms"] == (3200.0, False)
    assert got["permission_filtered_p95_ms"] == (1500.0, True)
    assert got["link_depth1_ms"] == (250.0, True)
    assert got["link_3hop_ms"] == (800.0, True)
    # Nothing of this harness measures it.
    assert got["unfiltered_p95_ms"] == (None, False)
    # The scan comparison runs at 100m only: a 10m block leaves it out.
    assert block["legs"] == dict.fromkeys(dsc.class_legs("10m"), "pass")
    assert block["admissible"] is False
    assert {k: block[k] for k in ("class", "shape")} == {"class": "10m", "shape": "reference"}


def test_the_cold_target_reads_nothing_unless_every_restart_measured_it() -> None:
    def cold(legs: dict[str, Any]) -> float | None:
        return dsc.SOURCES["vector_cold_p95_ms"]({"legs": legs})

    legs = _passing_legs()
    legs["cold"]["every-replica"] = dsc.row("fail", "the restart hook failed: r1: exit 1")
    assert cold(legs) is None
    # A restart with no answered search, and a leg that never ran.
    legs["cold"]["every-replica"] = dsc.row("withheld", "no answered search to judge", p95_ms={})
    assert cold(legs) is None
    del legs["cold"]
    assert cold(legs) is None


def test_a_lexical_or_literal_row_with_no_answered_search_measures_nothing() -> None:
    got: dsc.Sent[Any] = dsc.Sent.unsent(3, "class-ab")
    got.sent_at, got.failed = [0.0] * 3, {"503": 3}
    legs = _passing_legs()
    legs["lexical"]["latency"] = dsc.lexical_latency_row(_MIX, got, [])
    legs["literal"]["requests"] = dsc.literal_requests_row(_MIX, got)
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs}, DRILL, "fail", BOTH)
    measured = {t["key"]: (t["measured"], t["met"]) for t in block["targets"]}
    for key in ("lexical_p95_ms", "lexical_cpu_s", "literal_p95_ms"):
        assert measured[key] == (None, False)


def _every_target_met(monkeypatch: pytest.MonkeyPatch) -> None:
    met = {s.key: (lambda _report, t=s.target: t) for s in capacity_class.SLOS}
    monkeypatch.setattr(dsc, "SOURCES", met)


def test_admission_needs_every_leg_of_the_class_passed_and_every_target_met(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every_target_met(monkeypatch)
    legs = _passing_legs()
    for cls in dsc.CAPACITY_CLASSES:
        block = dsc.admission({"class": cls, "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
        assert block["admissible"] is True
    # A row that does not count leaves its leg passed.
    legs["backfill"]["copy"] = dsc.copy_backfill_row()
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
    assert block["legs"]["backfill"] == "pass" and block["admissible"] is True
    # The row a 100m run's scan comparison withholds keeps that class out; a 10m block
    # leaves the leg out, as a 10m run does not run it.
    withheld = {"verdict": "withheld", "reason": "not replayed"}
    legs["ivf-vs-scan"] = {"without_prefix": withheld}
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
    assert "ivf-vs-scan" not in block["legs"] and block["admissible"] is True
    block = dsc.admission({"class": "100m", "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
    assert block["legs"]["ivf-vs-scan"] == "withheld" and block["admissible"] is False
    # Any other leg withheld keeps either class out.
    legs["concurrency"]["row"] = {"verdict": "withheld", "reason": dsc.SPEND_CAP}
    for cls in dsc.CAPACITY_CLASSES:
        block = dsc.admission({"class": cls, "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
        assert block["legs"]["concurrency"] == "withheld" and block["admissible"] is False
    # A leg the run never reached reads withheld.
    del legs["concurrency"]
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
    assert block["legs"]["concurrency"] == "withheld" and block["admissible"] is False


def test_the_admission_block_records_the_drill_and_admits_only_with_it_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every_target_met(monkeypatch)
    result = {"class": "10m", "shape": "s", "legs": _passing_legs()}
    block = dsc.admission(result, DRILL, "pass", BOTH)
    assert block["admissible"] is True
    # The recovery time against its bound, the reconcile's reset count and each vector
    # class's rebuild.
    assert block["restore_drill"] == {
        "verdict": "passed",
        "ended_at": "2026-06-01T04:41:00+00:00",
        "loom_version": VERSION,
        "total_s": 9060.0,
        "bound_s": 14400.0,
        "index_resets": 41,
        "index_rebuild": {
            "documents": {"reset": 30, "rebuilt": 30, "seconds": 2900.0},
            "memory": {"reset": 11, "rebuilt": 11, "seconds": 950.0},
        },
    }
    failed = dsc.admission(result, _drill(verdict="failed"), "pass", BOTH)
    assert failed["admissible"] is False and failed["restore_drill"]["verdict"] == "failed"
    assert dsc.admission_line(failed).endswith(
        "legs not passed: none; memory authorities not proved: none; run verdict: pass; "
        "restore drill: failed"
    )


def test_a_run_that_left_a_setting_moved_admits_nothing_though_every_target_was_met(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every_target_met(monkeypatch)
    run = _run()
    run.unrestored["vector_cold_read_ms"] = dsc.row("fail", "left at 40, was 25")
    result = {"class": "10m", "shape": "s", "legs": _passing_legs()}
    block = dsc.admission(result, DRILL, dsc.run_verdict(run, ["pass"]), BOTH)
    assert block["legs"] == dict.fromkeys(dsc.class_legs("10m"), "pass")
    assert block["run_verdict"] == "fail" and block["admissible"] is False
    assert dsc.admission_line(block) == (
        "not admissible: targets not met or not measured: none; legs not passed: none; "
        "memory authorities not proved: none; run verdict: fail; restore drill: passed"
    )


def test_the_graph_targets_read_nothing_while_the_graph_leg_chose_no_settings() -> None:
    legs = _passing_legs()
    legs["graph"]["settings"] = dsc.row("withheld", "not measured on every class's graph: code")
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
    got = {t["key"]: (t["measured"], t["met"]) for t in block["targets"]}
    for key in ("recall_at_10", "vector_warm_p95_ms", "vector_warm_cpu_s"):
        assert got[key] == (None, False)
    assert block["legs"]["graph"] == "withheld" and block["admissible"] is False


def test_a_run_says_what_keeps_it_from_admitting_its_class() -> None:
    block = dsc.admission(
        {"class": "10m", "shape": "s", "legs": _passing_legs()}, DRILL, "fail", BOTH
    )
    block["legs"] = {**block["legs"], "graph": "fail", "concurrency": "withheld"}
    line = dsc.admission_line(block)
    assert line.startswith("not admissible: targets not met or not measured: knowledge_p95_ms, ")
    assert "memory_conflict_cpu_s" in line
    assert line.endswith(
        "; legs not passed: graph (fail), concurrency (withheld); "
        "memory authorities not proved: none; run verdict: fail; restore drill: passed"
    )
    # Every target met: the legs alone keep the class from being admitted.
    held = {**block, "targets": [{**t, "met": True} for t in block["targets"]]}
    assert dsc.admission_line(held) == (
        "not admissible: targets not met or not measured: none; "
        "legs not passed: graph (fail), concurrency (withheld); "
        "memory authorities not proved: none; run verdict: fail; restore drill: passed"
    )
    admitted = {**block, "admissible": True}
    assert dsc.admission_line(admitted) == "admit: set capacity_class to 10m through settings.set"


class _Log:
    """A query log over every replica: each statement's `(log comment, CPU ms)` in
    `statements`; the op's reads answer `reads`."""

    def __init__(
        self, statements: list[tuple[str, float]], reads: tuple[int, ...] = (0,) * 6
    ) -> None:
        self.statements, self.reads = statements, reads
        self.commands: list[str] = []
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)

    def query(self, sql: str, parameters: dict[str, Any]) -> _Result:
        self.sent.append((sql, parameters))
        if "GROUP BY log_comment" in sql:
            return _Result(list(self.statements))
        return _Result([self.reads])


def _calls(ids: list[str | None], tag: str = "class-w", started: float = 1.0) -> dsc.Sent[None]:
    """A stream of calls answered under `ids` (None: the call failed)."""
    got: dsc.Sent[None] = dsc.Sent.unsent(len(ids), tag)
    got.request_ids, got.started, got.ended = ids, started, started + 1.0
    return got


def test_the_conflict_bar_judges_a_writes_cpu_at_p95() -> None:
    writes = _calls([f"class-w-{i}" for i in range(10)])
    # Each write's statements take 100 ms, and the last write's a second one of 200 ms.
    log = _Log(
        [(f"memory.set class-w-{i}", 100.0) for i in range(10)]
        + [("memory.set class-w-9 conflict", 200.0)],
        # Ten writes' statements took 1.5 CPU-s together: 0.15 a write.
        reads=(40, 0, 0, 0, 1_500_000, 0),
    )
    got = dsc.conflict_row(_run(log), writes)
    assert (got["cpu_s_per_write"], got["cpu_s_p95_per_write"]) == (0.15, 0.3)
    assert got["verdict"] == "unresolved"
    assert got["reason"].startswith("a write's statements together take 0.300 CPU-s at p95")


def test_the_running_page_names_every_target_no_leg_measures() -> None:
    unmeasured = {k for k, read in dsc.SOURCES.items() if read is dsc._unmeasured}
    page = (ROOT / "docs" / "benchmarks" / "running.md").read_text()
    listed = page.split("reads them as unmeasured):", 1)[1].split("So no class run", 1)[0]
    assert set(re.findall(r"`(\w+)`", listed)) == unmeasured
    assert len(unmeasured) == 6


def test_a_calls_cpu_is_the_sum_of_its_statements_on_every_replica_at_p95() -> None:
    log = _Log(
        [
            ("knowledge.search class-x-0", 400.0),
            ("knowledge.search class-x-0 a1b2", 412.3456),
            ("knowledge.search class-x-1", 100.0),
            # A call that failed: the bench has no answer of it to measure.
            ("knowledge.search class-x-2", 9_999.0),
        ]
    )
    run = _run(log)
    run.cluster = "c"
    got = _calls(["class-x-0", "class-x-1", None], tag="class-x", started=10.0)
    assert dsc.call_cpu_p95(run, "knowledge.search", got) == 812.35
    assert log.commands == ["SYSTEM FLUSH LOGS ON CLUSTER 'c' query_log"]
    ((sql, params),) = log.sent
    assert "FROM clusterAllReplicas('c', system.query_log)" in sql
    assert params == {"c": "knowledge.search class-x-", "a": 10_000_000, "s": 10}


@pytest.mark.parametrize("read", [dsc.graph_limits, dsc.concurrent_reads])
def test_a_window_read_bounds_the_query_logs_sort_key(read: Callable[..., Any]) -> None:
    log = _Log([], reads=("SELECT 1", 3))
    read(_run(log), 10.5, 20.25)
    ((sql, params),) = log.sent
    assert f"{dsc.LOGGED_SINCE} AND {dsc.LOGGED_UNTIL}" in sql
    # The seconds cover the window: its last second is read whole.
    assert (params["s"], params["u"], params["a"], params["b"]) == (10, 21, 10_500_000, 20_250_000)


def test_a_stream_the_query_log_holds_no_call_of_measures_nothing() -> None:
    log = _Log([])
    writes = _calls([f"class-w-{i}" for i in range(10)])
    assert dsc.call_cpu_p95(_run(log), "memory.set", writes) is None
    got = dsc.conflict_row(_run(log), writes)
    assert got["verdict"] == "withheld" and got["cpu_s_p95_per_write"] is None
    assert got["reason"] == "the query log holds no statement of the writes"
    # Neither the conflict p95 nor a graph cell's reads as a measurement of 0.
    legs = _passing_legs()
    legs["scoped"]["memory"]["conflict"] = got
    legs["graph"]["documents"]["cells"][1]["cpu_ms_p95"] = None
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs}, DRILL, "pass", BOTH)
    got_targets = {t["key"]: (t["measured"], t["met"]) for t in block["targets"]}
    assert got_targets["memory_conflict_cpu_s"] == (None, False)
    assert got_targets["vector_warm_cpu_s"] == (None, False)
