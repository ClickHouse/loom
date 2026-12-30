"""A directed flow cites only current, uniquely owned call expressions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Never

import pytest

from server.code.api.models_symbol import CodeEditContextInput, CodeSymbolOutput
from server.code.app.symbol import flow, handle_code_edit_context
from server.code.domain.flow import MAX_SITES, Walk, inspect_body
from server.code.domain.units import estimate_json_tokens
from server.code.store.index.symbol_rank import _prefer_scip
from server.core import ch
from server.core.errors import ValidationError
from tests.unit.code_edit_fakes import EditRepo, code_plane_on, edit_row

SHA = "a" * 40
OTHER = "b" * 40


class Graph(EditRepo):
    def __init__(self):
        super().__init__([])
        self.sources = {}
        self.edges = []
        self.reads = []
        self.generation = 0
        self.drift = False
        self.stale = set()

    def node(
        self,
        sid: str,
        code: str = "    return 1",
        *,
        name: str | None = None,
        path: str | None = None,
    ) -> None:
        name = name or sid
        source = f"def {name}():\n{code}\n"
        row = edit_row(sid, name, path or f"src/{sid}.py", end_line=9 + source.count("\n"))
        self.rows.append(dict(row, indexed_commit=SHA))
        self.sources[sid] = source

    def link(
        self,
        a: str,
        b: str,
        line: int = 11,
        *,
        kind: str = "calls",
        tier: str = "treesitter",
        confidence: float = 1.0,
    ) -> None:
        self.edges.append(
            dict(
                from_symbol_id=a,
                to_symbol_id=b,
                from_qualified_name=a,
                to_qualified_name=b,
                indexed_commit=SHA,
                tier=tier,
                edge_kind=kind,
                line=line,
                path=f"src/{a}.py",
                confidence=confidence,
            )
        )

    async def state_generation(self, org, ns):
        assert (org, ns) == ("o", "n")
        self.generation += 1
        return self.generation if self.drift else 1

    async def get_states(self, org, ns, keys):
        assert (org, ns) == ("o", "n") and "git_head" in keys
        return {"git_head": SHA}

    async def symbols_by_name(self, org, ns, name, **kwargs):
        rows = await super().symbols_by_name(org, ns, name, **kwargs)
        return _prefer_scip([r.copy() for r in rows])

    async def functions_for_paths(self, org, ns, paths, **kwargs):
        rows = await super().functions_for_paths(org, ns, paths, **kwargs)
        rows = [dict(r, extent_commit=r["indexed_commit"]) for r in rows]
        return _prefer_scip(rows) if kwargs.get("collapse", True) else rows

    async def symbols_by_ids(self, org, ns, ids, *, collapse=True):
        assert (org, ns) == ("o", "n")
        assert len(ids) <= flow.EDGE_READ_IDS_MAX
        rows = [r.copy() for r in self.rows if r["symbol_id"] in ids]
        return _prefer_scip(rows) if collapse else rows

    async def file_rows_for_paths(self, org, ns, paths):
        return {
            p: dict(indexed_commit=SHA, blob_sha=OTHER, loc=2000, index_error="") for p in paths
        }

    async def scip_stale_paths(self, org, ns, paths):
        return self.stale.intersection(paths)

    async def edges_for_symbols(
        self, org, ns, ids, *, direction, edge_kinds, limit, with_revision, with_sites
    ):
        assert with_sites == (direction == "callees" and edge_kinds == ["calls"])
        assert with_revision and (org, ns) == ("o", "n")
        self.reads.append((direction, ids))
        key = "from_symbol_id" if direction == "callees" else "to_symbol_id"
        return [e for e in self.edges if e[key] in ids and e["edge_kind"] in edge_kinds][:limit]


@pytest.fixture
def graph(monkeypatch):
    code_plane_on(monkeypatch)
    graph = Graph()
    graph.node("sink")
    monkeypatch.setattr(flow, "CodeRepo", lambda: graph)
    monkeypatch.setattr(
        flow, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=("src/",))
    )
    monkeypatch.setattr(flow, "schedule_code_trace", lambda **kw: graph.traces.append(kw))
    monkeypatch.setattr(flow, "effective_budget_ms", lambda *_: 10000)

    async def read(repo, org, ns, row, *, expected_commit):
        assert (repo, org, ns, expected_commit) == (graph, "o", "n", SHA)
        graph.bodies.append(row["symbol_id"])
        return graph.sources[row["symbol_id"]]

    monkeypatch.setattr(flow, "symbol_body", read)
    return graph


async def run(name: str = "start", flow_to: str = "sink", **kwargs: Any) -> dict[str, Any]:
    query = CodeEditContextInput(name=name, flow_to=flow_to, **kwargs)
    answer = await handle_code_edit_context(query)
    assert answer.tokens_returned == estimate_json_tokens(answer.model_dump(mode="json"))
    return answer.flow


def test_ast_boundaries_keep_literals_and_ignore_comments_strings_and_nested_owners():
    source = """def run():
    # table["skip"]()
    example = 'getattr(obj, "skip")'
    def nested():
        excluded()
    getattr(target, "call")
    importlib.import_module("pkg")
    choose()()
    table["job"]()
    regular()
"""
    facts = inspect_body(edit_row("id", "run", "src/a.py", end_line=19), source)
    assert [(s["line"], s["form"], s["key"]) for s in facts.boundaries] == [
        (15, "reflection", "call"),
        (16, "dynamic_import", "pkg"),
        (17, "computed_call", ""),
        (18, "keyed_dispatch", "job"),
    ]
    assert facts.boundaries[-1]["snippet"] == '    table["job"]()'
    assert facts.calls == {(17, "choose"), (19, "regular")}


@pytest.mark.parametrize(
    ("path", "source", "form", "key"),
    [
        ("a.py", 'def run():\n    getattr(obj, # property\n        "send")', "reflection", "send"),
        ("a.py", 'def run():\n    getattr( # receiver\n        "obj", name)', "reflection", ""),
        ("a.py", 'def run():\n    __import__( # pkg\n        "jobs")', "dynamic_import", "jobs"),
        ("a.py", 'def run():\n    table[ # key\n        "send"]()', "keyed_dispatch", "send"),
        ("a.ts", 'function run() { Reflect.get(obj, /* name */ "send"); }', "reflection", "send"),
        ("a.js", 'function run() { Reflect.get(/* obj */ "obj", key); }', "reflection", ""),
        ("a.js", 'function run() { Reflect.get(...args, "fallback"); }', "reflection", ""),
        ("a.js", 'function run() { import(/* chunk */ "jobs"); }', "dynamic_import", "jobs"),
        ("A.java", 'void run() { Foo.class.getMethod(/* name */ "send"); }', "reflection", "send"),
        (
            "a.cpp",
            'template<typename... Args> auto run(Args... args) { return py::getattr(/* params */ args..., "fallback"); }',
            "reflection",
            "",
        ),
        (
            "a.cpp",
            'auto run() { return py::getattr(obj, /* property */ "send"); }',
            "reflection",
            "send",
        ),
    ],
)
def test_boundary_keys_require_the_right_argument_or_subscript(
    path: str, source: str, form: str, key: str
) -> None:
    lines = source.splitlines()
    facts = inspect_body(edit_row("id", "run", path, end_line=9 + len(lines)), source)
    (site,) = facts.boundaries
    assert (site["form"], site["key"]) == (form, key)
    offset = 1 if path.endswith(".py") else 0
    assert (site["line"], site["snippet"]) == (10 + offset, lines[offset])


@pytest.mark.parametrize(
    "call",
    [
        'table["send",]()',
        'table["send", name]()',
        'table["send", # extra\n        name]()',
        'table["""send"""]()',
        r'table["s\x65nd"]()',
        r'getattr(obj, "s\x65nd")',
        r'__import__("j\x6fbs")',
        'getattr(*args, "fallback")',
    ],
)
def test_unsupported_literal_keeps_the_boundary_without_a_key(call: str) -> None:
    source = f"def run():\n    {call}"
    facts = inspect_body(
        edit_row("id", "run", "a.py", end_line=9 + len(source.splitlines())), source
    )
    (site,) = facts.boundaries
    assert site["line"] == 11 and site["snippet"] == "    " + call.splitlines()[0]
    assert site["key"] == "" and "selection" not in site


async def test_path_keeps_direction_and_prefers_compiler_at_the_call(graph):
    graph.node("start", "    log()\n    return middle()")
    graph.node("middle", "    return sink()")
    graph.node("log")
    graph.link("start", "log")
    graph.link("start", "middle", 12)
    graph.link("middle", "sink")
    graph.link("middle", "sink", tier="scip")
    graph.link("sink", "log")
    result = await run()
    assert result["status"] == "found" and result["shortest"]
    assert ("callers", ["sink"]) in graph.reads
    assert [(h["caller"], h["callee"], h["tier"]) for h in result["hops"]] == [
        ("start", "middle", "treesitter"),
        ("middle", "sink", "scip"),
    ]
    assert (
        result["symbols"][0]["source"]
        == "10\tdef start():\n11\t    log()\n12\t    return middle()\n"
    )
    assert graph.bodies.count("middle") == 1
    assert graph.traces[0]["route"] == "edit_context_flow"
    assert (await run("sink", "start"))["status"] == "no_path"


async def test_miss_scans_reachable_leaves_after_reverse_frontier_empties(graph):
    graph.node("start", "    left()\n    right()")
    graph.node("left", '    handlers["save"]()')
    graph.node("right", "    start()")
    graph.link("start", "left")
    graph.link("start", "right", 12)
    graph.link("right", "start")
    result = await run()
    assert result["status"] == "no_path" and result["hops"] == []
    assert result["frontier"][0]["id"] == "left"
    assert result["boundaries"][0]["key"] == "save"


async def test_a_back_edge_keeps_the_dispatch_owner_on_the_miss_frontier(graph: Graph) -> None:
    graph.node("start", "    relay()")
    graph.node("relay", '    start()\n    return handlers["paid"]()')
    graph.link("start", "relay")
    graph.link("relay", "start")
    result = await run()
    assert result["status"] == "no_path" and not result["hops"]
    (site,) = result["boundaries"]
    assert (site["owner"], site["key"], site["line"]) == ("relay", "paid", 12)
    assert [row["id"] for row in result["frontier"]] == ["relay"]
    assert graph.bodies.count("relay") == 1


async def test_a_shared_new_callee_advances_both_callers_on_a_miss(graph: Graph) -> None:
    graph.node("start", "    left()\n    right()")
    graph.node("join")
    for line, caller in enumerate(("left", "right"), 11):
        graph.node(caller, "    join()")
        graph.link("start", caller, line)
        graph.link(caller, "join")
    result = await run()
    assert result["status"] == "no_path" and not result["hops"]
    assert [row["id"] for row in result["frontier"]] == ["join"]


@pytest.mark.parametrize(
    "code", ["    return sink", "    return sink, sink()", '    return "sink()"']
)
async def test_a_compiler_reference_is_not_a_call(graph, code):
    graph.node("start", code)
    graph.link("start", "sink", tier="scip")
    result = await run()
    assert result["status"] == "no_path"
    assert result["boundaries"][0]["form"] == "invocation_unverified"


@pytest.mark.parametrize(
    "change",
    [
        dict(line=1),
        dict(tier="scip", indexed_commit=OTHER),
        dict(path="src/other.py"),
        dict(confidence=0.6),
        dict(to_qualified_name="other::sink"),
        dict(from_qualified_name="other::start"),
    ],
)
async def test_mismatched_sites_and_weak_bindings_are_not_paths(graph, change):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    graph.edges[0].update(change)
    assert (await run())["status"] == "no_path"


async def test_older_live_parser_binding_still_requires_a_current_invocation(graph):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    graph.edges[0]["indexed_commit"] = OTHER
    assert (await run())["status"] == "found"
    graph.sources["start"] = "def start():\n    return sink\n"
    result = await run()
    assert result["status"] == "no_path"
    assert result["boundaries"][0]["form"] == "invocation_unverified"


async def test_hidden_and_overloaded_endpoints_do_not_start_a_walk(graph):
    graph.node("start", path="outside/private.py")
    hidden = await run()
    assert hidden["status"] == "missing_endpoint" and not hidden["candidates"]
    graph.node("one", name="start")
    graph.node("two", name="start")
    ambiguous = await run()
    assert ambiguous["status"] == "ambiguous" and len(ambiguous["candidates"]) == 2
    assert graph.reads == graph.bodies == []


async def test_drift_and_deadline_withhold_paths(graph, monkeypatch):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    graph.drift = True
    assert await run() == {"status": "drift", "stop": "index_changed"}
    monkeypatch.setattr(flow, "effective_budget_ms", lambda *_: 0)
    assert await run() == {"status": "deadline", "stop": "deadline"}


@pytest.mark.parametrize("members", [2, 3])
async def test_only_large_compiler_override_families_become_outlines(graph, members):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    for i in range(members):
        graph.node(f"variant{i}")
        graph.link(f"variant{i}", "sink", 10, kind="overrides", tier="scip")
    # The compiler records both virtual methods and their overrides as functions.
    for row in graph.rows:
        if row["symbol_id"] != "start":
            row.update(kind="function", tier="scip")
    result = await run()
    assert len(result["siblings"]) == members and result["symbols"][-1]["source"]
    assert all(s["signature"] and ("source" in s) == (members < 3) for s in result["siblings"])
    assert len(graph.bodies) == (2 if members >= 3 else 2 + members)


@pytest.mark.parametrize("extra", ["edge_limit", "weak", "self", "stale", "duplicate", "alias"])
async def test_only_distinct_current_overrides_of_the_same_base_count(
    graph: Graph, extra: str
) -> None:
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    for sid in ("first", "second"):
        graph.node(sid)
        graph.link(sid, "sink", 10, kind="overrides", tier="scip")
    if extra == "edge_limit":
        for i in range(62):
            graph.node(f"other{i}")
            graph.link(f"other{i}", "start", 10, kind="overrides", tier="scip")
    elif extra == "self":
        graph.link("sink", "sink", 10, kind="overrides", tier="scip")
    elif extra in {"duplicate", "alias"}:
        graph.link("first", "sink", 10, kind="overrides", tier="scip")
        if extra == "alias":
            graph.node("other", name="first", path="src/first.py")
            graph.edges[-1]["from_symbol_id"] = "other"
    else:
        graph.node("third")
        graph.link("third", "sink", 10, kind="overrides", tier="scip")
        if extra == "weak":
            graph.edges[-1]["confidence"] = 0.5
        else:
            graph.stale.add("src/third.py")
    result = await run(token_budget=10000)
    assert result["status"] == "found" and result["shortest"]
    previews = [s["id"] for s in result["siblings"] if s.get("source")]
    assert previews == ["first", "second"]
    assert sorted(graph.bodies) == ["first", "second", "sink", "start"]
    if extra == "edge_limit":
        assert len(result["siblings"]) == MAX_SITES
        assert all(s["outline_only"] for s in result["siblings"][2:])
    else:
        assert len(result["siblings"]) == 2


async def test_an_override_of_a_stale_parser_backed_base_cannot_add_source(graph: Graph) -> None:
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    graph.node("variant")
    graph.link("variant", "sink", 10, kind="overrides", tier="scip")
    graph.stale.add("src/sink.py")
    result = await run()
    assert result["status"] == "found" and not result["siblings"]
    assert sorted(graph.bodies) == ["sink", "start"]


async def test_an_implementation_on_the_path_counts_but_keeps_its_body(graph: Graph) -> None:
    graph.node("start", "    first()")
    graph.node("first", "    sink()")
    graph.node("second")
    graph.node("third")
    graph.link("start", "first")
    graph.link("first", "sink")
    for sid in ("first", "second", "third"):
        graph.link(sid, "sink", 10, kind="overrides", tier="scip")
    result = await run()
    assert [s["id"] for s in result["symbols"] if s.get("source")] == ["start", "first", "sink"]
    assert [s["id"] for s in result["siblings"] if s["outline_only"]] == ["second", "third"]
    assert sorted(graph.bodies) == ["first", "sink", "start"]


async def test_override_previews_share_the_source_limit_with_the_path(
    graph: Graph, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(flow, "_MAX_BODIES", 3)
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    for sid in ("first", "second"):
        graph.node(sid)
        graph.link(sid, "sink", 10, kind="overrides", tier="scip")
    result = await run()
    assert result["status"] == "found" and result["stop"] == "source_limit"
    first, second = result["siblings"]
    assert first["source"] and second["source_unavailable"]
    assert sorted(graph.bodies) == ["first", "sink", "start"]


@pytest.mark.parametrize(
    "options", [dict(source_mode="local_read"), dict(include_related_source=False)]
)
async def test_an_unrequested_sibling_preview_does_not_read_its_body(
    graph: Graph, options: dict[str, Any]
) -> None:
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    graph.node("variant")
    graph.link("variant", "sink", 10, kind="overrides", tier="scip")
    result = await run(**options)
    (sibling,) = result["siblings"]
    assert sibling["signature"] and sibling["omitted_lines"] == [[10, 11]]
    assert "source" not in sibling and "source_unavailable" not in sibling
    assert "variant" not in graph.bodies


async def test_edge_cap_can_hide_a_competing_binding_at_the_same_site(graph, monkeypatch):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    graph.link("start", "another")
    graph.edges[-1]["to_qualified_name"] = "another::sink"
    monkeypatch.setattr(flow, "MAX_EDGES", 1)
    result = await run()
    assert result["status"] == "limit" and not result["hops"]
    assert result["stop"] == "edge_limit"


async def test_budget_uses_complete_numbered_lines_and_charges_for_the_envelope(graph):
    graph.node("start", "    sink()\n" + "    # café\n" * 200)
    graph.link("start", "sink")
    result = await run(token_budget=420)
    first = result["symbols"][0]
    assert first["source"].startswith("10\tdef start():\n11\t    sink()\n")
    assert first["omitted_lines"] == [[15, first["end_line"]]]
    assert "source" not in (await run(include_related_source=False))["symbols"][-1]
    with pytest.raises(ValidationError, match="token_budget="):
        await run(token_budget=5)


@pytest.mark.parametrize(
    "fields",
    [
        dict(names=["x"]),
        dict(diff="patch"),
        dict(clues=["read"]),
        dict(at_commit="abcd"),
        dict(name=""),
    ],
)
async def test_explicit_flow_is_distinct_from_existing_edit_inputs(graph, fields):
    with pytest.raises(ValidationError, match="flow_to"):
        await run(**fields)
    assert graph.lookups == []
    assert "flow" not in CodeSymbolOutput(definitions=[]).model_dump()


async def test_reverse_walk_cannot_hide_conflicting_bindings(graph):
    graph.node("start", "    one()\n    two()")
    graph.node("one", "    sink()")
    graph.node("two")
    graph.node("other")
    graph.link("start", "one")
    graph.link("start", "two", 12)
    graph.link("one", "sink")
    graph.link("one", "other")
    graph.edges[-1]["to_qualified_name"] = "another::sink"
    result = await run()
    assert result["status"] == "no_path"
    assert any(b["form"] == "conflicting_targets" for b in result["boundaries"])


@pytest.mark.parametrize("compiler_id", ["start", "compiled_start"])
async def test_stale_compiler_definition_keeps_the_live_parser_symbol(graph, compiler_id):
    graph.node("start", "    middle()")
    graph.node("middle", "    sink()")
    graph.link("start", "middle")
    graph.link("middle", "sink")
    start, middle = graph.rows[1:]
    graph.rows.extend(
        [
            dict(start, tier="scip", symbol_id=compiler_id, signature="stale"),
            dict(middle, tier="scip", indexed_commit=OTHER, signature="stale"),
        ]
    )
    graph.stale.add("src/start.py")
    # Normal ranked lookups fold the parser rows into these compiler rows.
    assert (await graph.symbols_by_name("o", "n", "start"))[0]["tier"] == "scip"
    assert (await graph.symbols_by_ids("o", "n", ["middle"]))[0]["tier"] == "scip"
    result = await run()
    assert result["status"] == "found", result
    assert [sym["id"] for sym in result["symbols"]] == ["start", "middle", "sink"]
    assert all("stale" not in sym["signature"] for sym in result["symbols"])
    assert graph.file_reads == ["src/middle.py", "src/sink.py", "src/start.py"]


async def test_stale_compiler_rows_do_not_suppress_current_parser_evidence(graph):
    graph.node("start", "    sink()")
    graph.link("start", "sink", tier="scip")
    graph.stale.add("src/start.py")
    assert (await run())["status"] == "no_path"
    graph.link("start", "sink")
    assert (await run())["hops"][0]["tier"] == "treesitter"


async def test_depth_and_source_limits_surface_instead_of_an_absence_claim(graph, monkeypatch):
    for i in range(7):
        name = f"step{i}"
        target = f"step{i + 1}" if i < 6 else "sink"
        graph.node(name, f"    {target}()")
        graph.link(name, target)
    result = await run("step0")
    assert result["status"] == "limit" and result["stop"] == "depth_limit"
    monkeypatch.setattr(flow, "_MAX_BODIES", 1)
    result = await run("step0")
    assert result["status"] == "limit" and result["stop"] == "source_limit"


@pytest.mark.parametrize("pending", [True, False])
async def test_unsettled_shipment_withholds_even_a_witnessed_path(graph, monkeypatch, pending):
    from server.code.domain.index.state import SHIPMENT_KEY, SHIPMENT_UNFINISHED_KEY

    graph.node("start", "    sink()")
    graph.link("start", "sink")
    monkeypatch.setattr(flow.shipments, "external", lambda *_: True)
    receipts = iter(("one", "two"))

    async def states(org, namespaces):
        return {
            "n": {
                "git_head": {"value": SHA},
                SHIPMENT_KEY: {"value": next(receipts)},
                SHIPMENT_UNFINISHED_KEY: {"value": "active" if pending else ""},
            }
        }, 1

    monkeypatch.setattr(graph, "state_with_clock", states, raising=False)
    result = await run()
    assert result["status"] == "drift" and "symbols" not in result
    assert bool(graph.reads) is not pending


async def test_receipts_include_each_served_flow_symbol_once(graph):
    from server.code.app.read_receipts import unit_items
    from server.memory.domain.read_receipts import CODE_UNIT, Item

    graph.node("start", '    handlers["order"]()')
    query = CodeEditContextInput(org="o", namespace="n", name="start", flow_to="sink")
    result = await handle_code_edit_context(query)
    assert result.flow["boundaries"][0]["owner"] == "start"
    assert unit_items(query, result) == [
        Item(CODE_UNIT, "n", "start", 0),
        Item(CODE_UNIT, "n", "sink", 0),
    ]


def test_call_forms_match_indexed_constructors_and_generic_calls():
    script = "function run() { new Widget(); new pkg.Client(); }\n"
    row = edit_row("id", "run", "src/app.ts", end_line=10)
    assert inspect_body(row, script).calls == {(10, "Widget"), (10, "Client")}
    source = """func run() {
    NewArray[ColStr](first, second)
    proto.Null[int32](nil)
    handlers["orders"]()
}
"""
    facts = inspect_body(edit_row("id", "run", "src/app.go", end_line=14), source)
    assert facts.calls == {(11, "NewArray"), (12, "Null")}
    assert [(s["line"], s["form"], s["key"]) for s in facts.boundaries] == [
        (13, "keyed_dispatch", "orders")
    ]


async def test_frontier_reads_every_batch_inside_the_node_limit(graph, monkeypatch):
    graph.node("start", "    left()\n    right()")
    graph.node("left")
    graph.node("right", "    sink()")
    graph.link("start", "left")
    graph.link("start", "right", 12)
    graph.link("right", "sink")
    monkeypatch.setattr(flow, "EDGE_READ_IDS_MAX", 1)
    read = flow._Read(graph, "o", "n")
    frontier = {"left", "right"}
    assert await read.edges(frontier, 0, "calls") == [graph.edges[-1]]
    assert graph.reads == [("callees", ["left"]), ("callees", ["right"])]
    assert not read.stop and read.remaining_edges == flow.MAX_EDGES - 1
    assert await read.edges(frontier, 1, "calls") == graph.edges[:2]
    assert read.remaining_edges == flow.MAX_EDGES - 3


@pytest.mark.parametrize("tier", ["treesitter", "scip"])
@pytest.mark.parametrize("name", ["start", "src/start.py:11"])
async def test_current_compiler_locations_and_parser_spans_share_the_walk(graph, name, tier):
    graph.node("start", "    sink()")
    for row in graph.rows.copy():
        graph.rows.append(dict(row, tier="scip", symbol_id="c_" + row["symbol_id"], end_line=10))
    graph.link("start", "sink", tier=tier)
    if tier == "scip":
        graph.edges[-1].update(from_symbol_id="c_start", to_symbol_id="c_sink")
    result = await run(name)
    assert result["status"] == "found", result
    assert [s["id"] for s in result["symbols"]] == ["start", "sink"]
    assert result["hops"][0]["tier"] == tier
    assert result["hops"][0]["line"] == result["symbols"][0]["end_line"] == 11


async def test_blob_limit_charges_files_across_layers_instead_of_dividing_by_span(
    graph, monkeypatch
):
    from server.code.app import read
    from server.code.domain.git_blob import blob_sha

    graph.node("start", "    sink()")
    graph.link("start", "sink")
    files = {
        f"src/{sid}.py": b"\n" * 9 + source.encode() + b"#" * 400_000
        for sid, source in graph.sources.items()
    }
    limits = []

    async def metadata(org, ns, paths):
        return {
            path: dict(
                indexed_commit=SHA,
                blob_sha=blob_sha(files[path]),
                loc=12,
                index_error="",
                chunk_count=1,
                lang="python",
            )
            for path in paths
        }

    async def missing(*args, **kwargs):
        return ""

    async def mirror(_cfg):
        return "local"

    async def show_file(_mirror, commit, path, *, max_bytes):
        limits.append(max_bytes)
        assert commit == SHA and max_bytes >= len(files[path])
        return files[path]

    monkeypatch.setattr(graph, "file_rows_for_paths", metadata)
    monkeypatch.setattr(flow, "symbol_body", missing)
    monkeypatch.setattr(flow, "SOURCE_BYTES_PER_REQUEST", 1_000_000)
    monkeypatch.setattr(read.settings, "code_ingest_max_file_bytes", 1_000_000)
    monkeypatch.setattr(read, "present_dir", mirror)
    monkeypatch.setattr(read.gitrepo, "show_file", show_file)
    result = await run()
    assert result["status"] == "found"
    assert limits == [1_000_000, 1_000_000 - len(files["src/start.py"])]


@pytest.mark.parametrize(
    ("name", "path", "body"),
    [
        ("run", "Run.java", "void run() { class Nested { Nested() { wrong(); } } right(); }"),
        ("Run", "Run.java", "public Run() { right(); }"),
        ("run", "run.js", "function* run() { yield right(); }"),
        ("run", "run.js", "function run() { function* nested() { yield wrong(); } right(); }"),
    ],
)
def test_call_ownership_for_constructors_and_generators(name, path, body):
    row = edit_row("id", name, path, end_line=10)
    assert inspect_body(row, body).calls == {(10, "right")}


@pytest.mark.parametrize("stale", [True, False])
async def test_file_local_compiler_name_keeps_the_joined_parser_endpoint(graph, stale):
    graph.node("start", "    sink()")
    compiler = dict(
        graph.rows[-1],
        tier="scip",
        symbol_id="c_start",
        qualified_name="src/start.py::start",
        end_line=10,
    )
    graph.rows.append(compiler)
    (joined,) = await graph.symbols_by_name("o", "n", "start")
    assert joined["parser_name"] == "start" and joined["tier_ids"] == ["c_start", "start"]
    if stale:
        graph.stale.add(compiler["path"])
        graph.link("start", "sink")
    else:
        graph.link("start", "sink", tier="scip")
        graph.edges[-1].update(
            from_symbol_id="c_start", from_qualified_name=compiler["qualified_name"]
        )
    result = await run()
    assert result["status"] == "found", result
    assert result["symbols"][0]["id"] == "start"
    assert result["hops"][0]["tier"] == ("treesitter" if stale else "scip")


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_middle_symbol_pairs_the_compiler_point_with_its_parser_span(graph, local, reverse):
    entry = "start"
    if reverse:
        graph.node("start", "    entry()\n    other()")
        graph.node("other")
        graph.link("start", "entry")
        graph.link("start", "other", 12)
        entry = "entry"
    graph.node(entry, "    middle()")
    graph.node("middle", "    sink()")
    name = "src/middle.py::middle" if local else "middle"
    graph.rows.append(
        dict(graph.rows[-1], tier="scip", symbol_id="c_middle", qualified_name=name, end_line=10)
    )
    graph.sources["c_middle"] = "def middle():\n"
    graph.link(entry, "middle")
    graph.link("middle", "sink")
    graph.link(entry, "middle", tier="scip")
    graph.edges[-1].update(to_symbol_id="c_middle", to_qualified_name=name)
    graph.link("middle", "sink", tier="scip")
    graph.edges[-1].update(from_symbol_id="c_middle", from_qualified_name=name)
    result = await run()
    assert result["status"] == "found", result
    middle = result["symbols"][-2]
    assert middle["id"] == "middle" and "11\t    sink()" in middle["source"]
    assert [(h["tier"], h["caller"], h["callee"]) for h in result["hops"][-2:]] == [
        ("scip", entry, "middle"),
        ("scip", "middle", "sink"),
    ]
    assert (
        ("callers", ["sink"]) in graph.reads
        if reverse
        else ("callees", ["c_middle", "middle"]) in graph.reads
    )


@pytest.mark.parametrize("enter_compiler", [True, False])
async def test_single_tier_incoming_call_can_continue_on_the_other_tier(graph, enter_compiler):
    graph.node("start", "    middle()")
    graph.node("middle", "    sink()")
    name = "src/middle.py::middle"
    graph.rows.append(
        dict(graph.rows[-1], tier="scip", symbol_id="c_middle", qualified_name=name, end_line=10)
    )
    graph.sources["c_middle"] = "def middle():\n"
    graph.link("start", "middle")
    graph.link("middle", "sink")
    if enter_compiler:
        graph.edges[0].update(tier="scip", to_symbol_id="c_middle", to_qualified_name=name)
    else:
        graph.edges[1].update(tier="scip", from_symbol_id="c_middle", from_qualified_name=name)
    result = await run()
    assert result["status"] == "found", result
    assert [h["tier"] for h in result["hops"]] == [e["tier"] for e in graph.edges]
    assert graph.file_reads == ["src/middle.py", "src/middle.py", "src/sink.py", "src/start.py"]


async def test_compiler_overloads_cannot_borrow_the_same_parser_span(graph):
    graph.node("start", "    middle()")
    graph.node("middle", "    sink()")
    graph.link("start", "middle")
    graph.link("middle", "sink")
    for sid in ("first", "second"):
        graph.rows.append(dict(graph.rows[-1], tier="scip", symbol_id=sid, end_line=10))
        graph.link("start", "middle", tier="scip")
        graph.edges[-1]["to_symbol_id"] = sid
    result = await run()
    assert result["status"] == "no_path"
    assert result["boundaries"][0]["form"] == "conflicting_targets"


async def test_external_read_keeps_index_drift_when_shipment_stays_put(graph, monkeypatch):
    from server.code.domain.index.state import SHIPMENT_KEY

    graph.node("start", "    sink()")
    graph.link("start", "sink")
    graph.drift = True
    monkeypatch.setattr(flow.shipments, "external", lambda *_: True)

    async def states(org, namespaces):
        return {"n": {"git_head": {"value": SHA}, SHIPMENT_KEY: {"value": "one"}}}, 1

    monkeypatch.setattr(graph, "state_with_clock", states, raising=False)
    assert await run() == {"status": "drift", "stop": "index_changed"}


@pytest.mark.parametrize("method", ["getMethod", "getDeclaredMethod"])
def test_java_reflection_uses_the_method_name_as_a_boundary(method):
    row = edit_row("id", "run", "A.java", end_line=10)
    source = f'void run() {{ Foo.class.{method}("send", int.class).invoke(o, 1); }}'
    facts = inspect_body(row, source)
    assert [(s["line"], s["form"], s["key"]) for s in facts.boundaries] == [
        (10, "reflection", "send")
    ]
    assert (10, method) not in facts.calls


@pytest.mark.parametrize(
    ("path", "declaration"),
    [("A.js", "run"), ("A.ts", "public run"), ("A.tsx", "run"), ("A.ts", "run")],
)
def test_method_slices_keep_original_line_numbers(path, declaration):
    row = edit_row("id", "run", path, end_line=12)
    source = f"{declaration}() {{ this.first();\n this.sink();\n}}"
    facts = inspect_body(row, source)
    assert facts.parsed
    assert facts.calls == {(10, "first"), (11, "sink")}


def test_java_ordinary_method_is_not_a_python_lookup():
    row = edit_row("id", "run", "A.java", end_line=10)
    facts = inspect_body(row, 'void run() { client.getattr("name"); }')
    assert facts.calls == {(10, "getattr")}
    assert not facts.boundaries


async def test_destination_preview_does_not_turn_an_exhausted_search_into_a_limit(
    graph, monkeypatch
):
    graph.node("start")
    monkeypatch.setattr(flow, "_MAX_BODIES", 1)
    result = await run()
    assert result["status"] == "no_path"
    assert result["symbols"][-1]["source_unavailable"]


async def test_local_read_flow_preserves_all_hop_witnesses_without_the_previews(graph):
    graph.node("start", "    middle()")
    graph.node("middle", "    sink()")
    graph.link("start", "middle")
    graph.link("middle", "sink")
    inline = await run()
    assert all("source" in entry for entry in inline["symbols"])
    plan = await run(source_mode="local_read")
    assert plan["status"] == "found" and plan["hops"] == inline["hops"]
    assert plan["source_mode"] == "local_read"
    assert [s["indexed_commit"] for s in plan["symbols"]] == [SHA] * 3
    for entry in plan["symbols"]:
        assert "source" not in entry
        assert entry["omitted_lines"] == [[entry["start_line"], entry["end_line"]]]


@pytest.mark.parametrize("tier", ["scip", "treesitter"])
@pytest.mark.parametrize("code", ["    return sink(), sink()", "    return sink(sink())"])
async def test_repeated_direct_calls_need_complete_matching_sites(graph, tier, code):
    graph.node("start", code)
    graph.link("start", "sink", tier=tier)
    src = code.encode()
    first, second = src.index(b"sink"), src.rindex(b"sink")
    end = len(src) if src.endswith(b"))") else first + 6
    spans = [(500 + first, 500 + end), (500 + second, 500 + second + 6)]
    for incomplete in ([], spans[:1], [spans[0], (spans[1][0], spans[1][1] + 1)]):
        graph.edges[0]["site_ranges"] = incomplete
        assert (await run())["status"] == "no_path"
    graph.edges[0]["site_ranges"] = spans
    result = await run()
    assert result["status"] == "found"
    assert len(result["hops"]) == 1


async def test_same_line_binding_prefers_the_compiler_only_for_the_covered_call(graph):
    graph.node("start", "    return a.sink(), b.sink()")
    graph.node("other", name="B.sink")
    graph.node("wrong", name="C.sink")
    graph.link("start", "other", tier="scip")
    graph.edges[-1].update(to_qualified_name="B.sink", site_ranges=[(211, 219)])
    graph.link("start", "wrong")
    graph.edges[-1].update(to_qualified_name="C.sink", site_ranges=[(211, 219)])
    graph.link("start", "sink")
    graph.edges[-1]["site_ranges"] = [(221, 229)]
    result = await run()
    assert result["status"] == "found"
    assert result["hops"][0]["tier"] == "treesitter"
    graph.edges[1]["site_ranges"] = [(221, 229)]
    assert (await run())["status"] == "no_path"


async def test_approximate_compiler_overload_never_proves_a_path(graph):
    graph.node("start", "    sink()")
    graph.link("start", "sink", tier="scip", confidence=0.8)
    assert (await run())["status"] == "no_path"


async def test_unrelated_references_still_block_repeated_calls(graph):
    graph.node("start", "    return sink, sink(), sink()")
    graph.link("start", "sink", tier="scip")
    graph.edges[-1]["site_ranges"] = [(305, 311), (313, 319)]
    assert (await run())["status"] == "no_path"


@pytest.mark.parametrize(
    ("code", "ranges"),
    [
        ("    return sink()", [(500, 506), (516, 522)]),
        ("    return sink(), (lambda: sink())", [(500, 506)]),
        ("    return sink()", [(500, 505)]),
        ("    return sink()", [(500 + 8 * i, 506 + 8 * i) for i in range(33)]),
        ("    return sink(), sink()", [(0, 6), (8, 14)]),
    ],
)
async def test_inconsistent_source_and_indexed_locations_do_not_prove_a_path(graph, code, ranges):
    graph.node("start", code)
    graph.link("start", "sink", tier="scip")
    graph.edges[0]["site_ranges"] = ranges
    result = await run()
    assert result["status"] == "no_path"
    assert result["boundaries"][0]["form"] == "invocation_unverified"


@pytest.mark.parametrize(
    "queue", ["dependents_owed", "dependents_pending", "dependents_scans", "dependents_rederive"]
)
async def test_pending_repair_at_a_stable_head_withholds_even_a_direct_hop(graph, queue):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    states = {"git_head": SHA, queue: "1"}

    async def read_states(org, ns, keys):
        assert (org, ns) == ("o", "n")
        assert set(keys) == {
            "git_head",
            "dependents_pending",
            "dependents_scans",
            "dependents_rederive",
            "dependents_owed",
        }
        return states

    graph.get_states = read_states
    assert await run() == {"status": "drift", "stop": "repair_pending"}
    assert not graph.reads
    states[queue] = "0"
    assert (await run())["status"] == "found"


async def test_unread_repair_state_cannot_prove_a_flow(graph):
    graph.node("start", "    sink()")
    graph.link("start", "sink")

    async def fail(org, ns, keys):
        raise OSError("no state")

    graph.get_states = fail
    assert await run() == {"status": "drift", "stop": "repair_state_unread"}
    assert not graph.reads


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("head", "index_changed"),
        ("queue", "repair_pending"),
        ("unread", "repair_state_unread"),
    ],
)
async def test_flow_rechecks_publication_after_reading_files(graph, change, reason):
    """A lagging replica may report a different state even at the same version sum."""
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    initial = graph.get_states

    async def states(org, ns, keys):
        state = await initial(org, ns, keys)
        if graph.reads:
            if change == "head":
                state["git_head"] = OTHER
            elif change == "queue":
                state["dependents_scans"] = "1"
            else:
                raise OSError("state unavailable after traversal")
        return state

    graph.get_states = states
    assert await run() == {"status": "drift", "stop": reason}


async def test_local_flow_read_keeps_sequential_consistency_scoped_to_walk(graph):
    from server.core.ch import sequential_reads_active

    graph.node("start", "    sink()")
    graph.link("start", "sink")
    observed = []
    original = graph.edges_for_symbols

    async def edges(*args, **kwargs):
        observed.append(sequential_reads_active())
        return await original(*args, **kwargs)

    graph.edges_for_symbols = edges
    before = sequential_reads_active()
    assert (await run())["status"] == "found"
    assert observed and all(observed)
    assert sequential_reads_active() == before


@pytest.mark.parametrize(
    "change", ["tombstone", "competitor", "definition", "site", "stale", "other"]
)
async def test_same_head_update_after_walk_rechecks_selected_path(graph, monkeypatch, change):
    graph.node("start", "    middle()")
    graph.node("middle", "    sink()")
    graph.link("start", "middle")
    graph.link("middle", "sink", tier="scip")
    find = flow._Read.find

    async def interleave(self, query):
        candidate = await find(self, query)
        assert candidate["status"] == "found"
        if change == "tombstone":
            graph.edges.pop()
        elif change == "competitor":
            graph.link("middle", "other", tier="scip")
            graph.edges[-1]["to_qualified_name"] = "other::sink"
        elif change == "definition":
            graph.rows[0]["end_line"] += 1
        elif change == "site":
            graph.edges[-1]["site_ranges"] = [(60, 68)]
        elif change == "stale":
            graph.stale.add("src/middle.py")
        else:
            graph.link("unrelated", "sink")
        return candidate

    monkeypatch.setattr(flow._Read, "find", interleave)
    result = await run(source_mode="local_read")
    if change == "other":
        assert result["status"] == "found"
    else:
        assert result == {"status": "drift", "stop": "index_changed"}


async def test_path_check_shares_walk_budget(graph, monkeypatch):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    monkeypatch.setattr(flow, "MAX_EDGES", 2)
    assert await run() == {"status": "limit", "stop": "edge_limit"}
    monkeypatch.setattr(flow, "MAX_EDGES", 3)
    assert (await run())["status"] == "found"


async def test_flow_batches_endpoint_metadata_and_rechecks_both_ends(graph, monkeypatch):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    load = graph.symbols_by_ids
    batches = []

    async def load_batch(org, ns, ids, **kwargs):
        batches.append(sorted(ids))
        return await load(org, ns, ids, **kwargs)

    monkeypatch.setattr(graph, "symbols_by_ids", load_batch)
    assert (await run())["status"] == "found"
    assert batches == [["sink", "start"]]
    assert graph.file_reads == ["src/sink.py", "src/start.py"]


@pytest.mark.parametrize("failure", ["", "caller", "target"])
async def test_flow_reads_a_parser_caller_beside_its_new_target(
    graph: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    graph.node("start", "    middle()")
    graph.node("middle", "    sink()")
    graph.link("start", "middle")
    graph.link("middle", "sink")
    monkeypatch.setattr(ch, "pool_has_room", lambda slots: slots == 2)
    together = asyncio.Barrier(2)
    cancelled = asyncio.Event()
    load = graph.symbols_by_ids
    retained = flow._Read.retained

    async def meet(role: str) -> None:
        assert ch.statement_settings("SELECT 1").get("readonly") == 2
        try:
            await together.wait()
            if role == failure:
                raise OSError(role)
            if failure:
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def target(org: str, ns: str, ids: list[str], **kwargs: Any) -> Any:
        if ids == ["middle"]:
            await meet("target")
        return await load(org, ns, ids, **kwargs)

    async def caller(read: flow._Read, sid: str) -> str:
        if sid == "start":
            await meet("caller")
        return await retained(read, sid)

    monkeypatch.setattr(graph, "symbols_by_ids", target)
    monkeypatch.setattr(flow._Read, "retained", caller)
    async with asyncio.timeout(2):
        if failure:
            with pytest.raises(OSError, match=failure):
                await run()
            assert cancelled.is_set()
        else:
            assert (await run())["status"] == "found"
            assert graph.bodies == ["start", "middle", "sink"]


async def test_flow_loads_target_first_when_one_pool_slot_is_free(
    graph: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph.node("start", "    middle()")
    graph.node("middle")
    graph.link("start", "middle")
    read = flow._Read(graph, "o", "n")
    await read.load(["start"])
    original = read.retained
    slots: list[int] = []

    def room(count: int) -> bool:
        slots.append(count)
        return count <= 1

    async def retained(sid: str) -> str:
        assert "middle" in read.nodes
        return await original(sid)

    monkeypatch.setattr(ch, "pool_has_room", room)
    monkeypatch.setattr(read, "retained", retained)
    (hop,) = await read.layer(Walk("start", "sink"), 0)
    assert hop["callee"] == "middle" and graph.bodies == ["start"]
    assert slots == [2]


@pytest.mark.parametrize("case", ["hidden", "unowned", "edge_limit", "source_limit", "missing"])
async def test_forward_layer_does_not_speculate_on_source(
    graph: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    graph.node("start", "    middle()")
    read = flow._Read(graph, "o", "n")
    await read.load(["start"])
    if case != "missing":
        graph.link("start", "middle")
    if case == "hidden":
        graph.edges[0]["path"] = "private/start.py"
    elif case == "unowned":
        graph.edges[0]["from_qualified_name"] = "other"
    elif case == "edge_limit":
        read.remaining_edges = 1
    elif case == "source_limit":
        monkeypatch.setattr(flow, "_MAX_BODIES", 0)
    assert await read.layer(Walk("start", "sink"), 0) == []
    assert graph.bodies == []


@pytest.mark.parametrize("joined", [False, True])
async def test_missing_caller_text_is_verified_once_after_loading_the_target(
    graph: Any, monkeypatch: pytest.MonkeyPatch, joined: bool
) -> None:
    graph.node("start", "    middle()")
    graph.link("start", "middle")
    if joined:
        graph.rows.append(dict(graph.rows[-1], tier="scip", symbol_id="c_start", end_line=10))
        graph.edges[0].update(tier="scip", from_symbol_id="c_start")
    graph.node("middle")
    body = graph.sources["start"]
    graph.sources["start"] = ""
    read = flow._Read(graph, "o", "n")
    assert await read.endpoints(["start", "sink"]) == [["start"], ["sink"]]

    async def verify(bodies: dict[str, str]) -> None:
        assert "middle" in read.nodes and bodies == {"start": ""}
        bodies["start"] = body

    monkeypatch.setattr(read, "verify_missing", verify)
    (hop,) = await read.layer(Walk("start", "sink"), 0)
    assert hop["caller"] == "start" and hop["callee"] == "middle"
    assert graph.bodies == ["start"]


@pytest.mark.parametrize("name", ["start", "src/start.py::start"])
async def test_new_compiler_id_can_change_a_previously_verified_site(graph, monkeypatch, name):
    graph.node("start", "    sink()")
    graph.link("start", "sink")
    find = flow._Read.find

    async def interleave(self, query):
        candidate = await find(self, query)
        assert candidate["status"] == "found"
        graph.rows.append(
            dict(graph.rows[-1], tier="scip", symbol_id="c_start", qualified_name=name, end_line=10)
        )
        graph.link("start", "other", tier="scip")
        graph.edges[-1].update(
            from_symbol_id="c_start", from_qualified_name=name, to_qualified_name="other::sink"
        )
        return candidate

    monkeypatch.setattr(flow._Read, "find", interleave)
    assert await run() == {"status": "drift", "stop": "index_changed"}


async def test_definition_check_cannot_certify_a_truncated_file(graph, monkeypatch):
    graph.node("start", "    sink()")
    graph.link("start", "sink")

    async def cut(*args, limit, **kwargs):
        return [graph.rows[0]] * limit

    monkeypatch.setattr(graph, "functions_for_paths", cut)
    assert await run() == {"status": "limit", "stop": "node_limit"}


@pytest.mark.parametrize("members", [2, 3, 4])
async def test_numbered_bundle_keeps_the_first_current_override_and_unrelated_bodies(
    graph, members
):
    from server.code.app.symbol.numbered import numbered_bundle
    from server.code.domain.units import unit_from_symbol

    for i in reversed(range(members)):
        graph.node(f"variant{i}")
        graph.link(f"variant{i}", "sink", 10, kind="overrides", tier="scip")
    graph.node("unrelated")
    units = [unit_from_symbol(r, body=graph.sources[r["symbol_id"]]) for r in graph.rows[1:]]
    out = await numbered_bundle(graph, "o", "n", units)
    assert out[0].body.startswith(f"10\tdef variant{members - 1}") and out[-1].body
    for unit in out[1:-1]:
        assert bool(unit.body) == (members < 3)
        if members >= 3:
            assert unit.signature and unit.elided and unit.granularity == "card"
            assert unit.next
    assert all(unit.body.startswith("def") for unit in units)


@pytest.mark.parametrize(
    "gap", ["stale", "stale_base", "weak", "name", "missing", "parser", "revision", "second_base"]
)
async def test_uncertain_override_family_keeps_every_numbered_body(graph, gap):
    from server.code.app.symbol.numbered import numbered_bundle
    from server.code.domain.units import unit_from_symbol

    for i in range(3):
        graph.node(f"variant{i}")
        graph.link(f"variant{i}", "sink", 10, kind="overrides", tier="scip")
    units = [unit_from_symbol(r, body=graph.sources[r["symbol_id"]]) for r in graph.rows[1:]]
    if gap == "stale":
        graph.stale.add("src/variant2.py")
    if gap == "stale_base":
        graph.stale.add("src/sink.py")
    if gap == "weak":
        graph.edges[-1]["confidence"] = 0.5
    if gap == "name":
        graph.edges[-1]["from_qualified_name"] = "elsewhere"
    if gap == "missing":
        graph.rows.pop(0)
    if gap == "parser":
        graph.edges[-1]["tier"] = "treesitter"
    if gap == "revision":
        graph.edges[-1]["indexed_commit"] = OTHER
    if gap == "second_base":
        graph.node("other")
        graph.link("variant2", "other", 10, kind="overrides", tier="scip")
    out = await numbered_bundle(graph, "o", "n", units)
    assert all(u.body.startswith("10\tdef") and not u.elided for u in out)


async def test_batch_retains_requested_override_order_and_card_locations(graph, monkeypatch):
    from server.code.app.symbol import symbol

    for i in range(3):
        graph.node(f"variant{i}", "    return " + repr("x" * 512))
        graph.link(f"variant{i}", "sink", 10, kind="overrides", tier="scip")

    async def body(repo, org, ns, row):
        return graph.sources[row["symbol_id"]]

    monkeypatch.setattr(symbol, "symbol_body", body)
    monkeypatch.setattr(symbol, "CodeRepo", lambda: graph)
    monkeypatch.setattr(symbol, "schedule_code_trace", lambda **kw: graph.traces.append(kw))
    names = ["variant2", "variant0", "variant1"]
    req = CodeEditContextInput(
        names=names, token_budget=4000, include_lessons=False, include_related_source=False
    )
    raw = await handle_code_edit_context(req)
    out = await handle_code_edit_context(req.model_copy(update={"source_mode": "numbered"}))
    assert all(u.body for u in raw.definitions)
    assert [u.symbol for u in out.definitions] == names
    assert [t.definition_indices for t in out.edit_targets] == [[0], [1], [2]]
    assert out.definitions[0].body.startswith("10\tdef variant2")
    for unit in out.definitions[1:]:
        assert not unit.body and unit.elided and unit.signature
        assert unit.next == f"code.symbol symbol_id={unit.unit_id}"
    assert out.tokens_returned < raw.tokens_returned


@pytest.mark.parametrize("members", [3, 4])
@pytest.mark.parametrize("parent", ["missing", "stale", "outside"])
async def test_unavailable_second_base_still_protects_its_implementation(graph, members, parent):
    from server.code.app.symbol.numbered import numbered_bundle
    from server.code.domain.units import unit_from_symbol

    for i in range(members):
        graph.node(f"variant{i}")
        graph.link(f"variant{i}", "sink", 10, kind="overrides", tier="scip")
    units = [unit_from_symbol(r, body=graph.sources[r["symbol_id"]]) for r in graph.rows[1:]]
    if parent == "outside":
        graph.node("other", path="private/other.py")
    if parent == "stale":
        graph.node("other")
        graph.stale.add("src/other.py")
    graph.link(f"variant{members - 1}", "other", 10, kind="overrides", tier="scip")
    out = await numbered_bundle(graph, "o", "n", units)
    assert out[0].body and out[-1].body
    assert all(bool(u.body) == (members == 3) for u in out[1:-1])
    assert not graph.bodies


@pytest.mark.parametrize(
    "change,reason",
    [
        ("pending", "repair_pending"),
        ("late", "repair_pending"),
        ("head", "shipment_changed"),
        ("failed", "shipment_changed"),
        ("missing", "unpublished"),
        ("clear", ""),
    ],
)
async def test_external_flow_checks_both_sets_of_repair_queues(
    graph: Any, monkeypatch: pytest.MonkeyPatch, change: str, reason: str
) -> None:
    from server.code.app import shipments
    from server.code.domain.index.state import SHIPMENT_KEY
    from server.core.ch import sequential_reads_active

    graph.node("start", "    sink()")
    graph.link("start", "sink")
    monkeypatch.setattr(shipments, "external", lambda *_: True)
    reads: list[bool] = []

    async def states(org: str, namespaces: list[str]) -> tuple[dict[str, Any], int]:
        assert sequential_reads_active()
        assert org == "o" and namespaces == ["n"]
        reads.append(bool(graph.reads))
        late = len(reads) == 2
        if late and change == "failed":
            raise OSError("unavailable")
        head = OTHER if late and change == "head" else SHA
        active = change == "pending" or (late and change == "late")
        rows = {
            SHIPMENT_KEY: {"value": "one"},
            "dependents_rederive": {"value": "1" if active else "0"},
        }
        if change != "missing":
            rows["git_head"] = {"value": head}
        return {"n": rows}, 1

    async def extra(*args: Any, **kwargs: Any) -> Never:
        pytest.fail("the shipment read already includes publication state")

    monkeypatch.setattr(graph, "state_with_clock", states, raising=False)
    graph.get_states = extra
    result = await run()
    if reason:
        assert result == {"status": "drift", "stop": reason}
    else:
        assert result["status"] == "found" and result["head"] == SHA
    assert reads == [False, change not in ("pending", "missing")]
    assert graph.generation == (1 if change in ("pending", "missing") else 2)


@pytest.mark.parametrize(
    ("body", "line"),
    [
        ('    actions = {"archive": store, "run": process}\n    return actions["run"](job)', 11),
        (
            "    actions = {\n        'archive': store,\n        'run': process,\n    }\n    actions['run'](job)",
            13,
        ),
        ('    return {"run": process, "archive": store}["run"](job)', 11),
    ],
)
def test_static_dispatch_names_the_selected_expression_without_making_a_call_edge(body, line):
    source = "def start(job):\n" + body + "\n"
    row = edit_row("id", "start", "src/jobs.py", end_line=9 + source.count("\n"))
    facts = inspect_body(row, source)
    assert facts.parsed and not facts.calls and not facts.sites
    (site,) = facts.boundaries
    assert site["key"] == "run" and site["selection"] == {"name": "process", "line": line}


@pytest.mark.parametrize(
    ("setup", "call"),
    [
        ('actions = {"run": process}', "actions[job]"),
        ('actions = {"run": process}', 'actions["run",]'),
        ('actions = {"run": process}', 'actions["run", job]'),
        ('actions = {"run": process}', 'other["run"]'),
        ('actions = {"run": process}', 'actions["unknown"]'),
        ('actions = {"run": process, "run": drop}', 'actions["run"]'),
        ('actions = {"run": process, **others}', 'actions["run"]'),
        ('actions = {"run": process, job: drop}', 'actions["run"]'),
        ('actions = {"run": process, "extra": fn()}', 'actions["run"]'),
        ('actions = {"run": process, "r\\x75n": drop}', 'actions["run"]'),
        ('actions = {"run": worker.process}', 'actions["run"]'),
        ('actions = {"run": process}\n    actions.update(more)', 'actions["run"]'),
        ('actions = {"run": process}\n    actions = other', 'actions["run"]'),
        ('actions = {"run": process} if job else {}', 'actions["run"]'),
        ('if job: actions = {"run": process}', 'actions["run"]'),
        ('process=alt\n    actions = {"run": process}', 'actions["run"]'),
        ('actions = {"run": job}', 'actions["run"]'),
        ('actions = {"run": process}', 'actions[f"run"]'),
        ('actions = {"run": process}', 'actions["""run"""]'),
        ('actions = {"run": process}', 'actions["run"] if job else actions["run"]'),
        ('actions = {"run": process}', 'mutate(actions) or actions["run"]'),
        (
            'actions = {"run": process, ' + "".join(f'"k{i}": other, ' for i in range(32)) + "}",
            'actions["run"]',
        ),
    ],
)
def test_keyed_dispatch_leaves_uncertain_bindings_open(setup, call):
    source = f"def start(job):\n    {setup}\n    return {call}(job)\n"
    row = edit_row("id", "start", "src/jobs.py", end_line=9 + source.count("\n"))
    facts = inspect_body(row, source)
    assert facts.parsed and facts.boundaries
    assert all("selection" not in site for site in facts.boundaries)
