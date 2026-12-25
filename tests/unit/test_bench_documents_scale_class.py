"""bench/documents_scale_class.py: admission, the report header and the spend cap, the
selection rules of each leg, the settings plan and its apply, the scratch tables and
the scope loaders. No server, no store, no spend: ClickHouse is a recording fake and the
settings op an `httpx.MockTransport`."""

from __future__ import annotations

import argparse
import calendar
import json
import re
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from bench import documents_scale as ds
from bench import documents_scale_class as dsc
from bench import documents_scale_corpus as cf
from server.core import capacity_class
from server.core.vectors.index.classes import VECTOR_CLASSES, VECTOR_COLUMNS, Excluded, columns_of
from server.core.vectors.search_settings import shortlist_multiplier
from server.settings import Settings, settings
from server.settings._file import read_settings_file
from server.settings._live import is_live

ROOT = Path(__file__).resolve().parents[2]
LISTED = next(iter(cf.corpora().values()))


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Ch:
    """A ClickHouse client that records every statement. The spend reads `usd` (one
    value a read, the last repeated); a count answers `count`."""

    def __init__(self, usd: list[float] | None = None, count: int = 0) -> None:
        self.usd = list(usd or [0.0])
        self.count = count
        self.commands: list[str] = []
        self.queries: list[str] = []

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)

    def query(self, sql: str, **_kw: Any) -> _Result:
        self.queries.append(sql)
        if "upstream_cost_usd" in sql:
            return _Result([(self.usd.pop(0) if len(self.usd) > 1 else self.usd[0],)])
        return _Result([(self.count,)])


def _run(ch: Any = None, cls: capacity_class.Admitted = "10m", cap: float = 10.0) -> dsc.ClassRun:
    ch = ch or _Ch()
    return dsc.ClassRun(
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
    assert dsc.run_legs(run, ["ivf"], admitted=True) == "withheld"
    assert run.result["legs"]["ivf"]["leg"]["reason"] == (
        f"not built: the server has no setting {dsc.IVF_PROBES_SETTING}"
    )


def test_every_leg_has_a_runner() -> None:
    assert tuple(dsc.RUNNERS) == dsc.LEGS
    assert dsc.MIXED <= set(dsc.LEGS)


# --- the codes grid -----------------------------------------------------------------------


def _cell(m: float, cpu: float, probes: tuple[float, ...], codec: str = "rabitq") -> dsc.GridCell:
    return dsc.GridCell(codec, m, dsc.effective_multiplier(m), dsc.Recall(probes), 10.0, cpu)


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
    assert measured == [dsc.Measured(f"vector_method_default_{cls}", "exact", "live", "codes-grid")]


def test_a_passing_grid_stores_the_multiplier_and_reports_the_codec_fixed() -> None:
    out, measured = dsc.grid_outcome("code", [_cell(10, 1.0, GOOD)], "rabitq")
    assert measured == [
        dsc.Measured("vector_codes_first_multiplier_code", 10, "live", "codes-grid")
    ]
    assert out["codec"].startswith("rabitq (fixed")


def test_a_better_cell_on_another_codec_is_information_only() -> None:
    cells = [_cell(30, 9.0, GOOD), _cell(10, 1.0, GOOD, "turboquant")]
    out, measured = dsc.grid_outcome("tracker", cells, "rabitq")
    assert measured[0].value == 30
    assert out["other_codec"]["codec"] == "turboquant"


@pytest.mark.parametrize("m", dsc.GRID_MULTIPLIERS)
def test_the_effective_multiplier_is_never_under_the_shortlist_floor(m: int) -> None:
    eff = dsc.effective_multiplier(m)
    assert eff == shortlist_multiplier(dsc.TOP_K, m) and eff >= min(m, 1000)
    assert eff * dsc.TOP_K >= settings.vector_search_quantized_min_shortlist


def test_recall_counts_tied_neighbours() -> None:
    exact = [{"a": 0.1, "b": 0.2, "c": 0.3}]
    # `d` ties `c` at the exact list's farthest distance: it takes the place left.
    assert dsc.recall_of([{"a": 0.1, "b": 0.2, "d": 0.3}], exact).probes == (1.0,)
    assert dsc.recall_of([{"a": 0.1, "x": 0.5}], exact).probes == (1 / 3,)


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


def test_the_ladder_stops_at_the_class_largest_scope() -> None:
    size = dsc.CLASS_SIZES["10m"]
    assert dsc.ladder(size, "documents")[-1] == 2_000_000  # the largest collection is 3M
    assert dsc.ladder(dsc.CLASS_SIZES["100m"], "documents") == list(dsc.LADDER)
    assert dsc.ladder(size, "memory") == [50_000, 200_000, 500_000, 1_000_000, 2_000_000]
    assert dsc.largest_scope(size, "conversations") == 1_000_000


# --- the part budget, concurrency, filters, the comparison -------------------------------


def test_the_part_budget_is_the_most_parts_within_both_bounds() -> None:
    timings = [
        dsc.PartTiming(500, 5.0, 1.0),
        dsc.PartTiming(1_000, 12.0, 3.0),
        dsc.PartTiming(2_500, 24.0, 70.0),
        dsc.PartTiming(5_000, 40.0, 9.0),
    ]
    assert dsc.choose_part_budget(timings) == 1_000
    assert dsc.choose_part_budget([dsc.PartTiming(500, 30.0, 1.0)]) is None


def test_the_concurrent_read_default_is_kept_only_where_faster() -> None:
    assert dsc.keeps_concurrent_default(80.0, 100.0)
    assert not dsc.keeps_concurrent_default(100.0, 100.0)
    assert not dsc.keeps_concurrent_default(120.0, 100.0)


def test_a_statement_without_the_concurrent_read_setting_fails() -> None:
    assert dsc.statement_setting_misses(["1024", "1024"], 1024) == []
    assert dsc.statement_setting_misses(["1024", None], 1024) == [
        f"1 statements carry no {dsc.CONCURRENT_STATEMENT}"
    ]
    assert dsc.statement_setting_misses(["0"], 1024)
    assert dsc.statement_setting_misses([], 1024) == ["no statement was read"]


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
        dsc.plan([dsc.Measured("vector_no_such_setting", 1, "live", "graph")])


def test_the_plan_refuses_a_field_that_is_not_live_as_live() -> None:
    restart = next(
        n for n, f in Settings.model_fields.items() if n.startswith("vector_") and not is_live(f)
    )
    with pytest.raises(dsc.PlanRefused, match="not LIVE"):
        dsc.plan([dsc.Measured(restart, 1, "live", "graph")])
    assert dsc.plan([dsc.Measured(restart, 1, "restart", "graph")])[0].kind == "restart"


def test_every_setting_the_run_writes_live_is_live() -> None:
    names = [
        *(f"vector_codes_first_multiplier_{c}" for c in VECTOR_CLASSES),
        *(f"vector_method_default_{c}" for c in VECTOR_CLASSES),
        *(f"vector_method_threshold_{c}" for c in VECTOR_CLASSES),
        "vector_hnsw_ef_search",
        "vector_hnsw_rescore_multiplier",
        "vector_index_part_budget",
        "knowledge_vector_index_min_chunks",
        "vector_filter_postfilter_min_share",
        "vector_filter_fetch_multiplier",
    ]
    planned = dsc.plan([dsc.Measured(n, 1, "live", "leg") for n in names])
    assert [m.name for m in planned] == names


def test_the_plan_keeps_one_value_per_setting_with_its_current_value() -> None:
    planned = dsc.plan(
        [
            dsc.Measured("vector_hnsw_ef_search", 64, "live", "graph"),
            dsc.Measured("vector_hnsw_ef_search", 128, "live", "graph"),
        ],
        {"vector_hnsw_ef_search": 256},
    )
    assert planned == [dsc.Measured("vector_hnsw_ef_search", 128, "live", "graph", 256)]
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


def test_apply_sets_each_live_value_with_the_value_in_force_as_expected(tmp_path: Path) -> None:
    http, sent = _settings_server({})
    planned = [dsc.Measured("vector_hnsw_ef_search", 128, "live", "graph", 256)]
    applied = dsc.apply(planned, http, tmp_path / "s.yaml")
    assert sent == [{"name": "vector_hnsw_ef_search", "value": 128, "expected": 256}]
    assert applied[0]["verdict"] == "pass"
    assert applied[0]["history"] == [{"name": "vector_hnsw_ef_search", "actor": "a"}]


def test_a_value_changed_during_the_run_is_withheld_and_the_apply_goes_on() -> None:
    http, sent = _settings_server({"vector_hnsw_ef_search": 409})
    planned = [
        dsc.Measured("vector_hnsw_ef_search", 128, "live", "graph", 256),
        dsc.Measured("vector_index_part_budget", 1000, "live", "part-budget", 2500),
    ]
    applied = dsc.apply(planned, http, None)
    assert [a["verdict"] for a in applied] == ["withheld", "pass"]
    assert applied[0]["reason"] == "changed during the run"
    assert len(sent) == 2


def test_a_refused_value_fails_and_stops_the_apply() -> None:
    http, sent = _settings_server({"vector_hnsw_ef_search": 422})
    planned = [
        dsc.Measured("vector_hnsw_ef_search", 128, "live", "graph", 256),
        dsc.Measured("vector_index_part_budget", 1000, "live", "part-budget", 2500),
    ]
    applied = dsc.apply(planned, http, None)
    assert (
        applied[0]["verdict"] == "fail" and "refused vector_hnsw_ef_search" in applied[0]["reason"]
    )
    assert applied[1]["verdict"] == "withheld" and "stopped at" in applied[1]["reason"]
    assert len(sent) == 1


def test_restart_values_go_to_the_settings_file_and_render_values_are_reported(
    tmp_path: Path,
) -> None:
    http, sent = _settings_server({})
    path = tmp_path / "class-settings.yaml"
    planned = [
        dsc.Measured("vector_search_quantized_codes", False, "restart", "graph"),
        dsc.Measured("graph quantization", "i8", "render", "graph"),
    ]
    path.write_text("version: 1\nsettings:\n  memory_search_default_mode: rrf\n")
    applied = dsc.apply(planned, http, path)
    assert sent == []
    assert yaml.safe_load(path.read_text()) == {
        "version": 1,
        "settings": {"memory_search_default_mode": "rrf", "vector_search_quantized_codes": False},
    }
    assert read_settings_file(str(path), set(Settings.model_fields)) == {
        "memory_search_default_mode": "rrf",
        "vector_search_quantized_codes": False,
    }
    by_kind = {a["kind"]: a for a in applied}
    assert by_kind["render"]["reason"] == "needs a copy or graph rebuild"
    assert by_kind["restart"]["verdict"] == "pass"


def test_a_settings_file_the_server_would_refuse_is_left_and_fails_the_row(
    tmp_path: Path,
) -> None:
    http, _sent = _settings_server({})
    path = tmp_path / "class-settings.yaml"
    path.write_text("version: 2\nsettings: {}\n")
    planned = [dsc.Measured("vector_search_quantized_codes", False, "restart", "graph")]
    got = dsc.apply(planned, http, path)[0]
    assert got["verdict"] == "fail" and "version 2" in got["reason"]
    assert path.read_text() == "version: 2\nsettings: {}\n"


def test_a_restart_value_with_no_settings_file_is_withheld() -> None:
    http, _sent = _settings_server({})
    planned = [dsc.Measured("vector_search_quantized_codes", False, "restart", "graph")]
    assert dsc.apply(planned, http, None)[0]["verdict"] == "withheld"


# --- shared state -------------------------------------------------------------------------


def test_the_cleanup_drops_only_the_tables_the_run_created() -> None:
    ch = _Ch(count=0)
    scratch = dsc.Scratch(ch)
    scratch.create("codes_rabitq_memory", "CREATE TABLE loom_bench.codes_rabitq_memory (x UInt8)")
    scratch.create("parts_probe", "CREATE TABLE loom_bench.parts_probe (x UInt8)")
    ch.commands.clear()
    scratch.drop_all()
    assert ch.commands == [
        "DROP TABLE IF EXISTS loom_bench.parts_probe SYNC",
        "DROP TABLE IF EXISTS loom_bench.codes_rabitq_memory SYNC",
        "DROP DATABASE IF EXISTS loom_bench SYNC",
    ]


def test_the_cleanup_leaves_the_database_holding_tables_of_others() -> None:
    ch = _Ch(count=1)
    scratch = dsc.Scratch(ch)
    scratch.create("parts_probe", "CREATE TABLE loom_bench.parts_probe (x UInt8)")
    ch.commands.clear()
    scratch.drop_all()
    assert ch.commands == ["DROP TABLE IF EXISTS loom_bench.parts_probe SYNC"]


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
    with pytest.raises(SystemExit):  # the fake corpus holds no rows past its count
        cf.load_scope(ch, LISTED, "tracker", ds.ORG, "class-tracker-50000", 50_000, agent="a")
    ch = _Ch()
    counts = iter([0, 60_000, 50_000])
    ch.query = lambda sql, **kw: _Result([(next(counts),)])  # type: ignore[method-assign]
    assert cf.load_scope(ch, LISTED, "tracker", ds.ORG, "ns", 50_000, agent="a") == 50_000
    (insert,) = ch.commands
    assert insert.startswith("INSERT INTO loom.qa_item_embeddings (org, namespace, ")
    assert f"FROM {LISTED.numbered} WHERE r < {{rows:UInt64}}" in insert


def test_a_scope_holding_another_count_stops_the_run() -> None:
    with pytest.raises(SystemExit, match="holds 7 rows"):
        cf.load_scope(_Ch(count=7), LISTED, "memory", ds.ORG, "ns", 50_000, agent="a")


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
