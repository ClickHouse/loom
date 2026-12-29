"""Top-level Python functions use one file identity across imports and local names."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.symbol_forms import python_bind
from server.code.app.memory_links import file_definitions
from server.code.app.search.definitions import named_definitions
from server.code.app.search.shape import SymbolProbe, is_package_reference, symbol_probe
from server.code.app.search.symbol import _answers_question
from server.code.domain.anchor import Link, local_name, locate, names_symbol, recheck
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_python import (
    def_paths_of_scope,
    module_scope,
    parse_python,
    resolve_imports,
)
from server.code.domain.extract.name_scope import (
    NATIVE,
    SCRIPT,
    defined_in_language,
    gate_name_table,
    qualified_name_class,
    root_python_path,
)
from server.code.domain.extract.treesitter import symbol_id
from server.code.domain.python_names import import_forms, root_qualified_name
from server.code.domain.rename.modules import module_name


@pytest.mark.parametrize(
    ("path", "scope"),
    [
        ("receipt.py", "/receipt.py"),
        ("pkg/receipt.py", "pkg.receipt"),
        ("receipt.pyi", "receipt.__stub__"),
        ("receipt.ipynb", "receipt.__notebook__"),
        ("receipt.ts", "receipt"),
        ("receipt.pyw", "receipt"),
        ("pkg.receipt.py", "pkg.receipt"),
    ],
)
def test_only_an_undotted_root_implementation_needs_the_scope(path: str, scope: str) -> None:
    assert module_scope(path) == scope


def test_import_spelling_and_local_member_names_keep_their_meaning() -> None:
    assert module_name("receipt.py") == module_name("receipt.pyi") == "receipt"
    assert module_name("pkg/receipt.py") == "pkg.receipt"
    assert local_name("/receipt.py::Event::store", "receipt.py") == "Event.store"
    assert local_name("/receipt.py::Event::store", "pkg/receipt.py") != "Event.store"
    assert def_paths_of_scope("/receipt.py") == ("receipt.py", "receipt.py")
    for scope in (
        "receipt",
        "/.receipt",
        "/.m.receipt.py",
        "/.receipt.py",
        "/sub/receipt.py",
        "/a.b.py",
        "/receipt.pyw",
        "/.receipt/other.py",
        "/..py",
        "/receipt.py::Event",
    ):
        assert not root_python_path(scope)


def test_same_signature_in_a_native_namespace_and_other_languages_is_distinct() -> None:
    pf = parse_python("receipt.py", b"def save():\n    pass\n")
    (s,) = pf.symbols
    assert s.qualified_name == "/receipt.py::save"
    assert qualified_name_class(s.qualified_name) == SCRIPT
    assert qualified_name_class("receipt::save") == NATIVE
    assert s.id not in {
        symbol_id(scope + "::save", s.signature)
        for scope in ("receipt", "/.receipt", "root.receipt", "receipt.py")
    }
    native = ("native", "receipt::save", "function")
    own = (s.id, s.qualified_name, s.kind)
    table = {"save": [native, own]}
    assert gate_name_table(table, "python") == {"save": [own]}
    assert gate_name_table(table, "cpp") == {"save": [native]}
    assert not gate_name_table({"save": [(s.id, s.qualified_name, "local_function")]}, "python")
    present = {"receipt.py", "receipt.ts", "receipt.sh", "main.go"}
    assert defined_in_language(s.qualified_name, "python", present)
    assert not defined_in_language(s.qualified_name, "python", present - {"receipt.py"})
    for lang in ("go", "shell", "javascript", "typescript", "ruby"):
        assert own not in gate_name_table(table, lang).get("save", [])
        assert not defined_in_language(s.qualified_name, lang, present)


@pytest.mark.parametrize("alias", ["", "persist"])
@pytest.mark.parametrize("caller", ["main.py", "shop/main.py"])
@pytest.mark.parametrize("package", ["", "shop."])
def test_named_import_resolves_only_the_definition_in_the_imported_file(
    caller: str, package: str, alias: str
) -> None:
    rename = " as " + alias if alias else ""
    files = {
        "shop/__init__.py": b"",
        "receipt.py": b"def save(row):\n    return row\n",
        "shop/receipt.py": b"def save(row):\n    return row + 1\n",
        caller: f"from {package}receipt import save{rename}\n\ndef finish(row):\n    return {alias or 'save'}(row)\n".encode(),
    }
    parsed = {path: parse_python(path, body) for path, body in files.items()}
    present = set(files)
    table: dict[str, list[tuple[str, str, str]]] = {
        "save": [("native", "receipt::save", "function")]
    }
    for doc in parsed.values():
        for s in doc.symbols:
            table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    pf = parsed[caller]
    pf.includes = resolve_imports(caller, list(pf.includes), present)
    context = {"present": present, "py_present": present}
    if alias:
        # The spelling alone cannot prove the target has not been rebound.
        before, _ = extract_edges_and_misses(
            pf, gate_name_table(table, "python"), None, None, context
        )
        assert not [e for e in before if e.edge_kind == "calls"]
    edges, _ = extract_edges_and_misses(
        pf,
        gate_name_table(table, "python"),
        None,
        None,
        {**context, "py_init_texts": {p: t.decode() for p, t in files.items()}},
    )
    calls = [e for e in edges if e.edge_kind == "calls"]
    target = parsed[package.replace(".", "/") + "receipt.py"].symbols[0]
    assert [(e.line, e.to_symbol_id, e.to_qualified_name, e.confidence) for e in calls] == [
        (4, target.id, target.qualified_name, 1.0)
    ]


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("receipt.save", True),
        ("receipt::save", True),
        ("py.save", False),
        ("store.save", False),
    ],
)
def test_root_import_matches_the_module_and_never_the_filename_extension(
    name: str, ok: bool
) -> None:
    q = "/receipt.py::save"
    row = {"qualified_name": q, "path": "receipt.py"}
    assert bool(python_bind(name, [row])) == ok
    assert names_symbol(name, q, "receipt.py") == ok
    assert names_symbol(q, q, "receipt.py")
    assert names_symbol("save", q, "receipt.py")
    assert not import_forms("pkg/receipt.py", q.split("::"))
    assert root_qualified_name("receipt::Event::save") == "/receipt.py::Event::save"
    for bad in (
        "",
        "receipt",
        "::save",
        "receipt::",
        "receipt::::save",
        "a.b::save",
        "p/q::save",
        "a:b::x",
        "a\\b::x",
        "a::/b",
    ):
        assert not root_qualified_name(bad)


@pytest.mark.parametrize(
    ("imported", "expected"),
    [("", ""), ("receipt", "/receipt.py"), ("shop.receipt", "shop.receipt")],
)
def test_separate_root_modules_share_no_implicit_package(imported: str, expected: str) -> None:
    definition = b"class Writer:\n    def store(self, data):\n        return data\n"
    intro = f"from {imported} import Writer\n" if imported else ""
    files = {
        "receipt.py": definition,
        "shop/__init__.py": b"",
        "shop/receipt.py": definition,
        "main.py": (
            intro + "def finish(writer: Writer, row):\n    return writer.store(row)\n"
        ).encode(),
    }
    parsed = {path: parse_python(path, body) for path, body in files.items()}
    present = set(files)
    table: dict[str, list[tuple[str, str, str]]] = {}
    for doc in parsed.values():
        for s in doc.symbols:
            table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    pf = parsed["main.py"]
    pf.includes = resolve_imports(pf.path, list(pf.includes), present)
    edges, misses = extract_edges_and_misses(
        pf,
        gate_name_table(table, "python"),
        None,
        None,
        {
            "present": present,
            "py_present": present,
            "py_init_texts": {path: t.decode() for path, t in files.items()},
        },
    )
    calls = [e.to_qualified_name for e in edges if e.edge_kind == "calls"]
    if expected:
        assert calls == [expected + "::Writer::store"]
    else:
        assert not calls
        assert [(m.callee_name, m.disposition) for m in misses] == [("store", "ambiguous")]


def test_definition_search_accepts_canonical_or_import_spelling() -> None:
    qualified = "/receipt.py::save"
    row: dict[str, Any] = {
        "qualified_name": qualified,
        "name": "save",
        "path": "receipt.py",
        "kind": "function",
    }
    assert symbol_probe(qualified, questions=False) == SymbolProbe(qualified, "package")
    assert is_package_reference("/entry-point.py::Writer::write")
    for name in ("/../x.py::f", "/pkg/receipt.py::save", "/pkg::save", "/x.rb::f", "/a.b.py::f"):
        assert not is_package_reference(name)
    assert _answers_question(SymbolProbe("receipt.save", "declaration"), [row])
    assert _answers_question(SymbolProbe("receipt::save", "declaration"), [row])
    assert not _answers_question(SymbolProbe("py.save", "declaration"), [row])
    assert not _answers_question(SymbolProbe("receipt.save", "implementation"), [row])
    assert not _answers_question(
        SymbolProbe("receipt.save", "declaration"),
        [row, {**row, "qualified_name": "receipt::save", "path": "native.cpp"}],
    )
    assert named_definitions([("receipt", "save")], [row], asks_tests=False) == [
        [("receipt.py", qualified)]
    ]
    assert not named_definitions([("py", "save")], [row], asks_tests=False)


@pytest.mark.parametrize(("edit", "expected"), [("", "moved"), (" + 2", "changed")])
@pytest.mark.parametrize("owner", ["", "Handler"])
def test_a_retained_link_distinguishes_a_scope_move_from_an_edit(
    owner: str, edit: str, expected: str
) -> None:
    path = "receipt.py"
    start = "class Handler:\n    " if owner else ""
    indent = "        " if owner else "    "
    src = start + "def save(price):\n" + indent + "return price"
    prior = next(d for d in file_definitions(path, (src + "\n").encode()) if d.name == "save")
    here = file_definitions(path, (src + edit + "\n").encode())
    tail = "Handler::save" if owner else "save"
    link = Link(path, "receipt::" + tail, prior.body_hash, checked_hash=prior.body_hash)
    match = locate(link, path, here)
    assert match and match.qualified_name == "/receipt.py::" + tail
    after = recheck(link, path_now=path, here=here, head="c2")
    assert after.state == expected
    assert after.qualified_name == match.qualified_name


@pytest.mark.parametrize(
    ("declaration", "use"),
    [
        ("from receipt import save", "save()"),
        ("import receipt", "receipt.save()"),
        ("from receipt import save as put", "put()"),
    ],
)
@pytest.mark.parametrize(
    ("initializer", "scope"),
    [
        (None, "/receipt.py"),
        ("def save(): return 2\n", "receipt.__init__"),
        ("from .shelf import save\n", "receipt.shelf"),
        ("", ""),
    ],
)
def test_a_package_shadows_a_module_but_an_ordinary_directory_does_not(
    declaration: str, use: str, initializer: str | None, scope: str
) -> None:
    files = {
        "receipt.py": b"def save(): return 1\ndef again(): return save()\n",
        "app.py": f"{declaration}\ndef main(): return {use}\n".encode(),
        "receipt/empty.py": b"",
    }
    if initializer is not None:
        files["receipt/__init__.py"] = initializer.encode()
        if "shelf" in initializer:
            files["receipt/shelf.py"] = b"def save(): return 2\n"
    parsed = {path: parse_python(path, body) for path, body in files.items()}
    present = set(files)
    table: dict[str, list[tuple[str, str, str]]] = {}
    for doc in parsed.values():
        for s in doc.symbols:
            table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    for path in ("app.py", "receipt.py"):
        pf = parsed[path]
        pf.includes = resolve_imports(path, list(pf.includes), present)
        if path == "app.py":
            assert pf.includes == ["receipt.py" if initializer is None else "receipt/__init__.py"]
        edges, _ = extract_edges_and_misses(
            pf,
            gate_name_table(table, "python"),
            None,
            None,
            {
                "present": present,
                "py_present": present,
                "py_init_texts": {k: v.decode() for k, v in files.items()},
            },
        )
        target = scope if path == "app.py" else "/receipt.py"
        assert [(e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"] == (
            [(target + "::save", 1.0)] if target else []
        )


@pytest.mark.parametrize(
    ("path", "nearby", "scope", "confidence"),
    [
        ("test_orders.py", False, "/conftest.py", 0.9),
        ("tests/test_orders.py", False, "/conftest.py", 0.8),
        ("tests/test_orders.py", True, "tests.conftest", 0.9),
    ],
)
def test_the_root_fixture_outranks_a_plugin_but_yields_to_a_nearer_fixture(
    path: str, nearby: bool, scope: str, confidence: float
) -> None:
    files = ["conftest.py", "helpers/plugin.py"]
    if nearby:
        files.append("tests/conftest.py")
    table: dict[str, list[tuple[str, str, str]]] = {"db": []}
    for file in files:
        doc = parse_python(file, b"@pytest.fixture\ndef db(): return 1\n")
        (fixture,) = doc.symbols
        table["db"].append((fixture.id, fixture.qualified_name, fixture.kind))
    pf = parse_python(path, b"def test_request(db): pass\n")
    edges, _ = extract_edges_and_misses(pf, gate_name_table(table, "python"), None)
    assert [(e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "fixture_use"] == [
        (scope + "::db", confidence)
    ]
