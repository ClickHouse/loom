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
import subprocess
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from clickhouse_connect.driver.exceptions import DatabaseError

from bench import documents_scale as ds
from bench import documents_scale_class as dsc
from bench import documents_scale_corpus as cf
from bench.scale_load import LoopResult, bounded_samples
from server.core.bm25 import MIN_TERM_LEN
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


def _run(ch: Any = None, cls: dsc.ClassName = "10m", cap: float = 10.0) -> dsc.ClassRun:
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
    assert dsc.exit_status(dsc.run_legs(_run(), ["ivf"], admitted=True)) == 3


def test_a_run_in_which_no_row_counts_is_withheld() -> None:
    verdict = dsc.run_legs(_run(cls="10m"), ["ivf-vs-scan"], admitted=True)
    assert verdict == "withheld"
    assert dsc.exit_status(verdict) == 3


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


def test_the_comparison_with_the_scan_is_withheld_at_class_10m() -> None:
    run = _run(cls="10m")
    rows: dict[str, Any] = {}
    dsc.ivf_vs_scan(run, rows.__setitem__)
    assert rows == {"comparison": dsc.row("withheld", "runs at class 100m only", applies=False)}
    assert dsc.ivf_vs_scan_withheld("100m") == ""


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
    got = dsc.lexical_equality(["q", "r"], [pruned, _page()], {0: full, 1: _page("exhaustive")}, [])
    assert got["verdict"] == "pass"
    assert got["tie_past_page"] == ["q"]
    assert got["judged"] == 1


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
    assert "splitByNonAlpha(lowerUTF8(content))" in sql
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
    got = dsc.lexical_equality(texts, pruned, {1: _page("exhaustive")}, [2])
    assert got["verdict"] == "pass"
    assert got["capped_excluded"] == ["common words"]
    assert got["judged"] == 1


def test_an_uncapped_stop_word_query_fails() -> None:
    texts = ["rare words", *dsc.stop_queries(STOPS, 1)]
    pruned = [_page(), _page("pruned")]
    got = dsc.lexical_equality(texts, pruned, {0: _page("exhaustive")}, [1])
    assert got["verdict"] == "fail"
    assert "1 stop-word queries not capped and partial" in got["reason"]
    assert got["stop_words_uncapped"] == [dsc.stop_queries(STOPS, 1)[0]]


def test_a_judged_query_whose_top_differs_fails() -> None:
    pruned = [_page("pruned", "searched", ("a", 3.0), ("b", 2.0))]
    exhaustive = {0: _page("exhaustive", "searched", ("b", 3.0), ("a", 2.0))}
    got = dsc.lexical_equality(["q"], pruned, exhaustive, [])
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
        "fail", "searches failed: {'422': 3}", searches=3, p95_ms=0.0, paths={}, failed={"422": 3}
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
    calls: list[list[str]] = []
    together: threading.Barrier

    def fake(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        together.wait(timeout=5)  # every call of a phase is running at once
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake)
    command = "ops/restart --replica {replica} --drop-cache"
    for _name, targets in phases:
        together = threading.Barrier(len(targets))
        assert dsc.restart(command, targets, 60) == []
    assert calls[0] == ["ops/restart", "--replica", "r1", "--drop-cache"]
    assert sorted(c[2] for c in calls[1:]) == ["r1", "r2", "r3"]


def test_a_hook_that_exits_non_zero_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 3, "", "no such replica\n")

    monkeypatch.setattr(subprocess, "run", fake)
    assert dsc.restart("restart {replica}", ["r9"], 60) == ["r9: exit 3: no such replica"]


def test_a_hook_without_its_replica_or_without_the_other_flag_refuses_the_setup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    together = "--restart-command and --replicas go together"
    assert dsc.hook_refusal("", ()) == ""
    assert dsc.hook_refusal("restart {replica}", ("r1", "r2")) == ""
    assert dsc.hook_refusal("restart {replica}", ()) == together
    assert dsc.hook_refusal("", ("r1",)) == together
    assert "{replica}" in dsc.hook_refusal("restart-all", ("r1", "r2"))
    assert dsc.hook_refusal('restart "{replica}', ("r1",)).startswith(
        "--restart-command does not split as a shell splits it"
    )
    argv = ["--capacity-class", "10m", "--corpus", "random", "--dim", "8"]
    argv += ["--spend-cap-usd", "1", "--tokens", "tokens.json", "--replicas", "r1,r2"]
    assert dsc.main([*argv, "--restart-command", "restart-all"]) == 2
    assert "must hold {replica}" in capsys.readouterr().err


def test_the_graph_legs_withhold_while_no_process_runs_the_index_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert dsc.index_worker_withholds({dsc.INDEX_WORKER: {"state": "healthy"}}) == ""
    missing = dsc.index_worker_withholds({})
    assert missing == "not built: the worker knowledge_vector_index is not registered"
    for state in ("waiting", "stalled", "disabled"):
        why = dsc.index_worker_withholds({dsc.INDEX_WORKER: {"state": state}})
        assert f"(state {state}): run the server's background workers" in why
    monkeypatch.setattr(ds, "registered_workers", lambda _url, _headers=None: {})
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


def _status(*replicas: tuple[bool, str | None, float | None]) -> dict[str, Any]:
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
    before = _status((True, old, None), (True, old, None))
    samples = [
        (since + 5, before),  # the server has not seen the restart yet
        (since + 10, _status((False, old, None), (True, old, None))),
        (since + 15, _status((False, old, None), (True, old, None))),
        (since + 95, _status((True, new, 88.0), (True, old, None))),
    ]
    assert dsc.warmed_up(samples, before, since, restarted=1) == (95, {"r1": 88.0})
    assert dsc.warmed_up(samples, before, since, restarted=2) == (None, {})
    assert dsc.cold_window(samples) == (since + 10, since + 15)
    assert dsc.cold_window(samples[:1]) is None


def test_only_searches_sent_while_the_server_read_the_graph_cold_must_skip_it() -> None:
    methods = {"g": "hnsw", "s": dsc.SCAN}
    got = _sent(
        [
            dsc.VectorRead("hnsw", "", ""),  # sent before the server saw the restart
            dsc.VectorRead("hnsw", "cold", "cold"),
            dsc.VectorRead("hnsw", "", ""),
            dsc.VectorRead("hnsw", "", ""),  # sent after the last cold sample
            dsc.VectorRead(dsc.SCAN, "", ""),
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
    got = _sent([dsc.VectorRead("hnsw", "", "")] * n, sent_at=30.0)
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
        _status((True, None, None)),
    ]

    def status_of(_run: dsc.ClassRun, _ns: str) -> dict[str, Any]:
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(dsc, "status_of", status_of)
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


def test_the_page_cache_share_scales_the_vectors_by_the_hot_rows() -> None:
    assert dsc.hot_namespaces({"a": 70, "b": 20, "c": 10}) == ["a", "b"]
    share = dsc.page_cache_share(64 * 2**30, 1_000, 4_000, host_memory_gb=64)
    assert share == pytest.approx(0.25)
    assert dsc.page_cache_share(64 * 2**30, 1_000, 0, host_memory_gb=64) == 0.0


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
    wrote = asyncio.run(dsc.write_backfill(_run(), "ns", 3600.0, 1.0, sample=False))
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
    wrote = asyncio.run(dsc.write_backfill(run, "ns", 3600.0, 1.0, sample=True))
    assert (wrote.parts_peak, wrote.samples_missed, wrote.outcomes) == (7, 1, Counter(ok=1))
    assert dsc.writes_row(wrote, 1)["parts_samples_missed"] == 1


def test_the_back_fill_namespace_is_set_to_hnsw_with_the_minimum_lowered_for_the_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    run.settings = {
        dsc.MIN_CHUNKS_SETTING: {"value": 200_000, "source": "default"},
        "runtime_overrides_refresh_seconds": {"value": 0, "source": "default"},
    }
    sent: list[tuple[str, dict[str, Any]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"refusal": ""})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(run, "http", lambda: httpx.Client(base_url="http://b", transport=transport))
    dsc.set_empty_hnsw(run, "class-backfill-1")
    scope = {"org": ds.ORG, "namespace": "class-backfill-1", "method": "hnsw"}
    assert sent == [
        (
            "/v1/admin/settings.set",
            {"name": dsc.MIN_CHUNKS_SETTING, "value": 0, "expected": 200_000},
        ),
        ("/v1/knowledge.vector_search_set", {**scope, "dry_run": True}),
        ("/v1/knowledge.vector_search_set", scope),
        ("/v1/admin/settings.set", {"name": dsc.MIN_CHUNKS_SETTING, "expected": 0, "clear": True}),
    ]


def test_a_method_the_dry_run_refuses_is_not_built_and_never_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run()
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"refusal": "below the minimum chunks"})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(run, "http", lambda: httpx.Client(base_url="http://b", transport=transport))
    with pytest.raises(dsc.NotBuilt, match="^hnsw on ns: below the minimum chunks$"):
        dsc.set_method(run, "ns", "hnsw")
    assert [body.get("dry_run") for body in sent] == [True]


def test_a_graph_index_rebuilt_in_place_fails_other_graphs_intact() -> None:
    ready = {"ns": {"state": "ready", "built_at": "2026-12-01T00:00:00Z"}}
    misses = dsc.intact_misses(
        ready, ready, ["chunk_vectors: MATERIALIZE INDEX vec"], [], {"ns": {0: 4, 1: 6}}
    )
    got = dsc.intact_row(misses)
    assert got["verdict"] == "fail"
    assert got["reason"] == (
        "other graphs not intact: a graph table mutation: chunk_vectors: MATERIALIZE INDEX vec"
    )
    assert dsc.intact_row(dsc.intact_misses(ready, ready, [], [], {"ns": {0: 1}}))["verdict"] == (
        "pass"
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


# --- the admission roll-up ----------------------------------------------------------------


def _legs(verdict: str) -> dict[str, dict[str, Any]]:
    """Every leg passing, beside the rows the legs put that do not count: the comparison
    with the scan at class 10m and the copy back-fill row."""
    legs = {leg: {"documents": dsc.row("pass", "measured")} for leg in dsc.LEGS}
    comparison: dict[str, Any] = {}
    dsc.ivf_vs_scan(_run(cls="10m"), comparison.__setitem__)
    legs["ivf-vs-scan"] = comparison
    legs["backfill"]["copy"] = dsc.copy_backfill_row()
    legs["cold"]["one-replica"] = dsc.row(verdict, "measured")  # type: ignore[arg-type]
    return legs


def test_the_class_is_admitted_only_when_every_row_that_counts_passes() -> None:
    passed = dsc.roll_up(_legs("pass"), admitted=True)
    assert passed["admits_class"] is True
    assert passed["rows"]["ivf-vs-scan.comparison"] == "withheld"
    assert passed["not_counted"] == ["backfill.copy", "ivf-vs-scan.comparison"]
    for verdict in ("fail", "unresolved", "withheld"):
        assert dsc.roll_up(_legs(verdict), admitted=True)["admits_class"] is False


def test_a_row_the_run_could_not_measure_keeps_the_class_out() -> None:
    legs = _legs("pass")
    cold: dict[str, Any] = {}
    dsc.cold(_run(), cold.__setitem__)
    legs["cold"] = cold
    assert dsc.roll_up(legs, admitted=True)["admits_class"] is False


def test_a_class_run_short_of_a_leg_or_of_an_admitting_corpus_admits_nothing() -> None:
    assert dsc.roll_up(_legs("pass"), admitted=False)["admits_class"] is False
    legs = _legs("pass")
    del legs["backfill"]
    got = dsc.roll_up(legs, admitted=True)
    assert got["admits_class"] is False
    assert got["not_run"] == ["backfill"]
