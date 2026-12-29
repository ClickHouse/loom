"""bench/content_scale_gates.py: each gate line's pass and fail and what follows the fail,
the remedies' order by the path a search took, every row of a cell judged, a figure no
section holds failing as not measured, and the rung table: which gates each rung judges,
holds back or points elsewhere, and when a rung refuses to start. Pure: no server."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from bench import content_scale_gates as gates
from bench.content_scale_fit import PlanningLine

ROOT = Path(__file__).resolve().parents[2]


def _search(cls: str, share: float, cache: str, layout: str = gates.LAYOUTS[0]) -> dict[str, Any]:
    return {
        "class": cls,
        "share": share,
        "cache": cache,
        "layout": layout,
        "paths": {"ns0": "lists", "ns1": "exhaustive"},
        "recall": 0.97,
        "p50_ms": 100.0,
        "p99_ms": 400.0,
        "read_bytes": 1000,
        "fetched_bytes": 400,
        "cached_bytes": 600,
        "cpu_s": 0.1,
        "gets": 3,
        "first_result_ms": 50.0,
        "first_page_ms": 80.0,
        "first_page_recall": 0.9,
        "late_change_share": 0.1,
        "unmarked_short": 0,
        "ingesting": True,
    }


def passing_results() -> dict[str, Any]:
    """A rung L whose every gate passes."""
    searches = [
        _search(cls, share, cache)
        for cls in gates.CLASSES
        for share in gates.SHARES
        for cache in gates.CACHES
    ]
    searches += [_search("one", 1.0, "warm", layout) for layout in gates.LAYOUTS[1:]]
    return {
        "object_stores": ["S3"],
        "searches": searches,
        "ingest": {"documents": 7200, "batches": 36, "docs_per_s": 12.0, "error": ""},
        "keyed_reads": {
            "searches": [
                {"case": "normal", "reads": 250, "refill_rounds": 0, "extra_rounds": 0},
                {"case": "refill", "reads": 300, "refill_rounds": 1, "extra_rounds": 0},
                {"case": "worst", "reads": 2100, "refill_rounds": 3, "extra_rounds": 9},
            ],
            "rounds": [
                {
                    "round": "vectors",
                    "gets": 190,
                    "cold_p50_ms": 400.0,
                    "cold_p99_ms": 800.0,
                    "warm_p50_ms": 20.0,
                    "warm_p99_ms": 40.0,
                }
            ],
        },
        "transitions": {name: {"before": 0.96, "after": 0.97} for name in gates.TRANSITIONS},
        "write_chain": {"steps": [{"step": s} for s in gates.WRITE_STEPS], "p99_ms": 500.0},
        "vector_growth": {
            "fit": {"status": "fit", "b": 0.45, "interval": [0.4, 0.5], "proven": True},
            "parts_per_partition": gates.PARTS,
            "across_shards": {"recall": 0.96, "lone": 0.961, "interval": [-0.01, 0.008]},
            "drift": {"fresh": 0.96, "after_30_days": 0.955},
        },
        "exhaustive": {
            "sweep": [
                {
                    "path": "exhaustive",
                    "rows": 50_000,
                    "cpu_s": 0.1,
                    "p50_ms": 40,
                    "p99_ms": 90,
                    "recall": 1.0,
                },
                {
                    "path": "exhaustive",
                    "rows": 100_000,
                    "cpu_s": 0.2,
                    "p50_ms": 80,
                    "p99_ms": 150,
                    "recall": 1.0,
                },
                {
                    "path": "lists",
                    "rows": 100_000,
                    "cpu_s": 0.05,
                    "p50_ms": 30,
                    "p99_ms": 60,
                    "recall": 0.97,
                },
            ],  # fmt: skip
            "setting": 50_000,
        },
        "lexical": {
            "recall": {str(s): 0.97 for s in (*gates.LEXICAL_JUDGED, *gates.LEXICAL_RECORDED)},
            "cpu": [{"ranges": 4, "cpu_ms": 14.0}],
            "rows_a_term": [{"parts": 3, "rows": 20_000}],
        },
        "cost": {
            "components": {c: 20_000.0 for c in gates.COST_COMPONENTS},
            "scanned_bytes_a_chunk": 1050.0,
        },
        "latency": {
            "threads": {"1": 120.0, "2": 70.0, "4": 40.0},
            "keyed_reads_ms": 30.0,
            "code_scan_with_ms": 20.0,
            "code_scan_without_ms": 25.0,
        },
        "answers": {way: {"set-a": {"lower": -1.0, "queries": 300}} for way in gates.ANSWER_WAYS},
        "embedder": {"correct": True},
        "statements": {"content.search": 3, "content.write": 5},
        "clickhouse_only": {"shapes": "pass", "reads": {"memory.search": [4, 4]}},
        "leakage": {"cross_org_reads": 0},
        "faults": {"cases": {"replica restart": {"held": True, "warm_s": 12.0}}},
        "erasure_lookup": {
            "deletes": [
                {"table": "vectors", "by_primary_key": True, "rows_read": 90, "rows_priced": 100}
            ]
        },
    }


def passing_model() -> dict[str, Any]:
    return {
        "planning": {
            "slope": 0.55,
            "scan_cost": 50_000.0,
            "total": 280_000.0,
            "reference_rows": 1e6,
            "target_rows": 1e9,
        },
        "scoped_p99_ms": 100.0,
        "lexical_cpu_ms": [2.0, 3.0],
        "lexical_rows": [8192.0, 8192.0],
        "statements": {"content.search": 3, "content.write": 5},
        "scanned_bytes_a_chunk": 1000.0,
        "cost_lines": {"storage": 30_000.0, "Postgres cells": 10_000.0},
        "ingest_docs_per_s": 10.0,
    }


def _line(name: str, results: dict[str, Any], model: dict[str, Any] | None = None):
    return gates.LINES[name](
        results, gates.Model.from_json(passing_model() if model is None else model)
    )


@pytest.mark.parametrize("name", sorted(gates.LINES))
def test_every_line_passes_a_passing_rung(name: str) -> None:
    found = _line(name, passing_results())

    expected = "recorded" if name == "latency" else "pass"
    assert found.verdict == expected, [c for c in found.checks if c.verdict == "fail"]
    assert found.then == ""


@pytest.mark.parametrize("name", sorted(gates.LINES))
def test_every_line_fails_a_section_not_measured(name: str) -> None:
    found = _line(name, {})

    assert found.verdict == "fail"
    assert any(c.detail == "not measured" for c in found.checks)


def test_a_recall_miss_takes_the_remedies_in_order() -> None:
    reprice = "reprice the model from the measured rows"
    assert gates.next_remedy(0.1, ()) == gates.PROBES
    assert gates.next_remedy(0.1, [gates.PROBES]) == gates.RESCORING
    assert gates.next_remedy(0.1, [gates.PROBES, gates.RESCORING]) == reprice
    assert gates.next_remedy(0.001, [gates.PROBES, gates.RESCORING]) == gates.NARROW_LAYOUT
    assert gates.next_remedy(0.001, [gates.PROBES, gates.RESCORING, gates.NARROW_LAYOUT]) == reprice
    # A search that read every slice whole has no probes to raise.
    assert gates.next_remedy(0.1, (), probed=False) == gates.RESCORING


def test_end_to_end_names_the_next_remedy_of_each_miss() -> None:
    results = passing_results()
    for row in results["searches"]:
        if row["cache"] == "warm" and row["share"] in (0.1, 0.001) and row["class"] == "one":
            row["recall"] = 0.9
        if row["cache"] == "warm" and row["share"] == 0.3 and row["class"] == "five":
            row["recall"] = 0.9
            row["paths"] = {"ns1": "exhaustive"}
    results["tried"] = {"one@0.001": [gates.PROBES, gates.RESCORING]}

    found = _line("end_to_end", results)

    assert found.verdict == "fail"
    assert f"one at f=0.1: {gates.PROBES}" in found.then
    assert f"one at f=0.001: {gates.NARROW_LAYOUT}" in found.then
    assert f"five at f=0.3: {gates.RESCORING}" in found.then


def test_end_to_end_judges_every_row_of_a_cell() -> None:
    results = passing_results()
    worse = _search("one", 0.3, "warm", gates.LAYOUTS[1])
    worse.update(recall=0.5, p99_ms=99_999.0)
    results["searches"].append(worse)

    found = _line("end_to_end", results)
    checks = {c.name: c for c in found.checks}

    assert found.verdict == "fail"
    assert checks[f"recall one at f=0.3 ({gates.LAYOUTS[0]})"].verdict == "pass"
    assert checks[f"recall one at f=0.3 ({gates.LAYOUTS[1]})"].verdict == "fail"
    assert checks[f"warm latency one at f=0.3 ({gates.LAYOUTS[1]})"].verdict == "fail"
    # Rows of one cell with no layout are named by their place.
    for row in results["searches"]:
        row.pop("layout")
    checks = {c.name: c for c in _line("end_to_end", results).checks}
    assert checks["recall one at f=0.3 (row 2)"].verdict == "fail"


def test_end_to_end_fails_warm_latency_past_the_target_and_a_layout_not_searched() -> None:
    results = passing_results()
    results["searches"] = [r for r in results["searches"] if r["layout"] != gates.LAYOUTS[-1]]
    for row in results["searches"]:
        if row["class"] == "five" and row["cache"] == "warm":
            row["p99_ms"] = 701.0

    checks = {c.name: c for c in _line("end_to_end", results).checks}

    assert checks["warm latency five at f=1"].verdict == "fail"
    assert checks[f"warm latency one at f=1 ({gates.LAYOUTS[0]})"].verdict == "pass"
    assert checks[f"layout: {gates.LAYOUTS[-1]}"].detail == "not measured"


def test_end_to_end_fails_when_the_one_namespace_class_read_its_slice_whole() -> None:
    results = passing_results()
    rows = [r for r in results["searches"] if r["class"] == "one"]
    rows[0]["paths"] = {"ns0": "exhaustive"}

    checks = {c.name: c for c in _line("end_to_end", results).checks}

    found = checks["the one-namespace class probes its lists"]
    assert found.verdict == "fail"
    assert found.detail == f"1 of {len(rows)} rows read every code row"


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        (lambda r, m: r["ingest"].update(docs_per_s=9.9), "9.9 documents a second against 10"),
        (lambda r, m: r["searches"][4].update(ingesting=False), "stopped before 1 of"),
        (lambda r, m: m.pop("ingest_docs_per_s"), "the model gives no reference ingest rate"),
        (lambda r, m: r.pop("ingest"), "not measured"),
    ],
)
def test_end_to_end_needs_a_writer_ingesting_throughout_at_the_reference_rate(
    change, detail
) -> None:
    results, model = passing_results(), passing_model()
    change(results, model)

    checks = {c.name: c for c in _line("end_to_end", results, model).checks}

    assert checks["a writer ingests throughout"].verdict == "fail"
    assert detail in checks["a writer ingests throughout"].detail


def test_cold_judges_each_class_and_the_whole_orgs_coverage_notes() -> None:
    results = passing_results()
    for row in results["searches"]:
        if row["cache"] == "cold" and row["class"] == "one":
            row["p99_ms"] = 1600.0
        if row["cache"] == "cold" and row["class"] == "org" and row["share"] == 0.01:
            row["unmarked_short"] = 2
            row["p99_ms"] = 9000.0  # the whole org has no cold time target

    found = _line("cold", results)
    checks = {c.name: c for c in found.checks}

    assert checks["cold one"].verdict == "fail"
    assert checks["cold five"].verdict == "pass"
    assert checks["cold org"].detail == "2 answers short with no coverage note"
    assert "content_shard_target_bytes" in found.then


@pytest.mark.parametrize(
    ("stores", "detail"),
    [
        (["Local"], "not measured: the parts are on a local one"),
        (["Local", "S3"], "not measured: the parts are on a local one"),
        ([], "not measured"),
    ],
)
def test_cold_judges_its_p99s_only_on_a_remote_object_store(stores, detail) -> None:
    results = passing_results()
    results["object_stores"] = stores
    for row in results["searches"]:
        if row["cache"] == "cold" and row["class"] == "one":
            row["p99_ms"] = 1600.0

    found = _line("cold", results)
    checks = {c.name: c for c in found.checks}

    # A local object store's files come from the page cache: its p99s are recorded, not
    # judged either way, and the gate fails as not measured.
    assert found.verdict == "fail"
    assert checks["a remote object store"].detail == detail
    assert checks["cold one"].verdict == "recorded"
    assert checks["cold one"].detail == "p99 1600 ms against 1500"
    assert checks["cold five"].verdict == "recorded"
    assert checks["cold org"].verdict == "pass"  # a coverage note is not a cold read's time
    assert found.then == "run the rung on a remote object store behind a cache disk"


@pytest.mark.parametrize(
    ("case", "reads", "refill", "extra", "verdict"),
    [
        ("normal", 260, 0, 0, "pass"),
        ("normal", 261, 0, 0, "fail"),
        ("refill", 340, 2, 0, "pass"),
        ("refill", 400, 4, 0, "fail"),
        ("worst", 2180, 3, 10, "pass"),
        ("worst", 2181, 3, 10, "fail"),
    ],
)
def test_keyed_reads_within_their_bound(case, reads, refill, extra, verdict) -> None:
    results = passing_results()
    results["keyed_reads"]["searches"] = [
        s for s in results["keyed_reads"]["searches"] if s["case"] != case
    ] + [{"case": case, "reads": reads, "refill_rounds": refill, "extra_rounds": extra}]

    checks = {c.name: c for c in _line("keyed_reads", results).checks}

    assert checks[f"keyed reads, {case}"].verdict == verdict


def test_keyed_rounds_are_recorded_beside_the_rigs() -> None:
    checks = {c.name: c for c in _line("keyed_reads", passing_results()).checks}

    assert checks["round vectors"].verdict == "recorded"
    assert "(rig: 196 GETs, cold p99 825 ms)" in checks["round vectors"].detail
    assert gates.keyed_bound(1, 1) == 500


def test_transitions_restored_by_the_recall_check_pass() -> None:
    results = passing_results()
    first, second = gates.TRANSITIONS[:2]
    results["transitions"][first] = {"before": 0.9, "after": 0.96}
    results["transitions"][second] = {"before": 0.9, "after": 0.94}

    checks = {c.name: c for c in _line("transitions", results).checks}

    assert checks[first].verdict == "pass"
    assert checks[second].verdict == "fail"


def test_write_chain_needs_the_log_first_and_the_p99() -> None:
    results = passing_results()
    steps = list(gates.WRITE_STEPS)
    steps.remove("batch log")
    steps.insert(steps.index("heads") + 1, "batch log")
    results["write_chain"] = {"steps": [{"step": s} for s in steps], "p99_ms": 601.0}

    checks = {c.name: c for c in _line("write_chain", results).checks}

    assert checks["the log first"].verdict == "fail"
    assert checks["chain p99"].verdict == "fail"
    results["write_chain"]["steps"] = [{"step": "rows"}]
    checks = {c.name: c for c in _line("write_chain", results).checks}
    assert checks["step lease re-check"].detail == "not timed"


def test_vector_growth_past_the_planning_line_raises_it_and_the_cost_line() -> None:
    results = passing_results()
    results["vector_growth"]["fit"] = {
        "status": "fit",
        "b": 0.6,
        "interval": [0.5, 0.65],
        "proven": True,
    }

    found = _line("vector_growth", results)

    assert found.verdict == "fail"
    raised = 280_000.0 - 50_000.0 + 50_000.0 * 1000.0**0.1
    assert f"the cost gate's line to {raised:,.0f}" in found.then
    assert "the planning line rises to 0.65" in found.then


@pytest.mark.parametrize(
    ("fit", "detail"),
    [
        (
            {"status": "fit", "b": 0.45, "interval": [0.4, 0.5], "proven": False},
            "the generator's points alone, and its check did not pass: not evidence",
        ),
        ({"status": "not fit: 2 points, 3 needed", "proven": True}, "not fit: 2 points, 3 needed"),
        ({"status": "fit", "b": 0.45, "interval": None, "proven": True}, "no interval"),
    ],
)
def test_vector_growth_fails_a_fit_that_is_no_evidence(fit, detail) -> None:
    results = passing_results()
    results["vector_growth"]["fit"] = fit

    checks = {c.name: c for c in _line("vector_growth", results).checks}

    assert checks["the scanned rows' growth"].verdict == "fail"
    assert checks["the scanned rows' growth"].detail == detail


def test_vector_growth_needs_the_models_planning_line() -> None:
    model = passing_model()
    del model["planning"]

    checks = {c.name: c for c in _line("vector_growth", passing_results(), model).checks}

    assert checks["the scanned rows' growth"].detail == "the model gives no planning line"


@pytest.mark.parametrize(
    ("key", "value", "check"),
    [
        ("parts_per_partition", 12, "parts a partition"),
        (
            "across_shards",
            {"recall": 0.94, "lone": 0.96, "interval": [-0.03, -0.01]},
            "recall across shards",
        ),
        ("drift", {"fresh": 0.96, "after_30_days": 0.94}, "recall after 30 days"),
    ],
)
def test_vector_growth_fails_each_of_its_other_checks(key, value, check) -> None:
    results = passing_results()
    results["vector_growth"][key] = value

    checks = {c.name: c for c in _line("vector_growth", results).checks}

    assert checks[check].verdict == "fail"


def test_exhaustive_takes_the_largest_count_that_fits() -> None:
    sweep = passing_results()["exhaustive"]["sweep"]

    assert gates.exhaustive_rows(sweep, 100.0) == 50_000
    assert gates.exhaustive_rows(sweep, 200.0) == 100_000
    assert gates.exhaustive_rows(sweep, 50.0) is None

    results = passing_results()
    results["exhaustive"]["setting"] = 20_000
    found = _line("exhaustive", results)
    assert found.verdict == "fail"
    assert found.then == "content_exhaustive_rows takes 50000"


def test_lexical_judges_the_wide_shares_and_records_the_narrow() -> None:
    results = passing_results()
    results["lexical"]["recall"]["0.001"] = 0.5
    results["lexical"]["cpu"] = [{"ranges": 4, "cpu_ms": 22.0}]
    results["lexical"]["rows_a_term"] = [{"parts": 3, "rows": 50_000}]

    checks = {c.name: c for c in _line("lexical", results).checks}

    assert checks["recall at f=0.001"].verdict == "recorded"
    assert checks["recall at f=0.03"].verdict == "pass"
    assert checks["CPU at 4 ranges"].verdict == "fail"
    assert checks["rows a term at 3 parts"].verdict == "fail"


def test_cost_fails_past_the_ceiling_and_off_the_scanned_bytes() -> None:
    results = passing_results()
    results["cost"]["components"][gates.COST_COMPONENTS[0]] = 200_000.0
    results["cost"]["scanned_bytes_a_chunk"] = 1200.0

    found = _line("cost", results)
    checks = {c.name: c for c in found.checks}

    assert checks["a PB-month"].verdict == "fail"
    assert checks["scanned bytes a chunk"].verdict == "fail"
    assert found.then == "reprice the model; the cutover waits until the repriced total is approved"


def test_cost_adds_the_models_other_lines_and_needs_them() -> None:
    results = passing_results()
    # The components alone come to 280,000; storage and the cells carry it past the line.
    results["cost"]["components"] = {c: 28_000.0 for c in gates.COST_COMPONENTS}

    checks = {c.name: c for c in _line("cost", results).checks}

    assert checks["a PB-month"].verdict == "fail"
    assert checks["a PB-month"].detail == "320,000 against 300,000"
    assert checks["model line: storage"].verdict == "recorded"
    model = passing_model()
    del model["cost_lines"]
    checks = {c.name: c for c in _line("cost", passing_results(), model).checks}
    assert checks["a PB-month"].detail == "the model gives no other cost lines"


def test_answers_needs_enough_queries_and_the_margin() -> None:
    results = passing_results()
    way = gates.ANSWER_WAYS[0]
    results["answers"][way] = {
        "few": {"lower": 1.0, "queries": 299},
        "worse": {"lower": -3.5, "queries": 400},
    }

    checks = {c.name: c for c in _line("answers", results).checks}

    assert checks[f"{way}: few"].detail.startswith("unresolved")
    assert checks[f"{way}: few"].verdict == "fail"
    assert checks[f"{way}: worse"].verdict == "fail"


@pytest.mark.parametrize(
    ("name", "key", "value"),
    [
        ("statements", "statements", {"content.search": 4, "content.write": 5}),
        ("clickhouse_only", "clickhouse_only", {"shapes": "pass", "reads": {"m": [4, 5]}}),
        ("leakage", "leakage", {"cross_org_reads": 1}),
        ("faults", "faults", {"cases": {"restart": {"held": False}}}),
        ("embedder", "embedder", {"correct": False}),
        (
            "erasure_lookup",
            "erasure_lookup",
            {
                "deletes": [
                    {"table": "t", "by_primary_key": False, "rows_read": 1, "rows_priced": 1}
                ]
            },
        ),
    ],  # fmt: skip
)
def test_lines_fail_a_measured_figure_past_them(name, key, value) -> None:
    results = passing_results()
    results[key] = value

    assert _line(name, results).verdict == "fail"


def test_statements_need_the_models_table() -> None:
    model = passing_model()
    model["statements"] = {}

    found = _line("statements", passing_results(), model)

    assert found.checks[0].detail == "the model gives no table"


def test_the_rung_table() -> None:
    local, h1, h2, h3 = (gates.RUNGS[r] for r in ("L", "H1", "H2", "H3"))

    assert set(local.gates) == set(gates.LINES) | {"dimensions", "vocabulary"}
    assert {"cost", "lexical", "restore", "backup", "org_fanout"} <= set(h2.gates)
    assert "cost" not in h1.gates and "cost" not in h3.gates
    assert "latency" in h2.gates and "latency" not in h3.gates
    for rung in (local, h1, h2, h3):
        assert {"faults", "leakage", "statements"} <= set(rung.gates)
    assert {"moves", "org_deletion"} <= set(h3.gates)
    assert local.leakage == h1.leakage == gates.LEAKAGE_BASE
    assert h2.leakage == h3.leakage == (*gates.LEAKAGE_BASE, gates.LEAKAGE_RESTORE)
    assert [r.chunks // r.documents for r in (local, h1, h2, h3)] == [8, 8, 8, 8]


def test_gates_another_harness_reports_point_to_one_that_exists() -> None:
    for gate in gates.GATES.values():
        if gate.elsewhere:
            assert (ROOT / gate.elsewhere).is_file(), gate.elsewhere


def test_needs_are_held_by_importable_modules_only() -> None:
    assert gates.SHARD_SEARCH.held()
    assert gates.TRAINING.held()
    assert not gates.BACKUPS.held()
    assert not gates.Need("x", "server.no_such_package.module").held()


def test_a_gate_whose_need_is_missing_is_held_back(monkeypatch) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self is not gates.MASKING)

    runs, held, elsewhere = gates.plan(gates.RUNGS["L"])

    assert "erasure_lookup" not in runs
    assert held == [("erasure_lookup", gates.MASKING.label)]
    assert elsewhere == [
        ("dimensions", "bench/prefix_dims.py"),
        ("vocabulary", "bench/glossary_retrieval.py"),
    ]
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    assert "erasure_lookup" in gates.plan(gates.RUNGS["L"])[0]


def test_rungs_refuse_to_start_without_what_they_need() -> None:
    assert gates.refusal(gates.RUNGS["L"]) is None
    why = gates.refusal(gates.RUNGS["H3"])
    assert why is not None
    assert gates.CUTOVER.label in why and gates.MOVES.label in why and gates.BACKUPS.label in why


def test_hosted_rungs_need_endpoints_and_an_approved_spend() -> None:
    h1 = gates.RUNGS["H1"]
    endpoints = {"writer": "w:1", "search": "s:1"}

    assert "endpoints" in gates.hosted_refusal(h1, {}, True)
    assert "approval" in gates.hosted_refusal(h1, endpoints, False)
    assert gates.hosted_refusal(h1, endpoints, True) is None
    assert gates.hosted_refusal(gates.RUNGS["L"], {}, False) is None


def test_judge_fails_a_rung_with_nothing_measured_and_passes_a_measured_one(monkeypatch) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    rung = gates.RUNGS["L"]
    model = gates.Model.from_json(passing_model())

    empty = {r.gate: r for r in gates.judge(rung, {}, model)}
    measured = {r.gate: r for r in gates.judge(rung, passing_results(), model)}

    assert gates.rung_verdict(list(empty.values())) == "fail"
    assert empty["dimensions"].verdict == "recorded"
    assert gates.rung_verdict(list(measured.values())) == "pass"
    assert {r.verdict for r in measured.values()} == {"pass", "recorded"}


def test_judge_fails_a_gate_this_harness_has_no_line_for() -> None:
    found = {r.gate: r for r in gates.judge(gates.RUNGS["H1"], passing_results(), gates.Model())}

    assert found["filtered_rows"].verdict == "fail"
    assert found["filtered_rows"].checks[0].detail == "this harness has no line for it yet"
    assert found["permissions"].verdict == "held"


def test_outcome_with_no_check_fails_and_then_only_on_a_fail() -> None:
    assert gates.outcome("x", []).verdict == "fail"
    recorded = gates.outcome("x", [gates.Check("a", "recorded")], ["fix"])
    assert (recorded.verdict, recorded.then) == ("recorded", "")
    failed = gates.outcome("x", [gates.Check("a", "fail")], ["fix", "fix", "then"])
    assert failed.then == "fix; then"


def test_model_reads_its_file() -> None:
    model = gates.Model.from_json(copy.deepcopy(passing_model()))

    assert model.planning == PlanningLine(0.55, 50_000.0, 280_000.0, 1e6, 1e9)
    assert model.lexical_cpu_ms == (2.0, 3.0)
    assert model.cost_lines == {"storage": 30_000.0, "Postgres cells": 10_000.0}
    assert model.ingest_docs_per_s == 10.0
    assert gates.Model.from_json({}) == gates.Model()
