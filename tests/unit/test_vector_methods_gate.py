"""A graph of a large document namespace serves only once its coded copy is clustered and
verified, and what a graph scope reads while its graph cannot serve
(server/core/vectors/index/methods.py, server/core/vectors/index/ivf.py).

A defect these fail on: a ready graph past the scan threshold served while its copy holds
no verified generation, which leaves a search its graph cannot serve reading every row of
the copy; the gate applied below the threshold, or to a class whose copy is never
clustered; a scan's copy said to want clusters; a fallback read for another class than
documents, or a namespace's own choice not winning over the deployment's; a graph the
documents default asks for served past the threshold with no verified generation, or not
read as a graph whose clusters build and fallback apply, and one of the default with no
graph asked for read as one.
"""

from __future__ import annotations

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


def _graph(rows: int, *, generation: str = "", **more: str) -> state.SlotValues:
    """A namespace set to `hnsw` whose graph build is ready and whose copy counted `rows`."""
    held = {
        (NS, "method"): vi.HNSW,
        (NS, "build"): vi.READY,
        **{(NS, k): v for k, v in more.items()},
    }
    if generation:
        held[(NS, methods.GENERATION_SLOT)] = generation
    return state.SlotValues(held, vectors={(NS, methods.COPY_SLOT): state.SlotVectors("m", rows)})


def test_a_large_graph_with_no_generation_serves_the_scan_while_its_copy_clusters() -> None:
    got = methods.method_from(_graph(THRESHOLD), NS, "documents")
    assert (got.configured, got.serving, got.phase, got.reason) == (
        vi.HNSW,
        methods.class_scan("documents"),
        "clustering",
        methods.COPY_NOT_CLUSTERED,
    )
    assert got.table is None and got.generation == 0


def test_a_large_graph_with_a_verified_generation_serves_its_graph() -> None:
    value = methods.generation_value(3, "ab12cd34")
    got = methods.method_from(_graph(THRESHOLD * 5, generation=value), NS, "documents")
    assert (got.serving, got.phase, got.reason) == (vi.HNSW, "ready", None)
    # The generation the fallback reads through.
    assert got.generation == 3


def test_a_large_graph_the_class_default_asks_for_waits_for_its_clusters_too() -> None:
    """A namespace with no `method` row whose graph the build's discovery asked for
    (`state.SlotValues.graphs`) is held by its copy's count as one set to `hnsw` is, and
    its graph is asked for (`MethodState.asks_graph`): its clusters build begins and a
    search its graph cannot serve reads its fallback. One of the class default with no
    graph asked for is scanned, and its graph is not asked for."""
    assert settings.vector_method_default_documents == vi.HNSW
    counted = {(NS, methods.COPY_SLOT): state.SlotVectors("m", THRESHOLD)}
    held = {(NS, "build"): vi.READY}
    got = methods.method_from(state.SlotValues(held, vectors=counted, graphs={NS}), NS, "documents")
    assert (got.source, got.serving, got.phase, got.reason) == (
        "default",
        methods.class_scan("documents"),
        "clustering",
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
    unasked = methods.method_from(state.SlotValues(held, vectors=counted), NS, "documents")
    assert unasked.reason == "below_min_size" and not unasked.asks_graph()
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


def test_the_gate_reads_no_copy_for_a_class_whose_copy_is_never_clustered() -> None:
    values = state.SlotValues(
        {(NS, "method"): vi.HNSW, (NS, "build"): vi.READY},
        vectors={(NS, methods.slot("copy", "memory")): state.SlotVectors("m", THRESHOLD * 10)},
    )
    assert methods.method_from(values, NS, "memory").serving == vi.HNSW


def test_only_clusters_and_a_large_graph_want_clusters() -> None:
    assert ivf.wants_clusters(vi.IVF, 1, scan_rows=THRESHOLD)
    assert ivf.wants_clusters(vi.HNSW, THRESHOLD, scan_rows=THRESHOLD)
    assert not ivf.wants_clusters(vi.HNSW, THRESHOLD - 1, scan_rows=THRESHOLD)
    for scan in ("codes_first", "exact"):
        assert not ivf.wants_clusters(scan, 10**9, scan_rows=THRESHOLD)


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
