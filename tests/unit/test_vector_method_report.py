"""A vector scope's threshold report: its share of its serving method's threshold, the
state that moves with hysteresis, whether its graph helps, and the methods recommended."""

from __future__ import annotations

from dataclasses import replace
from typing import get_args

import pytest

from server.knowledge.domain import vector_method_report as r
from server.knowledge.domain.vector_search_option import NO_RECOMMENDATION, report_detail

SCAN = {"documents": 2_200_000, "memory": 1_070_000, "code": 1_070_000}
EXACT = {"documents": 300_000, "memory": 160_000, "code": 160_000}
GiB = 1024**3

T = r.Thresholds(
    scan_rows=SCAN,  # type: ignore[arg-type]
    exact_rows=EXACT,  # type: ignore[arg-type]
    report=0.8,
    check=1.0,
    clear=0.5,
    not_helping=0.5,
    min_rows=200_000,
    graph_memory=8 * GiB,
    part_budget=2_500,
)


def facts(**kw: object) -> r.ScopeFacts:
    base: dict[str, object] = {
        "org": "acme",
        "namespace": "support",
        "cls": "memory",
        "scope": "shared",
        "kind": "memory",
        "configured": "codes_first",
        "serving": "codes_first",
        "scan": "codes_first",
        "graphed": True,
        "graph_refused": None,
        "rows": 500_000,
        "graph_built": False,
        "model_bytes": GiB,
        "rebuild_s": 2_400.0,
    }
    return r.ScopeFacts(**(base | kw))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("prev", "share", "state"),
    [
        ("clear", 0.79, "clear"),
        ("clear", 0.8, "report"),
        ("clear", 1.0, "over"),
        ("over", 0.95, "report"),
        ("report", 0.6, "report"),
        ("report", 0.49, "clear"),
        ("report", 1.2, "over"),
    ],
)
def test_the_state_moves_with_hysteresis(prev: r.ReportState, share: float, state: str) -> None:
    assert r.next_state(prev, share, T) == state


def test_a_scan_scope_reads_the_share_of_its_serving_methods_threshold() -> None:
    assert r.method_share(facts(rows=856_000), T) == (0.8, "vector_rows")
    exact = facts(configured="exact", serving="exact", rows=80_000)
    assert r.method_share(exact, T) == (0.5, "vector_rows")


def test_only_the_methods_a_share_is_measured_for_are_judged() -> None:
    """An `ivf` read scans the clusters it probes, which the scope's rows do not bound:
    no share is measured for it, and no recommendation names it."""
    assert r.JUDGED == {"exact", "codes_first", "hnsw"}
    past = facts(cls="documents", scope="", kind="namespace", serving="exact", rows=2_400_000)
    assert set(r.judge(past, T, r.Prev()).recommended) <= r.JUDGED


def test_a_graph_scope_reads_its_largest_term() -> None:
    graph = facts(
        configured="hnsw",
        serving="hnsw",
        graph_built=True,
        loaded_bytes=2 * GiB,
        parts=2_000,
        rebuild_s=7_920.0,
    )
    assert r.method_share(graph, T) == (0.8, "graph_parts")
    assert r.method_share(replace(graph, loaded_bytes=7 * GiB), T) == (0.875, "graph_memory")
    assert r.method_share(replace(graph, parts=10, rebuild_s=79_200.0), T) == (1.0, "graph_rebuild")


def test_a_memory_scope_under_the_report_share_takes_its_conflict_checks_share() -> None:
    quiet = facts(rows=100_000, conflict_p95_ms=224.0)
    j = r.judge(quiet, T, r.Prev())
    assert (j.state, j.binding, j.share) == ("over", "conflict_scan", 1.12)
    # Past the report share the rows bind, whatever the conflict check's share.
    big = facts(rows=963_000, conflict_p95_ms=300.0)
    assert r.threshold_share(big, T) == (0.9, "vector_rows")
    # A document scope never reads one.
    doc = facts(cls="documents", scope="", kind="namespace", rows=100_000, conflict_p95_ms=900.0)
    assert r.threshold_share(doc, T)[1] == "vector_rows"


def test_the_projection_scales_the_class_target_by_the_share() -> None:
    j = r.judge(facts(rows=984_400), T, r.Prev())
    assert j.share == 0.92
    assert (j.projected_p95_ms, j.cpu_ms_per_search) == (230.0, 460.0)


def test_not_helping_opens_and_clears_on_a_built_graph() -> None:
    graph = facts(configured="hnsw", serving="hnsw", graph_built=True, rows=600_000)
    filtered = replace(graph, reads=200, filtered=120)
    assert r.not_helping_next(False, filtered, T)
    # Under 100 reads the share is unknown: it neither opens nor holds it open.
    assert not r.not_helping_next(False, replace(graph, reads=99, filtered=99), T)
    assert not r.not_helping_next(True, replace(graph, reads=99, filtered=99), T)
    # Open, it holds until the filtered share falls below half the cut.
    assert r.not_helping_next(True, replace(graph, reads=200, filtered=60), T)
    assert not r.not_helping_next(True, replace(graph, reads=200, filtered=40), T)
    # A graph that shrinks below half the minimum opens it.
    assert r.not_helping_next(False, replace(graph, rows=90_000), T)
    # A scope that no longer holds a graph clears it.
    assert not r.not_helping_next(True, replace(filtered, graph_built=False), T)


def test_a_new_namespace_below_the_graph_minimum_is_never_flagged() -> None:
    new = facts(
        cls="documents",
        scope="",
        kind="namespace",
        configured="hnsw",
        serving="codes_first",
        rows=50_000,
        reads=500,
        filtered=500,
    )
    j = r.judge(new, T, r.Prev())
    assert not j.not_helping and j.state == "clear" and not j.listed
    assert j.share == round(50_000 / 2_200_000, 4)


def test_the_binding_of_a_scope_whose_threshold_is_clear_is_the_not_helping_one() -> None:
    graph = facts(configured="hnsw", serving="hnsw", graph_built=True, rows=600_000, parts=5)
    j = r.judge(replace(graph, reads=200, filtered=180), T, r.Prev())
    assert (j.state, j.not_helping, j.binding) == ("clear", True, "filtered_share")
    assert r.judge(replace(graph, rows=90_000), T, r.Prev()).binding == "below_minimum"
    # Reported and not helping keeps the threshold's binding and its list.
    both = replace(graph, reads=200, filtered=180, parts=2_100)
    j = r.judge(both, T, r.Prev())
    assert (j.state, j.not_helping, j.binding) == ("report", True, "graph_parts")
    assert r.flags(j.state, j.not_helping) == ["method_threshold_passed", "method_not_helping"]
    assert j.recommended == ("codes_first",)
    assert r.flags("clear", False) == []


def test_a_graph_held_open_by_its_rows_binds_below_minimum() -> None:
    """A graph that opened below half the minimum and grew past it stays not helping
    while its rows are below the minimum: its rows bind, not a filtered share it never
    had."""
    graph = facts(configured="hnsw", serving="hnsw", graph_built=True, rows=150_000, parts=5)
    held = r.Prev(not_helping=True)
    j = r.judge(graph, T, held)
    assert (j.not_helping, j.binding, j.filtered_share) == (True, "below_minimum", None)
    # A filtered share past half the cut holds it open too, and then binds.
    j = r.judge(replace(graph, reads=200, filtered=60), T, held)
    assert (j.not_helping, j.binding) == (True, "filtered_share")
    j = r.judge(replace(graph, reads=200, filtered=40), T, held)
    assert (j.not_helping, j.binding) == (True, "below_minimum")
    # Opening, the filtered share binds only at the cut itself.
    small = replace(graph, rows=90_000, reads=200, filtered=60)
    assert r.judge(small, T, r.Prev()).binding == "below_minimum"
    assert r.judge(replace(small, filtered=100), T, r.Prev()).binding == "filtered_share"


def test_recommend_lists_served_methods_cheapest_first() -> None:
    j = r.judge(facts(rows=1_123_500), T, r.Prev())
    assert j.state == "over"
    # codes_first is the method set; the graph fits within the report share of its bounds.
    assert j.recommended == ("hnsw",)
    exact = facts(configured="exact", serving="exact", rows=150_000)
    assert r.judge(exact, T, r.Prev()).recommended == ("codes_first", "hnsw")
    # A class this release serves no graph for gets none.
    code = facts(
        cls="code",
        scope="",
        kind="namespace",
        graphed=False,
        configured="exact",
        serving="exact",
        rows=150_000,
    )
    assert r.judge(code, T, r.Prev()).recommended == ("codes_first",)


def test_recommend_names_a_default_graph_that_was_never_built() -> None:
    """A documents namespace whose `hnsw` is the class default serves the scan, since no
    graph is built until `hnsw` is set: past its threshold it is told `hnsw`, not the
    scan it already serves."""
    default = facts(
        cls="documents",
        scope="",
        kind="namespace",
        configured="hnsw",
        serving="codes_first",
        rows=2_000_000,
    )
    j = r.judge(default, T, r.Prev())
    assert j.state == "report" and j.recommended == ("hnsw",)
    # A built graph past its bounds is not told the graph it serves.
    built = replace(default, serving="hnsw", graph_built=True, parts=2_100)
    assert r.judge(built, T, r.Prev()).recommended == ()


@pytest.mark.parametrize("phase", ["queued", "building", "held"])
def test_recommend_never_names_a_graph_its_row_set_that_is_still_to_serve(
    phase: r.PendingBuild,
) -> None:
    """A set of `hnsw` over a row that holds it changes nothing until its build fails: the
    scope waiting on its graph is not told to set it again."""
    waiting = facts(
        cls="documents",
        scope="",
        kind="namespace",
        configured="hnsw",
        serving="codes_first",
        rows=2_000_000,
        pending_build=phase,
    )
    j = r.judge(waiting, T, r.Prev())
    assert j.state == "report" and j.recommended == ()
    # A failed build is no pending one: a set starts it again.
    assert r.judge(replace(waiting, pending_build=None), T, r.Prev()).recommended == ("hnsw",)


def test_recommend_names_the_class_scan_as_it_reads() -> None:
    """The scan a set of `brute_force` serves is the class's, `exact` on a column without
    a codec: a scope serving it is told no scan, and a graph past its bounds is weighed
    against the exact threshold."""
    uncoded = facts(cls="code", scope="", kind="namespace", configured="exact", serving="exact")
    uncoded = replace(uncoded, scan="exact", graphed=False, rows=150_000)
    j = r.judge(uncoded, T, r.Prev())
    assert j.state == "report" and j.recommended == ()
    graph = facts(
        cls="documents",
        scope="",
        kind="namespace",
        configured="hnsw",
        serving="hnsw",
        scan="exact",
        graph_built=True,
        rows=200_000,
        parts=2_100,
    )
    j = r.judge(graph, T, r.Prev())
    assert (j.state, j.binding, j.recommended) == ("report", "graph_parts", ("exact",))
    # Past the report share of the exact threshold, the scan is no recommendation.
    assert r.judge(replace(graph, rows=250_000), T, r.Prev()).recommended == ()


@pytest.mark.parametrize("why", get_args(r.GraphRefusal))
def test_a_graph_the_deployment_refuses_is_withheld_and_named(why: r.GraphRefusal) -> None:
    """A graph that would help but that a set would refuse is not recommended: the
    judgement names the refusal instead, beside any scan that helps."""
    default = facts(cls="documents", scope="", kind="namespace", configured="hnsw")
    default = replace(default, rows=2_000_000, graph_refused=why)
    j = r.judge(default, T, r.Prev())
    assert (j.state, j.recommended, j.graph_refused) == ("report", (), why)
    exact = facts(configured="exact", serving="exact", rows=150_000, graph_refused=why)
    j = r.judge(exact, T, r.Prev())
    assert (j.recommended, j.graph_refused) == (("codes_first",), why)
    # A graph that would not help is withheld for that, and names no refusal.
    filtered = r.judge(replace(default, reads=200, filtered=180), T, r.Prev())
    assert (filtered.recommended, filtered.graph_refused) == ((), None)
    assert r.judge(replace(default, graph_refused=None), T, r.Prev()).graph_refused is None


def test_recommend_names_no_graph_for_a_scope_no_graph_table_holds() -> None:
    chunks = facts(scope="chunks", graphed=False, rows=984_400)
    j = r.judge(chunks, T, r.Prev())
    assert j.state == "report" and j.recommended == ()


def test_recommend_gives_a_mirror_none_and_a_shadow_no_graph() -> None:
    mirror = facts(cls="documents", scope="mirror", kind="mirror", rows=2_100_000)
    assert r.judge(mirror, T, r.Prev()).recommended == ()
    shadow = facts(scope="derived", kind="derived", rows=1_000_000)
    assert "hnsw" not in r.judge(shadow, T, r.Prev()).recommended
    # A graph past the report share of its bounds is no recommendation.
    heavy = facts(rows=1_000_000, model_bytes=7 * GiB)
    assert r.judge(heavy, T, r.Prev()).recommended == ()


def test_with_every_index_off_the_rebuild_alone_weighs_a_graph() -> None:
    """No budget weighs a graph's bytes while every index is off: the graph is judged on
    its rebuild time, and the refusal the watch names withholds it."""
    off = replace(T, graph_memory=0)
    heavy = facts(rows=1_000_000, model_bytes=7 * GiB)
    assert r.graph_share_at(heavy, off) == pytest.approx(2_400.0 / r.REBUILD_BOUND_S)
    j = r.judge(replace(heavy, graph_refused="indexes_off"), off, r.Prev())
    assert (j.state, j.recommended, j.graph_refused) == ("report", (), "indexes_off")
    slow = replace(heavy, rebuild_s=70_000.0, graph_refused="indexes_off")
    assert r.judge(slow, off, r.Prev()).graph_refused is None


def test_a_not_helping_scope_whose_threshold_is_clear_is_told_the_class_scan() -> None:
    """Most of its reads scan already: it is told the class's scan whatever the scan's
    share, `exact` on a column without a codec."""
    graph = facts(configured="hnsw", serving="hnsw", graph_built=True, rows=600_000, parts=5)
    filtered = replace(graph, reads=200, filtered=180)
    j = r.judge(filtered, T, r.Prev())
    assert (j.state, j.recommended) == ("clear", ("codes_first",))
    j = r.judge(replace(filtered, scan="exact"), T, r.Prev())
    assert (j.state, j.recommended) == ("clear", ("exact",))


def test_the_incident_detail_names_the_recommendation_or_why_there_is_none() -> None:
    told = report_detail("vector_rows", 0.844, "codes_first", None, ["hnsw"], "shared", None, None)
    assert told == "84% of the codes_first row threshold; recommended: hnsw"
    mirror = report_detail("vector_rows", 0.92, "codes_first", None, [], "mirror", None, None)
    assert mirror == f"92% of the codes_first row threshold. {NO_RECOMMENDATION['mirror']}"
    other = report_detail("vector_rows", 1.3, "codes_first", None, [], "shared", None, None)
    assert other.endswith(NO_RECOMMENDATION["other"])
    assert "hnsw" not in mirror + other
    waiting = report_detail("vector_rows", 0.9, "codes_first", None, [], "", "building", None)
    assert waiting.endswith(NO_RECOMMENDATION["building"])
    refused = report_detail(
        "vector_rows", 0.9, "codes_first", None, [], "", None, "fleet_upgrading"
    )
    assert refused.endswith(NO_RECOMMENDATION["fleet_upgrading"])


def test_scan_cpu_shares_sum_to_at_most_one() -> None:
    shares = r.scan_cpu_shares({"a": 3.0, "b": 1.0, "c": 0.0})
    assert shares == {"a": 0.75, "b": 0.25, "c": 0.0}
    assert sum(r.scan_cpu_shares({i: 1.0 for i in range(7)}).values()) <= 1.0 + 1e-9
    assert r.scan_cpu_shares({"a": 0.0}) == {"a": 0.0}


def test_the_rate_counts_at_least_100_reads_so_it_never_falls_as_reads_grow() -> None:
    rates = [r.reads_per_hour(facts(reads=n), 3600) for n in (0, 99, 100, 150, 7200)]
    assert rates == [100.0, 100.0, 100.0, 150.0, 7200.0]
    assert r.reads_per_hour(facts(reads=7200), 7200) == 3600.0
