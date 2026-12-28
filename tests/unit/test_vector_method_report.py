"""A vector scope's threshold report: its share of its serving method's threshold, the
state that moves with hysteresis, whether its graph helps, whether a graph would serve
its searches, and the methods recommended."""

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
    ivf_probes=64,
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


def _ivf(**kw: object) -> r.ScopeFacts:
    """A documents namespace serving `ivf`."""
    base: dict[str, object] = {"configured": "ivf", "serving": "ivf"}
    return facts(cls="documents", scope="", kind="namespace", **(base | kw))


def test_an_ivf_scope_reads_its_probed_rows_or_its_cluster_cap() -> None:
    """An `ivf` read covers the rows of the clusters it probes: a scope's rows over its
    clusters, times its probes, against the scan threshold, or its clusters against the
    router's 32,768, whichever is larger."""
    probed = _ivf(rows=22_000_000, clusters=1_000, probes=80)
    assert r.method_share(probed, T) == (0.8, "vector_rows")
    # A scope at the cap binds it, whatever few rows its probes read.
    capped = _ivf(rows=400_000_000, clusters=32_768, probes=64)
    assert r.method_share(capped, T) == (1.0, "ivf_clusters")
    assert r.judge(capped, T, r.Prev()).state == "over"
    near = r.judge(replace(capped, clusters=27_034), T, r.Prev())
    assert (near.state, near.binding, near.share) == ("report", "ivf_clusters", 0.825)
    # A copy not yet clustered, or with no more clusters than probes, reads whole.
    whole = _ivf(rows=1_980_000)
    assert r.method_share(whole, T) == (0.9, "vector_rows")
    assert r.method_share(replace(whole, clusters=50, probes=64), T) == (0.9, "vector_rows")


def test_a_shadows_ivf_reads_within_each_label_set_it_clusters() -> None:
    """A derived shadow's read routes its probes within each clustered label set apart,
    priced for a reader of every set, and reads every other set whole, set 0 among them:
    a set of 3,000,000 rows in 300 clusters read at 80 probes takes 800,000 rows, which
    200,000 rows read whole keep under the report share and 2,000,000 take past the
    threshold. Two such sets take 800,000 rows each, not 80 probes of their 600 clusters
    together. Its clusters are told only where a build of them brings the read under the
    share, at the settings' 64 probes in each set: not for three such sets."""
    shadow = replace(_ivf(rows=3_200_000, clusters=300, probes=80), scope="derived", kind="derived")
    one = ((3_000_000, 300),)
    under = r.judge(replace(shadow, clustered_sets=one), T, r.Prev())
    assert (under.state, under.share) == ("clear", 0.4545)
    over = r.judge(replace(shadow, rows=5_000_000, clustered_sets=one), T, r.Prev())
    assert (over.state, over.binding, over.share) == ("over", "vector_rows", 1.2727)
    two = r.judge(
        replace(shadow, rows=6_200_000, clusters=600, clustered_sets=one * 2), T, r.Prev()
    )
    assert (two.state, two.share) == ("report", 0.8182)
    scanned = replace(shadow, configured="codes_first", serving="codes_first", clusters=0)
    told = replace(scanned, ivf_settable=True, ivf_build_clusters=300, ivf_build_sets=one)
    assert r.judge(told, T, r.Prev()).recommended == ("ivf",)
    big_set_0 = replace(told, rows=5_500_000)
    assert r.judge(big_set_0, T, r.Prev()).recommended == ()
    three = replace(told, rows=9_200_000, ivf_build_clusters=900, ivf_build_sets=one * 3)
    assert r.judge(three, T, r.Prev()).recommended == ()


def test_a_label_sets_read_is_cut_at_the_scan_threshold() -> None:
    """A read routed within a label set keeps as many of its probes as stay within the
    scan threshold, the nearest cluster at least, as the clamp does: 300 probes of 300
    clusters of 10,000 rows take 220 of them, and a set of 5,000,000 rows in two clusters
    one cluster of 2,500,000. A set with no rows or no cluster is read whole."""
    assert r.set_read(3_000_000, 300, 80, 2_200_000) == 800_000
    assert r.set_read(3_000_000, 300, 300, 2_200_000) == 2_200_000
    assert r.set_read(5_000_000, 2, 80, 2_200_000) == 2_500_000
    assert (r.set_read(0, 300, 80, 2_200_000), r.set_read(40, 0, 80, 2_200_000)) == (0, 40)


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
    # Memory's `chunks` follows the memory scopes: only a set of those changes its graph.
    chunks = replace(graph, scope="chunks", graphed=False, rows=90_000)
    assert not r.not_helping_next(False, chunks, T)
    assert not r.not_helping_next(True, replace(chunks, reads=200, filtered=180), T)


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
    # A memory scope at 1.05 of its threshold whose namespace's copy a build clusters:
    # 64 probes of 112 clusters read 0.6 of it.
    memory = facts(rows=1_123_500, ivf_settable=True, ivf_build_clusters=112)
    assert r.judge(memory, T, r.Prev()).recommended == ("hnsw", "ivf")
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


def test_recommend_names_default_clusters_that_were_never_built() -> None:
    """A documents namespace whose `ivf` is the class default serves the scan, since no
    clusters are built until `ivf` is set: past its threshold it is judged on the scan's
    rows and told `ivf`, not the scan it already serves."""
    default = facts(
        cls="documents",
        scope="",
        kind="namespace",
        configured="ivf",
        serving="codes_first",
        rows=3_000_000,
        ivf_settable=True,
        ivf_build_clusters=300,
        model_bytes=7 * GiB,
    )
    j = r.judge(default, T, r.Prev())
    assert (j.state, j.binding, j.share) == ("over", "vector_rows", 1.3636)
    assert j.recommended == ("ivf",)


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


def test_recommend_names_nothing_for_the_memory_chunks_scope() -> None:
    """No set writes memory's `chunks`: it follows the private and shared scopes, so it is
    told no method, whatever it serves."""
    chunks = facts(scope="chunks", graphed=False, rows=984_400)
    j = r.judge(chunks, T, r.Prev())
    assert j.state == "report" and j.recommended == ()
    # Its chunk graph serving past the part budget, or its scan past its exact threshold.
    graph = replace(chunks, configured="hnsw", serving="hnsw", graph_built=True, parts=2_100)
    assert r.judge(graph, T, r.Prev()).recommended == ()
    exact = replace(chunks, configured="exact", serving="exact", rows=150_000)
    assert r.judge(exact, T, r.Prev()).recommended == ()


def test_recommend_names_nothing_for_memorys_derived_scope() -> None:
    """No set writes memory's `derived` (`READ_ONLY`): the memory scan ranks a shadow's
    memories, so it is told no scan that differs from what it serves, where a documents
    shadow in the same state is told its own."""
    exact = {"configured": "exact", "serving": "exact", "scan": "codes_first", "rows": 280_000}
    memory = facts(scope="derived", kind="derived", **exact)
    j = r.judge(memory, T, r.Prev())
    assert j.state != "clear" and j.recommended == ()
    documents = replace(memory, cls="documents", rows=500_000)
    assert r.judge(documents, T, r.Prev()).recommended == ("codes_first",)


def test_recommend_names_ivf_where_its_clusters_would_bring_the_scope_under() -> None:
    """`ivf` comes after the scan and the graph, where a set of it would serve the scope
    and a read of the clusters a build of its rows trains, at the settings' probes, is
    below the report share: past the scan threshold, and where the graph would not fit."""
    big = facts(cls="documents", scope="", kind="namespace", configured="hnsw", rows=3_000_000)
    big = replace(big, ivf_settable=True, ivf_build_clusters=300, model_bytes=7 * GiB)
    j = r.judge(big, T, r.Prev())
    assert (j.state, j.recommended) == ("over", ("ivf",))
    assert r.judge(replace(big, model_bytes=GiB), T, r.Prev()).recommended == ("hnsw", "ivf")
    # A graph the deployment refuses is withheld beside it.
    refused = r.judge(replace(big, model_bytes=GiB, graph_refused="memory_budget"), T, r.Prev())
    assert (refused.recommended, refused.graph_refused) == (("ivf",), "memory_budget")
    # So are clusters it refuses, named where no graph's refusal comes first.
    no_router = r.judge(replace(big, ivf_refused="memory_budget"), T, r.Prev())
    assert (no_router.recommended, no_router.graph_refused) == ((), "memory_budget")
    both = replace(
        big, model_bytes=GiB, graph_refused="clickhouse_release", ivf_refused="memory_budget"
    )
    j = r.judge(both, T, r.Prev())
    assert (j.recommended, j.graph_refused) == ((), "clickhouse_release")
    # Clusters that would not help name no refusal.
    unset = r.judge(replace(big, ivf_settable=False, ivf_refused="memory_budget"), T, r.Prev())
    assert (unset.recommended, unset.graph_refused) == ((), None)
    # Below the scan threshold a build trains no clusters, so `ivf` is not named, even
    # for a scope serving `exact` past its own threshold, whose copy read whole would be
    # well under the share.
    below = replace(big, rows=2_000_000, ivf_build_clusters=0)
    assert r.judge(below, T, r.Prev()).recommended == ()
    exact = replace(below, configured="exact", serving="exact", scan="exact", rows=250_000)
    j = r.judge(exact, T, r.Prev())
    assert (j.state, j.recommended) == ("report", ())
    # Not where the set would not serve it, nor while its own row's graph is to serve.
    assert r.judge(replace(big, ivf_settable=False), T, r.Prev()).recommended == ()
    assert r.judge(replace(big, pending_build="building"), T, r.Prev()).recommended == ()
    # An `ivf` scope past its share is not told the method it serves.
    served = _ivf(
        rows=400_000_000, clusters=32_768, probes=64, ivf_settable=True, ivf_build_clusters=32_768
    )
    assert "ivf" not in r.judge(served, T, r.Prev()).recommended


def test_a_graph_in_place_holds_no_ivf_back_and_a_move_under_way_is_told_nothing() -> None:
    """A move to `ivf` keeps the graph serving until its recall check passes, so a graph
    serving past its share is told `ivf` where its clusters would help. Once the move is
    set and its check has not passed (`moving`), whatever serves meanwhile, the scope is
    told nothing; a failed move is judged as any other."""
    # 5,000,000 rows serving a graph at 7 GiB of the org's 8 GiB: the scan's share is
    # 2.27, and 64 probes of the 500 clusters a build trains read 640,000 rows, 0.29.
    served = facts(
        cls="documents",
        scope="",
        kind="namespace",
        configured="hnsw",
        serving="hnsw",
        graph_built=True,
        rows=5_000_000,
        loaded_bytes=7 * GiB,
        parts=5,
        model_bytes=10 * GiB,
        ivf_settable=True,
        ivf_build_clusters=500,
    )
    j = r.judge(served, T, r.Prev())
    assert (j.state, j.binding, j.recommended, j.graph_refused) == (
        "report",
        "graph_memory",
        ("ivf",),
        None,
    )
    moving = replace(served, configured="ivf", pending_build="moving")
    j = r.judge(moving, T, r.Prev())
    assert (j.state, j.recommended, j.graph_refused) == ("report", (), None)
    # A move to the scan whose graph serves meanwhile is not told the scan it is moving to.
    to_scan = replace(served, configured="codes_first", pending_build="moving", model_bytes=GiB)
    assert r.judge(to_scan, T, r.Prev()).recommended == ()
    assert r.judge(replace(to_scan, pending_build=None), T, r.Prev()).recommended == ("ivf",)


def test_a_scope_whose_searches_are_mostly_filtered_is_rarely_served() -> None:
    """No graph serves it, a graph could, and the not-helping cut or more of its reads
    from 100 are filtered: a dry run of `hnsw` warns, so its slots are kept though it is
    clear."""
    scan = facts(cls="documents", scope="", kind="namespace", rows=50_000, reads=100)
    j = r.judge(replace(scan, filtered=80), T, r.Prev())
    assert (j.state, j.not_helping, j.rarely_served, j.listed, j.kept) == (
        "clear",
        False,
        True,
        False,
        True,
    )
    assert not r.judge(replace(scan, reads=99, filtered=99), T, r.Prev()).rarely_served
    assert not r.judge(replace(scan, filtered=49), T, r.Prev()).kept
    # A graph serving it is judged by not helping instead, and one no set gives a graph
    # (memory's `chunks`) is never rarely served.
    built = replace(scan, configured="hnsw", serving="hnsw", graph_built=True, filtered=80)
    assert not r.judge(built, T, r.Prev()).rarely_served
    assert not r.judge(replace(scan, graphed=False, filtered=80), T, r.Prev()).rarely_served
    assert not r.judge(replace(scan, kind="derived", filtered=80), T, r.Prev()).rarely_served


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
    def detail(
        share: float,
        recommended: list[str],
        scope: str,
        pending: str | None = None,
        refused: str | None = None,
    ) -> str:
        return report_detail(
            "vector_rows",
            share,
            "codes_first",
            None,
            recommended=recommended,
            scope=scope,
            pending_build=pending,
            graph_refused=refused,
        )

    assert detail(0.844, ["hnsw"], "shared") == (
        "84% of the codes_first row threshold; recommended: hnsw"
    )
    mirror = detail(0.92, [], "mirror")
    assert mirror == f"92% of the codes_first row threshold. {NO_RECOMMENDATION['mirror']}"
    chunks = detail(0.92, [], "chunks")
    assert chunks == f"92% of the codes_first row threshold. {NO_RECOMMENDATION['chunks']}"
    other = detail(1.3, [], "shared")
    assert other.endswith(NO_RECOMMENDATION["other"])
    assert "hnsw" not in mirror + other
    assert detail(0.9, [], "", "building").endswith(NO_RECOMMENDATION["building"])
    refused = detail(0.9, [], "", refused="fleet_upgrading")
    assert refused.endswith(NO_RECOMMENDATION["fleet_upgrading"])
    # A move under way, whose set the admin made, comes before a graph's refusal.
    moving = detail(2.3, [], "", "moving", refused="memory_budget")
    assert moving.endswith(NO_RECOMMENDATION["moving"])


def test_scan_cpu_shares_sum_to_at_most_one() -> None:
    shares = r.scan_cpu_shares({"a": 3.0, "b": 1.0, "c": 0.0})
    assert shares == {"a": 0.75, "b": 0.25, "c": 0.0}
    assert sum(r.scan_cpu_shares({i: 1.0 for i in range(7)}).values()) <= 1.0 + 1e-9
    assert r.scan_cpu_shares({"a": 0.0}) == {"a": 0.0}


def test_the_rate_counts_at_least_100_reads_so_it_never_falls_as_reads_grow() -> None:
    rates = [r.reads_per_hour(facts(reads=n), 3600) for n in (0, 99, 100, 150, 7200)]
    assert rates == [100.0, 100.0, 100.0, 150.0, 7200.0]
    assert r.reads_per_hour(facts(reads=7200), 7200) == 3600.0
