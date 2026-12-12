"""Import resolution for a rename plan, and the module set of a name: the files that
define or re-export it, grown through re-exports and star imports, with the files it
still has to read."""

from __future__ import annotations

import pytest

from server.code.domain.declaration import parser_for
from server.code.domain.rename.facts import FileFacts, file_facts
from server.code.domain.rename.limits import MAX_FOLLOW
from server.code.domain.rename.modules import (
    EXTERNAL,
    UNBOUND,
    Resolved,
    module_name,
    module_set,
    resolve_spec,
)

pytest.importorskip("tree_sitter_python")


@pytest.mark.parametrize(
    ("path", "spec", "present", "expected"),
    [
        ("app/use.py", "pkg.models", {"pkg/models.py"}, Resolved("path", "pkg/models.py")),
        ("app/use.py", "pkg", {"pkg/__init__.py"}, Resolved("path", "pkg/__init__.py")),
        ("pkg/sub/a.py", "..models", {"pkg/models.py"}, Resolved("path", "pkg/models.py")),
        ("pkg/a.py", ".", {"pkg/__init__.py"}, Resolved("path", "pkg/__init__.py")),
        ("tests/t.py", "pkg.m", {"src/pkg/m.py"}, Resolved("path", "src/pkg/m.py")),
        # a root only the ingest knew: the include whose module ends with the spec
        ("app/use.py", "pkg.m", {"lib/python/pkg/m.py"}, Resolved("path", "lib/python/pkg/m.py")),
        ("app/use.py", "json", set(), EXTERNAL),
        ("app/use.py", ".gone", {"app/other.py"}, UNBOUND),
    ],
)
def test_a_python_spec_resolves_through_the_files_includes(
    path: str, spec: str, present: set[str], expected: Resolved
) -> None:
    assert resolve_spec(path, spec, "python", {path: frozenset(present)}) == expected


def test_a_module_is_named_without_its_init_or_stub_suffix() -> None:
    assert [module_name(p) for p in ("pkg/__init__.py", "pkg/m.pyi", "src/pkg/m.py")] == [
        "pkg",
        "pkg.m",
        "src.pkg.m",
    ]


def _facts(files: dict[str, str], name: str) -> dict[str, FileFacts]:
    out = {}
    for path, source in files.items():
        data = source.encode()
        tree = parser_for("python").parse(data)
        out[path] = file_facts(path, "blob", "python", data, tree, (name,))
    return out


def _var(facts: dict[str, FileFacts], path: str, line: int) -> tuple[str, int]:
    return path, next(o.var for o in facts[path].occs if o.line == line and o.role == "decl")


def test_the_module_set_grows_through_init_star_imports_and_re_exports() -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "pkg/__init__.py": "from .models import *\n",
        "pkg/api.py": "from .models import Foo\n",
        "app/a.py": "from pkg import Foo\n",
        "app/b.py": "from pkg.api import Foo\n",
        "app/c.py": "def f():\n    from pkg.models import Foo as Foo\n",
        "app/d.py": "from other import Foo\n",
        "app/e.py": "from .gone import Foo as Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/models.py"}),
        "pkg/api.py": frozenset({"pkg/models.py"}),
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "app/b.py": frozenset({"pkg/api.py"}),
        "app/c.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    got = module_set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.paths == {
        "pkg/models.py",
        "pkg/models.pyi",
        "pkg/__init__.py",
        "pkg/api.py",
        "app/a.py",
        "app/b.py",
    }
    # a function's import binds the target but re-exports nothing
    assert got.import_vars == {
        _var(facts, p, line)
        for p, line in [("pkg/api.py", 1), ("app/a.py", 1), ("app/b.py", 1), ("app/c.py", 2)]
    }
    # `other` is a package outside the repository; `.gone` should be a file and is not
    assert got.unbound_vars == {_var(facts, "app/e.py", 1)}
    assert got.follow == ()


def test_a_re_exporter_without_the_name_is_followed_then_joins_the_set() -> None:
    files = {"pkg/models.py": "class Foo: pass\n", "app/a.py": "from pkg import Foo\n"}
    includes = {
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "pkg/__init__.py": frozenset({"pkg/sub/__init__.py"}),
        "pkg/sub/__init__.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    first = module_set("Foo", {"pkg/models.py"}, facts, includes)
    assert first.follow == ("pkg/__init__.py",) and not first.import_vars
    facts |= _facts({"pkg/__init__.py": "from .sub import *\n"}, "Foo")
    second = module_set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    assert second.follow == ("pkg/sub/__init__.py",)  # a barrel chain is followed on
    facts |= _facts({"pkg/sub/__init__.py": "from ..models import *\n"}, "Foo")
    followed = {"pkg/__init__.py", "pkg/sub/__init__.py"}
    third = module_set("Foo", {"pkg/models.py"}, facts, includes, followed)
    assert third.follow == () and third.import_vars == {_var(facts, "app/a.py", 1)}


def test_an_import_past_the_follow_cap_or_unread_is_unbound() -> None:
    files = {"pkg/models.py": "class Foo: pass\n", "app/a.py": "from pkg import Foo\n"}
    includes = {"app/a.py": frozenset({"pkg/__init__.py"})}
    facts = _facts(files, "Foo")
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    capped = module_set("Foo", {"pkg/models.py"}, facts, includes, full)
    unread = module_set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    for got in (capped, unread):
        assert got.follow == () and got.unbound_vars == {_var(facts, "app/a.py", 1)}
