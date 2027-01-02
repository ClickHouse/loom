"""bench/content_scale_gates.py: each gate line's pass and fail and what follows the fail,
the remedies' order by the path a search took, every row of a cell judged, a figure no
section holds failing as not measured, except in a rung L load gate, where it is recorded
but for the checks the gate judges, the hosted rungs' own lines, and the rung table: which
gates each rung judges, holds back or points elsewhere, and when a rung refuses to start.
Pure: no server."""

from __future__ import annotations

import copy
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import embedder_cost
from bench.content_scale_fit import PlanningLine
from server.knowledge.app import shard_reads
from server.knowledge.domain.content_postings import LAST_TERM, recount_steps
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS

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


def _labelled(
    pairs_lower: float, without_lower: float, failed: int = 0, capped: int = 240
) -> dict[str, Any]:
    """A labelled arm whose fused results with and without pairs, less the exact leg's,
    have these paired lower bounds, the cap on pair reads binding on `capped` questions."""

    def against(lower: float) -> dict[str, float]:
        return {"mean": lower + 0.004, "lower": lower, "upper": lower + 0.008}

    return {
        "set": "set-a",
        "passages": 5000,
        "namespaces": 1,
        "pair_reads": 16,
        "questions": 600,
        "failed": failed,
        "ndcg@10": {"pairs": 0.64, "without_pairs": 0.57, "exact": 0.64},
        "against_exact": {"pairs": against(pairs_lower), "without_pairs": against(without_lower)},
        "capped": capped,
    }


def _chain(steps: Sequence[str], p99_ms: float) -> dict[str, Any]:
    return {
        "steps": [{"step": s, "p50_ms": 20.0, "p99_ms": 60.0} for s in steps],
        "p50_ms": 200.0,
        "p99_ms": p99_ms,
        "count": 400,
        "kinds": {
            "add": {"p99_ms": 480.0, "count": 300},
            "upsert": {"p99_ms": p99_ms, "count": 100},
        },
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
        "write_chain": _chain(gates.WRITE_STEPS, 500.0),
        "get": [
            {"share": s, "p50_ms": 20.0, "p99_ms": 60.0, "count": 1000} for s in gates.GET_SHARES
        ],
        "vector_growth": {
            "fit": {"status": "fit", "b": 0.45, "interval": [0.4, 0.5], "proven": True},
            "across_shards": {"recall": 0.96, "lone": 0.961, "interval": [-0.01, 0.008]},
            "drift": {"fresh": 0.96, "after_30_days": 0.955},
        },
        "vector_layout": {"parts_per_partition": gates.PARTS},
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
            "queries": 40,
            "recall": {str(s): 0.97 for s in (*gates.LEXICAL_JUDGED, *gates.LEXICAL_RECORDED)},
            "recall_without_pairs": {
                str(s): 0.9 for s in (*gates.LEXICAL_JUDGED, *gates.LEXICAL_RECORDED)
            },
            "cpu": [
                {"arm": "pairs", "searches": 40, "ranges": 4.0, "cpu_ms": 14.0},
                {"arm": "without_pairs", "searches": 40, "ranges": 3.0, "cpu_ms": 11.0},
            ],
            "rows_a_term": [{"parts": 3, "rows": 20_000, "words": 25}],
            "labelled": _labelled(-0.002, -0.07),
            "labelled_beside": _labelled(-0.004, -0.07),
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
        "leakage": {"cross_org_reads": 0, "ran": 38, "left_out": []},
        "faults": {"cases": {"replica restart": {"held": True, "warm_s": 12.0}}},
        "erasure_lookup": {
            "deletes": [
                {"table": "vectors", "by_primary_key": True, "rows_read": 90, "rows_priced": 100}
            ]
        },
        "filtered_rows": [
            {
                "layout": layout,
                "share": share,
                "draws": [_draw(share)] * _draws(share),
                "granted": True,
            }
            for layout in gates.GROUP_LAYOUTS
            for share in gates.FILTERED_SHARES
        ],
        "directory_deal": {
            "groups": 4096,
            "documents_a_directory": 6.0,
            "directories_a_group": 1.6,
            "largest_directory_share": 0.8,
        },
        "visibility": {
            "vector_p99_s": 300.0,
            "write_p99_ms": 400.0,
            "holder_killed": {"code": "writer_starting", "refused_s": 2.0, "retried": True},
        },
        "permissions": {
            "drained_s": 1200.0,
            "gap_fails_closed": True,
            "reset_fails_closed": True,
            "listing_rate": 50.0,
        },
        "erasure_passes": {
            "hours": [{"table": "vectors", "part_versions": 3}],
            "masking_cpu_s": 10.0,
            "masking_s": 40.0,
            "daily_mask_cpu_s": 50.0,
            "daily_mask_s": 90.0,
            "patch_parts": {"written": True, "applied": True, "folded": True, "rewritten_parts": 0},
            "compacted_left": 0,
            "cache_drop_accepted": True,
            "stale_cache_keys": 0,
            "merge_rates": {"vectors": 1.0e6},
        },
        "migration": {"hours": 20.0, "trained": True, "codes_written": True},
        "org_fanout": {"shards": 8, "points": [_org_point(n) for n in ORG_CHUNKS]},
        "restore": {
            "serving_s": 3 * 3600.0,
            "cold_p99_ms": {"one": 1200.0, "five": 1800.0, "org": 4000.0},
            "acknowledged_lost": 0,
            "erased_back": 0,
            "replica_serving_s": 300.0,
            "pooled": dict(POOLED),
        },
        "backup": {
            "hours": 20.0,
            "acknowledged_lost": 0,
            "erased_back": 0,
            "shard_recovery_hours": 2.0,
        },
        "moves": {
            "write_pause_s": 120.0,
            "split_pause_s": 2400.0,
            "split_recount_postings_per_s": 1.6e7,
            "split_erasures_unfinished": 0,
            "target_lost": {"acknowledged_lost": 0},
            "org_move": {"acknowledged_lost": 0, "held_versions_lost": 0},
            "restore_waited": True,
        },
        "org_deletion": {
            "unreadable_s": 2.0,
            "dropped_s": 400.0,
            "objects_deleted_s": 9000.0,
            "served_after_unreadable": 0,
            "cached_bytes_at_done": {"replica-0": 0, "replica-1": 0},
        },
        "generator": {
            "tables": [
                *(w for n in CHECKPOINTS for w in checkpoint_bytes(fits.GENERATOR, n, 120.0)),
                *(w for n in CHECKPOINTS for w in checkpoint_bytes(fits.SELF_HOSTED, n, 100.0)),
            ],
            **{
                key: [{"name": name, "verdict": "pass", "detail": "inside"} for name in names]
                for key, names in gates.RECORDED_RIG_CHECKS
            },
            "slope": {"verdict": "pass", "detail": "0.510 against 0.520, 0.010 apart"},
        },
    }


# The pooled shard's restore, run as the runbook says: its recount's ranges ran 38,400 s in
# all, over its 8 slots a 4,800 s share of its 3 h, and its other steps' 6,000 s leave
# 8,400 s of the 4 h, in which its 7.4e10 word postings need 8,809,524 a second, 36 vCPU at
# 250,000 a thread. Its namespaces hold 7.4e6 word postings each, one range, and its
# process's Postgres pool of the default 20 keeps 8 of them under way.
POOLED = {
    "chunks": 1e9,
    "namespaces": 10_000,
    "largest_namespace_postings": 7.4e6,
    "range_postings": 5e7,
    "concurrency": 8,
    "pg_pool_max_size": 20,
    "serving_s": 3 * 3600.0,
    "recount_range_s": 38_400.0,
    "recount_postings": 7.4e10,
    "recount_vcpu": 64,
    "recount_thread_postings_per_s": 2.5e5,
}
POOLED_SETUP_CHECK = "a pooled shard restored as the runbook says"
POOLED_SERVING = "a full pooled shard serving again"
SHARD_TARGET = "content_shard_target_bytes falls until the restore fits"
LOST = "find why the restore lost an acknowledged write or brought an erased row back"
CHECKPOINTS = (1e5, 1e6)  # the H1 checkpoints both sources' bytes are measured at


def checkpoint_bytes(
    source: str,
    n: float,
    bytes_a_row: float,
    rung: str = "H1",
    chunks_a_document: float = 10.0,
) -> list[dict[str, Any]]:
    """`growth`'s rows and bytes of every content table at checkpoint `n`, a slice of `n`
    chunks: `bytes_a_row` bytes for each head in `heads` and for each chunk in the others,
    whatever rows each holds of a chunk."""
    rows_a_chunk = {"heads": 1 / chunks_a_document, "postings": 40.0}
    out = []
    for t in gates.BYTES_TABLES:
        weighed_by = n / chunks_a_document if t == "heads" else n
        rows = n * rows_a_chunk.get(t, 1.0)
        out.append(
            {
                "rung": rung,
                "source": source,
                "n": n,
                "table": t,
                "bytes": bytes_a_row * weighed_by,
                "rows": rows,
            }
        )
    return out


ORG_CHUNKS = (8.6e6, 8.6e7, 8.6e8, 8.6e9)
ORG_QUERIES = 12


def _org_ms(cls: str, chunks: float) -> list[float]:
    """A class's warm times at `chunks`, growing as chunks ** 0.05, each query apart."""
    base = {"one": 100.0, "five": 150.0, "org": 200.0}[cls] * (chunks / 8.6e6) ** 0.05
    return [base * (1 + 0.01 * q) for q in range(ORG_QUERIES)]


def _org_point(chunks: float, shards: int = 8) -> dict[str, Any]:
    def searches(cls: str, cache: str) -> dict[str, Any]:
        ms = _org_ms(cls, chunks) if cache == "warm" else [3 * x for x in _org_ms(cls, chunks)]
        return {
            "ms": ms,
            "cpu_s": [0.01 * (chunks / 8.6e6) ** 0.5] * ORG_QUERIES,
            "complete": ORG_QUERIES,
            "shards": {"one": 1, "five": 5, "org": shards}[cls],
        }

    classes = {c: {cache: searches(c, cache) for cache in ("warm", "cold")} for c in gates.CLASSES}
    return {"rows": int(chunks / 8), "chunks": chunks, "classes": classes}


NARROWEST_DRAWS = 50


def _draws(share: float) -> int:
    return NARROWEST_DRAWS if share == gates.NARROWEST else gates.FILTERED_DRAWS[share]


def _draw(share: float, rows: float | None = 1000.0) -> dict[str, Any]:
    return {"groups": 3, "share_read": share, "rows": rows}


def _embedder(outcome: str, dollars: float, p99: float = 20.0) -> dict[str, Any]:
    """The cost run's report (`bench/embedder_cost.py`) on a GPU with `outcome`."""
    return {
        "metrics": {"dollars_a_million": dollars, "query_p99_ms": p99},
        "verdict": {
            "outcome": outcome,
            "line_usd": 0.02,
            "provider_usd": 0.05,
            "query_p99_line_ms": 30.0,
        },
    }


def _reach() -> dict[str, Any]:
    means = dict(zip(gates.REACH_COUNTS, (6.5, 71.0, 0.8, 1.4, 1.5), strict=True))
    return {"rows": 100, "means": means, "per_query": {}}


def passing_h1() -> dict[str, Any]:
    """A rung H1 whose every gate with a line on this build passes."""
    results = passing_results()
    results["vector_growth"]["fit"]["points"] = [
        ["self-hosted", 1e5, 900.0],
        ["self-hosted", 1e8, 9e4],
    ]
    results["vector_growth"]["generator_slope"] = {"verdict": "pass", "detail": "0.01 apart"}
    results["vector_growth"]["parts"] = [
        {"source": "self-hosted", "n": 1e5, "parts": 11},
        {"source": "self-hosted", "n": 1e8, "parts": 9},
    ]
    results["latency"] = {
        "threads": {str(t): 640.0 / t for t in gates.HOSTED_THREADS},
        "head_check_ms": 40.0,
        "rounds": [
            {"round": name, "gets": 100, "cold_p99_ms": 500.0, "warm_p99_ms": 30.0}
            for name in gates.HOSTED_ROUNDS
        ],
        "gets_a_second": 3000.0,
        "burst": {
            "p99_ms": {c: 500.0 for c in gates.CLASSES},
            "searches": {c: 1000 for c in gates.CLASSES},
            "partial": {c: 10 for c in gates.CLASSES},
            "to_serve_s": 90.0,
        },
        "cold_start": {"p99_ms": {c: 1400.0 for c in gates.CLASSES}},
        "spread_p99_ms": 120.0,
        "hedges": {"sent": 10, "same_replica": 1},
        "partial_answers": 0,
        "failed_statements": 0,
    }
    results["answers"] = {
        gates.ANSWER_DISTRACTOR: {"set-a": {"lower": -1.0, "queries": 300, "reach": _reach()}},
        gates.ANSWER_SELF_HOSTED: {"set-a": {"lower": 0.5, "queries": 300}},
        gates.ANSWER_AGENTS: {"verdict": "pass", "detail": "within noise"},
    }
    results["embedder"] = _embedder("pass", 0.01)
    # Both runs' spend: the real corpus's and the generator's, each a results file.
    results["spend"] = [
        {"what": "rung H1, real corpus", "hours": 20.0, "dollars": 6000.0},
        {"what": "rung H1, generator corpus", "hours": 10.0, "dollars": 3000.0},
    ]
    return results


def _mix() -> dict[str, Any]:
    return {
        "offered_rate": 100.0,
        "sent": 59_920,
        "answered_rate": 99.8,
        "late_p99_ms": 2.0,
        "errors": 0,
        "classes": {
            c: {"p50_ms": 150.0, "p99_ms": 500.0, "searches": 900, "incomplete": 0}
            for c in gates.CLASSES
        },
        "replicas": [2, 3, 4],
        "replica_cpu_s": 6.0,
    }


def _victim(k: int, p99: float = 500.0) -> dict[str, Any]:
    return {
        "neighbours": k,
        "p50_ms": {c: 150.0 for c in gates.CLASSES},
        "p99_ms": {c: p99 for c in gates.CLASSES},
        "incomplete": {c: 0 for c in gates.CLASSES},
        "errors": 0,
        "neighbour_errors": 0,
    }


def passing_h2() -> dict[str, Any]:
    """A rung H2 whose every gate with a line on this build passes."""
    results = passing_results()
    results["vector_growth"]["fit"]["points"] = [
        ["self-hosted", 1e6, 900.0],
        ["self-hosted", 1e9, 9e4],
    ]
    results["vector_growth"]["parts"] = [
        {"source": "self-hosted", "n": 1e6, "parts": 11},
        {"source": "self-hosted", "n": 1e9, "parts": 9},
    ]
    results["latency"] = {
        "parts": 11,
        "mixes": [{"mix": name, **_mix()} for name in gates.MIXES],
        "victim": [_victim(k) for k in (0, *gates.NEIGHBOUR_COUNTS)],
    }
    results["spend"] = [{"what": "rung H2, real corpus", "hours": 200.0, "dollars": 30_000.0}]
    return results


def passing_h3() -> dict[str, Any]:
    """A rung H3 whose every gate passes."""
    results = passing_results()
    results["control_cell"] = {
        kind: {"per_s": 2000.0, "cpu_ms": 0.3} for kind in gates.CONTROL_CELL
    }
    results["spend"] = [{"what": "rung H3", "hours": 240.0, "dollars": 9000.0}]
    return results


def _estimates(idle: float, busy: float) -> dict[str, dict[str, list[float]]]:
    """Each class's p50 and p99 under the idle-thread and busy-thread estimates."""
    return {
        "idle threads": {c: [150.0 * idle, 500.0 * idle] for c in gates.CLASSES},
        "busy threads": {c: [150.0 * busy, 500.0 * busy] for c in gates.CLASSES},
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
        "filtered_rows": {str(share): 1100.0 for share in gates.FILTERED_SHARES},
        "narrowest_draws": NARROWEST_DRAWS,
        "head_check_ms": 50.0,
        "gets_a_second": 2500.0,
        "listing_rate": 40.0,
        "masking_cpu_s": 12.0,
        "daily_mask_cpu_s": 60.0,
        "part_versions": 4,
        "merge_rates": {"vectors": 1.1e6},
        "spend": {"H1": 10_000.0, "H2": 40_000.0},
        "peak_rate": 100.0,
        "contention": {name: _estimates(0.7, 1.1) for name in gates.MIXES},
        "replica_cpu": {"E6": 20.0, "whole org at 30%": 29.0},
        "neighbours": 2,
        "largest_org_pb": 5.0,
        "org_classes": {
            "5": {"one": 500.0, "five": 600.0, "org": 800.0},
            "20": {c: 700.0 for c in gates.CLASSES},
        },
        "org_cpu_s_a_shard": 0.35,
        "control_cell_ms": {"unwraps": 0.3},
    }


def _h1_line(name: str, results: dict[str, Any], model: dict[str, Any] | None = None):
    line = gates.line_of(name, "H1")
    return line(results, gates.Model.from_json(passing_model() if model is None else model))


def _h2_line(name: str, results: dict[str, Any], model: dict[str, Any] | None = None):
    line = gates.line_of(name, "H2")
    return line(results, gates.Model.from_json(passing_model() if model is None else model))


def _h3_line(name: str, results: dict[str, Any], model: dict[str, Any] | None = None):
    line = gates.line_of(name, "H3")
    return line(results, gates.Model.from_json(passing_model() if model is None else model))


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
    results["write_chain"] = _chain(steps, 601.0)

    checks = {c.name: c for c in _line("write_chain", results).checks}

    assert checks["the log first"].verdict == "fail"
    assert checks["chain p99"].verdict == "fail"
    assert checks["chain p99"].detail == "601 ms against 600 over 400 writes"
    results["write_chain"]["steps"] = [{"step": "rows", "p50_ms": 20.0, "p99_ms": 60.0}]
    checks = {c.name: c for c in _line("write_chain", results).checks}
    assert checks["step lease re-check"].detail == "not timed"
    assert checks["step rows"].detail == "p50 20 ms, p99 60 ms"


def test_write_chain_judges_each_kinds_p99_beside_the_chains() -> None:
    results = passing_results()
    found = _line("write_chain", results)

    assert found.verdict == "pass"
    checks = {c.name: c for c in found.checks}
    assert (checks["add p99"].verdict, checks["add p99"].detail) == (
        "pass",
        "480 ms against 600 over 300 writes",
    )
    assert checks["upsert p99"].detail == "500 ms against 600 over 100 writes"
    # Slow upserts fail the gate though the chain's p99 over every write is within it.
    results["write_chain"]["kinds"]["upsert"]["p99_ms"] = 900.0
    checks = {c.name: c for c in _line("write_chain", results).checks}
    assert (checks["chain p99"].verdict, checks["upsert p99"].verdict) == ("pass", "fail")
    # So does a kind with no write timed.
    del results["write_chain"]["kinds"]["upsert"]
    results["write_chain"]["kinds"]["add"]["count"] = 0
    found = _line("write_chain", results)
    assert found.verdict == "fail"
    checks = {c.name: c for c in found.checks}
    assert {checks[f"{k} p99"].detail for k in gates.WRITE_KINDS} == {"none timed"}


def test_the_get_gate_passes_at_the_catalogs_budget_and_fails_above_it(monkeypatch) -> None:
    budget = OP_SHAPE_BUDGETS_P99_MS["knowledge.get"][shard_reads.GET_SHAPE]
    assert (gates.GET_OP, gates.GET_SHAPE) == ("knowledge.get", shard_reads.GET_SHAPE)
    results = passing_results()
    results["get"][0]["p99_ms"] = float(budget)
    results["get"][1]["p99_ms"] = budget + 1.0

    found = _line("get", results)

    checks = {c.name: c for c in found.checks}
    assert checks["get p99 at f = 1"].verdict == "pass"
    assert checks["get p99 at f = 0.01"].verdict == "fail"
    assert checks["get p99 at f = 0.01"].detail == (
        f"{budget + 1:.0f} ms against {budget}, p50 20 ms over 1000"
    )
    assert found.then == "the get's shard statement or its key read is fixed"
    # The budget is the catalog's when judged, not a copy taken before.
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS["knowledge.get"], "content", budget + 1)
    assert _line("get", results).verdict == "pass"
    # A reader with no get timed has no p99 to pass on.
    results["get"][0].update(p50_ms=0.0, p99_ms=0.0, count=0)
    checks = {c.name: c for c in _line("get", results).checks}
    assert checks["get p99 at f = 1"].verdict == "fail"


def test_the_get_and_write_chain_sections_missing_fail_as_not_measured() -> None:
    results = passing_results()
    del results["get"], results["write_chain"]

    for gate in ("get", "write_chain"):
        found = _line(gate, results)
        assert found.verdict == "fail"
        assert {c.detail for c in found.checks} == {"not measured"}
    # A share no row holds is not measured either.
    results["get"] = [{"share": 1.0, "p50_ms": 20.0, "p99_ms": 60.0, "count": 1000}]
    checks = {c.name: c for c in _line("get", results).checks}
    assert checks["get p99 at f = 0.01"].detail == "not measured"
    assert "get" in gates.RUNGS["L"].gates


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


@pytest.mark.parametrize("parts", [1, 4, gates.PARTS, 30])
def test_vector_growth_records_the_stacks_parts_whatever_the_merges_left(parts) -> None:
    results = passing_results()
    results["vector_layout"]["parts_per_partition"] = parts

    found = _line("vector_growth", results)

    check = next(c for c in found.checks if c.name == "parts a partition")
    assert (check.verdict, check.detail) == ("recorded", f"{parts} after the load")
    assert found.verdict == "pass"


def test_vector_growth_reads_the_parts_from_the_runs_layout_not_the_rigs_section() -> None:
    results = passing_results()
    del results["vector_layout"]
    results["vector_growth"]["parts_per_partition"] = gates.PARTS

    checks = {c.name: c for c in _line("vector_growth", results).checks}

    assert checks["parts a partition"].verdict == "fail"
    assert "not measured" in checks["parts a partition"].detail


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
    results["lexical"]["cpu"][0]["cpu_ms"] = 22.0
    results["lexical"]["rows_a_term"] = [{"parts": 3, "rows": 50_000, "words": 25}]

    found = _line("lexical", results)

    checks = {c.name: c for c in found.checks}
    assert checks["recall at f=0.001"].verdict == "recorded"
    assert checks["recall at f=0.03"].verdict == "pass"
    # each arm's mean CPU against the fit at its mean ranges: 2 + 3 a range
    assert checks["CPU at 4 ranges, with pairs"] == gates.Check(
        "CPU at 4 ranges, with pairs", "fail", "22.0 ms against 14.0"
    )
    assert checks["CPU at 3 ranges, without pairs"].verdict == "pass"
    assert checks["rows a term at 3 parts"] == gates.Check(
        "rows a term at 3 parts", "fail", "50000 against 40960"
    )
    assert found.then == gates.LEXICAL_MISS


def test_the_lexical_legs_fused_result_with_pairs_is_judged_against_the_exact_legs() -> None:
    results = passing_results()
    name = "fused with pairs against the exact lexical leg"
    capped = f"{name}, the pair reads capped"

    # 0.012 under the exact leg's on the lower bound: past the 0.01 the rule allows
    results["lexical"]["labelled"] = _labelled(-0.012, -0.07)
    found = _line("lexical", results)
    checks = {c.name: c for c in found.checks}
    assert checks[name].verdict == "fail"
    assert checks[name].detail == "-0.0080 [-0.0120, -0.0040] nDCG@10 over 600 questions"
    assert checks[capped].verdict == "pass"
    assert found.then == gates.LABELLED_MISS

    # within 0.01; the fused result without pairs, far under, is recorded
    results["lexical"]["labelled"] = _labelled(-0.008, -0.09, failed=3)
    found = _line("lexical", results)
    checks = {c.name: c for c in found.checks}
    assert found.verdict == "pass"
    assert checks[name].verdict == "pass"
    assert checks[name].detail == "-0.0040 [-0.0080, +0.0000] nDCG@10 over 600 questions, 3 failed"
    assert checks["fused without pairs against the exact lexical leg"].verdict == "recorded"
    assert checks["recall without pairs at f=1"].verdict == "recorded"

    # where the cap on pair reads binds, the rule is judged alike, with its count of
    # questions the cap bound on
    results["lexical"]["labelled_beside"] = _labelled(-0.02, -0.09)
    found = _line("lexical", results)
    assert {c.name: c for c in found.checks}[capped] == gates.Check(
        capped,
        "fail",
        "-0.0160 [-0.0200, -0.0120] nDCG@10 over 600 questions, the cap bound on 240",
    )
    assert found.then == gates.LABELLED_MISS

    # an arm for the cap that it bound on no question measured nothing it is for
    results["lexical"]["labelled_beside"] = _labelled(-0.004, -0.09, capped=0)
    found = _line("lexical", results)
    checks = {c.name: c for c in found.checks}
    assert checks[capped] == gates.Check(
        capped, "fail", "not measured: the cap bound on none of 600 questions"
    )
    assert f"fused without pairs against the exact lexical leg{capped[len(name) :]}" not in checks
    assert found.then == ""
    # the first namespace alone is judged whether the cap bound or not
    results["lexical"]["labelled"] = _labelled(-0.004, -0.09, capped=0)
    assert {c.name: c for c in _line("lexical", results).checks}[name].verdict == "pass"


def test_a_lexical_figure_never_measured_fails_with_no_remedy() -> None:
    results = passing_results()

    # no labelled arm: not measured, and nothing missed to remedy
    del results["lexical"]["labelled"]
    found = _line("lexical", results)
    assert {c.name: c for c in found.checks}["the labelled arm"] == gates.Check(
        "the labelled arm", "fail", "not measured"
    )
    assert (found.verdict, found.then) == ("fail", "")

    # an arm that measured no question fails, with no remedy either
    results["lexical"]["labelled"] = {
        **_labelled(0.0, 0.0),
        "questions": 0,
        "failed": 4,
        "against_exact": {},
    }
    found = _line("lexical", results)
    assert {c.name: c for c in found.checks}["fused with pairs against the exact lexical leg"] == (
        gates.Check(
            "fused with pairs against the exact lexical leg",
            "fail",
            "no question measured, 4 failed",
        )
    )
    assert found.then == ""

    # no cost figure: each not measured, and the margin is not widened for it
    results = passing_results()
    del results["lexical"]["cpu"], results["lexical"]["rows_a_term"]
    found = _line("lexical", results)
    checks = {c.name: c for c in found.checks}
    assert checks["lexical CPU"] == gates.Check("lexical CPU", "fail", "not measured")
    assert checks["rows a term"] == gates.Check("rows a term", "fail", "not measured")
    assert found.then == ""
    # the CPU figures alone are judged, and the rows a term still fail as not measured
    results["lexical"]["cpu"] = passing_results()["lexical"]["cpu"]
    checks = {c.name: c for c in _line("lexical", results).checks}
    assert checks["CPU at 4 ranges, with pairs"].verdict == "pass"
    assert checks["rows a term"].detail == "not measured"
    assert "lexical CPU" not in checks
    del results["lexical"]["cpu"]
    # a labelled miss beside it takes the labelled remedy alone
    results["lexical"]["labelled"] = _labelled(-0.02, -0.09)
    assert _line("lexical", results).then == gates.LABELLED_MISS

    # a recall miss alone is answered by the leg's own remedy
    results = passing_results()
    results["lexical"]["recall"]["0.3"] = 0.5
    assert _line("lexical", results).then == gates.LEXICAL_MISS


def test_a_lexical_share_or_arm_where_too_many_failed_is_not_measured() -> None:
    results = passing_results()
    # past 5% of the 40 queries at a judged share; at a recorded one the count is a note
    results["lexical"]["failed"] = {"1.0": 3, "0.3": 2, "0.01": 30}
    # three questions measured and 597 failed: the survivors are the easy ones
    results["lexical"]["labelled"] = {**_labelled(0.0, -0.07), "questions": 3, "failed": 597}
    # 32 of 631 questions failed, past 5% of them
    results["lexical"]["labelled_beside"] = _labelled(-0.004, -0.07, failed=32, capped=240)
    results["lexical"]["labelled_beside"]["questions"] = 599

    found = _line("lexical", results)

    checks = {c.name: c for c in found.checks}
    assert checks["recall at f=1"] == gates.Check(
        "recall at f=1", "fail", "not measured: 3 of 40 queries failed"
    )
    assert checks["recall at f=0.3"].verdict == "pass"
    assert checks["recall at f=0.01"] == gates.Check(
        "recall at f=0.01", "recorded", "0.9700, 30 queries failed"
    )
    name = "fused with pairs against the exact lexical leg"
    assert checks[name] == gates.Check(name, "fail", "not measured: 597 of 600 questions failed")
    capped = f"{name}, the pair reads capped"
    assert checks[capped] == gates.Check(capped, "fail", "not measured: 32 of 631 questions failed")
    # nothing measured missed, so no remedy
    assert (found.verdict, found.then) == ("fail", "")
    # 31 of 620 is 5%: the arm is judged
    results["lexical"]["labelled_beside"]["failed"] = 31
    results["lexical"]["labelled_beside"]["questions"] = 589
    assert {c.name: c for c in _line("lexical", results).checks}[capped].verdict == "pass"


def test_a_lexical_share_no_grant_reaches_fails_on_its_grant() -> None:
    results = passing_results()
    results["lexical"]["ungranted"] = ["0.001"]
    del results["lexical"]["recall"]["0.001"], results["lexical"]["recall_without_pairs"]["0.001"]
    results["lexical"]["failed"] = {"0.3": 2}

    found = _line("lexical", results)

    checks = {c.name: c for c in found.checks}
    assert checks["recall at f=0.001: grant"] == gates.Check(
        "recall at f=0.001: grant", "fail", "no grant of whole groups reads f"
    )
    assert "recall at f=0.001" not in checks
    assert checks["recall at f=0.3"].detail == "0.9700, 2 queries failed"
    assert found.then == "recall at f=0.001: load more documents, so whole groups can read f"


def test_at_rung_l_the_lexical_legs_labelled_check_is_recorded(monkeypatch) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = passing_results()
    results["lexical"]["labelled"] = _labelled(-0.05, -0.09)

    at = {
        rung: {r.gate: r for r in gates.judge(gates.RUNGS[rung], results, model)}["lexical"]
        for rung in ("L", "H2")
    }

    name = "fused with pairs against the exact lexical leg"
    assert at["H2"].verdict == "fail"
    assert {c.name: c for c in at["H2"].checks}[name].verdict == "fail"
    assert at["L"].verdict == "recorded"
    assert {c.name: c for c in at["L"].checks}[name] == gates.Check(
        name,
        "recorded",
        f"{gates.LOAD}; fail: -0.0460 [-0.0500, -0.0420] nDCG@10 over 600 questions",
    )
    del results["lexical"]["labelled"], results["lexical"]["labelled_beside"]
    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, model)}["lexical"]
    checks = {c.name: c for c in found.checks}
    for arm in ("the labelled arm", "the labelled arm, the pair reads capped"):
        assert checks[arm] == gates.Check(arm, "recorded", f"{gates.LOAD}; not measured")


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


@pytest.mark.parametrize("name", sorted({gate for gate, rung in gates.RUNG_LINES if rung == "H1"}))
def test_every_h1_line_passes_a_passing_rung_and_fails_one_not_measured(name: str) -> None:
    found = _h1_line(name, passing_h1())

    assert found.verdict == "pass", [c for c in found.checks if c.verdict == "fail"]
    assert _h1_line(name, {}).verdict == "fail"


def test_h1_vector_growth_needs_slices_at_its_reach_and_records_the_generator() -> None:
    results = passing_h1()
    checks = {c.name: c for c in _h1_line("vector_growth", results).checks}
    slope = checks["the generator's slope against the self-hosted vectors'"]
    assert slope.verdict == "recorded"
    assert slope.detail == "pass: 0.01 apart"

    results["vector_growth"]["fit"]["points"] = [["self-hosted", 1e7, 9e3]]
    results["vector_growth"]["generator_slope"] = {"verdict": "fail", "detail": "0.2 apart"}
    found = _h1_line("vector_growth", results)

    checks = {c.name: c for c in found.checks}
    assert found.verdict == "fail"
    assert checks["slices reach 1e+08 rows"].detail == "largest 1e+07"
    assert checks["the generator's slope against the self-hosted vectors'"].detail == (
        "fail: 0.2 apart"
    )
    del results["vector_growth"]["generator_slope"]
    checks = {c.name: c for c in _h1_line("vector_growth", results).checks}
    assert checks["the generator's slope against the self-hosted vectors'"].verdict == "fail"


def test_h1_vector_growth_records_each_checkpoints_parts_and_judges_none_on_them() -> None:
    results = passing_h1()
    name = "parts a partition at each checkpoint"

    checks = {c.name: c for c in _h1_line("vector_growth", results).checks}

    assert (checks[name].verdict, checks[name].detail) == (
        "recorded",
        "self-hosted 1e+05: 11, self-hosted 1e+08: 9",
    )
    del results["vector_growth"]["parts"]
    found = _h1_line("vector_growth", results)
    assert {c.name: c for c in found.checks}[name].detail == "not measured"
    assert found.verdict == "fail"


# --- rung H2 ------------------------------------------------------------------------------
@pytest.mark.parametrize("name", sorted({gate for gate, rung in gates.RUNG_LINES if rung == "H2"}))
def test_every_h2_line_passes_a_passing_rung_and_fails_one_not_measured(name: str) -> None:
    found = _h2_line(name, passing_h2())

    assert found.verdict == "pass", [c for c in found.checks if c.verdict == "fail"]
    assert _h2_line(name, {}).verdict == "fail"


def test_h2_vector_growth_needs_slices_of_a_full_shard_and_no_generator() -> None:
    results = passing_h2()
    checks = {c.name: c for c in _h2_line("vector_growth", results).checks}

    assert checks["slices reach 1e+09 rows"].verdict == "pass"
    assert "the generator's slope against the self-hosted vectors'" not in checks

    results["vector_growth"]["fit"]["points"] = [["self-hosted", 1e8, 9e3]]
    checks = {c.name: c for c in _h2_line("vector_growth", results).checks}
    assert checks["slices reach 1e+09 rows"].detail == "largest 1e+08"
    assert checks["slices reach 1e+09 rows"].verdict == "fail"


@pytest.mark.parametrize(
    ("change", "check", "then"),
    [
        (
            lambda m: m["classes"]["one"].update(p99_ms=800.0),
            "E6: one",
            "raise the search service's replica bounds and reprice the cost gate",
        ),
        (
            lambda m: m["classes"]["org"].update(incomplete=2),
            "E6: every answer complete",
            "raise the search service's replica bounds and reprice the cost gate",
        ),
        (lambda m: m.update(offered_rate=80.0), "E6: searches a second", ""),
        (lambda m: m.update(errors=3), "E6: every search answered", ""),
    ],
)
def test_h2_latency_fails_a_mix_off_its_line(change, check, then) -> None:
    results = passing_h2()
    change(results["latency"]["mixes"][0])

    found = _h2_line("latency", results)

    assert [c.name for c in found.checks if c.verdict == "fail"] == [check]
    assert found.then == then


def test_h2_latency_judges_the_rate_offered_and_records_the_rate_answered() -> None:
    results = passing_h2()
    # A Poisson stream at the model's rate sends fewer searches than the rate gives about
    # half the time, and the pass's drain lowers the rate answered further.
    results["latency"]["mixes"][0].update(answered_rate=97.5, sent=58_700, late_p99_ms=31.0)

    found = _h2_line("latency", results)

    checks = {c.name: c for c in found.checks}
    assert found.verdict == "pass"
    assert checks["E6: searches a second"].detail == "100.0 against 100.0"
    assert (
        checks["E6: searches answered a second"].verdict,
        checks["E6: searches answered a second"].detail,
    ) == ("recorded", "97.5 a second; 58,700 sent, the drain included; arrivals p99 31 ms late")
    del results["latency"]["mixes"][0]["late_p99_ms"]
    checks = {c.name: c for c in _h2_line("latency", results).checks}
    assert checks["E6: searches answered a second"].detail == "not measured"


def test_h2_latency_runs_on_partitions_of_at_least_the_designs_parts() -> None:
    results = passing_h2()
    results["latency"]["parts"] = 14
    checks = {c.name: c for c in _h2_line("latency", results).checks}
    assert checks[f"at least {gates.PARTS} parts a partition"].verdict == "pass"

    results["latency"]["parts"] = 1  # merged down: fewer parts read than the targets assume
    found = _h2_line("latency", results)

    assert [c.name for c in found.checks if c.verdict == "fail"] == [
        f"at least {gates.PARTS} parts a partition"
    ]
    assert found.then == f"run the leg again once the partition holds {gates.PARTS} parts"
    del results["latency"]["parts"]
    found = _h2_line("latency", results)
    checks = {c.name: c for c in found.checks}
    assert checks[f"at least {gates.PARTS} parts a partition"].detail == "not measured"
    assert found.then == ""


def test_h2_latency_records_the_estimate_the_classes_follow_and_the_replicas_load() -> None:
    results = passing_h2()
    results["latency"]["mixes"][1]["classes"] = {
        c: {"p50_ms": 100.0, "p99_ms": 340.0, "searches": 9} for c in gates.CLASSES
    }

    checks = {c.name: c for c in _h2_line("latency", results).checks}

    # The estimates are 0.7x and 1.1x of 150 / 500 ms: E6's 150 / 500 lies nearer the
    # busy-thread one, the other mix's 100 / 340 nearer the idle-thread one.
    assert checks["E6: the contention estimate"].detail.startswith("the busy threads estimate")
    assert checks["whole org at 30%: the contention estimate"].detail.startswith(
        "the idle threads estimate"
    )
    assert checks["E6: the busiest replica"].detail == (
        "6.0 vCPU-s a second against the model's 20.0"
    )
    assert checks["E6: replicas"].detail == "2 to 4"
    assert checks[f"at least {gates.PARTS} parts a partition"].detail == "11 parts"
    model = passing_model()
    del model["contention"]["E6"]["busy threads"]
    del model["replica_cpu"]["E6"]
    checks = {c.name: c for c in _h2_line("latency", results, model).checks}
    assert checks["E6: the contention estimate"].verdict == "fail"
    assert checks["E6: the busiest replica"].detail.endswith("no line in the model")


def test_nearer_estimate_is_the_one_of_least_squared_log_ratio() -> None:
    classes = {c: {"p50_ms": 100.0, "p99_ms": 400.0} for c in gates.CLASSES}
    estimates = {
        "idle threads": {c: (50.0, 200.0) for c in gates.CLASSES},  # half: log 2 off
        "busy threads": {c: (300.0, 1200.0) for c in gates.CLASSES},  # thrice: log 3 off
    }

    chosen, distance = gates.nearer_estimate(classes, estimates)

    assert chosen == "idle threads"
    assert distance["idle threads"] == pytest.approx(math.log(2) ** 2)
    assert distance["busy threads"] == pytest.approx(math.log(3) ** 2)


def test_the_victim_is_judged_up_to_the_models_neighbours_and_recorded_past_them() -> None:
    results = passing_h2()
    results["latency"]["victim"][-1] = _victim(8, p99=1500.0)  # past every target at K = 8
    results["latency"]["victim"][-1]["incomplete"]["org"] = 3

    found = _h2_line("latency", results)

    assert found.verdict == "pass"
    checks = {c.name: c for c in found.checks}
    assert checks["the victim's one beside 8"].verdict == "recorded"
    assert checks["the victim's answers beside 8 complete"].verdict == "recorded"
    assert checks["the victim's one beside 2"].verdict == "pass"
    assert checks["the victim alone"].verdict == "recorded"

    model = passing_model()
    del model["neighbours"]  # no tenants' traffic yet: every count is judged
    found = _h2_line("latency", results, model)
    assert found.verdict == "fail"
    assert found.then == "give each org a lower share of a pooled shard's search service"
    checks = {c.name: c for c in found.checks}
    assert (
        checks["the victim's answers beside 8 complete"].verdict,
        checks["the victim's answers beside 8 complete"].detail,
    ) == ("fail", "incomplete: one 0, five 0, org 3")
    results["latency"]["victim"] = results["latency"]["victim"][:2]
    checks = {c.name: c for c in _h2_line("latency", results, model).checks}
    assert checks["the victim beside 4"].detail == "not measured"


def test_a_victims_failed_searches_fail_it_and_a_class_none_answered_is_not_measured() -> None:
    results = passing_h2()
    alone, beside_1, beside_2 = results["latency"]["victim"][:3]
    alone["p99_ms"]["org"] = None
    beside_1.update(errors=2)
    beside_2.update(neighbour_errors=1)
    beside_2["p50_ms"]["five"] = beside_2["p99_ms"]["five"] = None

    found = _h2_line("latency", results)

    checks = {c.name: c for c in found.checks}
    assert found.verdict == "fail"
    assert checks["the victim alone"].detail == (
        "one p99 500 ms, five p99 500 ms, org p99 none answered; incomplete: one 0, five 0, org 0"
    )
    assert (
        checks["the searches beside 1 answered"].verdict,
        checks["the searches beside 1 answered"].detail,
    ) == (
        "fail",
        "2 of the victim's and 0 of the neighbours' failed",
    )
    assert checks["the searches beside 2 answered"].verdict == "fail"
    assert checks["the victim's five beside 2"].detail == "not measured"
    assert checks["the searches beside 4 answered"].verdict == "recorded"
    del results["latency"]["victim"][0]
    checks = {c.name: c for c in _h2_line("latency", results).checks}
    assert checks["the victim alone"].detail == "not measured"


def test_org_fanout_judges_the_largest_checkpoint_and_the_models_org_sizes() -> None:
    found = _line("org_fanout", passing_results())

    checks = {c.name: c for c in found.checks}
    assert found.verdict == "pass", [c for c in found.checks if c.verdict == "fail"]
    # 200 ms at 8.6e6 chunks growing as chunks ** 0.05, over the org's 8 shards
    assert checks["org at the largest checkpoint"].detail.endswith(
        "against 300 / 900; shards in scope: 8"
    )
    assert checks["five at the largest checkpoint"].detail.endswith("shards in scope: 5")
    growth = checks["one warm p99 over a shard's rows"]
    assert growth.verdict == "recorded"
    assert growth.detail.startswith("b 0.05 (") and growth.detail.endswith("up to 1.08e+09 rows")
    assert checks["whole-org CPU a shard"].detail == "0.316 CPU-s against the model's 0.350"
    assert checks["whole-org CPU a shard over a shard's rows"].detail.startswith("b 0.5 (")
    assert checks["org at 5 PB, as the model derives it"].detail == "p99 800 ms against 900"
    assert checks["the classes at 20 PB, as the model derives them"].detail == (
        "one p99 700 ms, five p99 700 ms, org p99 700 ms"
    )
    assert checks["the classes at 50 PB, as the model derives them"].detail == (
        "one none, five none, org none"
    )
    assert checks["whole-org cold answers complete"].verdict == "recorded"


def test_org_fanout_extrapolates_nothing_past_a_full_shard() -> None:
    results = passing_results()
    # One query's time grows steeply with a shard's rows: the class is within its targets at
    # the largest checkpoint, no fit carries it further, and the org sizes are the model's.
    for point in results["org_fanout"]["points"]:
        slow = 100.0 * (point["chunks"] / 8.6e6) ** 0.25
        point["classes"]["one"]["warm"]["ms"] = [100.0] * (ORG_QUERIES - 1) + [slow]

    found = _line("org_fanout", results)

    assert found.verdict == "pass", [c for c in found.checks if c.verdict == "fail"]
    checks = {c.name: c for c in found.checks}
    assert checks["one at the largest checkpoint"].detail.startswith("p50 100 / p99 511 ms")
    assert checks["one warm p99 over a shard's rows"].detail.startswith("b 0.2364 (")
    assert checks["one at 5 PB, as the model derives it"].detail == "p99 500 ms against 600"


@pytest.mark.parametrize(
    ("change", "check", "detail"),
    [
        (
            lambda r, m: r["points"][-1].update(_org_point(8.6e9, shards=7)),
            "whole-org searches reach every shard",
            "7 of 8",
        ),
        (
            lambda r, m: r["points"][0]["classes"]["org"]["warm"].update(complete=ORG_QUERIES - 2),
            "whole-org warm answers complete",
            "2 incomplete",
        ),
        (
            lambda r, m: r["points"][-1]["classes"]["one"]["warm"].update(ms=[700.0] * ORG_QUERIES),
            "one at the largest checkpoint",
            "p50 700 / p99 700 ms against 200 / 600; shards in scope: 1",
        ),
        (
            # A search too slow for a full shard comes back cut at its deadline, within it.
            lambda r, m: r["points"][-1]["classes"]["one"]["warm"].update(complete=ORG_QUERIES - 2),
            "warm answers at the largest checkpoint complete",
            "incomplete: one 2, five 0, org 0",
        ),
        (
            lambda r, m: r["points"][-1]["classes"]["five"]["warm"].update(
                complete=ORG_QUERIES - 1
            ),
            "warm answers at the largest checkpoint complete",
            "incomplete: one 0, five 1, org 0",
        ),
        (
            lambda r, m: m.update(org_cpu_s_a_shard=0.2),
            "whole-org CPU a shard",
            "0.316 CPU-s against the model's 0.200",
        ),
        (
            lambda r, m: m.pop("org_cpu_s_a_shard"),
            "whole-org CPU a shard",
            "the model gives no line",
        ),
        (
            lambda r, m: m["org_classes"]["5"].update(five=750.0),
            "five at 5 PB, as the model derives it",
            "p99 750 ms against 700",
        ),
        (
            lambda r, m: m["org_classes"]["5"].pop("org"),
            "org at 5 PB, as the model derives it",
            "the model derives none",
        ),
        (lambda r, m: m.pop("largest_org_pb"), "the largest org", "the model gives no org size"),
    ],
)
def test_org_fanout_fails_each_check_off_its_line(change, check, detail) -> None:
    results, model = passing_results(), passing_model()
    change(results["org_fanout"], model)

    found = _line("org_fanout", results, model)

    checks = {c.name: c for c in found.checks}
    assert (checks[check].verdict, checks[check].detail) == ("fail", detail)
    assert found.then.startswith("derive the classes at the org sizes again")


def test_org_fanout_needs_the_largest_checkpoint_at_a_full_shard() -> None:
    results = passing_results()
    checks = {c.name: c for c in _line("org_fanout", results).checks}
    assert checks["the largest checkpoint at a full shard"].verdict == "pass"
    # A load that stopped short, or a run at smaller checkpoints: every class within its
    # targets on a tenth of a shard is no evidence for a full one.
    results["org_fanout"]["points"] = results["org_fanout"]["points"][:3]

    found = _line("org_fanout", results)

    assert [c.name for c in found.checks if c.verdict == "fail"] == [
        "the largest checkpoint at a full shard"
    ]
    checks = {c.name: c for c in found.checks}
    assert checks["the largest checkpoint at a full shard"].detail == (
        "1.08e+08 rows against 1e+09"
    )
    assert checks["one at the largest checkpoint"].verdict == "pass"
    assert found.then.startswith(
        "run the org leg again until the first namespace's shard is full; derive the classes"
    )


def test_org_fanout_records_the_fully_cold_answers_cut_at_their_deadline() -> None:
    results = passing_results()
    # At a shard's full rows a fully cold whole-org search cut at its deadline is the
    # design's outcome: the whole org has no cold target.
    results["org_fanout"]["points"][-1]["classes"]["org"]["cold"].update(complete=ORG_QUERIES - 4)

    found = _line("org_fanout", results)

    checks = {c.name: c for c in found.checks}
    assert found.verdict == "pass"
    assert (
        checks["whole-org cold answers complete"].verdict,
        checks["whole-org cold answers complete"].detail,
    ) == ("recorded", "4 incomplete")


def test_org_fanout_needs_the_cpu_a_shard_and_its_points() -> None:
    results = passing_results()
    results["org_fanout"]["points"][-1]["classes"]["org"]["warm"]["cpu_s"][0] = None

    checks = {c.name: c for c in _line("org_fanout", results).checks}

    assert checks["whole-org CPU a shard"].detail == "not measured"
    results["org_fanout"]["points"] = results["org_fanout"]["points"][:2]
    checks = {c.name: c for c in _line("org_fanout", results).checks}
    assert checks["one warm p99 over a shard's rows"].detail == "not fit: 2 points, 3 needed"
    assert _line("org_fanout", {}).checks[0].detail == "not measured"


def test_restore_records_the_whole_orgs_cold_answers_and_judges_the_others() -> None:
    results = passing_results()
    results["restore"]["cold_p99_ms"]["one"] = 1600.0

    checks = {c.name: c for c in _line("restore", results).checks}

    assert checks["one cold after the restore"].verdict == "fail"
    assert checks["org cold after the restore"].verdict == "recorded"
    del results["restore"]["replica_serving_s"]
    found = _line("restore", results)
    assert found.then == SHARD_TARGET
    assert {c.name: c for c in found.checks}["a lost replica serving"].detail == "not measured"


@pytest.mark.parametrize(
    ("change", "then"),
    [
        ({"acknowledged_lost": 1}, LOST),
        ({"erased_back": 2}, LOST),
        ({"serving_s": 5 * 3600.0}, SHARD_TARGET),
        ({"replica_serving_s": 900.0}, SHARD_TARGET),
        ({"serving_s": 5 * 3600.0, "erased_back": 2}, f"{SHARD_TARGET}; {LOST}"),
        # A count never measured fails as not measured and names no loss.
        ({"acknowledged_lost": None}, ""),
        ({"erased_back": None}, ""),
    ],
)
def test_restore_names_the_remedy_of_the_check_that_failed(change, then) -> None:
    """A smaller shard restores faster; it brings back no write the restore lost."""
    results = passing_results()
    results["restore"] |= change

    found = _line("restore", results)

    assert (found.verdict, found.then) == ("fail", then)


def _pooled(results: dict[str, Any], recount_s: float, **figures: float) -> None:
    """The pooled shard's recount taking a `recount_s` share of its time (`recount_range_s`
    over `concurrency`), its other steps kept at 6,000 s."""
    pooled = results["restore"]["pooled"]
    pooled |= figures
    pooled |= {
        "serving_s": 6000.0 + recount_s,
        "recount_range_s": recount_s * pooled["concurrency"],
    }


def _pooled_checks(results: dict[str, Any]) -> dict[str, gates.Check]:
    found = _line("restore", results)
    return {c.name: c for c in found.checks if c.name in (POOLED_SETUP_CHECK, POOLED_SERVING)}


@pytest.mark.parametrize(
    ("recount_s", "verdict", "then"),
    [
        (8404.0, "fail", f"more of the recount's statements at once: {gates.RECOUNT_LEVER}"),
        (8399.0, "pass", ""),
    ],
)
def test_restore_judges_the_pooled_shard_serving_with_the_rate_its_recount_needed(
    recount_s, verdict, then
) -> None:
    results = passing_results()
    _pooled(results, recount_s)

    found = _line("restore", results)

    check = {c.name: c for c in found.checks}[POOLED_SERVING]
    assert (check.verdict, found.verdict) == (verdict, verdict)
    assert found.then == (f"{then}; {SHARD_TARGET}" if then else "")
    assert gates.RECOUNT_LEVER == (
        "a higher default knowledge_content_recount_now_concurrency, with pg_pool_max_size at "
        "least as high, on the same vCPU"
    )
    assert check.detail == (
        f"{6000.0 + recount_s:,.1f} s against 14,400.0 s; its recount "
        f"{7.4e10 / recount_s:,.0f} postings a second against 8,809,524 needed: its "
        "74,000,000,000 postings in the 8,400 s its other steps leave; at 250,000 postings a "
        "second a thread that takes 36 vCPU in all, and the recount ran on 64"
    )


def test_a_pooled_shard_serving_at_the_bound_passes() -> None:
    """Judged on its `serving_s`, not on rates that floats round apart at the bound."""
    results = passing_results()
    results["restore"]["pooled"] |= {"serving_s": 14_400.0, "recount_range_s": 38_402.4}

    assert _pooled_checks(results)[POOLED_SERVING].verdict == "pass"


def test_a_pooled_shard_late_past_its_recount_names_its_other_steps() -> None:
    """A recount at 1.6e7 a second on 2 x 32 vCPU, the runbook's rate, with the other steps
    taking 14,000 s: serving in time would take 740 vCPU, past the recovery compute, so the
    remedy names the other steps, not the recount."""
    results = passing_results()
    results["restore"]["pooled"] |= {"serving_s": 18_625.0, "recount_range_s": 37_000.0}

    found = _line("restore", results)

    assert {c.name: c for c in found.checks}[POOLED_SERVING].detail == (
        "18,625.0 s against 14,400.0 s; its recount 16,000,000 postings a second against "
        "185,000,000 needed: its 74,000,000,000 postings in the 400 s its other steps leave; "
        "at 250,000 postings a second a thread that takes 740 vCPU in all, and the recount ran "
        "on 64"
    )
    assert found.then == (
        "find which of the pooled shard's other steps run long, 14,000 s of 14,400 s: "
        f"{gates.POOLED_STEPS}; {SHARD_TARGET}"
    )


def test_the_pooled_shard_is_judged_on_its_own_restore() -> None:
    """Its other steps are its own, each of its namespaces' among them, whichever of the
    service's shards served last."""
    results = passing_results()
    results["restore"]["serving_s"] = 4800.0
    _pooled(results, 8404.0)

    assert _pooled_checks(results)[POOLED_SERVING].verdict == "fail"


def test_a_pooled_shard_whose_other_steps_take_the_bound_names_them() -> None:
    results = passing_results()
    results["restore"]["pooled"] |= {"serving_s": 18_000.0, "recount_range_s": 28_800.0}

    found = _line("restore", results)

    check = {c.name: c for c in found.checks}[POOLED_SERVING]
    assert check.verdict == "fail"
    assert check.detail == (
        "18,000.0 s against 14,400.0 s; its recount 20,555,556 postings a second on 64 vCPU, "
        "but its other steps take 14,400 s"
    )
    assert found.then == (
        "find which of the pooled shard's other steps run long, 14,400 s of 14,400 s: "
        f"{gates.POOLED_STEPS}; {SHARD_TARGET}"
    )


def test_a_pooled_shard_recount_takes_its_share_of_the_slots() -> None:
    """Its ranges ran 37,000 s in all, past the bound alone, but in 8 slots shared with its
    namespaces' other steps they took 4,625 s of its 22,725 s: the other steps overran."""
    results = passing_results()
    results["restore"]["pooled"] |= {"serving_s": 22_725.0, "recount_range_s": 37_000.0}

    found = _line("restore", results)

    assert {c.name: c for c in found.checks}[POOLED_SERVING].detail == (
        "22,725.0 s against 14,400.0 s; its recount 16,000,000 postings a second on 64 vCPU, "
        "but its other steps take 18,100 s"
    )
    assert found.then == (
        "find which of the pooled shard's other steps run long, 18,100 s of 14,400 s: "
        f"{gates.POOLED_STEPS}; {SHARD_TARGET}"
    )


@pytest.mark.parametrize(("chunks", "pg_pool"), [(1e9, 20), (1.000_04e9, 8)])
def test_a_pooled_shard_run_as_the_runbook_says_passes_with_its_figures(chunks, pg_pool) -> None:
    """A full shard's chunks or more: namespaces loaded whole documents at a time end past
    10^5 chunks, and the shard past 10^9. A Postgres pool of 8 still keeps the 8 namespaces
    under way."""
    results = passing_results()
    results["restore"]["pooled"] |= {"chunks": chunks, "pg_pool_max_size": pg_pool}

    check = _pooled_checks(results)[POOLED_SETUP_CHECK]

    assert check == gates.Check(
        POOLED_SETUP_CHECK,
        "pass",
        f"{chunks:,.0f} chunks in 10,000 namespaces of at most 7,400,000 word postings, ranges "
        f"of 50,000,000 postings, 8 at once, a Postgres pool of {pg_pool}, on 64 vCPU",
    )


def test_a_pooled_namespace_of_one_full_range_passes() -> None:
    """The bound is the recount's own: a namespace of 5 x 10^7 word postings is one range
    of the default 5 x 10^7, and one posting more is two, and fails below."""
    bound, width = gates.POOLED_NAMESPACE_POSTINGS, gates.POOLED_RUN["range_postings"]
    ranges = [len(recount_steps(n, {}, width, 0, LAST_TERM)) for n in (bound, bound + 1)]
    results = passing_results()
    results["restore"]["pooled"]["largest_namespace_postings"] = bound

    assert ranges == [1, 2]
    assert _pooled_checks(results)[POOLED_SETUP_CHECK].verdict == "pass"


@pytest.mark.parametrize(
    ("change", "figures"),
    [
        (
            {"namespaces": 1, "largest_namespace_postings": 7.4e10},
            "1,000,000,000 chunks in 1 namespace of at most 74,000,000,000 word postings, "
            "ranges of 50,000,000 postings, 8 at once, a Postgres pool of 20, on 64 vCPU",
        ),
        (
            {"largest_namespace_postings": 7.3e10},
            "1,000,000,000 chunks in 10,000 namespaces of at most 73,000,000,000 word "
            "postings, ranges of 50,000,000 postings, 8 at once, a Postgres pool of 20, on 64 "
            "vCPU",
        ),
        (
            {"largest_namespace_postings": 50_000_001},
            "1,000,000,000 chunks in 10,000 namespaces of at most 50,000,001 word postings, "
            "ranges of 50,000,000 postings, 8 at once, a Postgres pool of 20, on 64 vCPU",
        ),
        (
            {"namespaces": 1000, "largest_namespace_postings": 7.4e7, "range_postings": 1e7},
            "1,000,000,000 chunks in 1,000 namespaces of at most 74,000,000 word postings, "
            "ranges of 10,000,000 postings, 8 at once, a Postgres pool of 20, on 64 vCPU",
        ),
        (
            {"concurrency": 1},
            "1,000,000,000 chunks in 10,000 namespaces of at most 7,400,000 word postings, "
            "ranges of 50,000,000 postings, 1 at once, a Postgres pool of 20, on 64 vCPU",
        ),
        (
            {"pg_pool_max_size": 7},
            "1,000,000,000 chunks in 10,000 namespaces of at most 7,400,000 word postings, "
            "ranges of 50,000,000 postings, 8 at once, a Postgres pool of 7, on 64 vCPU",
        ),
        (
            {"recount_vcpu": 16},
            "1,000,000,000 chunks in 10,000 namespaces of at most 7,400,000 word postings, "
            "ranges of 50,000,000 postings, 8 at once, a Postgres pool of 20, on 16 vCPU",
        ),
        (
            {"chunks": 5e8},
            "500,000,000 chunks in 10,000 namespaces of at most 7,400,000 word postings, ranges "
            "of 50,000,000 postings, 8 at once, a Postgres pool of 20, on 64 vCPU",
        ),
    ],
)
@pytest.mark.parametrize("recount_s", [8404.0, 4800.0])
def test_a_pooled_shard_run_another_way_fails_and_is_asked_for_again(
    change, figures, recount_s
) -> None:
    """H2's one-namespace shard, one namespace of nearly all the postings beside 9,999 small
    ones, a namespace one posting past one range, 1,000 namespaces of 8 lowered ranges each,
    one statement at a time, a Postgres pool that brings back 7 namespaces at once, a
    recount short of the runbook's vCPU or half a shard: the layout or the compute, not the
    runbook's procedure, would decide the verdict. Late or in time, its one remedy is the
    run done again as the runbook says. Its recount's share is still its ranges' seconds
    over its own concurrency."""
    results = passing_results()
    _pooled(results, recount_s, **change)

    found = _line("restore", results)

    checks = {c.name: c for c in found.checks}
    assert checks[POOLED_SERVING].detail.startswith(
        f"{6000.0 + recount_s:,.1f} s against 14,400.0 s; its recount "
        f"{7.4e10 / recount_s:,.0f} postings a second"
    )
    assert checks[POOLED_SETUP_CHECK] == gates.Check(
        POOLED_SETUP_CHECK,
        "fail",
        f"{figures}, where the runbook says 1,000,000,000 chunks or more in 10,000 namespaces "
        "of at most 50,000,000 word postings, ranges of 50,000,000 postings, 8 at once, a "
        "Postgres pool of 8 or more, on 64 vCPU or more",
    )
    assert [c.name for c in found.checks if c.verdict == "fail"] == [POOLED_SETUP_CHECK] + (
        [POOLED_SERVING] if recount_s > 8400 else []
    )
    assert found.then == gates.POOLED_AGAIN


def test_a_pooled_shard_run_another_way_beside_a_late_service_names_both_remedies() -> None:
    results = passing_results()
    results["restore"]["serving_s"] = 15_000.0
    results["restore"]["pooled"]["namespaces"] = 1

    assert _line("restore", results).then == f"{gates.POOLED_AGAIN}; {SHARD_TARGET}"


@pytest.mark.parametrize(
    ("key", "failed"),
    [(k, {POOLED_SERVING}) for k in gates.POOLED_FIGURES if k not in gates.POOLED_SETUP]
    + [(k, {POOLED_SETUP_CHECK}) for k in gates.POOLED_SETUP if k not in gates.POOLED_FIGURES]
    + [
        (k, {POOLED_SETUP_CHECK, POOLED_SERVING})
        for k in gates.POOLED_FIGURES
        if k in gates.POOLED_SETUP
    ],
)
def test_the_pooled_shard_needs_each_figure_measured(key, failed) -> None:
    """A setup figure missing asks for the run again; a serving figure missing alone names
    no remedy."""
    results = passing_results()
    del results["restore"]["pooled"][key]

    found = _line("restore", results)

    assert {c.name for c in found.checks if c.detail == "not measured"} == failed
    assert found.verdict == "fail"
    assert found.then == (gates.POOLED_AGAIN if POOLED_SETUP_CHECK in failed else "")


def test_the_pooled_shard_missing_fails_both_its_checks_as_not_measured() -> None:
    results = passing_results()
    del results["restore"]["pooled"]

    assert {n: c.detail for n, c in _pooled_checks(results).items()} == {
        POOLED_SETUP_CHECK: "not measured",
        POOLED_SERVING: "not measured",
    }


@pytest.mark.parametrize(
    ("share", "draws", "check"),
    [
        (0.3, [_draw(0.3)] * 3, "draws"),
        (0.1, [_draw(0.1)] * 3 + [_draw(0.106)], "shares read"),
        (0.03, [_draw(0.03)] * 11 + [_draw(0.03, None)], "rows"),
        (0.01, [_draw(0.01, 2000.0)] * 29, "rows"),
    ],
)
def test_filtered_rows_fail_a_cell_off_its_line(share, draws, check) -> None:
    results = passing_results()
    [cell] = [
        r for r in results["filtered_rows"] if r["layout"] == "proportional" and r["share"] == share
    ]
    cell["draws"] = draws

    found = _line("filtered_rows", results)

    failed = [c.name for c in found.checks if c.verdict == "fail"]
    assert failed == [f"proportional groups at f={share:g}: {check}"]
    assert "reprice the content search budgets" in found.then
    assert gates.NARROW_LAYOUT not in found.then


@pytest.mark.parametrize(
    ("factor", "verdict", "pessimistic"),
    [(1.3, "fail", False), (0.7, "pass", True), (1.0, "pass", False)],
)
def test_filtered_rows_fail_a_mean_over_the_line_alone(factor, verdict, pessimistic) -> None:
    # Rows feed upper limits: a mean well under the model's line passes and says the model
    # is pessimistic there.
    results = passing_results()
    line = passing_model()["filtered_rows"]["0.3"]
    [cell] = [r for r in results["filtered_rows"] if r["layout"] == "fixed" and r["share"] == 0.3]
    cell["draws"] = [_draw(0.3, line * factor)] * 4

    found = _line("filtered_rows", results)

    check = {c.name: c for c in found.checks}["fixed groups at f=0.3: rows"]
    assert check.verdict == verdict
    assert ("pessimistic" in check.detail) is pessimistic
    assert found.verdict == verdict


@pytest.mark.parametrize("share", [0.3, gates.NARROWEST])
def test_a_directory_cell_is_judged_as_the_others_and_its_miss_amends_the_design(share) -> None:
    results = passing_results()
    [cell] = [
        r for r in results["filtered_rows"] if r["layout"] == "directory" and r["share"] == share
    ]
    cell["draws"] = [_draw(share, 2000.0)] * _draws(share)

    found = _line("filtered_rows", results)

    failed = [c.name for c in found.checks if c.verdict == "fail"]
    assert failed == [f"directory groups at f={share:g}: rows"]
    # Never a probe count chosen from the result, nor the narrow layout.
    assert found.then == f"directory groups at f={share:g}: {gates.DIRECTORY_REMEDY}"
    cell["draws"] = [_draw(share, None)] * _draws(share)
    assert _line("filtered_rows", results).then == found.then
    results["filtered_rows"].remove(cell)
    checks = {c.name: c for c in _line("filtered_rows", results).checks}
    assert checks[f"directory groups at f={share:g}"].detail == "not measured"


@pytest.mark.parametrize(
    ("layout", "then"),
    [
        ("directory", gates.DIRECTORY_REMEDY),
        ("proportional", "load more documents, so whole groups can read f"),
    ],
)
def test_a_cell_no_grant_reached_fails_on_the_grant_alone(layout, then) -> None:
    results = passing_results()
    [cell] = [r for r in results["filtered_rows"] if r["layout"] == layout and r["share"] == 0.01]
    cell.update(draws=[], granted=False)

    found = _line("filtered_rows", results)

    assert [(c.name, c.detail) for c in found.checks if c.verdict == "fail"] == [
        (f"{layout} groups at f=0.01: grant", "no grant of whole groups reads f")
    ]
    assert found.then == f"{layout} groups at f=0.01: {then}"


def test_filtered_rows_record_how_far_the_directory_deal_followed_topic() -> None:
    results = passing_results()

    found = _line("filtered_rows", results)

    deal = {c.name: c for c in found.checks}["directory deal"]
    assert (deal.verdict, deal.detail) == (
        "recorded",
        "6.0 documents a directory, 1.6 directories a group, 80% of a group's documents in "
        "its largest directory, over 4,096 groups",
    )
    assert found.verdict == "pass"
    del results["directory_deal"]
    found = _line("filtered_rows", results)
    assert found.verdict == "fail"
    assert {c.name: c for c in found.checks}["directory deal"].detail == "not measured"


def test_filtered_rows_name_a_truth_past_the_ranking_apart_from_a_recall_never_reached() -> None:
    results = passing_results()
    [cell] = [r for r in results["filtered_rows"] if r["layout"] == "fixed" and r["share"] == 0.03]
    cell["draws"] = [
        *[_draw(0.03)] * 10,
        _draw(0.03, None),
        {**_draw(0.03, None), "past_ranking": True},
    ]

    found = _line("filtered_rows", results)

    checks = {c.name: c for c in found.checks}
    assert checks["fixed groups at f=0.03: rows"].detail == (
        "the truth of 1 of 12 draws lies past the rows ranked"
    )
    assert found.then == "fixed groups at f=0.03: rank the truth deeper and run the leg again"
    cell["draws"][-1]["past_ranking"] = False
    found = _line("filtered_rows", results)
    checks = {c.name: c for c in found.checks}
    assert checks["fixed groups at f=0.03: rows"].detail == (
        "2 of 12 draws never reached recall 0.95 in the lists probed"
    )
    assert "reprice the content search budgets" in found.then


def test_filtered_rows_at_the_narrowest_take_rung_ls_draws_and_the_narrow_layout() -> None:
    results = passing_results()
    model = passing_model()
    model["narrowest_draws"] = NARROWEST_DRAWS + 1

    found = _line("filtered_rows", results, model)

    assert found.verdict == "fail"
    assert gates.NARROW_LAYOUT in found.then
    del model["narrowest_draws"]
    checks = {c.name: c for c in _line("filtered_rows", results, model).checks}
    assert checks["fixed groups at f=0.001"].detail == (
        "the model gives no draw count or prediction"
    )
    assert gates.filtered_draws(0.03, gates.Model()) == 12


@pytest.mark.parametrize(
    ("key", "value", "check", "then"),
    [
        (
            "threads",
            {str(t): 640.0 / min(t, 8) for t in gates.HOSTED_THREADS},
            "speed-up at 32 threads",
            "split each shard's candidate work",
        ),
        ("head_check_ms", 60.0, "the head check", "reprice the class targets"),
        (
            "rounds",
            [
                {"round": name, "gets": 100, "cold_p99_ms": 900.0, "warm_p99_ms": 30.0}
                for name in gates.HOSTED_ROUNDS
            ],
            "round heads",
            "reprice the cold targets",
        ),
        ("gets_a_second", 2000.0, "GETs a second a replica", "reprice the cold targets"),
        (
            "burst",
            {
                "p99_ms": {"one": 700.0, "five": 500.0, "org": 500.0},
                "searches": {c: 1000 for c in gates.CLASSES},
                "partial": {c: 0 for c in gates.CLASSES},
                "to_serve_s": None,
            },
            "one under a burst",
            "raise the search service's floor",
        ),
        (
            "burst",
            {
                "p99_ms": {c: 500.0 for c in gates.CLASSES},
                "searches": {c: 1000 for c in gates.CLASSES},
                "partial": {"one": 0, "five": 11, "org": 0},
                "to_serve_s": None,
            },
            "five under a burst",
            "raise the search service's floor",
        ),
        ("partial_answers", 1, "timed answers whole", "find why a timed search lost a part"),
        ("failed_statements", 2, "timed answers whole", "find why a timed search lost a part"),
    ],
)
def test_h1_latency_fails_each_check_past_its_line(key, value, check, then) -> None:
    results = passing_h1()
    results["latency"][key] = value

    found = _h1_line("latency", results)

    checks = {c.name: c for c in found.checks}
    assert checks[check].verdict == "fail"
    assert then in found.then


def test_h1_latency_records_the_spread_the_hedges_and_a_burst_with_no_replica_added() -> None:
    results = passing_h1()
    results["latency"]["burst"]["to_serve_s"] = None
    results["latency"]["cold_start"]["p99_ms"]["org"] = 99_000.0

    checks = {c.name: c for c in _h1_line("latency", results).checks}

    assert checks["one under a burst"].detail == "p99 500 ms against 600, 10 of 1000 partial"
    assert checks["timed answers whole"].detail == "0 answers lost a part, 0 statements failed"
    assert checks["added replicas serve"].detail == "no replica was added"
    assert checks["org from a cold start"].verdict == "recorded"
    assert checks["hedges"].detail == "1 of 10 on the replica already running"
    assert checks["statement spread over the shards"].detail == "p99 120 ms"
    model = passing_model()
    del model["head_check_ms"]
    checks = {c.name: c for c in _h1_line("latency", results, model).checks}
    assert checks["the head check"].detail == "the model gives no line"


def test_h1_latency_takes_a_figure_no_statement_gave_as_not_measured() -> None:
    results = passing_h1()
    del results["latency"]["partial_answers"]
    results["latency"]["threads"]["32"] = None
    rounds = results["latency"]["rounds"]
    rounds[0]["cold_p99_ms"] = None
    rounds[1]["warm_p99_ms"] = None

    found = _h1_line("latency", results)

    checks = {c.name: c for c in found.checks}
    assert checks["32 threads"].detail == "not measured"
    assert checks["timed answers whole"].detail == "not measured"
    assert "speed-up at 32 threads" not in checks
    assert checks[f"round {gates.HOSTED_ROUNDS[0]}"].detail == "not measured"
    heads = checks[f"round {gates.HOSTED_ROUNDS[1]}"]
    assert heads.verdict == "pass" and "warm p99 not measured" in heads.detail
    assert found.verdict == "fail"


def test_h1_answers_name_what_follows_each_miss() -> None:
    results = passing_h1()
    results["answers"][gates.ANSWER_SELF_HOSTED]["set-a"]["lower"] = -4.0
    results["answers"][gates.ANSWER_AGENTS] = {"verdict": "fail", "detail": "two tasks lost"}

    found = _h1_line("answers", results)

    assert found.then == (
        "the self-hosted model is not the default; the cutover does not merge; swap stages "
        "back to find the one that fails"
    )
    del results["answers"][gates.ANSWER_AGENTS]
    checks = {c.name: c for c in _h1_line("answers", results).checks}
    assert checks["agents' tasks"].detail == "not measured"


def test_h1_answers_record_each_distractor_sets_reach_and_fail_without_it() -> None:
    results = passing_h1()
    results["answers"][gates.ANSWER_DISTRACTOR]["set-b"] = {"lower": 0.0, "queries": 300}

    found = _h1_line("answers", results)

    checks = {c.name: c for c in found.checks}
    reach = checks[f"{gates.ANSWER_DISTRACTOR}: set-a, the distractors' reach"]
    assert reach.verdict == "recorded"
    assert reach.detail == (
        "corpus documents 6.5 in the top 10 and 71.0 in the top 100; relevant documents "
        "0.8 in the top 10 and 1.4 in the top 100 of 1.5"
    )
    # A distractor set's row without its reach fails as not measured.
    missing = checks[f"{gates.ANSWER_DISTRACTOR}: set-b, the distractors' reach"]
    assert (missing.verdict, missing.detail) == ("fail", "not measured")
    assert found.verdict == "fail"
    assert found.then == "the cutover does not merge; swap stages back to find the one that fails"
    del results["answers"][gates.ANSWER_DISTRACTOR]["set-b"]
    assert _h1_line("answers", results).verdict == "pass"


@pytest.mark.parametrize(
    ("report", "detail", "then"),
    [
        ({"metrics": {"query_p99_ms": 20.0}}, "a CPU run prices nothing", ""),
        (
            _embedder("reprice", 0.03),
            "reprice: $0.0300 a million tokens against $0.0200 (the provider $0.0500), query "
            "p99 20.0 ms against 30",
            "reprice the self-hosted line",
        ),
        (
            _embedder("provider", 0.06),
            "provider: $0.0600 a million tokens",
            "the default embedder stays the provider and the embedding line is repriced",
        ),
        (_embedder("slow", 0.01, 45.0), "query p99 45.0 ms against 30", "reprice the self-hosted"),
        (_embedder("harness", 0.01), "harness: ", "run the cost run again from a faster core"),
        (_embedder("measured", 0.01), "measured: ", "an outcome the gate does not know: measured"),
    ],
)
def test_h1_embedder_judges_the_cost_runs_report_by_its_outcome(report, detail, then) -> None:
    results = passing_h1()
    results["embedder"] = report

    found = _h1_line("embedder", results)

    assert found.verdict == "fail"
    assert detail in found.checks[0].detail
    assert found.then.startswith(then)
    assert set(gates.EMBEDDER_REMEDIES) == set(embedder_cost.OUTCOMES) - {"pass"}


@pytest.mark.parametrize(
    ("key", "value", "check"),
    [
        ("hours", [{"table": "vectors", "part_versions": 5}], "part versions on vectors"),
        ("masking_cpu_s", 30.0, "masking CPU"),
        ("masking_cpu_s", None, "masking CPU"),
        ("daily_mask_cpu_s", 200.0, "daily posting step CPU"),
        ("daily_mask_cpu_s", None, "daily posting step CPU"),
        ("masking_s", None, "masking wall time"),
        ("daily_mask_s", None, "daily posting step wall time"),
        (
            "patch_parts",
            {"written": True, "applied": True, "folded": True, "rewritten_parts": 2},
            "patch parts",
        ),
        ("compacted_left", 3, "no compacted row left"),
        ("cache_drop_accepted", False, "cache-key drop accepted"),
        ("stale_cache_keys", 2, "no replaced part's key cached"),
        ("merge_rates", {"vectors": 1.0e5}, "merge rate of vectors"),
    ],
)
def test_erasure_passes_fail_each_check_past_its_line(key, value, check) -> None:
    results = passing_results()
    results["erasure_passes"][key] = value

    found = _line("erasure_passes", results)

    assert {c.name for c in found.checks if c.verdict == "fail"} == {check}
    stale = "a cached key that outlives its part takes the support path"
    assert (stale in found.then) == (key == "stale_cache_keys")


def test_erasure_passes_judge_the_hourly_run_and_the_daily_posting_step_each_on_its_line() -> None:
    results = passing_results()

    found = _line("erasure_passes", results)

    by = {c.name: c for c in found.checks}
    assert by["masking CPU"].detail == "10.0 s against 12.0 s"
    assert by["daily posting step CPU"].detail == "50.0 s against 60.0 s"
    assert (by["masking wall time"].verdict, by["masking wall time"].detail) == (
        "recorded",
        "40.0 s",
    )
    assert by["daily posting step wall time"].detail == "90.0 s"
    unpriced = _line("erasure_passes", results, {**passing_model(), "daily_mask_cpu_s": None})
    daily = {c.name: c for c in unpriced.checks}
    assert daily["daily posting step CPU"].detail == "the model gives no line"


REFUSED = "find why the writer refused the leg's supersedes and run the leg again"
COMPACTION = "derive the compaction bound's cost again and revisit its approval"


def test_erasure_passes_record_refused_supersedes_and_name_them_for_a_low_cpu() -> None:
    results = passing_results()
    # Most supersedes refused: the passes masked too few versions for the CPU's line.
    results["erasure_passes"] |= {
        "masking_cpu_s": 2.0,
        "ended": {"deleted": 50, "superseded": 10, "refused": 40},
    }

    found = _line("erasure_passes", results)

    by = {c.name: c for c in found.checks}
    assert (by["supersedes refused"].verdict, by["supersedes refused"].detail) == (
        "recorded",
        "40 of 50",
    )
    assert by["masking CPU"].verdict == "fail"
    assert found.then == f"{REFUSED}; {COMPACTION}"
    landed = passing_results()
    landed["erasure_passes"]["ended"] = {"deleted": 50, "superseded": 50, "refused": 0}
    assert "supersedes refused" not in {c.name for c in _line("erasure_passes", landed).checks}


@pytest.mark.parametrize(
    ("change", "then"),
    [
        ({"patch_parts": {"written": True, "applied": False, "folded": True}}, [COMPACTION]),
        ({"compacted_left": 3}, [COMPACTION]),
        ({"hours": [{"table": "vectors", "part_versions": 9}]}, [COMPACTION]),
        ({"masking_cpu_s": 30.0}, [COMPACTION]),
        ({"daily_mask_cpu_s": 10.0}, [REFUSED, COMPACTION]),
        ({"masking_cpu_s": 2.0, "compacted_left": 3}, [REFUSED, COMPACTION]),
    ],
    ids=["patch-parts", "compacted-row", "part-versions", "cpu-over", "daily-under", "both"],
)
def test_erasure_passes_name_refused_supersedes_only_for_a_cpu_under_its_line(change, then) -> None:
    # A refused supersede masks fewer versions: it can pull a CPU under its line and explains
    # no other fail. The bound's own remedy stays in every case.
    results = passing_results()
    results["erasure_passes"] |= {
        "ended": {"deleted": 1000, "superseded": 999, "refused": 1},
        **change,
    }

    found = _line("erasure_passes", results)

    assert found.verdict == "fail"
    assert found.then == "; ".join(then)


def test_erasure_passes_keep_the_bound_remedy_alone_for_a_low_cpu_with_no_refusals() -> None:
    results = passing_results()
    results["erasure_passes"]["masking_cpu_s"] = 2.0

    found = _line("erasure_passes", results)

    assert found.then == COMPACTION


@pytest.mark.parametrize(
    ("unseen", "failed", "drain"),
    [(40, 60, True), (0, 60, False), (40, 0, False)],
    ids=["unseen-after-failed-passes", "all-seen", "no-failed-pass"],
)
def test_visibility_names_the_drain_when_documents_went_unseen_while_its_passes_failed(
    unseen, failed, drain
) -> None:
    results = passing_results()
    results["visibility"] |= {
        "vector_p99_s": 900.0,
        "unseen": unseen,
        "drain_failed_passes": failed,
    }

    found = _line("visibility", results)

    vector = found.checks[0]
    assert vector.verdict == "fail"
    noted = f"{unseen} documents unseen, {failed} drain passes failed"
    assert (noted in vector.detail) == drain
    # A harness fault first, but a few failed passes need not explain the whole p99, so the
    # embedder's share follows it.
    then = [gates.DRAIN, gates.SHARE] if drain else [gates.SHARE]
    assert found.then == "; ".join(then)


@pytest.mark.parametrize(
    ("vector_p99_s", "then"),
    [(300.0, [gates.SHARE]), (900.0, [gates.DRAIN, gates.SHARE])],
    ids=["vector-in-time", "vector-late"],
)
def test_visibility_names_the_drain_only_for_a_late_vector(vector_p99_s, then) -> None:
    # Unembedded documents explain a late vector, not a slow write, whose remedy stays.
    results = passing_results()
    results["visibility"] |= {
        "vector_p99_s": vector_p99_s,
        "write_p99_ms": 5000.0,
        "unseen": 3,
        "drain_failed_passes": 1,
    }

    found = _line("visibility", results)

    assert found.verdict == "fail"
    assert found.then == "; ".join(then)


@pytest.mark.parametrize(
    "held",
    [
        {"code": "BACKEND_UNAVAILABLE", "refused_s": 1.0, "retried": True},
        {"code": "writer_starting", "refused_s": 9.0, "retried": True},
        {"code": "writer_starting", "refused_s": 2.0, "retried": False},
    ],
    ids=["other-code", "refused-late", "not-retried"],
)
def test_a_failed_holder_check_names_the_writers_lease_take(held) -> None:
    # The check times the writer's take of a dead holder's lease, which no embedder share
    # changes.
    results = passing_results()
    results["visibility"]["holder_killed"] = held

    found = _line("visibility", results)

    assert found.verdict == "fail" and found.then == gates.HOLDER
    results["visibility"]["write_p99_ms"] = 5000.0
    assert _line("visibility", results).then == f"{gates.SHARE}; {gates.HOLDER}"


PARALLELISM = "more restore parallelism"


@pytest.mark.parametrize(
    ("change", "then"),
    [
        ({"hours": 30.0}, PARALLELISM),
        ({"shard_recovery_hours": 25.0}, PARALLELISM),
        ({"acknowledged_lost": 1}, gates.RESTORE_LOST),
        ({"erased_back": 2, "hours": 30.0}, f"{PARALLELISM}; {gates.RESTORE_LOST}"),
        # Never measured: it fails, yet shows no loss for a remedy to answer.
        ({"acknowledged_lost": None}, ""),
    ],
    ids=["hours", "shard-recovery", "lost", "erased-back-and-hours", "lost-not-measured"],
)
def test_backup_names_parallelism_for_its_times_and_the_loss_for_a_counted_loss(
    change, then
) -> None:
    results = passing_results()
    results["backup"] |= change

    found = _line("backup", results)

    assert (found.verdict, found.then) == ("fail", then)


@pytest.mark.parametrize(
    ("a", "b", "said"),
    [
        (1, 1, ["1 document", "1 drain pass", "1 answer", "1 query", "1 statement", "1 part"]),
        (
            2,
            3,
            ["2 documents", "3 drain passes", "2 answers", "2 queries", "3 statements", "2 parts"],
        ),
    ],
    ids=["one", "many"],
)
def test_a_count_of_one_is_singular(a, b, said) -> None:
    documents, passes, answers, queries, statements, parts = said
    results = passing_results()
    results["visibility"] |= {"vector_p99_s": 900.0, "unseen": a, "drain_failed_passes": b}
    detail = _line("visibility", results).checks[0].detail
    assert detail.endswith(f"; {documents} unseen, {passes} failed")

    results = passing_results()
    for row in results["searches"]:
        if row["cache"] == "cold" and row["class"] == "org" and row["share"] == 0.01:
            row["unmarked_short"] = a
    checks = {c.name: c for c in _line("cold", results).checks}
    assert checks["cold org"].detail == f"{answers} short with no coverage note"

    results["lexical"]["failed"] = {"0.01": a}
    checks = {c.name: c for c in _line("lexical", results).checks}
    assert checks["recall at f=0.01"].detail == f"0.9700, {queries} failed"

    results = passing_h1()
    results["latency"] |= {"partial_answers": a, "failed_statements": b}
    checks = {c.name: c for c in _h1_line("latency", results).checks}
    assert checks["timed answers whole"].detail == f"{answers} lost a part, {statements} failed"

    results = passing_h2()
    results["latency"]["parts"] = a
    checks = {c.name: c for c in _h2_line("latency", results).checks}
    assert checks[f"at least {gates.PARTS} parts a partition"].detail == parts


@pytest.mark.parametrize(
    ("name", "key", "value"),
    [
        ("statements", "statements", {"content.search": 4, "content.write": 5}),
        ("clickhouse_only", "clickhouse_only", {"shapes": "pass", "reads": {"m": [4, 5]}}),
        ("leakage", "leakage", {"cross_org_reads": 1, "ran": 38, "left_out": []}),
        ("leakage", "leakage", {"cross_org_reads": 0, "ran": 37, "left_out": ["test_x"]}),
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
        (
            "visibility",
            "visibility",
            {
                "vector_p99_s": 300.0,
                "write_p99_ms": 400.0,
                "holder_killed": {"code": "writer_starting", "refused_s": 9.0, "retried": True},
            },
        ),
        (
            "permissions",
            "permissions",
            {
                "drained_s": 1200.0,
                "gap_fails_closed": False,
                "reset_fails_closed": True,
                "listing_rate": 50.0,
            },
        ),
        ("migration", "migration", {"hours": 30.0, "trained": True, "codes_written": True}),
        ("restore", "restore", {**passing_results()["restore"], "serving_s": 5 * 3600.0}),
        ("restore", "restore", {**passing_results()["restore"], "acknowledged_lost": 1}),
        ("restore", "restore", {**passing_results()["restore"], "replica_serving_s": 900.0}),
        ("backup", "backup", {**passing_results()["backup"], "hours": 30.0}),
        ("backup", "backup", {**passing_results()["backup"], "erased_back": 2}),
        ("backup", "backup", {**passing_results()["backup"], "shard_recovery_hours": 25.0}),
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

    for rung in (local, h1, h2, h3):
        for name in rung.gates:
            if not gates.GATES[name].elsewhere:
                assert callable(gates.line_of(name, rung.name)), (rung.name, name)
    assert all(gate in gates.RUNGS[rung].gates for gate, rung in gates.RUNG_LINES)
    assert {"cost", "lexical", "restore", "backup", "org_fanout"} <= set(h2.gates)
    assert "cost" not in h1.gates and "cost" not in h3.gates
    assert "latency" in h2.gates and "latency" not in h3.gates
    for rung in (local, h1, h2, h3):
        assert {"faults", "leakage", "statements"} <= set(rung.gates)
    assert {"moves", "org_deletion", "generator"} <= set(h3.gates)
    assert "generator" not in set(local.gates) | set(h1.gates) | set(h2.gates)
    assert local.leakage == h1.leakage == gates.LEAKAGE_BASE
    assert h2.leakage == h3.leakage == (*gates.LEAKAGE_BASE, gates.LEAKAGE_RESTORE)
    assert [r.chunks // r.documents for r in (local, h1, h2, h3)] == [8, 8, 8, 8]


def test_gates_another_harness_reports_point_to_one_that_exists() -> None:
    for gate in gates.GATES.values():
        if gate.elsewhere:
            assert (ROOT / gate.elsewhere).is_file(), gate.elsewhere


def test_needs_are_held_by_importable_modules_only() -> None:
    needs = {n for g in gates.GATES.values() for n in g.needs}
    needs |= {n for r in gates.RUNGS.values() for n in r.needs}

    # A renamed module fails here rather than holding its gates back unseen.
    assert [n.label for n in needs if n.module and not n.held()] == []
    assert [n.label for n in needs if not n.module] == [gates.CUTOVER.label]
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


def test_rungs_refuse_to_start_without_what_they_need(monkeypatch) -> None:
    for name in ("L", "H1", "H2"):
        assert gates.refusal(gates.RUNGS[name]) is None
    assert gates.refusal(gates.RUNGS["H3"]) == f"rung H3 needs {gates.CUTOVER.label}"

    h2 = gates.RUNGS["H2"]
    assert {gates.MASKING, gates.ERASURE_AT_SCALE, gates.BACKUPS} <= set(h2.needs)
    monkeypatch.setattr(gates.Need, "held", lambda self: self is not gates.BACKUPS)
    assert gates.refusal(h2) == f"rung H2 needs {gates.BACKUPS.label}"


def test_h3_needs_what_h2_needs_since_its_moves_mask_and_its_org_deletion_erases() -> None:
    h3 = gates.RUNGS["H3"].needs

    assert set(gates.RUNGS["H2"].needs) <= set(h3)
    assert gates.CUTOVER in h3 and gates.MOVES in h3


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


# Rung L's gates whose figures read the generator's neighbourhoods, and those that do not.
LOAD_AT_L = ("cold", "cost", "end_to_end", "exhaustive", "latency", "lexical")
JUDGED_AT_L = (
    "clickhouse_only",
    "erasure_lookup",
    "faults",
    "get",
    "keyed_reads",
    "leakage",
    "statements",
    "transitions",
    "write_chain",
)


def test_the_load_gates_are_rung_ls_that_read_the_generators_neighbourhoods() -> None:
    assert tuple(sorted(n for n, g in gates.GATES.items() if g.load)) == LOAD_AT_L
    assert {g.load for g in gates.GATES.values() if g.load} == {("L",)}
    assert set(JUDGED_AT_L) <= set(gates.RUNGS["L"].gates)
    # The checks a load gate judges are its line's.
    judged = {n: g.judged for n, g in gates.GATES.items() if g.judged}
    assert judged == {
        "end_to_end": (gates.LISTS_PROBED, gates.INGESTING),
        "cold": (gates.COLD_ORG,),
    }
    for name, checks in judged.items():
        assert set(checks) <= {c.name for c in _line(name, passing_results()).checks}


def _failing_figures() -> dict[str, Any]:
    """A rung L whose load gates' figures, every one measured, fail their lines, and whose
    checks that read no neighbourhood pass."""
    results = passing_results()
    for row in results["searches"]:
        row.update(recall=0.5, p99_ms=5000.0)
    results["exhaustive"]["setting"] = 1
    results["lexical"]["recall"] = dict.fromkeys(results["lexical"]["recall"], 0.5)
    results["cost"]["components"] = dict.fromkeys(gates.COST_COMPONENTS, 1e9)
    return results


def test_at_rung_l_a_load_gates_figures_are_recorded_where_its_line_fails_them(
    monkeypatch,
) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = _failing_figures()

    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, model)}

    for name in LOAD_AT_L:
        line = _line(name, results)
        # The latency line records its figures at L whatever they are.
        assert line.verdict == ("recorded" if name == "latency" else "fail"), name
        judged = gates.GATES[name].judged
        for c, was in zip(found[name].checks, line.checks, strict=True):
            if was.name in judged:
                assert c == was
            else:
                detail = f"{gates.LOAD}; {was.verdict}" + (f": {was.detail}" if was.detail else "")
                assert c == gates.Check(was.name, "recorded", detail)
        assert found[name].then == ""
    # The two gates with checks that read no neighbourhood pass on them.
    assert {n: found[n].verdict for n in LOAD_AT_L} == {
        **dict.fromkeys(LOAD_AT_L, "recorded"),
        "end_to_end": "pass",
        "cold": "pass",
    }
    assert gates.rung_verdict(list(found.values())) == "pass"
    # The same lines judge where the generator is not the corpus.
    hosted = {r.gate: r for r in gates.judge(gates.RUNGS["H2"], results, model)}
    assert hosted["lexical"].verdict == "fail"


def _writer_slow(results: dict[str, Any]) -> None:
    results["ingest"]["docs_per_s"] = 0.1


def _writer_stopped(results: dict[str, Any]) -> None:
    for row in results["searches"]:
        row["ingesting"] = False


def _slice_read_whole(results: dict[str, Any]) -> None:
    for row in results["searches"]:
        row["paths"] = {"ns0": "exhaustive"}


def _org_answers_short(results: dict[str, Any]) -> None:
    for row in results["searches"]:
        if row["class"] == "org":
            row["unmarked_short"] = 3


@pytest.mark.parametrize(
    ("gate", "check", "change"),
    [
        ("end_to_end", gates.INGESTING, _writer_slow),
        ("end_to_end", gates.INGESTING, _writer_stopped),
        ("end_to_end", gates.LISTS_PROBED, _slice_read_whole),
        ("cold", gates.COLD_ORG, _org_answers_short),
    ],
)
def test_at_rung_l_a_load_gates_checks_that_read_no_neighbourhood_are_judged(
    monkeypatch, gate, check, change
) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = _failing_figures()
    change(results)

    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, model)}

    assert found[gate].verdict == "fail"
    assert [c.name for c in found[gate].checks if c.verdict == "fail"] == [check]
    assert gates.rung_verdict(list(found.values())) == "fail"


# The load gates whose figures are judged on a hosted rung alone, by the rungs they are
# judged at.
HOSTED_ONLY = {"exhaustive": "H1", "latency": "H1", "lexical": "H2", "cost": "H2"}
NOT_MEASURED_AS_LOAD = f"{gates.LOAD}; not measured"


def test_at_rung_l_a_load_gates_figure_no_section_holds_is_recorded(monkeypatch) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = passing_results()
    for name in HOSTED_ONLY:
        del results[name]

    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, model)}

    for name in HOSTED_ONLY:
        assert found[name].verdict == "recorded", name
        assert {c.verdict for c in found[name].checks} == {"recorded"}
        assert NOT_MEASURED_AS_LOAD in {c.detail for c in found[name].checks}, name
    assert gates.rung_verdict(list(found.values())) == "pass"


def _rows_left_out(cls: str, cache: str | None = None) -> Any:
    """Takes out the searches of `cls`, of `cache` alone when given."""

    def change(results: dict[str, Any]) -> None:
        results["searches"] = [
            r
            for r in results["searches"]
            if r["class"] != cls or (cache is not None and r["cache"] != cache)
        ]

    return change


@pytest.mark.parametrize(
    ("gate", "check", "change"),
    [
        ("end_to_end", gates.INGESTING, lambda results: results.pop("ingest")),
        ("end_to_end", gates.LISTS_PROBED, _rows_left_out("one")),
        ("cold", gates.COLD_ORG, _rows_left_out("org", "cold")),
    ],
)
def test_at_rung_l_a_judged_check_no_section_holds_still_fails_as_not_measured(
    monkeypatch, gate, check, change
) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = passing_results()
    change(results)

    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, model)}

    assert found[gate].verdict == "fail"
    failed = [c for c in found[gate].checks if c.verdict == "fail"]
    assert failed == [gates.Check(check, "fail", "not measured")]
    assert gates.rung_verdict(list(found.values())) == "fail"


def test_at_rung_l_a_figure_a_load_gate_does_not_judge_is_recorded_when_missing(
    monkeypatch,
) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = passing_results()
    _rows_left_out("one", "cold")(results)

    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, model)}

    assert gates.Check("cold one", "recorded", NOT_MEASURED_AS_LOAD) in found["cold"].checks
    assert found["cold"].verdict == "pass"  # on the whole org's coverage notes
    assert gates.rung_verdict(list(found.values())) == "pass"


@pytest.mark.parametrize(("name", "rung"), sorted(HOSTED_ONLY.items()))
def test_a_load_gates_section_missing_on_the_hosted_rung_that_judges_it_fails(
    monkeypatch, name, rung
) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = passing_h1() if rung == "H1" else passing_h2()
    found = {r.gate: r for r in gates.judge(gates.RUNGS[rung], results, model)}
    assert found[name].verdict == "pass"
    del results[name]

    found = {r.gate: r for r in gates.judge(gates.RUNGS[rung], results, model)}

    assert found[name].verdict == "fail"
    assert "not measured" in {c.detail for c in found[name].checks if c.verdict == "fail"}
    assert gates.rung_verdict(list(found.values())) == "fail"


@pytest.mark.parametrize("name", JUDGED_AT_L)
def test_at_rung_l_a_gate_that_reads_no_neighbourhood_judges_as_written(monkeypatch, name) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    model = gates.Model.from_json(passing_model())
    results = passing_results()
    del results[name]

    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, model)}

    assert found[name].verdict == "fail"
    assert gates.rung_verdict(list(found.values())) == "fail"


def test_judge_h3_on_its_own_lines_with_moves_and_org_deletion_held_until_they_exist(
    monkeypatch,
) -> None:
    model = gates.Model.from_json({**passing_model(), "spend": {"H3": 10_000.0}})
    monkeypatch.setattr(gates.Need, "held", lambda self: self is not gates.MOVES)

    found = {r.gate: r for r in gates.judge(gates.RUNGS["H3"], passing_h3(), model)}

    assert {found[g].verdict for g in ("moves", "org_deletion")} == {"held"}
    assert found["moves"].checks[0].detail == f"waits for {gates.MOVES.label}"
    monkeypatch.setattr(gates.Need, "held", lambda self: True)
    found = {r.gate: r for r in gates.judge(gates.RUNGS["H3"], passing_h3(), model)}

    assert gates.rung_verdict(list(found.values())) == "pass", [
        (r.gate, c) for r in found.values() for c in r.checks if c.verdict == "fail"
    ]
    assert set(found) == {*gates.RUNGS["H3"].gates, "spend"}
    assert "control cell: unwraps" in {c.name for c in found["statements"].checks}
    assert found["spend"].checks[0].detail == (
        "$9,000 over 240.0 h against the line's $10,000 (rung H3: $9,000)"
    )


def test_a_generator_lighter_than_real_rows_fails_h3_and_a_failed_slope_does_not(
    monkeypatch,
) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: True)
    model = gates.Model.from_json(passing_model())
    results = passing_h3()
    results["generator"]["slope"] = {"verdict": "fail", "detail": "0.08 apart"}

    found = {r.gate: r for r in gates.judge(gates.RUNGS["H3"], results, model)}

    assert found["generator"].verdict == "pass"
    assert gates.rung_verdict(list(found.values())) == "pass"
    results["generator"]["tables"][0]["bytes"] = 1.0
    found = {r.gate: r for r in gates.judge(gates.RUNGS["H3"], results, model)}

    assert found["generator"].verdict == "fail"
    assert "lighter than real ones" in found["generator"].then
    assert {found[g].verdict for g in ("moves", "org_deletion")} == {"pass"}
    assert gates.rung_verdict(list(found.values())) == "fail"


def test_judge_h2_on_its_own_lines_with_restore_and_backup_held_until_they_exist(
    monkeypatch,
) -> None:
    model = gates.Model.from_json(passing_model())
    monkeypatch.setattr(gates.Need, "held", lambda self: self is not gates.BACKUPS)

    found = {r.gate: r for r in gates.judge(gates.RUNGS["H2"], passing_h2(), model)}

    assert {found[g].verdict for g in ("restore", "backup")} == {"held"}
    assert found["restore"].checks[0].detail == f"waits for {gates.BACKUPS.label}"
    monkeypatch.setattr(gates.Need, "held", lambda self: True)
    found = {r.gate: r for r in gates.judge(gates.RUNGS["H2"], passing_h2(), model)}
    assert gates.rung_verdict(list(found.values())) == "pass", [
        (r.gate, c) for r in found.values() for c in r.checks if c.verdict == "fail"
    ]
    assert found["org_fanout"].verdict == "pass"
    assert "E6: one" in {c.name for c in found["latency"].checks}
    assert found["spend"].checks[0].detail == (
        "$30,000 over 200.0 h against the line's $40,000 (rung H2, real corpus: $30,000)"
    )


def test_judge_h1_on_its_own_lines_with_the_spend_beside_them() -> None:
    model = gates.Model.from_json(passing_model())

    found = {r.gate: r for r in gates.judge(gates.RUNGS["H1"], passing_h1(), model)}

    assert gates.rung_verdict(list(found.values())) == "pass", [
        (r.gate, c) for r in found.values() for c in r.checks if c.verdict == "fail"
    ]
    assert "held" not in {r.verdict for r in found.values()}
    assert "32 threads" in {c.name for c in found["latency"].checks}
    assert found["spend"].checks[0].detail == (
        "$9,000 over 30.0 h against the line's $10,000 (rung H1, real corpus: $6,000; rung H1, "
        "generator corpus: $3,000)"
    )
    assert "spend" not in {r.gate for r in gates.judge(gates.RUNGS["L"], passing_h1(), model)}


def test_h1_fails_its_permissions_erasure_passes_and_migration_until_they_are_measured() -> None:
    model = gates.Model.from_json(passing_model())
    results = passing_h1()
    unmeasured = ("permissions", "erasure_passes", "migration")
    for name in unmeasured:
        del results[name]

    found = {r.gate: r for r in gates.judge(gates.RUNGS["H1"], results, model)}

    assert gates.rung_verdict(list(found.values())) == "fail"
    for name in unmeasured:
        assert found[name].verdict == "fail"
        assert [c.detail for c in found[name].checks] == ["not measured"]


def test_spend_not_logged_fails_and_no_line_says_so() -> None:
    model = gates.Model.from_json({})

    assert gates.spend("H1", {}, model).checks[0].detail == "not measured"
    kept = {"what": "services kept until dropped: svc-w, svc-s", "hours": 0.5, "dollars": 6.0}
    found = gates.spend("H1", {"spend": [{"hours": 1.0, "dollars": 300.0}, kept]}, model)
    assert (found.verdict, found.checks[0].detail) == (
        "recorded",
        "$306 over 1.5 h, no line in the model (a run: $300; services kept until dropped: "
        "svc-w, svc-s: $6)",
    )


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
    assert model.filtered_rows[0.001] == 1100.0
    assert (model.narrowest_draws, model.part_versions) == (NARROWEST_DRAWS, 4)
    assert model.merge_rates == {"vectors": 1.1e6}
    assert model.spend == {"H1": 10_000.0, "H2": 40_000.0}
    assert model.contention["E6"]["busy threads"]["org"] == (165.0, 550.0)
    assert model.org_classes[20.0] == {c: 700.0 for c in gates.CLASSES}
    assert (model.peak_rate, model.neighbours, model.largest_org_pb) == (100.0, 2, 5.0)
    assert model.control_cell_ms == {"unwraps": 0.3}
    assert gates.Model.from_json({}) == gates.Model()


# --- rung H3 ------------------------------------------------------------------------------
MOVE_REMEDIES = (
    "another delta pass before the leases; "
    "the source copy is kept until the target's next verified backup"
)


@pytest.mark.parametrize(
    ("change", "check", "then"),
    [
        ({"write_pause_s": 301.0}, "a whole namespace's write pause", MOVE_REMEDIES),
        (
            {"split_pause_s": 3601.0},
            "a split's write pause",
            f"the split's target given writer replicas of {gates.RECOVERY_VCPU} vCPU in all "
            "before its step 4, and its move run with knowledge_content_recount_now_concurrency "
            f"at its default {gates.POOLED_RUN['concurrency']}",
        ),
        (
            {"split_erasures_unfinished": 1},
            "erasures during a split's pause left unfinished",
            "find why an erasure during the split's pause did not finish",
        ),
        (
            {"target_lost": {"acknowledged_lost": 2}},
            "a move, then its target lost and restored",
            MOVE_REMEDIES,
        ),
        (
            {"org_move": {"acknowledged_lost": 1, "held_versions_lost": 0}},
            "an org move across the authority switch",
            MOVE_REMEDIES,
        ),
        (
            {"org_move": {"acknowledged_lost": 0, "held_versions_lost": 3}},
            "held versions after the org move",
            MOVE_REMEDIES,
        ),
        ({"restore_waited": False}, "a per-org restore during step 9 waits it out", MOVE_REMEDIES),
    ],
)
def test_moves_fail_each_check_off_its_line_with_its_own_remedy(change, check, then) -> None:
    results = passing_results()
    results["moves"] = {**results["moves"], **change}

    found = _line("moves", results)

    assert found.verdict == "fail"
    assert [c.name for c in found.checks if c.verdict == "fail"] == [check]
    assert found.then == then


def test_moves_judge_a_splits_pause_against_its_own_bound() -> None:
    results = passing_results()
    results["moves"]["split_pause_s"] = 3599.0

    found = _line("moves", results)

    checks = {c.name: c for c in found.checks}
    assert found.verdict == "pass"
    assert checks["a split's write pause"].detail == "3,599.0 s against 3,600.0 s"
    assert checks["a split's recount rate"] == gates.Check(
        "a split's recount rate", "recorded", "16,000,000 postings a second"
    )


def test_moves_need_each_case_measured() -> None:
    results = passing_results()
    results["moves"] = {"write_pause_s": 30.0}

    found = _line("moves", results)

    assert [c.name for c in found.checks if c.detail == "not measured"] == [
        "a split's write pause",
        "a split's recount rate",
        "erasures during a split's pause left unfinished",
        "a move, then its target lost and restored",
        "an org move across the authority switch",
        "held versions after the org move",
        "a per-org restore during step 9 waits it out",
    ]


def test_org_deletion_records_its_times_and_judges_what_it_leaves() -> None:
    found = _line("org_deletion", passing_results())

    recorded = {c.name: c.detail for c in found.checks if c.verdict == "recorded"}
    assert recorded == {
        "unreadable at the key commit": "2 s",
        "the shard step done": "400 s",
        "every object deleted": "9,000 s",
    }
    assert found.verdict == "pass"


@pytest.mark.parametrize(
    ("change", "check", "detail"),
    [
        ({"served_after_unreadable": 4}, "hits served after the key commit", "4"),
        (
            {"cached_bytes_at_done": {"replica-0": 0, "replica-1": 4096}},
            "every dedicated replica's cache empty at done",
            "still cached on replica-1",
        ),
        (
            {"cached_bytes_at_done": {}},
            "every dedicated replica's cache empty at done",
            "not measured",
        ),
        ({"dropped_s": None}, "the shard step done", "not measured"),
    ],
)
def test_org_deletion_fails_each_check_off_its_line(change, check, detail) -> None:
    results = passing_results()
    results["org_deletion"] = {**results["org_deletion"], **change}

    found = _line("org_deletion", results)

    assert found.verdict == "fail"
    [failed] = [c for c in found.checks if c.verdict == "fail"]
    assert (failed.name, failed.detail) == (check, detail)
    assert "the shard step reports done only once every replica's cache is empty" in found.then


def _bytes_line(measured: list[dict[str, Any]]) -> gates.GateResult:
    results = passing_results()
    results["generator"]["tables"] = measured
    return _line("generator", results)


def _name(table: str, n: float) -> str:
    return f"{table}: bytes a {'head' if table == 'heads' else 'chunk'} at {n:.3g} chunks"


def test_h3s_generator_gate_passes_with_rows_at_least_as_heavy_as_real_ones() -> None:
    found = _line("generator", passing_results())

    assert found.verdict == "pass"
    judged = [(c.name, c.detail) for c in found.checks if c.verdict != "recorded"]
    assert judged == [
        (_name(t, n), "120.0 against 99.0, 1% under the real corpus's 100.0")
        for n in CHECKPOINTS
        for t in gates.BYTES_TABLES
    ]
    # Equal is enough, and so is a table within the band under real's; a checkpoint one
    # source alone measured, or rung H2's, is not compared.
    within = 100.0 * (1 - gates.BYTES_BAND / 2)
    equal = [
        *checkpoint_bytes(fits.GENERATOR, 1e5, within),
        *checkpoint_bytes(fits.SELF_HOSTED, 1e5, 100.0),
        *checkpoint_bytes(fits.GENERATOR, 1e7, 10.0),
        *checkpoint_bytes(fits.SELF_HOSTED, 1e6, 200.0, rung="H2"),
    ]
    found = _bytes_line(equal)
    assert found.verdict == "pass"
    assert {c.name for c in found.checks if c.verdict == "pass"} == {
        _name(t, 1e5) for t in gates.BYTES_TABLES
    }


def test_h3s_generator_gate_weighs_heads_by_the_head_and_the_others_by_the_chunk() -> None:
    # Real documents of half the generator's chunks: a head weighs as much from either,
    # though the real corpus has twice the heads a chunk.
    measured = [
        *checkpoint_bytes(fits.GENERATOR, 1e5, 100.0, chunks_a_document=10.0),
        *checkpoint_bytes(fits.SELF_HOSTED, 1e5, 100.0, chunks_a_document=5.0),
    ]
    found = _bytes_line(measured)

    assert found.verdict == "pass"
    assert dict((c.name, c.detail) for c in found.checks)[_name("heads", 1e5)] == (
        "100.0 against 99.0, 1% under the real corpus's 100.0"
    )
    # Postings hold 40 rows a chunk, and are weighed by the chunk all the same.
    assert gates.bytes_a_row({r["table"]: r for r in measured[: len(gates.BYTES_TABLES)]}) == (
        dict.fromkeys(gates.BYTES_TABLES, 100.0)
    )


@pytest.mark.parametrize("table", gates.BYTES_TABLES)
def test_h3s_generator_gate_fails_on_one_table_lighter_than_real_past_the_band(
    table: str,
) -> None:
    measured = [
        *checkpoint_bytes(fits.GENERATOR, 1e5, 100.0),
        *checkpoint_bytes(fits.SELF_HOSTED, 1e5, 100.0),
    ]
    lighter = next(r for r in measured if r["table"] == table)
    lighter["bytes"] *= 1 - 2 * gates.BYTES_BAND

    found = _bytes_line(measured)

    assert found.verdict == "fail"
    assert [(c.name, c.detail) for c in found.checks if c.verdict == "fail"] == [
        (_name(table, 1e5), "98.0 against 99.0, 1% under the real corpus's 100.0")
    ]
    assert "lighter than real ones" in found.then
    # A table one source did not measure at a shared checkpoint fails as not measured, and
    # without the vectors' rows so does every table weighed by the chunk.
    measured.remove(lighter)
    missing = [(c.name, c.detail) for c in _bytes_line(measured).checks if c.verdict == "fail"]
    chunks = table == "vectors"
    assert missing == [
        (_name(t, 1e5), "not measured")
        for t in gates.BYTES_TABLES
        if t == table or (chunks and t != "heads")
    ]


@pytest.mark.parametrize(
    "measured",
    [
        [],
        checkpoint_bytes(fits.GENERATOR, 1e5, 100.0),
        [
            *checkpoint_bytes(fits.GENERATOR, 1e5, 100.0),
            *checkpoint_bytes(fits.SELF_HOSTED, 1e6, 100.0),
        ],
        [
            *checkpoint_bytes(fits.GENERATOR, 1e5, 100.0),
            *checkpoint_bytes(fits.SELF_HOSTED, 1e5, 1.0, "H2"),
        ],
    ],
)
def test_h3s_generator_gate_fails_with_no_checkpoint_both_h1_sources_measured(measured) -> None:
    found = _bytes_line(measured)

    assert found.verdict == "fail"
    assert [(c.name, c.detail) for c in found.checks if c.verdict == "fail"] == [
        ("bytes a row", "no checkpoint both measured")
    ]


def test_h3s_generator_gate_records_the_rigs_checks_and_the_slope_beside_it() -> None:
    results = passing_results()
    section = results["generator"]
    section["generator_check"][1] = {
        "name": fits.GENERATOR_FIGURES[0],
        "verdict": "fail",
        "detail": "outside",
    }
    del section["filtered_check"]
    section["slope"] = {"verdict": "fail", "detail": "0.08 apart"}

    found = _line("generator", results)

    assert found.verdict == "pass"
    recorded = {c.name: c.detail for c in found.checks if c.verdict == "recorded"}
    assert recorded == {
        fits.CALIBRATED: "pass: inside",
        fits.GENERATOR_FIGURES[0]: "fail: outside",
        **{name: "pass: inside" for name in fits.GENERATOR_FIGURES[1:]},
        **dict.fromkeys(fits.FILTERED_FIGURES, "not measured"),
        gates.GENERATOR_SLOPE: "fail: 0.08 apart",
    }


def test_h3_statements_record_the_control_cells_cost_beside_the_estimates() -> None:
    found = _h3_line("statements", passing_h3())

    assert found.verdict == "pass"
    details = {c.name: c.detail for c in found.checks if c.verdict == "recorded"}
    assert details == {
        "control cell: unwraps": "2,000 a second, 0.3 ms of CPU each against the estimate's 0.3 ms",
        "control cell: lease renewals": "2,000 a second, 0.3 ms of CPU each, no estimate in the model",
        "control cell: batch statements": "2,000 a second, 0.3 ms of CPU each, no estimate in the model",
    }


def test_h3_statements_need_the_control_cell_and_keep_the_op_counts() -> None:
    results = passing_h3()
    del results["control_cell"]["lease renewals"]
    results["statements"] = {"content.search": 4, "content.write": 5}

    found = _h3_line("statements", results)

    failed = {c.name: c.detail for c in found.checks if c.verdict == "fail"}
    assert failed == {
        "control cell: lease renewals": "not measured",
        "content.search": "4 against 3",
    }
    assert found.then == "fix the change that added statements"
