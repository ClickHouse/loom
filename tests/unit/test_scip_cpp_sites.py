"""Caller ownership in C++ indexes without enclosing ranges."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.test_scip_to_delta_cli import _pb
from tests.unit.test_scip_to_delta_skip import _converter


def _edges(tmp_path: Path, src: str, encoding: int = 1, *, typed: bool = False):
    pb = _pb()
    index = pb.Index()
    doc = index.documents.add(relative_path="a.cpp", language="cpp", position_encoding=encoding)
    source = "int target() { return 1; }\n" + src + "\n"
    for row, line in enumerate(source.splitlines()):
        for m in re.finditer(r"\b(target|idle|real|save)\b", line):
            name = m[0]
            prefix = line[: m.start()]
            col = {
                0: len(prefix.encode()),
                1: len(prefix.encode()),
                2: len(prefix.encode("utf-16-le")) // 2,
                3: len(prefix),
            }[encoding]
            occ = doc.occurrences.add(
                symbol=f"cxx . . $ {name}(a81648bb8024aece).",
                symbol_roles=int(row == 0 or name != "target"),
            )
            if typed and row:
                occ.single_line_range.line = row
                occ.single_line_range.start_character = col
                occ.single_line_range.end_character = col + len(name)
            else:
                occ.range.extend([row, col, col + len(name)])
    (tmp_path / "a.cpp").write_text(source)
    path = tmp_path / "index.scip"
    path.write_bytes(index.SerializeToString())
    result = _converter().convert(str(path), None, [], "a" * 40, "", source_root=str(tmp_path))
    assert not result.get("skipped_files")
    return result["files"][0]["edges"]


def _calls(tmp_path: Path, src: str, encoding: int = 1, *, typed: bool = False):
    return [
        (e["from_qualified_name"], e["to_qualified_name"], e["line"])
        for e in _edges(tmp_path, src, encoding, typed=typed)
    ]


@pytest.mark.parametrize("encoding", [0, 1, 2, 3])
@pytest.mark.parametrize("typed", [False, True])
def test_invocation_offsets_match_original_utf8(tmp_path: Path, encoding: int, typed: bool) -> None:
    body = "int real() {\r\n  /* 🦊 */ return target() + target(target(\r\n  ));\n}"
    (edge,) = _edges(tmp_path, body, encoding, typed=typed)
    data = (tmp_path / "a.cpp").read_bytes()
    assert edge["line"] == 3
    assert [data[a:b] for a, b in edge["site_ranges"]] == [
        b"target()",
        b"target(target(\r\n  ))",
        b"target(\r\n  )",
    ]


def test_duplicate_recursive_occurrences_are_one_invocation(tmp_path: Path) -> None:
    pb = _pb()
    index = pb.Index()
    doc = index.documents.add(relative_path="a.cpp", language="cpp")
    source = b"void run(){ run(); }"
    for start, role in [(5, 1), (12, 0), (12, 0)]:
        occ = doc.occurrences.add(symbol="cxx . . $ run(a81648bb8024aece).", symbol_roles=role)
        occ.range.extend([0, start, start + 3])
    (tmp_path / "a.cpp").write_bytes(source)
    path = tmp_path / "index.scip"
    path.write_bytes(index.SerializeToString())
    result = _converter().convert(str(path), None, [], "a" * 40, "", source_root=str(tmp_path))
    (edge,) = result["files"][0]["edges"]
    assert edge["from_qualified_name"] == edge["to_qualified_name"] == "run"
    assert edge["site_ranges"] == [[12, 17]]


def test_call_range_requires_the_called_name() -> None:
    from scripts.scip_harness.scip_cpp_sites import CppSites

    line = "void fn() { foo::bar(); obj.run<int>(); other(); }"
    sites = CppSites([line], 1, [(1, 5, "fn", "")])
    for token, expected in [("bar", "foo::bar()"), ("run", "obj.run<int>()"), ("other", "other()")]:
        span = sites.invocation_range(1, line.index(token))
        assert span is not None and line[slice(*span)] == expected
    for token in ["foo", "obj", "int", "ther"]:
        assert sites.invocation_range(1, line.index(token)) is None


@pytest.mark.parametrize(
    "ranges",
    [[(3, 3)], [(4, 3)], [(0, 2**32)], [(-1, 4)], [(False, 1)], [(1, 4), (1, 4)], [(2, 4), (1, 4)]],
)
def test_delta_rejects_invalid_invocations(ranges) -> None:
    from pydantic import ValidationError

    from server.code.app.index.scip_delta import ScipEdge

    with pytest.raises(ValidationError):
        ScipEdge(from_qualified_name="run", to_qualified_name="target", line=1, site_ranges=ranges)


@pytest.mark.asyncio
async def test_delta_apply_merges_and_replaces_call_ranges() -> None:
    from server.code.app.index.scip_delta import ScipApplyStats, ScipFile, _diff_edges

    async def diff(groups, existing):
        file = ScipFile.model_validate(
            {
                "path": "a.cpp",
                "edges": [
                    dict(from_qualified_name="run", to_qualified_name="target", line=1, **group)
                    for group in groups
                ],
            }
        )
        rows, _kept, _at_commit = await _diff_edges(
            None, "org", "ns", "b" * 40, file, ScipApplyStats(), existing, []
        )
        return rows

    (row,) = await diff(
        [{"site_ranges": [[21, 29]]}, {}, {"site_ranges": [[11, 19], [21, 29]]}], []
    )
    assert row["site_ranges"] == [(11, 19), (21, 29)]
    assert row["tier"] == "scip"
    assert await diff([{"site_ranges": [[11, 19], [21, 29]]}], [row]) == []
    (moved,) = await diff([{"site_ranges": [[12, 20]]}], [row])
    assert moved["site_ranges"] == [(12, 20)]
    (legacy,) = await diff([{}], [moved])
    assert legacy["site_ranges"] == []
    (gone,) = await diff([], [moved])
    assert gone["tombstoned_at"] is not None
    assert gone["site_ranges"] == moved["site_ranges"]


@pytest.mark.parametrize("typed", [False, True])
def test_cpp_global_after_function(tmp_path: Path, typed: bool) -> None:
    assert _calls(
        tmp_path,
        "void idle() {}\nint x = target();\nint real() {\n return target();\n}",
        typed=typed,
    ) == [("real", "target", 5)]


@pytest.mark.parametrize("encoding", [0, 1, 2, 3])
def test_shared_line_after_non_ascii(tmp_path: Path, encoding: int) -> None:
    src = "/* 🦊 */ void idle() {} int x = target(); int real() { return target(); }"
    assert _calls(tmp_path, src, encoding) == [("real", "target", 2)]


@pytest.mark.parametrize(
    "src",
    [
        "void save() { auto p = &target; }",
        "void save() { auto f=[x=target]{}; }",
        "void save() { struct Local { int x=target(); }; }",
        "void save(bool ok) { auto f=ok ? target : nullptr; }",
        "void save() { using Value=decltype(target()); }",
        "void save() { auto n=sizeof(target()); }",
        "void save() { static_assert(noexcept(target()) == false); }",
        "void save() { auto p = target; }",
        "void save() { submit(target); }",
        "void save() { auto cb = [] { return target(); }; }",
        "void idle();\nint x=target();",
    ],
)
def test_cpp_non_calls_and_nested_scopes(tmp_path: Path, src: str) -> None:
    assert _calls(tmp_path, src) == []


def test_cpp_nested_and_direct_on_shared_line(tmp_path: Path) -> None:
    src = "void idle() {} int real() { auto f=[] {return 0;}; return submit(target()); }"
    assert _calls(tmp_path, src) == [("real", "target", 2)]


def test_cpp_lambda_capture_initializer_belongs_to_outer_function(tmp_path: Path) -> None:
    src = "void save() { auto f=[x=target()]{return target();}; }"
    assert _calls(tmp_path, src) == [("save", "target", 2)]


def test_cpp_utf8_replacement_character_is_valid_in_a_comment(tmp_path: Path) -> None:
    assert _calls(tmp_path, "void save(){ target(); /*\ufffd*/ }") == [("save", "target", 2)]


@pytest.mark.parametrize(
    "declaration, called",
    [
        ("auto p=&std::make_shared<Widget>", False),
        ("auto p=std::make_shared<Widget>()", True),
        ("auto p=std::make_shared<typename DB::Widget>()", True),
        ("auto p=std::make_shared<const typename DB::Widget>()", True),
        ("auto p=&std::make_shared<typename DB::Widget>", False),
        ("auto p=std::make_shared<Widget<int>>()", True),
        ("auto p=&std::make_shared<Widget<int>>", False),
        ("auto p=&std::template make_shared<Widget<int>>", False),
        ("auto p=std::template make_shared<Widget<int>>()", True),
        ("auto p=std::in_place_type<Widget<int>>", False),
        ("auto p=&std::in_place_type<Widget<int>>", False),
        ("auto p=std::make_shared<Widget<int>*>()", False),
        ("auto p=std::make_shared<Widget*>()", False),
        ("std::any p{std::in_place_type<Widget<int>>, 1}", True),
        ("auto p=[f=std::make_shared<Widget>]{}", False),
        ("std::shared_ptr<Widget> p(std::make_shared<Widget>())", True),
        ("std::shared_ptr<Widget> p(std::make_shared<Widget>(a))", True),
        ("std::any p(std::in_place_type<Widget>, a)", True),
    ],
)
def test_cpp_factory_use(tmp_path: Path, declaration: str, called: bool) -> None:
    from tests.unit.test_code_ctor_call_edges import _MS, _W, NS, _convert, _ctor_edges, _docs, _occ

    source = "void save(int a){ /*🦊*/ " + declaration + "; }"
    factory = "make_shared" if "make_shared" in source else "in_place_type"

    def at(token):
        col = source.encode().rindex(token.encode())
        return [0, col, col + len(token)]

    header, _ = _docs()
    use = NS(
        relative_path="use.cpp",
        symbols=[],
        occurrences=[
            _occ(at("save"), "cxx . . $ DB/save(b126dc7c1de90089).", 1),
            _occ(at(factory), _MS.replace("make_shared", factory)),
            _occ(at("Widget"), _W),
        ],
    )
    delta = _convert(tmp_path, use_cpp=source, docs=[header, use])
    assert bool(_ctor_edges(delta, "use.cpp")) == called


def test_cpp_missing_grammar_aborts_run(monkeypatch, tmp_path: Path) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "scip_cpp_sites", None)
    with pytest.raises(SystemExit, match="tree-sitter-cpp"):
        _calls(tmp_path, "void save(){target();}")


def test_cpp_misaligned_reference_marks_file_stale(tmp_path: Path) -> None:
    _calls(tmp_path, "void save(){target();}")
    (tmp_path / "a.cpp").write_text("int target() { return 1; }\nvoid save()")
    result = _converter().convert(
        str(tmp_path / "index.scip"), None, [], "a" * 40, "", source_root=str(tmp_path)
    )
    assert result["skipped_files"] == ["a.cpp"]
    assert result["files"] == []


@pytest.mark.parametrize(
    "src,token",
    [
        ("v.emplace<Widget>(1);", "Widget"),
        ("std::any p(std::in_place_type<Widget>,1);", "Widget"),
        ("auto p=std::make_shared\n<Widget>(1);", "make_shared"),
    ],
)
def test_compiler_factory_shapes(src: str, token: str) -> None:
    from scripts.scip_harness.scip_cpp_sites import CppSites

    text = "void save(){" + src + "}"
    col = text.index(token) + len(token) - 1
    sites = CppSites(text.splitlines(), 0, [(1, 5, "save", "")])
    assert sites.caller(1, col, factory=True) == ("save", "")


def test_assignment_overload_is_a_call() -> None:
    from scripts.scip_harness.scip_cpp_sites import CppSites

    text = "void assign(){ Obj lhs,rhs; lhs = rhs; }"
    sites = CppSites([text], 0, [(1, 5, "assign", "")])
    assert sites.caller(1, text.index("=")) == ("assign", "")
    assert sites.caller(1, text.rindex("rhs")) is None


@pytest.mark.parametrize("site", ["z()", "&z"])
def test_overloaded_punctuation_is_not_a_value(site: str) -> None:
    from scripts.scip_harness.scip_cpp_sites import CppSites

    text = f"void invoke(){{ Fun z; {site}; }}"
    sites = CppSites([text], 0, [(1, 5, "invoke", "")])
    assert sites.caller(1, text.index(site) + int(site == "z()")) == ("invoke", "")


def test_operator_address_is_a_value():
    from scripts.scip_harness.scip_cpp_sites import CppSites

    text = "void save(){auto p = &Fun::operator();}"
    sites = CppSites([text], 0, [(1, 5, "save", "")])
    assert sites.caller(1, text.index("operator")) is None


def test_call_in_a_conditional_still_belongs_to_its_function(tmp_path: Path):
    assert _calls(tmp_path, "int real(bool b){return b ? target() : 2;}") == [("real", "target", 2)]


def test_a_reference_cannot_start_inside_a_utf8_character():
    from scripts.scip_harness.scip_cpp_sites import CppSites

    sites = CppSites(["/*🦊*/"], 1, [])
    for col in (3, 4, 5):
        with pytest.raises(ValueError, match="index position"):
            sites.caller(1, col)


def test_template_constructor_keeps_its_compiler_identity(tmp_path: Path):
    pb = _pb()
    index = pb.Index()
    doc = index.documents.add(relative_path="a.cpp", language="cpp", position_encoding=1)
    source = [
        "template<class T> struct Widget{ Widget(int v=0) {} };",
        "void real(){auto p=sample::make_shared<Widget<int>>();}",
        "void save(){auto p=&sample::make_shared<Widget<int>>;}",
        "template<class T> struct Outer{Outer(){} struct Inner{Inner(){}};};",
        "void nested(){auto p=sample::make_shared<Outer<int>::Inner>();}",
        "void missing(){auto p=sample::make_shared<Outer<int>::Inner>();}",
        "struct Plain{struct Item{Item(){}};};",
        "void qualified(){auto p=sample::make_shared<Plain::Item>();}",
    ]

    def occurrence(line, name, descriptor, definition=False):
        col = source[line].rindex(name)
        occ = doc.occurrences.add(symbol=f"cxx . . $ {descriptor}", symbol_roles=int(definition))
        occ.range.extend([line, col, col + len(name)])

    occurrence(0, "Widget", "Widget#`Widget<T>`(d4f767463ce0a6b3).", True)
    occurrence(3, "Outer", "Outer#`Outer<T>`(aaa67891).", True)
    occurrence(3, "Inner", "Outer#Inner#Inner(aaa67892).", True)
    for line, name in [(4, "nested"), (5, "missing")]:
        occurrence(line, name, name + "(49f6e7a06ebc5aa8).", True)
        occurrence(line, "Outer", "Outer#")
        occurrence(line, "make_shared", "sample/make_shared(7b6d47e17887cd24).")
    occurrence(4, "Inner", "Outer#Inner#")
    occurrence(6, "Item", "Plain#Item#Item(aaa67893).", True)
    occurrence(7, "qualified", "qualified(49f6e7a06ebc5aa8).", True)
    occurrence(7, "Plain", "Plain#")
    occurrence(7, "Item", "Plain#Item#")
    occurrence(7, "make_shared", "sample/make_shared(7b6d47e17887cd24).")
    for line, name in [(1, "real"), (2, "save")]:
        occurrence(line, name, name + "(49f6e7a06ebc5aa8).", True)
        occurrence(line, "Widget", "Widget#")
        occurrence(line, "make_shared", "sample/make_shared(7b6d47e17887cd24).")
    (tmp_path / "a.cpp").write_text("\n".join(source) + "\n")
    path = tmp_path / "index.scip"
    path.write_bytes(index.SerializeToString())
    result = _converter().convert(str(path), None, [], "a" * 40, "", source_root=str(tmp_path))
    edges = result["files"][0]["edges"]
    assert [
        (e["from_qualified_name"], e["to_qualified_name"], e["to_signature"])
        for e in edges
        if "Widget" in e["to_qualified_name"]
    ] == [("real", "Widget::Widget<T>", "(scip:d4f767463ce0a6b3)")]
    assert [
        (e["from_qualified_name"], e["to_qualified_name"])
        for e in edges
        if "Outer" in e["to_qualified_name"]
    ] == [("nested", "Outer::Inner::Inner")]
    assert [e["to_qualified_name"] for e in edges if "Plain" in e["to_qualified_name"]] == [
        "Plain::Item::Item"
    ]
    assert result["stats"]["factory_ctor_edges"] == 3


@pytest.mark.parametrize(
    "spelling",
    ["typename Outer<T>::template Inner<U>", "typename /* type */ DB::template Inner<int>"],
)
def test_dependent_factory_type_uses_the_terminal_identifier(spelling: str):
    from scripts.scip_harness.scip_cpp_sites import CppSites

    source = f"void save(){{auto p=make_shared<{spelling}>();}}"
    sites = CppSites([source], 1, [(1, 5, "save", "")])
    assert sites.factory_type(1, source.index("make_shared")) == (1, source.index("Inner"))


@pytest.mark.asyncio
@pytest.mark.parametrize("ranges", [[], [(11, 19)]])
async def test_compiler_confidence_follows_the_overload_set_at_the_same_site(ranges) -> None:
    from server.code.app.index.scip_delta import ScipApplyStats, ScipEdge, ScipFile, _diff_edges
    from server.core.numbers import float32

    async def diff(confidence, existing):
        edge = ScipEdge(
            from_qualified_name="make",
            to_qualified_name="Widget",
            line=1,
            confidence=confidence,
            site_ranges=ranges,
        )
        rows, _kept, _at_commit = await _diff_edges(
            None,
            "org",
            "ns",
            "b" * 40,
            ScipFile(path="a.cpp", edges=[edge]),
            ScipApplyStats(),
            existing,
            [],
        )
        return rows

    (exact,) = await diff(1.0, [])
    (ambiguous,) = await diff(0.8, [exact])
    assert ambiguous["confidence"] == 0.8
    assert ambiguous["site_ranges"] == ranges
    stored = {**ambiguous, "confidence": float32(0.8)}
    assert await diff(0.8, [stored]) == []
    (exact_again,) = await diff(1.0, [stored])
    assert exact_again["confidence"] == 1.0
