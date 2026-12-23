"""The read plan of a document vector search over each namespace's method
(`server/knowledge/app/vector_index_read.py:plan`), against a stubbed `method_for`.

A defect these fail on: a namespace ranked by another path than its method; a
brute-force request that keeps a namespace off the exact scan; a past-time or hidden
read, or one whose filters or label removals keep too few of a graph's rows, sent to
the graph; a share at the cut sent to the scan, or an unread one sent to the graph; a
graph read past the candidate ceiling, or cut by it without saying so; a page too large
for any graph read through one; and a `would_skip` that is wrong, or shown in coverage.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.past_time import record_bound_ns
from server.core.read_envelope import Applied, VectorLeg
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.methods import MethodState
from server.knowledge.app import copy_freshness, vector_index_read
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.store import vector_index as repo
from server.settings import settings

ORG, MODEL, WIDTH = "acme", "m", 8
ROWS = 1000
SCAN = methods.class_scan("documents")


def _method(configured: str, serving: str | None = None, phase: str = "ready") -> MethodState:
    return MethodState(
        "documents",
        "",
        configured=configured,  # type: ignore[arg-type]
        serving=serving or configured,  # type: ignore[arg-type]
        phase=phase,  # type: ignore[arg-type]
        source="override",
        reason=None if (serving or configured) == configured else "not_built",
    )


def _index(namespace: str) -> vi.IndexState:
    """A graph a search may read: `ready` for the newest reset, the model and the width,
    written twenty seconds ago, over `ROWS` index rows."""
    held = {"reset": 1, "model": MODEL, "width": WIDTH, "estimate": 100, "rows": ROWS}
    return vi.index_state(
        {
            "org": ORG,
            "namespace": namespace,
            "method": vi.HNSW,
            "method_age_ms": 3_600_000,
            "reset": 1,
            "reset_pending": 0,
            "build": vi.READY,
            "build_age_ms": 20_000,
            "build_detail": json.dumps(held),
        }
    )


class _World:
    """What the plan reads: each namespace's method, the graphs' states, the label scope
    and the count of the rows the request's filters keep."""

    def __init__(self) -> None:
        self.methods: dict[str, MethodState] = {}
        self.matches: dict[str, int | Exception] = {}
        self.unheld: dict[str, tuple[str, ...]] = {}
        self.est_hidden: dict[str, int] = {}
        self.counted: list[str] = []

    def on(self, namespace: str, method: MethodState) -> None:
        self.methods[namespace] = method


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    w = _World()

    async def method_for(org: str, ns: str, cls: str, scope: str = "", *, spec: Any) -> Any:
        return w.methods[ns]

    async def verified_states(spec: Any, org: str) -> index_state.Verified:
        graphs = {ns: _index(ns) for ns, m in w.methods.items() if m.serving == "hnsw"}
        return index_state.Verified(graphs, 10**12, time.monotonic())

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=tuple(sorted(targets)), unheld=w.unheld, est_hidden=w.est_hidden
        )

    async def filter_matches(org: str, namespace: str, **_: Any) -> int:
        w.counted.append(namespace)
        found = w.matches.get(namespace, ROWS)
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(methods, "method_for", method_for)
    monkeypatch.setattr(index_state, "verified_states", verified_states)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(repo, "filter_matches", filter_matches)
    vector_index_read.reset_skips()
    yield w
    vector_index_read.reset_skips()


def _q(*namespaces: str, **over: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespaces": namespaces,
        "embedding_model": MODEL,
        "query_vec": [0.5] * WIDTH,
        "top_k": 10,
    }
    return HybridSearchQuery(**{**base, **over})


async def _plan(q: HybridSearchQuery) -> vector_index_read.Plan:
    return await vector_index_read.plan(q, object())  # type: ignore[arg-type]


def _paths(plan: vector_index_read.Plan) -> Mapping[str, tuple[str, str | None]]:
    return {leg.namespace: (leg.method, leg.skipped) for leg in plan.legs}


async def test_each_namespace_takes_the_path_of_its_method(world: _World) -> None:
    world.on("e", _method("exact"))
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))

    plan = await _plan(_q("e", "c", "h"))

    assert _paths(plan) == {"e": ("exact", None), "c": ("codes_first", None), "h": ("hnsw", None)}
    assert plan.by_method() == {"exact": ("e",), "codes_first": ("c",)}
    (graph,) = plan.graph()
    assert (graph.count, graph.postfilter, graph.rows) == (80, False, ROWS)
    assert plan.applied == ()


async def test_brute_force_takes_the_exact_scan_everywhere(world: _World) -> None:
    for ns, method in (("e", "exact"), ("c", "codes_first"), ("h", "hnsw")):
        world.on(ns, _method(method))

    plan = await _plan(_q("e", "c", "h", brute_force=True))

    assert set(_paths(plan).values()) == {("exact", "requested")}
    assert {leg.would_skip for leg in plan.legs} == {"requested"}


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"record_ns": record_bound_ns(datetime(2020, 1, 1, tzinfo=UTC))}, "version_resolved"),
        ({"include_hidden": True}, "filtered"),
    ],
)
async def test_a_request_no_graph_holds_takes_the_scan(
    world: _World, over: dict[str, Any], reason: str
) -> None:
    """A past-time read and a read of hidden chunks are named on the graph namespace;
    every leg carries the reason in `would_skip`, and nothing is counted."""
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))

    plan = await _plan(_q("c", "h", **over))

    assert _paths(plan) == {"c": ("codes_first", None), "h": (SCAN, reason)}
    assert {leg.would_skip for leg in plan.legs} == {reason}
    assert world.counted == []


@pytest.mark.parametrize(
    ("phase", "reason"), [("below_minimum", "below_min_size"), ("building", "building")]
)
async def test_a_graph_that_does_not_serve_names_why(
    world: _World, phase: str, reason: str
) -> None:
    world.on("h", _method("hnsw", SCAN, phase))
    assert _paths(await _plan(_q("h"))) == {"h": (SCAN, reason)}


@pytest.mark.parametrize(("kept", "graph"), [(290, False), (300, True), (310, True)])
async def test_a_filter_share_under_the_cut_takes_the_scan(
    world: _World, kept: int, graph: bool
) -> None:
    """At 0.29 of the graph's rows the filters send the namespace to its scan, named
    `filtered`; at the cut and above the graph serves it, post-filtered."""
    world.on("h", _method("hnsw"))
    world.matches["h"] = kept

    plan = await _plan(_q("h", tags=["policy"]))

    leg = plan.leg("h")
    if graph:
        assert (leg.method, leg.skipped, leg.would_skip) == ("hnsw", None, None)
        assert (leg.count, leg.postfilter, leg.share) == (800, True, kept / ROWS)
    else:
        assert (leg.method, leg.skipped, leg.would_skip) == (SCAN, "filtered", "filtered")
    assert world.counted == ["h"]


async def test_an_unread_share_takes_the_scan(world: _World) -> None:
    world.on("h", _method("hnsw"))
    world.matches["h"] = TimeoutError("count")

    plan = await _plan(_q("h", tags=["policy"]))

    assert _paths(plan) == {"h": (SCAN, "filtered")}


@pytest.mark.parametrize(
    ("hidden", "path"),
    [
        (800, (SCAN, "permission")),  # 0.2 of the rows left
        (500, ("hnsw", None)),  # 0.5 left: read through the graph, post-filtered
    ],
)
async def test_label_removals_that_leave_too_few_rows_take_the_scan(
    world: _World, hidden: int, path: tuple[str, str | None]
) -> None:
    """The share the removals leave, by the summary's estimates, is held against the cut
    before any filter is counted: a namespace they send to its scan takes no count, and
    a graph read keeps the smaller of the two shares."""
    world.on("h", _method("hnsw"))
    world.unheld = {"h": ("acme/private",)}
    world.est_hidden = {"h": hidden}

    plan = await _plan(_q("h", tags=["policy"]))

    assert _paths(plan) == {"h": path}
    if path[0] == "hnsw":
        leg = plan.leg("h")
        assert (leg.postfilter, leg.share, leg.count) == (True, 0.5, 800)
        assert world.counted == ["h"]
    else:
        assert world.counted == []


async def test_with_nothing_unheld_the_plan_is_unchanged(world: _World) -> None:
    world.on("h", _method("hnsw"))
    world.est_hidden = {"h": 900}  # an estimate without a removal the request lacks
    scope = label_scope.LabelScope(targets=("h",))
    assert label_scope.removal_share(scope, "h", ROWS) is None

    leg = (await _plan(_q("h"))).leg("h")

    assert (leg.method, leg.postfilter, leg.count, leg.share) == ("hnsw", False, 80, 1.0)


async def test_a_filtered_read_past_the_ceiling_is_cut_and_says_so(world: _World) -> None:
    """top_k 30 at a rescore multiplier of 8 is 240 candidates; the over-fetch of 10 asks
    for 2,400, which the ceiling cuts to 1,000, named once."""
    assert settings.vector_hnsw_rescore_multiplier == 8.0
    assert settings.vector_filter_fetch_multiplier == 10.0
    world.on("h", _method("hnsw"))
    world.on("w", _method("hnsw"))
    world.matches = {"h": 500, "w": 500}

    plan = await _plan(_q("h", "w", tags=["policy"], top_k=30))

    assert {leg.count for leg in plan.graph()} == {1000}
    assert plan.applied == (
        Applied(
            field="candidates",
            requested=2400,
            served=1000,
            setting="vector_index_candidate_ceiling",
        ),
    )


async def test_a_page_past_the_ceiling_takes_the_scan(world: _World) -> None:
    world.on("h", _method("hnsw"))
    assert _paths(await _plan(_q("h", top_k=200))) == {"h": (SCAN, "page_size")}


async def test_would_skip_says_what_a_graph_would_make_of_the_request(world: _World) -> None:
    """A `codes_first` namespace read under a tag filter carries `filtered` and no skip;
    a graph post-filtered at 0.31 carries none, and one sent to its scan at 0.29
    carries `filtered`. Coverage shows the path and the skip, never `would_skip`."""
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))
    world.on("w", _method("hnsw"))
    world.matches = {"h": 310, "w": 290}

    plan = await _plan(_q("c", "h", "w", tags=["policy"]))

    assert {leg.namespace: (leg.skipped, leg.would_skip) for leg in plan.legs} == {
        "c": (None, "filtered"),
        "h": (None, None),
        "w": ("filtered", "filtered"),
    }
    with vector_index_read.reporting() as report:
        vector_index_read.record(plan)
    assert report.legs() == [
        VectorLeg(namespace="c", method="codes_first"),
        VectorLeg(namespace="h", method="hnsw"),
        VectorLeg(namespace="w", method=SCAN, skipped="filtered"),
    ]
    assert "would_skip" not in VectorLeg.model_fields
    assert report.vector_methods() == sorted({vi.BRUTE_FORCE, "hnsw"})
