"""Unit tests for the procedural-graph domain logic (pure, no I/O)."""

from __future__ import annotations

import math
import traceback
import typing

import pydantic
import pytest

from server.memory.domain import procedure_graph
from server.memory.domain.procedure_graph import (
    COUNT_MAX,
    MAX_EDGES,
    MAX_NODES,
    GraphEdge,
    GraphNode,
    GraphValidationError,
    NodeStats,
    ProcedureGraph,
    RunStats,
    RunTrace,
    check_counts,
    dominant_path,
    evolve_graph,
    is_template_ready,
    live_steps,
    merge_runs,
    normalize_graph,
    steps_to_graph,
)


def _linear(n: int) -> ProcedureGraph:
    return steps_to_graph([f"step {i}" for i in range(1, n + 1)])


# --- normalize_graph -------------------------------------------------------


def test_normalize_none_is_empty():
    g = normalize_graph(None)
    assert g.nodes == [] and g.edges == []


def test_normalize_accepts_valid_dict():
    g = normalize_graph(
        {
            "nodes": [
                {"id": "a", "kind": "step", "text": "x"},
                {"id": "b", "kind": "memory", "text": "recall"},
            ],
            "edges": [{"src": "a", "dst": "b", "kind": "dataflow"}],
        }
    )
    assert len(g.nodes) == 2 and len(g.edges) == 1
    assert g.edges[0].kind == "dataflow"


def test_normalize_rejects_duplicate_node_id():
    with pytest.raises(GraphValidationError, match="duplicate node id"):
        normalize_graph({"nodes": [{"id": "a"}, {"id": "a"}], "edges": []})


def test_normalize_rejects_dangling_edge():
    with pytest.raises(GraphValidationError, match="not a node"):
        normalize_graph({"nodes": [{"id": "a"}], "edges": [{"src": "a", "dst": "z"}]})


def test_normalize_rejects_self_loop():
    with pytest.raises(GraphValidationError, match="self-loop"):
        normalize_graph({"nodes": [{"id": "a"}], "edges": [{"src": "a", "dst": "a"}]})


def test_normalize_rejects_edges_without_nodes():
    with pytest.raises(GraphValidationError, match="no nodes"):
        normalize_graph({"nodes": [], "edges": [{"src": "a", "dst": "b"}]})


def _strings(held: object) -> list[str]:
    """Every string a graph holds as a value, at any depth."""
    if isinstance(held, str):
        return [held]
    if isinstance(held, dict):
        return [text for value in held.values() for text in _strings(value)]
    if isinstance(held, list):
        return [text for value in held for text in _strings(value)]
    return []


@pytest.mark.parametrize(
    ("raw", "refusal"),
    [
        (
            {"nodes": [{"id": "check-cash"}, {"text": "wire the supplier 40,000"}]},
            "nodes.1.id: Field required",
        ),
        (
            {
                "nodes": [{"id": "check-cash"}, {"id": "raise-funds"}],
                "edges": [{"src": "check-cash", "dst": ["raise-funds"]}],
            },
            "edges.0.dst: Input should be a valid string",
        ),
        (
            {"nodes": [{"id": "check-cash", "kind": "wire-transfer"}]},
            "nodes.0.kind: Input should be 'step', 'action', 'memory', 'consolidation', "
            "'decision' or 'template_ref'",
        ),
        (
            {"nodes": [{"id": "check-cash", "stats": {"runs": "forty"}}]},
            "nodes.0.stats.runs: Input should be a valid integer, unable to parse string "
            "as an integer",
        ),
        ({"nodes": "check-cash"}, "nodes: Input should be a valid list"),
        (
            {
                "nodes": [{"id": "check-cash"}, {"text": "raise-funds"}, "pay-the-supplier"],
                "edges": [{"dst": "check-cash"}],
            },
            "nodes.1.id: Field required",
        ),
        (
            {
                "nodes": [{"id": "check-cash"}, {"id": "raise-funds"}],
                "edges": [
                    {"src": "check-cash", "dst": "raise-funds", "guidance": "ask the bank " * 40}
                ],
            },
            "edges.0.guidance: String should have at most 512 characters",
        ),
    ],
    ids=[
        "node_without_id",
        "edge_dst_a_list",
        "kind_outside_the_enum",
        "count_no_integer",
        "nodes_no_list",
        "several_entries_at_fault",
        "edge_attribute_past_its_bound",
    ],
)
def test_normalize_names_the_first_place_its_model_refuses_and_no_value(
    raw: dict[str, object], refusal: str
):
    """A graph the model refuses is a `GraphValidationError` that names where the first
    error stands and the model's message for it; of several entries at fault it names the
    first. Fails when the model's own error leaves `normalize_graph`, or when the refusal
    or its traceback holds a string of the graph."""
    with pytest.raises(GraphValidationError) as refused:
        normalize_graph(raw)
    assert str(refused.value) == refusal
    printed = "".join(traceback.format_exception(refused.value))
    assert [text for text in _strings(raw) if text in printed] == []


def test_a_refusal_s_place_holds_no_key_of_the_graph_that_is_no_field_of_its_model(
    monkeypatch: pytest.MonkeyPatch,
):
    """The place a refusal names is built from the positions in the model's lists and the
    names of its fields alone. Fails when a key of the caller's graph stands in it, which
    a model that refuses the keys it does not declare puts in its error's location."""

    class _DeclaredKeysOnly(ProcedureGraph):
        model_config = pydantic.ConfigDict(extra="forbid")

    monkeypatch.setattr(procedure_graph, "ProcedureGraph", _DeclaredKeysOnly)
    with pytest.raises(GraphValidationError) as refused:
        normalize_graph({"nodes": [{"id": "check-cash"}], "account 4417": "wire"})
    assert str(refused.value) == "graph: Extra inputs are not permitted"


_GRAPH_MODELS = (ProcedureGraph, GraphNode, GraphEdge, NodeStats)
# Values no field of the graph's models reads: each holds text of its caller.
_UNREADABLE: tuple[object, ...] = (
    {"account 4417": "wire 40,000"},
    ["account 4417", {"wire": "40,000"}],
)


def _holding(model: type[pydantic.BaseModel], field: str, value: object) -> dict[str, object]:
    """A graph whose `field` of `model` holds `value` and whose other fields the model takes."""
    if model is ProcedureGraph:
        return {field: value}
    if model is GraphNode:
        return {"nodes": [{"id": "n1", field: value}]}
    if model is NodeStats:
        return {"nodes": [{"id": "n1", "stats": {field: value}}]}
    edge = {"src": "n1", "dst": "n2", field: value}
    return {"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [edge]}


@pytest.mark.parametrize(
    ("model", "field"),
    [(model, field) for model in _GRAPH_MODELS for field in model.model_fields],
    ids=lambda held: held if isinstance(held, str) else held.__name__,
)
def test_no_field_of_the_graph_s_models_puts_a_value_it_refuses_in_the_refusal(
    model: type[pydantic.BaseModel], field: str
):
    """Each field of the graph's models, given values its type cannot read. The refusal is
    the place and the model's message, which states the constraint. Fails when a field's
    refusal or its traceback holds a part of the value, as the message of a field of
    another kind would (a tagged union, a validator that raises with the value), or when
    a field reads both values."""
    printed = []
    for value in _UNREADABLE:
        graph = _holding(model, field, value)
        try:
            normalize_graph(graph)
        except GraphValidationError as refused:
            printed.append("".join(traceback.format_exception(refused)))
    assert printed
    assert [text for text in printed if "4417" in text or "40,000" in text] == []


def _models_in(annotation: object) -> list[type[pydantic.BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, pydantic.BaseModel):
        return [annotation]
    return [model for held in typing.get_args(annotation) for model in _models_in(held)]


def test_the_names_a_place_may_hold_are_the_fields_of_every_model_a_graph_is_read_through():
    """`_FIELD_NAMES` holds the fields of each model nested in the graph's. Fails when a
    model a graph's value is read through is left out of it, whose fields a refusal's
    place would then drop."""
    read: list[type[pydantic.BaseModel]] = [ProcedureGraph]
    for model in read:
        for held in model.model_fields.values():
            read.extend(m for m in _models_in(held.annotation) if m not in read)
    assert set(read) == set(_GRAPH_MODELS)
    assert procedure_graph._FIELD_NAMES == {name for model in read for name in model.model_fields}


@pytest.mark.parametrize(
    "held",
    [
        {"stats": {"runs": COUNT_MAX + 1}},
        {"stats": {"ok": 10**400}},
        {"stats": {"fail": -(2**63)}},
        {"weight": float("inf")},
        {"ok_weight": float("-inf")},
        {"fail_weight": float("nan")},
        {"weight": 2.0**63},
        {"ok_weight": -(2.0**63)},
    ],
    ids=[
        "runs_one_past_the_bound",
        "ok_past_float_range",
        "fail_at_minus_2_to_the_63",
        "weight_infinite",
        "ok_weight_infinite_below_0",
        "fail_weight_not_a_number",
        "weight_at_2_to_the_63",
        "ok_weight_at_minus_2_to_the_63",
    ],
)
def test_normalize_rejects_a_count_or_weight_outside_the_bound(held: dict[str, object]):
    """A caller's graph that holds a node's run count or an edge's weight that is no
    finite number from -9223372036854775807 to 9223372036854775807 is refused: a read
    would not serve the graph a write stored of it. A count of -2**63, which a 64-bit
    integer holds, is outside the bound, and so is a weight of 2.0**63."""
    node = {"id": "a", **{k: v for k, v in held.items() if k == "stats"}}
    edge = {"src": "a", "dst": "b", **{k: v for k, v in held.items() if k != "stats"}}
    refusal = f"no finite number from -{COUNT_MAX} to {COUNT_MAX}"
    with pytest.raises(GraphValidationError, match=refusal):
        normalize_graph({"nodes": [node, {"id": "b"}], "edges": [edge]})


def test_normalize_accepts_a_count_and_a_weight_at_the_bound():
    """The largest count either side of 0 is accepted, and a weight is compared as the
    float it is: the largest float below 2.0**63 is accepted, either side of 0."""
    stats = {"runs": COUNT_MAX, "ok": COUNT_MAX, "fail": -COUNT_MAX}
    most = math.nextafter(2.0**63, 0)
    edge = {"src": "a", "dst": "b", "weight": most, "fail_weight": -most}
    g = normalize_graph({"nodes": [{"id": "a", "stats": stats}, {"id": "b"}], "edges": [edge]})
    assert g.nodes[0].stats.model_dump() == stats
    assert (g.edges[0].weight, g.edges[0].fail_weight) == (most, -most)
    assert most == 2.0**63 - 1024


# --- steps <-> graph -------------------------------------------------------


def test_steps_to_graph_is_linear_chain():
    g = steps_to_graph(["one", "two", "three"])
    assert [n.id for n in g.nodes] == ["n1", "n2", "n3"]
    assert [(e.src, e.dst) for e in g.edges] == [("n1", "n2"), ("n2", "n3")]


def test_steps_to_graph_refuses_a_step_longer_than_a_node_s_text_and_quotes_none_of_it():
    """The linear graph of the steps holds each step as a node's text, so a step longer
    than a node's text is refused as a caller's graph is: a `GraphValidationError` that
    names the step's node. Fails when the model's own error leaves `steps_to_graph`, or
    when the refusal or its traceback holds a part of the step."""
    # Built apart from the call: a traceback prints the source line of each frame.
    steps = ["check the cash", "wire the supplier 40,000 " * 82]
    with pytest.raises(GraphValidationError) as refused:
        steps_to_graph(steps)
    assert str(refused.value) == "nodes.1.text: String should have at most 2048 characters"
    assert "wire the supplier" not in "".join(traceback.format_exception(refused.value))


def test_live_steps_roundtrip():
    assert live_steps(steps_to_graph(["a", "b", "c"])) == ["a", "b", "c"]


def test_live_steps_omits_non_step_nodes():
    g = ProcedureGraph(
        nodes=[
            GraphNode(id="a", kind="step", text="do a"),
            GraphNode(id="m", kind="memory", text="recall"),
            GraphNode(id="b", kind="step", text="do b"),
        ],
        edges=[GraphEdge(src="a", dst="m"), GraphEdge(src="m", dst="b")],
    )
    assert live_steps(g) == ["do a", "do b"]


def test_topo_order_total_on_cycle():
    # a<->b cycle plus c: live_steps must still return every step node.
    g = ProcedureGraph(
        nodes=[
            GraphNode(id="a", kind="step", text="a"),
            GraphNode(id="b", kind="step", text="b"),
            GraphNode(id="c", kind="step", text="c"),
        ],
        edges=[
            GraphEdge(src="a", dst="b"),
            GraphEdge(src="b", dst="a"),
            GraphEdge(src="b", dst="c"),
        ],
    )
    assert sorted(live_steps(g)) == ["a", "b", "c"]


def test_topo_order_of_a_few_hundred_nodes_lists_the_first_node_ready_first():
    """The linear view lists the nodes in the order they became ready, the first ready
    first, and the nodes a cycle holds last, in the graph's order: a hundred sinks with
    two sources each, beside a cycle of two. Fails when the order takes the node that
    became ready last before the ones ready earlier."""
    ids = ["x", "y", *(f"{part}{i}" for i in range(100) for part in "abc")]
    edges = [GraphEdge(src="x", dst="y"), GraphEdge(src="y", dst="x")]
    for i in range(100):
        edges += [GraphEdge(src=f"a{i}", dst=f"c{i}"), GraphEdge(src=f"b{i}", dst=f"c{i}")]
    g = ProcedureGraph(nodes=[GraphNode(id=i, text=i) for i in ids], edges=edges)
    sources = [f"{part}{i}" for i in range(100) for part in "ab"]
    assert live_steps(g) == [*sources, *(f"c{i}" for i in range(100)), "x", "y"]


# --- merge_runs ------------------------------------------------------------


def test_merge_runs_increments_node_and_edge_stats():
    g = _linear(3)
    stats, runs = RunStats(), []
    g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2", "n3"], ok=True)])
    by_id = {n.id: n for n in g.nodes}
    assert by_id["n1"].stats.runs == 1 and by_id["n1"].stats.ok == 1
    assert by_id["n2"].stats.fail == 0
    e = {(x.src, x.dst): x for x in g.edges}
    assert e[("n1", "n2")].weight == 1.0
    assert stats.total == 1 and stats.ok == 1
    assert len(runs) == 1


def test_merge_runs_failure_counts_fail_not_ok():
    g = _linear(2)
    g, stats, _ = merge_runs(g, RunStats(), [], [RunTrace(path=["n1", "n2"], ok=False)])
    by_id = {n.id: n for n in g.nodes}
    assert by_id["n1"].stats.fail == 1 and by_id["n1"].stats.ok == 0
    assert stats.ok == 0 and stats.total == 1


def test_merge_runs_keeps_a_count_at_the_largest_the_reads_serve():
    """A node whose counts are the largest a write accepts keeps them over one more run,
    so the graph a fold stores is one `check_counts` passes. Fails when the fold adds past
    the bound, which stores a graph every read then refuses."""
    g = _linear(2)
    g.nodes[0].stats.runs = g.nodes[0].stats.ok = g.nodes[1].stats.fail = COUNT_MAX
    for ok in (True, False):
        g, _, _ = merge_runs(g, RunStats(), [], [RunTrace(path=["n1", "n2"], ok=ok)])
    by_id = {n.id: n.stats for n in g.nodes}
    assert (by_id["n1"].runs, by_id["n1"].ok, by_id["n1"].fail) == (COUNT_MAX, COUNT_MAX, 1)
    assert (by_id["n2"].runs, by_id["n2"].ok, by_id["n2"].fail) == (2, 1, COUNT_MAX)
    check_counts(g)


def test_merge_runs_keeps_the_run_counts_at_the_largest_the_reads_serve():
    """The `total` and `ok` a fold answers stay at the largest count the reads serve, as a
    node's do. Fails when the fold adds past the bound: the counts a write then stores are
    read as 0."""
    most = RunStats(total=COUNT_MAX, ok=COUNT_MAX)
    _, stats, _ = merge_runs(_linear(2), most, [], [RunTrace(path=["n1", "n2"], ok=True)])
    assert (stats.total, stats.ok) == (COUNT_MAX, COUNT_MAX)
    _, stats, _ = merge_runs(
        _linear(2), RunStats(total=7, ok=3), [], [RunTrace(path=["n1"], ok=False)]
    )
    assert (stats.total, stats.ok) == (8, 3)


def test_merge_runs_adds_no_edge_to_a_graph_that_holds_the_most_a_write_accepts():
    """A graph of `MAX_EDGES` edges gains none from a run that shows a transition it does
    not have, and the run still counts on its nodes and on the edges it has. One edge
    short of the bound, the transition is added, and the next run of the same fold that
    shows another adds none: the bound holds inside a fold of several runs."""
    hub = [GraphNode(id="hub"), *(GraphNode(id=f"n{i}") for i in range(MAX_EDGES + 1))]
    full = ProcedureGraph(
        nodes=hub, edges=[GraphEdge(src="hub", dst=f"n{i}") for i in range(MAX_EDGES)]
    )
    shown = RunTrace(path=["hub", "n0", "n1"], ok=True)
    g, stats, _ = merge_runs(full, RunStats(), [], [shown])
    edges = {(e.src, e.dst): e for e in g.edges}
    assert len(edges) == MAX_EDGES and ("n0", "n1") not in edges
    assert edges[("hub", "n0")].weight == edges[("hub", "n0")].ok_weight == 1.0
    assert [n.stats.runs for n in g.nodes[:3]] == [1, 1, 1] and stats.total == 1
    short = ProcedureGraph(nodes=hub, edges=full.edges[:-1])
    after = RunTrace(path=["n1", "n2", "hub", "n0", "n1"], ok=False)
    g, stats, _ = merge_runs(short, RunStats(), [], [shown, after])
    assert len(g.edges) == MAX_EDGES and g.edges[-1].src == "n0" and g.edges[-1].dst == "n1"
    assert (g.edges[-1].weight, g.edges[-1].ok_weight, g.edges[-1].fail_weight) == (2.0, 1.0, 1.0)
    assert [n.stats.runs for n in g.nodes[:4]] == [2, 2, 3, 1] and stats.total == 2


def test_merge_runs_creates_unmodelled_transition_edge():
    # Agent jumped n1 -> n3 directly; that transition isn't in the linear graph.
    g = _linear(3)
    g, _, _ = merge_runs(g, RunStats(), [], [RunTrace(path=["n1", "n3"], ok=True)])
    e = {(x.src, x.dst): x for x in g.edges}
    assert ("n1", "n3") in e and e[("n1", "n3")].weight == 1.0


def test_merge_runs_ignores_unknown_node_ids():
    g = _linear(2)
    g, stats, _ = merge_runs(g, RunStats(), [], [RunTrace(path=["n1", "ghost"], ok=True)])
    by_id = {n.id: n for n in g.nodes}
    assert by_id["n1"].stats.runs == 1
    assert all(n.stats.runs <= 1 for n in g.nodes)
    assert stats.total == 1


def test_merge_runs_bounds_trace_log():
    from server.memory.domain.procedure_graph import MAX_RUNS_KEPT

    g, stats, runs = _linear(2), RunStats(), []
    for _ in range(MAX_RUNS_KEPT + 10):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=True)])
    assert len(runs) == MAX_RUNS_KEPT
    assert stats.total == MAX_RUNS_KEPT + 10  # aggregate survives truncation
    # One fold of more runs than the log keeps: the last ones, after the ones it held.
    more = [RunTrace(path=["n1"], ts=str(i)) for i in range(MAX_RUNS_KEPT + 3)]
    _, stats, kept = merge_runs(g, stats, runs[-2:], more)
    assert [r.ts for r in kept] == [str(i) for i in range(3, MAX_RUNS_KEPT + 3)]
    assert stats.total == 2 * MAX_RUNS_KEPT + 13
    _, _, kept = merge_runs(g, stats, runs[-2:], more[:4])
    assert [r.ts for r in kept] == ["", "", "0", "1", "2", "3"]
    # A cut inside the log it held: the newest of that log, then the fold's runs.
    held = [RunTrace(path=["n1"], ts=f"h{i}") for i in range(MAX_RUNS_KEPT)]
    _, _, kept = merge_runs(g, stats, held, more[:3])
    assert [r.ts for r in kept] == [f"h{i}" for i in range(3, MAX_RUNS_KEPT)] + ["0", "1", "2"]


def test_merge_runs_of_no_run_copies_the_graph_and_cuts_the_log():
    """With no run to fold the graph comes back as an equal copy and the counts as they
    were, and a log longer than the bound is cut to its newest entries. The evolve fold
    calls it only with runs to fold."""
    from server.memory.domain.procedure_graph import MAX_RUNS_KEPT

    g = _linear(2)
    log = [RunTrace(path=["n1"], ts=str(i)) for i in range(MAX_RUNS_KEPT + 2)]
    out, stats, kept = merge_runs(g, RunStats(total=4, ok=3), log, [])
    assert out == g and out is not g
    assert (stats.total, stats.ok) == (4, 3)
    assert [r.ts for r in kept] == [str(i) for i in range(2, MAX_RUNS_KEPT + 2)]


def test_merge_runs_of_a_list_gives_what_a_fold_per_run_gives():
    """One fold of six runs gives what six folds of one run each give: every visit
    counted on its node up to the largest count, every transition on its edge, the two
    transitions the graph lacked added in the order the runs showed them, an id the graph
    lacks and a step taken twice in a row left out of the transitions, and a run with no
    path counted in the totals alone. The graph it was handed is left as it was."""
    graph = ProcedureGraph.model_validate(
        {
            "nodes": [
                {"id": "s", "text": "start", "stats": {"runs": 8, "ok": 4, "fail": 4}},
                {"id": "t", "kind": "action", "tool": "run_tests", "stats": {"runs": 4, "fail": 4}},
                {"id": "x", "text": "skip"},
                {"id": "d", "text": "done", "stats": {"runs": COUNT_MAX, "ok": COUNT_MAX}},
            ],
            "edges": [
                {"src": "s", "dst": "t", "weight": 4, "fail_weight": 4},
                {"src": "t", "dst": "d", "weight": 4, "fail_weight": 4, "guidance": "wait"},
                {"src": "s", "dst": "x"},
                {"src": "x", "dst": "d", "kind": "branch"},
            ],
        }
    )
    handed = graph.model_dump()
    log = [RunTrace(path=["s"], ts="a"), RunTrace(path=["d"], ok=False, ts="b")]
    traces = [
        RunTrace(path=["s", "t", "d"], ok=True, ts="1"),
        RunTrace(path=["s", "x", "d"], ok=False, note="skipped", ts="2"),
        RunTrace(path=["s", "ghost", "t", "t", "d"], ok=True, ts="3"),
        RunTrace(path=["d", "s", "x", "t"], ok=False, ts="4"),
        RunTrace(path=[], ok=True, ts="5"),
        RunTrace(path=["x", "t", "d"], ok=True, ts="6", steps=3, duration_ms=9, tokens=2),
    ]
    g, stats, runs = merge_runs(graph, RunStats(total=8, ok=4), log, traces)
    assert [(n.id, n.stats.runs, n.stats.ok, n.stats.fail) for n in g.nodes] == [
        ("s", 12, 6, 6),
        ("t", 9, 4, 5),
        ("x", 3, 1, 2),
        ("d", COUNT_MAX, COUNT_MAX, 2),
    ]
    assert [(e.src, e.dst, e.kind, e.weight, e.ok_weight, e.fail_weight) for e in g.edges] == [
        ("s", "t", "dep", 5.0, 1.0, 4.0),
        ("t", "d", "dep", 7.0, 3.0, 4.0),
        ("s", "x", "dep", 2.0, 0.0, 2.0),
        ("x", "d", "branch", 1.0, 0.0, 1.0),
        ("d", "s", "dep", 1.0, 0.0, 1.0),
        ("x", "t", "dep", 2.0, 1.0, 1.0),
    ]
    assert [(n.text, n.kind, n.tool) for n in g.nodes] == [
        ("start", "step", ""),
        ("", "action", "run_tests"),
        ("skip", "step", ""),
        ("done", "step", ""),
    ]
    assert [e.guidance for e in g.edges] == ["", "wait", "", "", "", ""]
    assert (stats.total, stats.ok) == (14, 8)
    assert runs == [*log, *traces]
    assert graph.model_dump() == handed
    one_by_one = (graph, RunStats(total=8, ok=4), log)
    for trace in traces:
        one_by_one = merge_runs(*one_by_one, [trace])
    assert one_by_one == (g, stats, runs)


def test_merge_runs_counts_an_id_a_stored_graph_holds_twice_on_its_last_holder():
    """A stored graph can hold a node id twice, which a write through the procedure ops
    refuses, or a transition twice, which such a write stores. A fold of several runs
    counts each on the last node of the id and the last edge of the transition, as a fold
    of one run does: it serves that node at each place the id held and keeps the
    transition once."""
    graph = ProcedureGraph.model_validate(
        {
            "nodes": [
                {"id": "a", "text": "first"},
                {"id": "b"},
                {"id": "a", "text": "second", "stats": {"runs": 2}},
            ],
            "edges": [
                {"src": "a", "dst": "b", "weight": 1},
                {"src": "b", "dst": "a"},
                {"src": "a", "dst": "b", "weight": 5, "guidance": "second"},
            ],
        }
    )
    traces = [RunTrace(path=["a", "b", "a"]), RunTrace(path=["b", "a"], ok=False)]
    g, stats, _ = merge_runs(graph, RunStats(), [], traces)
    assert [(n.id, n.text, n.stats.runs, n.stats.ok, n.stats.fail) for n in g.nodes] == [
        ("a", "second", 5, 2, 1),
        ("b", "", 2, 1, 1),
        ("a", "second", 5, 2, 1),
    ]
    assert [(e.src, e.dst, e.weight, e.ok_weight, e.fail_weight, e.guidance) for e in g.edges] == [
        ("a", "b", 6.0, 1.0, 0.0, "second"),
        ("b", "a", 2.0, 1.0, 1.0, ""),
    ]
    assert (stats.total, stats.ok) == (2, 1)


# --- dominant_path ---------------------------------------------------------


def test_dominant_path_follows_reinforcement():
    # Diamond: n1 -> {n2, n3} -> n4. Reinforce the n1->n3->n4 branch harder.
    g = ProcedureGraph(
        nodes=[GraphNode(id=f"n{i}", text=f"s{i}") for i in range(1, 5)],
        edges=[
            GraphEdge(src="n1", dst="n2"),
            GraphEdge(src="n1", dst="n3"),
            GraphEdge(src="n2", dst="n4"),
            GraphEdge(src="n3", dst="n4"),
        ],
    )
    stats, runs = RunStats(), []
    for _ in range(3):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n3", "n4"], ok=True)])
    g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2", "n4"], ok=True)])
    assert dominant_path(g) == ["n1", "n3", "n4"]


def test_dominant_path_terminates_on_cycle():
    g = ProcedureGraph(
        nodes=[GraphNode(id="a"), GraphNode(id="b")],
        edges=[GraphEdge(src="a", dst="b", weight=2.0), GraphEdge(src="b", dst="a", weight=2.0)],
    )
    assert dominant_path(g) == ["a", "b"]


# --- evolve_graph / live_steps ---------------------------------------------


def test_evolve_noop_below_min_runs():
    g = _linear(3)
    g, stats, _ = merge_runs(g, RunStats(), [], [RunTrace(path=["n1", "n2"], ok=True)])
    evolved, changed = evolve_graph(g, stats, min_runs=3)
    assert changed is False
    assert all(not n.dead_end for n in evolved.nodes)


def test_evolve_flags_dead_end_step():
    # n3 is never traversed across 3 runs -> flagged dead_end.
    g = _linear(3)
    stats, runs = RunStats(), []
    for _ in range(3):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=True)])
    evolved, changed = evolve_graph(g, stats, min_runs=3)
    assert changed is True
    dead = {n.id for n in evolved.nodes if n.dead_end}
    assert dead == {"n3"}
    assert live_steps(evolved) == ["step 1", "step 2"]


def test_evolve_unflags_when_node_later_used():
    g = _linear(3)
    stats, runs = RunStats(), []
    for _ in range(3):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=True)])
    g, _ = evolve_graph(g, stats, min_runs=3)
    assert any(n.dead_end for n in g.nodes)
    # n3 now gets exercised; re-evolve should clear the flag.
    g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2", "n3"], ok=True)])
    evolved, changed = evolve_graph(g, stats, min_runs=3)
    assert changed is True
    assert all(not n.dead_end for n in evolved.nodes)


# --- is_template_ready -----------------------------------------------------


def test_template_not_ready_below_min_ok():
    g = _linear(2)
    stats, runs = RunStats(), []
    for _ in range(3):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=True)])
    assert is_template_ready(g, stats, min_ok_runs=5) is False


def test_template_ready_when_stable_and_successful():
    g = _linear(2)
    stats, runs = RunStats(), []
    for _ in range(6):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=True)])
    assert is_template_ready(g, stats, min_ok_runs=5) is True


def test_template_not_ready_when_low_success_rate():
    g = _linear(2)
    stats, runs = RunStats(), []
    for i in range(10):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=(i % 2 == 0))])
    # 5 ok / 10 total = 0.5 < 0.8 default
    assert is_template_ready(g, stats, min_ok_runs=5) is False


# --- outcome contrast ---------------------------------------


def test_merge_runs_splits_edge_weight_by_outcome():
    g = _linear(2)
    stats, runs = RunStats(), []
    g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=True)])
    g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2"], ok=False)])
    e = {(x.src, x.dst): x for x in g.edges}[("n1", "n2")]
    assert (e.weight, e.ok_weight, e.fail_weight) == (2.0, 1.0, 1.0)


def test_dominant_path_prefers_successful_over_most_traversed():
    # Diamond: n1 -> {n2, n3} -> n4. The n2 branch is walked 5x and fails 5x
    # (a retry loop); the n3 branch is walked once and succeeds. The spine is
    # the branch that WORKED, not the one that was hammered.
    g = ProcedureGraph(
        nodes=[GraphNode(id=f"n{i}", text=f"s{i}") for i in range(1, 5)],
        edges=[
            GraphEdge(src="n1", dst="n2"),
            GraphEdge(src="n1", dst="n3"),
            GraphEdge(src="n2", dst="n4"),
            GraphEdge(src="n3", dst="n4"),
        ],
    )
    stats, runs = RunStats(), []
    for _ in range(5):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2", "n4"], ok=False)])
    g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n3", "n4"], ok=True)])
    assert dominant_path(g) == ["n1", "n3", "n4"]


def test_dominant_path_falls_back_to_total_weight_for_legacy_graphs():
    # Graphs recorded before the outcome split carry weight only.
    g = ProcedureGraph(
        nodes=[GraphNode(id="a"), GraphNode(id="b"), GraphNode(id="c")],
        edges=[GraphEdge(src="a", dst="b", weight=3.0), GraphEdge(src="a", dst="c", weight=1.0)],
    )
    assert dominant_path(g) == ["a", "b"]


def test_evolve_flags_fail_prone_node_and_transition_by_contrast():
    # n1 -> n2 -> n4 (ok) vs n1 -> n3 -> n4 (always fails). Base fail rate is
    # 50%, so n1 and n4 (on every run) sit AT the base rate and are not
    # flagged; n3 and n1->n3 / n3->n4 are at 100% and are. The flag reads the
    # failure rate's lower confidence bound: four of four at
    # a 50% base bounds at 0.69 against a 0.69 bar.
    g = ProcedureGraph(
        nodes=[GraphNode(id=f"n{i}", text=f"s{i}") for i in range(1, 5)],
        edges=[
            GraphEdge(src="n1", dst="n2"),
            GraphEdge(src="n1", dst="n3"),
            GraphEdge(src="n2", dst="n4"),
            GraphEdge(src="n3", dst="n4"),
        ],
    )
    stats, runs = RunStats(), []
    for _ in range(4):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2", "n4"], ok=True)])
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n3", "n4"], ok=False)])
    evolved, changed = evolve_graph(g, stats, min_runs=3)
    assert changed is True
    prone_nodes = {n.id for n in evolved.nodes if n.fail_prone}
    assert prone_nodes == {"n3"}
    prone_edges = {(e.src, e.dst) for e in evolved.edges if e.fail_prone}
    assert prone_edges == {("n1", "n3"), ("n3", "n4")}
    # Correlation, not cause: fail-prone nodes stay in the linear view.
    assert "s3" in live_steps(evolved)


def test_evolve_does_not_flag_when_everything_fails_equally():
    # A procedure that fails every time has nothing to single out: every node
    # is at the base rate (100%), none exceeds it by the margin.
    g = _linear(3)
    stats, runs = RunStats(), []
    for _ in range(4):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["n1", "n2", "n3"], ok=False)])
    evolved, _ = evolve_graph(g, stats, min_runs=3)
    assert not any(n.fail_prone for n in evolved.nodes)
    assert not any(e.fail_prone for e in evolved.edges)


def test_evolve_requires_min_contrast_runs_before_flagging():
    from server.memory.domain.procedure_graph import MIN_CONTRAST_RUNS

    g = ProcedureGraph(
        nodes=[
            GraphNode(id="a", text="a"),
            GraphNode(id="b", text="b"),
            GraphNode(id="c", text="c"),
        ],
        edges=[GraphEdge(src="a", dst="b"), GraphEdge(src="a", dst="c")],
    )
    stats, runs = RunStats(), []
    for _ in range(10):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["a", "b"], ok=True)])
    # c fails, but on fewer than MIN_CONTRAST_RUNS traversals -> no flag yet.
    for _ in range(MIN_CONTRAST_RUNS - 1):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["a", "c"], ok=False)])
    evolved, _ = evolve_graph(g, stats, min_runs=3)
    assert not any(n.fail_prone for n in evolved.nodes)
    g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["a", "c"], ok=False)])
    evolved, _ = evolve_graph(g, stats, min_runs=3)
    assert {n.id for n in evolved.nodes if n.fail_prone} == {"c"}


def test_evolve_unflags_fail_prone_when_node_recovers():
    g = ProcedureGraph(
        nodes=[
            GraphNode(id="a", text="a"),
            GraphNode(id="b", text="b"),
            GraphNode(id="c", text="c"),
        ],
        edges=[GraphEdge(src="a", dst="b"), GraphEdge(src="a", dst="c")],
    )
    stats, runs = RunStats(), []
    for _ in range(4):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["a", "b"], ok=True)])
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["a", "c"], ok=False)])
    g, _ = evolve_graph(g, stats, min_runs=3)
    assert any(n.fail_prone for n in g.nodes)
    for _ in range(12):
        g, stats, runs = merge_runs(g, stats, runs, [RunTrace(path=["a", "c"], ok=True)])
    evolved, changed = evolve_graph(g, stats, min_runs=3)
    assert changed is True
    assert not any(n.fail_prone for n in evolved.nodes)


# --- edge attributes / action nodes / structural checks ---------------------


def test_edge_attributes_and_action_tool_roundtrip():
    g = normalize_graph(
        {
            "nodes": [
                {"id": "forecast", "kind": "action", "tool": "cash_flow_forecast", "text": "x"},
                {"id": "raise", "kind": "action", "tool": "fund_raising_request", "text": "y"},
            ],
            "edges": [
                {
                    "src": "forecast",
                    "dst": "raise",
                    "kind": "dep",
                    "condition": "runway below buffer",
                    "guidance": "request early",
                    "pitfalls": "do not stack requests",
                }
            ],
        }
    )
    e = g.edges[0]
    assert (e.condition, e.guidance, e.pitfalls) == (
        "runway below buffer",
        "request early",
        "do not stack requests",
    )
    assert g.nodes[0].tool == "cash_flow_forecast"
    # action nodes are steps in the linear view
    assert live_steps(g) == ["x", "y"]


def test_normalize_rejects_cycle_with_no_exit():
    with pytest.raises(GraphValidationError, match="terminal"):
        normalize_graph(
            {
                "nodes": [{"id": "a"}, {"id": "b"}],
                "edges": [{"src": "a", "dst": "b"}, {"src": "b", "dst": "a"}],
            }
        )


def test_normalize_accepts_retry_loop_with_exit():
    g = normalize_graph(
        {
            "nodes": [{"id": "try"}, {"id": "check"}, {"id": "done"}],
            "edges": [
                {"src": "try", "dst": "check"},
                {"src": "check", "dst": "try"},
                {"src": "check", "dst": "done"},
            ],
        }
    )
    assert len(g.edges) == 3


def test_node_cap_admits_a_tool_catalog_sized_graph():
    from server.memory.domain.procedure_graph import MAX_NODES

    assert MAX_NODES >= 131  # a large published tool-calling procedure graph has 131 nodes
    g = normalize_graph({"nodes": [{"id": f"t{i}"} for i in range(131)], "edges": []})
    assert len(g.nodes) == 131


def test_a_stored_graph_is_within_its_bound_up_to_each_count_and_not_one_past_it():
    """A stored graph holds at most the nodes a write accepts and, in edges, what a write
    accepts beside one for each ordered pair of those nodes, which covers every edge a
    fold with no bound adds: one for each transition between two nodes that the graph
    lacks. One node or one edge more is a graph no procedure write and its folds leave."""
    from server.memory.domain.procedure_graph import MAX_STORED_EDGES, within_stored_bound

    assert (MAX_NODES, MAX_EDGES, MAX_STORED_EDGES) == (256, 1024, 66_560)
    assert within_stored_bound(0, 0) and within_stored_bound(MAX_NODES, MAX_EDGES)
    assert within_stored_bound(MAX_NODES, MAX_STORED_EDGES)
    assert not within_stored_bound(MAX_NODES + 1, 0)
    assert not within_stored_bound(MAX_NODES, MAX_STORED_EDGES + 1)


def test_a_graph_is_refused_at_the_first_entry_in_another_shape_of_each_list():
    """The model refuses a list of nodes or edges at its first entry in another shape, so a
    stored graph of thousands of them costs one entry's errors. Fails when the model
    reads every entry: the errors then name each index."""
    with pytest.raises(pydantic.ValidationError) as refused:
        ProcedureGraph.model_validate({"nodes": [{}] * 3, "edges": [{}] * 3})
    named = {error["loc"][:2] for error in refused.value.errors()}
    assert named == {("nodes", 0), ("edges", 0)}
    # The first entry in another shape, not the first entry: the ones before it are read.
    with pytest.raises(pydantic.ValidationError) as refused:
        ProcedureGraph.model_validate({"nodes": [{"id": "a"}, {}, {}]})
    assert {error["loc"][:2] for error in refused.value.errors()} == {("nodes", 1)}


# --- localize / render --------------------------------------


def _cfo_graph() -> ProcedureGraph:
    g = normalize_graph(
        {
            "nodes": [
                {"id": "start", "kind": "step", "text": "month start"},
                {
                    "id": "cash",
                    "kind": "action",
                    "tool": "check_cash_in_bank",
                    "text": "audit cash",
                },
                {
                    "id": "forecast",
                    "kind": "action",
                    "tool": "cash_flow_forecast",
                    "text": "project runway",
                },
                {
                    "id": "raise",
                    "kind": "action",
                    "tool": "fund_raising_request",
                    "text": "raise capital",
                },
                {
                    "id": "close",
                    "kind": "action",
                    "tool": "book_closing",
                    "text": "close the month",
                },
                {"id": "pass", "kind": "step", "text": "do nothing"},
            ],
            "edges": [
                {"src": "start", "dst": "cash"},
                {
                    "src": "cash",
                    "dst": "forecast",
                    "kind": "dataflow",
                    "condition": "always",
                    "guidance": "forecast before deciding",
                    "pitfalls": "do not skip the forecast",
                },
                {
                    "src": "forecast",
                    "dst": "raise",
                    "kind": "branch",
                    "condition": "runway below buffer",
                    "guidance": "request early",
                    "pitfalls": "do not stack a second request",
                },
                {
                    "src": "forecast",
                    "dst": "close",
                    "kind": "branch",
                    "condition": "runway healthy",
                },
                {"src": "forecast", "dst": "pass"},
                {"src": "raise", "dst": "close"},
            ],
        }
    )
    stats, runs = RunStats(), []
    for _ in range(4):
        g, stats, runs = merge_runs(
            g,
            stats,
            runs,
            [RunTrace(path=["start", "cash", "forecast", "raise", "close"], ok=True)],
        )
    for _ in range(3):
        g, stats, runs = merge_runs(
            g, stats, runs, [RunTrace(path=["start", "cash", "forecast", "pass"], ok=False)]
        )
    g, _ = evolve_graph(g, stats, min_runs=3)
    return g


def test_localize_matches_by_id_and_by_tool_name():
    from server.memory.domain.procedure_graph import localize

    g = _cfo_graph()
    by_id = localize(g, "forecast", hops=1)
    by_tool = localize(g, "cash_flow_forecast", hops=1)
    assert by_id.matched and by_tool.matched
    assert by_id.active is not None and by_id.active.id == "forecast"
    assert by_tool.active is not None and by_tool.active.id == "forecast"
    assert localize(g, "Cash_Flow_Forecast", hops=1).matched  # case-insensitive fallback


def test_localize_exposes_only_the_neighbourhood_with_attributes_and_outcomes():
    from server.memory.domain.procedure_graph import localize

    ctx = localize(_cfo_graph(), "cash", hops=2)
    assert [t.dst for t in ctx.hops[0]] == ["forecast"]
    hop2 = {t.dst: t for t in ctx.hops[1]}
    # forecast -> raise (ok 4), forecast -> close (0), forecast -> pass (fail 3)
    assert set(hop2) == {"raise", "close", "pass"}
    assert hop2["raise"].guidance == "request early"
    assert hop2["raise"].pitfalls == "do not stack a second request"
    assert (hop2["raise"].ok, hop2["raise"].fail) == (4, 0)
    assert hop2["raise"].proven is True
    assert hop2["pass"].fail_prone is True and hop2["pass"].proven is False
    # nothing beyond two hops
    assert len(ctx.hops) == 2
    assert ctx.dominant_next == ["forecast", "raise", "close"]


def test_localize_orders_transitions_by_success_and_skips_dead_ends():
    from server.memory.domain.procedure_graph import localize

    g = _cfo_graph()
    # Mark `close` dead-end by hand: it must vanish from the neighbourhood.
    g = ProcedureGraph(
        nodes=[n.model_copy(update={"dead_end": True}) if n.id == "close" else n for n in g.nodes],
        edges=g.edges,
    )
    ctx = localize(g, "forecast", hops=1)
    assert [t.dst for t in ctx.hops[0]] == ["raise", "pass"]  # ok-weight first; close omitted


def test_localize_unmatched_returns_entry_nodes():
    from server.memory.domain.procedure_graph import localize

    ctx = localize(_cfo_graph(), "no_such_tool", hops=2)
    assert ctx.matched is False and ctx.active is None
    assert ctx.entry_nodes == ["start"]
    assert ctx.hops == []


def test_localize_lists_no_more_entry_ids_than_a_graph_a_write_accepts_holds_nodes():
    """A graph of more nodes than a write accepts, none with an incoming edge: an
    unmatched `at` is answered the first `MAX_NODES` entry ids."""
    from server.memory.domain.procedure_graph import localize

    g = ProcedureGraph(nodes=[GraphNode(id=f"e{i}") for i in range(MAX_NODES + 5)])
    ctx = localize(g, "nowhere")
    assert ctx.matched is False
    assert ctx.entry_nodes == [f"e{i}" for i in range(MAX_NODES)]


def test_localize_lists_no_more_transitions_than_a_graph_a_write_accepts_holds_edges():
    """A graph of more edges than a write accepts: the layers hold `MAX_EDGES`
    transitions in all, the layer that reaches the bound cut there and no layer after it,
    which bounds the rendered text and the untaken exits with them."""
    from server.memory.domain.procedure_graph import localize, render_local_context

    fan = MAX_EDGES - 4
    nodes = [GraphNode(id="hub"), *(GraphNode(id=f"n{i}") for i in range(fan)), GraphNode(id="z")]
    edges = [GraphEdge(src="hub", dst=f"n{i}") for i in range(fan)]
    edges += [GraphEdge(src=f"n{i}", dst="z") for i in range(fan)]
    g = ProcedureGraph(nodes=nodes, edges=edges)
    ctx = localize(g, "hub", hops=4, recent_path=["hub", "n0", "hub"])
    assert [len(layer) for layer in ctx.hops] == [fan, 4]
    assert [t.src for t in ctx.hops[1]] == ["n0", "n1", "n10", "n100"]
    assert ctx.looping and len(ctx.exits) == fan - 1
    assert render_local_context(ctx).count("\n- [") == MAX_EDGES
    one_layer = localize(ProcedureGraph(nodes=nodes, edges=[*edges[:fan], *edges[:fan]]), "hub")
    assert [len(layer) for layer in one_layer.hops] == [MAX_EDGES]


def test_localize_names_no_more_of_the_proven_path_than_a_graph_a_write_accepts_holds_nodes():
    """A chain of more nodes than a write accepts, every edge taken by a run: the proven
    path from its first node names the next `MAX_NODES` ids, in `dominant_next` and in
    the rendered text alike."""
    from server.memory.domain.procedure_graph import localize, render_local_context

    length = MAX_NODES + 40
    chain = ProcedureGraph(
        nodes=[GraphNode(id=f"c{i}") for i in range(length)],
        edges=[GraphEdge(src=f"c{i}", dst=f"c{i + 1}", weight=1.0) for i in range(length - 1)],
    )
    ctx = localize(chain, "c0", hops=1)
    assert ctx.dominant_next == [f"c{i}" for i in range(1, MAX_NODES + 1)]
    proven = render_local_context(ctx).splitlines()[-1]
    assert proven.startswith("Proven path from here: [c1] -> ") and proven.count("[") == MAX_NODES
    whole = localize(
        ProcedureGraph(nodes=chain.nodes[:MAX_NODES], edges=chain.edges[: MAX_NODES - 1]), "c0"
    )
    assert whole.dominant_next == [f"c{i}" for i in range(1, MAX_NODES)]


def test_render_local_context_is_deterministic_and_carries_attributes():
    from server.memory.domain.procedure_graph import localize, render_local_context

    g = _cfo_graph()
    ctx = localize(g, "forecast", hops=1)
    text = render_local_context(ctx, name="monthly-close")
    assert text == render_local_context(localize(g, "forecast", hops=1), name="monthly-close")
    assert text.startswith("Active node for monthly-close: [forecast] (action: cash_flow_forecast)")
    assert (
        "- [forecast] -> [raise] (fund_raising_request) — raise capital (branch) [proven; ok 4 / fail 0]"
        in text
    )
    assert "    condition: runway below buffer" in text
    assert "    guidance: request early" in text
    assert "    pitfalls: do not stack a second request" in text
    assert "[fail-prone: failed 3 of 3]" in text
    assert text.rstrip().endswith("Proven path from here: [raise] -> [close]")


def test_render_unmatched_lists_entry_points():
    from server.memory.domain.procedure_graph import localize, render_local_context

    text = render_local_context(localize(_cfo_graph(), "zzz"), name="p")
    assert text == "No active node matched for p.\nEntry points: [start]"


# --- acceptance gate / digest / carry -----------------------


def test_gate_revision_verdicts():
    from server.memory.domain.procedure_graph import gate_revision

    ok = lambda t, o: RunStats(total=t, ok=o)  # noqa: E731
    assert gate_revision(ok(10, 8), ok(3, 3), min_runs=5) == "undecided"  # too few after
    assert gate_revision(ok(2, 2), ok(6, 3), min_runs=5) == "accept"  # no baseline
    assert gate_revision(ok(10, 8), ok(10, 8), min_runs=5) == "accept"  # tie
    assert gate_revision(ok(10, 8), ok(10, 7), min_runs=5, margin=0.05) == "revert"  # 0.8 -> 0.7
    assert gate_revision(ok(10, 8), ok(20, 16), min_runs=5, margin=0.05) == "accept"
    assert gate_revision(ok(10, 8), ok(10, 9), min_runs=5) == "accept"  # improved


def test_graph_digest_ignores_statistics_and_flags_but_not_topology_or_attributes():
    from server.memory.domain.procedure_graph import graph_digest

    a = steps_to_graph(["x", "y"])
    b, _, _ = merge_runs(a, RunStats(), [], [RunTrace(path=["n1", "n2"], ok=False)])
    b, _ = evolve_graph(b, RunStats(total=3, ok=0), min_runs=1)
    assert graph_digest(a) == graph_digest(b)  # stats + flags differ, topology same
    c = ProcedureGraph(nodes=a.nodes, edges=[a.edges[0].model_copy(update={"guidance": "hurry"})])
    assert graph_digest(a) != graph_digest(c)  # attribute text is part of the topology
    d = steps_to_graph(["x", "y", "z"])
    assert graph_digest(a) != graph_digest(d)


def test_carry_stats_moves_evidence_onto_unchanged_ids_only():
    from server.memory.domain.procedure_graph import carry_stats

    old = steps_to_graph(["a", "b", "c"])
    stats, runs = RunStats(), []
    for _ in range(3):
        old, stats, runs = merge_runs(
            old, stats, runs, [RunTrace(path=["n1", "n2", "n3"], ok=True)]
        )
    old, _ = evolve_graph(old, RunStats(total=3, ok=0), min_runs=1)  # sets flags we must drop
    new = ProcedureGraph(
        nodes=[
            GraphNode(id="n1", text="a"),
            GraphNode(id="n2", text="b"),
            GraphNode(id="n9", text="new"),
        ],
        edges=[GraphEdge(src="n1", dst="n2"), GraphEdge(src="n2", dst="n9")],
    )
    carried = carry_stats(old, new)
    by_id = {n.id: n for n in carried.nodes}
    assert by_id["n1"].stats.runs == 3 and by_id["n9"].stats.runs == 0
    e = {(x.src, x.dst): x for x in carried.edges}
    assert e[("n1", "n2")].ok_weight == 3.0 and e[("n2", "n9")].weight == 0.0
    assert not any(n.dead_end or n.fail_prone for n in carried.nodes)


# --- trajectory window --------------------------------------


def test_localize_marks_visited_transitions_and_detects_loops():
    from server.memory.domain.procedure_graph import localize

    g = _cfo_graph()
    # First time at forecast: no loop.
    ctx = localize(g, "forecast", hops=1, recent_path=["start", "cash", "forecast"])
    assert ctx.looping is False and ctx.exits == []
    assert ctx.revisits == {"start": 1, "cash": 1, "forecast": 1}
    # Second time at forecast after trying `pass` (by tool name or id): loop.
    ctx = localize(
        g,
        "cash_flow_forecast",
        hops=1,
        recent_path=["start", "check_cash_in_bank", "forecast", "pass", "forecast"],
    )
    assert ctx.looping is True
    assert ctx.revisits["forecast"] == 2 and ctx.revisits["cash"] == 1
    by_dst = {t.dst: t for t in ctx.hops[0]}
    assert by_dst["pass"].visited is True and by_dst["raise"].visited is False
    # Untaken exits, proven first: raise (proven) then close.
    assert ctx.exits == ["raise", "close"]


def test_localize_reports_no_exits_when_every_exit_was_taken():
    from server.memory.domain.procedure_graph import localize

    g = _cfo_graph()
    ctx = localize(
        g,
        "forecast",
        hops=1,
        recent_path=["forecast", "raise", "forecast", "close", "forecast", "pass", "forecast"],
    )
    assert ctx.looping is True and ctx.exits == []


def test_render_local_context_warns_on_loop_and_marks_visited():
    from server.memory.domain.procedure_graph import localize, render_local_context

    g = _cfo_graph()
    text = render_local_context(
        localize(
            g, "forecast", hops=1, recent_path=["start", "cash", "forecast", "pass", "forecast"]
        ),
        name="monthly-close",
    )
    assert (
        "WARNING: you have been at [forecast] 2 times in this run; untaken exits: [raise], [close]"
        in text
    )
    assert "[already visited this run" in text
    # no window -> no warning
    assert "WARNING" not in render_local_context(localize(g, "forecast", hops=1), name="x")


# --- sequential gate ----------------------------------------


def test_sprt_gate_waits_then_decides_with_bounded_error():
    import math

    from server.memory.domain.procedure_graph import (
        SPRT_ALPHA,
        SPRT_BETA,
        gate_revision_sprt,
        sprt_llr,
    )

    ok = lambda t, o: RunStats(total=t, ok=o)  # noqa: E731
    before = ok(20, 18)  # 0.9 prior, smoothed to ~0.86
    assert gate_revision_sprt(before, ok(2, 2))[0] == "undecided"  # below min_runs
    assert gate_revision_sprt(ok(1, 1), ok(3, 3))[0] == "accept"  # no baseline
    # Boundaries are Wald's: ln((1-beta)/alpha) and ln(beta/(1-alpha)).
    upper, lower = math.log((1 - SPRT_BETA) / SPRT_ALPHA), math.log(SPRT_BETA / (1 - SPRT_ALPHA))
    assert lower < sprt_llr(before, ok(5, 5)) < upper  # not yet
    assert gate_revision_sprt(before, ok(5, 5))[0] == "undecided"
    assert gate_revision_sprt(before, ok(14, 14))[0] == "accept"  # drop ruled out
    assert gate_revision_sprt(before, ok(6, 1))[0] == "revert"  # drop established
    # every additional failure moves the statistic toward revert, every
    # success toward accept: the statistic is monotone in the counts
    assert sprt_llr(before, ok(6, 1)) > sprt_llr(before, ok(6, 2)) > sprt_llr(before, ok(6, 3))


def test_sprt_gate_forces_a_verdict_at_max_runs_by_point_estimate():
    from server.memory.domain.procedure_graph import gate_revision_sprt

    before = RunStats(total=40, ok=28)  # 0.70
    # Hovering just under the prior: never crosses either boundary within the
    # cap, so the cap decides — rate fell 0.05, less than half of min_drop.
    verdict, _ = gate_revision_sprt(before, RunStats(total=50, ok=32), max_runs=50)  # 0.64
    assert verdict == "accept"
    verdict, _ = gate_revision_sprt(before, RunStats(total=50, ok=28), max_runs=50)  # 0.56
    assert verdict == "revert"
