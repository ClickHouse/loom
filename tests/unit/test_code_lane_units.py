"""The lane parts the grammar lanes outside the stamp share (`lane_units`): the dotted file
scope, the file's own unit for top-level sites, the units `span_chunks` cuts with
`leaf_kinds`, and the lane module table every caller looks a lane up in."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.code.app.index.ingest_reconcile import write_symbol_diff
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract.lane_units import (
    LANE_UNIT_LANGS,
    SiteRule,
    bind_lane_sites,
    bind_sites,
    dotted_scope,
    lane_file_unit,
    lane_module,
    span_chunks,
)
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.name_scope import SCRIPT, gate_name_table, qualified_name_class
from server.code.domain.extract.treesitter import ParsedFile, Symbol, file_symbol_id
from tests.unit.code_paths_kit import MemoryStore

_RULES = {"call": SiteRule("calls", frozenset({"function"}))}


def _sym(qn: str, kind: str, start: int, end: int, *, has_body: bool = True) -> Symbol:
    return Symbol(
        qualified_name=qn,
        name=qn.rsplit("::", 1)[-1],
        kind=kind,
        signature="",
        path="src/A.cs",
        start_line=start,
        end_line=end,
        has_body=has_body,
    )


def _pf(source: str, *symbols: Symbol) -> ParsedFile:
    return ParsedFile(path="src/A.cs", lang="csharp", symbols=list(symbols), source=source.encode())


def test_dotted_scope() -> None:
    assert dotted_scope("Program.cs") == "/.Program"
    assert dotted_scope("src/A/B.cs") == "src.A.B"
    assert dotted_scope("Rakefile") == "/.Rakefile"
    assert dotted_scope("lib/a/b.rb") == "lib.a.b"
    assert dotted_scope("root/Program.cs") == "root.Program"


# A definition each lane that scopes by file reads in a file of the given name
_TOP_LEVEL_FILES = [
    ("app.rb", b"def run\n  1\nend\n", "/.app::run"),
    ("App.cs", b"class App { void Run() {} }\n", "/.App::App::Run"),
    ("App.kt", b"fun run() {}\n", "/.App::run"),
    ("App.swift", b"func run() {}\n", "/.App::run"),
    ("app.php", b"<?php\nfunction run() {}\n", "/.app::run"),
    ("App.scala", b"object App { def run(): Unit = () }\n", "/.App::App.run"),
]


def _lane_parse(path: str, source: bytes) -> list[Symbol]:
    lang = detect_by_extension(path)
    return getattr(lane_module(lang), f"parse_{lang}")(path, source).symbols


@pytest.mark.parametrize(
    ("path", "source", "name"), _TOP_LEVEL_FILES, ids=[f[0] for f in _TOP_LEVEL_FILES]
)
def test_a_top_level_file_shares_no_id_with_its_namesake_in_a_root_directory(
    path: str, source: bytes, name: str
) -> None:
    """Fails when a top-level file's scope is one a directory can have: `app.rb` and
    `root/app.rb` then both scope their names `root.app`, so a definition both declare with
    one signature has one symbol id, whose row in `loom.code_symbols` names the file read
    last. The top-level scope still reads as a script definition's, so the name gate keeps
    it for a caller in another file."""
    top, nested = _lane_parse(path, source), _lane_parse(f"root/{path}", source)
    assert not {s.id for s in top} & {s.id for s in nested}
    (own,) = [s for s in top if s.qualified_name == name]
    assert name.replace("/.", "root.", 1) in {s.qualified_name for s in nested}
    assert qualified_name_class(own.qualified_name) == SCRIPT
    table = {own.name: [(own.id, own.qualified_name, own.kind)]}
    assert gate_name_table(table, detect_by_extension(path)) == table


async def test_a_top_level_read_drops_the_row_a_root_directory_shared_until_root_is_read() -> None:
    """Under the previous scope `app.rb` and `root/app.rb` gave `run` one key,
    `root.app::run`, and the key one row, naming the file read last. A read of `app.rb` that
    names it `/.app::run` tombstones that row, since the file no longer holds the key, and
    the definition of `root/app.rb` has no live row until that file is read again. A call
    in `lib/task.rb` read in between finds one `run`, `app.rb`'s, and binds it; derived
    again once `root/app.rb` is read, as the edge pass of the operator's second run derives
    it, it finds two and binds none."""
    source = b"def run\n  1\nend\n"
    nested = _lane_parse("root/app.rb", source)
    ruby = lane_module("ruby")
    caller = ruby.parse_ruby("lib/task.rb", b"def go\n  run(1)\nend\n")
    store = MemoryStore()

    async def read(path: str, symbols: list[Symbol], commit: str) -> None:
        stats = FileIngestStats(path=path)
        await write_symbol_diff(store, "o", "code-ns", path, symbols, commit, stats)

    def live() -> list[tuple[str, str]]:
        rows = store.live("code_symbols", "o", "code-ns")
        return sorted((r["qualified_name"], r["path"]) for r in rows)

    def called() -> list[str]:
        table: dict[str, list[tuple[str, str, str]]] = {}
        for r in store.live("code_symbols", "o", "code-ns"):
            table.setdefault(r["name"], []).append((r["symbol_id"], r["qualified_name"], r["kind"]))
        sites = ruby.reference_sites(caller)
        edges = bind_lane_sites(caller, ruby, sites, gate_name_table(table, "ruby"))
        return [e.to_qualified_name for e in edges]

    await read("root/app.rb", nested, "a" * 40)
    (before,) = store.live("code_symbols", "o", "code-ns")
    await read("app.rb", nested, "a" * 40)  # the previous scope's parse of `app.rb`
    assert live() == [("root.app::run", "app.rb")]
    await read("app.rb", _lane_parse("app.rb", source), "b" * 40)
    assert live() == [("/.app::run", "app.rb")]
    assert called() == ["/.app::run"]
    await read("root/app.rb", nested, "b" * 40)
    assert live() == [("/.app::run", "app.rb"), ("root.app::run", "root/app.rb")]
    assert called() == []
    (after,) = store.live("code_symbols", "o", "code-ns", path="root/app.rb")
    stamps = ("version", "created_at", "indexed_commit")
    assert {k: v for k, v in after.items() if k not in stamps} == {
        k: v for k, v in before.items() if k not in stamps
    }
    assert after["indexed_commit"] == "b" * 40


def test_lane_file_unit_is_the_file_pseudo_symbol() -> None:
    unit = lane_file_unit(_pf("a\nb\n"))
    assert (unit.id, unit.qualified_name, unit.name, unit.kind) == (
        file_symbol_id("src/A.cs"),
        "src/A.cs",
        "A.cs",
        "file",
    )
    assert (unit.start_line, unit.end_line) == (1, 3)


def test_bind_sites_top_level_binds_from_the_file_unit() -> None:
    pf = _pf("Log();\nvoid Log() { }\n", _sym("src.A::Log", "function", 2, 2))
    sites = [(1, "Log", "call", -1)]
    assert bind_sites(pf, sites, {}, _RULES) == []
    (edge,) = bind_sites(pf, sites, {}, _RULES, top_level=lane_file_unit(pf))
    assert (edge.from_symbol_id, edge.from_qualified_name, edge.to_qualified_name) == (
        file_symbol_id("src/A.cs"),
        "src/A.cs",
        "src.A::Log",
    )
    assert (edge.line, edge.confidence) == (1, 1.0)
    # a site with no owner index and no enclosing symbol too
    (edge,) = bind_sites(pf, [(1, "Log", "call")], {}, _RULES, top_level=lane_file_unit(pf))
    assert edge.from_symbol_id == file_symbol_id("src/A.cs")


def test_bind_sites_prefer_kinds_settle_a_class_over_its_constructors_on_either_rung() -> None:
    # a class and a function named after it under another qualified name, as Java names
    # a constructor
    pair = [
        ("c1", "src.Ledger::Ledger", "class"),
        ("f1", "src.Ledger::Ledger::Ledger", "function"),
    ]
    pf = _pf(
        "New();\n",
        _sym("src.A::Run", "function", 1, 1),
        *(_sym(qn, kind, 2, 2) for _id, qn, kind in pair),
    )
    plain = {"new": SiteRule("calls", frozenset({"class", "function"}))}
    prefer = {
        "new": SiteRule(
            "calls", frozenset({"class", "function"}), prefer_kinds=frozenset({"class"})
        )
    }
    sites = [(1, "Ledger", "new", 0)]
    assert bind_sites(pf, sites, {}, plain) == []
    (edge,) = bind_sites(pf, sites, {}, prefer)
    assert (edge.to_qualified_name, edge.confidence) == ("src.Ledger::Ledger", 1.0)
    # the repository rung, from a file that defines neither
    caller = _pf("New();\n", _sym("src.A::Run", "function", 1, 1))
    assert bind_sites(caller, sites, {"Ledger": pair}, plain) == []
    (edge,) = bind_sites(caller, sites, {"Ledger": pair}, prefer)
    assert (edge.to_symbol_id, edge.confidence) == ("c1", 0.6)
    # two classes stay ambiguous
    two = [*pair, ("c2", "src.Other::Ledger", "class")]
    assert bind_sites(caller, sites, {"Ledger": two}, prefer) == []
    # a function outside the class may be the target as well (`fun Greeting()`)
    unrelated = [("c1", "src.G::Greeting", "class"), ("f1", "src.H::Greeting", "function")]
    greeting = [(1, "Greeting", "new", 0)]
    assert bind_sites(caller, greeting, {"Greeting": unrelated}, prefer) == []


def test_bind_sites_leaves_the_callers_own_definition_out_before_it_settles() -> None:
    # a class, its constructor, and a function of the same name elsewhere in the file
    pf = _pf(
        "New();\n",
        _sym("src.Ledger::Ledger", "class", 1, 1),
        _sym("src.Ledger::Ledger::Ledger", "function", 1, 1),
        _sym("src.B::Ledger", "function", 1, 1),
    )
    kinds, prefer = frozenset({"class", "function"}), frozenset({"class"})
    left_out = {"new": SiteRule("calls", kinds, prefer_kinds=prefer)}
    counted = {"new": SiteRule("calls", kinds, caller_counts=True, prefer_kinds=prefer)}
    # from the class, two functions are left and neither wins; from `B::Ledger`, the class
    # wins over its constructor
    sites = [(1, "Ledger", "new", 0), (1, "Ledger", "new", 2)]
    (edge,) = bind_sites(pf, sites, {}, left_out)
    assert (edge.from_qualified_name, edge.to_qualified_name, edge.confidence) == (
        "src.B::Ledger",
        "src.Ledger::Ledger",
        1.0,
    )
    # a rule the caller's own definition counts for keeps all three: no edge
    assert bind_sites(pf, sites, {}, counted) == []


def test_bind_lane_sites_reads_TOP_LEVEL_UNIT() -> None:
    pf = _pf("Log();\nvoid Log() { }\n", _sym("src.A::Log", "function", 2, 2))
    sites = [(1, "Log", "call", -1)]
    with_unit = SimpleNamespace(SITE_RULES=_RULES, TOP_LEVEL_UNIT=True)
    assert [e.from_qualified_name for e in bind_lane_sites(pf, with_unit, sites, {})] == [
        "src/A.cs"
    ]
    assert bind_lane_sites(pf, SimpleNamespace(SITE_RULES=_RULES), sites, {}) == []


def test_bind_lane_sites_filters_type_sites_through_type_origins() -> None:
    # a `new` site `Widget` and a `call` site `render`, read from a method of `A`
    pf = _pf("class A { void M() { } }\n", _sym("src.A::A", "class", 1, 1))
    pf.symbols.append(_sym("src.A::A::M", "function", 1, 1))
    rules = {
        "new": SiteRule("calls", frozenset({"class"})),
        "call": SiteRule("calls", frozenset({"function"})),
    }
    sites = [(1, "Widget", "new", 1), (1, "render", "call", 1)]
    table = {
        "Widget": [
            ("w1", "lib.ok.Widget::Widget", "class"),
            ("w2", "lib.no.Widget::Widget", "class"),
        ],
        "render": [
            ("r1", "lib.ok.R::R::render", "function"),
            ("r2", "lib.no.R::R::render", "function"),
        ],
    }
    given: list[object] = []

    class _Origins:
        def candidates(self, name: str, cands: list[tuple[str, str, str]]) -> list:
            return [c for c in cands if c[1].startswith("lib.ok.")]

    def type_origins(pf: ParsedFile, sites: object, name_table: object, present: object) -> object:
        given.append(present)
        return _Origins()

    lane = SimpleNamespace(
        SITE_RULES=rules, TYPE_SITE_KINDS=frozenset({"new"}), type_origins=type_origins
    )
    present = {"lib/ok/Widget.scala"}
    edges = bind_lane_sites(pf, lane, sites, table, present)
    # the type site binds the allowed candidate; the call site reads both and binds neither
    assert [(e.to_qualified_name, e.confidence) for e in edges] == [("lib.ok.Widget::Widget", 0.6)]
    assert given == [present]
    # a type the file declares binds in the file, whatever `candidates` keeps
    pf.symbols.append(_sym("src.A::Widget", "class", 1, 1))
    edges = bind_lane_sites(pf, lane, sites, table, present)
    assert [(e.to_qualified_name, e.confidence) for e in edges] == [("src.A::Widget", 1.0)]
    pf.symbols.pop()
    # a lane without `type_origins` keeps both candidates, so neither binds, and the path
    # set is not read
    plain = SimpleNamespace(SITE_RULES=rules, TYPE_SITE_KINDS=frozenset({"new"}))
    assert bind_lane_sites(pf, plain, sites, table, present) == []


_TYPES = """enum Status
{
    Draft,
}

record LineItem(string Sku);

class Invoice
{
    int x;

    void Total()
    {
    }
}
"""


def _units(pf: ParsedFile, **options: object) -> list[tuple[str, str, int, int]]:
    chunks = span_chunks(pf, 6000, unit_kinds=frozenset({"function"}), **options)  # type: ignore[arg-type]
    return [(c.kind, c.scope, c.start_line, c.end_line) for c in chunks]


def test_span_chunks_leaf_kind_without_units_is_a_unit() -> None:
    pf = _pf(
        _TYPES,
        _sym("src.A::Status", "enum", 1, 4),
        _sym("src.A::LineItem", "class", 6, 6),
        _sym("src.A::Invoice", "class", 8, 15),
        _sym("src.A::Invoice::Total", "function", 12, 14),
    )
    leaves = frozenset({"enum", "class"})
    assert _units(pf, leaf_kinds=leaves) == [
        ("function", "src.A::Status", 1, 4),
        ("function", "src.A::LineItem", 6, 6),
        ("other", "", 8, 10),
        ("function", "src.A::Invoice::Total", 12, 14),
        ("other", "", 15, 15),
    ]
    # without leaf kinds the types are lines between units, as a Ruby class is
    assert _units(pf) == [
        ("other", "", 1, 10),
        ("function", "src.A::Invoice::Total", 12, 14),
        ("other", "", 15, 15),
    ]


def test_span_chunks_type_holding_methods_is_not_a_leaf() -> None:
    pf = _pf(
        _TYPES,
        _sym("src.A::Invoice", "class", 8, 15),
        _sym("src.A::Invoice::Total", "function", 12, 14),
        _sym("src.A::Invoice::Kind", "enum", 10, 10),  # a nested leaf beside the method
    )
    units = [u for u in _units(pf, leaf_kinds=frozenset({"enum", "class"})) if u[0] == "function"]
    assert units == [
        ("function", "src.A::Invoice::Kind", 10, 10),
        ("function", "src.A::Invoice::Total", 12, 14),
    ]


def test_span_chunks_a_comment_closer_above_a_unit_reads_no_higher_than_the_unit_before() -> None:
    # a block comment opened on the last line of the unit before rides the next unit from
    # the line after it, as a `// */` line under any opener does
    src = "void A() { } /* the doc of B,\n   which runs on */\nvoid B() { }\n// */\nvoid C() { }\n"
    pf = _pf(
        src,
        _sym("src.A::A", "function", 1, 1),
        _sym("src.A::B", "function", 3, 3),
        _sym("src.A::C", "function", 5, 5),
    )
    assert _units(pf) == [
        ("function", "src.A::A", 1, 1),
        ("function", "src.A::B", 2, 3),
        ("function", "src.A::C", 4, 5),
    ]


def test_bodyless_unit_kind_is_not_a_unit() -> None:
    src = "interface IAudit\n{\n    void Audit();\n    void Log();\n}\n"
    pf = _pf(
        src,
        _sym("src.A::IAudit", "interface", 1, 5),
        _sym("src.A::IAudit::Audit", "function", 3, 3, has_body=False),
        _sym("src.A::IAudit::Log", "function", 4, 4, has_body=False),
    )
    assert _units(pf) == [("other", "", 1, 5)]
    # as a leaf kind the interface is the unit, its members listed in its chunk
    (chunk,) = span_chunks(
        pf, 6000, unit_kinds=frozenset({"function"}), leaf_kinds=frozenset({"interface"})
    )
    assert (chunk.kind, chunk.scope) == ("function", "src.A::IAudit")
    assert chunk.symbol_ids == [s.id for s in pf.symbols]


def test_an_oversize_unit_lists_each_member_once_in_the_first_piece_holding_its_line() -> None:
    # every piece carries the unit, and a member rides the first piece its line is in, so a
    # unit's pieces hold as many ids as it holds symbols: one member per line in IAudit, all
    # of them on the one line of IOne, which the chunker cuts mid-line
    audit_lines = "".join(f"    void M{i}();\n" for i in range(40))
    one_line = "interface IOne { " + " ".join(f"void N{i}();" for i in range(40)) + " }\n"
    audit = _sym("src.A::IAudit", "interface", 1, 43)
    one = _sym("src.A::IOne", "interface", 44, 44)

    def member(qn: str, line: int) -> Symbol:
        return _sym(qn, "function", line, line, has_body=False)

    units = [
        (audit, [member(f"src.A::IAudit::M{i}", 3 + i) for i in range(40)]),
        (one, [member(f"src.A::IOne::N{i}", 44) for i in range(40)]),
    ]
    members = [m for _, held in units for m in held]
    pf = _pf("interface IAudit\n{\n" + audit_lines + "}\n" + one_line, audit, one, *members)
    chunks = span_chunks(
        pf, 200, unit_kinds=frozenset({"function"}), leaf_kinds=frozenset({"interface"})
    )
    for unit, held in units:
        pieces = [c for c in chunks if c.scope == unit.qualified_name]
        assert len(pieces) > 1 and all(c.symbol_ids[0] == unit.id for c in pieces)
        assert [i for c in pieces for i in c.symbol_ids[1:]] == [m.id for m in held]
        for m in held:
            first = next(c for c in pieces if c.start_line <= m.start_line <= c.end_line)
            assert m.id in first.symbol_ids


def test_lane_modules_table_matches_LANE_UNIT_LANGS() -> None:
    for lang in sorted(LANE_UNIT_LANGS):
        lane = lane_module(lang)
        assert lane.__name__ == f"server.code.domain.extract.lang_{lang}", lang
        assert callable(lane.reference_sites) and lane.SITE_RULES and lane.CHUNK_OPTIONS, lang
    assert "csharp" in LANE_UNIT_LANGS
    with pytest.raises(KeyError):
        lane_module("python")
