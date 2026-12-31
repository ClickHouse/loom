"""A compiler reference becomes a call only at an invocation inside the bound body."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scripts.scip_harness import scip_to_delta as converter
from server.code.domain.extract.lang_python import parse_python

pb = converter._ensure_scip_pb2()
_HEAD = {
    "py": "scip-python python demo 1 main/",
    "ts": "scip-typescript npm demo 1 `main.ts`/",
    "tsx": "scip-typescript npm demo 1 `main.tsx`/",
    "js": "scip-typescript npm demo 1 `main.js`/",
    "go": "scip-go gomod demo 1 demo/",
    "java": "scip-java maven demo 1 Main#",
    "kt": "scip-java maven demo 1 Main#",
    "scala": "scip maven demo 1 Main#",
}


def _index(root: Path, ext: str, source: str, encoding: int = 0):
    """The pinned Go producer counts bytes, Python and TS count UTF-16 units."""
    (root / "package.json").write_text('{"name":"demo","version":"1"}')
    (root / "go.mod").write_text("module demo\n")
    path = "main." + ext
    (root / path).write_bytes(source.encode())
    idx = pb.Index()
    doc = idx.documents.add(relative_path=path, position_encoding=encoding)
    units = encoding or (1 if ext == "go" else 2)
    seen = set()
    for m in re.finditer(r"\b(target|run|next)\b", source):
        token = m[0]
        prefix = source[: m.start()]
        before = prefix.rsplit("\n", 1)[-1]
        col = {1: len(before.encode()), 2: len(before.encode("utf-16-le")) // 2, 3: len(before)}[
            units
        ]
        row = prefix.count("\n")
        occ = doc.occurrences.add(
            symbol=_HEAD[ext] + token + "().", range=[row, col, col + len(token)]
        )
        if token not in seen:
            seen.add(token)
            occ.symbol_roles = pb.SymbolRole.Definition
    return idx


def _delta(root: Path, idx):
    path = root / "index.scip"
    path.write_bytes(idx.SerializeToString())
    return converter.convert(str(path), None, [], "a" * 40, "", source_root=str(root))


def _entry(root: Path, idx):
    (entry,) = _delta(root, idx)["files"]
    return entry


def _sites(entry: dict, source: str, field: str = "edges") -> list[tuple[str, str, int, list[str]]]:
    def name(q: str) -> str:
        return q.split("::")[-1].split(".")[-1]

    return [
        (
            name(e["from_qualified_name"]),
            name(e["to_qualified_name"]),
            e["line"],
            [source.encode()[a:b].decode() for a, b in e.get("site_ranges", [])],
        )
        for e in entry.get(field, [])
        if e["edge_kind"] == "calls"
    ]


_BODIES = {
    "py": "def target(): pass\ndef run():\n    use(target); use(lambda: target())\n    ",
    "ts": "function target() {}\nfunction run() {\n    use(target); use(() => target());\n    ",
    "js": "function target() {}\nfunction run() {\n    use(target); use(() => target());\n    ",
    "go": "package main\nfunc target() {}\nfunc run() { use(target); use(func(){target()})\n    ",
    "java": "class Main { void target() {}\nvoid run() {\n    use(this::target); use(() -> target());\n    ",
    "kt": "class Main { fun target() {}\nfun run() {\n    use(::target); use { target() }\n    ",
    "scala": "object Main { def target() = {}\ndef run() = {\n    use(target _); use(() => target());\n    ",
}


@pytest.mark.parametrize("ext", sorted(_BODIES))
def test_direct_recursive_and_repeated_calls_exclude_values_and_closures(tmp_path: Path, ext: str):
    body = _BODIES[ext] + 'log("🚀"); target(); target(); run();\n'
    if ext != "py":
        body += "}\n"
    if ext in {"java", "kt", "scala"}:
        body += "}\n"
    source = body.replace("\n", "\r\n")
    idx = _index(tmp_path, ext, source, 2 if ext in {"java", "kt", "scala"} else 0)
    doc = idx.documents[0]
    # Compiler order cannot change the owner or count the same occurrence twice.
    doc.occurrences.add().CopyFrom(doc.occurrences[-2])
    doc.occurrences.reverse()
    entry = _entry(tmp_path, idx)
    assert sorted(_sites(entry, source)) == [
        ("run", "run", 4, ["run()"]),
        ("run", "target", 4, ["target()", "target()"]),
    ]
    edge = next(e for e in entry["edges"] if e["to_qualified_name"].endswith("target"))
    assert [a for a, _ in edge["site_ranges"]] == [
        m.start() for m in re.finditer(rb"target\(\)", source.encode())
    ][-2:]


@pytest.mark.parametrize("encoding", [1, 2, 3])
def test_callable_child_and_typed_enclosing_span(tmp_path: Path, encoding: int):
    source = (
        "def target(): pass\r\ndef run():\r\n"
        '    log("🚀"); (obj.target)(); target.attr(); dispatch(target)\r\n'
        "    target()\r\n"
    )
    idx = _index(tmp_path, "py", source, encoding)
    occ = idx.documents[0].occurrences[1]
    occ.enclosing_range.extend([1, 0, 3, 12])
    span = occ.multi_line_enclosing_range
    span.start_line, span.end_line, span.end_character = 1, 3, 6
    assert _sites(_entry(tmp_path, idx), source) == [("run", "target", 3, ["(obj.target)()"])]


@pytest.mark.parametrize(
    ("position", "span"),
    [
        ([], (0, 0)),
        ([5, 3, 8], (6, 6)),
        ([5, 0, 5, 0], (6, 6)),
        ([5, 3, 6, 0], (6, 6)),
        ([5, 3, 8, 0], (6, 8)),
        ([5, 3, 8, 1], (6, 9)),
    ],
)
def test_span_covers_only_lines_inside_the_range(position, span):
    assert converter._span_of(position) == span


@pytest.mark.parametrize("typed", [False, True])
def test_definition_ending_at_next_line_start_agrees_with_parser(tmp_path: Path, typed: bool):
    source = "def run():\n    pass\n"
    idx = _index(tmp_path, "py", source)
    occ = idx.documents[0].occurrences[0]
    if typed:
        occ.multi_line_enclosing_range.end_line = 2
    else:
        occ.enclosing_range.extend([0, 0, 2, 0])
    (row,) = _entry(tmp_path, idx)["symbols"]
    (parsed,) = parse_python("main.py", source.encode()).symbols
    assert row["qualified_name"] == parsed.qualified_name
    assert (row["line_start"], row["line_end"]) == (parsed.start_line, parsed.end_line) == (1, 2)


def test_same_line_arrows_exclude_global_and_unindexed_bodies(tmp_path: Path):
    source = (
        "function target() {}\n"
        "const run = () => target(); const next = () => { target(); }; target();\n"
        "function other() { target(); }\n"
    )
    idx = _index(tmp_path, "ts", source)
    for occ in idx.documents[0].occurrences[1:]:
        if occ.symbol_roles:
            occ.symbol = occ.symbol.replace("().", ".")
            occ.enclosing_range.extend([1, 0, len(source.splitlines()[1])])
    assert _sites(_entry(tmp_path, idx), source) == [
        ("run", "target", 2, ["target()"]),
        ("next", "target", 2, ["target()"]),
    ]


def test_held_terms_keep_invocations_and_type_queries_separate(tmp_path: Path):
    source = (
        "function run() {\n"
        "    use(target); target(); target();\n"
        "    type T = typeof ns.target;\n"
        "    return <target onClick={target} />;\n"
        "}\n"
    )
    idx = _index(tmp_path, "tsx", source)
    doc = idx.documents[0]
    doc.occurrences[0].enclosing_range.extend([0, 0, 4, 1])
    for occ in doc.occurrences[1:]:
        occ.symbol = "scip-typescript npm demo 1 `other.ts`/target."
        occ.symbol_roles = 0
    entry = _entry(tmp_path, idx)
    assert _sites(entry, source, "held_edges") == [("run", "target", 2, ["target()", "target()"])]
    assert [(e["edge_kind"], e["line"]) for e in entry["held_edges"]] == [
        ("calls", 2),
        ("uses_type", 3),
    ]


def test_missing_mismatched_and_embedded_source(tmp_path: Path):
    source = "def target(): pass\ndef run(): target()\n"
    idx = _index(tmp_path, "py", source)
    doc = idx.documents[0]
    doc.occurrences[1].enclosing_range.extend([1, 0, 19])
    path = tmp_path / doc.relative_path
    path.unlink()
    unavailable = _delta(tmp_path, idx)
    assert unavailable["files"] == []
    assert unavailable["skipped_files"] == ["main.py"]
    assert unavailable["delta_version"] == 2
    assert unavailable["stats"]["documents_without_source"] == 1
    assert unavailable["stats"]["unmapped_references"] == 1
    assert unavailable["stats"]["skipped_failed"] == 1
    doc.text = source
    assert _sites(_entry(tmp_path, idx), source) == [("run", "target", 2, ["target()"])]
    path.write_text(source.replace("target()", "change()"))
    assert _delta(tmp_path, idx)["skipped_files"] == ["main.py"]


@pytest.mark.parametrize("ext", sorted(_BODIES))
def test_missing_checkout_skips_only_files_with_an_edge_to_bind(tmp_path: Path, ext: str) -> None:
    idx = _index(tmp_path, ext, _BODIES[ext] + "target()")
    idx.metadata.project_root = tmp_path.as_uri()
    doc = idx.documents[0]
    (tmp_path / doc.relative_path).unlink()
    # Declaration and module-level reference files need no callable owner lookup.
    declarations = idx.documents.add(relative_path="api." + ext)
    declarations.occurrences.add(
        symbol=_HEAD[ext] + "exported().", symbol_roles=pb.SymbolRole.Definition, range=[0, 0, 8]
    )
    references = idx.documents.add(relative_path="values." + ext)
    references.occurrences.add().CopyFrom(doc.occurrences[-1])
    path = tmp_path / "index.scip"
    path.write_bytes(idx.SerializeToString())
    version = 3 if ext in {"java", "kt", "scala"} else 1
    delta = converter.convert(
        str(path), None, [], "a" * 40, "", path_prefix="pkg", delta_version=version
    )
    assert delta["skipped_files"] == ["pkg/main." + ext]
    assert delta["delta_version"] == max(version, 2)
    assert [f["path"] for f in delta["files"]] == ["pkg/api." + ext, "pkg/values." + ext]
    assert delta["files"][0]["symbols"]
    window = converter.convert(
        str(path), {"api." + ext}, [], "b" * 40, "a" * 40, delta_version=version
    )
    assert window["skipped_files"] == []
    assert window["delta_version"] == version
    with pytest.raises(ValueError, match="missing source"):
        converter.convert(str(path), None, [], "a" * 40, "", stop_on_failed_document=True)


def test_typescript_workspace_definitions_require_a_package_mapping(tmp_path: Path) -> None:
    source = "function target() {}\nfunction run() { target() }\n"
    idx = _index(tmp_path, "ts", source)
    complete = _entry(tmp_path, idx)
    assert len(complete["symbols"]) == 2
    assert _sites(complete, source) == [("run", "target", 2, ["target()"])]
    path = tmp_path / "index.scip"
    missing_root = converter.convert(str(path), None, [], "a" * 40, "")
    assert missing_root["skipped_files"] == ["main.ts"]
    assert missing_root["files"] == []
    manifest = tmp_path / "package.json"
    manifest.unlink()
    missing_package = _delta(tmp_path, idx)
    assert missing_package["skipped_files"] == ["main.ts"]
    assert missing_package["files"] == []
    manifest.write_text('{"name":"demo"}')
    assert _entry(tmp_path, idx) == complete


def test_typescript_external_references_do_not_require_a_workspace_definition(
    tmp_path: Path,
) -> None:
    idx = _index(tmp_path, "ts", "function run() { external() }\n")
    external = "scip-typescript npm dep 1 `index.ts`/external()."
    idx.documents[0].occurrences.add(symbol=external, range=[0, 17, 25])
    dep = idx.documents.add(relative_path="node_modules/dep/index.ts")
    dep.occurrences.add(symbol=external, range=[0, 9, 17], symbol_roles=pb.SymbolRole.Definition)
    delta = _delta(tmp_path, idx)
    assert delta["skipped_files"] == []
    (entry,) = delta["files"]
    assert [s["name"] for s in entry["symbols"]] == ["run"]
    assert entry["edges"] == []


def test_typescript_arrow_kinds_recover_from_embedded_source(tmp_path: Path) -> None:
    source = "export const target = () => {};\nexport const run = () => target();\n"
    idx = _index(tmp_path, "ts", source)
    doc = idx.documents[0]
    for occ in doc.occurrences:
        occ.symbol = occ.symbol.replace("().", ".")
    complete = _entry(tmp_path, idx)
    assert [s["kind"] for s in complete["symbols"]] == ["function", "function"]
    assert _sites(complete, source) == [("run", "target", 2, ["target()"])]
    (tmp_path / "main.ts").unlink()
    missing = _delta(tmp_path, idx)
    assert missing["files"] == []
    assert missing["skipped_files"] == ["main.ts"]
    doc.text = source
    assert _entry(tmp_path, idx) == complete


def test_explicit_source_free_conversion_keeps_symbol_rows(tmp_path: Path) -> None:
    idx = _index(tmp_path, "py", "def target(): pass\ndef run(): target()\n")
    path = tmp_path / "index.scip"
    path.write_bytes(idx.SerializeToString())
    assert converter.convert(str(path), None, [], "a" * 40, "")["skipped_files"] == ["main.py"]
    idx.metadata.project_root = tmp_path.as_uri()
    path.write_bytes(idx.SerializeToString())
    delta = converter.convert(str(path), None, [], "a" * 40, "", source_root="")
    assert delta["delta_version"] == 1
    assert delta["skipped_files"] == []
    (entry,) = delta["files"]
    assert [s["name"] for s in entry["symbols"]] == ["target", "run"]
    assert entry["edges"] == []


def test_unaligned_embedded_source_skips_binding_even_without_a_checkout(tmp_path: Path) -> None:
    source = "def target(): pass\ndef run(): target()\n"
    idx = _index(tmp_path, "py", source)
    idx.documents[0].text = "# comment\r" + source
    (tmp_path / "main.py").unlink()
    delta = _delta(tmp_path, idx)
    assert delta["files"] == []
    assert delta["skipped_files"] == ["main.py"]
    assert delta["stats"]["documents_without_source"] == 0
    assert delta["stats"]["unmapped_references"] == 1


def test_conflicting_bindings_and_inexact_token_ends_emit_no_call(tmp_path: Path):
    source = "def target(): pass\ndef run(): target(); target(); target()\n"
    idx = _index(tmp_path, "py", source)
    doc = idx.documents[0]
    doc.occurrences[1].enclosing_range.extend([1, 0, len(source.splitlines()[1])])
    doc.occurrences[2].range[-1] += 1
    doc.occurrences[3].range[-1] -= 1
    conflict = doc.occurrences.add()
    conflict.CopyFrom(doc.occurrences[-2])
    conflict.symbol = "scip-python python dep 2 other/target()."
    result = _delta(tmp_path, idx)
    assert result["files"][0]["edges"] == []
    assert result["stats"]["binding_conflicts"] == 1
    assert result["stats"]["unmapped_references"] == 2


def test_shadowed_and_nested_python_calls_keep_the_compiler_identity(tmp_path: Path):
    source = (
        "def target(): pass\n"
        "def run(value=target()):\n"
        "    def next(): target()\n"
        "    use(target)\n"
        "    target()\n"
        "    return next()\n"
    )
    idx = _index(tmp_path, "py", source)
    doc = idx.documents[0]
    doc.occurrences[6].symbol = "local 1"
    assert _sites(_entry(tmp_path, idx), source) == [
        ("next", "target", 3, ["target()"]),
        ("run", "next", 6, ["next()"]),
    ]


def test_go_interface_dispatch_only_calls_the_selected_method(tmp_path: Path):
    source = (
        "package main\n"
        "type Worker interface { target() }\n"
        "func run(w Worker) { use(w.target); w.target() }\n"
    )
    idx = _index(tmp_path, "go", source)
    doc = idx.documents[0]
    symbol = _HEAD["go"] + "Worker#target."
    doc.symbols.add(symbol=symbol, kind=pb.SymbolInformation.Kind.MethodSpecification)
    for occ in doc.occurrences:
        if occ.symbol.endswith("target()."):
            occ.symbol = symbol
    assert _sites(_entry(tmp_path, idx), source) == [("run", "target", 3, ["w.target()"])]


def test_java_constructor_owns_the_calls_in_its_body(tmp_path: Path):
    source = "class Main { void target() {} Main() { target(); } }\n"
    idx = _index(tmp_path, "java", source)
    start = source.index("Main()")
    idx.documents[0].occurrences.add(
        symbol=_HEAD["java"] + "`<init>`().",
        range=[0, start, start + 4],
        symbol_roles=pb.SymbolRole.Definition,
    )
    assert _sites(_entry(tmp_path, idx), source) == [("Main", "target", 1, ["target()"])]


@pytest.mark.parametrize(
    ("ext", "source", "calls"),
    [
        (
            "java",
            "package pkg; class target<T> { target() {} static void run() { "
            "new target<String>(); new pkg.target<>(); new Other<target>(); } }",
            ["new target<String>()", "new pkg.target<>()"],
        ),
        (
            "scala",
            "object Main { def target[T]() = {}; def run() = { "
            "target[Int](); this.target[Int](); use(target[Int] _); other[target]() } }",
            ["target[Int]()", "this.target[Int]()"],
        ),
        (
            "ts",
            "function target<T>() {} function run() { "
            "(target<string>)(); use(target<string>); new Other<target>(); }",
            ["(target<string>)()"],
        ),
        (
            "go",
            "package main\nfunc target[A, B any](a A) {}\nfunc run() { "
            "target[int, string](1); use(target[int, string]); other[target](1) }",
            ["target[int, string](1)"],
        ),
    ],
)
def test_generic_calls_exclude_type_arguments_and_values(
    tmp_path: Path, ext: str, source: str, calls: list[str]
):
    idx = _index(tmp_path, ext, source)
    if ext == "java":
        occurrences = idx.documents[0].occurrences
        occurrences[0].symbol = "scip-java maven demo 1 pkg/target#"
        occurrences[1].symbol_roles = pb.SymbolRole.Definition
        for occ in occurrences[1:]:
            occ.symbol = occ.symbol.replace("Main#target().", "pkg/target#`<init>`().")
    assert _sites(_entry(tmp_path, idx), source) == [
        ("run", "target", source.count("\n") + 1, calls)
    ]


def test_scala_placeholder_functions_do_not_belong_to_the_outer_method(tmp_path: Path):
    source = (
        "object Main {\n"
        "  def target(i: Int = 1) = i\n"
        "  def next(f: Int => Int) = f(1)\n"
        "  def run() = {\n"
        "    Seq(1).map(target(_)); Seq(this).map(_.target())\n"
        "    val callback: Int => Int = target(_); target(1)\n"
        "    next(target(_: Int)); val _ = target()\n"
        "    Seq(this).map(_.target(target())); Seq(1).map(_ + target())\n"
        "  }\n}\n"
    )
    idx = _index(tmp_path, "scala", source)
    assert _sites(_entry(tmp_path, idx), source) == [
        ("run", "target", 6, ["target(1)"]),
        ("run", "next", 7, ["next(target(_: Int))"]),
        ("run", "target", 7, ["target()"]),
    ]


def test_scala_partial_functions_exclude_calls_but_match_and_catch_keep_them(tmp_path: Path):
    source = (
        "object Main:\n"
        "  def target() = 1\n"
        "  def run() =\n"
        "    Seq(1).map { case _ => target() }\n"
        "    Seq(1).collect { case i if i > 0 => target() }\n"
        "    Seq(1).map:\n"
        "      case _ => target()\n"
        "    1 match { case _ => target() }\n"
        "    try work() catch\n"
        "      case _ => target()\n"
    )
    idx = _index(tmp_path, "scala", source)
    assert _sites(_entry(tmp_path, idx), source) == [
        ("run", "target", 8, ["target()"]),
        ("run", "target", 10, ["target()"]),
    ]


def test_syntax_only_occurrences_before_the_first_global_symbol(tmp_path: Path):
    source = "def target(): pass\ndef run(): target()\n"
    idx = _index(tmp_path, "py", source)
    doc = idx.documents.add(relative_path="syntax.py", text="# comment\nx = 1\n")
    doc.occurrences.add(range=[0, 0, 9], syntax_kind=pb.SyntaxKind.Comment)
    doc.occurrences.add(symbol="local 0", range=[1, 0, 1])
    idx.documents.reverse()
    entry = next(e for e in _delta(tmp_path, idx)["files"] if e["path"] == "main.py")
    assert _sites(entry, source) == [("run", "target", 2, ["target()"])]


def test_no_offset_inside_an_encoded_character():
    from scripts.scip_harness.scip_sites import Sites

    for encoding, width in [(1, 4), (2, 2)]:
        sites = Sites(["🚀target()"], "python", encoding)
        assert sites.span([0, 1, width + 6]) is None
        assert sites.span([0, 0, 1]) is None
        assert sites.span([0, width, width + 6]) == (4, 10)
        assert sites.span([0, width, width + 9]) is None


def test_wrapper_name_alone_cannot_claim_a_callback(tmp_path: Path):
    source = (
        "function target() {}\n"
        "const run = memo(() => target());\n"
        "const next = registry.memo(() => target());\n"
    )
    idx = _index(tmp_path, "ts", source)
    for occ in idx.documents[0].occurrences[1:]:
        if occ.symbol_roles:
            occ.symbol = occ.symbol.replace("().", ".")
            if occ.range[0] == 1:
                line = source.splitlines()[1]
                occ.enclosing_range.extend([1, line.index("() =>"), line.rindex(")")])
    assert _sites(_entry(tmp_path, idx), source) == [("run", "target", 2, ["target()"])]
