"""The forms any TypeScript or JavaScript repository
writes — overload signatures, class expressions, IIFE module scope,
CommonJS `exports.f`, dynamic imports — index and bind."""

from __future__ import annotations

from server.code.app.index.ingest_parse import parse_file
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_typescript_imports import import_bindings
from server.code.domain.extract.treesitter import ParsedFile


def _parse(path: str, source: bytes) -> ParsedFile:
    pf = parse_file(path, source)
    assert pf is not None
    return pf


def _calls(pf: ParsedFile) -> tuple[set[tuple[str, str, float]], set[tuple[str, str]]]:
    edges, misses = extract_edges_and_misses(pf, {}, None)
    return (
        {
            (
                e.from_qualified_name.split("::")[-1],
                e.to_qualified_name.split("::")[-1],
                e.confidence,
            )
            for e in edges
            if e.edge_kind == "calls"
        },
        {(m.callee_name, m.disposition) for m in misses},
    )


def test_overload_signatures_fold_into_the_implementation() -> None:
    pf = _parse(
        "d.ts",
        b"export function f(x: string): string;\nexport function f(x: number): number;\n"
        b"export function f(x: any) { return x; }\nexport function g() { return f(1); }\n"
        b"export interface I { m(): void }\nexport abstract class A { abstract n(): void }\n",
    )
    names = [(s.kind, s.name, s.has_body) for s in pf.symbols]
    assert names.count(("function", "f", True)) == 1 and ("function", "f", False) not in names
    assert ("function", "n", False) in names  # an abstract method has no implementation: kept
    edges, misses = _calls(pf)
    assert edges == {("g", "f", 1.0)} and misses == set()


def test_matching_overloads_leave_the_importable_name_and_id_on_the_body() -> None:
    pf = _parse(
        "lib/items.ts",
        b"export function getItem(x: 1): 1;\n"
        b"export function getItem(x: number): number;\n"
        b"export function getItem(x: number): number;\n"
        b"/** Look up an item. */\n"
        b"export function getItem(x: number): number { return x; }\n",
    )
    (target,) = pf.symbols
    assert (target.name, target.qualified_name, target.start_line, target.has_body) == (
        "getItem",
        "lib.items::getItem",
        5,
        True,
    )
    assert "Look up an item" in target.doc_comment
    caller = _parse(
        "lib/use.ts",
        b"import { getItem } from './items';\nexport function loadRow() { return getItem(1); }\n",
    )
    caller.includes = [pf.path]
    table = {target.name: [(target.id, target.qualified_name, target.kind)]}
    edges, misses = extract_edges_and_misses(caller, table, None)
    calls = [e for e in edges if e.edge_kind == "calls"]
    assert [(e.to_symbol_id, e.to_qualified_name, e.confidence) for e in calls] == [
        (target.id, "lib.items::getItem", 1.0)
    ]
    assert not misses


def test_a_matching_method_signature_does_not_hide_the_body_from_a_local_call() -> None:
    pf = _parse(
        "items.ts",
        b"class Items {\n  getItem(x: number): number;\n"
        b"  getItem(x: number): number { return x; }\n"
        b"  loadRow() { return this.getItem(1); }\n}\n",
    )
    _, method, _ = pf.symbols
    assert (method.name, method.start_line, method.has_body) == ("getItem", 3, True)
    assert _calls(pf) == ({("loadRow", "getItem", 1.0)}, set())


def test_repeated_standalone_declarations_and_real_bindings_keep_distinct_ids() -> None:
    stubs = _parse(
        "items.d.ts",
        b"export declare function save(x: string): string;\n" * 2
        + b"export interface Items { read(): string; read(): string; }\n",
    )
    assert [s.name for s in stubs.symbols if not s.has_body] == ["save", "save#2", "read", "read#2"]
    real = _parse("items.js", b"function save(x) { return x; }\nfunction save(x) { return 0; }\n")
    assert [s.name for s in real.symbols] == ["save", "save#2"]
    for pf in (stubs, real):
        assert len({s.id for s in pf.symbols}) == len(pf.symbols)


def test_separate_contracts_keep_their_call_target_and_do_not_fold_into_a_namesake() -> None:
    for source in (
        b"abstract class Items {\n abstract getItem(): number;\n"
        b" static getItem(): number { return 3; }\n read() { return this.getItem(); }\n}",
        b"export interface Items {\n getItem(): number; }\n"
        b"export const Items = { getItem(): number { return 3; } };\n"
        b"export function read(i: Items) { return i.getItem(); }",
    ):
        pf = _parse("items.ts", source)
        contract, body = [s for s in pf.symbols if s.name.startswith("getItem")]
        assert not contract.has_body and contract.start_line == 2
        assert body.has_body and body.start_line == 3 and body.id != contract.id
        edges, misses = extract_edges_and_misses(pf, {}, None)
        assert [e.to_symbol_id for e in edges if e.edge_kind == "calls"] == [contract.id]
        assert not misses


def test_overloads_require_adjacent_declarations_in_the_same_scope_and_role() -> None:
    pf = _parse(
        "items.ts",
        b"declare function load(): number;\nfunction load(): number { return 1; }\n"
        b"namespace N { export function read(): number; }\n"
        b"namespace N { export function read(): number { return 2; } }\n"
        b"class C { first(): string; static first(): string { return 'x'; }\n"
        b"  static second(): number; /** body */ static second(): number { return 2; } }",
    )
    assert [(s.name, s.has_body) for s in pf.symbols if s.kind == "function"] == [
        ("load", False),
        ("load#2", True),
        ("read", False),
        ("read#2", True),
        ("first", False),
        ("first#2", True),
        ("second", True),
    ]


def test_overloads_match_literal_property_keys_but_keep_computed_identifiers_separate() -> None:
    for key in (b"'read'", b'"read"', b"['read']"):
        pf = _parse(
            "items.ts",
            b"class Items {\n " + key + b"(): string;\n"
            b" read(): string { return 'real'; }\n run() { return this.read(); }\n}",
        )
        _, body, _ = pf.symbols
        assert body.has_body and body.name == "read" and body.start_line == 3
        edges, _ = extract_edges_and_misses(pf, {}, None)
        assert [e.to_symbol_id for e in edges if e.edge_kind == "calls"] == [body.id]

    mixed = _parse(
        "items.ts",
        b"class Items { 'read'(n:number): string; "
        b'"read"(n:any): string {return "real";} run(){return this.read(3);} }',
    )
    assert _calls(mixed) == ({("run", "read", 1.0)}, set())

    computed = _parse("items.ts", b"class C { [key](): number; key(): number { return 0; } }")
    assert [s.has_body for s in computed.symbols if s.kind == "function"] == [False, True]


def test_numbering_uses_stored_identity_and_leaves_literal_suffixes_available() -> None:
    pf = _parse(
        "items.d.ts",
        b"export declare function save(x: number, y: string): string;\n"
        b"export declare function save(x: number,y: string): string;\n"
        b'export interface X { read(): string; read(): string; "read#2"(): string; }',
    )
    assert [s.name for s in pf.symbols] == ["save", "save#2", "X", "read", "read#3", "read#2"]
    assert len({s.id for s in pf.symbols}) == len(pf.symbols)


def test_exported_and_plain_namespaces_fold_only_their_own_signatures() -> None:
    pf = _parse(
        "items.ts",
        b"namespace A { export function item(): number; export function item(): number { return 2; } }\n"
        b"export namespace B { export function item(): number; export function item(): number { return 3; } }",
    )
    assert [(s.qualified_name, s.has_body) for s in pf.symbols if s.kind == "function"] == [
        ("items::A::item", True),
        ("items::B::item", True),
    ]


def test_heritage_uses_the_final_numbered_class_name() -> None:
    pf = _parse("items.js", b"class Item extends A {}\nclass Item extends B {}")
    assert pf.inherits == [("items::Item", "A"), ("items::Item#2", "B")]


def test_a_class_expression_is_the_class_its_binding_names_with_its_members() -> None:
    pf = _parse(
        "j.ts",
        b"export const Foo = class Bar {\n  get value() { return 1; }\n  run() { return init(); }\n};\n"
        b"function init() {}\n",
    )
    assert [(s.kind, s.qualified_name) for s in pf.symbols] == [
        ("class", "j::Foo"),
        ("function", "j::Foo::value"),
        ("function", "j::Foo::run"),
        ("function", "j::init"),
    ]
    assert _calls(pf)[0] == {("run", "init", 1.0)}


def test_an_iife_at_statement_level_is_module_scope() -> None:
    pf = _parse(
        "x.js",
        b"(function () {\n  function Widget() {}\n  Widget.prototype.render = function () { return draw() }\n"
        b"  function draw() {}\n})()\n!function () { function z() {} }()\n",
    )
    assert [s.name for s in pf.symbols] == ["Widget", "render", "draw", "z"]
    assert _calls(pf)[0] == {("render", "draw", 1.0)}
    # top-level await form (a module): the async body is module scope too
    ts = _parse("y.mts", b"await (async () => { function w() {} })();\nexport const k = 1;\n")
    assert "w" in [s.name for s in ts.symbols]


def test_exports_dot_f_calls_this_modules_f_whatever_the_noise_list_says() -> None:
    pf = _parse(
        "i.js",
        b"exports.parse = function parse(s) { return s }\nexports.run = () => exports.parse('x')\n"
        b"module.exports.check = () => module.exports.parse('y')\n",
    )
    edges, _ = _calls(pf)
    assert ("run", "parse", 1.0) in edges and ("check", "parse", 1.0) in edges


def test_dynamic_imports_bind_a_namespace_and_destructured_names() -> None:
    pf = _parse(
        "q.ts",
        b"const mod = await import('./lazy');\nconst { go, stop: halt } = await import('./lazy2');\n"
        b"export async function run() { return mod.start() + go() + halt(); }\n",
    )
    assert import_bindings(pf) == {"mod": "./lazy", "go": "./lazy2", "halt": "./lazy2"}
    assert set(pf.includes) >= {"./lazy", "./lazy2"}
