"""Python SCIP descriptors and definition spans must identify the actual callable."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts/scip_harness/scip_to_delta.py"
_SPEC = importlib.util.spec_from_file_location("scip_python_test_converter", _PATH)
assert _SPEC and _SPEC.loader
c = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = c
_SPEC.loader.exec_module(c)
_PREFIX = "scip-python python project version "


@pytest.mark.parametrize(
    "descriptor",
    [
        "`pkg.app`/helper().(value)",
        "`pkg.app`/App#run().(self)",
        "`pkg.app`/helper().[T]",
        "`pkg.app`/App#default_config.",
        "`pkg.app`/App#run().cache.",
    ],
)
def test_noncallable_descriptors_do_not_alias_their_owner(descriptor):
    assert c._parse_symbol(_PREFIX + descriptor) is None


@pytest.mark.parametrize(
    ("descriptor", "expected"),
    [
        ("`pkg.app`/helper().", ("pkg.app::helper", "function", "()")),
        ("`pkg.app`/App#", ("pkg.app::App", "class", "")),
        ("`pkg.app`/App#run().", ("pkg.app::App::run", "function", "()")),
    ],
)
def test_callables_and_classes_keep_their_qualified_names(descriptor, expected):
    assert c._parse_symbol(_PREFIX + descriptor) == expected


def test_python_references_outside_a_function_are_not_attributed_to_it():
    source = "def helper():\n    called()\n\n\nclass App:\n    class_body()\noutside()\n"

    def occurrence(symbol, line, token, *, roles=0, span=()):
        col = source.splitlines()[line].index(token)
        return SimpleNamespace(
            symbol=_PREFIX + symbol,
            range=[line, col, col + len(token)],
            enclosing_range=list(span),
            symbol_roles=roles,
        )

    document = SimpleNamespace(
        relative_path="pkg/app.py",
        text=source,
        symbols=[],
        occurrences=[
            occurrence("`pkg.app`/helper().", 0, "helper", roles=1, span=(0, 0, 2, 0)),
            occurrence("`pkg.other`/called().", 1, "called"),
            occurrence("`pkg.other`/outside().", 6, "outside"),
            occurrence("`pkg.app`/App#", 4, "App", roles=1, span=(4, 0, 6, 0)),
            occurrence("`pkg.other`/class_body().", 5, "class_body"),
        ],
    )
    run = c._Run(c._SourceLines(None), False, False, {}, {}, False, is_python=True)
    result = c._convert_document(document, run)
    assert [
        (edge["from_qualified_name"], edge["to_qualified_name"]) for edge in result["edges"]
    ] == [("pkg.app::helper", "pkg.other::called")]


def _python_index() -> Any:
    index = c._ensure_scip_pb2().Index()
    caller = index.documents.add(
        relative_path="app.py", text="from helper import run\ndef main(): run()\n"
    )
    caller.occurrences.add(symbol=_PREFIX + "app/main().", symbol_roles=1, range=[1, 4, 8])
    caller.occurrences.add(symbol=_PREFIX + "helper/run().", symbol_roles=2, range=[0, 19, 22])
    caller.occurrences.add(symbol=_PREFIX + "helper/run().", range=[1, 12, 15])
    callee = index.documents.add(relative_path="helper.py", text="def run(): pass\n")
    callee.occurrences.add(symbol=_PREFIX + "helper/run().", symbol_roles=1, range=[0, 4, 7])
    return index


def _convert(
    root: Path, index: Any, changed: set[str] | None = None, *, path_prefix: str = ""
) -> list[dict[str, Any]]:
    path = root / "index.scip"
    path.write_bytes(index.SerializeToString())
    files: list[dict[str, Any]] = c.convert(
        str(path), changed, [], "a" * 40, "", path_prefix=path_prefix
    )["files"]
    return files


def test_root_definitions_name_cross_file_calls_even_outside_the_window(tmp_path: Path) -> None:
    index = _python_index()
    app, helper = _convert(tmp_path, index)
    assert app["symbols"][0]["qualified_name"] == "/app.py::main"
    assert helper["symbols"][0]["qualified_name"] == "/helper.py::run"
    assert helper["symbols"][0]["scip_symbol"] == _PREFIX + "helper/run()."
    (call,) = app["edges"]
    assert call["from_qualified_name"] == "/app.py::main"
    assert call["to_qualified_name"] == "/helper.py::run"
    assert _convert(tmp_path, index, {"app.py"}) == [app]


def test_root_relationships_use_both_defining_documents(tmp_path: Path) -> None:
    index = c._ensure_scip_pb2().Index()
    for module, name in [("`child`", "Child"), ("base", "Base")]:
        path = module.strip("`") + ".py"
        parent = "(Base)" if name == "Child" else ""
        source = f"class {name}{parent}:\n    def run(self): pass\n"
        doc = index.documents.add(relative_path=path, text=source)
        for suffix, span in [("#", [0, 6, 6 + len(name)]), ("#run().", [1, 8, 11])]:
            symbol = _PREFIX + module + "/" + name + suffix
            doc.occurrences.add(symbol=symbol, symbol_roles=1, range=span)
            if name == "Child":
                doc.symbols.add(symbol=symbol).relationships.add(
                    symbol=_PREFIX + "base/Base" + suffix, is_implementation=True
                )
    (child,) = _convert(tmp_path, index, {"child.py"})
    assert {
        (edge["edge_kind"], edge["from_qualified_name"], edge["to_qualified_name"])
        for edge in child["edges"]
    } == {
        ("inherits", "/child.py::Child", "/base.py::Base"),
        ("overrides", "/child.py::Child::run", "/base.py::Base::run"),
    }


def test_root_and_nested_definitions_of_one_symbol_decline_the_call(tmp_path: Path) -> None:
    index = _python_index()
    other = index.documents.add()
    other.CopyFrom(index.documents[1])
    other.relative_path = "src/helper.py"
    for _ in range(2):
        app, helper, nested = _convert(tmp_path, index)
        assert app["edges"] == []
        assert helper["symbols"][0]["qualified_name"] == "/helper.py::run"
        assert nested["symbols"][0]["qualified_name"] == "helper::run"
        index.documents.reverse()


@pytest.mark.parametrize(
    "path", ["src/helper.py", "helper/__init__.py", "helper.pyi", "helper.pyw", "other.py"]
)
def test_only_a_matching_root_definition_can_rewrite_a_reference(tmp_path: Path, path: str) -> None:
    index = _python_index()
    index.documents[1].relative_path = path
    (app,) = _convert(tmp_path, index, {"app.py"})
    assert app["edges"][0]["to_qualified_name"] == "helper::run"


@pytest.mark.parametrize("role", [0, 2, 3, 0x41])
def test_reference_import_and_forward_declaration_cannot_prove_a_root(
    tmp_path: Path, role: int
) -> None:
    index = _python_index()
    index.documents[1].occurrences[0].symbol_roles = role
    (app,) = _convert(tmp_path, index, {"app.py"})
    assert app["edges"][0]["to_qualified_name"] == "helper::run"


@pytest.mark.parametrize("stem", ["a.b", "a:b", "a/b", "a\\b"])
def test_top_level_marker_requires_a_plain_stem(tmp_path: Path, stem: str) -> None:
    index = _python_index()
    doc = index.documents[1]
    doc.relative_path = f"{stem}.py"
    doc.occurrences[0].symbol = _PREFIX + f"`{stem}`/run()."
    (helper,) = _convert(tmp_path, index, {doc.relative_path})
    assert helper["symbols"][0]["qualified_name"] == f"{stem}::run"


def test_skipped_document_is_no_evidence_for_an_import(tmp_path: Path) -> None:
    index = _python_index()
    index.documents[1].symbols.add(symbol="invalid")
    path = tmp_path / "bad.scip"
    path.write_bytes(index.SerializeToString().replace(b"invalid", b"inv\xfflid"))
    delta = c.convert(str(path), None, [], "a" * 40, "")
    assert delta["skipped_files"] == ["helper.py"]
    (app,) = delta["files"]
    assert app["edges"][0]["to_qualified_name"] == "helper::run"


def test_python_scope_is_local_to_the_index_and_the_exact_symbol(tmp_path: Path) -> None:
    index = _python_index()
    path = tmp_path / "root.scip"
    path.write_bytes(index.SerializeToString())
    stream = c.DeltaStream(str(path), {"app.py"}, [], "a" * 40, "")
    prefixed, helper = _convert(tmp_path, index, path_prefix="src")
    assert helper["symbols"][0]["qualified_name"] == "helper::run"
    assert prefixed["edges"][0]["to_qualified_name"] == "helper::run"
    index.documents[0].occurrences[-1].symbol = "scip-python python dep 2 helper/run()."
    (app,) = _convert(tmp_path, index, {"app.py"})
    assert app["edges"][0]["to_qualified_name"] == "helper::run"
    (root_app,) = stream.files
    assert root_app["edges"][0]["to_qualified_name"] == "/helper.py::run"
