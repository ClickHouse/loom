"""The maven-scheme branch of the delta converter: scip-java's `semanticdb
maven` symbols and the Scala converter's `scip maven` symbols resolve to
qualified names spelled like the fast tier's Java lane (the document's path
dotted, extension dropped, then the type/member chain), signatures are the
descriptor chain on rows and edge endpoints alike (the full symbol string
rides in scip_symbol), definitions keep their own module's scope while a
cross-spelling reference falls back to the chain's first definer, and only
chains the index itself defines become edges."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts/scip_harness/scip_to_delta.py"
_SPEC = importlib.util.spec_from_file_location("scip_jvm_test_converter", _PATH)
assert _SPEC and _SPEC.loader
c = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = c
_SPEC.loader.exec_module(c)

pb = c._ensure_scip_pb2()

_JAVA = "semanticdb maven maven/com.example/demo 1.0 "  # scip-java's scheme
_SCALA = "scip maven com.example:mini 0.1.0 "  # the SemanticDB converter's scheme

# the definitions the prepass found: descriptor chain → (qualified name, kind),
# each scoped by the document that defines it — either producer's spelling of
# a chain resolves to one entry
_DEFS = {
    "example/App#": ("src.main.java.example.App::App", "class"),
    "example/App#main().": ("src.main.java.example.App::App.main", "function"),
    # a constructor is named for its class — the fast tier's Java lane names
    # constructor_declaration by the class, and the tiers fold by qualified name
    "example/App#`<init>`().": ("src.main.java.example.App::App.App", "function"),
    "example/Greeter#greet().": (
        "src.main.java.example.Greeter::Greeter.greet",
        "function",
    ),
    "example/Greeter#prefix.": ("src.main.java.example.Greeter::Greeter.prefix", "field"),
    "example/Greeter#greet(+2).": (
        "src.main.java.example.Greeter::Greeter.greet",
        "function",
    ),
    "example/User#greet().": ("src.main.scala.example.User::User.greet", "function"),
}


@pytest.fixture
def jvm_map():
    # the exact map carries the same entries keyed by a full symbol string
    # for one spelling of each chain
    c._JVM = dict(_DEFS)
    c._JVM_DEFS = {_JAVA + k: v for k, v in _DEFS.items()}
    yield c._JVM
    c._JVM = None
    c._JVM_DEFS = None


@pytest.mark.parametrize(
    ("symbol", "want"),
    [
        (
            _JAVA + "example/App#",
            ("src.main.java.example.App::App", "class", "example/App#"),
        ),
        (
            _JAVA + "example/App#main().",
            ("src.main.java.example.App::App.main", "function", "example/App#main()."),
        ),
        (
            _JAVA + "example/App#`<init>`().",
            (
                "src.main.java.example.App::App.App",
                "function",
                "example/App#`<init>`().",
            ),
        ),
        (
            _JAVA + "example/Greeter#greet().",
            (
                "src.main.java.example.Greeter::Greeter.greet",
                "function",
                "example/Greeter#greet().",
            ),
        ),
        (
            _JAVA + "example/Greeter#greet(+2).",
            (
                "src.main.java.example.Greeter::Greeter.greet",
                "function",
                "example/Greeter#greet(+2).",
            ),
        ),
        (
            _JAVA + "example/Greeter#prefix.",
            (
                "src.main.java.example.Greeter::Greeter.prefix",
                "field",
                "example/Greeter#prefix.",
            ),
        ),
        (
            _SCALA + "example/User#greet().",
            (
                "src.main.scala.example.User::User.greet",
                "function",
                "example/User#greet().",
            ),
        ),
    ],
)
def test_definitions_resolve_to_the_fast_tier_spelling(jvm_map, symbol, want):
    assert c._parse_symbol(symbol) == want


@pytest.mark.parametrize(
    "symbol",
    [
        _JAVA + "example/Greeter#greet().(name)",  # a parameter's own definition
        _JAVA + "example/AttributeMap#[A]",  # a type parameter
        _JAVA + "java/io/PrintStream#println(+8).",  # a JDK target: defined nowhere here
        _JAVA + "java/util/Arrays#",  # same, a type
        "semanticdb maven . . example/",  # an unbound package chain
        "semanticdb maven . . java/util/",  # ditto, from an import
        "local 0",  # scip-java's local spelling
        "local0",  # the Scala converter's
    ],
)
def test_skipworthy_symbols_resolve_to_none(jvm_map, symbol):
    assert c._parse_symbol(symbol) is None


def test_a_maven_symbol_without_a_definition_map_is_none():
    c._JVM = None
    assert c._parse_symbol(_JAVA + "example/App#") is None


def _occ(symbol: str, line: int, start: int, end: int, roles: int):
    o = pb.Occurrence()
    o.symbol = symbol
    o.symbol_roles = roles
    o.range.extend([line, start, end])
    return o


def _document(rel: str, occurrences, symbols=()):
    d = pb.Document()
    d.relative_path = rel
    d.occurrences.extend(occurrences)
    for symbol, kind in symbols:
        si = d.symbols.add()
        si.symbol = symbol
        si.kind = kind
    return d


def _index(*documents) -> bytes:
    index = pb.Index()
    index.documents.extend(documents)
    return index.SerializeToString()


app = [
    _occ(_JAVA + "example/", 0, 8, 15, 0),
    _occ(_JAVA + "example/App#", 4, 13, 16, 1),
    _occ(_JAVA + "example/App#`<init>`().", 4, 13, 16, 1),
    _occ(_JAVA + "example/App#main().", 6, 23, 27, 1),
    _occ(_JAVA + "example/Greeter#", 7, 8, 15, 0),
    _occ(_JAVA + "example/Greeter#greet().", 8, 29, 34, 0),
    _occ("semanticdb maven jdk 17 java/lang/System#", 9, 8, 14, 0),
    _occ("semanticdb maven jdk 17 java/io/PrintStream#println(+8).", 9, 19, 26, 0),
]
greeter = [
    _occ(_JAVA + "example/Greeter#", 5, 13, 20, 1),
    _occ(_JAVA + "example/Greeter#prefix.", 7, 25, 31, 1),
    _occ(_JAVA + "example/Greeter#greet().", 13, 18, 23, 1),
    _occ(_JAVA + "example/Greeter#greet().(name)", 13, 31, 35, 1),
]


_GREETER_TABLE = [(_JAVA + "example/Greeter#", pb.SymbolInformation.Kind.Interface)]


def test_a_maven_index_prepares_as_jvm_and_converts():
    data = _index(
        _document("src/main/java/example/App.java", app),
        _document("src/main/java/example/Greeter.java", greeter, _GREETER_TABLE),
    )
    run = c._prepare(
        data, pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    assert run.is_jvm
    # the map is keyed by descriptor chain — either producer's spelling of a
    # symbol lands on one entry
    assert set(c._JVM) == {
        "example/App#",
        "example/App#`<init>`().",
        "example/App#main().",
        "example/Greeter#",
        "example/Greeter#prefix.",
        "example/Greeter#greet().",
    }
    # the indexer's own kind beats the descriptor's shape: an interface is an
    # interface, not the class its `#` suggests
    assert c._JVM["example/Greeter#"] == (
        "src.main.java.example.Greeter::Greeter",
        "interface",
    )

    out = c._convert_document(_document("src/main/java/example/App.java", app), run)
    rows = {s["qualified_name"]: s for s in out["symbols"]}
    assert "src.main.java.example.App::App" in rows
    assert rows["src.main.java.example.App::App"]["kind"] == "class"
    main = rows["src.main.java.example.App::App.main"]
    assert main["kind"] == "function"
    # the signature is the descriptor chain; the full symbol string rides
    # along as scip_symbol
    assert main["signature"] == "example/App#main()."
    assert main["scip_symbol"] == _JAVA + "example/App#main()."
    assert main["name"] == "main"

    # one edge: main calls Greeter#greet(), with both signatures the same
    # chain source the rows carry, so the ids match
    (edge,) = out["edges"]
    assert edge["edge_kind"] == "calls"
    assert edge["from_qualified_name"] == "src.main.java.example.App::App.main"
    assert edge["from_signature"] == "example/App#main()."
    assert edge["to_qualified_name"] == "src.main.java.example.Greeter::Greeter.greet"
    assert edge["to_signature"] == "example/Greeter#greet()."
    assert edge["line"] == 9

    other = c._convert_document(
        _document("src/main/java/example/Greeter.java", greeter, _GREETER_TABLE), run
    )
    rows = {s["qualified_name"]: s for s in other["symbols"]}
    assert set(rows) == {
        "src.main.java.example.Greeter::Greeter",
        "src.main.java.example.Greeter::Greeter.prefix",
        "src.main.java.example.Greeter::Greeter.greet",
    }
    assert rows["src.main.java.example.Greeter::Greeter"]["kind"] == "interface"
    assert rows["src.main.java.example.Greeter::Greeter.prefix"]["kind"] == "field"


def test_the_converter_output_scheme_prepares_as_jvm_too():
    scala = [
        _occ(_SCALA + "example/User#", 2, 6, 10, 1),
        _occ(_SCALA + "example/User#greet().", 3, 6, 11, 1),
        _occ("local0", 4, 4, 8, 1),
    ]
    data = _index(_document("src/main/scala/example/User.scala", scala))
    run = c._prepare(
        data, pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    assert run.is_jvm
    out = c._convert_document(_document("src/main/scala/example/User.scala", scala), run)
    rows = {s["qualified_name"]: s for s in out["symbols"]}
    assert set(rows) == {
        "src.main.scala.example.User::User",
        "src.main.scala.example.User::User.greet",
    }
    assert out["edges"] == []


def test_a_non_maven_index_leaves_no_jvm_map_behind():
    data = _index(
        _document(
            "pkg/app.py",
            [_occ("scip-python python project version `pkg.app`/helper().", 0, 0, 6, 1)],
        )
    )
    run = c._prepare(
        data, pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    assert not run.is_jvm
    assert c._JVM is None


def test_a_prefixed_index_scopes_qualified_names_under_the_module_dir():
    """A module converted with --path-prefix (scip-java runs inside the module
    dir, so its paths are module-relative) carries the prefix in its scope —
    the fast tier spells the file `java-mod/src/...`, and a qname without the
    prefix would never meet the fast tier's row."""
    data = _index(
        _document("src/main/java/example/App.java", app),
        _document("src/main/java/example/Greeter.java", greeter),
    )
    run = c._prepare(
        data,
        pb,
        source_root=None,
        exclude_generated=False,
        path_prefix="java-mod",
        skips=c._Skips(),
    )
    assert run.is_jvm
    assert c._JVM["example/App#"] == ("java-mod.src.main.java.example.App::App", "class")
    assert c._JVM["example/Greeter#greet()."] == (
        "java-mod.src.main.java.example.Greeter::Greeter.greet",
        "function",
    )
    out = c._convert_document(_document("src/main/java/example/App.java", app), run)
    (edge,) = out["edges"]
    assert edge["to_qualified_name"] == "java-mod.src.main.java.example.Greeter::Greeter.greet"


def test_a_coordinate_or_version_change_keeps_the_symbol_id():
    """The map is keyed by descriptor chain and the signature IS the chain:
    a pom bump changes the symbol string but not the key or the signature, so
    the rows re-key onto the same ids and the edges survive — an id embedding
    the version would tombstone every unchanged file's row on a bump and drop
    its edges from callers."""
    c._JVM = {"example/App#main().": ("src.main.java.example.App::App.main", "function")}
    c._JVM_DEFS = {}
    try:
        one = c._parse_symbol(_JAVA + "example/App#main().")
        two = c._parse_symbol("semanticdb maven maven/com.example/demo 2.0.0 example/App#main().")
        assert one == two
    finally:
        c._JVM = None
        c._JVM_DEFS = None


def test_a_scala_reference_resolves_a_java_definition_across_spellings():
    """The two JVM producers spell one symbol differently — scip-java
    `semanticdb maven <coordinate> example/Greeter#greet().`, the Scala
    converter `scip maven <coordinate> example/Greeter#greet().` — and a
    Scala reference to a Java definition carries the converter's spelling
    while the definition carries scip-java's. The map resolves by descriptor
    chain, so the edge lands either way."""
    scala = [
        _occ(_SCALA + "example/User#greet().", 3, 6, 11, 1),
        _occ(_SCALA + "example/Greeter#greet().", 5, 8, 13, 0),
    ]
    java = [
        _occ(_JAVA + "example/Greeter#greet().", 4, 18, 23, 1),
    ]
    data = _index(
        _document("src/main/scala/example/User.scala", scala),
        _document("src/main/java/example/Greeter.java", java),
    )
    run = c._prepare(
        data, pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    assert run.is_jvm
    out = c._convert_document(_document("src/main/scala/example/User.scala", scala), run)
    (edge,) = out["edges"]
    assert edge["from_qualified_name"] == "src.main.scala.example.User::User.greet"
    assert edge["to_qualified_name"] == "src.main.java.example.Greeter::Greeter.greet"
    assert edge["to_signature"] == "example/Greeter#greet()."


def test_definitions_keep_their_own_module_scope_on_a_chain_collision():
    """Two modules may define the same package/type/member chain (a split
    package, a duplicated name): each definition's row carries its OWN
    document's scope — the exact map resolves the full symbol string — while
    a bare cross-module reference falls back to the chain map's first
    definer, the documented ambiguity."""
    m1 = [
        _occ("semanticdb maven maven/com.example/one 0.1.0 example/App#main().", 3, 6, 11, 1),
    ]
    m2_app = [
        _occ("semanticdb maven maven/com.example/two 0.1.0 example/App#main().", 4, 6, 11, 1),
    ]
    # a caller in module two and its reference to the same chain, spelled
    # with module two's coordinate: the exact map resolves both to module
    # two — the edge lands on module two's own row
    m2_driver = [
        _occ("semanticdb maven maven/com.example/two 0.1.0 example/Driver#run().", 3, 6, 9, 1),
        _occ("semanticdb maven maven/com.example/two 0.1.0 example/App#main().", 5, 2, 7, 0),
    ]
    data = _index(
        _document("one/src/main/java/example/App.java", m1),
        _document("two/src/main/java/example/App.java", m2_app),
        _document("two/src/main/java/example/Driver.java", m2_driver),
    )
    run = c._prepare(
        data, pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    assert c._JVM["example/App#main()."][0] == "one.src.main.java.example.App::App.main"
    out = c._convert_document(_document("two/src/main/java/example/Driver.java", m2_driver), run)
    rows = {s["qualified_name"]: s for s in out["symbols"]}
    assert (
        rows["two.src.main.java.example.Driver::Driver.run"]["signature"] == "example/Driver#run()."
    )
    (edge,) = out["edges"]  # module two's caller reaches module two's row
    assert edge["from_qualified_name"] == "two.src.main.java.example.Driver::Driver.run"
    assert edge["to_qualified_name"] == "two.src.main.java.example.App::App.main"


def test_the_jvm_batch_carries_version_three():
    """Version 3 keeps JVM batches out of the reach of an apply worker that applies
    versions 1 and 2 only during a rolling upgrade: it refuses the batch instead of
    advancing the C++ watermark on a producer it does not know. Other producers stay
    on version 1, or 2 for a delta that lists skipped files."""
    delta = c.convert("/dev/null", set(), [], "c" * 40, "", delta_version=3)
    assert delta["delta_version"] == 3
    assert c.convert("/dev/null", set(), [], "c" * 40, "")["delta_version"] == 1


@pytest.mark.parametrize(
    ("producer", "version"),
    [
        ("scip-jvm", 3),
        ("scip-java", 3),
        ("jvm", 3),
        ("scip-java 0.10.3", 3),
        ("SCIP-Java@0.10", 3),
        ("scip-javascript", 1),
        ("scip-python", 1),
        ("scip_harness", 1),
    ],
)
def test_a_jvm_producer_s_delta_is_version_three_whoever_converts_it(
    tmp_path: Path, producer: str, version: int
) -> None:
    """The converter run under a JVM producer writes version 3 without any other flag,
    even from an empty index, whose scheme names no tier: at version 1 a server that
    applies versions 1 and 2 only would take a `scip-java` upload as C++ rows and move
    the C++ watermark. The producers it raises are the ones the server applies as the
    JVM tier."""
    from server.code.workers.scip_apply import watermark_key_for

    index, out = tmp_path / "index.scip", tmp_path / "delta.json"
    index.write_bytes(b"")
    argv = [sys.executable, str(_PATH), "--index", str(index), "--commit", "c" * 40]
    argv += ["--producer", producer, "--dry-run", str(out)]
    subprocess.run(argv, check=True, capture_output=True, timeout=60)
    assert json.loads(out.read_text())["delta_version"] == version
    assert (watermark_key_for(producer) == "scip_commit_jvm") == (version == 3)


def test_a_field_initializer_between_methods_does_not_emit_a_call_edge():
    """A reference in a field initializer has no enclosing callable. The
    nearest-preceding-definition fallback must not attribute it to the method
    defined above — a JVM call edge is compiler-exact only when the enclosing
    callable is known."""
    occs = [
        _occ(_JAVA + "example/A#before().", 1, 6, 12, 1),
        _occ(_JAVA + "example/A#prefix.", 4, 6, 12, 1),
        _occ(_JAVA + "example/A#target().", 4, 20, 26, 0),
        _occ(_JAVA + "example/A#target().", 8, 6, 12, 1),
    ]
    doc = _document("src/main/java/example/A.java", occs)
    data = _index(doc)
    run = c._prepare(
        data, pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    out = c._convert_document(doc, run)
    assert out["edges"] == []  # no enclosing callable for the initializer call


def test_same_line_methods_attribute_calls_by_column():
    """`class A { void a() { target(); } void z() {} void target() {} }` puts
    every definition on one line. The fallback must attribute the call to
    `a` (the callable whose body contains it) — by column, not by picking the
    last callable on the line."""
    occs = [
        _occ(_JAVA + "example/A#a().", 3, 20, 21, 1),  # void a()
        _occ(_JAVA + "example/A#target().", 3, 25, 31, 0),  # target() call inside a()
        _occ(_JAVA + "example/A#z().", 3, 40, 41, 1),  # void z()
        _occ(_JAVA + "example/A#target().", 3, 55, 61, 1),  # void target()
    ]
    doc = _document("src/main/java/example/A.java", occs)
    data = _index(doc)
    run = c._prepare(
        data, pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    out = c._convert_document(doc, run)
    (edge,) = out["edges"]
    assert edge["from_qualified_name"].endswith("::A.a")
    assert edge["to_qualified_name"].endswith("::A.target")


def test_a_field_after_a_method_on_its_line_is_a_barrier_by_column():
    """`class P { int size() { return count(); } private final java.util.List<X> xs =
    build(); }` on one line: `count()` is inside `size`, `build()` is in the field's
    initializer. The field defined between `size` and `build()` declines that edge,
    though it sits on `size`'s line."""
    occs = [
        _occ(_JAVA + "example/P#", 3, 6, 7, 1),
        _occ(_JAVA + "example/P#size().", 3, 14, 18, 1),
        _occ(_JAVA + "example/P#count().", 3, 30, 35, 0),
        _occ(_JAVA + "example/P#xs.", 3, 73, 75, 1),
        _occ(_JAVA + "example/P#build().", 3, 78, 83, 0),
        _occ(_JAVA + "example/P#count().", 5, 6, 11, 1),
        _occ(_JAVA + "example/P#build().", 6, 6, 11, 1),
    ]
    doc = _document("src/main/java/example/P.java", occs)
    run = c._prepare(
        _index(doc), pb, source_root=None, exclude_generated=False, path_prefix="", skips=c._Skips()
    )
    (edge,) = c._convert_document(doc, run)["edges"]
    assert edge["from_qualified_name"].endswith("::P.size")
    assert edge["to_qualified_name"].endswith("::P.count")


def test_call_attribution_does_not_depend_on_the_producers_occurrence_order():
    """The SemanticDB format promises no occurrence order, and the Scala converter
    keeps the payload's. A call inside `b` binds to `b`, and a call in a field
    initializer after it binds to nothing, however the occurrences are ordered."""
    occs = [
        _occ(_SCALA + "example/A#a().", 1, 6, 7, 1),  # def a
        _occ(_SCALA + "example/A#b().", 5, 6, 7, 1),  # def b
        _occ(_SCALA + "example/A#target().", 6, 4, 10, 0),  # target() inside b
        _occ(_SCALA + "example/A#prefix.", 9, 6, 12, 1),  # val prefix = target()
        _occ(_SCALA + "example/A#target().", 9, 15, 21, 0),
        _occ(_SCALA + "example/A#target().", 12, 6, 12, 1),  # def target
    ]
    for order in (occs, occs[::-1], [occs[i] for i in (4, 0, 5, 2, 3, 1)]):
        doc = _document("src/main/scala/example/A.scala", order)
        run = c._prepare(
            _index(doc),
            pb,
            source_root=None,
            exclude_generated=False,
            path_prefix="",
            skips=c._Skips(),
        )
        (edge,) = c._convert_document(doc, run)["edges"]
        assert edge["from_qualified_name"].endswith("::A.b")
        assert edge["to_qualified_name"].endswith("::A.target") and edge["line"] == 7  # 1-based


def test_a_retired_java_path_loses_its_compiler_rows_and_keeps_the_fast_tier_s():
    """The harness retires a changed Java source the pass index holds no document for
    by listing it in the delta's deleted paths. The apply tombstones that path's
    compiler-tier symbols and edges and leaves the fast tier's rows of the path live."""
    import asyncio
    from unittest.mock import patch

    from server.code.app.index import scip_delta as sd

    path = "a/b/src/main/java/X.java"

    def symbol(tier: str) -> dict:
        return {"qualified_name": "a.b.X::X.run", "symbol_id": f"{tier}-run", "tier": tier}

    def edge(tier: str) -> dict:
        return {
            "edge_kind": "calls",
            "from_symbol_id": f"{tier}-run",
            "to_symbol_id": f"{tier}-sink",
            "path": path,
            "line": 3,
            "tier": tier,
        }

    class Repo:
        def __init__(self) -> None:
            self.inserted: list[tuple[str, dict]] = []

        async def live_symbols_for_path(self, org, ns, p, tier):
            return [{**symbol(tier), "path": p}]

        async def live_edges_for_path(self, org, ns, p, tier):
            return [edge(tier)]

        async def chunk_spans_for_path(self, org, ns, p):
            return []

        async def insert_rows(self, table, rows):
            self.inserted += [(table, row) for row in rows]

        async def scip_stale_marks(self, org, ns, tier):
            return set()

    repo = Repo()
    delta = sd.ScipDelta(delta_version=3, commit="c" * 40, files=[], deleted_files=[path])
    with patch("server.code.domain.index.repos.repo_for_namespace", return_value=None):
        asyncio.run(sd.apply_delta(repo, "o", "n", delta, tier="jvm"))  # type: ignore[arg-type]
    assert sorted((table, row["tier"]) for table, row in repo.inserted) == [
        ("code_edges", "scip"),
        ("code_symbols", "scip"),
    ]
    assert all(row["tombstoned_at"] is not None for _, row in repo.inserted)
