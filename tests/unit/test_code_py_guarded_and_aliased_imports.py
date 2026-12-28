"""Python imports written around a dependency: every branch of a module
guard (if / elif / else, try / except / else / finally) imports and defines
at module level, and a call through `from m import f as g` binds `m`'s `f`,
never a namesake called `g` and never a library's `f`."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

pytest.importorskip("tree_sitter_python")

from server.code.app.index.ingest_parse import parse_file
from server.code.domain.extract.edges_treesitter import (
    callee_targets,
    collect_call_names,
    extract_edges_and_misses,
)
from server.code.domain.extract.lang_python import resolve_imports
from server.code.domain.extract.name_scope import gate_name_table

GUARDED = (
    b"import os\n"
    b"if os.name == 'nt':\n"
    b"    from .win import backend\n"
    b"elif os.name == 'java':\n"
    b"    from .jvm import backend\n"
    b"else:\n"
    b"    from .posix import backend\n"
    b"try:\n"
    b"    import fastjson as json\n"
    b"except ImportError:\n"
    b"    from . import slowjson as json\n"
    b"\n"
    b"    def fallback():\n"
    b"        return 0\n"
    b"else:\n"
    b"    from .speedups import accel\n"
    b"finally:\n"
    b"    from .cleanup import done\n"
)


def test_every_branch_of_a_module_guard_is_an_include() -> None:
    pf = parse_file("app/compat.py", GUARDED)
    assert pf is not None
    for spec in (".win", ".jvm", ".posix", "fastjson", ".", ".slowjson", ".speedups", ".cleanup"):
        assert spec in pf.includes, (spec, pf.includes)


def test_a_definition_in_an_except_clause_is_a_module_symbol() -> None:
    pf = parse_file("app/compat.py", GUARDED)
    assert pf is not None
    assert "app.compat::fallback" in {s.qualified_name for s in pf.symbols}


FILES = {
    "pkg/__init__.py": b"",
    "pkg/impl.py": b"def helper():\n    return 1\n",
    "other/fast.py": b"def fast():\n    return 2\n",
    "app/main.py": (
        b"from pkg.impl import helper as fast\n"
        b"from requests import get as fetch\n"
        b"\n"
        b"\n"
        b"def run():\n"
        b"    fast()\n"
        b"    fetch()\n"
    ),
    "app/fetch.py": b"def get():\n    return 3\n",
}


def _calls(*, restricted: bool = False) -> dict[str, str | None]:
    parsed = {rel: parse_file(rel, src) for rel, src in FILES.items()}
    names: dict[str, list[tuple[str, str, str]]] = {}
    for pf in parsed.values():
        assert pf is not None
        for s in pf.symbols:
            names.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    pf = parsed["app/main.py"]
    assert pf is not None
    pf.includes = list(resolve_imports("app/main.py", list(pf.includes), set(FILES)))
    if restricted:
        # A per-file lookup only reads the names requested for this caller.
        wanted = collect_call_names(pf)
        names = {key: rows for key, rows in names.items() if key in wanted}
    edges, misses = extract_edges_and_misses(
        pf,
        gate_name_table(names, "python"),
        None,
        None,
        {
            "py_present": set(FILES),
            "py_init_texts": {path: data.decode() for path, data in FILES.items()},
        },
    )
    by_line = {e.line: e.to_qualified_name for e in edges if e.edge_kind == "calls"}
    assert not any(getattr(m, "line", 0) == 6 for m in misses)
    return {"fast": by_line.get(6), "fetch": by_line.get(7)}


def test_an_aliased_member_binds_the_imported_definition_not_the_aliass_namesake() -> None:
    assert _calls()["fast"] == "pkg.impl::helper"


def test_an_aliased_library_member_binds_no_repository_namesake() -> None:
    # `get` is defined in the repository, but this `get` is the library's
    assert _calls()["fetch"] is None


def test_per_file_lookup_binds_the_same_renamed_import_as_the_full_table() -> None:
    assert _calls(restricted=True) == _calls()


def test_collect_the_declaration_of_a_called_alias_even_when_the_alias_is_noise() -> None:
    pf = parse_file(
        "pkg/consumer.py",
        b"from .codec import unpack as get, pack as send\ndef read():\n    return get()\n",
    )
    assert pf
    names = collect_call_names(pf)
    assert {"get", "unpack"} <= names
    assert "pack" not in names


@pytest.mark.parametrize(
    "statement",
    [
        "def read(client): return client.convert()",
        "def read(): return make().convert()",
        "def read(convert): return convert()",
        "def read():\n    convert = factory()\n    return convert()",
        "convert = factory()\ndef read(): return convert()",
        "from .other import another as convert\ndef read(): return convert()",
        "from .other import *\ndef read(): return convert()",
        "def swap():\n    global convert\n    convert = factory()\ndef read(): return convert()",
    ],
)
def test_do_not_expand_unused_or_shadowed_aliases(statement: str) -> None:
    pf = parse_file(
        "pkg/tools.py", ("from .codec import unpack as convert\n" + statement + "\n").encode()
    )
    assert pf
    assert "unpack" not in collect_call_names(pf)


def test_redundant_parentheses_preserve_a_renamed_call() -> None:
    pf = parse_file(
        "pkg/mod.py", b"from .codec import unpack as convert\ndef read(): return (convert)()\n"
    )
    assert pf
    assert {"convert", "unpack"} <= collect_call_names(pf)


@pytest.mark.parametrize("shadow", ["def run(slow):", "def run():\n    slow = lambda: 2"])
def test_a_declared_name_does_not_authorize_a_shadowed_alias(shadow: str) -> None:
    source = (
        "from pkg.impl import helper as fast\n"
        "from pkg.other import helper as slow\n"
        f"{shadow}\n    fast()\n    slow()\n"
    )
    pf = parse_file("app/main.py", source.encode())
    assert pf
    names = collect_call_names(pf)
    assert {"fast", "slow", "helper"} <= names
    files = {
        "pkg/impl.py": b"def helper(): return 1\n",
        "pkg/other.py": b"def helper(): return 2\n",
        "app/main.py": source.encode(),
    }
    assert (
        _package_calls(files)
        == _package_calls(files, restricted=False)
        == [(source.splitlines().index("    fast()") + 1, "pkg.impl::helper", 1.0)]
    )


def test_two_safe_aliases_can_share_the_declaration_name() -> None:
    pf = parse_file(
        "app/main.py",
        b"from pkg.impl import helper as fast\nfrom pkg.other import helper as slow\ndef run():\n    fast()\n    slow()\n",
    )
    assert pf
    assert {"fast", "slow", "helper"} <= collect_call_names(pf)


@pytest.mark.parametrize(
    "expr",
    [
        "[fast() for fast in funcs]",
        "{fast() for fast in funcs}",
        "{name: fast() for name, fast in funcs}",
        "[fast() for _, [fast, *others] in funcs]",
    ],
)
def test_a_comprehension_target_cannot_bind_to_an_outer_import(expr: str) -> None:
    source = (
        "from pkg.impl import helper as fast\n"
        f"def run(funcs):\n    result = {expr}\n    return fast, result\n"
    )
    pf = parse_file("app/main.py", source.encode())
    assert pf
    assert "helper" not in collect_call_names(pf)


def _package_calls(
    files: dict[str, bytes], *, restricted: bool = True, prefetched: int | None = None
) -> list[tuple[int, str, float]]:
    pf = parse_file("app/main.py", files["app/main.py"])
    assert pf
    pf.includes = list(resolve_imports(pf.path, list(pf.includes), set(files)))
    wanted = collect_call_names(pf)
    table: dict[str, list[tuple[str, str, str]]] = {}
    for path, data in files.items():
        parsed = parse_file(path, data)
        assert parsed
        for sym in parsed.symbols:
            if not restricted or sym.name in wanted:
                table.setdefault(sym.name, []).append((sym.id, sym.qualified_name, sym.kind))
    edges, _ = extract_edges_and_misses(
        pf,
        gate_name_table(table, "python"),
        None,
        None,
        {
            "py_present": set(files),
            "py_init_texts": {
                path: files[path].decode() for path in pf.includes[:prefetched] if path in files
            },
        },
    )
    return [(e.line, e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"]


@pytest.mark.parametrize("restricted", [True, False])
def test_a_renamed_package_export_cannot_bind_an_unrelated_function(restricted: bool) -> None:
    files = {
        "pkg/__init__.py": b"from .impl import canonical as helper\n",
        "pkg/impl.py": b"def canonical(): return 1\n",
        "pkg/other.py": b"def helper(): return 2\n",
        "app/other.py": b"def fast(): return 3\n",
        "app/main.py": b"from pkg import helper as fast\ndef run(): return fast()\n",
    }
    # A complete name table alone cannot show whether the destination
    # still exports the function. A direct import supplies that text.
    assert _package_calls(files, restricted=restricted) == []
    files["app/main.py"] = b"import pkg.impl\n" + files["app/main.py"]
    assert _package_calls(files, restricted=restricted) == (
        [] if restricted else [(3, "pkg.impl::canonical", 1.0)]
    )


@pytest.mark.parametrize(
    "definition", ["helper = 0", "helper = dict[str, int]", "class helper: pass"]
)
def test_an_imported_value_does_not_become_a_callable_through_renaming(definition: str) -> None:
    pf = parse_file(
        "pkg/main.py",
        b"from .impl import helper as fast\ndef run():\n    v = fast()\n    return v.encode()\n",
    )
    module = parse_file("pkg/impl.py", (definition + "\n").encode())
    assert pf and module
    pf.includes = [module.path]
    (target,) = [s for s in module.symbols if s.name == "helper"]
    assert "helper" in collect_call_names(pf)
    rows = {"helper": [(target.id, target.qualified_name, target.kind)]}
    edges, _ = extract_edges_and_misses(
        pf,
        gate_name_table(rows, "python"),
        None,
        None,
        {
            "py_present": {pf.path, module.path, "pkg/__init__.py"},
            "py_init_texts": {module.path: definition},
        },
    )
    calls = [e.to_qualified_name for e in edges if e.edge_kind == "calls"]
    assert calls == (["pkg.impl::helper"] if definition.startswith("class") else [])

    lookup = callee_targets(
        pf,
        gate_name_table(rows, "python"),
        {
            "py_present": {pf.path, module.path, "pkg/__init__.py"},
            "py_init_texts": {module.path: definition},
        },
    )
    assert lookup.get("fast") == ("pkg.impl::helper" if definition.startswith("class") else None)


@pytest.mark.parametrize(
    "expose",
    [
        "from utility import helper",
        "from . import helper",
        "import utility as helper",
    ],
)
def test_an_explicit_export_rules_out_a_package_namesake(expose: str) -> None:
    files = {
        "pkg/__init__.py": (expose + "\n").encode(),
        "pkg/other.py": b"def helper(): return 1\n",
        "app/main.py": b"from pkg import helper as fast\ndef run(): return fast()\n",
    }
    if expose.startswith("from . "):
        files["pkg/helper.py"] = b"def implement(): pass\n"
    assert _package_calls(files) == []


@pytest.mark.parametrize("other", ["canonical", "actual"])
def test_another_call_does_not_authorize_a_shadowed_import(other: str) -> None:
    files = {
        "pkg/__init__.py": b"from .impl import canonical as helper\n",
        "pkg/impl.py": b"def canonical(): return 1\n",
        "app/main.py": (
            f"from pkg import helper as fast\nfrom pkg.impl import canonical as {other}\n"
            f"def run(fast):\n    fast()\n    return {other}()\n"
        ).encode(),
    }
    assert _package_calls(files) == [(5, "pkg.impl::canonical", 1.0)]


def test_an_unread_intermediate_reexport_can_still_use_the_unique_package_match() -> None:
    files = {
        "pkg/__init__.py": b"from .api import helper\n",
        "pkg/api.py": b"from .impl import helper\n",
        "pkg/impl.py": b"def helper(): return 1\n",
        "app/main.py": b"from pkg import helper\ndef run(): return helper()\n",
    }
    assert _package_calls(files) == [(2, "pkg.impl::helper", 0.9)]


@pytest.mark.parametrize(
    ("statement", "param", "expr"),
    [
        ("import pkg", "pkg", "pkg.helper"),
        ("from pkg import *", "helper", "helper"),
    ],
)
def test_other_import_forms_cannot_enable_a_shadowed_call(
    statement: str, param: str, expr: str
) -> None:
    files = {
        "pkg/__init__.py": b"from .impl import canonical as helper\n",
        "pkg/impl.py": b"def canonical(): return 1\n",
        "app/main.py": (
            f"{statement}\nfrom pkg.impl import canonical\n"
            f"def run({param}):\n    {expr}()\n    return canonical()\n"
        ).encode(),
    }
    assert _package_calls(files) == [(5, "pkg.impl::canonical", 1.0)]


def test_a_star_export_cannot_replace_a_renamed_target_with_a_namesake() -> None:
    files = {
        "pkg/__init__.py": b"from .api import canonical as helper\n",
        "pkg/api.py": b"from .impl import *\n",
        "pkg/impl.py": b"def helper(): pass\ndef canonical(): return 1\n",
        "app/main.py": b"import pkg.api\nfrom pkg import helper as fast\ndef run(): return fast()\n",
    }
    assert _package_calls(files) == []


def test_a_local_import_cannot_replace_an_external_export() -> None:
    files = {
        "pkg/__init__.py": b"from utility import helper\ndef do():\n    from .impl import helper\n    return helper()\n",
        "pkg/impl.py": b"def helper(): return 1\n",
        "app/main.py": b"from pkg import helper as fast\ndef run(): return fast()\n",
    }
    assert _package_calls(files) == []


def test_a_package_attribute_can_take_precedence_over_a_submodule() -> None:
    files = {
        "pkg/__init__.py": b"from .api import helper\n",
        "pkg/api/__init__.py": b"def helper(): return 1\n",
        "pkg/api/helper.py": b"def other(): return 2\n",
        "app/main.py": b"from pkg import helper\ndef run(): return helper()\n",
    }
    assert _package_calls(files) == [(2, "pkg.api.__init__::helper", 0.9)]


@pytest.mark.parametrize(
    "override",
    [
        "from .impl import helper",
        "from utility import helper",
        "from .impl import *",
        "helper = 1",
        "del helper",
        "def reset():\n    global helper\n    helper = 1",
        "def helper(): return 2",
        "def config(default=(helper := None)): pass",
        "class Configuration((helper := object)): pass",
    ],
)
def test_a_later_module_binding_can_replace_the_imported_definition(override: str) -> None:
    files = {
        "pkg/__init__.py": b"def helper(): return 0\n",
        "pkg/impl.py": b"def helper(): return 1\n",
        "app/main.py": b"from pkg import helper as fast\ndef run(): return fast()\n",
    }
    assert _package_calls(files) == [(2, "pkg.__init__::helper", 1.0)]
    files["pkg/__init__.py"] += (override + "\n").encode()
    assert _package_calls(files) == []


def test_a_replacement_can_also_mask_the_exported_definition() -> None:
    files = {
        "pkg/__init__.py": b"from .impl import helper\n",
        "pkg/impl.py": b"def helper(): return 1\n",
        "app/main.py": b"import pkg.impl\nfrom pkg import helper as fast\ndef run(): return fast()\n",
    }
    assert _package_calls(files) == [(3, "pkg.impl::helper", 1.0)]
    files["pkg/impl.py"] += b"helper = None\n"
    assert _package_calls(files) == []


@pytest.mark.parametrize(
    ("alias", "scope", "expected"),
    [
        ("__fast__", "class Client:\n    def read(self)", True),
        ("__fast", "class Client:\n    def read(self)", False),
        ("__fast", "def run()", True),
    ],
)
def test_aliases_that_do_not_undergo_name_mangling(alias: str, scope: str, expected: bool) -> None:
    files = {
        "pkg/__init__.py": b"def helper(): return 0\n",
        "app/main.py": (
            f"from pkg import helper as {alias}, helper\n"
            f"{scope}: return {alias}()\ndef other(): return helper()\n"
        ).encode(),
    }
    calls = _package_calls(files)
    assert len(calls) == 1 + expected
    assert all(
        target == "pkg.__init__::helper" and confidence == 1.0 for _, target, confidence in calls
    )


def test_a_method_can_capture_the_implicit_class_cell_instead_of_an_import() -> None:
    files = {
        "pkg/__init__.py": b"def helper(): return 0\n",
        "app/main.py": b"from pkg import helper as __class__\nclass Client:\n    def read(self): return __class__()\n",
    }
    assert _package_calls(files) == _package_calls(files, restricted=False) == []


@pytest.mark.parametrize(
    "later",
    [
        "def config(fn=lambda: (helper := 2)): return fn",
        "temp = [helper for helper in range(2)]",
    ],
)
def test_bindings_inside_a_lambda_or_comprehension_do_not_replace_the_export(later: str) -> None:
    files = {
        "pkg/__init__.py": b"def helper(): return 0\n" + (later + "\n").encode(),
        "app/main.py": b"from pkg import helper as fast\ndef run(): return fast()\n",
    }
    assert _package_calls(files) == [(2, "pkg.__init__::helper", 1.0)]


def test_an_unread_export_destination_can_change_its_binding() -> None:
    files = {
        "pkg/__init__.py": b"from .impl import helper\n",
        "pkg/impl.py": b"def helper(): return 1\ndef replacement(): return 2\nhelper = replacement\n",
        "app/main.py": b"from pkg import helper as fast\ndef run(): return fast()\n",
    }
    assert _package_calls(files) == []


@pytest.mark.parametrize("count", [0, 32])
def test_an_incomplete_source_read_cannot_verify_a_replaced_declaration(count: int) -> None:
    files = {f"dep{i}.py": b"def run(): pass\n" for i in range(count)}
    imports = "".join(f"import dep{i}\n" for i in range(count))
    files["pkg/impl.py"] = b"def helper(): pass\nfrom utility import helper\n"
    files["app/main.py"] = (
        imports + "from pkg.impl import helper as fast\ndef run(): return fast()\n"
    ).encode()
    assert _package_calls(files, prefetched=count) == []


@pytest.mark.parametrize("read", ["no source", "truncated", "verified", "rebound"])
async def test_a_renamed_call_requires_verified_source_and_cannot_be_repaired_by_alias(
    read: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import ingest_edges, ingest_resolve

    data = b"def helper(): return 42\n"
    full = data if read == "verified" else data + b"from utility import helper\n"
    pf = parse_file(
        "app/main.py",
        b"from pkg.impl import helper as fast, helper\ndef run():\n    fast()\n    helper()\n    other()\n",
    )
    module = parse_file("pkg/impl.py", full)
    assert pf and module
    pf.includes = [module.path]
    actual = next(s for s in module.symbols if s.name == "helper")
    table = {"helper": [(actual.id, actual.qualified_name, actual.kind)]}
    ctx = None
    if read != "no source":
        repo = AsyncMock()
        repo.live_text_for_path.return_value = data.decode()
        monkeypatch.setattr(
            ingest_edges, "_live_paths", AsyncMock(return_value={module.path, pf.path})
        )
        monkeypatch.setattr(ingest_edges, "_py_roots_for", AsyncMock(return_value=()))
        git = AsyncMock(return_value=None if read == "truncated" else full.decode())
        monkeypatch.setattr(ingest_resolve, "_git_text", git)
        # The cached text must have the same origin on a second read.
        ns = "imports-" + read
        await ingest_resolve._package_json_text(repo, "o", ns, module.path)
        ctx = await ingest_edges._py_lane_context(repo, "o", ns, pf, None)
        git.assert_awaited_once()
    edges, misses = extract_edges_and_misses(pf, table, None, None, ctx)
    calls = {e.line: e.to_qualified_name for e in edges if e.edge_kind == "calls"}
    assert calls.get(3) == ("pkg.impl::helper" if read == "verified" else None)
    assert calls.get(4) == "pkg.impl::helper"
    assert {m.callee_name for m in misses} == {"other"}
