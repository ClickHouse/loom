"""Graph guesses must respect a script's bindings and the receiver at each call site."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.code.app.index import ingest_edges, pr_overlay
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract.edges_treesitter import (
    REPO_WIDE_CONFIDENCE,
    callee_targets,
    extract_edges_and_misses,
)
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.extract.ts_call_sites import script_calls
from server.code.domain.extract.ts_receivers import ReceiverTyper
from tests.unit.lane_walks import NameRepo, name_table


def _table(*names: str) -> dict[str, list[tuple[str, str, str]]]:
    return name_table(
        parse_typescript(
            "src/tools.ts", "".join(f"export function {n}() {{}}\n" for n in names).encode()
        )
    )


def _calls(code: str, *names: str, suffix: str = "ts") -> tuple[list[str], list[str]]:
    pf = parse_typescript("src/task." + suffix, code.encode())
    edges, misses = script_calls(pf, *extract_edges_and_misses(pf, _table(*names)))
    return (
        [e.to_qualified_name.split("::")[-1] for e in edges if e.edge_kind == "calls"],
        [m.callee_name for m in misses],
    )


@pytest.mark.parametrize("suffix", ["ts", "js"])
def test_unrelated_static_method_never_seeds_a_guess_or_repair(suffix: str) -> None:
    code = """export function run(x) {
        Number(x)
        return Number.isInteger(x) && Object.hasOwn(x, 'value') && !Object.is(x, null)
    }"""
    assert _calls(code, "isInteger", "is", suffix=suffix) == ([], [])
    assert _calls(code, "hasOwn", suffix=suffix) == ([], [])


@pytest.mark.parametrize(
    ("statement", "call", "name"),
    [
        ("let x; x = map['Object']", "Object.create(x)", "create"),
        ("map['Object'] = 1", "Object.create(null)", "create"),
        ("let x; x = map['Number']", "Number.isInteger(x)", "isInteger"),
    ],
)
def test_string_keys_do_not_rebind_unrelated_builtins(statement: str, call: str, name: str) -> None:
    assert _calls(f"export function run(map) {{ {statement}; return {call} }}", name) == ([], [])


@pytest.mark.parametrize(
    "code",
    [
        "function run(Object) { return Object.create(0) }",
        "function run({Object}) { return Object.create(0) }",
        "import { local as Object } from './tools'; function run() { Object.create(0) }",
        "function run() { return library.create(0) }",
        "function run() { return create(0) }",
        "function run() { return Object.custom() }",
        "function run() { Object.create = maker; return Object.create(0) }",
    ],
)
def test_project_members_and_shadowed_receivers_remain_eligible(code: str) -> None:
    name = "custom" if "custom" in code else "create"
    assert _calls(code, name)[0] == [name]


@pytest.mark.parametrize("suffix", ["ts", "js"])
def test_callback_is_lexical_even_on_one_line(suffix: str) -> None:
    source = """export function run(items) {
        items.map(work => work()); items.map(z => work())
        const {work: local} = items
        const helper = () => local()
        function nested() { return helper() }
        return nested()
    }"""
    calls, misses = _calls(source, "work", "helper", "nested", suffix=suffix)
    assert calls == ["work"]
    assert misses == ["local"]


def test_each_byte_range_must_be_decided_separately() -> None:
    code = b"""export function run(task: () => void) {
        task(); lib.task(); Object.create(null); other.create(null)
    }"""
    pf = parse_typescript("src/task.ts", code)
    edges, _ = extract_edges_and_misses(pf, _table("task", "create"))
    assert len(edges) == 2 and all(len(e.site_ranges) == 2 for e in edges)
    filtered, _ = script_calls(pf, edges, [])
    assert [code[start:end] for e in filtered for start, end in e.site_ranges] == [
        b"lib.task()",
        b"other.create(null)",
    ]
    _, misses = extract_edges_and_misses(pf, {})
    assert script_calls(pf, [], misses) == ([], misses)
    assert all(len(e.site_ranges) == 2 for e in edges)


def test_keep_unlocated_sites_and_stronger_evidence() -> None:
    pf = parse_typescript("src/task.ts", b"function run() { Object.create(1) }")
    weak = extract_edges_and_misses(pf, _table("create"))[0][0]
    assert weak.confidence == REPO_WIDE_CONFIDENCE
    keep = [
        replace(weak, site_ranges=()),
        replace(weak, site_ranges=((0, 1),)),
        replace(weak, confidence=0.9),
        replace(weak, confidence=1.0),
    ]
    assert script_calls(pf, [weak, *keep], []) == (keep, [])


def test_string_evidence_stops_at_unknown_or_ambiguous_types() -> None:
    code = """function run(data: ArrayLike<string>, a: string[], text: string, obj: Box) {
        const last = data[data.length - 1]
        const part = text ? text.slice(1) : a.slice(1).join('')
        part.lastIndexOf(' ')
        last.lastIndexOf(' ')
        'constant'.repeat(2)
        text.trimStart()
        obj.repeat(3)
    }
    function other(text: string | Box) { text.trimStart() }"""
    assert _calls(code, "repeat", "trimStart", "lastIndexOf") == (["repeat", "trimStart"], [])


def test_a_local_binding_cannot_borrow_a_namesakes_return_type() -> None:
    src = b"""function run(build: Factory) {
        const a = build()
        const b = Object.create(null)
        const c = external()
        return a.read() + b.read() + c.read()
    }"""
    pf = parse_typescript("src/task.ts", src)
    table = _table("build", "create", "external")
    assert callee_targets(pf, table) == {"external": "src.tools::external"}
    typer = ReceiverTyper(pf, {"build": "Fake", "Object.create": "Fake", "external": "Reader"})
    assert [typer.type_of(5, x) for x in "abc"] == ["", "", "Reader"]


def test_real_imports_and_dynamic_member_calls_keep_their_targets() -> None:
    code = """import { create } from './tools'
    function run() { create(); lib.decorated() }"""
    assert _calls(code, "create", "decorated") == (["create", "decorated"], [])


@pytest.mark.parametrize(("suffix", "types"), [("ts", "<string>"), ("js", "")])
async def test_local_symbol_keys_bind_each_method_call_in_ingest_and_overlay(
    suffix: str, types: str
) -> None:
    code = f"""const flush = Symbol('work')
    const write = Symbol('work')
    class Queue {{
        submit(data) {{ this[flush](data); return this[flush](data) }}
        [flush](data) {{ return this[write]{types}(data) }}
        [write](data) {{ return data }}
    }}
    """.encode()
    pf = parse_typescript("src/task." + suffix, code)
    table = _table("flush", "write")
    stats = FileIngestStats(path=pf.path)
    repo: Any = NameRepo(table)
    edges, _ = await ingest_edges._derive_edges(repo, "o", "n", pf, pf.path, stats)
    assert not stats.error, stats.error
    overlay = pr_overlay._file_edges(pf, pr_overlay._Names(table))
    assert not overlay.failed
    for actual in (edges, overlay.found):
        assert sorted(
            (e.from_qualified_name, e.to_qualified_name, e.line)
            for e in actual
            if e.edge_kind == "calls"
        ) == [
            ("src.task::Queue::flush", "src.task::Queue::write", 5),
            ("src.task::Queue::submit", "src.task::Queue::flush", 4),
        ]
    assert sorted(code[a:b] for e in edges if e.edge_kind == "calls" for a, b in e.site_ranges) == [
        b"this[flush](data)",
        b"this[flush](data)",
        f"this[write]{types}(data)".encode(),
    ]


def test_a_bound_reference_is_separate_from_an_arrow_call_on_the_same_instance() -> None:
    code = b"""const send = Symbol('send')
    class Queue {
        constructor(items) { items.forEach(item => this[send](item)) }
        handler() { return this[send].bind(this) }
        [send](item) { return item }
    }"""
    pf = parse_typescript("queue.ts", code)
    edges, _ = script_calls(pf, *extract_edges_and_misses(pf, {}))
    assert [
        (e.from_qualified_name, e.to_qualified_name, code[a:b])
        for e in edges
        if e.edge_kind == "calls"
        for a, b in e.site_ranges
    ] == [("queue::Queue::constructor", "queue::Queue::send", b"this[send](item)")]


@pytest.mark.parametrize(
    ("suffix", "source", "linked"),
    [
        (
            "ts",
            "const key = Symbol()\nclass Queue {\n [key]() {}\n @log()\n"
            " run(){ this[key]() } } class Other { run(){} }",
            True,
        ),
        (
            "js",
            "// with a local key\nconst key = Symbol(); class Queue { [key](){} run(){ this[key]() } }",
            True,
        ),
        (
            "js",
            "let x; x = meta['Symbol']; const key = Symbol(); "
            "class Queue { [key](){} run(){ this[key]() } }",
            True,
        ),
        (
            "js",
            "const key = Symbol(); class Queue { 'key'(){} [key](){} run(){ this[key]() } }",
            False,
        ),
        (
            "js",
            "const key = Symbol(); class Queue { [key](){} static run(){} run(){ this[key]() } }",
            False,
        ),
        (
            "js",
            "const key = Symbol(); class Other { 'key'(){} run(){} } "
            "function factory(){ return class { [key](){} run(){ this[key]() } } }",
            False,
        ),
        (
            "js",
            "globalThis['Symbol'] = () => 'send'; const key = Symbol(); "
            "class Queue { [key](){} send(){} run(){ this[key]() } }",
            False,
        ),
        (
            "js",
            "const key = Symbol(); with (other) { class Queue { [key](){} run(){this[key]()} } }",
            False,
        ),
    ],
)
async def test_symbol_call_keeps_the_declaring_class_and_the_method_identity(
    suffix: str, source: str, linked: bool
) -> None:
    pf = parse_typescript("src/task." + suffix, source.encode())
    assert not pf.tree.root_node.has_error
    repo: Any = NameRepo({})
    stats = FileIngestStats(path=pf.path)
    edges, _ = await ingest_edges._derive_edges(repo, "o", "n", pf, pf.path, stats)
    assert not stats.error, stats.error
    overlay = pr_overlay._file_edges(pf, pr_overlay._Names({}))
    assert not overlay.failed
    expected = [("src.task::Queue::run", "src.task::Queue::key")] if linked else []
    for actual in (edges, overlay.found):
        assert [
            (e.from_qualified_name, e.to_qualified_name) for e in actual if e.edge_kind == "calls"
        ] == expected


@pytest.mark.parametrize(
    "source",
    [
        "let key = Symbol(); class Box { [key]() {} run() { this[key]() } }",
        "class Box { [key]() {} run() { this[key]() } } const key = Symbol()",
        "const key = getKey(); class Box { [key]() {} run() { this[key]() } }",
        "const key = Symbol(); class Box { [key]() {} run(key) { this[key]() } }",
        "const key = Symbol(); class Box { [key]() {} run({key}) { this[key]() } }",
        "const key = Symbol(); class Box { [key]() {} run() { this[key]() ; var key } }",
        "const key = Symbol(); class Box { [key]() {} run() { other[key]() } }",
        "const key = Symbol(); class Box { [key]() {} run() { this[key + '']() } }",
        "const key = Symbol(); class Box { [key]() {} static run() { this[key]() } }",
        "const key = Symbol(); class Box { static [key]() {} run() { this[key]() } }",
        "const key = Symbol(); class Box { get [key]() { return work } run() { this[key]() } }",
        "const key = Symbol(); class Box { [key]() {} [key]() {} run() { this[key]() } }",
        "const key = Symbol(); class Box { [key]() {} } class Peer { run() { this[key]() } }",
        "const key = Symbol(); class Box { [key]() {} run() { function f() { this[key]() } } }",
        "const key = Symbol(); class Box { [key]() {} run() { this[key] = other; this[key]() } }",
        "const Symbol = token; const key = Symbol(); class Box { [key]() {} run() { this[key]() } }",
    ],
)
def test_a_computed_call_needs_one_stable_key_on_the_same_receiver(source: str) -> None:
    assert "key" not in _calls(source)[0]


async def test_ingest_and_post_image_agree_on_weak_calls_and_misses() -> None:
    code = b"""export function task(cb) {
        cb()
        Object.create(null)
        Number.isInteger(1)
        remote.decorated()
        unbound()
    }"""
    pf = parse_typescript("src/task.ts", code)
    table = _table("cb", "create", "decorated")
    repo: Any = NameRepo(table)
    stats = FileIngestStats(path=pf.path)
    edges, misses = await ingest_edges._derive_edges(repo, "o", "n", pf, pf.path, stats)
    assert not stats.error, stats.error
    overlay = pr_overlay._file_edges(pf, pr_overlay._Names(table))
    assert not overlay.failed
    assert [e.line for e in edges if e.edge_kind == "calls"] == [5]
    assert [m.line for m in misses] == [6]
    assert [e.line for e in overlay.found] == [5]
    assert [m.line for m in overlay.misses] == [6]


@pytest.mark.parametrize("initial", ["build()", "Object.create(null)"])
@pytest.mark.parametrize("outer", ["", "function wrap() {\n"])
def test_unknown_local_return_hides_an_enclosing_receiver(initial: str, outer: str) -> None:
    code = (
        outer + "const r = new Reader()\n"
        f"function run(build: any) {{ const r = {initial}; return r.read() }}"
        + ("\n}" if outer else "")
    )
    pf = parse_typescript("src/run.ts", code.encode())
    assert ReceiverTyper(pf).type_of(3 if outer else 2, "r") == ""
    table = {
        "read": [("a", "src.a::Reader::read", "method"), ("b", "src.b::Writer::read", "method")]
    }
    assert not [e for e in extract_edges_and_misses(pf, table)[0] if e.to_symbol_id in {"a", "b"}]


@pytest.mark.parametrize(
    ("body", "name"),
    [
        ("let x = 'str'; x = value; x.repeat()", "repeat"),
        ("switch (value) { case 1: const text = value; text.repeat() }", "repeat"),
        ("const {work} = helpers(); work()", "work"),
        ("const work = lib.work.bind(lib); work()", "work"),
        ("Object.create = value; globalThis.Object.create()", "create"),
        ("globalThis.Object.create = value; Object.create()", "create"),
        ("let work = () => 42; work = tools.work; work()", "work"),
        ("const items: string[] = []; items['key' + i].repeat()", "repeat"),
        ("globalThis.Object.create = value; globalThis.Object.create()", "create"),
    ],
)
def test_mutable_names_and_indirect_bindings_keep_the_guess(body: str, name: str) -> None:
    code = f"function run(value: any, text: string) {{ {body} }}"
    assert name in _calls(code, name)[0]
    assert name in _calls(code)[1]


def test_currying_keeps_inner_variables_in_the_inner_function() -> None:
    pf = parse_typescript(
        "src/pipe.ts",
        b"const pipeline = (hint: Hint) =>\n"
        b" (input: Input) => { const stage = new Worker(); return stage.process(input) }",
    )
    typer = ReceiverTyper(pf)
    assert typer.type_of(1, "stage") == ""
    assert typer.type_of(2, "stage") == "Worker"
    assert typer.type_of(2, "hint") == "Hint"


def test_mixed_miss_still_requires_a_reparse_when_a_definition_appears() -> None:
    from dataclasses import asdict

    from server.code.app.index.dependents import plan_closure_repair

    pf = parse_typescript(
        "src/run.ts",
        b"import * as lib from 'external'; import {x} from './other';\n"
        b"export function run(task: () => void) { task(); lib.task() }",
    )
    pf.includes = ["src/other.ts"]
    _, misses = script_calls(pf, *extract_edges_and_misses(pf, {}))
    assert len(misses) == 1 and len(misses[0].site_ranges) == 2
    rows, targets, _ = plan_closure_repair([asdict(misses[0])], _table("task"), {"task"})
    assert not rows and not targets


def test_later_field_and_earlier_local_do_not_type_an_unknown_return() -> None:
    code = b"""class X {
      constructor(build: any) {
        this.r = build()
        this.r.read()
        this.r = new Reader()
      }
    }
    function run(build: any) {
      const r = new Reader()
      if (build) {const r = build(); r.read()}
    }"""
    typer = ReceiverTyper(parse_typescript("src/run.ts", code))
    assert typer.type_of(4, "this.r") == ""
    assert typer.type_of(10, "r") == ""


def test_a_nested_var_shadows_a_module_string_throughout_the_function() -> None:
    code = """const text = 'module'
    function run(value: any) {
        if (value) { var text = value }
        text.repeat()
    }"""
    assert _calls(code, "repeat") == (["repeat"], [])


@pytest.mark.parametrize(
    ("params", "assignment"),
    [
        ("work = tools.work", ""),
        ("{work}", ""),
        ("work", "work = tools.work;"),
        ("work", "({work} = tools);"),
    ],
)
@pytest.mark.parametrize("suffix", ["js", "ts"])
def test_callback_aliases_can_name_an_export(params: str, assignment: str, suffix: str) -> None:
    code = (
        "import * as tools from './tools';\n"
        f"function run({params}) {{ {assignment} return work() }}"
    )
    assert _calls(code, "work", suffix=suffix)[0] == ["work"]


def test_dynamic_scope_does_not_prove_a_builtin() -> None:
    code = "function run(custom) { with(custom) { Object.create(null) } }"
    assert _calls(code, "create", suffix="js")[0] == ["create"]


@pytest.mark.parametrize("operand", ["'x'", "strings[1]"])
def test_a_non_key_expression_does_not_clear_an_outer_type(operand: str) -> None:
    pf = parse_typescript(
        "src/run.ts",
        f"""function run(flag: boolean, strings: string[]) {{
            const r = new Reader()
            if (flag) {{ const r = {operand}.repeat(2); return r }}
            return r.read()
        }}""".encode(),
    )
    table = {
        "read": [("a", "src.a::Reader::read", "method"), ("b", "src.b::Writer::read", "method")]
    }
    edges, _ = extract_edges_and_misses(pf, table)
    assert [(e.to_symbol_id, e.confidence) for e in edges if e.line == 4] == [("a", 0.9)]
