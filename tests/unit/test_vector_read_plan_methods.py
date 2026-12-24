"""The read plan of a document vector search over each namespace's method
(`server/knowledge/app/vector_index_read.py:plan`), against a stubbed `method_from`, and
against the method state's own rows where the plan reads a default or fails to read it.

A defect these fail on: a namespace ranked by another path than its method; one whose
`hnsw` is the class default alone named `building`, though no build begins for it; a
state read once per namespace, so that an unreadable one costs a read and a warning
each; a scan named `codes_first` while it sends no codes; a brute-force request that
keeps a namespace off the exact scan; a past-time or hidden read, or one whose filters
or label removals keep too few of a graph's rows, sent to the graph; a share at the cut
sent to the scan, or an unread one sent to the graph; an unread removal summary that
sends every graph to its scan, or that over-fetches every graph read; a status that
depends on its reader's removals; a filter count kept under a value that changes at
every search; a graph read past the candidate ceiling; a page too large for any graph
read through one; and coverage that does not name each namespace's path and skip.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.past_time import record_bound_ns
from server.core.read_envelope import VectorLeg
from server.core.vectors import patch_parts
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
# The method state's own readers, which the `world` fixture stubs.
_METHOD_FROM = methods.method_from
_SLOT_VALUES = index_state.slot_values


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
        self.state_reads = 0

    def on(self, namespace: str, method: MethodState) -> None:
        self.methods[namespace] = method


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    w = _World()

    async def slot_values(spec: Any, org: str) -> dict[tuple[str, str], str]:
        w.state_reads += 1
        return {}

    def method_from(values: Any, ns: str, cls: str, scope: str = "") -> Any:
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

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(methods, "method_from", method_from)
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
    assert (graph.count, graph.postfilter, graph.rows) == (80, None, ROWS)
    assert world.state_reads == 1


async def test_an_unreadable_state_is_read_once_for_every_namespace(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Against the method state's own reader: a search over many namespaces reads the
    org's slots once, so a state that cannot be read costs one statement and one
    warning, and every namespace takes its scan with no reason."""
    reads: list[str] = []

    async def read_state(spec: Any, org: str) -> list[dict[str, Any]]:
        reads.append(org)
        raise TimeoutError("state")

    monkeypatch.setattr(methods, "method_from", _METHOD_FROM)
    monkeypatch.setattr(index_state, "slot_values", _SLOT_VALUES)
    monkeypatch.setattr(index_state, "read_state", read_state)
    monkeypatch.setattr("server.core.ch.get_client", object)
    index_state.reset_cache()
    names = [f"n{i}" for i in range(50)]

    with caplog.at_level(logging.WARNING, logger=index_state.__name__):
        plan = await _plan(_q(*names))

    assert reads == [ORG]
    warned = [r for r in caplog.records if r.getMessage().startswith("vector index state")]
    assert len(warned) == 1
    assert set(_paths(plan).values()) == {(SCAN, None)}


@pytest.mark.parametrize("off", ["switch", "patch_parts"])
async def test_a_scan_that_sends_no_codes_is_named_exact(
    world: _World, monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    """With the codes switched off for the deployment, or patch parts on `loom.chunks`,
    a `codes_first` namespace and a graph sent to its scan read full precision: each is
    named `exact`, the path `search._scan` then takes. A graph read is unchanged."""
    if off == "switch":
        monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    else:
        patch_parts.set_reading(2, "loom.chunks")
    world.on("c", _method("codes_first"))
    world.on("b", _method("hnsw", SCAN, "building"))
    world.on("h", _method("hnsw"))

    try:
        plan = await _plan(_q("c", "b", "h"))
    finally:
        patch_parts.reset()

    assert _paths(plan) == {"c": ("exact", None), "b": ("exact", "building"), "h": ("hnsw", None)}
    assert plan.by_method() == {"exact": ("c", "b")}


async def test_brute_force_takes_the_exact_scan_everywhere(world: _World) -> None:
    for ns, method in (("e", "exact"), ("c", "codes_first"), ("h", "hnsw")):
        world.on(ns, _method(method))

    plan = await _plan(_q("e", "c", "h", brute_force=True))

    assert set(_paths(plan).values()) == {("exact", "requested")}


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
    """A past-time read and a read of hidden chunks are named on the graph namespace,
    and nothing is counted."""
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))

    plan = await _plan(_q("c", "h", **over))

    assert _paths(plan) == {"c": ("codes_first", None), "h": (SCAN, reason)}
    assert world.counted == []


async def test_a_graph_that_does_not_serve_names_why(world: _World) -> None:
    world.on("h", _method("hnsw", SCAN, "building"))
    assert _paths(await _plan(_q("h"))) == {"h": (SCAN, "building")}


async def test_a_namespace_whose_hnsw_is_the_default_alone_is_scanned_with_no_reason(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against the method state's rows: a namespace with no `method` row takes the
    documents default, `hnsw`, for which no build begins, and is scanned with no reason;
    one whose row says `hnsw` and whose build has not begun is `building`."""
    assert settings.vector_method_default_documents == "hnsw"

    async def slot_values(spec: Any, org: str) -> dict[tuple[str, str], str]:
        return {("set", "method"): "hnsw"}

    monkeypatch.setattr(methods, "method_from", _METHOD_FROM)
    monkeypatch.setattr(index_state, "slot_values", slot_values)

    plan = await _plan(_q("plain", "set"))

    assert _paths(plan) == {"plain": (SCAN, None), "set": (SCAN, "building")}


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
        assert (leg.method, leg.skipped) == ("hnsw", None)
        assert (leg.count, leg.postfilter, leg.share) == (800, "filtered", kept / ROWS)
    else:
        assert (leg.method, leg.skipped) == (SCAN, "filtered")
    assert world.counted == ["h"]


async def test_an_unread_share_takes_the_scan(world: _World) -> None:
    world.on("h", _method("hnsw"))
    world.matches["h"] = TimeoutError("count")

    plan = await _plan(_q("h", tags=["policy"]))

    assert _paths(plan) == {"h": (SCAN, "filtered")}


async def test_a_count_past_the_builds_rows_plans_a_share_of_one(world: _World) -> None:
    """The count reads every version under the filters: a namespace grown since its
    build counts more than the build's rows, which plans the keyed read on every row."""
    world.on("h", _method("hnsw"))
    world.matches["h"] = 2 * ROWS

    leg = (await _plan(_q("h", tags=["policy"]))).leg("h")

    assert (leg.method, leg.postfilter, leg.share, leg.count) == ("hnsw", "filtered", 1.0, 800)


async def test_a_since_filter_count_is_kept_for_the_next_search(world: _World) -> None:
    """`since_seconds` binds a cutoff counted back from now, a new value at every search:
    the count is kept by the request's `since_seconds`, so the next search that sends the
    same filters counts nothing, and one that sends another window counts again."""
    world.on("h", _method("hnsw"))

    for _ in range(2):
        await _plan(_q("h", since_seconds=3600))
    assert world.counted == ["h"]
    await _plan(_q("h", since_seconds=60))
    assert world.counted == ["h", "h"]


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
        assert (leg.postfilter, leg.share, leg.count) == ("filtered", 0.5, 800)
        assert world.counted == ["h"]
    else:
        assert world.counted == []


@pytest.mark.parametrize(
    ("scope", "share", "count"),
    [
        (label_scope.LabelScope(targets=("h",), summary_unread=True), 1.0, 80),
        (label_scope.LabelScope(targets=("h",), unheld={"h": ("acme/private",)}), 1.0, 80),
        (
            label_scope.LabelScope(
                targets=("h",), unheld={"h": ("acme/private",)}, est_hidden={"h": 10}
            ),
            0.99,
            800,
        ),
    ],
    ids=["summary_unread", "none_hidden", "some_hidden"],
)
async def test_removals_alone_over_fetch_only_for_the_rows_they_hide(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    scope: label_scope.LabelScope,
    share: float,
    count: int,
) -> None:
    """Removals that were not read (a failed read, or more than `label_removals_max`)
    give no estimate: the graph is read post-filtered at the candidates it asks for with
    no removal, every row planned as kept, and the label predicate on the keyed read
    decides each row; no namespace is sent to its scan for them, nor counted as
    rescoring more. So is a removal the estimates say hides no row. One that hides some
    asks for `vector_filter_fetch_multiplier` times the candidates."""
    world.on("h", _method("hnsw"))

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "scope", scoped)

    leg = (await _plan(_q("h"))).leg("h")

    assert (leg.method, leg.skipped, leg.postfilter) == ("hnsw", None, "permission")
    assert (leg.share, leg.count) == (share, count)
    assert world.counted == []


async def test_the_status_plans_without_its_readers_removals(world: _World) -> None:
    """Removals the reader does not hold send that reader's search to the scan, and leave
    the index status, which says what the namespace serves whoever asks, serving."""
    world.on("h", _method("hnsw"))
    world.unheld = {"h": ("acme/private",)}
    world.est_hidden = {"h": 800}

    assert _paths(await _plan(_q("h"))) == {"h": (SCAN, "permission")}
    unheld = await vector_index_read.plan(_q("h"), object(), removals=False)  # type: ignore[arg-type]
    assert (unheld.leg("h").method, unheld.leg("h").postfilter) == ("hnsw", None)
    skip = await vector_index_read.default_search_skip(
        ORG,
        "h",
        model=MODEL,
        width=WIDTH,
        ch=object(),  # type: ignore[arg-type]
    )
    assert skip == ""


async def test_with_nothing_unheld_the_plan_is_unchanged(world: _World) -> None:
    world.on("h", _method("hnsw"))
    world.est_hidden = {"h": 900}  # an estimate without a removal the request lacks
    scope = label_scope.LabelScope(targets=("h",))
    assert label_scope.removal_share(scope, "h", ROWS) is None

    leg = (await _plan(_q("h"))).leg("h")

    assert (leg.method, leg.postfilter, leg.count, leg.share) == ("hnsw", None, 80, 1.0)


async def test_a_filtered_read_past_the_ceiling_is_cut(world: _World) -> None:
    """top_k 30 at a rescore multiplier of 8 is 240 candidates; the over-fetch of 10 asks
    for 2,400, which the ceiling cuts to 1,000."""
    assert settings.vector_hnsw_rescore_multiplier == 8.0
    assert settings.vector_filter_fetch_multiplier == 10.0
    world.on("h", _method("hnsw"))
    world.on("w", _method("hnsw"))
    world.matches = {"h": 500, "w": 500}

    plan = await _plan(_q("h", "w", tags=["policy"], top_k=30))

    assert {leg.count for leg in plan.graph()} == {1000}
    assert {leg.postfilter for leg in plan.graph()} == {"filtered"}


async def test_a_page_past_the_ceiling_takes_the_scan(world: _World) -> None:
    world.on("h", _method("hnsw"))
    assert _paths(await _plan(_q("h", top_k=200))) == {"h": (SCAN, "page_size")}


async def test_coverage_names_each_namespace_s_path_and_skip(world: _World) -> None:
    """Under a tag filter a `codes_first` namespace is scanned with no skip, a graph that
    keeps 0.31 of its rows is read through it, and one that keeps 0.29 is scanned,
    named `filtered`. Coverage names each one's path and skip."""
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))
    world.on("w", _method("hnsw"))
    world.matches = {"h": 310, "w": 290}

    plan = await _plan(_q("c", "h", "w", tags=["policy"]))

    with vector_index_read.reporting() as report:
        vector_index_read.record(plan)
    assert report.legs() == [
        VectorLeg(namespace="c", method="codes_first"),
        VectorLeg(namespace="h", method="hnsw"),
        VectorLeg(namespace="w", method=SCAN, skipped="filtered"),
    ]
    assert report.vector_methods() == sorted({vi.BRUTE_FORCE, "hnsw"})
