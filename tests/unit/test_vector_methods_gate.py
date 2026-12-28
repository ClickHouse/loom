"""A graph of a large document namespace serves only once its coded copy is clustered and
verified, and what a graph scope reads while its graph cannot serve
(server/core/vectors/index/methods.py, server/core/vectors/index/ivf.py).

A defect these fail on: a ready graph past the scan threshold served while its copy holds
no verified generation and its clusters build did not keep it serving, which leaves a
search its graph cannot serve reading every row of the copy; a graph that served when
its first clusters build was queued, or before any was, turned to the scan once ready
again after a reset, which turns every search of the namespace into a scan of its whole
copy; a waiting graph's phase not its clusters build's; the gate applied below the
threshold, or to a class whose copy holds its ivf scopes' rows alone; a copy below the
threshold said to want clusters; a `clusters` row's mark not read from either store's row;
a fallback read for another class than documents, or a namespace's own choice not winning
over the deployment's; a graph the documents default asks for served past the threshold
with no verified generation, or not read as a graph whose clusters build and fallback
apply, and one of the default with no graph asked for read as one, or given a generation;
a memory graph scope given the generation an earlier `ivf` method left.
"""

from __future__ import annotations

import json

import pytest

from server.core.vectors import codes_state
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods, state
from server.settings import settings

NS = "docs"
THRESHOLD = 1_000


@pytest.fixture(autouse=True)
def _small_threshold(monkeypatch: pytest.MonkeyPatch) -> object:
    codes_state.reset()
    monkeypatch.setattr(settings, "vector_method_threshold_documents", THRESHOLD)
    yield
    codes_state.reset()


def _graph(
    rows: int, *, generation: str = "", clusters: str = "", kept: bool = False, **more: str
) -> state.SlotValues:
    """A namespace set to `hnsw` whose graph build is ready and whose copy counted `rows`,
    with a `clusters` row of the value `clusters` (none for '') that keeps the graph
    serving (`kept`) or does not."""
    held = {
        (NS, "method"): vi.HNSW,
        (NS, "build"): vi.READY,
        **{(NS, k): v for k, v in more.items()},
    }
    if generation:
        held[(NS, methods.GENERATION_SLOT)] = generation
    if clusters:
        held[(NS, methods.CLUSTERS_SLOT)] = clusters
    return state.SlotValues(
        held,
        [(NS, methods.CLUSTERS_SLOT)] if kept else [],
        vectors={(NS, methods.COPY_SLOT): state.SlotVectors("m", rows)},
    )


def test_a_large_graph_with_no_generation_serves_the_scan_while_its_copy_clusters() -> None:
    """A ready graph past the threshold whose clusters build was queued while the graph
    did not serve waits for those clusters in their build's phase."""
    got = methods.method_from(_graph(THRESHOLD, clusters=vi.CLUSTERING), NS, "documents")
    assert (got.configured, got.serving, got.phase, got.reason) == (
        vi.HNSW,
        methods.class_scan("documents"),
        "clustering",
        methods.COPY_NOT_CLUSTERED,
    )
    assert got.table is None and got.generation == 0


@pytest.mark.parametrize(
    ("clusters", "phase"),
    [
        (vi.QUEUED, "queued"),
        (vi.CLUSTERING, "clustering"),
        (vi.VERIFYING, "verifying"),
        (vi.FAILED, "failed"),
        # Ready with no generation: a copy read as one cluster, which begins again.
        (vi.READY, "queued"),
    ],
)
def test_a_waiting_graph_reads_its_clusters_builds_phase(clusters: str, phase: str) -> None:
    got = methods.method_from(_graph(THRESHOLD * 3, clusters=clusters), NS, "documents")
    assert (got.serving, got.phase, got.reason) == (
        methods.class_scan("documents"),
        phase,
        methods.COPY_NOT_CLUSTERED,
    )


def test_a_serving_graph_with_no_verified_clusters_keeps_serving() -> None:
    """A graph past the threshold serves while no clusters build was queued, as on the
    first pass after an upgrade, and while the first one, queued as it served, says it
    keeps serving (`vi.GRAPH_KEPT`), whatever that build is doing; its generation is
    none until the clusters verify."""
    for values in (
        _graph(THRESHOLD * 3),
        *(_graph(THRESHOLD * 3, clusters=c, kept=True) for c in (vi.QUEUED, vi.FAILED)),
    ):
        got = methods.method_from(values, NS, "documents")
        assert (got.serving, got.phase, got.reason) == (vi.HNSW, "ready", None)
        assert got.table is not None and got.generation == 0


def test_a_graph_that_never_served_waits_for_its_clusters() -> None:
    """A graph that did not serve when its namespace's first clusters build was queued,
    whose `clusters` row holds no mark, is the scan while it is built and waits for its
    clusters once it is ready; so does one that serves beside its build."""
    values = _graph(THRESHOLD * 3, clusters=vi.CLUSTERING)
    values[(NS, "build")] = vi.BUILDING
    assert methods.method_from(values, NS, "documents").reason == "building"
    values[(NS, "build")] = vi.READY
    got = methods.method_from(values, NS, "documents")
    assert (got.serving, got.reason) == (
        methods.class_scan("documents"),
        methods.COPY_NOT_CLUSTERED,
    )
    beside = state.SlotValues(
        {**values, (NS, "build"): vi.BUILDING},
        [(NS, "build")],
        vectors=values.vectors,
    )
    assert methods.method_from(beside, NS, "documents").reason == methods.COPY_NOT_CLUSTERED


def test_a_kept_graph_built_again_serves_once_ready() -> None:
    """A graph whose `clusters` row keeps it serving, built again after a reset, is the
    scan while it is built, as any graph is, and serves again once ready, whatever its
    clusters build began again for that reset is doing; one kept beside its build serves
    meanwhile."""
    values = _graph(THRESHOLD * 3, clusters=vi.CLUSTERING, kept=True)
    values[(NS, "build")] = vi.BUILDING
    assert methods.method_from(values, NS, "documents").reason == "building"
    values[(NS, "build")] = vi.READY
    assert methods.method_from(values, NS, "documents").serving == vi.HNSW
    beside = state.SlotValues(
        {**values, (NS, "build"): vi.BUILDING},
        [(NS, "build"), (NS, methods.CLUSTERS_SLOT)],
        vectors=values.vectors,
    )
    got = methods.method_from(beside, NS, "documents")
    assert (got.serving, got.reason) == (vi.HNSW, None)


def test_the_state_reads_which_clusters_rows_keep_their_graph() -> None:
    """A `clusters` row keeps its graph serving by its detail's `vi.GRAPH_KEPT`, from
    ClickHouse's detail or Postgres's flag; no other slot's detail says so."""
    kept = json.dumps({vi.GRAPH_KEPT: True})
    rows = [
        {"namespace": "a", "slot": methods.CLUSTERS_SLOT, "value": vi.QUEUED, "detail": kept},
        {"namespace": "b", "slot": methods.CLUSTERS_SLOT, "value": vi.QUEUED, "detail": "{}"},
        {"namespace": "c", "slot": methods.GENERATION_SLOT, "value": "", "detail": kept},
        {"namespace": "d", "slot": methods.CLUSTERS_SLOT, "value": vi.FAILED, "graph_kept": True},
        {"namespace": "e", "slot": methods.CLUSTERS_SLOT, "value": vi.FAILED, "graph_kept": False},
    ]
    values = state.SlotValues.of_rows(rows)
    assert values.serving_graphs == {("a", methods.CLUSTERS_SLOT), ("d", methods.CLUSTERS_SLOT)}


def test_a_large_graph_with_a_verified_generation_serves_its_graph() -> None:
    value = methods.generation_value(3, "ab12cd34")
    got = methods.method_from(_graph(THRESHOLD * 5, generation=value), NS, "documents")
    assert (got.serving, got.phase, got.reason) == (vi.HNSW, "ready", None)
    # The generation the fallback reads through.
    assert got.generation == 3


def test_a_memory_graph_scope_reads_no_generation() -> None:
    """Memory builds no clusters for a graph and its fallback reads its exact path: a scope
    set to `hnsw` whose own graph is ready reads generation 0, whatever the
    namespace-wide `generation` row an earlier `ivf` method left names."""
    left = methods.generation_value(4, "5e7f9a01")
    values = state.SlotValues(
        {
            (NS, "method"): vi.HNSW,
            **{(NS, methods.slot("build", "memory", s)): vi.READY for s in ("private", "shared")},
            (NS, methods.slot("generation", "memory")): left,
        }
    )
    for scope in ("private", "shared"):
        got = methods.method_from(values, NS, "memory", scope)
        assert (got.serving, got.generation) == (vi.HNSW, 0)


def test_a_large_graph_the_class_default_asks_for_waits_for_its_clusters_too() -> None:
    """A namespace with no `method` row whose graph the build's discovery asked for
    (`state.SlotValues.graphs`) is held by its copy's count as one set to `hnsw` is, and
    its graph is asked for (`MethodState.asks_graph`): its clusters build begins and a
    search its graph cannot serve reads its fallback. One of the class default with no
    graph asked for is scanned, and its graph is not asked for."""
    assert settings.vector_method_default_documents == vi.HNSW
    counted = {(NS, methods.COPY_SLOT): state.SlotVectors("m", THRESHOLD)}
    held = {(NS, "build"): vi.READY, (NS, methods.CLUSTERS_SLOT): vi.QUEUED}
    got = methods.method_from(state.SlotValues(held, vectors=counted, graphs={NS}), NS, "documents")
    assert (got.source, got.serving, got.phase, got.reason) == (
        "default",
        methods.class_scan("documents"),
        "queued",
        methods.COPY_NOT_CLUSTERED,
    )
    assert got.asks_graph()
    value = methods.generation_value(2, "ab12cd34")
    served = methods.method_from(
        state.SlotValues(
            {**held, (NS, methods.GENERATION_SLOT): value}, vectors=counted, graphs={NS}
        ),
        NS,
        "documents",
    )
    assert (served.serving, served.generation) == (vi.HNSW, 2) and served.asks_graph()
    # One with no graph asked for reads none of the generation an earlier method left.
    left = {**held, (NS, methods.GENERATION_SLOT): value}
    unasked = methods.method_from(state.SlotValues(left, vectors=counted), NS, "documents")
    assert unasked.reason == "below_min_size" and not unasked.asks_graph()
    assert unasked.generation == 0
    assert methods.method_from(_graph(THRESHOLD), NS, "documents").asks_graph()


def test_a_graph_below_the_threshold_serves_with_no_clusters() -> None:
    got = methods.method_from(_graph(THRESHOLD - 1), NS, "documents")
    assert (got.serving, got.reason) == (vi.HNSW, None)
    # No count of the copy yet reads as no rows: the graph serves.
    got = methods.method_from(_graph(0), NS, "documents")
    assert got.serving == vi.HNSW


def test_a_graph_not_ready_keeps_its_own_reason() -> None:
    values = _graph(THRESHOLD * 2)
    values[(NS, "build")] = vi.BUILDING
    got = methods.method_from(values, NS, "documents")
    assert (got.phase, got.reason) == ("building", "building")


def test_the_gate_reads_no_copy_for_a_class_whose_copy_holds_its_ivf_scopes_rows_alone() -> None:
    values = state.SlotValues(
        {(NS, "method"): vi.HNSW, (NS, "build"): vi.READY},
        vectors={(NS, methods.slot("copy", "memory")): state.SlotVectors("m", THRESHOLD * 10)},
    )
    assert methods.method_from(values, NS, "memory").serving == vi.HNSW


def test_a_graph_copy_wants_clusters_from_the_scan_threshold() -> None:
    assert ivf.wants_clusters(THRESHOLD, scan_rows=THRESHOLD)
    assert ivf.wants_clusters(THRESHOLD * 10, scan_rows=THRESHOLD)
    assert not ivf.wants_clusters(THRESHOLD - 1, scan_rows=THRESHOLD)


def test_the_fallback_is_the_namespace_choice_then_the_deployment_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert methods.method_from(_graph(1), NS, "documents").fallback == "copy"
    monkeypatch.setattr(settings, "vector_graph_fallback", "exact")
    assert methods.method_from(_graph(1), NS, "documents").fallback == "exact"
    chosen = _graph(1, **{methods.FALLBACK_SLOT: "copy"})
    assert methods.method_from(chosen, NS, "documents").fallback == "copy"
    # Another class takes its exact path whatever is stored.
    assert methods.fallback_of("memory", "copy") == "exact"
    assert methods.fallback_of("documents", "unknown") == "exact"
