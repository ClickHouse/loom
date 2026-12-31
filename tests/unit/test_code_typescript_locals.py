"""A nested function has a lexical address, never a repository-wide call name."""

from __future__ import annotations

from dataclasses import replace

import pytest

from server.code.app.index.pr_overlay import _sent_definition, symbols_named
from server.code.app.symbol.sent import _is_named
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.extract.lang_typescript_refs import reference_edges, reference_sites
from server.code.domain.extract.name_scope import gate_name_table
from server.code.domain.extract.overlay_sites import sites_of
from server.code.domain.extract.ts_call_sites import script_calls
from server.code.store.index import CodeRepo
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl, view

_FACTORY = b"""export function factory() {
    /** Decode a frame. */
    function readFrame(io) {
        function* parts() { yield 1 }
        return io.read(parts())
    }
    return { readFrame, subscribe() {
        function update() { return readFrame() }
        return update()
    } }
}
export function other(io) { return io.readFrame() }
"""


@pytest.mark.parametrize("ext", ["js", "ts", "jsx", "tsx"])
def test_a_nested_body_is_addressable_through_its_lexical_owner(ext: str) -> None:
    pf = parse_typescript(f"src/lib.{ext}", _FACTORY)
    local = {s.name: s for s in pf.symbols if s.kind == "local_function"}
    assert set(local) == {"factory::readFrame", "readFrame::parts", "subscribe::update"}
    target = local["factory::readFrame"]
    assert (target.qualified_name, target.start_line, target.end_line) == (
        "src.lib::factory::readFrame",
        3,
        6,
    )
    assert target.has_body and target.signature == "(io)"
    assert "Decode a frame." in target.doc_comment
    assert local["readFrame::parts"].qualified_name == "src.lib::factory::readFrame::parts"
    assert local["subscribe::update"].qualified_name == "src.lib::factory::subscribe::update"


def test_local_declarations_do_not_add_chunks_or_capture_unrelated_calls() -> None:
    factory = parse_typescript("src/lib.ts", _FACTORY)
    client = parse_typescript("src/other.ts", b"function check(io: any) { return io.readFrame() }")
    outer = replace(factory, symbols=[s for s in factory.symbols if s.kind != "local_function"])
    assert len(factory.symbols) > len(outer.symbols)
    assert chunk_file(factory) == chunk_file(outer)
    table = gate_name_table(
        {s.name: [(s.id, s.qualified_name, s.kind)] for s in factory.symbols}, "typescript"
    )
    assert "factory::readFrame" not in table
    for pf in (factory, client):
        edges, _ = script_calls(pf, *extract_edges_and_misses(pf, table, None))
        assert not [e for e in edges if e.to_qualified_name.endswith("::readFrame")]


@pytest.mark.parametrize(
    "source",
    [
        b"function f(){ if (true) { function h(){} } }",
        b"function f(){ list.map(() => { function h(){} }) }",
        b"function f(){ function h(){} function h(){} }",
        b"function f(){ function h(){} } function f(x){ function h(){} }",
        b"function f(){ function h(){} } namespace f { export function h(){} }",
        b"function f(){ return { [key](){ function h(){} } } }",
        b"function f(){ function h(){ return + } }",
    ],
)
def test_unaddressable_or_ambiguous_owners_do_not_publish_a_local(source: bytes) -> None:
    assert not [s for s in parse_typescript("lib.ts", source).symbols if s.kind == "local_function"]


@pytest.mark.parametrize(
    "second",
    [
        b' "run"() {}',
        b'["run"]() {}',
        b'[ /* alias */ "run"]() {}',
        b"[ ( /* alias */ `run` ) ]: null",
        rb'"r\x75n"() {}',
        rb"r\u0075n: 1",
        b"run: function() {}",
        b"run: 5",
        b"run",
    ],
)
def test_a_shadowed_method_cannot_supply_a_helper(second: bytes) -> None:
    source = b"function f(){ return { run(){ function h(){} }, " + second + b" } }"
    assert not [s for s in parse_typescript("lib.js", source).symbols if s.kind == "local_function"]


def test_lexical_identity_survives_a_public_method_in_another_script() -> None:
    script = b"export function Factory() { function read() { return 1 } }"
    impl = parse_typescript("src/app.js", script)
    (helper,) = symbols_named(impl.symbols, "Factory::read")
    methods = parse_typescript("src/app.ts", b"export class Factory { read() {} }")
    (method,) = symbols_named(methods.symbols, "read")
    other = parse_typescript("src/app.tsx", script)
    (second,) = symbols_named(other.symbols, "Factory.read")
    assert helper.qualified_name == method.qualified_name == second.qualified_name
    assert len({helper.id, method.id, second.id}) == 3
    assert _sent_definition(helper).symbol_id == helper.id
    assert symbols_named(impl.symbols, "read") == []
    assert symbols_named(impl.symbols, "Factory.read") == [helper]


def test_sent_text_requires_the_same_explicit_parent_as_indexed_source() -> None:
    pf = parse_typescript("src/lib.ts", _FACTORY)
    assert not symbols_named(pf.symbols, "readFrame")
    (helper,) = symbols_named(pf.symbols, "factory.readFrame")
    assert helper.qualified_name == "src.lib::factory::readFrame"
    record = {"kind": helper.kind, "qualified_name": helper.qualified_name, "name": helper.name}
    assert not _is_named(record, "readFrame")
    assert _is_named(record, "factory.readFrame")


def test_type_and_jsx_references_keep_their_function_chunk_as_owner() -> None:
    pf = parse_typescript(
        "src/app.tsx",
        b"""type Frame = number
function Button() { return null }
function factory(){
  function readFrame(value: Frame) {
    return <Button data={value} />
  }
  return readFrame
}
""",
    )
    edges = reference_edges(pf, reference_sites(pf), {})
    (site,) = sites_of(pf, []) or ()
    assert (site.caller, site.name) == ("src.app::factory", "Button")
    assert {(e.edge_kind, e.from_qualified_name, e.to_qualified_name) for e in edges} == {
        ("uses_type", "src.app::factory", "src.app::Frame"),
        ("calls", "src.app::factory", "src.app::Button"),
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("written", "ids"),
    [
        ("readFrame", ["public"]),
        ("other.readFrame", []),
        ("factory.readFrame", ["local"]),
        ("factory::readFrame", ["local"]),
        ("src.lib::factory::readFrame", ["local"]),
        ("lib::Thing::factory::readFrame", ["literal"]),
        ("Thing::factory::readFrame", ["literal"]),
        ("lib.Thing.factory.readFrame", ["literal"]),
    ],
)
async def test_only_an_explicit_owner_finds_a_lexical_definition(
    written: str, ids: list[str]
) -> None:
    ch = RecordedCH(
        ddl("code_symbols"),
        ddl("code_symbol_names"),
        view("code_symbol_names_mv"),
        """
        INSERT INTO loom.code_symbols (org, namespace, tier, qualified_name, symbol_id, name, kind, path)
        VALUES
            ('o', 'n', 'treesitter', 'src.lib::factory::readFrame', 'local', 'factory::readFrame', 'local_function', 'src/lib.ts'),
            ('o', 'n', 'treesitter', 'lib::Thing::factory::readFrame', 'literal', 'factory::readFrame', 'function', 'lib.ts'),
            ('o', 'n', 'treesitter', 'api::readFrame', 'public', 'readFrame', 'function', 'api.ts')
        """,
    )
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    rows = await repo.symbols_by_name("o", "n", written)
    assert [row["symbol_id"] for row in rows] == ids
    assert len(ch.answers) == 1


@pytest.mark.parametrize(
    ("query", "wanted"),
    [
        ("factory::readFrame", False),
        ("factory.readFrame", False),
        ("readFrame", False),
        ("lib::Thing::factory::readFrame", True),
        ("lib.Thing.factory.readFrame", True),
        ("Thing::factory::readFrame", True),
    ],
)
def test_quoted_method_needs_its_owner_in_sent_text(query: str, wanted: bool) -> None:
    pf = parse_typescript("lib.ts", b"export class Thing { 'factory::readFrame'() { return 2; } }")
    (method,) = [s for s in pf.symbols if s.name == "factory::readFrame"]
    record = {"kind": method.kind, "qualified_name": method.qualified_name, "name": method.name}
    assert symbols_named(pf.symbols, query) == ([method] if wanted else [])
    assert _is_named(record, query) is wanted
