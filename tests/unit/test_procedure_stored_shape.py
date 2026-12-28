"""A procedure row whose value holds `revision`, `steps`, `tags`, `metadata`, `graph` or a
run count in another shape than Loom writes fails no procedure op with an internal error
for that field. A read (`procedure.match`, `procedure.list`, `procedure.locate`) serves
the field by its default: revision 1, the strings of a list of steps or tags and none for
anything that is no list, no metadata, and no graph on a match or an empty one on a
locate. `procedure.record_run` records its run against revision 1. A write over the row
(`procedure.evolve`, `procedure.revise`, `procedure.fork` of it) answers 422 with
`reason` `procedure_unreadable` and the `fields` at fault, each named once, and writes
nothing, whichever of the five fields it is: no version is written over a row the reads
serve by a default. A write answers the same 422 for a bookkeeping record it reads off the
row (`pending_revision`, `revisions`, `rejected`, `runs`, `baseline_revision`,
`ledger_folded_through`) held in another shape, names the record and writes nothing, the
gate's revert and a withdrawal included: no conversion of a record runs before the
refusal. `procedure.record_run` answers it for `ledger_folded_through` alone, before it
inserts its run, and no read refuses such a row. A graph that holds a node's run count or
an edge's weight that is no finite number from -9223372036854775807 to
9223372036854775807 is read as one the graph's model refuses, and `procedure.add` and
`procedure.revise` refuse one a caller sends. A graph of more nodes than a write accepts,
or of more edges than a write accepts beside one for each ordered pair of those nodes, is
none a procedure write and its folds leave: it is read as one the model refuses, as the revision under test's is,
and so are the steps of a row with no graph that are more than a graph holds nodes. A
graph within those bounds is read and written whole, one a fold with no bound on its edges
grew past what a write accepts included. A run count that is no integer from 0 to the
largest a 64-bit integer holds is read as 0 on every op, and a write goes on. A count or a
revision a write stores is one the reads serve: a fold keeps a count at the largest, and a
revision opened, withdrawn or reverted keeps the largest number. A never-run row stays a
candidate where its `tags` name `mined` in a string or an object. `procedure.locate` lists
no more transitions than a graph a write accepts holds edges."""

from __future__ import annotations

import asyncio
import copy
import itertools
from collections.abc import Callable
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.memory.api.models_procedure import (
    ProcedureAddInput,
    ProcedureEvolveInput,
    ProcedureForkInput,
    ProcedureListInput,
    ProcedureLocateInput,
    ProcedureMatchInput,
    ProcedureRecordRunInput,
    ProcedureReviseInput,
)
from server.memory.app import procedure, procedure_ledger
from server.memory.app.procedure import (
    _walked_graph,
    handle_procedure_add,
    handle_procedure_list,
    handle_procedure_locate,
    handle_procedure_match,
    handle_procedure_record_run,
    refuse_unreadable,
    served_graph,
)
from server.memory.app.procedure_evolve import (
    MAX_REVISIONS_KEPT,
    handle_procedure_evolve,
    handle_procedure_fork,
    handle_procedure_revise,
)
from server.memory.domain.procedure_graph import (
    COUNT_MAX,
    MAX_EDGES,
    MAX_NODES,
    MAX_RUNS_KEPT,
    MAX_STORED_EDGES,
    ProcedureGraph,
)
from tests.unit.test_procedure_fork import _auth, _wire
from tests.unit.test_procedure_reads_name_their_class import (
    _REVISED,
    KEY,
    SAID,
    _listed,
    _no_unfolded_runs,
    _procedure,
    _stub_row,
    _stub_rows,
)

# A count past the bound of a graph's counts, which no float holds either.
_PAST = 10**400
# The largest revision the run ledger's column stores, and so the largest a read serves.
_LAST_REVISION = 2**32 - 1
# A transition whose weight is no finite number, as a stored `1e999` is read.
_NOT_FINITE = {"src": "t", "dst": "t", "weight": float("inf")}
# A graph of one node more than a stored graph holds, and one of one edge more: the graph's
# model takes both and no procedure write and its folds leave either. The edges are one
# object listed over again.
_PAST_NODES = {"nodes": [{"id": f"n{i}"} for i in range(MAX_NODES + 1)]}
_PAST_EDGES = {
    "nodes": [{"id": "s"}, {"id": "d"}],
    "edges": [{"src": "s", "dst": "d"}] * (MAX_STORED_EDGES + 1),
}
# As many steps as a stored graph holds nodes, and one more.
_MOST_STEPS = [f"step {i}" for i in range(MAX_NODES)]
_PAST_STEPS = [*_MOST_STEPS, "one more"]
# Each field a row can hold in another shape than Loom writes: the field, what the row
# holds there, and what a match serves in its place. A list reads `tags` alone and a
# locate the `graph` alone, so for the other rows their cases pin that the read still
# answers, and pass before this change.
_SHAPES = pytest.mark.parametrize(
    ("field", "held", "default"),
    [
        ("revision", "three", 1),
        ("revision", 0, 1),
        ("steps", "one step", []),
        ("steps", {"first": "one step"}, []),
        ("steps", [7, "one step"], ["one step"]),
        ("tags", 7, []),
        ("tags", [SAID, 7], [SAID]),
        ("metadata", ["owner"], {}),
        ("graph", {"nodes": [{"text": SAID}]}, None),
        ("graph", "start, then done", None),
        ("graph", {"nodes": [{"id": "t", "stats": {"runs": _PAST}}]}, None),
        ("graph", {"nodes": [{"id": "t"}], "edges": [_NOT_FINITE]}, None),
        ("graph", _PAST_NODES, None),
        ("graph", _PAST_EDGES, None),
    ],
    ids=[
        "revision_string",
        "revision_zero",
        "steps_string",
        "steps_mapping",
        "steps_hold_a_number",
        "tags_number",
        "tags_hold_a_number",
        "metadata_list",
        "graph_refused",
        "graph_string",
        "graph_count_past_64_bits",
        "graph_weight_not_finite",
        "graph_past_the_stored_nodes",
        "graph_past_the_stored_edges",
    ],
)
_WRITES = pytest.mark.parametrize("write", ["evolve", "revise", "fork"])
_NO_RUNS = {"total": 0, "ok": 0}


def _locate(**asked: Any) -> Any:
    at = {"org": "o", "namespace": "ns", "memory_key": KEY, "include_notes": False}
    return asyncio.run(handle_procedure_locate(ProcedureLocateInput(**at, **asked)))


@_SHAPES
def test_a_match_serves_the_default_of_a_field_its_row_holds_in_another_shape(
    monkeypatch: pytest.MonkeyPatch, field: str, held: Any, default: Any
) -> None:
    """The match of such a row is served, with the field's default and the rest of the
    row as it is: the call that hits the row does not fail."""
    _stub_rows(monkeypatch, "asserted", **{field: held})
    asked = ProcedureMatchInput(org="o", namespace="ns", situation="x")
    (match,) = asyncio.run(handle_procedure_match(asked)).matches
    assert getattr(match, field) == default
    assert (match.name, match.status, match.run_stats) == (
        "ship",
        "exercised",
        {"total": 8, "ok": 4},
    )


@pytest.mark.parametrize(
    ("held", "read"),
    [(_PAST, 0), (2**63, 0), (-1, 0), (2**63 - 1, 2**63 - 1)],
    ids=["past_float_range", "past_64_bits", "negative", "largest"],
)
def test_a_match_reads_a_run_count_no_64_bit_integer_holds_as_0(
    monkeypatch: pytest.MonkeyPatch, held: int, read: int
) -> None:
    """A count past the largest a 64-bit integer holds, or below 0, is read as 0 in
    `run_stats` and in the calling agent's counts, and the utility and the status of the
    match follow the counts it serves; the largest such integer is served as it is."""
    counts = {"total": held, "ok": held}
    _stub_rows(monkeypatch, "asserted", run_stats=counts, run_stats_by_agent={"coder": counts})
    asked = ProcedureMatchInput(
        org="o", namespace="ns", agent="coder", situation="x", utility_weight=1.0
    )
    (match,) = asyncio.run(handle_procedure_match(asked)).matches
    assert match.run_stats == {"total": read, "ok": read} == match.for_agent
    assert match.status == ("exercised" if read else "authored")
    assert (match.utility == 0.0) is (read == 0)


@pytest.mark.parametrize(
    ("tags", "status"),
    [
        ("mined", "candidate"),
        ({"mined": True}, "candidate"),
        (["mined", 7], "candidate"),
        (7, "authored"),
        (None, "authored"),
    ],
    ids=["string", "object", "list", "number", "null"],
)
def test_a_never_run_row_whose_tags_name_mined_stays_a_candidate(
    monkeypatch: pytest.MonkeyPatch, tags: Any, status: str
) -> None:
    """The status reads `mined` from the `tags` a row holds as a list, a string or an
    object, as the use guidance reads them, so a never-run row that names it stays a
    candidate on a match and a locate, left out of a match that asks for none, where the
    match serves the strings of a list alone. `tags` of another type name none."""
    held = {"tags": tags, "run_stats": _NO_RUNS}
    _stub_rows(monkeypatch, "asserted", **held)
    asked = {"org": "o", "namespace": "ns", "situation": "x"}
    (match,) = asyncio.run(handle_procedure_match(ProcedureMatchInput(**asked))).matches
    assert (match.status, match.tags) == (status, ["mined"] if isinstance(tags, list) else [])
    proven = ProcedureMatchInput(include_candidates=False, **asked)
    assert len(asyncio.run(handle_procedure_match(proven)).matches) == (status != "candidate")
    _stub_row(monkeypatch, "asserted", **held)
    assert _locate(at="run_tests").status == status


@_SHAPES
def test_a_list_serves_a_row_that_holds_a_field_in_another_shape(
    monkeypatch: pytest.MonkeyPatch, field: str, held: Any, default: Any
) -> None:
    """The row is listed, with the strings of the list of tags its body holds and none
    where it holds no list."""
    _stub_rows(monkeypatch, "asserted", **{field: held})
    _listed(monkeypatch, "asserted")
    listed = asyncio.run(handle_procedure_list(ProcedureListInput(org="o", namespace="ns")))
    (row,) = listed.procedures
    assert (row.memory_key, row.name) == (KEY, "ship")
    assert row.tags == (default if field == "tags" else [SAID])


@_SHAPES
def test_a_locate_serves_a_row_that_holds_a_field_in_another_shape(
    monkeypatch: pytest.MonkeyPatch, field: str, held: Any, default: Any
) -> None:
    """`procedure.locate` answers the row: a graph its model refuses, one that is neither
    an object nor null included, is read as an empty one, which matches no node and lists
    no entry, and a row that holds another field in another shape is located in its graph
    as any other."""
    _stub_row(monkeypatch, "asserted", **{field: held})
    out = _locate(at="run_tests")
    assert (out.name, out.status, out.run_stats) == ("ship", "exercised", {"total": 8, "ok": 4})
    if field == "graph":
        assert (out.matched, out.active, out.entry_nodes, out.hops) == (False, None, [], [])
    else:
        assert out.matched and out.active["id"] == "t"


@pytest.mark.parametrize(
    ("steps", "entry"),
    [
        (["start", "done"], ["n1"]),
        (["x" * 3000, "done"], []),
        (_MOST_STEPS, ["n1"]),
        (_PAST_STEPS, []),
    ],
    ids=["ok", "long", "as_many_as_a_graph_holds_nodes", "more_than_a_graph_holds_nodes"],
)
def test_a_locate_of_a_row_with_no_graph_walks_its_steps_where_the_model_takes_them(
    monkeypatch: pytest.MonkeyPatch, steps: list[str], entry: list[str]
) -> None:
    """A row that holds no graph is located in the linear graph of its steps; steps the
    graph's model refuses (one longer than a node's text), and more steps than a stored
    graph holds nodes, are read as an empty graph."""
    _stub_row(monkeypatch, "asserted", graph=None, steps=steps)
    out = _locate(at="nowhere")
    assert (out.matched, out.entry_nodes) == (False, entry)


def test_a_locate_reads_a_run_count_no_64_bit_integer_holds_as_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = {"total": _PAST, "ok": _PAST}
    _stub_row(monkeypatch, "asserted", run_stats=counts, run_stats_by_agent={"coder": counts})
    out = _locate(agent="coder")
    assert out.run_stats == _NO_RUNS == out.for_agent
    assert out.status == "authored"


@pytest.mark.parametrize(
    ("held", "listed"),
    [(MAX_NODES, MAX_NODES), (MAX_NODES + 1, 0)],
    ids=["as_many_nodes_as_a_write_accepts", "one_node_more"],
)
def test_an_unmatched_locate_lists_the_entry_ids_of_a_graph_of_no_more_nodes_than_a_write_accepts(
    monkeypatch: pytest.MonkeyPatch, held: int, listed: int
) -> None:
    """A stored graph of as many nodes as a write accepts, none of them with an incoming
    edge: an `at` that names no node is answered every entry id, in `entry_nodes` and in
    the `rendered` text alike. A graph of one node more is none a procedure write and its
    folds leave, and is located as an empty one: no entry id."""
    nodes = [{"id": f"e{i}"} for i in range(held)]
    _stub_row(monkeypatch, "imported", graph={"nodes": nodes})
    out = _locate(at="nowhere")
    assert out.matched is False
    assert out.entry_nodes == [f"e{i}" for i in range(listed)]
    assert out.rendered.count("[") == listed and ("[e0], [e1]" in out.rendered) is bool(listed)


def test_a_locate_lists_no_more_transitions_than_a_graph_loom_accepts_holds_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored graph of as many nodes as a write accepts and more edges, as a fold with
    no bound on its edges grew it: the node the agent is at, which it visits again, leads
    to every other node, and each of those to four more. `hops` holds the first
    `MAX_EDGES` transitions over its two layers, the second cut there, and `exits` and
    the `rendered` text no more."""
    fan = MAX_NODES - 1
    nodes = [{"id": "hub"}, *({"id": f"n{i}"} for i in range(fan))]
    edges = [{"src": "hub", "dst": f"n{i}"} for i in range(fan)]
    edges += [
        {"src": f"n{i}", "dst": f"n{(i + step) % fan}"} for i in range(fan) for step in range(1, 5)
    ]
    assert len(edges) > MAX_EDGES
    _stub_row(monkeypatch, "imported", graph={"nodes": nodes, "edges": edges})
    out = _locate(at="hub", recent_path=["hub", "hub"])
    assert out.matched and [len(layer) for layer in out.hops] == [fan, MAX_EDGES - fan]
    assert out.looping and len(out.exits) == fan
    assert out.rendered.count("\n- [") == MAX_EDGES


@pytest.mark.parametrize(
    ("held", "recorded"),
    [("three", 1), (2**32, 1), (True, 1), (0, 1), (7, 7)],
    ids=["string", "past_the_ledger_column", "boolean", "zero", "integer"],
)
def test_a_run_of_a_row_whose_revision_is_no_number_is_recorded_against_revision_1(
    monkeypatch: pytest.MonkeyPatch, held: Any, recorded: int
) -> None:
    """`procedure.record_run` reads the row's revision as every read does: the integer
    the row holds, from 1 to the largest the ledger's column stores, and 1 for anything
    else."""
    _stub_row(monkeypatch, "asserted", revision=held)
    revisions: list[Any] = []

    async def _record(**run: Any) -> None:
        revisions.append(run["revision"])

    async def _no_runs(**_k: Any) -> tuple[int, int]:
        return 0, 0

    monkeypatch.setattr(procedure_ledger, "record", _record)
    monkeypatch.setattr(procedure_ledger, "count_since", _no_runs)
    asked = ProcedureRecordRunInput(org="o", namespace="ns", memory_key=KEY)
    out = asyncio.run(handle_procedure_record_run(asked))
    assert revisions == [recorded]
    assert out.run_stats == {"total": 8, "ok": 4, "unfolded": 0}


def test_a_run_answers_no_count_past_the_largest_the_reads_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `procedure.record_run` adds the runs not folded yet past the largest
    count a read serves: its answer would name a `total` no other answer does."""
    _stub_row(monkeypatch, "asserted", run_stats={"total": COUNT_MAX, "ok": COUNT_MAX - 1})

    async def _record(**_run: Any) -> None:
        return None

    async def _unfolded(**_k: Any) -> tuple[int, int]:
        return 3, 2

    monkeypatch.setattr(procedure_ledger, "record", _record)
    monkeypatch.setattr(procedure_ledger, "count_since", _unfolded)
    asked = ProcedureRecordRunInput(org="o", namespace="ns", memory_key=KEY)
    out = asyncio.run(handle_procedure_record_run(asked))
    assert out.run_stats == {"total": COUNT_MAX, "ok": COUNT_MAX, "unfolded": 3}


def _ledger(
    monkeypatch: pytest.MonkeyPatch, by_revision: dict[int, tuple[int, int]] | None = None
) -> None:
    """The run ledger holds no run the row has not folded and no costed run, and
    `by_revision` as each revision's `(total, ok)` runs: none where it names none."""
    _no_unfolded_runs(monkeypatch)

    async def _by_revision(**_k: Any) -> dict[int, tuple[int, int]]:
        return dict(by_revision or {})

    async def _no_costs(**_k: Any) -> dict[int, dict[str, float]]:
        return {}

    monkeypatch.setattr(procedure_ledger, "stats_by_revision", _by_revision)
    monkeypatch.setattr(procedure_ledger, "cost_by_revision", _no_costs)


def _a_write(
    monkeypatch: pytest.MonkeyPatch, write: str, held: dict[str, Any]
) -> tuple[Callable[[], Any], list[Any]]:
    """The call of `write` over a row that holds `held` beside its procedure, written in
    Loom, and the list the versions it writes are recorded in. A fork copies the row from
    another namespace. A `revert` is an evolve of a row at revision 9 whose revision
    under test (`_UNDER_TEST`, unless `held` names another) lost every run, and a
    `withdrawal` a revise of that row to the accepted graph. The row holds a copy of
    `held`: a write changes the records it reads in place."""
    if write in ("revert", "withdrawal"):
        held = {"revision": 9, "pending_revision": _UNDER_TEST} | held
    held = copy.deepcopy(held)
    if write == "fork":
        rec = _wire(monkeypatch, auth=_auth(namespaces=("team", "library")), source_holds=held)
        fork = ProcedureForkInput(
            org="o", namespace="team", from_namespace="library", memory_key="procedure_ship_it"
        )
        return (lambda: asyncio.run(handle_procedure_fork(fork))), rec["sets"]
    sets = _stub_row(monkeypatch, "asserted", **held)
    _ledger(monkeypatch, {7: (10, 10), 9: (10, 0)} if write == "revert" else None)
    at = {"org": "o", "namespace": "ns", "memory_key": KEY}
    if write == "evolve":
        return (lambda: asyncio.run(handle_procedure_evolve(ProcedureEvolveInput(**at)))), sets
    if write == "revert":
        evolve = ProcedureEvolveInput(gate_mode="margin", **at)
        return (lambda: asyncio.run(handle_procedure_evolve(evolve))), sets
    revise = ProcedureReviseInput(graph=_REVISED, **at)
    return (lambda: asyncio.run(handle_procedure_revise(revise))), sets


@_WRITES
@_SHAPES
def test_a_write_over_a_row_that_holds_a_field_in_another_shape_is_refused(
    monkeypatch: pytest.MonkeyPatch, write: str, field: str, held: Any, default: Any
) -> None:
    """`procedure.evolve`, `procedure.revise` and a `procedure.fork` of the row answer
    422 `procedure_unreadable` with the field at fault, in words that repeat none of the
    row's text, and write no version."""
    run, sets = _a_write(monkeypatch, write, {field: held})
    with pytest.raises(ValidationError) as refused:
        run()
    assert refused.value.status_code == 422
    assert refused.value.extra == {"reason": "procedure_unreadable", "fields": [field]}
    said = str(refused.value)
    assert "cannot be read" in said and f"`{field}`" in said and SAID not in said
    # No step holds for every such row, so the refusal names none.
    assert said.endswith("in another shape than Loom writes")
    assert sets == []


@_WRITES
@pytest.mark.parametrize(
    "steps",
    [["x" * 3000, "done"], [7, "x" * 3000], _PAST_STEPS],
    ids=["long", "long_beside_a_number", "more_than_a_graph_holds_nodes"],
)
def test_a_write_over_a_row_with_no_graph_whose_steps_make_none_names_the_steps(
    monkeypatch: pytest.MonkeyPatch, write: str, steps: list[Any]
) -> None:
    """A row that holds no graph is walked in the linear graph of its steps: where the
    graph's model refuses a step (one longer than a node's text), or the steps are more
    than a stored graph holds nodes, the refusal names `steps`, and nothing is written.
    It names `steps` once where the list holds a non-string too, which the read of the
    steps leaves out."""
    run, sets = _a_write(monkeypatch, write, {"graph": None, "steps": steps})
    with pytest.raises(ValidationError) as refused:
        run()
    assert refused.value.extra == {"reason": "procedure_unreadable", "fields": ["steps"]}
    assert str(refused.value).count("`steps`") == 1
    assert sets == []


@_WRITES
def test_a_write_walks_a_row_with_no_graph_and_as_many_steps_as_a_graph_holds_nodes(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """The linear graph of as many steps as a stored graph holds nodes is one a write
    walks: no write over the row is refused, and an evolve and a fork store that graph,
    where a revise stores the caller's."""
    run, sets = _a_write(monkeypatch, write, {"graph": None, "steps": _MOST_STEPS})
    run()
    (written,) = sets
    if write != "revise":
        assert len(written.value["graph"]["nodes"]) == MAX_NODES


def test_a_match_and_a_list_serve_a_row_with_no_graph_and_more_steps_than_a_graph_holds_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A match serves such a row with no graph, as it serves every row that holds none,
    and the strings of its steps, and a list lists it: neither read walks the steps."""
    _stub_rows(monkeypatch, "asserted", graph=None, steps=_PAST_STEPS)
    _listed(monkeypatch, "asserted")
    asked = ProcedureMatchInput(org="o", namespace="ns", situation="x")
    (match,) = asyncio.run(handle_procedure_match(asked)).matches
    assert (match.name, match.graph, match.steps) == ("ship", None, _PAST_STEPS)
    listed = asyncio.run(handle_procedure_list(ProcedureListInput(org="o", namespace="ns")))
    assert [row.memory_key for row in listed.procedures] == [KEY]


@pytest.mark.parametrize("write", ["add", "revise"])
@pytest.mark.parametrize(
    "held",
    [{"stats": {"runs": 2**64 - 1}}, {"weight": float("inf")}],
    ids=["count_past_64_bits", "weight_not_finite"],
)
def test_a_write_refuses_a_caller_s_graph_that_no_read_would_serve(
    monkeypatch: pytest.MonkeyPatch, write: str, held: dict[str, Any]
) -> None:
    """`procedure.add` and `procedure.revise` answer 422 for a graph of the caller's
    that holds a count past the bound or a weight that is no finite number, as a read
    refuses a stored one, and write nothing: the graph a write stores of a caller's is
    one the reads serve."""
    node = {"id": "s", **{k: v for k, v in held.items() if k == "stats"}}
    edge = {"src": "s", "dst": "d", **{k: v for k, v in held.items() if k != "stats"}}
    graph = {"nodes": [node, {"id": "d"}], "edges": [edge]}
    sets = _stub_row(monkeypatch, "asserted")
    at = {"org": "o", "namespace": "ns"}
    call = (
        handle_procedure_add(
            ProcedureAddInput(name="ship", situation="x", steps=["s", "d"], graph=graph, **at)
        )
        if write == "add"
        else handle_procedure_revise(ProcedureReviseInput(memory_key=KEY, graph=graph, **at))
    )
    with pytest.raises(ValidationError, match="invalid procedure graph") as refused:
        asyncio.run(call)
    assert refused.value.status_code == 422
    assert f"no finite number from -{COUNT_MAX} to {COUNT_MAX}" in str(refused.value)
    assert sets == []


@_WRITES
def test_a_write_reads_a_run_count_no_64_bit_integer_holds_as_0_and_goes_on(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """A row's run counts are evidence, read as 0 where they are no count: the write
    stores its version, an evolve answers the counts it read and a fork's lineage keeps
    them."""
    run, sets = _a_write(monkeypatch, write, {"run_stats": {"total": _PAST, "ok": _PAST}})
    out = run()
    (written,) = sets
    if write == "evolve":
        assert out.run_stats == _NO_RUNS
    if write == "fork":
        assert out.forked_from["run_stats"] == _NO_RUNS == written.value["forked_from"]["run_stats"]


def test_an_evolve_keeps_the_run_counts_it_stores_at_the_largest_the_reads_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row whose run counts, the reporting agent's among them, are the largest the
    reads serve keeps them over one more run: the version an evolve stores holds counts
    every read serves. Fails when the fold adds past the bound, which stores counts the
    reads serve as 0."""
    most = {"total": COUNT_MAX, "ok": COUNT_MAX}
    sets = _stub_row(monkeypatch, "asserted", run_stats=most, run_stats_by_agent={"coder": most})

    async def _one_run(**_k: Any) -> list[dict[str, Any]]:
        run = {"path": ["s", "t", "d"], "ok": True, "note": "", "agent": "coder"}
        return [run | {"ts": "2026-05-17 12:00:00.000"}]

    monkeypatch.setattr(procedure_ledger, "unfolded", _one_run)
    asked = ProcedureEvolveInput(org="o", namespace="ns", memory_key=KEY)
    out = asyncio.run(handle_procedure_evolve(asked))
    (written,) = sets
    assert out.folded_runs == 1
    assert out.run_stats == most == written.value["run_stats"]
    assert written.value["run_stats_by_agent"] == {"coder": most}


# The accepted graph a revision under test is judged against, as the row keeps it.
_UNDER_TEST = {"prior_revision": 7, "graph": _REVISED, "steps": ["start"]}


@pytest.mark.parametrize("outcome", ["opened", "withdrawn"])
def test_a_revise_stores_no_revision_past_the_largest_the_reads_serve(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A row at the largest revision the run ledger stores keeps that number over a
    revision opened and over one withdrawn: the version stores a revision every read
    serves as the row holds it. Fails when the write stores the next number, which a
    read serves as 1 and every later write refuses."""
    held: dict[str, Any] = {"revision": _LAST_REVISION}
    if outcome == "withdrawn":
        held["pending_revision"] = _UNDER_TEST
    sets = _stub_row(monkeypatch, "asserted", **held)
    asked = ProcedureReviseInput(org="o", namespace="ns", memory_key=KEY, graph=_REVISED)
    out = asyncio.run(handle_procedure_revise(asked))
    (written,) = sets
    assert out.outcome == outcome
    assert out.revision == _LAST_REVISION == written.value["revision"]


def test_a_revert_stores_no_revision_past_the_largest_the_reads_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An evolve whose gate reverts the revision under test serves the accepted graph
    under the same number where the row is at the largest revision the ledger stores."""
    held = {"revision": _LAST_REVISION, "pending_revision": _UNDER_TEST}
    sets = _stub_row(monkeypatch, "asserted", **held)
    _ledger(monkeypatch, {7: (10, 10), _LAST_REVISION: (10, 0)})
    asked = ProcedureEvolveInput(org="o", namespace="ns", memory_key=KEY, gate_mode="margin")
    out = asyncio.run(handle_procedure_evolve(asked))
    (written,) = sets
    assert out.gate == "revert"
    assert out.revision == _LAST_REVISION == written.value["revision"]


# The topology of `_REVISED` beside a node the serving graph lacks, whose run count is
# past the bound: the graph's model takes it and no read serves it.
_COUNT_PAST = {
    "nodes": [*_REVISED["nodes"], {"id": "q", "stats": {"runs": 2**64 - 1}}],
    "edges": _REVISED["edges"],
}
# A graph none of whose nodes holds text: a revert or a withdrawal to it reads no step
# from the graph, so it stores the steps the revision under test keeps.
_NO_TEXT = {"nodes": [{"id": "p"}, {"id": "q"}], "edges": [{"src": "p", "dst": "q"}]}
# As many revision numbers as a write keeps in a list of them, and one more.
_KEPT = list(range(1, MAX_REVISIONS_KEPT + 1))
_PAST_KEPT = [*_KEPT, MAX_REVISIONS_KEPT + 1]
# Each bookkeeping record a write reads off the row, held in another shape than Loom
# writes: the record, what the row holds there, and the case's name.
_HELD: list[tuple[str, Any, str]] = [
    ("pending_revision", SAID, "no_object"),
    ("pending_revision", {"prior_revision": SAID}, "prior_revision_string"),
    ("pending_revision", {"prior_revision": "7"}, "prior_revision_digits"),
    ("pending_revision", {"prior_revision": None}, "prior_revision_null"),
    ("pending_revision", {"prior_revision": 2**32}, "prior_revision_past_the_ledger_column"),
    ("pending_revision", _UNDER_TEST | {"same_graph_revisions": 3}, "same_graph_number"),
    ("pending_revision", _UNDER_TEST | {"same_graph_revisions": [SAID]}, "same_graph_string"),
    (
        "pending_revision",
        _UNDER_TEST | {"same_graph_revisions": _PAST_KEPT},
        "same_graph_past_kept",
    ),
    ("pending_revision", _UNDER_TEST | {"graph": SAID}, "graph_string"),
    ("pending_revision", _UNDER_TEST | {"graph": {"nodes": [{"text": SAID}]}}, "graph_refused"),
    ("pending_revision", _UNDER_TEST | {"graph": _COUNT_PAST}, "graph_count_past_64_bits"),
    ("pending_revision", _UNDER_TEST | {"graph": _PAST_NODES}, "graph_past_the_stored_nodes"),
    ("pending_revision", _UNDER_TEST | {"graph": _PAST_EDGES}, "graph_past_the_stored_edges"),
    ("pending_revision", _UNDER_TEST | {"steps": SAID}, "steps_string"),
    ("pending_revision", _UNDER_TEST | {"steps": [7, "start"]}, "steps_hold_a_number"),
    ("revisions", 7, "number"),
    ("revisions", SAID, "string"),
    ("revisions", [SAID], "holds_a_string"),
    ("revisions", [{"revision": SAID}], "revision_string"),
    ("revisions", [{"revision": None}], "revision_null"),
    ("revisions", [{"revision": 9.0}], "revision_float"),
    ("revisions", [{"digest": "abc"}], "no_revision"),
    ("rejected", 7, "number"),
    ("rejected", SAID, "string"),
    ("rejected", [SAID], "holds_a_string"),
    ("runs", 7, "number"),
    ("runs", SAID, "string"),
    ("runs", [SAID], "holds_a_string"),
    ("runs", [{"path": SAID}], "path_string"),
    ("runs", [{"path": ["s"], "steps": -1}], "steps_below_0"),
    ("runs", [{"path": ["s"]}] * (MAX_RUNS_KEPT + 1), "more_than_a_fold_keeps"),
    ("baseline_revision", SAID, "no_object"),
    ("baseline_revision", {"serving": 1, "revisions": 7}, "revisions_number"),
    ("baseline_revision", {"serving": 1, "revisions": [SAID]}, "revisions_hold_a_string"),
    ("baseline_revision", {"serving": 1, "revisions": [True]}, "revisions_hold_a_boolean"),
    ("baseline_revision", {"serving": 1, "revisions": _PAST_KEPT}, "revisions_past_kept"),
    ("ledger_folded_through", SAID, "words"),
    ("ledger_folded_through", 7, "number"),
    ("ledger_folded_through", 0, "number_0"),
    ("ledger_folded_through", False, "false"),
    ("ledger_folded_through", "2026-05-17T12:00:00Z", "another_format"),
    ("ledger_folded_through", "0999-05-17 12:00:00.000", "year_of_three_digits"),
]
_RECORDS = pytest.mark.parametrize(
    ("record", "held"),
    [(record, held) for record, held, _ in _HELD],
    ids=[f"{record}_{name}" for record, _, name in _HELD],
)
_WRITES_OVER = pytest.mark.parametrize(
    "write", ["evolve", "revise", "fork", "revert", "withdrawal"]
)
# A timestamp as the run ledger prints one, which a fold stores as the row's watermark.
_FOLDED_THROUGH = "2026-05-17 12:00:00.000"
# A run as a fold keeps it in the row's `runs`.
_RUN = {"path": ["s", "t", "d"], "ts": _FOLDED_THROUGH}
# Each bookkeeping record as Loom writes it, on a row at revision 9: `runs` holds as many
# as a fold keeps, the last one failed.
_AS_WRITTEN: dict[str, Any] = {
    "pending_revision": _UNDER_TEST
    | {"same_graph_revisions": [5, 3], "reason": SAID, "by": "coder", "ts": _FOLDED_THROUGH},
    "revisions": [{"revision": 9, "digest": "abc", "reason": SAID, "outcome": "pending"}],
    "rejected": [{"revision": 8, "digest": "abc", "reason": SAID, "steps": [SAID]}],
    "runs": [_RUN] * (MAX_RUNS_KEPT - 1) + [_RUN | {"ok": False, "note": SAID}],
    "baseline_revision": {"serving": 9, "revisions": [7]},
    "ledger_folded_through": _FOLDED_THROUGH,
}


@_WRITES_OVER
@_RECORDS
def test_a_write_over_a_row_that_holds_a_record_in_another_shape_is_refused(
    monkeypatch: pytest.MonkeyPatch, write: str, record: str, held: Any
) -> None:
    """`procedure.evolve`, `procedure.revise` and a `procedure.fork` of the row, an evolve
    whose gate would revert and a revise that would withdraw answer 422
    `procedure_unreadable` with the record at fault, in words that repeat none of the
    row's text, and write no version. Fails when a write converts the record first: it
    then fails with an internal error, or stores what the conversion made of it."""
    run, sets = _a_write(monkeypatch, write, {record: held})
    with pytest.raises(ValidationError) as refused:
        run()
    assert refused.value.status_code == 422
    assert refused.value.extra == {"reason": "procedure_unreadable", "fields": [record]}
    said = str(refused.value)
    assert f"`{record}`" in said and SAID not in said
    assert said.endswith("in another shape than Loom writes")
    assert sets == []


@pytest.mark.parametrize("write", ["revert", "withdrawal"])
@pytest.mark.parametrize(
    ("held", "accepted"),
    [
        ({"steps": "start"}, _NO_TEXT),
        ({"steps": [7]}, _NO_TEXT),
        ({}, _COUNT_PAST),
    ],
    ids=["steps_string", "steps_hold_a_number", "graph_count_past_64_bits"],
)
def test_a_revert_or_a_withdrawal_stores_nothing_of_a_record_held_in_another_shape(
    monkeypatch: pytest.MonkeyPatch, write: str, held: dict[str, Any], accepted: dict[str, Any]
) -> None:
    """A revert and a withdrawal serve the accepted graph the revision under test keeps
    and, where that graph has no step, the steps it keeps. Fails when one stores the
    characters of a string of steps as the row's steps, or a graph with a count no read
    serves, and when the refusal comes after the fold and the gate and names the field
    the write made (`steps`, `graph`) for the record the row holds."""
    under_test = {"prior_revision": 7, "graph": accepted} | held
    sets = _stub_row(monkeypatch, "asserted", revision=9, pending_revision=under_test)
    _ledger(monkeypatch, {7: (10, 10), 9: (10, 0)})
    at = {"org": "o", "namespace": "ns", "memory_key": KEY}
    # A withdrawal proposes the accepted graph's topology, with no count of its own.
    proposed = {"nodes": [{"id": n["id"], "text": n.get("text", "")} for n in accepted["nodes"]]}
    call = (
        handle_procedure_evolve(ProcedureEvolveInput(gate_mode="margin", **at))
        if write == "revert"
        else handle_procedure_revise(
            ProcedureReviseInput(graph=proposed | {"edges": accepted["edges"]}, **at)
        )
    )
    with pytest.raises(ValidationError) as refused:
        asyncio.run(call)
    assert refused.value.extra == {"reason": "procedure_unreadable", "fields": ["pending_revision"]}
    assert sets == []


def test_a_refusal_names_each_field_and_each_record_at_fault_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that holds several fields and records in another shape is refused once, with
    the fields first and then the records, each named once."""
    held = {"revision": "three", "runs": 7, "pending_revision": SAID, "revisions": [SAID, 7]}
    run, sets = _a_write(monkeypatch, "revise", held)
    with pytest.raises(ValidationError) as refused:
        run()
    fields = ["revision", "pending_revision", "revisions", "runs"]
    assert refused.value.extra == {"reason": "procedure_unreadable", "fields": fields}
    assert [str(refused.value).count(f"`{name}`") for name in fields] == [1, 1, 1, 1]
    assert sets == []


def test_an_evolve_refuses_a_watermark_that_is_no_timestamp_before_it_reads_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger read of an evolve binds the row's `ledger_folded_through` as a
    timestamp. Fails when the evolve sends that read for a watermark that is none: the
    statement fails with an internal error."""
    sets = _stub_row(monkeypatch, "asserted", ledger_folded_through=SAID)
    bound: list[str] = []

    async def _unfolded(**read: Any) -> list[dict[str, Any]]:
        bound.append(read["since"])
        return []

    monkeypatch.setattr(procedure_ledger, "unfolded", _unfolded)
    asked = ProcedureEvolveInput(org="o", namespace="ns", memory_key=KEY)
    with pytest.raises(ValidationError) as refused:
        asyncio.run(handle_procedure_evolve(asked))
    assert refused.value.extra["fields"] == ["ledger_folded_through"]
    assert bound == [] and sets == []


@_WRITES_OVER
def test_a_write_over_a_row_whose_watermark_is_the_empty_string_stores_its_version(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """A `ledger_folded_through` that is the empty string holds no watermark, as null
    holds none: it binds as the epoch and every run's timestamp compares after it, so no
    write over the row is refused."""
    run, sets = _a_write(monkeypatch, write, {"ledger_folded_through": ""})
    run()
    assert len(sets) == 1


def test_an_evolve_folds_every_run_of_a_row_whose_watermark_is_the_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An evolve of such a row reads the ledger from its start, folds the run it finds
    and stores the run's timestamp as the watermark, which the write then reads as one."""
    sets = _stub_row(monkeypatch, "asserted", ledger_folded_through="")
    bound: list[str] = []

    async def _unfolded(**read: Any) -> list[dict[str, Any]]:
        bound.append(read["since"])
        return [{"path": ["t"], "ok": True, "note": "", "agent": "coder", "ts": _FOLDED_THROUGH}]

    monkeypatch.setattr(procedure_ledger, "unfolded", _unfolded)
    asked = ProcedureEvolveInput(org="o", namespace="ns", memory_key=KEY)
    out = asyncio.run(handle_procedure_evolve(asked))
    (written,) = sets
    assert (bound, out.folded_runs) == ([""], 1)
    assert written.value["ledger_folded_through"] == _FOLDED_THROUGH


@_WRITES_OVER
def test_a_write_over_a_row_that_holds_as_many_revision_numbers_as_a_write_keeps_stores_its_version(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """A list of as many revision numbers as a write keeps is in Loom's shape, in a
    revision under test's `same_graph_revisions` and in a `baseline_revision`: no write
    over the row is refused."""
    held: dict[str, Any] = {"revision": 9, "baseline_revision": {"serving": 9, "revisions": _KEPT}}
    if write != "revise":
        held["pending_revision"] = _UNDER_TEST | {"same_graph_revisions": _KEPT}
    run, sets = _a_write(monkeypatch, write, held)
    run()
    (written,) = sets
    if write in ("revert", "withdrawal"):
        # The accepted graph serves again: its number, then the ones before, cut to 16.
        assert written.value["baseline_revision"]["revisions"] == [7, *_KEPT[:-1]]


# Each record, and each part of one a write reads, held as null. A row with no revision
# under test has none to revert or withdraw, so those two writes are left out for it.
_NOTHING: list[tuple[dict[str, Any], str]] = [
    ({"pending_revision": None}, "pending_revision"),
    ({"pending_revision": _UNDER_TEST | {"same_graph_revisions": None}}, "same_graph_revisions"),
    ({"pending_revision": _UNDER_TEST | {"steps": None}}, "steps_under_test"),
    ({"revisions": None}, "revisions"),
    ({"rejected": None}, "rejected"),
    ({"runs": None}, "runs"),
    ({"baseline_revision": None}, "baseline_revision"),
    ({"baseline_revision": {"serving": 9, "revisions": None}}, "baseline_revisions"),
    ({"ledger_folded_through": None}, "ledger_folded_through"),
]


@_WRITES_OVER
@pytest.mark.parametrize("held", [held for held, _ in _NOTHING], ids=[name for _, name in _NOTHING])
def test_a_write_over_a_row_that_holds_a_record_as_null_stores_its_version(
    monkeypatch: pytest.MonkeyPatch, write: str, held: dict[str, Any]
) -> None:
    """A record that is null holds nothing, and so does a null `same_graph_revisions` or
    `steps` of a revision under test and a null `revisions` of a `baseline_revision`: no
    write over the row is refused or fails on it."""
    if held == {"pending_revision": None} and write in ("revert", "withdrawal"):
        pytest.skip("a row with no revision under test has none to revert or withdraw")
    run, sets = _a_write(monkeypatch, write, {"revision": 9} | held)
    run()
    assert len(sets) == 1


def test_an_accept_records_refused_a_procedure_item_over_a_row_that_holds_a_record_in_another_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The accept of a correction plan publishes a `procedure` item as a
    `procedure.revise`. Over a row that holds a bookkeeping record in another shape it
    records the item `refused` with the revise's reason and writes no version."""
    from server.knowledge.app import corrections_apply
    from server.knowledge.domain import correction_plan as plan_rules

    sets = _stub_row(monkeypatch, "asserted", rejected=SAID)
    asked = ProcedureReviseInput(graph=_REVISED, org="o", namespace="ns", memory_key=KEY)
    target = {
        "agent": asked.agent,
        "user_id": asked.user_id,
        "session_id": asked.session_id,
        "memory_key": KEY,
        "graph_digest": "d" * 64,
    }
    item = {"item": "steps", "action": plan_rules.PROCEDURE, "target": target, "value": _REVISED}
    row = {"org": "o", "namespace": "ns", "correction_id": "c1"}
    outcome = asyncio.run(corrections_apply._publish(row, item, None))
    assert (outcome["state"], outcome["code"], outcome["reason"]) == (
        "refused",
        "VALIDATION_FAILED",
        "procedure_unreadable",
    )
    assert sets == []


@_WRITES_OVER
def test_a_write_over_a_row_that_holds_each_record_as_loom_writes_it_stores_its_version(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """A row that holds every bookkeeping record in Loom's shape refuses no write: an
    evolve leaves the revision under test undecided or reverts it, a revise opens a
    revision over a row with none under test or withdraws the one under test, and a fork
    copies the row."""
    held = {"revision": 9} | _AS_WRITTEN
    if write == "revise":
        del held["pending_revision"]
    run, sets = _a_write(monkeypatch, write, held)
    out = run()
    (written,) = sets
    stored = written.value
    if write == "evolve":
        assert out.gate == "undecided" and stored["pending_revision"]["prior_revision"] == 7
    if write == "revise":
        # The accepted graph served again as revision 9, so its earlier number is kept.
        assert out.outcome == "opened" and (out.revision, out.prior_revision) == (10, 9)
        assert stored["pending_revision"]["same_graph_revisions"] == [7]
    if write == "fork":
        assert out.forked_from["revision"] == 9 and stored["runs"] == []
    if write == "revert":
        assert out.gate == "revert" and stored["rejected"][-1]["revision"] == 9
    if write == "withdrawal":
        assert out.outcome == "withdrawn" and stored["revisions"][-1]["outcome"] == "withdrawn"
    if write in ("revert", "withdrawal"):
        assert stored["revision"] == 10 and "pending_revision" not in stored
        assert stored["baseline_revision"] == {"serving": 10, "revisions": [7, 5, 3]}
        assert stored["steps"] == ["start", SAID]


# Every ordered pair of as many nodes as a stored graph holds: the transitions the edges a
# fold adds are taken from.
_IDS = [f"n{i}" for i in range(MAX_NODES)]
_PAIRS = [(a, b) for a in _IDS for b in _IDS if a != b]
# How many edges a graph within the stored bound holds: one more than a write accepts,
# several thousand, and as many as the bound.
_GROWN = [MAX_EDGES + 1, 5 * MAX_EDGES, MAX_STORED_EDGES]
_GROWN_IDS = ["one_more_than_a_write_accepts", "several_thousand", "as_many_as_the_bound"]
_WITHIN = pytest.mark.parametrize("edges", _GROWN, ids=_GROWN_IDS)


def _grown(edges: int) -> dict[str, Any]:
    """A graph within the stored bound: as many nodes as a write accepts and `edges`
    transitions, each between another ordered pair of them and, past the last pair, from
    the first again. Up to one for each pair it is what a fold with no bound on its edges
    leaves of a graph a write accepted."""
    held = itertools.islice(itertools.cycle(_PAIRS), edges)
    return {
        "nodes": [{"id": i, "text": i} for i in _IDS],
        "edges": [{"src": a, "dst": b} for a, b in held],
    }


@_WITHIN
def test_the_reads_serve_a_graph_within_the_stored_bound(
    monkeypatch: pytest.MonkeyPatch, edges: int
) -> None:
    """A graph of as many nodes as a write accepts and more edges, up to the stored bound,
    is in Loom's shape: a match serves it whole, a list lists its row, and a locate finds
    the node the agent is at and lists `MAX_EDGES` transitions ahead."""
    grown = _grown(edges)
    _stub_rows(monkeypatch, "asserted", graph=grown)
    _listed(monkeypatch, "asserted")
    asked = ProcedureMatchInput(org="o", namespace="ns", situation="x")
    (match,) = asyncio.run(handle_procedure_match(asked)).matches
    assert (len(match.graph["nodes"]), len(match.graph["edges"])) == (MAX_NODES, edges)
    listed = asyncio.run(handle_procedure_list(ProcedureListInput(org="o", namespace="ns")))
    assert [row.memory_key for row in listed.procedures] == [KEY]
    _stub_row(monkeypatch, "asserted", graph=grown)
    out = _locate(at="n0")
    assert out.matched and out.active["id"] == "n0"
    assert sum(len(layer) for layer in out.hops) == MAX_EDGES


@_WITHIN
@_WRITES
def test_a_write_over_a_graph_within_the_stored_bound_stores_its_version(
    monkeypatch: pytest.MonkeyPatch, write: str, edges: int
) -> None:
    """No write over such a row refuses it as a row in another shape: the version an
    evolve and a fork hand to the memory write holds the graph with every edge it holds,
    and a revise keeps it whole as the accepted graph. The memory write is a stub here:
    what it refuses of a row is its own to check."""
    run, sets = _a_write(monkeypatch, write, {"graph": _grown(edges)})
    run()
    (written,) = sets
    stored = written.value["pending_revision"] if write == "revise" else written.value
    assert (len(stored["graph"]["nodes"]), len(stored["graph"]["edges"])) == (MAX_NODES, edges)


def test_an_evolve_folds_a_run_into_a_graph_of_more_edges_than_a_write_accepts_and_adds_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run folded into such a graph counts on its nodes and on the transitions the graph
    holds, and adds no edge for one it lacks: the version stored holds the edges the row
    held."""
    edges = 5 * MAX_EDGES
    sets = _stub_row(monkeypatch, "asserted", graph=_grown(edges))

    async def _one_run(**_k: Any) -> list[dict[str, Any]]:
        run = {"path": ["n0", "n1", "n200", "n201"], "ok": True, "note": "", "agent": "coder"}
        return [run | {"ts": _FOLDED_THROUGH}]

    monkeypatch.setattr(procedure_ledger, "unfolded", _one_run)
    asked = ProcedureEvolveInput(org="o", namespace="ns", memory_key=KEY)
    out = asyncio.run(handle_procedure_evolve(asked))
    (written,) = sets
    stored = written.value["graph"]
    taken = {(e["src"], e["dst"]): e["weight"] for e in stored["edges"]}
    assert out.folded_runs == 1 and len(stored["edges"]) == edges == len(taken)
    assert (taken["n0", "n1"], taken["n1", "n200"]) == (1.0, 1.0)
    assert ("n200", "n201") not in taken
    assert [n["stats"]["runs"] for n in stored["nodes"][:2]] == [1, 1]


@pytest.mark.parametrize("edges", _GROWN[:2], ids=_GROWN_IDS[:2])
@pytest.mark.parametrize("write", ["evolve", "revise", "fork", "revert"])
def test_a_write_over_a_revision_under_test_whose_accepted_graph_a_fold_grew_stores_its_version(
    monkeypatch: pytest.MonkeyPatch, write: str, edges: int
) -> None:
    """The accepted graph a revision under test keeps is the one that served before it,
    with every edge a fold added to that one: no write over the row is refused, an evolve
    that leaves the revision undecided and a revise that supersedes it keep the graph
    whole, and a revert serves it again with every edge."""
    under_test = _UNDER_TEST | {"graph": _grown(edges)}
    run, sets = _a_write(monkeypatch, write, {"revision": 9, "pending_revision": under_test})
    run()
    (written,) = sets
    if write == "revert":
        assert len(written.value["graph"]["edges"]) == edges
    if write in ("evolve", "revise"):
        assert len(written.value["pending_revision"]["graph"]["edges"]) == edges


def test_the_graph_a_revision_under_test_keeps_has_the_bound_of_a_serving_one() -> None:
    """The bound of the graph a revision under test keeps is the bound of a serving one:
    a row whose record holds a graph of as many edges as a stored graph holds
    (`MAX_STORED_EDGES`) is one a write walks. Fails when the record's bound is lower than
    the serving graph's."""
    under_test = _UNDER_TEST | {"graph": _grown(MAX_STORED_EDGES)}
    walked = refuse_unreadable(_procedure() | {"revision": 9, "pending_revision": under_test})
    assert [node.id for node in walked.nodes] == ["s", "t", "x", "d"]


def test_a_graph_past_the_stored_bound_is_answered_none_before_its_model_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lengths are read first: a graph past the stored bound, and the steps of a row
    with no graph that are more than a graph holds nodes, are answered none before the
    graph's model reads a node or an edge and before the linear graph of the steps is
    built. Fails when the size check runs after either, which walks a graph of any size
    before the row is refused."""

    class _Read(Exception):
        """The graph's model, or the linear graph of the steps, was reached."""

    def _reached(*_a: Any, **_k: Any) -> None:
        raise _Read

    monkeypatch.setattr(ProcedureGraph, "model_validate", _reached)
    monkeypatch.setattr(procedure, "steps_to_graph", _reached)
    assert served_graph({"graph": _PAST_NODES}) is None
    assert served_graph({"graph": _PAST_EDGES}) is None
    assert _walked_graph({"graph": None, "steps": _PAST_STEPS}) is None
    # Within the bound both are reached, so the answers above come from the lengths alone.
    with pytest.raises(_Read):
        served_graph({"graph": {"nodes": [{"id": "s"}]}})
    with pytest.raises(_Read):
        _walked_graph({"graph": None, "steps": _MOST_STEPS})


@_RECORDS
def test_a_read_serves_a_row_that_holds_a_record_in_another_shape(
    monkeypatch: pytest.MonkeyPatch, record: str, held: Any
) -> None:
    """No read converts a bookkeeping record: `procedure.match`, `procedure.list` and
    `procedure.locate` answer the row as any other, and a match serves no rejected
    revision of a `rejected` that is no list of objects."""
    _stub_rows(monkeypatch, "asserted", **{record: held})
    _listed(monkeypatch, "asserted")
    asked = ProcedureMatchInput(org="o", namespace="ns", situation="x")
    (match,) = asyncio.run(handle_procedure_match(asked)).matches
    assert (match.name, match.revision, match.steps) == ("ship", 1, [SAID, "done"])
    assert match.rejected_revisions == []
    listed = asyncio.run(handle_procedure_list(ProcedureListInput(org="o", namespace="ns")))
    assert [row.memory_key for row in listed.procedures] == [KEY]
    _stub_row(monkeypatch, "asserted", **{record: held})
    out = _locate(at="run_tests")
    assert out.matched and out.active["id"] == "t"


def _a_run(
    monkeypatch: pytest.MonkeyPatch, **held: Any
) -> tuple[Callable[[], Any], list[int], list[str]]:
    """The call of `procedure.record_run` over a row that holds `held` beside its
    procedure, the revision of each run the ledger inserts, and the watermark of each
    count it is asked for after."""
    _stub_row(monkeypatch, "asserted", **held)
    inserted: list[int] = []
    counted: list[str] = []

    async def _record(**run: Any) -> None:
        inserted.append(run["revision"])

    async def _count(**read: Any) -> tuple[int, int]:
        counted.append(read["since"])
        return 1, 1

    monkeypatch.setattr(procedure_ledger, "record", _record)
    monkeypatch.setattr(procedure_ledger, "count_since", _count)
    asked = ProcedureRecordRunInput(org="o", namespace="ns", memory_key=KEY)
    return (lambda: asyncio.run(handle_procedure_record_run(asked))), inserted, counted


@pytest.mark.parametrize(
    "held",
    [held for record, held, _ in _HELD if record == "ledger_folded_through"],
    ids=[name for record, _, name in _HELD if record == "ledger_folded_through"],
)
def test_a_run_of_a_row_whose_watermark_is_no_timestamp_is_refused_before_it_is_recorded(
    monkeypatch: pytest.MonkeyPatch, held: Any
) -> None:
    """`procedure.record_run` inserts its run and then counts the runs after the row's
    `ledger_folded_through`, which the count binds as a timestamp. Fails when the call
    inserts for a watermark that is none: the count then fails, and the same call sent
    again records the run a second time."""
    run, inserted, counted = _a_run(monkeypatch, ledger_folded_through=held)
    with pytest.raises(ValidationError) as refused:
        run()
    assert refused.value.status_code == 422
    assert refused.value.extra == {
        "reason": "procedure_unreadable",
        "fields": ["ledger_folded_through"],
    }
    assert SAID not in str(refused.value)
    assert inserted == [] and counted == []


@pytest.mark.parametrize(
    ("held", "since"),
    [(_FOLDED_THROUGH, _FOLDED_THROUGH), (None, ""), ("", "")],
    ids=["timestamp", "null", "empty"],
)
def test_a_run_is_counted_from_the_watermark_its_row_holds(
    monkeypatch: pytest.MonkeyPatch, held: Any, since: str
) -> None:
    """A run of a row whose `ledger_folded_through` is a timestamp as the ledger prints
    one, null or the empty string is inserted once and counted from that watermark, the
    last two from the ledger's start."""
    run, inserted, counted = _a_run(monkeypatch, ledger_folded_through=held)
    assert run().run_stats == {"total": 9, "ok": 5, "unfolded": 1}
    assert (inserted, counted) == ([1], [since])


@pytest.mark.parametrize(
    ("record", "held"),
    [(record, held) for record, held, _ in _HELD if record != "ledger_folded_through"],
    ids=[f"{record}_{name}" for record, _, name in _HELD if record != "ledger_folded_through"],
)
def test_a_run_is_recorded_over_a_row_that_holds_another_record_in_another_shape(
    monkeypatch: pytest.MonkeyPatch, record: str, held: Any
) -> None:
    """`procedure.record_run` reads no other bookkeeping record, so it refuses for none:
    the run is inserted once and counted."""
    run, inserted, counted = _a_run(monkeypatch, **{record: held})
    assert run().run_stats["unfolded"] == 1
    assert (inserted, counted) == ([1], [""])
