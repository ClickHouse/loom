"""Import resolution for a rename plan, and the module set of a name: the files that
define or re-export it, grown through re-exports and star imports, with the files it
still has to read."""

from __future__ import annotations

from collections.abc import Set

import pytest

from server.code.domain.declaration import parser_for
from server.code.domain.rename.facts import FileFacts, failed_facts, file_facts
from server.code.domain.rename.limits import MAX_FOLLOW
from server.code.domain.rename.modules import (
    EXTERNAL,
    UNBOUND,
    ModuleSet,
    Resolved,
    module_name,
    module_set,
    resolve_spec,
    resolver,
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
        # an include whose module only ends with the spec: a root only the ingest knew, or
        # another module of the name (`app/utils/json.py` beside the standard library's)
        ("app/use.py", "pkg.m", {"lib/python/pkg/m.py"}, UNBOUND),
        ("app/use.py", "json", {"app/utils/json.py"}, UNBOUND),
        ("app/use.py", "json", set(), EXTERNAL),
        ("app/use.py", ".gone", {"app/other.py"}, UNBOUND),
        ("pkg/sub/a.py", ".models", {"pkg/models.py"}, UNBOUND),  # that is `..models`
    ],
)
def test_a_python_spec_resolves_through_the_files_includes(
    path: str, spec: str, present: set[str], expected: Resolved
) -> None:
    got = resolve_spec(path, spec, "python", {path: frozenset(present)}, {}, present)
    assert got == expected


@pytest.mark.parametrize(
    ("path", "spec", "includes", "indexed", "expected"),
    [
        # inside a package, an absolute import never names a sibling (`from .json import
        # CustomEncoder` put `myapp/json.py` in the includes); a script's directory is a root
        ("myapp/api.py", "json", {"myapp/json.py"}, {"myapp/__init__.py"}, EXTERNAL),
        ("myapp/api.py", "json", {"myapp/json.py"}, set(), Resolved("path", "myapp/json.py")),
        # a dotted name read through a package (`import pkg`, then `pkg.models.Foo`) is the
        # submodule in the package's directory
        (
            "app/use.py",
            "pkg.models",
            {"pkg/__init__.py"},
            {"pkg/models.py"},
            Resolved("path", "pkg/models.py"),
        ),
        (
            "pkg/sub/a.py",
            "..models.sub",
            {"pkg/models/__init__.py"},
            {"pkg/models/sub/__init__.py"},
            Resolved("path", "pkg/models/sub/__init__.py"),
        ),
        # an attribute of a plain module, or what a package binds that is no file
        ("app/use.py", "pkg.models.Foo", {"pkg/models.py"}, {"pkg/__init__.py"}, EXTERNAL),
        ("app/use.py", "pkg.config", {"pkg/__init__.py"}, set(), EXTERNAL),
    ],
)
def test_a_python_spec_resolves_against_the_indexed_paths_as_the_ingest_did(
    path: str, spec: str, includes: set[str], indexed: set[str], expected: Resolved
) -> None:
    got = resolve_spec(path, spec, "python", {path: frozenset(includes)}, {}, includes | indexed)
    assert got == expected


def test_a_root_the_importers_manifest_declares_resolves_a_spec() -> None:
    includes = {"app/use.py": frozenset({"lib/python/pkg/m.py"})}
    roots = {"app/use.py": ("lib/python",)}
    got = resolve_spec("app/use.py", "pkg.m", "python", includes, roots, includes["app/use.py"])
    assert got == Resolved("path", "lib/python/pkg/m.py")


def test_a_module_is_named_without_its_init_or_stub_suffix() -> None:
    assert [module_name(p) for p in ("pkg/__init__.py", "pkg/m.pyi", "src/pkg/m.py")] == [
        "pkg",
        "pkg.m",
        "src.pkg.m",
    ]


def _facts(files: dict[str, str], *names: str) -> dict[str, FileFacts]:
    out = {}
    for path, source in files.items():
        data = source.encode()
        tree = parser_for("python").parse(data)
        out[path] = file_facts(path, "blob", "python", data, tree, names)
    return out


def _live(facts: dict[str, FileFacts], includes: dict[str, frozenset[str]]) -> frozenset[str]:
    """The indexed paths: every file read, and every file an include names."""
    return frozenset(facts).union(includes, *includes.values())


def _set(
    name: str,
    def_paths: set[str],
    facts: dict[str, FileFacts],
    includes: dict[str, frozenset[str]],
    followed: Set[str] = frozenset(),
) -> ModuleSet:
    """The module set of `name` declared by its module-scope binding tokens in
    `def_paths`, with every file read or named by an include indexed."""
    decls = {
        (path, i)
        for path in def_paths
        for v in facts[path].variables
        if v.scope == 0 and v.name == name
        for i in v.decls
    }
    return module_set(name, decls, facts, resolver(includes, {}, _live(facts, includes)), followed)


def _var(facts: dict[str, FileFacts], path: str, line: int) -> tuple[str, int]:
    return path, next(o.var for o in facts[path].occs if o.line == line and o.role == "decl")


def _site(facts: dict[str, FileFacts], path: str, line: int, name: str = "Foo") -> tuple[str, int]:
    """(path, occ index) of the occurrence of `name` on `line`."""
    occs = facts[path].occs
    return path, next(i for i, o in enumerate(occs) if o.line == line and o.name == name)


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
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.paths == {
        "pkg/models.py",
        "pkg/__init__.py",
        "pkg/api.py",
        "app/a.py",
        "app/b.py",
    }
    assert got.star_paths == {"pkg/__init__.py"}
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
    # until a barrel is read, an import through it is unbound
    first = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert first.follow == (("pkg/__init__.py", ()),) and not first.import_vars
    assert first.unbound_vars == {_var(facts, "app/a.py", 1)}
    facts |= _facts({"pkg/__init__.py": "from .sub import *\n"}, "Foo")
    second = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    assert second.follow == (("pkg/sub/__init__.py", ()),)  # a barrel chain is followed on
    assert second.unbound_vars == {_var(facts, "app/a.py", 1)}
    facts |= _facts({"pkg/sub/__init__.py": "from ..models import *\n"}, "Foo")
    followed = {"pkg/__init__.py", "pkg/sub/__init__.py"}
    third = _set("Foo", {"pkg/models.py"}, facts, includes, followed)
    assert third.follow == () and third.import_vars == {_var(facts, "app/a.py", 1)}


@pytest.mark.parametrize(
    "models", ["class Foo: pass\nfrom .base import *\n", "class Foo: pass\nFoo = wrap(Foo)\n"]
)
def test_a_definition_file_that_may_bind_the_name_again_is_lost(models: str) -> None:
    # its importers may read what the star import or the assignment leaves
    files = {"pkg/models.py": models, "app/a.py": "from pkg.models import Foo\n"}
    includes = {
        "pkg/models.py": frozenset({"pkg/base.py"}),
        "app/a.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    # the class statement alone declares the target
    decls = {("pkg/models.py", next(i for i, o in enumerate(facts["pkg/models.py"].occs)))}
    got = module_set("Foo", decls, facts, resolver(includes, {}, _live(facts, includes)))
    # and so is the importer, which re-exports what it reads, and the stub twin, which
    # declares nothing of its own
    assert not got.paths and not got.defs
    assert got.lost == {"pkg/models.py", "pkg/models.pyi", "app/a.py"}
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)} and got.follow == ()


def test_an_alias_import_is_another_name_for_the_target_and_re_exports_nothing() -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "from pkg.models import Foo as Bar\n",
    }
    facts = _facts(files, "Foo", "Bar")
    includes = {"app/a.py": frozenset({"pkg/models.py"})}
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.aliases == {_var(facts, "app/a.py", 1)} and not got.import_vars
    assert "app/a.py" not in got.paths


def test_an_alias_beside_a_star_import_of_another_module_is_unproven() -> None:
    # the star import may bind `Bar` after the import does
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "from pkg.models import Foo as Bar\nfrom other import *\n",
        "app/b.py": "from other import *\ndef f():\n    from pkg.models import Foo as Bar\n",
    }
    facts = _facts(files, "Foo", "Bar")
    includes = {p: frozenset({"pkg/models.py"}) for p in ("app/a.py", "app/b.py")}
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.aliases == {_var(facts, "app/b.py", 3)}


@pytest.mark.parametrize("rebinds", ["globals().update(PLUGINS)\n", "exec(SOURCE)\n"])
def test_a_module_that_rebinds_its_globals_is_lost(rebinds: str) -> None:
    # `pkg.models.Foo` may be what the computed binding leaves
    files = {
        "pkg/models.py": f"class Foo: pass\n{rebinds}",
        "app/a.py": "from pkg.models import Foo\n",
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"pkg/models.py"}, facts, {"app/a.py": frozenset({"pkg/models.py"})})
    assert not got.paths and "pkg/models.py" in got.lost
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)}


def test_a_stub_twin_is_traced_only_through_declarations_of_its_own() -> None:
    # pkg/models.py hands out a native module's names, which no fact reads
    files = {
        "pkg/models.pyi": "class Foo: ...\n",
        "pkg/models.py": "from pkg._native import *\n",
        "app/a.py": "from pkg.models import Foo\n",
    }
    includes = {"app/a.py": frozenset({"pkg/models.py"})}
    facts = _facts(files, "Foo")
    stub = _set("Foo", {"pkg/models.pyi"}, facts, includes)
    assert stub.defs == {"pkg/models.pyi"} and "pkg/models.py" in stub.lost
    assert stub.unbound_vars == {_var(facts, "app/a.py", 1)} and not stub.import_vars
    # folded into the target, each file is traced on its own terms
    files["pkg/models.py"] = "from pkg._native import Foo\n"
    facts = _facts(files, "Foo")
    both = _set("Foo", {"pkg/models.pyi", "pkg/models.py"}, facts, includes)
    assert both.defs == {"pkg/models.pyi", "pkg/models.py"} and not both.lost
    assert both.import_vars == {_var(facts, "app/a.py", 1)}


def test_a_name_imported_from_two_modules_is_the_target_only_when_both_are() -> None:
    fallback = (
        "try:\n    from {} import dumps\nexcept ImportError:\n    from pkg.json import dumps\n"
    )
    files = {
        "pkg/json.py": "def dumps(): pass\n",
        "pkg/a.py": fallback.format(".json"),
        "app/a.py": fallback.format("rapidjson"),
    }
    includes = {"pkg/a.py": frozenset({"pkg/json.py"}), "app/a.py": frozenset({"pkg/json.py"})}
    facts = _facts(files, "dumps")
    got = _set("dumps", {"pkg/json.py"}, facts, includes)
    assert got.import_vars == {_var(facts, "pkg/a.py", 2)} and "pkg/a.py" in got.paths
    assert got.unbound_vars == {_var(facts, "app/a.py", 2)}


def test_an_import_through_a_file_whose_own_import_is_unbound_is_unbound() -> None:
    # pkg.compat binds `dumps` from rapidjson or from pkg.json: what it exports is not
    # known, nor what the files that re-export it or star-import it export
    files = {
        "pkg/json.py": "def dumps(): pass\n",
        "pkg/compat.py": "try:\n    from rapidjson import dumps\nexcept ImportError:\n"
        "    from pkg.json import dumps\n",
        "pkg/mid.py": "from pkg.compat import dumps\n",
        "pkg/star.py": "from pkg.compat import *\n",
        "app/a.py": "from pkg.compat import dumps\n",
        "app/b.py": "from pkg.mid import dumps\n",
        "app/c.py": "from pkg.star import dumps\n",
        "app/d.py": "import pkg.compat\npkg.compat.dumps()\nfrom pkg.mid import dumps as d\n",
    }
    includes = {
        "pkg/compat.py": frozenset({"pkg/json.py"}),
        "pkg/mid.py": frozenset({"pkg/compat.py"}),
        "pkg/star.py": frozenset({"pkg/compat.py"}),
        "app/a.py": frozenset({"pkg/compat.py"}),
        "app/b.py": frozenset({"pkg/mid.py"}),
        "app/c.py": frozenset({"pkg/star.py"}),
        "app/d.py": frozenset({"pkg/compat.py", "pkg/mid.py"}),
    }
    facts = _facts(files, "dumps")
    got = _set("dumps", {"pkg/json.py"}, facts, includes)
    assert got.paths == {"pkg/json.py"} and not got.import_vars
    assert got.unbound_vars == {
        _var(facts, p, line)
        for p, line in [
            ("pkg/compat.py", 2),
            ("pkg/mid.py", 1),
            ("app/a.py", 1),
            ("app/b.py", 1),
            ("app/c.py", 1),
        ]
    }
    assert got.unbound_sites == {
        _site(facts, "app/d.py", 2, "dumps"),
        _site(facts, "app/d.py", 3, "dumps"),
    }
    assert got.follow == ()


@pytest.mark.parametrize("barrel", ["from .sub import Foo\n", "from .sub import *\n"])
def test_an_import_through_a_barrel_whose_own_import_is_past_the_follow_cap_is_unbound(
    barrel: str,
) -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "pkg/__init__.py": barrel,
        "app/a.py": "from pkg import Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/sub/__init__.py"}),
        "app/a.py": frozenset({"pkg/__init__.py"}),
    }
    facts = _facts(files, "Foo")
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    got = _set("Foo", {"pkg/models.py"}, facts, includes, full)
    own = {_var(facts, "pkg/__init__.py", 1)} if "*" not in barrel else set()
    assert got.follow == () and got.unbound_vars == {_var(facts, "app/a.py", 1), *own}


def test_an_aliased_import_and_a_module_receiver_follow_a_star_barrel() -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "import pkg\npkg.Foo()\n",
        "app/b.py": "from pkg import Foo as F\n",
    }
    includes = {
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "app/b.py": frozenset({"pkg/__init__.py"}),
        "pkg/__init__.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    # unbound until the barrel is read, and when it is past the follow cap
    first = _set("Foo", {"pkg/models.py"}, facts, includes)
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    capped = _set("Foo", {"pkg/models.py"}, facts, includes, full)
    assert first.follow == (("pkg/__init__.py", ()),) and capped.follow == ()
    for got in (first, capped):
        assert got.unbound_sites == {_site(facts, "app/a.py", 2), _site(facts, "app/b.py", 1)}
    facts |= _facts({"pkg/__init__.py": "from .models import *\n"}, "Foo")
    second = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    assert "pkg/__init__.py" in second.paths
    assert second.follow == () and not second.unbound_sites


def test_a_module_receiver_asks_for_the_package_it_reads_an_attribute_of() -> None:
    # `models` of `from pkg import models` is what `pkg/__init__.py` binds under the name
    # first: the package is read for it and `__getattr__`, again when read without them
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "from pkg import models\nmodels.Foo()\n",
    }
    includes = {"app/a.py": frozenset({"pkg/__init__.py", "pkg/models.py"})}
    facts = _facts(files, "Foo")
    asked = (("pkg/__init__.py", ("__getattr__", "models")),)
    assert _set("Foo", {"pkg/models.py"}, facts, includes).follow == asked
    followed = {"pkg/__init__.py"}
    facts |= _facts({"pkg/__init__.py": ""}, "Foo")
    assert _set("Foo", {"pkg/models.py"}, facts, includes, followed).follow == asked
    facts |= _facts({"pkg/__init__.py": ""}, "Foo", "models", "__getattr__")
    assert _set("Foo", {"pkg/models.py"}, facts, includes, followed).follow == ()


def test_an_import_past_the_follow_cap_or_unread_is_unbound() -> None:
    files = {"pkg/models.py": "class Foo: pass\n", "app/a.py": "from pkg import Foo\n"}
    includes = {"app/a.py": frozenset({"pkg/__init__.py"})}
    facts = _facts(files, "Foo")
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    capped = _set("Foo", {"pkg/models.py"}, facts, includes, full)
    unread = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    for got in (capped, unread):
        assert got.follow == () and got.unbound_vars == {_var(facts, "app/a.py", 1)}


def test_an_import_through_a_file_that_did_not_parse_is_unbound() -> None:
    files = {"pkg/models.py": "class Foo: pass\n", "app/a.py": "from pkg import Foo\n"}
    includes = {
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "pkg/__init__.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    facts["pkg/__init__.py"] = failed_facts(
        "pkg/__init__.py", "b", "python", ("Foo",), "parse_failed"
    )
    got = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    assert "pkg/__init__.py" not in got.paths and got.follow == ()
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)}


def test_a_star_import_beside_the_files_own_binding_of_the_name_is_unbound() -> None:
    # which of the two `pkg.compat` exports depends on the order of its statements
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "pkg/compat.py": "from pkg.models import *\nclass Foo(Foo): pass\n",
        "app/a.py": "from pkg.compat import Foo\n",
        "app/b.py": "import pkg.compat\npkg.compat.Foo\nfrom pkg.compat import Foo as F\n",
    }
    includes = {
        "pkg/compat.py": frozenset({"pkg/models.py"}),
        "app/a.py": frozenset({"pkg/compat.py"}),
        "app/b.py": frozenset({"pkg/compat.py"}),
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.paths == {"pkg/models.py"} and not got.import_vars
    assert got.star_paths == {"pkg/compat.py"}  # the star import supplies the new name too
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)}
    assert got.unbound_sites == {_site(facts, "app/b.py", 2), _site(facts, "app/b.py", 3)}


def test_the_module_set_grows_through_a_re_export_chain_of_any_depth() -> None:
    # each barrel sorts before the module it re-exports, so each round adds one
    depth = 6
    packages = ["pkg" + "".join(f"/p{i}" for i in range(n)) for n in range(depth)]
    files = {f"{p}/__init__.py": f"from .p{n} import *\n" for n, p in enumerate(packages)}
    files[f"{packages[-1]}/__init__.py"] = "from .m import *\n"
    files[f"{packages[-1]}/m.py"] = "class Foo: pass\n"
    files["app/a.py"] = "from pkg import Foo\n"
    includes = {
        f"{p}/__init__.py": frozenset({f"{p}/p{n}/__init__.py"}) for n, p in enumerate(packages)
    }
    includes[f"{packages[-1]}/__init__.py"] = frozenset({f"{packages[-1]}/m.py"})
    includes["app/a.py"] = frozenset({"pkg/__init__.py"})
    facts = _facts(files, "Foo")
    got = _set("Foo", {f"{packages[-1]}/m.py"}, facts, includes)
    assert {f"{p}/__init__.py" for p in packages} <= got.paths
    assert got.import_vars == {_var(facts, "app/a.py", 1)} and not got.unbound_vars


@pytest.mark.parametrize("own", ["from .a import *\n", "from .a import Foo\n"])
def test_a_barrel_with_another_star_import_is_lost_and_its_module_is_not_followed(
    own: str,
) -> None:
    # pkg.b may bind another Foo, which its later star import exports, whatever reading
    # it shows: facts see neither its `__all__` nor what it sets through `globals()`
    files = {
        "pkg/a.py": "class Foo: pass\n",
        "pkg/__init__.py": f"{own}from .b import *\n",
        "app/use.py": "from pkg import Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/a.py", "pkg/b.py"}),
        "app/use.py": frozenset({"pkg/__init__.py"}),
    }
    facts = _facts(files, "Foo")
    for got in (
        _set("Foo", {"pkg/a.py"}, facts, includes),
        _set("Foo", {"pkg/a.py"}, facts | _facts({"pkg/b.py": "x = 1\n"}, "Foo"), includes),
    ):
        assert got.follow == () and "pkg/__init__.py" in got.lost - got.paths
        assert _var(facts, "app/use.py", 1) in got.unbound_vars and not got.import_vars
