"""bench/documents_scale_class.py: admission, the report header and the spend cap, the
selection rules of each leg, the settings plan and its apply, the scratch tables and
the scope loaders. No server, no store, no spend: ClickHouse is a recording fake and the
settings op an `httpx.MockTransport`."""

from __future__ import annotations

import argparse
import asyncio
import calendar
import json
import re
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import documents_scale as ds
from bench import documents_scale_class as dsc
from bench import documents_scale_corpus as cf
from bench import documents_scale_load as dsl
from server.core import capacity_class
from server.core.vectors.index.classes import VECTOR_CLASSES, VECTOR_COLUMNS, Excluded, columns_of
from server.core.vectors.search_settings import shortlist_multiplier_at
from server.settings import Settings, settings
from server.settings._live import is_live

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
        if "quantileExact" in sql:
            return _Result([(0, float("nan"))])
        return _Result([(self.count,)])


FLOOR = settings.vector_search_quantized_min_shortlist


def _run(ch: Any = None, cls: capacity_class.Admitted = "10m", cap: float = 10.0) -> dsc.ClassRun:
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
    run.settings = {dsc.SHORTLIST_FLOOR: {"name": dsc.SHORTLIST_FLOOR, "value": FLOOR}}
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


def _passing_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[list[str], Path]:
    """A 10m admission run whose every leg passes, with no server or store: the arguments
    `main` takes, and the legs run so far."""
    ran: list[str] = []

    def passes(leg: str) -> Any:
        def run(_r: dsc.ClassRun, put: dsc.Put) -> None:
            ran.append(leg)
            put("row", dsc.row("pass", "measured"))

        return run

    for leg in dsc.LEGS:
        monkeypatch.setitem(dsc.RUNNERS, leg, passes(leg))
    _every_target_met(monkeypatch)
    monkeypatch.setattr(dsc, "_env", lambda _path: {})
    monkeypatch.setattr(dsc, "ch_client", lambda _env: _Ch())
    monkeypatch.setattr(dsc, "stage_corpus", lambda *_a: None)
    monkeypatch.setattr(dsc, "attach_mix", lambda *_a: None)
    monkeypatch.setattr(dsc.ClassRun, "read_settings", lambda _self: None)
    monkeypatch.setattr(dsc, "reads_loaded_store", lambda _run: None)
    monkeypatch.setattr(dsc.dsl, "read_tokens", lambda _path: {"admin": "a", "bot": "b"})
    monkeypatch.setattr(dsc.ds, "free_server", lambda *_a: {"build": "abc"})
    monkeypatch.setattr(dsc.ds, "auth_on", lambda _url: True)
    monkeypatch.setattr(dsc.ds, "own_document_stores", lambda _ch: None)
    return ran, tmp_path / "class-10m.json"


def _admission_argv(out: Path) -> list[str]:
    return _argv("--admission", "--dim", str(LISTED.dims), "--out", str(out), corpus=LISTED.name)


def test_a_10m_run_whose_every_leg_passes_exits_0_and_prints_its_admission(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ran, out = _passing_run(monkeypatch, tmp_path)
    # The scan comparison runs at 100m only: a 10m run leaves it out of its verdict.
    assert dsc.main(_admission_argv(out)) == 0
    assert ran == list(dsc.class_legs("10m"))
    printed = capsys.readouterr().out.splitlines()
    assert printed[-2:] == [
        "admit: set capacity_class to 10m through settings.set",
        f"class run 10m: pass; wrote {out}",
    ]
    report = json.loads(out.read_text())
    assert report["verdict"] == "pass" and report["admission"]["admissible"] is True


def test_an_admission_run_whose_rows_pass_and_a_target_is_not_met_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ran, out = _passing_run(monkeypatch, tmp_path)
    monkeypatch.setitem(dsc.SOURCES, "recall_at_10", lambda _legs: 0.9)
    assert dsc.main(_admission_argv(out)) == 3
    printed = capsys.readouterr().out.splitlines()
    assert printed[-2].startswith("not admissible: targets not met or not measured: recall_at_10;")
    report = json.loads(out.read_text())
    assert report["verdict"] == "pass" and report["admission"]["admissible"] is False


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


def test_a_run_that_does_not_admit_marks_every_row_not_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    monkeypatch.setitem(
        dsc.RUNNERS, "graph", lambda r, put: put("documents", dsc.row("pass", "measured"))
    )
    dsc.run_legs(run, ["graph"], admitted=False)
    assert run.result["legs"]["graph"]["documents"]["reason"] == f"measured; {dsc.NOT_EVIDENCE}"


def test_a_leg_the_server_lacks_is_withheld_naming_what_is_missing() -> None:
    run = _run()
    assert dsc.run_legs(run, ["ivf", "concurrency"], admitted=True) == "withheld"
    legs = run.result["legs"]
    assert legs["ivf"]["leg"]["reason"] == f"not built: {dsc.NO_IVF}"
    assert legs["concurrency"]["leg"]["reason"] == (
        f"not built: the server has no setting {dsc.CONCURRENT_SETTING}"
    )


def test_every_leg_has_a_runner() -> None:
    assert tuple(dsc.RUNNERS) == dsc.LEGS
    assert dsc.MIXED <= set(dsc.LEGS)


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


@pytest.mark.parametrize("cls", ["memory", "documents"])
def test_a_class_with_no_passing_cell_plans_its_default_method_exact(cls: Any) -> None:
    out, measured = dsc.grid_outcome(cls, [_cell(10, 1.0, (0.5,) * 10)], "rabitq")
    assert out["verdict"] == "fail"
    assert measured == [dsc.Measured(f"vector_method_default_{cls}", "exact", "codes-grid")]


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
    assert dsc.grid_multipliers(90) == {9.05: (3, 5), 10: (10,), 30: (30,), 100: (100,)}
    assert list(dsc.grid_multipliers(10).values()) == [(m,) for m in dsc.GRID_MULTIPLIERS]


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

    def ranked(_ch: Any, sql: str, *_a: Any) -> dict[str, float]:
        if "vector_search_use_quantized_codes = 0" in sql:
            exact.append(sql)
        return {"a": 0.1}

    monkeypatch.setattr(dsc, "codec_of", lambda *_a: "rabitq")
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n: f"class-{cls}-{n}")
    monkeypatch.setattr(dsc, "ranked", ranked)
    monkeypatch.setattr(dsc, "statement_stats", lambda *_a: {})
    out = dsc.grid_class(run, "memory")
    assert out["verdict"] == "pass"
    assert len(exact) == len(PROBES)
    assert all("FROM loom.memory_embeddings" in sql for sql in exact)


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


def _mix_report(*, rate: str = "pass") -> dict[str, Any]:
    """A load mix's report whose link, facet and live entries were not built."""
    left_out = ("links.depth1", "facet.counts", "live.query")
    entries = {
        name: {"name": name, "verdict": "withheld", "reason": "not built"} for name in left_out
    }
    entries["search.semantic"] = {"name": "search.semantic", "verdict": "pass", "reason": "ok"}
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
    rungs = dsc.ladder_rungs(run, "memory", 10.0)
    assert isinstance(rungs, list)
    assert [r.rows for r in rungs] == dsc.ladder(run.size, "memory")
    assert all("vector_search_use_quantized_codes = 1" in sql for sql in sent)


def test_the_ladder_ends_at_the_first_rung_past_both_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Past 250 ms and 500 ms of CPU from 500,000 rows on.
    run, sent = _ladder(monkeypatch, lambda n: (n / 1000, n / 500))
    rungs = dsc.ladder_rungs(run, "memory", None)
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
    rungs = dsc.ladder_rungs(run, "memory", None)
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
    statements = [
        "SELECT k FROM loom.chunk_vectors ORDER BY d LIMIT 1000",
        "SELECT k FROM (SELECT k FROM loom.chunk_vectors LIMIT 5) ORDER BY d LIMIT 4000",
    ]
    assert dsc.limits_over(statements, 1000) == [4000]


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


def test_the_date_filters_keep_their_share_of_the_dated_span() -> None:
    for share in dsc.FILTER_SHARES:
        since = dsc.FILTERS[f"date {share:g}"]["since"]
        at = calendar.timegm(time.strptime(since, "%Y-%m-%dT%H:%M:%SZ"))
        assert abs((ds.BASE_TS - at) - share * ds.DATED_SPAN_S) <= 1


def test_the_comparison_with_the_scan_runs_at_class_100m_only() -> None:
    assert dsc.class_legs("10m") == tuple(leg for leg in dsc.LEGS if leg != "ivf-vs-scan")
    assert dsc.class_legs("100m") == dsc.LEGS
    with pytest.raises(dsc.NotBuilt, match="no probe-list"):
        dsc.ivf_vs_scan(_run(cls="100m"), {}.__setitem__)


# --- statements ---------------------------------------------------------------------------


def test_a_vector_statement_orders_by_the_bare_distance_with_the_codes_settings() -> None:
    sql = dsc.base_sql("memory", codes=True, multiplier=9.05, comment="bench.class.t")
    assert "FROM loom.memory_embeddings" in sql
    assert "ORDER BY distance ASC LIMIT 10" in sql
    assert sql.endswith(
        "SETTINGS vector_search_use_quantized_codes = 1, "
        "vector_search_index_fetch_multiplier = 9.05, log_comment = 'bench.class.t'"
    )
    exact = dsc.base_sql("memory", codes=False, multiplier=9.05, comment="x")
    assert "vector_search_use_quantized_codes = 0, log_comment" in exact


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


def test_every_setting_the_run_writes_is_live() -> None:
    names = [
        *(f"vector_codes_first_multiplier_{c}" for c in VECTOR_CLASSES),
        *(f"vector_method_default_{c}" for c in VECTOR_CLASSES),
        *(
            dsc.THRESHOLD_SETTINGS[scan].format(c)
            for scan in ("codes", "exact")
            for c in VECTOR_CLASSES
        ),
        "vector_hnsw_ef_search",
        "vector_hnsw_rescore_multiplier",
        "vector_index_part_budget",
        "knowledge_vector_index_min_chunks",
        "vector_filter_postfilter_min_share",
        "vector_filter_fetch_multiplier",
    ]
    planned = dsc.plan([dsc.Measured(n, 1, "leg") for n in names])
    assert [m.name for m in planned] == names


def test_the_plan_keeps_one_value_per_setting_with_its_current_value() -> None:
    planned = dsc.plan(
        [
            dsc.Measured("vector_hnsw_ef_search", 64, "graph"),
            dsc.Measured("vector_hnsw_ef_search", 128, "graph"),
        ],
        {"vector_hnsw_ef_search": 256},
    )
    assert planned == [dsc.Measured("vector_hnsw_ef_search", 128, "graph", 256)]
    assert "vector_hnsw_ef_search | 256 | 128 | graph" in dsc.plan_table(planned)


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


def test_the_scope_loaders_cover_every_vector_class_by_its_base_column() -> None:
    classes = {c for c in VECTOR_COLUMNS.values() if not isinstance(c, Excluded)}
    assert classes == set(cf.SCOPE_LOADERS) == set(VECTOR_CLASSES)
    for cls, loader in cf.SCOPE_LOADERS.items():
        assert (loader.table, loader.column) == columns_of(cls)[0]  # type: ignore[arg-type]


@pytest.mark.parametrize("cls", sorted(cf.SCOPE_LOADERS))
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


def test_a_graph_no_worker_builds_is_withheld_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/admin/workers.status":
            return httpx.Response(200, json={"workers": {dsc.GRAPH_BUILDER: {"state": "stalled"}}})
        if path == "/v1/knowledge.vector_search_status":
            return httpx.Response(200, json={"state": "building", "serving": False})
        return httpx.Response(200, json={"refusal": "", "state": "building"})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        dsc.ClassRun,
        "http",
        lambda self: httpx.Client(base_url="http://bench", transport=transport),
    )
    monkeypatch.setattr(time, "sleep", lambda _s: pytest.fail("waited for no worker"))
    with pytest.raises(dsc.NotBuilt, match=f"the {dsc.GRAPH_BUILDER} worker is stalled"):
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
    assert loaded == [("ns", 10_000, {"largest": 1_000, "corpus": LISTED})]


# --- searches through the server ----------------------------------------------------------


def _answer(methods: list[str], skipped: list[str] | None = None) -> dict[str, Any]:
    skips = [{"namespace": "ns", "reason": r} for r in skipped or []]
    return {"results": HITS, "vector_methods": methods, "vector_index_skipped": skips}


def test_a_search_the_graph_did_not_rank_is_counted_by_why() -> None:
    got = dsc.Searched(
        [{}] * 5,
        [1.0] * 5,
        [
            dsc.Ranked.of(_answer(["hnsw"])),
            dsc.Ranked.of(_answer(["brute_force"])),
            dsc.Ranked.of(_answer(["brute_force"], ["unverified"])),
            dsc.Ranked.of(_answer(["brute_force"], ["filtered"])),
            None,  # failed: counted in `failed`
        ],
        {"503": 1},
        {},
        0.0,
        1.0,
    )
    assert got.off_graph() == {"ranked by brute_force": 1, "unverified": 1, "filtered": 1}
    # A filter that keeps too few of the graph's rows reads the scan, as asked.
    assert got.off_graph(allowed=(dsc.FILTERED,)) == {"ranked by brute_force": 1, "unverified": 1}
    assert dsc.off_graph_says({}) == ""
    assert dsc.off_graph_says({"cold": 2, "merging": 1}) == (
        "the graph did not rank 3 searches (cold 2, merging 1)"
    )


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
    return _serve(monkeypatch, handle)


def test_a_graph_cell_the_scan_answered_withholds_the_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _graph_server(monkeypatch, _answer(["brute_force"]))
    run = _sweep_run(("vector_hnsw_ef_search", "vector_hnsw_rescore_multiplier"))
    run._queries = PROBES
    out = dsc.graph_sweep(run, "class-documents-3000000")
    # Full recall at the first cell, but measured on the scan: nothing is stored.
    assert out["verdict"] == "withheld"
    assert out["reason"] == (
        "at ef 64 and multiplier 4, the graph did not rank 3 searches (ranked by brute_force 3)"
    )
    assert len(out["cells"]) == 1 and run.measured == []


def test_a_graph_cell_the_graph_answered_is_chosen(monkeypatch: pytest.MonkeyPatch) -> None:
    _graph_server(monkeypatch, _answer(["hnsw"]))
    run = _sweep_run(("vector_hnsw_ef_search", "vector_hnsw_rescore_multiplier"))
    run._queries = PROBES
    out = dsc.graph_sweep(run, "class-documents-3000000")
    assert out["verdict"] == "pass" and out["reason"] == "ef 64 at multiplier 4"
    assert [(m.name, m.value) for m in run.measured] == [
        ("vector_hnsw_ef_search", 64),
        ("vector_hnsw_rescore_multiplier", 4),
    ]


def test_the_filter_sweep_stops_at_its_first_withheld_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each cell runs beside the load mix, which spends: a cell that is no evidence ends
    # the leg there.
    names = ("vector_filter_postfilter_min_share", "vector_filter_fetch_multiplier")
    sent = _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json={}))
    monkeypatch.setattr(dsc, "set_method", lambda *_a: {})
    monkeypatch.setattr(dsc, "exact_hits", lambda *_a, **_k: [])
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n: f"class-{cls}-{n}")
    measured: list[tuple[Any, ...]] = []

    def cell(*args: Any) -> dict[str, Any]:
        measured.append(args)
        mix = dsc.row("withheld", "short of its rate")
        return {"filters": {}, "cpu_ms": 1.0, "over_ceiling": [], "mix": mix, "off_graph": ""}

    monkeypatch.setattr(dsc, "filter_cell", cell)
    run = _sweep_run((*names, "vector_index_candidate_ceiling"))
    run._queries = PROBES
    rows: dict[str, Any] = {}
    dsc.metadata_filter(run, rows.__setitem__)
    assert len(measured) == 1 and run.measured == []
    assert rows["documents"]["verdict"] == "withheld"
    assert rows["documents"]["reason"] == (
        "at share 0.1 and multiplier 5, the load mix was withheld: short of its rate"
    )
    # Both settings are put back.
    assert [body for _p, body in sent[2:]] == [
        {"name": names[0], "expected": 0.1, "value": 8},
        {"name": names[1], "expected": 5, "value": 8},
    ]


def test_a_min_chunks_rung_the_graph_did_not_rank_withholds_the_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _graph_server(monkeypatch, _answer(["brute_force"], ["cold"]))
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda self, cls, n: f"class-{cls}-{n}")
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
    assert wrote["failed"] == {"ConnectError": 1, "503": 1}


def test_the_scan_is_set_with_no_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dry run's refusal is the one a graph would be refused with.
    sent = _serve(monkeypatch, lambda _p, _b: httpx.Response(200, json={"refusal": "over budget"}))
    dsc.set_method(_run(), "ns", dsc.SCAN)
    assert sent == [
        ("/v1/knowledge.vector_search_set", {"org": ds.ORG, "namespace": "ns", "method": dsc.SCAN})
    ]
    with pytest.raises(dsc.NotBuilt, match="hnsw on ns: over budget"):
        dsc.set_method(_run(), "ns", "hnsw")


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


# --- the admission block ------------------------------------------------------------------


def _passing_legs() -> dict[str, Any]:
    """A run whose every leg passed, with the figures the admission block reads. The graph
    leg holds rows `graph` writes, its other classes' rows passed as a build that sets
    those scopes' methods would write them."""
    legs: dict[str, Any] = {leg: {"row": dsc.row("pass", "")} for leg in dsc.LEGS}
    chosen = {"recall_mean": 0.97, "p95_ms": 120.0, "cpu_ms": 300.0, "cpu_ms_p95": 900.0}
    legs["graph"] = {
        "loaded_bytes.i8.3000000.1": dsc.row("pass", ""),
        "documents": dsc.row("pass", "", chosen=chosen),
        **{cls: dsc.row("pass", "") for cls in VECTOR_CLASSES[1:]},
        "quantization": dsc.row("pass", ""),
    }
    legs["metadata-filter"]["documents"] = {
        "verdict": "pass",
        "reason": "",
        "chosen": {"filters": {f: {"p95_ms": 400.0 + i} for i, f in enumerate(dsc.FILTERS)}},
    }
    for i, cls in enumerate(("memory", "code", "conversations", "entities", "tracker", "other")):
        legs["scoped"][cls] = {
            "verdict": "pass",
            "reason": "",
            "p95_ms": 100.0 + i,
            "cpu_ms_p95": 200.0,
        }
    legs["scoped"]["memory"]["conflict"] = {"cpu_s_per_write": 0.15, "cpu_s_p95_per_write": 0.3}
    return legs


def test_every_published_target_has_a_source() -> None:
    assert list(dsc.SOURCES) == [s.key for s in capacity_class.SLOS]


def test_the_class_sizes_are_the_published_bounds() -> None:
    assert dsc.CAPACITY_CLASSES == ("10m", "100m")
    for cls in dsc.CAPACITY_CLASSES:
        b = capacity_class.BOUNDS[cls]
        assert dsc.CLASS_SIZES[cls] == dsc.ClassSize(b.vectors, b.largest_collection, b.namespaces)


def test_the_admission_block_reads_each_target_from_its_leg_row() -> None:
    block = dsc.admission({"class": "10m", "shape": "reference", "legs": _passing_legs()})
    got = {t["key"]: (t["measured"], t["met"]) for t in block["targets"]}
    assert got["recall_at_10"] == (0.97, True)
    assert got["vector_warm_p95_ms"] == (120.0, True)
    # The CPU of a call at p95, not the mean of the calls.
    assert got["vector_warm_cpu_s"] == (pytest.approx(0.9), True)
    # The slowest filter is the metadata-filtered figure.
    assert got["metadata_filtered_p95_ms"] == (400.0 + len(dsc.FILTERS) - 1, True)
    assert got["memory_cpu_s"] == (pytest.approx(0.2), True)
    # A write's CPU at p95 over its bound: measured, not met, though the mean is under it.
    assert got["memory_conflict_cpu_s"] == (0.3, False)
    # The slowest of entities, tracker and other.
    assert got["other_vector_p95_ms"] == (105.0, True)
    # No leg of this harness measures it.
    assert got["knowledge_p95_ms"] == (None, False)
    # The scan comparison runs at 100m only: a 10m block leaves it out.
    assert block["legs"] == dict.fromkeys((leg for leg in dsc.LEGS if leg != "ivf-vs-scan"), "pass")
    assert block["admissible"] is False
    assert {k: block[k] for k in ("class", "shape")} == {"class": "10m", "shape": "reference"}


def _every_target_met(monkeypatch: pytest.MonkeyPatch) -> None:
    met = {s.key: (lambda _legs, t=s.target: t) for s in capacity_class.SLOS}
    monkeypatch.setattr(dsc, "SOURCES", met)


def test_admission_needs_every_leg_of_the_class_passed_and_every_target_met(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _every_target_met(monkeypatch)
    legs = _passing_legs()
    for cls in dsc.CAPACITY_CLASSES:
        assert dsc.admission({"class": cls, "shape": "s", "legs": legs})["admissible"] is True
    # The row a 100m run's scan comparison withholds keeps that class out; a 10m block
    # leaves the leg out, as a 10m run does not run it.
    withheld = {"verdict": "withheld", "reason": "not replayed"}
    legs["ivf-vs-scan"] = {"without_prefix": withheld}
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs})
    assert "ivf-vs-scan" not in block["legs"] and block["admissible"] is True
    block = dsc.admission({"class": "100m", "shape": "s", "legs": legs})
    assert block["legs"]["ivf-vs-scan"] == "withheld" and block["admissible"] is False
    # Any other leg withheld keeps either class out.
    legs["concurrency"]["row"] = {"verdict": "withheld", "reason": "not built"}
    for cls in dsc.CAPACITY_CLASSES:
        block = dsc.admission({"class": cls, "shape": "s", "legs": legs})
        assert block["legs"]["concurrency"] == "withheld" and block["admissible"] is False
    # A leg the run never reached reads withheld.
    del legs["concurrency"]
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs})
    assert block["legs"]["concurrency"] == "withheld" and block["admissible"] is False


def test_the_graph_leg_this_build_writes_keeps_either_class_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passing = _passing_legs()
    monkeypatch.setattr(dsc.ClassRun, "scope", lambda _self, _cls, _rows: "ns")
    monkeypatch.setattr(dsc, "loaded_bytes_row", lambda *_a: dsc.row("pass", ""))
    monkeypatch.setattr(dsc, "graph_sweep", lambda _run, _ns: passing["graph"]["documents"])
    monkeypatch.setattr(dsc, "declared_quantizations", lambda _run: dsc.row("pass", ""))
    rows: dict[str, Any] = {}
    dsc.graph(_run(), rows.__setitem__)
    assert set(passing["graph"]) <= set(rows)
    # No op sets another class's scope's method, so each of those rows is withheld.
    assert {c: rows[c]["verdict"] for c in VECTOR_CLASSES[1:]} == dict.fromkeys(
        VECTOR_CLASSES[1:], "withheld"
    )
    _every_target_met(monkeypatch)
    for cls in dsc.CAPACITY_CLASSES:
        block = dsc.admission({"class": cls, "shape": "full", "legs": {**passing, "graph": rows}})
        assert block["legs"]["graph"] == "withheld" and block["admissible"] is False


def test_a_run_says_what_keeps_it_from_admitting_its_class() -> None:
    block = dsc.admission({"class": "10m", "shape": "s", "legs": _passing_legs()})
    block["legs"] = {**block["legs"], "graph": "fail", "concurrency": "withheld"}
    line = dsc.admission_line(block)
    assert line.startswith("not admissible: targets not met or not measured: knowledge_p95_ms, ")
    assert "memory_conflict_cpu_s" in line
    assert line.endswith("; legs not passed: graph (fail), concurrency (withheld)")
    # Every target met: the legs alone keep the class from being admitted.
    held = {**block, "targets": [{**t, "met": True} for t in block["targets"]]}
    assert dsc.admission_line(held) == (
        "not admissible: targets not met or not measured: none; "
        "legs not passed: graph (fail), concurrency (withheld)"
    )
    admitted = {**block, "admissible": True}
    assert dsc.admission_line(admitted) == "admit: set capacity_class to 10m through settings.set"


def test_the_conflict_bar_judges_a_writes_cpu_at_p95() -> None:
    class _Ch:
        def query(self, sql: str, parameters: dict[str, Any]) -> _Result:
            if "quantileExact" in sql:
                return _Result([(10, 300.0)])
            # Ten writes' statements took 1.5 CPU-s together: 0.15 a write.
            return _Result([(40, 0, 0, 0, 1_500_000)])

    writes = {"writes": 10, "failed": {}, "started": 1.0, "ended": 2.0}
    got = dsc.conflict_row(_run(_Ch()), writes)
    assert (got["cpu_s_per_write"], got["cpu_s_p95_per_write"]) == (0.15, 0.3)
    assert got["verdict"] == "unresolved"
    assert got["reason"].startswith("a write's statements together take 0.300 CPU-s at p95")


def test_the_running_page_names_every_target_no_leg_measures() -> None:
    unmeasured = {k for k, read in dsc.SOURCES.items() if read is dsc._unmeasured}
    page = (ROOT / "docs" / "benchmarks" / "running.md").read_text()
    listed = page.split("reads them as unmeasured):", 1)[1].split("So no class run", 1)[0]
    assert set(re.findall(r"`(\w+)`", listed)) == unmeasured
    assert len(unmeasured) == 16


def test_a_calls_cpu_is_the_sum_of_its_statements_at_p95() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    class _Ch:
        def query(self, sql: str, parameters: dict[str, Any]) -> Any:
            sent.append((sql, parameters))
            return _Result([(3, 812.3456)])

    assert dsc.call_cpu_p95(_Ch(), "knowledge.search", 10.0, 12.5) == 812.35
    ((sql, params),) = sent
    assert "splitByChar(' ', log_comment)[2] AS call" in sql and "GROUP BY call" in sql
    assert params == {"op": "knowledge.search ", "a": 10_000_000, "b": 12_500_000}


def test_a_window_the_query_log_holds_no_call_of_measures_nothing() -> None:
    class _Ch:
        def query(self, sql: str, parameters: dict[str, Any]) -> _Result:
            if "quantileExact" in sql:
                # No call's statements in the window: the quantile of nothing.
                return _Result([(0, float("nan"))])
            return _Result([(0, 0, 0, 0, 0)])

    assert dsc.call_cpu_p95(_Ch(), "memory.set", 1.0, 2.0) is None
    writes = {"writes": 10, "failed": {}, "started": 1.0, "ended": 2.0}
    got = dsc.conflict_row(_run(_Ch()), writes)
    assert got["verdict"] == "withheld" and got["cpu_s_p95_per_write"] is None
    assert got["reason"] == "the query log holds no statement of the writes"
    # Neither the conflict p95 nor a graph cell's reads as a measurement of 0.
    legs = _passing_legs()
    legs["scoped"]["memory"]["conflict"] = got
    legs["graph"]["documents"]["chosen"]["cpu_ms_p95"] = None
    block = dsc.admission({"class": "10m", "shape": "s", "legs": legs})
    got_targets = {t["key"]: (t["measured"], t["met"]) for t in block["targets"]}
    assert got_targets["memory_conflict_cpu_s"] == (None, False)
    assert got_targets["vector_warm_cpu_s"] == (None, False)
